from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import random
import threading
import time
import uuid
from functools import lru_cache
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Protocol

from .contracts import (
    Command,
    GridPoint,
    InboxMessage,
    Receipt,
    ReceiptStage,
    Role,
    Task,
    TaskStatus,
    Urgency,
)
from .authority import task_delegations
from .debug_panel import DebugPanel
from .executor import CommandExecutor, Transport
from .fast import FastDecision, FastLayer, FastOption, FastRequest, FastReport, OpenAICompatibleTransport
from .fast_async import AsyncFastRunner
from .game_link import GameLink
from .inbox import Inbox
from .journal import ActionEvent, ActionJournal
from .metrics import DecisionAttempt, LatencyTracker
from .map_image import render_map_image
from .model_journal import ModelEventJournal
from .model_rotation import normalize_models
from .observations import Observation, ObservationStore, UnitObservation, local_terrain, strategic_terrain
from .persistence import append_jsonl, atomic_write_json
from .predicates import PREDICATE_GUIDE, SUPPORTED_PREDICATES, PredicateEvaluator
from .production import ProductionManager, ProductionResult, ReconcileReport
from .roster import Assignment, Roster
from .seats.protocol import SeatReply, SLOW_ROLES
from .seats.openai import (
    InvalidModelResponseError, ModelUnavailableError, OpenAICompatibleSeat,
    OpenAISeatConfig, ProviderRejectedRequest, TransientTransportError,
)
from .request_throttle import RequestThrottle
from .tasks import TaskError, TaskLoadReport, TaskManager, TaskTickReport
from .work_orders import WorkOrderManager, WorkOrderResult


_MIDDLE_ROLES = {Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}
_TERMINAL_TASKS = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED}


def _squad_order_key(squad_id: str) -> tuple[str, int, str]:
    split = len(squad_id.rstrip("0123456789"))
    prefix, suffix = squad_id[:split], squad_id[split:]
    return prefix, int(suffix) if suffix.isdigit() else -1, squad_id


class Seat(Protocol):
    config: Any

    def start(self, timeout_s: float | None = None) -> str: ...
    def prompt(self, text: str, timeout_s: float | None = None) -> SeatReply: ...
    def close(self, timeout_s: float | None = None) -> None: ...


@dataclass(frozen=True, slots=True)
class RolePaths:
    root: Path
    workbook: Path
    inbox: Path
    tasks: Path
    work_orders: Path
    production: Path
    examples: Path
    feedback: Path
    replies: Path


@dataclass(frozen=True, slots=True)
class SeatRequest:
    role: Role
    prompt: str
    match_id: str
    base_seq: int
    game_s: int
    valid_until_s: int
    signature: str = ""
    role_instruction: str = ""
    context_counts: Mapping[str, int] = field(default_factory=dict)
    image_data_url: str | None = None
    image_metadata: Mapping[str, Any] | None = None


@dataclass(slots=True)
class SeatStatus:
    role: Role
    started: bool = False
    session_id: str | None = None
    in_flight: bool = False
    pending: bool = False
    completed: int = 0
    discarded: int = 0
    failed: int = 0
    last_error: str | None = None
    last_reply: str = ""
    restart_pending: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role.value,
            "started": self.started,
            "session_id": self.session_id,
            "in_flight": self.in_flight,
            "pending": self.pending,
            "completed": self.completed,
            "discarded": self.discarded,
            "failed": self.failed,
            "last_error": self.last_error,
            "last_reply": self.last_reply,
            "restart_pending": self.restart_pending,
        }


@dataclass(slots=True)
class _SeatLane:
    seat: Seat
    condition: threading.Condition
    status: SeatStatus
    pending: SeatRequest | None = None
    generation: int = 0
    pending_generation: int = 0
    stop: bool = False
    restart_requested: bool = False
    thread: threading.Thread | None = None


@dataclass(frozen=True, slots=True)
class FastExecution:
    decision: FastDecision
    receipt: Receipt | None


@dataclass(frozen=True, slots=True)
class _FastPending:
    match_id: str
    request: FastRequest
    task_revision: int
    roster_members: tuple[Any, ...]
    unit_ids: tuple[Any, ...]
    move_command: Command


@dataclass(frozen=True, slots=True)
class TickReport:
    match_id: str | None = None
    game_s: int | None = None
    base_seq: int | None = None
    tasks: TaskTickReport = field(default_factory=TaskTickReport)
    work_orders: tuple[WorkOrderResult, ...] = ()
    production: tuple[ProductionResult, ...] = ()
    reconcile: ReconcileReport = field(default_factory=ReconcileReport)
    receipts: tuple[Receipt, ...] = ()
    errors: tuple[str, ...] = ()


class SeatFanout:
    def __init__(
        self,
        seats: Mapping[Role, Seat],
        request_provider: Callable[[Role], SeatRequest | None],
        game_clock: Callable[[], int | None],
        latency: LatencyTracker,
        *,
        on_reply: Callable[[Role, SeatReply], Any] | None = None,
        cadence_s: float = 30.0,
        prompt_timeout_s: float | None = None,
        parallelism_enabled: bool = False,
        max_parallel_requests: int = 1,
        on_slot_available: Callable[[], Any] | None = None,
        on_success: Callable[[SeatRequest], Any] | None = None,
        on_request_failed: Callable[[SeatRequest, Exception], float | None] | None = None,
    ) -> None:
        if not seats or not set(seats) <= set(SLOW_ROLES):
            raise ValueError("fanout requires one or more selected independent slow seats")
        if len({id(seat) for seat in seats.values()}) != len(seats):
            raise ValueError("each slow role requires an independent seat")
        if cadence_s <= 0:
            raise ValueError("seat cadence must be positive")
        self._lanes = {
            role: _SeatLane(seat, threading.Condition(), SeatStatus(role))
            for role, seat in seats.items()
        }
        self._request_provider = request_provider
        self._game_clock = game_clock
        self._latency = latency
        self._on_reply = on_reply
        self._cadence_s = cadence_s
        self._prompt_timeout_s = prompt_timeout_s
        if type(max_parallel_requests) is not int or not 1 <= max_parallel_requests <= 5:
            raise ValueError("max_parallel_requests must be between 1 and 5")
        self._parallelism_enabled = bool(parallelism_enabled)
        self._max_parallel_requests = max_parallel_requests
        self._on_slot_available = on_slot_available
        self._on_success = on_success
        self._on_request_failed = on_request_failed
        self._schedule_lock = threading.RLock()
        self._started = False
        self._enabled = True

    @property
    def roles(self) -> tuple[Role, ...]:
        return tuple(self._lanes)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for role, lane in self._lanes.items():
            lane.thread = threading.Thread(
                target=self._run,
                args=(lane,),
                daemon=True,
                name=f"rts-seat-{role.value}",
            )
            lane.thread.start()
        self.submit_all()

    def set_enabled(self, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise ValueError("AI enabled flag must be boolean")
        with self._schedule_lock:
            self._enabled = enabled
            for lane in self._lanes.values():
                with lane.condition:
                    if not enabled:
                        lane.generation += 1
                        lane.pending = None
                        lane.status.pending = False
                    lane.condition.notify_all()
        if enabled:
            self.submit_all()

    def restart(self) -> None:
        """Restart model sessions in-place; the game link and match stay alive."""
        with self._schedule_lock:
            self._enabled = True
            for lane in self._lanes.values():
                with lane.condition:
                    lane.generation += 1
                    lane.pending = None
                    lane.status.pending = False
                    lane.restart_requested = True
                    lane.status.started = False
                    lane.status.session_id = None
                    lane.status.restart_pending = True
                    lane.condition.notify_all()

    def submit(self, role: Role) -> bool:
        lane = self._lanes[role]
        with self._schedule_lock:
            if not self._enabled:
                return False
            with lane.condition:
                if lane.restart_requested or lane.status.in_flight or lane.status.pending:
                    return False
            if self._parallelism_enabled:
                occupied = 0
                for candidate in self._lanes.values():
                    with candidate.condition:
                        occupied += int(candidate.status.in_flight or candidate.status.pending)
                if occupied >= self._max_parallel_requests:
                    return False
            request = self._request_provider(role)
            if request is None:
                return False
            with lane.condition:
                # Recheck after obtaining the request in case a worker changed state.
                if lane.status.in_flight or lane.status.pending:
                    return False
                lane.generation += 1
                lane.pending = request
                lane.pending_generation = lane.generation
                lane.status.pending = True
                lane.condition.notify_all()
            return True

    def submit_all(self) -> None:
        for role in sorted(self._lanes, key=lambda item: (item is not Role.COMMANDER, item.value)):
            self.submit(role)

    def status(self) -> dict[str, Any]:
        return {role.value: self._snapshot(lane) for role, lane in self._lanes.items()}

    def parallelism_status(self) -> dict[str, Any]:
        occupied = 0
        for lane in self._lanes.values():
            with lane.condition:
                occupied += int(lane.status.in_flight or lane.status.pending)
        return {
            "enabled": self._parallelism_enabled,
            "limit": self._max_parallel_requests if self._parallelism_enabled else None,
            "occupied": occupied,
            "commander_priority": True,
        }

    def close(self, timeout_s: float = 2.0) -> None:
        if not self._started:
            for lane in self._lanes.values():
                self._close_seat(lane)
            return
        for lane in self._lanes.values():
            with lane.condition:
                lane.stop = True
                lane.generation += 1
                lane.pending = None
                lane.restart_requested = False
                lane.status.pending = False
                lane.condition.notify_all()
        # Notify cancellable adapters before waiting for workers. In particular,
        # an OpenAI seat must not start another HTTP round/tool action after a
        # currently blocked urllib read returns.
        for lane in self._lanes.values():
            with lane.condition:
                in_flight = lane.status.in_flight
            cancel = getattr(lane.seat, "cancel", None)
            if in_flight and callable(cancel):
                try:
                    cancel()
                except Exception:
                    pass
        deadline = time.monotonic() + timeout_s
        for lane in self._lanes.values():
            if lane.thread is not None:
                lane.thread.join(max(0.0, deadline - time.monotonic()))
        for lane in self._lanes.values():
            self._close_seat(lane)
        self._started = False

    def _run(self, lane: _SeatLane) -> None:
        while True:
            with lane.condition:
                if lane.stop:
                    return
            try:
                session_id = lane.seat.start(timeout_s=self._prompt_timeout_s)
                with lane.condition:
                    lane.status.started = True
                    lane.status.session_id = session_id
                    lane.status.last_error = None
                break
            except Exception as exc:
                with lane.condition:
                    lane.status.failed += 1
                    lane.status.last_error = f"{type(exc).__name__}: {exc}"
                    lane.condition.wait(timeout=min(self._cadence_s, 5.0))
        self._notify_slot_available(lane)
        while True:
            restart_now = False
            with lane.condition:
                if lane.stop:
                    return
                if lane.restart_requested:
                    lane.restart_requested = False
                    restart_now = True
                elif not self._enabled:
                    lane.condition.wait(timeout=self._cadence_s)
                    continue
                elif lane.pending is None:
                    lane.condition.wait(timeout=self._cadence_s)
                if lane.stop:
                    return
                if lane.restart_requested:
                    lane.restart_requested = False
                    restart_now = True
                if not restart_now and not self._enabled:
                    continue
                request = None if restart_now else lane.pending
                generation = lane.pending_generation
                if request is not None:
                    lane.pending = None
                    lane.status.pending = False
                    lane.status.in_flight = True
            if restart_now:
                self._close_seat(lane)
                try:
                    session_id = lane.seat.start(timeout_s=self._prompt_timeout_s)
                    with lane.condition:
                        lane.status.started = True
                        lane.status.session_id = session_id
                        lane.status.restart_pending = False
                        lane.status.last_error = None
                except Exception as exc:
                    with lane.condition:
                        lane.status.started = False
                        lane.status.session_id = None
                        lane.status.restart_pending = True
                        lane.status.failed += 1
                        lane.status.last_error = f"{type(exc).__name__}: {exc}"
                        lane.restart_requested = True
                        lane.condition.wait(timeout=min(self._cadence_s, 5.0))
                self._notify_slot_available(lane)
                continue
            if request is None:
                continue
            attempt = self._latency.start(request.role, request.base_seq, request.game_s)
            self._mark(attempt, "model_start", request.game_s)
            try:
                prompt_with_context = getattr(lane.seat, "prompt_with_context", None)
                if callable(prompt_with_context):
                    reply = prompt_with_context(
                        request.prompt,
                        request_context={
                            "match_id": request.match_id,
                            "observation_seq": request.base_seq,
                            "game_s": request.game_s,
                            "valid_until_s": request.valid_until_s,
                            "role_instruction": request.role_instruction,
                            "context_counts": dict(request.context_counts),
                        },
                        image_data_url=request.image_data_url,
                        image_metadata=dict(request.image_metadata or {}),
                        timeout_s=self._prompt_timeout_s,
                    )
                elif request.image_data_url and callable(getattr(lane.seat, "prompt_with_image", None)):
                    reply = lane.seat.prompt_with_image(
                        request.prompt,
                        request.image_data_url,
                        image_metadata=dict(request.image_metadata or {}),
                        timeout_s=self._prompt_timeout_s,
                    )
                else:
                    reply = lane.seat.prompt(request.prompt, timeout_s=self._prompt_timeout_s)
                now = self._game_clock()
                mark_time = max(request.game_s, now if now is not None else request.game_s)
                self._mark(attempt, "model_end", mark_time)
                with lane.condition:
                    lane.status.in_flight = False
                    stale = not self._enabled or generation != lane.generation
                    if stale:
                        lane.status.discarded += 1
                if stale:
                    self._mark(attempt, "discarded", mark_time)
                    self._notify_slot_available(lane)
                    continue
                if now is None or now > request.valid_until_s:
                    with lane.condition:
                        lane.status.discarded += 1
                    self._mark(attempt, "expired", mark_time)
                    self._notify_slot_available(lane)
                    continue
                if self._on_reply is not None:
                    self._on_reply(request.role, reply)
                if self._on_success is not None:
                    self._on_success(request)
                with lane.condition:
                    lane.status.completed += 1
                    lane.status.last_reply = reply.text[-4000:]
                    lane.status.last_error = None
                self._mark(attempt, "done", mark_time)
                self._notify_slot_available(lane)
            except Exception as exc:
                now = self._game_clock()
                mark_time = max(request.game_s, now if now is not None else request.game_s)
                with lane.condition:
                    lane.status.in_flight = False
                    stale = not self._enabled or generation != lane.generation
                    if stale:
                        lane.status.discarded += 1
                    else:
                        lane.status.failed += 1
                        lane.status.last_error = f"{type(exc).__name__}: {exc}"
                self._mark(attempt, "discarded" if stale else "failed", mark_time)
                if not stale:
                    retry_delay = 0.0
                    if self._on_request_failed is not None:
                        try:
                            retry_delay = max(0.0, float(self._on_request_failed(request, exc) or 0.0))
                        except Exception as callback_error:
                            with lane.condition:
                                lane.status.last_error = (
                                    f"retry callback: {type(callback_error).__name__}: {callback_error}"
                                )
                            retry_delay = min(self._cadence_s, 1.0)
                    self._wait_before_retry(lane, retry_delay)
                self._notify_slot_available(lane)

    def _wait_before_retry(self, lane: _SeatLane, delay_s: float) -> None:
        if delay_s <= 0:
            return
        deadline = time.monotonic() + delay_s
        with lane.condition:
            while not lane.stop and self._enabled and lane.status.started and not lane.restart_requested:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                lane.condition.wait(timeout=remaining)

    def _notify_slot_available(self, lane: _SeatLane) -> None:
        if self._on_slot_available is None:
            return
        try:
            self._on_slot_available()
        except Exception as exc:
            with lane.condition:
                lane.status.last_error = f"scheduler callback: {type(exc).__name__}: {exc}"

    def _snapshot(self, lane: _SeatLane) -> dict[str, Any]:
        with lane.condition:
            return lane.status.as_dict()

    def _mark(self, attempt: DecisionAttempt, stage: str, game_s: int) -> None:
        try:
            self._latency.mark(attempt, stage, game_s)
        except ValueError:
            return

    @staticmethod
    def _close_seat(lane: _SeatLane) -> None:
        try:
            lane.seat.close()
        except Exception as exc:
            with lane.condition:
                lane.status.last_error = f"{type(exc).__name__}: {exc}"


class RTSRuntime:
    def __init__(
        self,
        game_link: GameLink | None = None,
        *,
        transport: Transport | None = None,
        observations: ObservationStore | None = None,
        roster: Roster | None = None,
        inbox: Inbox | None = None,
        journal: ActionJournal | None = None,
        latency: LatencyTracker | None = None,
        fast_layer: FastLayer | None = None,
        seats: Mapping[Role, Seat] | None = None,
        work_root: str | Path | None = None,
        debug_panel: DebugPanel | None = None,
        fast_enabled: bool = True,
        seat_cadence_s: float = 30.0,
        seat_prompt_timeout_s: float | None = None,
        fast_horizon_s: int = 8,
        user_directive: str = "",
        compatibility_modes: Mapping[str, bool] | None = None,
        parallelism_enabled: bool = False,
        max_parallel_requests: int = 1,
    ) -> None:
        if game_link is None and transport is None:
            raise ValueError("a game link or explicit command transport is required")
        if transport is not None and game_link is not None and transport is not game_link:
            self.game_link = game_link
            self.transport = transport
        else:
            self.game_link = game_link
            self.transport = transport or game_link
        self.observations = observations or (game_link.observations if game_link else ObservationStore())
        self.inbox = inbox or Inbox()
        self.journal = journal or ActionJournal()
        self.latency = latency or LatencyTracker()
        self.fast = fast_layer or FastLayer()
        self.fast_enabled = fast_enabled
        self.user_directive = user_directive
        self.compatibility_modes = {role.value: True for role in SLOW_ROLES}
        if compatibility_modes is not None:
            self.compatibility_modes.update({str(key): bool(value) for key, value in compatibility_modes.items()})
        if type(fast_horizon_s) is not int or fast_horizon_s < 1:
            raise ValueError("fast horizon must be a positive integer")
        self.fast_horizon_s = fast_horizon_s
        self._fast_runner = AsyncFastRunner(self.fast)
        self._state_lock = threading.RLock()
        self._main_thread_id = threading.get_ident()
        self._receipt_queue: queue.Queue[Receipt] = queue.Queue()
        self._closed = False
        self.ai_enabled = True
        self._stop = threading.Event()
        self._match_id: str | None = None
        self._initial_roster = roster
        self._order_tasks: dict[str, str] = {}
        self._production_tasks: dict[str, str] = {}
        self._order_layout_versions: dict[str, int] = {}
        self._cancelled_tasks: set[str] = set()
        self._fast_previous: dict[str, Command] = {}
        self._fast_pending: dict[str, _FastPending] = {}
        self._fast_reports: dict[str, dict[str, Any]] = {}
        self._result_marks: dict[str, Any] = {}
        self._feedback_marks: set[tuple[str | None, str, str, int, str]] = set()
        self._model_output_status: dict[str, dict[str, Any]] = {}
        self._file_fingerprints: dict[Path, str] = {}
        self._unknown_reported: set[tuple[str, Any, str]] = set()
        self._last_seat_signatures: dict[Role, str] = {}
        self._seat_failure_counts: dict[Role, int] = {}
        self._seat_retry_after: dict[Role, float] = {}
        self._commit_ready: set[Role] = set()
        self._fast_round_robin_after: str | None = None
        self.last_tick = TickReport()
        self._roles = tuple(sorted(seats, key=lambda item: (item is not Role.COMMANDER, item.value))) if seats is not None else SLOW_ROLES
        self.work_root = Path(work_root).resolve() if work_root is not None else None
        self.model_events = ModelEventJournal(
            self.work_root / "model-events.jsonl" if self.work_root is not None else None
        )
        self.journal.subscribe(self._publish_action_event)
        self.map_image_enabled = False
        self._map_image_cache_key: tuple[str, int, int] | None = None
        self._map_image_cache: tuple[str | None, dict[str, Any] | None] = (None, None)
        self.role_paths: dict[Role, RolePaths] = {}
        if self.work_root is not None:
            self._prepare_role_files()
        self._build_execution_state()
        if self.game_link is not None:
            self.game_link.on_receipt = self.enqueue_receipt
        self.fanout: SeatFanout | None = None
        if seats is not None:
            for seat in seats.values():
                set_event_callback = getattr(seat, "set_event_callback", None)
                if callable(set_event_callback):
                    set_event_callback(self.model_events.publish)
            self.fanout = SeatFanout(
                seats,
                self.seat_request,
                self._game_clock,
                self.latency,
                on_reply=self._seat_reply,
                cadence_s=seat_cadence_s,
                prompt_timeout_s=seat_prompt_timeout_s,
                parallelism_enabled=parallelism_enabled,
                max_parallel_requests=max_parallel_requests,
                on_slot_available=self._schedule_role_requests,
                on_success=self._seat_request_succeeded,
                on_request_failed=self._seat_request_failed,
            )
        self.debug_panel = debug_panel or DebugPanel(self.summary)

    @classmethod
    def create_real(
        cls,
        settings: Any,
        *,
        host: str = "127.0.0.1",
        port: int = 41234,
        work_root: str | Path | None = None,
        domain_overrides: Mapping[str, str] | None = None,
        debug_port: int = 0,
        user_directive: str = "",
    ) -> RTSRuntime:
        if work_root is not None:
            root = Path(work_root)
        else:
            run_name = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:12]}"
            root = Path(settings.match_directory) / "runs" / run_name
            root.mkdir(parents=True, exist_ok=False)
        role_roots = {role: root / "roles" / role.value for role in settings.roles}
        for path in role_roots.values():
            path.mkdir(parents=True, exist_ok=True)
        throttle = RequestThrottle(
            delay_enabled=settings.artificial_delay_enabled,
            delay_seconds=settings.artificial_delay_seconds,
            rate_limit_enabled=settings.rate_limit_enabled,
            requests_per_minute=settings.requests_per_minute,
        )
        seats = {
            role: OpenAICompatibleSeat(
                OpenAISeatConfig(
                    role=role,
                    model=settings.models[role.value].model,
                    base_url=settings.models[role.value].base_url,
                    api_key_env=settings.models[role.value].api_key_env,
                    effort=settings.models[role.value].effort,
                    compatibility_mode=(settings.compatibility_modes or {}).get(role.value, True),
                    fallback_models=settings.models[role.value].fallback_models,
                ),
                str(role_roots[role]),
                throttle=throttle,
            )
            for role in settings.roles
        }
        link = GameLink(
            host, port, domain_overrides=domain_overrides,
            allow_multiplayer=settings.allow_multiplayer,
        )
        fast = FastLayer(
            OpenAICompatibleTransport(
                settings.fast_base_url,
                api_key_env=settings.fast_key_env,
                throttle=throttle,
                model_ids=(settings.fast_model, *settings.fast_fallback_models),
            ),
            model_id=settings.fast_model,
        )
        runtime = cls(
            link,
            seats=seats,
            fast_layer=fast,
            work_root=root,
            fast_enabled=settings.fast_enabled,
            user_directive=user_directive,
            compatibility_modes=settings.compatibility_modes,
            parallelism_enabled=settings.parallelism_enabled,
            max_parallel_requests=settings.max_parallel_requests,
        )
        runtime.debug_panel = DebugPanel(
            runtime.summary,
            port=debug_port,
            events=runtime.model_events.recent,
            event_stats=runtime.model_events.stats,
            control=runtime.handle_debug_control,
        )
        return runtime

    def _build_execution_state(self) -> None:
        self.roster = self._initial_roster if self._match_id is None and self._initial_roster is not None else Roster()
        self.tasks = TaskManager(self.roster)
        self.executor = CommandExecutor(
            self.tasks,
            self.roster,
            self.transport,
            base_seq=self._base_seq,
        )
        self.work_orders = WorkOrderManager(self.executor)
        self.production = ProductionManager(self.executor, self.roster)
        self.predicates = PredicateEvaluator(
            self.observations,
            roster=self.roster,
            tasks=self.tasks,
            work_orders=self.work_orders,
            production=self.production,
        )
        self._order_tasks = {}
        self._production_tasks = {}
        self._order_layout_versions = {}
        self._cancelled_tasks = set()
        self._fast_previous = {}
        self._fast_reports = {}
        self._result_marks = {}
        self._admin_missing_tasks: set[str] = set()

    def start(
        self,
        *,
        connect: bool = True,
        start_seats: bool = True,
        start_panel: bool = False,
    ) -> None:
        if self._closed:
            raise RuntimeError("runtime is closed")
        if connect:
            if self.game_link is None:
                raise ValueError("no real GameLink was configured")
            self.game_link.start()
        if start_seats:
            if self.fanout is None:
                raise ValueError("five independent seats were not configured")
            self.fanout.start()
        if start_panel:
            try:
                self.debug_panel.start()
                self._publish_debug_endpoint()
            except Exception:
                self.debug_panel.stop()
                raise

    def _debug_endpoint_path(self) -> Path:
        return Path(__file__).resolve().parents[2] / "logs" / "runtime-endpoint.json"

    def _publish_debug_endpoint(self) -> None:
        if self.debug_panel.port <= 0:
            raise RuntimeError("Debug API не сообщил фактический порт")
        atomic_write_json(self._debug_endpoint_path(), {
            "pid": os.getpid(),
            "host": self.debug_panel.host,
            "port": self.debug_panel.port,
        })

    def _remove_debug_endpoint(self) -> None:
        endpoint_path = self._debug_endpoint_path()
        try:
            payload = json.loads(endpoint_path.read_text(encoding="utf-8"))
            if (
                isinstance(payload, dict)
                and payload.get("pid") == os.getpid()
                and payload.get("port") == self.debug_panel.port
            ):
                endpoint_path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            return

    def run_forever(self) -> None:
        try:
            self.start(connect=True, start_seats=True, start_panel=True)
            while not self._stop.is_set():
                if self.game_link is not None:
                    self.game_link.wait_for_update(0.5)
                else:
                    self._stop.wait(0.5)
                self.tick()
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self._fast_runner.close()
        self._fast_pending.clear()
        if self.fanout is not None:
            self.fanout.close()
        self.debug_panel.stop()
        self._remove_debug_endpoint()
        if self.game_link is not None:
            self.game_link.stop()

    def enqueue_receipt(self, receipt: Receipt) -> None:
        if isinstance(receipt, Receipt):
            self._receipt_queue.put(receipt)

    def ingest(self, observation: Observation) -> Any:
        with self._state_lock:
            return self.observations.ingest(observation)

    def tick(self, observation: Observation | None = None) -> TickReport:
        self._require_main_thread()
        with self._state_lock:
            if self._closed:
                raise RuntimeError("runtime is closed")
            if observation is not None:
                self.observations.ingest(observation)
            receipts = self._drain_receipts()
            current = self.observations.latest
            if current is None:
                self.last_tick = TickReport(receipts=receipts)
                return self.last_tick
            if self._match_id is None:
                self._match_id = current.match_id
            elif current.match_id != self._match_id:
                self._match_id = current.match_id
                self._build_execution_state()
                self._reset_seat_retry_state(clear_signatures=True)
                self._fast_round_robin_after = None
                self._commit_ready.clear()
            reconcile = self.production.reconcile(current)
            self._report_unknown_domains(reconcile)
            file_errors: tuple[str, ...] = ()
            administrative_errors: list[str] = []
            task_report = TaskTickReport()
            work_results: tuple[WorkOrderResult, ...] = ()
            production_results: tuple[ProductionResult, ...] = ()
            if self.ai_enabled:
                file_errors = self._scan_role_files()
                reconciled_again = self.production.reconcile(current)
                reconcile = _merge_reconcile(reconcile, reconciled_again)
                self._report_unknown_domains(reconciled_again)
                administrative, administrative_errors = self._ensure_administrative_squads(current)
                reconcile = _merge_reconcile(reconcile, ReconcileReport(assigned=administrative))
                self.predicates.begin_tick(current)
                self._observe_running_work_orders(current)
                task_report = self.tasks.tick(
                    current,
                    current.game_s,
                    self.predicates.evaluate,
                    on_start=self._task_started,
                )
                for task in self.tasks.tasks.values():
                    if task.status is TaskStatus.RUNNING:
                        self.production.activate_task(task.task_id)
                self.predicates.begin_tick(current)
                self._report_task_changes(task_report.changed)
                for delegation in task_delegations(current, self.tasks, self.roster, self.production):
                    self.execute(delegation)
                for delegation in self._upgrade_delegations(current):
                    self.execute(delegation)
                self._drain_fast_decisions()
                work_results = self._drive_work_orders(current)
                production_results = self._drive_production(current)
                self._submit_fast_requests(current)
                self.predicates.begin_tick(current)
                errors = list(file_errors) + list(administrative_errors)
                errors.extend(str(error) for error in task_report.errors)
                for error in task_report.errors:
                    task = self.tasks.get(error.task_id or "")
                    if task is not None:
                        if task.task_id in self._admin_missing_tasks and "unknown squad" in str(error):
                            continue
                        self._feedback(task.assignee, error.source, False, str(error), task.task_id)
                self._schedule_role_requests()
            else:
                # Continue observing the game and receipts, but do not load model files,
                # issue new game commands, progress AI work orders or start model calls.
                self._drain_fast_decisions()
                errors = []
            receipts += self._drain_receipts()
            self._journal_executor_receipts()
            self.last_tick = TickReport(
                current.match_id,
                current.game_s,
                current.seq,
                task_report,
                work_results,
                production_results,
                reconcile,
                receipts,
                tuple(errors),
            )
            return self.last_tick

    def execute(self, command: Command) -> Receipt:
        self._require_main_thread()
        with self._state_lock:
            current = self.observations.latest
            if not self.ai_enabled:
                return Receipt(
                    command.request_id,
                    ReceiptStage.FAILED,
                    current.game_s if current is not None else command.created_game_s,
                    detail={"error": "ai_disabled", "message": "ИИ приостановлен; новые игровые команды запрещены."},
                )
            if current is None:
                return Receipt(
                    command.request_id,
                    ReceiptStage.FAILED,
                    command.created_game_s,
                    detail={"error": "observation_required", "task_id": command.task_id},
                )
            if command.task_id in self._cancelled_tasks:
                return Receipt(
                    command.request_id,
                    ReceiptStage.FAILED,
                    current.game_s,
                    detail={"error": "task_cancelled", "task_id": command.task_id},
                )
            self._drain_receipts()
            receipt = self.executor.execute(command, game_s=current.game_s, base_seq=current.seq)
            self._journal_receipt(receipt)
            return receipt

    def cancel_task(self, task_id: str, *, actor: Role) -> Task:
        self._require_main_thread()
        with self._state_lock:
            current = self.observations.latest
            if current is None:
                raise RuntimeError("cannot cancel without a current game observation")
            task = self.tasks.cancel(task_id, actor=actor, game_s=current.game_s)
            self._cancelled_tasks.add(task_id)
            self.production.cancel_task(task_id)
            for squad_id in task.squad_ids:
                self._fast_previous.pop(squad_id, None)
            self._report_task_changes((task,))
            return task

    def decide_fast(
        self,
        task_id: str,
        squad_id: str,
        options: Iterable[FastOption],
        *,
        previous_command: Command | None = None,
    ) -> FastExecution:
        self._require_main_thread()
        with self._state_lock:
            if not self.ai_enabled:
                raise RuntimeError("AI is disabled")
            if not self.fast_enabled:
                raise RuntimeError("fast layer is disabled")
            current = self.observations.latest
            task = self.tasks.get(task_id)
            squad = self.roster.get_squad(squad_id)
            if current is None or task is None or task.status is not TaskStatus.RUNNING:
                raise ValueError("fast decisions require a running task and current observation")
            if squad is None or squad_id not in task.squad_ids or squad.task_id != task_id:
                raise PermissionError("fast layer may only use a squad claimed by this task")
            member_ids = set(self.roster.members(squad_id))
            team = self.observations.fast_summary(member_ids)
            if team is None:
                raise ValueError("fast decisions require a current observation")
            previous = previous_command or self._fast_previous.get(squad_id)
            request = FastRequest(
                squad_id,
                task_id,
                current.game_s,
                min(task.due_game_s, current.game_s + self.fast_horizon_s),
                current.seq,
                _fast_team_summary(squad_id, task, team),
                tuple(options),
            )
            decision = self.fast.decide(request, previous)
            receipt: Receipt | None = None
            selected = decision.command
            is_new = selected is not None and (
                previous is None or selected.request_id != previous.request_id
            ) and self.executor.command_for(selected.request_id) is None
            if is_new and selected is not None:
                receipt = self.execute(selected)
                if receipt.stage is not ReceiptStage.FAILED:
                    self._fast_previous[squad_id] = selected
            elif selected is not None:
                self._fast_previous[squad_id] = selected
            return FastExecution(decision, receipt)

    def _submit_fast_requests(self, current: Observation) -> None:
        if not self.ai_enabled or not self.fast_enabled:
            return
        alive = {unit.unit_id for unit in current.own if unit.hp > 0}
        arrival_predicates = {"arrived", "at_point", "squad_arrived", "all_arrived"}
        candidates: list[tuple[Task, str, Any]] = []
        for task in sorted(self.tasks.tasks.values(), key=lambda item: item.task_id):
            if task.kind != "combat" or not task.fast_enabled:
                continue
            if task.status is not TaskStatus.RUNNING or not any(
                predicate.name in arrival_predicates for predicate in task.success
            ):
                continue
            for squad_id in task.squad_ids:
                squad = self.roster.get_squad(squad_id)
                if squad is None or squad.task_id != task.task_id:
                    continue
                candidates.append((task, squad_id, squad))

        candidates.sort(key=lambda item: _squad_order_key(item[1]))
        if self._fast_round_robin_after is not None and candidates:
            cursor_key = _squad_order_key(self._fast_round_robin_after)
            next_index = next(
                (index for index, candidate in enumerate(candidates) if _squad_order_key(candidate[1]) > cursor_key),
                0,
            )
            candidates = candidates[next_index:] + candidates[:next_index]

        for task, squad_id, squad in candidates:
            if squad.task_id != task.task_id:
                continue
            roster_members = self.roster.members(squad_id)
            unit_ids = tuple(unit_id for unit_id in roster_members if unit_id in alive)
            if not unit_ids:
                continue
            team = self.observations.fast_summary(set(unit_ids))
            if team is None or not team["own"]:
                continue
            valid_until = min(task.due_game_s, current.game_s + self.fast_horizon_s)
            if current.game_s > valid_until:
                continue
            move = Command(
                f"fast-prepared-{uuid.uuid4().hex}",
                task.task_id,
                Role.FAST,
                "move",
                current.game_s,
                valid_until,
                current.seq,
                {
                    "units": list(unit_ids),
                    "squad_id": squad_id,
                    "target": task.target.as_list(),
                    "task_revision": task.revision,
                },
            )
            request = FastRequest(
                squad_id,
                task.task_id,
                current.game_s,
                valid_until,
                current.seq,
                _fast_team_summary(squad_id, task, team),
                (
                    FastOption("KEEP", "Сохранить текущую команду; новую команду не отдавать"),
                    FastOption("MOVE", f"Двигаться к цели задачи {task.target.as_list()}", move),
                ),
            )
            pending = _FastPending(
                current.match_id,
                request,
                task.revision,
                roster_members,
                unit_ids,
                move,
            )
            if self._fast_runner.submit(request, self._fast_previous.get(squad_id)):
                self._fast_pending[squad_id] = pending
                self._fast_round_robin_after = squad_id
                # Admit at most one new squad per game tick. The next tick starts
                # after this squad, while already-running workers remain in flight.
                break

    def _drain_fast_decisions(self) -> None:
        for result in self._fast_runner.drain():
            if not self.ai_enabled:
                self._fast_pending.pop(result.request.squad_id, None)
                self._fast_reports[result.request.squad_id] = {
                    "outcome": "discarded_ai_disabled",
                    "game_s": result.request.game_s,
                }
                continue
            squad_id = result.request.squad_id
            decision = result.decision
            if decision is None:
                self._fast_reports[squad_id] = {"outcome": "runner_error", "game_s": result.request.game_s}
            else:
                report = decision.report
                self._fast_reports[squad_id] = {
                    "outcome": report.outcome,
                    "reason": report.reason,
                    "game_s": report.game_s,
                    "model_id": report.model_id,
                    "option_id": report.option_id,
                }
            pending = self._fast_pending.pop(squad_id, None)
            if (
                pending is None
                or pending.request is not result.request
                or result.decision is None
            ):
                continue
            self._apply_fast_decision(pending, result.decision)

    def _apply_fast_decision(self, pending: _FastPending, decision: FastDecision) -> None:
        if not self.ai_enabled or decision.outcome != "selected" or decision.option_id != "MOVE":
            return
        selected = decision.command
        current = self.observations.latest
        request = pending.request
        if (
            selected is not pending.move_command
            or current is None
            or current.match_id != pending.match_id
            or current.game_s > request.valid_until_s
        ):
            return
        task = self.tasks.get(request.task_id)
        squad = self.roster.get_squad(request.squad_id)
        if (
            task is None
            or task.status is not TaskStatus.RUNNING
            or task.revision != pending.task_revision
            or squad is None
            or request.squad_id not in task.squad_ids
            or squad.task_id != task.task_id
            or self.roster.members(request.squad_id) != pending.roster_members
        ):
            return
        alive = {unit.unit_id for unit in current.own if unit.hp > 0}
        unit_ids = tuple(unit_id for unit_id in pending.roster_members if unit_id in alive)
        if unit_ids != pending.unit_ids or selected.payload.get("target") != task.target.as_list():
            return
        previous = self._fast_previous.get(request.squad_id)
        if (
            previous is not None
            and not previous.expired(current.game_s)
            and self._same_fast_move(previous, selected)
        ):
            return
        command = Command(
            f"fast-move-{uuid.uuid4().hex}",
            selected.task_id,
            selected.actor,
            selected.verb,
            current.game_s,
            selected.valid_until_s,
            current.seq,
            dict(selected.payload),
        )
        receipt = self.execute(command)
        if receipt.stage is not ReceiptStage.FAILED:
            self._fast_previous[request.squad_id] = command

    @staticmethod
    def _same_fast_move(previous: Command, selected: Command) -> bool:
        if previous.actor is not Role.FAST or previous.verb != "move":
            return False
        return (
            previous.task_id == selected.task_id
            and previous.payload.get("squad_id") == selected.payload.get("squad_id")
            and previous.payload.get("task_revision") == selected.payload.get("task_revision")
            and previous.payload.get("target") == selected.payload.get("target")
            and tuple(previous.payload.get("units", ())) == tuple(selected.payload.get("units", ()))
        )

    def load_tasks(self, payload: Any, *, actor: Role, source: str = "<memory>") -> TaskLoadReport:
        with self._state_lock:
            try:
                value = _decode_json(payload)
                self._validate_task_envelope(value, actor)
                current = self.observations.latest
                report = self.tasks.load(
                    value,
                    source=source,
                    current_map_version=current.map_version if current is not None else None,
                )
            except (PermissionError, TypeError, ValueError) as exc:
                error = TaskError(str(exc), source)
                report = TaskLoadReport(errors=(error,))
            for task in report.loaded:
                self._feedback(actor, source, True, f"задача {task.task_id} принята", task.task_id)
            for error in report.errors:
                self._feedback(actor, error.source, False, str(error), error.task_id)
            return report

    def load_work_order(self, payload: Any, *, actor: Role, source: str = "<memory>") -> WorkOrderResult:
        with self._state_lock:
            try:
                value = _decode_json(payload)
                self._validate_work_order_envelope(value, actor)
                result = self.work_orders.load(value)
            except (KeyError, PermissionError, TypeError, ValueError) as exc:
                order_id, request_id = _order_identity(payload)
                result = WorkOrderResult(order_id, request_id, ReceiptStage.FAILED, error=str(exc))
            if result.stage is not ReceiptStage.FAILED:
                raw = _decode_json(payload)
                self._order_tasks[result.order_id] = raw["task_id"]
                self._order_layout_versions[result.order_id] = raw.get("layout_version", 1)
                self.predicates.bind_work_order(result.order_id, raw["task_id"])
            self._feedback(actor, source, result.stage is not ReceiptStage.FAILED, result.error or f"рабочий ордер {result.order_id} принят", result.order_id)
            return result

    def load_production(self, payload: Any, *, actor: Role, source: str = "<memory>") -> ProductionResult:
        with self._state_lock:
            try:
                value = _decode_json(payload)
                self._validate_production_envelope(value, actor)
                result = self.production.load(value)
            except (KeyError, PermissionError, TypeError, ValueError) as exc:
                result = _invalid_production(payload, str(exc))
            if result.stage is not ReceiptStage.FAILED:
                self._production_tasks[result.production_id] = result.task_id
                self.predicates.bind_production(result.production_id, result.task_id)
            self._feedback(actor, source, result.stage is not ReceiptStage.FAILED, result.error or f"производственный план {result.production_id} принят", result.task_id)
            return result

    def confirm_layout(self, order_id: str, *, actor: Role, layout_version: int, layout_hash: str | None = None) -> WorkOrderResult:
        with self._state_lock:
            result = self.work_orders.confirm_layout(
                order_id,
                actor=actor,
                layout_version=layout_version,
                layout_hash=layout_hash,
            )
            self._order_layout_versions[order_id] = layout_version
            return result

    def _seat_signature(self, role: Role) -> str:
        current = self.observations.latest
        if current is None:
            return "no-observation"
        tasks = [
            task for task in self.tasks.tasks.values()
            if role is Role.COMMANDER or role in {task.issuer, task.assignee}
        ]
        task_ids = {task.task_id for task in tasks}
        value: dict[str, Any] = {
            "match": current.match_id,
            "map_version": current.map_version,
            "tasks": [_task_view(task) for task in tasks],
            "inbox": [message.message_id for message in self.inbox.pending(role, current.game_s)],
        }
        value["economy"] = {
            "funds_band": current.funds // 500,
            "income": current.income,
        }
        if role is Role.COMMANDER:
            summary = self.observations.commander_summary()
            value["own_counts"] = summary["own_by_type"]
            value["enemy_counts"] = summary["visible_enemies_by_type"]
            value["ally_counts"] = summary["allies_by_type"]
            map_data = self.game_link.map_data if self.game_link is not None else None
            value["spatial"] = _commander_spatial_brief(current, map_data)
        else:
            units = [
                unit for unit in current.own
                if unit.domain == role.value
                or unit.building and any(action.startswith("u_") for action in unit.available_actions)
            ]
            value["units"] = [{
                "id": unit.unit_id,
                "type": unit.type,
                "action": unit.action,
                "position_bucket": _position_bucket(unit.point),
                "progress_band": round(unit.progress * 10),
                "health_band": int(4 * unit.hp / unit.max_hp),
                "delegated": unit.delegated,
                "current_order": unit.current_order.summary() if unit.current_order is not None else None,
                "queue": [
                    (
                        dict(item).get("action"),
                        dict(item).get("count"),
                        _progress_band(dict(item).get("progress", 0.0)),
                    )
                    for item in unit.production_queue
                ],
            } for unit in units]
            value["roster"] = [_squad_view(squad) for squad in self.roster.squads.values() if squad.owner is role]
        value["work_orders"] = [
            (order_id, self.work_orders.result(order_id).stage.value, self.work_orders.result(order_id).error)
            for order_id, task_id in self._order_tasks.items() if task_id in task_ids
        ]
        value["production"] = [
            (plan_id, self.production.result(plan_id).stage.value, self.production.result(plan_id).error)
            for plan_id, task_id in self._production_tasks.items() if task_id in task_ids
        ]
        if role is not Role.COMMANDER:
            value["visible_enemies"] = [
                (
                    unit.unit_id,
                    unit.type,
                    _position_bucket(unit.point),
                    int(4 * unit.hp / unit.max_hp),
                )
                for unit in current.enemies
            ]
            value["allies"] = [
                (unit.unit_id, unit.type, _position_bucket(unit.point), unit.action)
                for unit in current.allies
            ]
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def seat_request(self, role: Role) -> SeatRequest | None:
        with self._state_lock:
            current = self.observations.latest
            if current is None or self.game_link is not None and self.game_link.menu_background:
                return None
            if not self._role_has_presence(role, current):
                return None
            input_value = self.role_input(role)
            image_data_url: str | None = None
            image_metadata: dict[str, Any] | None = None
            if self.map_image_enabled and self.game_link is not None:
                map_data = self.game_link.map_data
                cache_key = (current.match_id, current.seq, current.map_version)
                if cache_key != self._map_image_cache_key:
                    self._map_image_cache = render_map_image(map_data, current)
                    self._map_image_cache_key = cache_key
                image_data_url, image_metadata = self._map_image_cache
                if image_data_url and image_metadata:
                    input_value["visual_map"] = {
                        "attached": True,
                        "metadata": image_metadata,
                        "instructions": (
                            "Это изображение построено из того же снимка, что и текущие facts. "
                            "Север/верх изображения соответствует меньшему y, x растёт вправо. "
                            "Цвета: зелёный — своя сторона, голубой — союзники, красный — только обнаруженные противники, "
                            "жёлтый — ресурс. Рельеф: . земля, ~ вода, = мост, L лава, ^ скалы, # крупные скалы, пробел — неизвестно. "
                            "Не выводите местоположение скрытых юнитов из пустых клеток."
                        ),
                    }
                else:
                    self.model_events.publish({
                        "phase": "image_unavailable",
                        "role": role.value,
                        "model": self._role_model_id(role),
                        "match_id": current.match_id,
                        "seq": current.seq,
                        "reason": "Нет согласованного снимка карты и наблюдения для изображения",
                    })
            prompt = json.dumps(input_value, ensure_ascii=False, separators=(",", ":"))
            return SeatRequest(
                role,
                prompt,
                current.match_id,
                current.seq,
                current.game_s,
                current.game_s + 300,
                signature=self._seat_signature(role),
                role_instruction=_role_agents(role),
                context_counts=_prompt_context_counts(input_value),
                image_data_url=image_data_url,
                image_metadata=image_metadata,
            )

    def _publish_action_event(self, event: ActionEvent) -> None:
        """Expose deterministic execution events beside provider events without conflating them."""
        stage = None
        if event.kind == "receipt" and ": " in event.text:
            stage = event.text.rsplit(": ", 1)[-1]
        self.model_events.publish({
            "phase": "game_action",
            "role": event.actor.value,
            "model": "Исполнительный слой",
            "source_event_id": event.event_id,
            "event_kind": event.kind,
            "state": stage or event.kind,
            "match_id": event.match_id,
            "seq": event.seq,
            "game_s": event.game_s,
            "task_id": event.task_id,
            "text": event.text,
            "location": event.location.as_list() if event.location else None,
            "squad_ids": list(event.squad_ids),
            "detail": event.detail,
        })

    def _role_model_id(self, role: Role) -> str | None:
        if self.fanout is None:
            return None
        lane = self.fanout._lanes.get(role)
        config = getattr(lane.seat, "config", None) if lane is not None else None
        model = getattr(config, "model", None)
        return model if isinstance(model, str) else None

    def set_map_image_enabled(self, enabled: object) -> dict[str, Any]:
        if type(enabled) is not bool:
            raise ValueError("map_image_enabled должен быть логическим значением")
        with self._state_lock:
            self.map_image_enabled = enabled
            if not enabled:
                self._map_image_cache_key = None
                self._map_image_cache = (None, None)
            current = self.observations.latest
            return {
                "accepted": True,
                "applied": True,
                "map_image_enabled": self.map_image_enabled,
                "match_id": current.match_id if current else None,
                "seq": current.seq if current else None,
            }

    def _mark_pending_model_files_as_seen(self) -> None:
        """Prevent stale, not-yet-consumed model files from becoming actions after resume."""
        for paths in self.role_paths.values():
            for directory in (paths.tasks, paths.work_orders, paths.production):
                try:
                    candidates = tuple(directory.glob("*.json"))
                except OSError:
                    continue
                for path in candidates:
                    try:
                        self._file_fingerprints[path] = hashlib.sha256(path.read_bytes()).hexdigest()
                    except OSError:
                        continue
        self._commit_ready.clear()

    def update_model_rotation(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Apply model IDs to live transports without changing any API key or URL."""
        if not isinstance(payload, Mapping):
            raise ValueError("model rotation payload должен быть объектом")
        role_models = payload.get("models", {})
        fast_model = payload.get("fast")
        if not isinstance(role_models, Mapping):
            raise ValueError("models должен быть объектом role -> model config")
        applied: dict[str, list[str]] = {}
        errors: dict[str, str] = {}
        with self._state_lock:
            if self._closed:
                raise RuntimeError("runtime is closed")
            lanes = self.fanout._lanes if self.fanout is not None else {}
            for role_name, config in role_models.items():
                if not isinstance(role_name, str) or not isinstance(config, Mapping):
                    raise ValueError("Некорректная запись модели роли")
                lane = lanes.get(Role(role_name)) if role_name in {role.value for role in SLOW_ROLES} else None
                if lane is None:
                    continue
                setter = getattr(lane.seat, "set_model_candidates", None)
                if not callable(setter):
                    errors[role_name] = "Модельная роль не поддерживает горячее обновление списка моделей"
                    continue
                primary = config.get("model")
                fallbacks = config.get("fallback_models", [])
                if not isinstance(primary, str) or not isinstance(fallbacks, (list, tuple)) or any(not isinstance(item, str) for item in fallbacks):
                    raise ValueError(f"Некорректный список моделей для роли {role_name}")
                candidates = normalize_models(primary, fallbacks)
                setter(candidates)
                applied[role_name] = list(candidates)
            if fast_model is not None:
                if not isinstance(fast_model, Mapping):
                    raise ValueError("fast должен быть объектом конфигурации модели")
                primary = fast_model.get("model")
                fallbacks = fast_model.get("fallback_models", [])
                if not isinstance(primary, str) or not isinstance(fallbacks, (list, tuple)) or any(not isinstance(item, str) for item in fallbacks):
                    raise ValueError("Некорректный список моделей быстрого слоя")
                candidates = normalize_models(primary, fallbacks)
                setter = getattr(self.fast, "set_model_candidates", None)
                if callable(setter):
                    setter(candidates)
                    applied["fast"] = list(candidates)
                else:
                    errors["fast"] = "Быстрый слой не поддерживает горячее обновление списка моделей"
        return {
            "accepted": True,
            "applied": not errors,
            "models": applied,
            "errors": errors,
            "key_rotation": False,
            "message": "Списки моделей обновлены. Для всех моделей используется прежний API-ключ и прежний Base URL.",
        }

    def set_ai_enabled(self, enabled: object) -> dict[str, Any]:
        if type(enabled) is not bool:
            raise ValueError("ai_enabled должен быть логическим значением")
        with self._state_lock:
            if self._closed:
                raise RuntimeError("runtime is closed")
            if self.fanout is None:
                raise RuntimeError("Модельные роли не настроены в runtime")
            if self.ai_enabled == enabled:
                return {"accepted": True, "applied": True, "ai_enabled": self.ai_enabled, "message": "Состояние ИИ уже соответствует запросу."}
            if not enabled:
                self._mark_pending_model_files_as_seen()
                self._fast_pending.clear()
                self.ai_enabled = False
                self.fanout.set_enabled(False)
                return {
                    "accepted": True,
                    "applied": True,
                    "ai_enabled": False,
                    "in_flight_policy": "discard_on_completion",
                    "message": "ИИ приостановлен. Игра и игровой агент продолжают работать; уже отправленные запросы будут отброшены по завершении.",
                }
            self.ai_enabled = True
            self.fanout.set_enabled(True)
            self._reset_seat_retry_state(clear_signatures=True)
            self._schedule_role_requests()
            return {
                "accepted": True,
                "applied": True,
                "ai_enabled": True,
                "message": "ИИ включён. Модельные роли продолжат работу с актуального игрового снимка.",
            }

    def restart_ai(self) -> dict[str, Any]:
        with self._state_lock:
            if self._closed:
                raise RuntimeError("runtime is closed")
            if self.fanout is None:
                raise RuntimeError("Модельные роли не настроены в runtime")
            self._mark_pending_model_files_as_seen()
            self._fast_pending.clear()
            self._fast_runner.reset()
            self.ai_enabled = True
            self._reset_seat_retry_state(clear_signatures=True)
            self.fanout.restart()
            return {
                "accepted": True,
                "applied": True,
                "ai_enabled": True,
                "restart": "pending",
                "game_link_preserved": True,
                "match_id": self.observations.latest.match_id if self.observations.latest else None,
                "message": "Перезапуск ИИ запущен. Игровое соединение и текущий матч не перезапускаются; активные запросы завершатся без применения, роли создадут новые сессии.",
            }

    def handle_debug_control(self, control: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if control == "map-image":
            return self.set_map_image_enabled(payload.get("enabled"))
        if control == "ai-enabled":
            return self.set_ai_enabled(payload.get("enabled"))
        if control == "model-rotation":
            return self.update_model_rotation(payload)
        if control == "ai-restart":
            return self.restart_ai()
        raise ValueError("Неизвестная операция управления runtime")

    def _schedule_role_requests(self) -> None:
        if self.fanout is None or self._closed or not self.ai_enabled:
            return
        with self._state_lock:
            current = self.observations.latest
            if current is None or self.game_link is not None and self.game_link.menu_background:
                return
            now = time.monotonic()
            for role in sorted(self._roles, key=lambda item: (item is not Role.COMMANDER, item.value)):
                if not self._role_has_presence(role, current):
                    continue
                if self._seat_retry_after.get(role, 0.0) > now:
                    continue
                signature = self._seat_signature(role)
                if self._last_seat_signatures.get(role) != signature:
                    self.fanout.submit(role)

    def _seat_request_succeeded(self, request: SeatRequest) -> None:
        with self._state_lock:
            self._last_seat_signatures[request.role] = request.signature
            self._seat_failure_counts.pop(request.role, None)
            self._seat_retry_after.pop(request.role, None)

    def _reset_seat_retry_state(self, *, clear_signatures: bool = False) -> None:
        """Clear retry bookkeeping at one well-defined lifecycle boundary."""
        if clear_signatures:
            self._last_seat_signatures.clear()
        self._seat_failure_counts.clear()
        self._seat_retry_after.clear()

    def _seat_request_failed(self, request: SeatRequest, error: Exception) -> float:
        """Schedule retries by exception type, never by localized error text."""
        retryable = isinstance(
            error,
            (TimeoutError, ConnectionError, TransientTransportError, ModelUnavailableError),
        )
        if isinstance(error, (ProviderRejectedRequest, InvalidModelResponseError, ValueError, TypeError)):
            retryable = False
        if not retryable:
            with self._state_lock:
                self._last_seat_signatures[request.role] = request.signature
                self._seat_failure_counts.pop(request.role, None)
                self._seat_retry_after.pop(request.role, None)
            return 0.0
        with self._state_lock:
            attempts = self._seat_failure_counts.get(request.role, 0) + 1
            self._seat_failure_counts[request.role] = attempts
            base_delay = min(60.0, 2.0 ** min(attempts - 1, 6))
            delay = base_delay * random.uniform(0.8, 1.2)
            self._seat_retry_after[request.role] = time.monotonic() + delay
        return delay

    @staticmethod
    def _role_has_presence(role: Role, current: Observation) -> bool:
        if role not in {Role.AIR, Role.NAVY}:
            return True
        return any(unit.domain == role.value for unit in current.own)

    def _inactive_roles(self, current: Observation | None) -> dict[str, str]:
        if current is None:
            return {}
        return {
            role.value: f"Нет собственных подразделений домена {role.value}; запрос пропущен"
            for role in (Role.AIR, Role.NAVY)
            if role in self._roles and not self._role_has_presence(role, current)
        }

    def role_input(self, role: Role) -> dict[str, Any]:
        if role not in SLOW_ROLES:
            raise ValueError("role input is for a slow-layer seat")
        current = self.observations.latest
        game_s = current.game_s if current is not None else 0
        if role is Role.COMMANDER:
            observation = self.observations.commander_summary()
            messages = self.inbox.read_action_summaries(game_s, urgent_checkpoint=True)
            messages.extend(self.inbox.read_next_round(role, game_s))
            messages.extend(self.inbox.read_urgent(role, game_s, checkpoint_allowed=True))
            tasks = [_task_view(task) for task in self.tasks.tasks.values()]
        else:
            observation = self.observations.middle_summary(role)
            messages = self.inbox.read_next_round(role, game_s)
            messages.extend(self.inbox.read_urgent(role, game_s, checkpoint_allowed=True))
            tasks = [
                _task_view(task) for task in self.tasks.tasks.values()
                if role in {task.issuer, task.assignee}
            ]
        if observation is not None:
            unknown = [unit.summary() for unit in current.own if unit.domain == "unknown"] if current else []
            observation["unknown_domain_units"] = unknown
        map_data = self.game_link.map_data if self.game_link is not None else None
        paths = self.role_paths.get(role)
        result = {
            "role": role.value,
            "output_contract": {
                "format": "json_files" if self.compatibility_modes.get(role.value, True) else "tool_calls",
                "instruction": (
                    "Верните один JSON-объект с files и summary; не используйте Markdown."
                    if self.compatibility_modes.get(role.value, True)
                    else "Создавайте игровые файлы вызовами инструмента write_json_file; не имитируйте запись текстом."
                ),
                "allowed_paths": {
                    Role.COMMANDER: ["tasks/*.json"],
                    Role.BUILD: ["tasks/*.json", "work_orders/*.json", "production/*.json"],
                    Role.LAND: ["tasks/*.json", "production/*.json"],
                    Role.AIR: ["tasks/*.json", "production/*.json"],
                    Role.NAVY: ["tasks/*.json", "production/*.json"],
                }[role],
            },
            "facts": observation,
            "inbox": [_message_view(message) for message in messages],
            "tasks": tasks,
            "journal": self.journal.for_role(role, limit=20),
            "roster": [_squad_view(squad) for squad in self.roster.squads.values() if role is Role.COMMANDER or squad.owner is role],
            "examples": _role_examples(role),
            "predicate_guide": PREDICATE_GUIDE,
            "rules": {
                "no_task_no_game_action": True,
                "english_or_default_hold_is_rejected": True,
                "write_json_files_then_wait_for_feedback": True,
                "coordinates": "grid",
                "time": "game_seconds",
            },
        }
        if role is Role.COMMANDER and current is not None:
            spatial = _commander_spatial_brief(current, map_data)
            if spatial is not None and observation is not None:
                observation["spatial"] = spatial
        if self.user_directive:
            result["user_directive"] = self.user_directive
        if map_data is not None:
            result["map"] = _map_brief(map_data)
            if current is not None:
                builders = [unit for unit in current.own if not unit.building and unit.domain == "build"]
                if builders:
                    result["map"]["strategic_terrain"] = strategic_terrain(map_data, builders[0].point)
            if role is Role.BUILD and current is not None:
                result["map"]["local_terrain"] = local_terrain(map_data, current.own)
        if paths is not None:
            result["files"] = {
                "workbook": str(paths.workbook),
                "inbox": str(paths.inbox),
                "tasks": str(paths.tasks),
                "work_orders": str(paths.work_orders),
                "production": str(paths.production),
                "feedback": str(paths.feedback),
            }
        if paths is not None:
            atomic_write_json(paths.inbox, {"role": role.value, "game_s": game_s, "messages": result["inbox"]})
        return result

    def fast_input(self, squad_id: str) -> dict[str, Any]:
        squad = self.roster.get_squad(squad_id)
        if squad is None:
            raise KeyError(f"unknown squad: {squad_id}")
        summary = self.observations.fast_summary(set(self.roster.members(squad_id)))
        current_command = self._fast_previous.get(squad_id)
        return {
            "squad_id": squad_id,
            "task_id": squad.task_id,
            "facts": summary,
            "journal": self.journal.for_squads({squad_id}),
            "current_command": _command_view(current_command) if current_command is not None else None,
        }

    def _model_rotation_summary(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if self.fanout is not None:
            for role, lane in self.fanout._lanes.items():
                getter = getattr(lane.seat, "model_rotation_status", None)
                if callable(getter):
                    result[role.value] = getter()
        fast_transport = getattr(self.fast, "transport", None)
        getter = getattr(fast_transport, "model_rotation_status", None)
        if callable(getter):
            result["fast"] = getter()
        return result

    def summary(self) -> dict[str, Any]:
        with self._state_lock:
            current = self.observations.latest
            return {
                "match_id": current.match_id if current else None,
                "game_s": current.game_s if current else None,
                "base_seq": current.seq if current else None,
                "map_version": current.map_version if current else None,
                "tasks": {task_id: task.status.value for task_id, task in self.tasks.tasks.items()},
                "squads": {squad_id: _squad_view(squad) for squad_id, squad in self.roster.squads.items()},
                "work_orders": {order_id: self.work_orders.result(order_id).stage.value for order_id in self._order_tasks},
                "production": {plan_id: self.production.result(plan_id).stage.value for plan_id in self._production_tasks},
                "receipts": {request_id: receipt.stage.value for request_id, receipt in self.executor.receipts.items()},
                "diagnostics": {
                    "receipts": {
                        request_id: {
                            "stage": receipt.stage.value,
                            "game_s": receipt.game_s,
                            "accepted_count": receipt.accepted_count,
                            "detail": dict(receipt.detail),
                        }
                        for request_id, receipt in self.executor.receipts.items()
                    },
                    "work_orders": {
                        order_id: {
                            "stage": self.work_orders.result(order_id).stage.value,
                            "error": self.work_orders.result(order_id).error,
                        }
                        for order_id in self._order_tasks
                    },
                    "production": {
                        plan_id: {
                            "stage": self.production.result(plan_id).stage.value,
                            "error": self.production.result(plan_id).error,
                        }
                        for plan_id in self._production_tasks
                    },
                },
                "unknown_domains": [unit.summary() for unit in current.own if unit.domain == "unknown"] if current else [],
                "seats": self.fanout.status() if self.fanout is not None else {},
                "ai_enabled": self.ai_enabled,
                "model_rotation": self._model_rotation_summary(),
                "parallelism": self.fanout.parallelism_status() if self.fanout is not None else {},
                "inactive_roles": self._inactive_roles(current),
                "model_outputs": {role: dict(status) for role, status in self._model_output_status.items()},
                "fast_enabled": self.fast_enabled,
                "fast": dict(self._fast_runner.status(), reports=self._fast_reports),
                "executor_errors": list(self.executor.errors),
                "game_connected": self.game_link.connected if self.game_link is not None else False,
                "game_agent_health": self.game_link.agent_health_summary() if self.game_link is not None else None,
                "multiplayer_allowed": self.game_link.multiplayer_allowed if self.game_link is not None else None,
                "map_image_enabled": self.map_image_enabled,
                "model_event_count": len(self.model_events.recent(300)),
                "control_target": {
                    "current_team_id": (
                        current.team_id if current is not None else
                        self.game_link.control_context.get("team_id") if self.game_link is not None else None
                    ),
                    "binding": "local_player",
                    "status": self.game_link.control_context.get("status", "waiting") if self.game_link is not None else "waiting",
                    "role": self.game_link.control_context.get("role", "unknown") if self.game_link is not None else "unknown",
                    "reason": self.game_link.control_context.get("message", "Ожидается подтверждение локального игрока игры.") if self.game_link is not None else "Ожидается подключение игрового агента.",
                    "game_local_player_id": self.game_link.control_context.get("game_local_player_id") if self.game_link is not None else None,
                    "bound_player_id": self.game_link.control_context.get("bound_player_id") if self.game_link is not None else None,
                    "network_local_player_id": self.game_link.control_context.get("network_local_player_id") if self.game_link is not None else None,
                    "identity_matches": self.game_link.control_context.get("identity_matches") if self.game_link is not None else None,
                },
                "game_link_errors": list(self.game_link.errors) if self.game_link is not None else [],
                "map_path": self.game_link.map_data.get("path") if self.game_link is not None and self.game_link.map_data else None,
                "map": _dashboard_map(self.game_link.map_data, current) if self.game_link is not None and current is not None else None,
                "menu_background": self.game_link.menu_background if self.game_link is not None else False,
            }

    def _observe_running_work_orders(self, current: Observation) -> None:
        world = _work_order_world(current)
        alive = {unit.unit_id for unit in current.own}
        for order_id, task_id in list(self._order_tasks.items()):
            task = self.tasks.get(task_id)
            if task is None or task.status is not TaskStatus.RUNNING or task_id in self._cancelled_tasks:
                continue
            builders = [
                member for squad_id in task.squad_ids
                for member in self.roster.members(squad_id)
                if member in alive
            ]
            result = self.work_orders.observe(order_id, world=world, builders=builders)
            self._report_work_order(task, result)

    def _upgrade_delegations(self, current: Observation) -> tuple[Command, ...]:
        own = {unit.unit_id: unit for unit in current.own}
        commands: list[Command] = []
        for order_id, task_id in sorted(self._order_tasks.items()):
            task = self.tasks.get(task_id)
            if task is None or task.status is not TaskStatus.RUNNING or task_id in self._cancelled_tasks:
                continue
            target_ids = [
                target_id
                for target_id in self.work_orders.upgrade_targets_for_order(order_id)
                if target_id in own and not own[target_id].delegated
            ]
            if not target_ids:
                continue
            commands.append(Command(
                f"delegate-upgrade:{current.match_id}:{order_id}:{current.seq}",
                task_id,
                task.assignee,
                "delegate",
                current.game_s,
                min(task.due_game_s, current.game_s + 30),
                current.seq,
                {
                    "unit_ids": [],
                    "infrastructure_ids": target_ids,
                    "squad_ids": list(task.squad_ids),
                },
            ))
        return tuple(commands)

    def _drive_work_orders(self, current: Observation) -> tuple[WorkOrderResult, ...]:
        results: list[WorkOrderResult] = []
        world = _work_order_world(current)
        alive = {unit.unit_id for unit in current.own}
        for order_id, task_id in list(self._order_tasks.items()):
            task = self.tasks.get(task_id)
            if task is None or task.status is not TaskStatus.RUNNING or task_id in self._cancelled_tasks:
                continue
            builders = [
                member for squad_id in task.squad_ids
                for member in self.roster.members(squad_id)
                if member in alive
            ]
            result = self.work_orders.tick(
                order_id,
                builders=builders,
                game_s=current.game_s,
                base_seq=current.seq,
                world=world,
                current_layout_version=self._order_layout_versions.get(order_id, 1),
            )
            results.append(result)
            self._report_work_order(task, result)
        return tuple(results)

    def _drive_production(self, current: Observation) -> tuple[ProductionResult, ...]:
        results: list[ProductionResult] = []
        for production_id, task_id in list(self._production_tasks.items()):
            task = self.tasks.get(task_id)
            if task is None or task.status is not TaskStatus.RUNNING or task_id in self._cancelled_tasks:
                continue
            result = self.production.tick(
                production_id,
                world=current,
                game_s=current.game_s,
                base_seq=current.seq,
            )
            results.append(result)
            self._report_production(task, result)
        return tuple(results)

    def _ensure_administrative_squads(self, current: Observation) -> tuple[tuple[Assignment, ...], tuple[str, ...]]:
        self._admin_missing_tasks = set()
        assigned: list[Assignment] = []
        errors: list[str] = []
        for task in sorted(self.tasks.tasks.values(), key=lambda item: item.task_id):
            if task.status is not TaskStatus.PENDING:
                continue
            for squad_id in task.squad_ids:
                if self.roster.get_squad(squad_id) is not None:
                    continue
                candidates = sorted(
                    (
                        unit for unit in current.own
                        if unit.domain == task.assignee.value
                        and not unit.building
                        and unit.hp > 0
                        and unit.progress >= 1.0
                        and self.roster.squad_of(unit.unit_id) is None
                        and self.roster.unit_type(unit.unit_id) in {None, unit.type}
                    ),
                    key=lambda unit: str(unit.unit_id),
                )
                if not candidates:
                    self._admin_missing_tasks.add(task.task_id)
                    message = (
                        f"unknown squad {squad_id} for task {task.task_id}: no eligible unassigned "
                        f"{task.assignee.value} units; administrative grouping requires alive, complete, "
                        "non-building units in the current observation"
                    )
                    errors.append(message)
                    self._feedback(task.assignee, "<administrative-roster>", False, message, task.task_id)
                    continue
                composition: dict[str, int] = {}
                for unit in candidates:
                    composition[unit.type] = composition.get(unit.type, 0) + 1
                self.roster.create_squad(task.assignee, composition, squad_id=squad_id, priority=0)
                for unit in candidates:
                    assigned.append(self.roster.assign(
                        task.assignee,
                        squad_id,
                        {"id": unit.unit_id, "type": unit.type},
                    ))
                self.journal.publish(ActionEvent(
                    current.match_id,
                    current.seq,
                    current.game_s,
                    Role.SYSTEM,
                    "roster",
                    task.task_id,
                    f"административный отряд {squad_id} создан из явной задачи",
                    location=task.target,
                    squad_ids=(squad_id,),
                    audience=(task.issuer, task.assignee),
                    detail={"composition": composition, "unit_ids": [unit.unit_id for unit in candidates]},
                ))
                self._feedback(
                    task.assignee,
                    "<administrative-roster>",
                    True,
                    f"создан административный отряд {squad_id} для задачи {task.task_id}: {composition}",
                    task.task_id,
                )
        return tuple(assigned), tuple(errors)

    def _task_started(self, task: Task) -> bool:
        self.production.activate_task(task.task_id)
        return True

    def _report_task_changes(self, changed: Iterable[Task]) -> None:
        current = self.observations.latest
        if current is None:
            return
        for task in changed:
            if task.status in _TERMINAL_TASKS:
                self.work_orders.finish_task(task.task_id, success=task.status is TaskStatus.DONE)
            self.journal.publish(ActionEvent(
                current.match_id,
                current.seq,
                current.game_s,
                task.assignee,
                "task",
                task.task_id,
                f"задача {task.status.value}; target={task.target.as_list()}",
                location=task.target,
                squad_ids=task.squad_ids,
                audience=(task.issuer,),
            ))
            if task.assignee in _MIDDLE_ROLES:
                self.inbox.post_action_summary(
                    task.assignee,
                    task.task_id,
                    current.game_s,
                    max(current.game_s, min(task.due_game_s, current.game_s + 60)),
                    f"задача {task.task_id}",
                    task.status.value,
                    task.target,
                )

    def _report_work_order(self, task: Task, result: WorkOrderResult) -> None:
        mark = (result.stage, result.error, result.accepted_count)
        key = f"work:{result.order_id}"
        if self._result_marks.get(key) == mark:
            return
        self._result_marks[key] = mark
        self._report_execution(task, f"рабочий ордер {result.order_id}", result.stage, result.error, task.target)
        self._feedback(
            task.assignee,
            f"work_order:{result.order_id}",
            result.error is None and result.stage is not ReceiptStage.FAILED,
            result.error or f"рабочий ордер {result.order_id}: {result.stage.value}",
            task.task_id,
        )

    def _report_production(self, task: Task, result: ProductionResult) -> None:
        mark = (result.stage, result.error, tuple((item.dispatched, item.produced) for item in result.items))
        key = f"production:{result.production_id}"
        if self._result_marks.get(key) == mark:
            return
        self._result_marks[key] = mark
        self._report_execution(task, f"производственный план {result.production_id}", result.stage, result.error, task.target)
        self._feedback(
            task.assignee,
            f"production:{result.production_id}",
            result.error is None and result.stage is not ReceiptStage.FAILED,
            result.error or f"производственный план {result.production_id}: {result.stage.value}",
            task.task_id,
        )

    def _report_execution(self, task: Task, action: str, stage: ReceiptStage, error: str | None, location: Any) -> None:
        current = self.observations.latest
        if current is None:
            return
        text = stage.value if error is None else f"{stage.value}: {error}"
        self.journal.publish(ActionEvent(
            current.match_id,
            current.seq,
            current.game_s,
            task.assignee,
            "execution",
            task.task_id,
            f"{action}: {text}",
            location=location,
            squad_ids=task.squad_ids,
            audience=(task.issuer,),
        ))
        if task.assignee in _MIDDLE_ROLES:
            self.inbox.post_action_summary(
                task.assignee,
                task.task_id,
                current.game_s,
                max(current.game_s, min(task.due_game_s, current.game_s + 60)),
                action,
                text,
                location,
                Urgency.URGENT if stage is ReceiptStage.FAILED else Urgency.NORMAL,
            )

    def _drain_receipts(self) -> tuple[Receipt, ...]:
        drained: list[Receipt] = []
        while True:
            try:
                receipt = self._receipt_queue.get_nowait()
            except queue.Empty:
                break
            if self.executor.record_receipt(receipt):
                drained.append(receipt)
                self._journal_receipt(receipt)
        return tuple(drained)

    def _journal_executor_receipts(self) -> None:
        for receipt in tuple(self.executor.receipts.values()):
            self._journal_receipt(receipt)

    def _journal_receipt(self, receipt: Receipt) -> None:
        current = self.observations.latest
        command = self.executor.command_for(receipt.request_id)
        if current is None or command is None:
            return
        task = self.tasks.get(command.task_id)
        if task is None:
            return
        mark = ("receipt", receipt.request_id, receipt.stage, receipt.game_s)
        if self._result_marks.get(receipt.request_id) == mark:
            return
        self._result_marks[receipt.request_id] = mark
        self.journal.publish(ActionEvent(
            current.match_id,
            current.seq,
            receipt.game_s,
            command.actor,
            "receipt",
            command.task_id,
            f"{command.verb} {receipt.request_id}: {receipt.stage.value}",
            location=task.target,
            squad_ids=task.squad_ids,
            audience=(task.issuer,),
            detail=dict(receipt.detail),
        ))

    def _validate_task_envelope(self, value: Any, actor: Role) -> None:
        items = _collection_items(value, "tasks")
        current = self.observations.latest
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("issuer") != actor.value:
                raise PermissionError("task issuer must be the role that wrote the file")
            if item.get("assignee") not in {role.value for role in _MIDDLE_ROLES}:
                raise ValueError("task assignee must be an explicit middle-layer role")
            created = item.get("created_game_s")
            due = item.get("due_game_s")
            if type(created) is int and type(due) is int and due - created < 300:
                raise ValueError("slow-layer tasks require at least 300 game seconds; revise the time window")
            squad_ids = item.get("squad_ids", [])
            if isinstance(squad_ids, (list, tuple)):
                for squad_id in squad_ids:
                    squad = self.roster.get_squad(squad_id) if isinstance(squad_id, str) else None
                    occupied_by = squad.task_id if squad is not None else None
                    existing = self.tasks.get(occupied_by) if occupied_by else None
                    if occupied_by and occupied_by != item.get("task_id") and (
                        existing is None or existing.status not in _TERMINAL_TASKS
                    ):
                        raise ValueError(
                            f"squad {squad_id} is already occupied by {occupied_by}; execute that task or choose another squad"
                        )
            for field_name in ("success", "failure", "start_when"):
                predicates = item.get(field_name, [])
                if not isinstance(predicates, (list, tuple)):
                    continue
                for predicate in predicates:
                    if not isinstance(predicate, dict):
                        continue
                    name = predicate.get("name")
                    if isinstance(name, str) and name.lower() not in SUPPORTED_PREDICATES:
                        raise ValueError(
                            f"unsupported predicate {name}; choose a supported observable predicate from predicate_guide"
                        )
            base_seq = item.get("base_seq")
            if current is not None and type(base_seq) is int and base_seq > current.seq:
                raise ValueError("task uses a future base_seq")
            if current is not None and item.get("map_version") != current.map_version:
                raise ValueError("task uses a stale or unknown map_version")

    def _validate_work_order_envelope(self, value: Any, actor: Role) -> None:
        if actor is not Role.BUILD:
            raise PermissionError("only the build role may write build work orders")
        if not isinstance(value, dict) or value.get("issuer") != Role.BUILD.value:
            raise PermissionError("work order issuer must be build")
        self._validate_execution_basis(value, Role.BUILD)

    def _validate_production_envelope(self, value: Any, actor: Role) -> None:
        if actor not in _MIDDLE_ROLES:
            raise PermissionError("only a middle role may write production")
        if not isinstance(value, dict) or value.get("issuer") != actor.value:
            raise PermissionError("production issuer must be the role that wrote the file")
        self._validate_execution_basis(value, actor)

    def _validate_execution_basis(self, value: Mapping[str, Any], assignee: Role) -> None:
        current = self.observations.latest
        if current is None:
            raise ValueError("observation_required before accepting execution files")
        created = value.get("created_game_s")
        valid_until = value.get("valid_until_s")
        if type(created) is int and type(valid_until) is int and valid_until - created < 300:
            raise ValueError("slow-layer execution requires at least 300 game seconds; revise the time window")
        if type(value.get("base_seq")) is int and value["base_seq"] > current.seq:
            raise ValueError("execution file uses a future base_seq")
        task = self.tasks.get(str(value.get("task_id")))
        if task is None:
            raise ValueError("execution file references an unknown task")
        if task.assignee is not assignee:
            raise PermissionError("execution file task belongs to another role")
        if task.status in _TERMINAL_TASKS or task.task_id in self._cancelled_tasks:
            raise ValueError("execution file references a terminal or cancelled task")
        if type(value.get("valid_until_s")) is int and current.game_s > value["valid_until_s"]:
            raise ValueError("execution file has expired")

    def _scan_role_files(self) -> tuple[str, ...]:
        errors: list[str] = []
        commit_roles = set(self._commit_ready) if self.fanout is not None else set(self.role_paths)
        for role, paths in self.role_paths.items():
            if role not in commit_roles:
                continue
            for kind, directory in (("tasks", paths.tasks), ("work_orders", paths.work_orders), ("production", paths.production)):
                try:
                    files = sorted(directory.glob("*.json"))
                except OSError as exc:
                    errors.append(str(exc))
                    continue
                for path in files:
                    try:
                        raw = path.read_bytes()
                    except OSError as exc:
                        errors.append(str(exc))
                        continue
                    digest = hashlib.sha256(raw).hexdigest()
                    if self._file_fingerprints.get(path) == digest:
                        continue
                    self._file_fingerprints[path] = digest
                    try:
                        if kind == "tasks":
                            report = self.load_tasks(raw, actor=role, source=str(path))
                            failed = not report.ok
                            detail = "; ".join(str(error) for error in report.errors)
                        elif kind == "work_orders":
                            result = self.load_work_order(raw, actor=role, source=str(path))
                            failed = result.stage is ReceiptStage.FAILED
                            detail = result.error or ""
                        else:
                            result = self.load_production(raw, actor=role, source=str(path))
                            failed = result.stage is ReceiptStage.FAILED
                            detail = result.error or ""
                        if failed:
                            errors.append(f"{path}: {detail}")
                    except Exception as exc:
                        message = f"{path}: isolated model-file error: {exc}"
                        errors.append(message)
                        self._feedback(role, str(path), False, message)
        self._commit_ready.difference_update(commit_roles)
        return tuple(errors)

    def _prepare_role_files(self) -> None:
        assert self.work_root is not None
        for role in self._roles:
            root = self.work_root / "roles" / role.value
            paths = RolePaths(
                root,
                root / "workbook.json",
                root / "inbox.json",
                root / "tasks",
                root / "work_orders",
                root / "production",
                root / "examples.json",
                root / "feedback.jsonl",
                root / "replies",
            )
            for directory in (paths.root, paths.tasks, paths.work_orders, paths.production, paths.replies):
                directory.mkdir(parents=True, exist_ok=True)
            self.role_paths[role] = paths
            if not paths.workbook.exists():
                atomic_write_json(paths.workbook, {"role": role.value, "session_id": None, "status": "created"})
            if not paths.inbox.exists():
                atomic_write_json(paths.inbox, {"role": role.value, "messages": []})
            atomic_write_json(paths.examples, _role_examples(role))
            (paths.root / "AGENTS.md").write_text(_role_agents(role), encoding="utf-8")

    def _seat_reply(self, role: Role, text: str | SeatReply) -> None:
        paths = self.role_paths.get(role)
        if paths is None:
            return
        reply = text if isinstance(text, SeatReply) else None
        reply_text = reply.text if reply is not None else str(text)
        reply_id = f"{time.time_ns()}-{uuid.uuid4().hex}.txt"
        (paths.replies / reply_id).write_text(reply_text, encoding="utf-8")
        written: list[str] = list(reply.written_files) if reply is not None else []
        output_error: str | None = None
        payload: dict[str, Any] = {"files": [], "summary": reply_text if reply is not None and reply.stop_reason == "tool_calls_completed" else ""}
        try:
            if reply is not None and reply.stop_reason == "tool_calls_completed":
                pass  # Tool calls have already written validated JSON files in this role's workspace.
            else:
                payload = _decode_model_file_response(reply_text) if reply_text.strip() else {"files": []}
            allowed = {
                Role.COMMANDER: {"tasks"},
                Role.BUILD: {"tasks", "work_orders", "production"},
                Role.LAND: {"tasks", "production"},
                Role.AIR: {"tasks", "production"},
                Role.NAVY: {"tasks", "production"},
            }[role]
            files = payload.get("files")
            if not isinstance(files, list):
                raise ValueError("поле files должно быть массивом")
            if len(files) > 30:
                raise ValueError("за один ответ разрешено не более 30 файлов")
            for item in files:
                if not isinstance(item, dict) or set(item) != {"path", "content"}:
                    raise ValueError("каждый элемент files должен содержать только path и content")
                relative = item["path"]
                if not isinstance(relative, str) or "\\" in relative:
                    raise ValueError("путь файла должен быть относительным POSIX-путём")
                parts = relative.split("/")
                if len(parts) != 2 or parts[0] not in allowed or parts[1] in {"", ".", ".."} or not parts[1].endswith(".json"):
                    raise ValueError(f"роль {role.value} не может записывать файл {relative!r}")
                if not isinstance(item["content"], dict):
                    raise ValueError(f"содержимое {relative} должно быть JSON-объектом")
                directory = {"tasks": paths.tasks, "work_orders": paths.work_orders, "production": paths.production}[parts[0]]
                target = directory / parts[1]
                if target.is_symlink() or target.resolve().parent != directory.resolve():
                    raise ValueError(f"запись по небезопасному пути запрещена: {relative!r}")
                atomic_write_json(target, item["content"])
                written.append(relative)
            with self._state_lock:
                self._commit_ready.add(role)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            output_error = f"Ответ роли {role.value} не содержит исполнимого JSON-пакета: {exc}"
            # Keep ACP/manual file workflows compatible: a reply still closes the round,
            # and any files written through its native filesystem tools are scanned.
            with self._state_lock:
                self._commit_ready.add(role)
        status = self.fanout.status().get(role.value, {}) if self.fanout is not None else {}
        with self._state_lock:
            self._model_output_status[role.value] = {
                "written_files": list(written),
                "output_error": output_error,
                "summary": payload.get("summary", "") if output_error is None else "",
                "output_mode": "tool_calls" if reply is not None and reply.stop_reason == "tool_calls_completed" else "compatibility_json",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        atomic_write_json(paths.root / "seat_status.json", {
            "role": role.value,
            "session_id": status.get("session_id"),
            "status": "active" if status.get("started") else "offline",
            "last_reply": reply_text[-4000:],
            "written_files": written,
            "output_error": output_error,
            "completed": status.get("completed", 0),
            "failed": status.get("failed", 0),
            "last_error": status.get("last_error"),
        })

    def _feedback(self, recipient: Role, source: str, ok: bool, text: str, task_id: str | None = None) -> None:
        current = self.observations.latest
        game_s = current.game_s if current is not None else 0
        task_key = task_id or "file-feedback"
        task = self.tasks.get(task_key)
        revision = task.revision if task is not None else 0
        mark = (
            current.match_id if current is not None else None,
            recipient.value,
            task_key,
            revision,
            text,
        )
        if mark in self._feedback_marks:
            return
        self._feedback_marks.add(mark)
        paths = self.role_paths.get(recipient)
        record = {
            "game_s": game_s,
            "source": source,
            "ok": ok,
            "task_id": task_key,
            "revision": revision,
            "text": text,
        }
        if paths is not None:
            append_jsonl(paths.feedback, record)
        self.inbox.post(InboxMessage(
            f"feedback-{uuid.uuid4().hex}",
            Role.SYSTEM,
            recipient,
            task_key,
            game_s,
            game_s + 60,
            text,
            Urgency.NORMAL if ok else Urgency.URGENT,
        ))

    def _report_unknown_domains(self, report: ReconcileReport) -> None:
        current = self.observations.latest
        if current is None:
            return
        for unit in report.unknown_domains:
            key = (current.match_id, unit.unit_id, unit.type)
            if key in self._unknown_reported:
                continue
            self._unknown_reported.add(key)
            text = f"unknown domain for unit {unit.unit_id} type {unit.type}; left unassigned"
            self.journal.publish(ActionEvent(
                current.match_id,
                current.seq,
                current.game_s,
                Role.SYSTEM,
                "observation_warning",
                "observation",
                text,
                location=unit.point,
                audience=(Role.COMMANDER,),
                detail={"unit_id": unit.unit_id, "unit_type": unit.type, "domain": "unknown"},
            ))
            self._feedback(Role.COMMANDER, "observation", False, text, "observation")

    def _base_seq(self) -> int:
        current = self.observations.latest
        return current.seq if current is not None else 0

    def _game_clock(self) -> int | None:
        current = self.observations.latest
        return current.game_s if current is not None else None

    def _require_main_thread(self) -> None:
        if threading.get_ident() != self._main_thread_id:
            raise RuntimeError("game commands and runtime ticks must use the controller main thread")


Runtime = RTSRuntime
RuntimeController = RTSRuntime
IndependentSeatScheduler = SeatFanout


def _decode_model_file_response(text: str) -> dict[str, Any]:
    """Decode the explicit JSON file-write protocol used by stateless API seats."""
    if not isinstance(text, str):
        raise ValueError("ответ модели должен быть текстом")
    candidate = text.strip()
    if candidate.startswith("```json"):
        candidate = candidate[7:]
        if candidate.endswith("```"):
            candidate = candidate[:-3].strip()
    elif candidate.startswith("```"):
        candidate = candidate[3:]
        if candidate.endswith("```"):
            candidate = candidate[:-3].strip()
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError("ожидается один JSON-объект без поясняющего текста") from exc
    if not isinstance(value, dict) or set(value) - {"files", "summary"}:
        raise ValueError("корневой объект должен содержать только files и необязательное summary")
    if "files" not in value:
        raise ValueError("в ответе отсутствует files")
    if "summary" in value and not isinstance(value["summary"], str):
        raise ValueError("summary должен быть строкой")
    return value


def _decode_json(payload: Any) -> Any:
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        return json.loads(payload)
    return payload


def _collection_items(value: Any, name: str) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict) and name in value:
        if set(value) != {name} or not isinstance(value[name], list):
            raise ValueError(f"{name} collection must contain only a {name} array")
        return value[name]
    return [value]


def _order_identity(payload: Any) -> tuple[str, str]:
    try:
        value = _decode_json(payload)
    except Exception:
        value = None
    if isinstance(value, dict):
        return str(value.get("order_id", "<invalid>")), str(value.get("request_id", "<invalid>"))
    return "<invalid>", "<invalid>"


def _invalid_production(payload: Any, error: str) -> ProductionResult:
    try:
        value = _decode_json(payload)
    except Exception:
        value = None
    value = value if isinstance(value, dict) else {}
    return ProductionResult(
        str(value.get("production_id", "<invalid>")),
        str(value.get("request_id", "<invalid>")),
        str(value.get("task_id", "<invalid>")),
        str(value.get("squad_id", "<invalid>")),
        ReceiptStage.FAILED,
        error=error,
    )


def _merge_reconcile(first: ReconcileReport, second: ReconcileReport) -> ReconcileReport:
    assigned = {item.unit_id: item for item in first.assigned + second.assigned}
    skipped = dict(first.skipped)
    skipped.update(second.skipped)
    unknown = {unit.unit_id: unit for unit in first.unknown_domains + second.unknown_domains}
    return ReconcileReport(
        tuple(assigned.values()),
        tuple(dict.fromkeys(first.removed + second.removed)),
        MappingProxyType(skipped),
        tuple(unknown.values()),
    )


def _work_order_world(observation: Observation) -> dict[str, Any]:
    own = []
    for unit in observation.own:
        value = unit.summary()
        value.pop("building")
        value["x"], value["y"] = unit.point.x, unit.point.y
        value["bld"] = unit.building
        value["prog"] = unit.progress
        own.append(value)
    return {"own": own}


def _task_view(task: Task) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "issuer": task.issuer.value,
        "assignee": task.assignee.value,
        "status": task.status.value,
        "created_game_s": task.created_game_s,
        "start_game_s": task.start_game_s,
        "due_game_s": task.due_game_s,
        "target": task.target.as_list(),
        "area": [task.area.left, task.area.top, task.area.right, task.area.bottom],
        "success": [{"name": predicate.name, "args": list(predicate.args)} for predicate in task.success],
        "failure": [{"name": predicate.name, "args": list(predicate.args)} for predicate in task.failure],
        "squad_ids": list(task.squad_ids),
        "base_seq": task.base_seq,
        "map_version": task.map_version,
        "revision": task.revision,
        "kind": task.kind,
        "fast_enabled": task.fast_enabled,
    }


def _command_view(command: Command) -> dict[str, Any]:
    return {
        "request_id": command.request_id,
        "task_id": command.task_id,
        "actor": command.actor.value,
        "verb": command.verb,
        "created_game_s": command.created_game_s,
        "valid_until_s": command.valid_until_s,
        "base_seq": command.base_seq,
        "payload": command.payload,
    }


def _squad_view(squad: Any) -> dict[str, Any]:
    return {
        "squad_id": squad.squad_id,
        "owner": squad.owner.value,
        "composition": dict(squad.composition),
        "priority": squad.priority,
        "members": list(squad.members),
        "task_id": squad.task_id,
    }


def _message_view(message: InboxMessage) -> dict[str, Any]:
    return {
        "message_id": message.message_id,
        "sender": message.sender.value,
        "recipient": message.recipient.value,
        "task_id": message.task_id,
        "game_s": message.game_s,
        "valid_until_s": message.valid_until_s,
        "text": message.text,
        "urgency": message.urgency.value,
        "location": message.location.as_list() if message.location else None,
    }


def _fast_team_summary(squad_id: str, task: Task, summary: Mapping[str, Any]) -> str:
    compact = {
        "squad_id": squad_id,
        "objective": task.target.as_list(),
        "due_game_s": task.due_game_s,
        "own": summary.get("own", []),
        "visible_enemies": summary.get("visible_enemies", []),
    }
    encoded = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) <= 1200:
        return encoded
    compact["visible_enemies"] = [
        {"id": unit["id"], "type": unit["type"], "grid": unit["grid"]}
        for unit in compact["visible_enemies"]
    ]
    compact["own"] = [
        {"id": unit["id"], "type": unit["type"], "grid": unit["grid"]}
        for unit in compact["own"]
    ]
    encoded = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) <= 1200:
        return encoded
    return json.dumps({
        "squad_id": squad_id,
        "objective": task.target.as_list(),
        "own_unit_ids": [unit["id"] for unit in summary.get("own", [])],
        "enemy_unit_ids": [unit["id"] for unit in summary.get("visible_enemies", [])],
    }, separators=(",", ":"))


def _dashboard_map(map_data: Mapping[str, Any] | None, current: Observation | None) -> dict[str, Any] | None:
    if not isinstance(map_data, Mapping) or current is None:
        return None
    if map_data.get("match_id") != current.match_id:
        return None
    width, height, rows = map_data.get("width"), map_data.get("height"), map_data.get("rows")
    if type(width) is not int or type(height) is not int or width < 1 or height < 1:
        return None
    if width * height > 1_000_000 or not isinstance(rows, list) or len(rows) != height:
        return None
    if any(not isinstance(row, str) or len(row) != width for row in rows):
        return None
    def unit_view(unit: UnitObservation) -> dict[str, Any]:
        return {
            "id": unit.unit_id, "type": unit.type, "domain": unit.domain,
            "x": unit.point.x, "y": unit.point.y, "building": unit.building,
            "hp_ratio": round(unit.hp / unit.max_hp, 3),
        }
    resources = []
    raw_resources = map_data.get("resources", [])
    if not isinstance(raw_resources, (list, tuple)):
        raw_resources = []
    for item in raw_resources:
        if not isinstance(item, Mapping):
            continue
        x, y = item.get("x"), item.get("y")
        if type(x) is int and type(y) is int and 0 <= x < width and 0 <= y < height:
            resources.append([x, y])
    return {
        "match_id": current.match_id, "seq": current.seq, "game_s": current.game_s,
        "map_version": current.map_version, "path": str(map_data.get("path") or ""),
        "width": width, "height": height, "rows": rows,
        "legend": dict(map_data.get("legend")) if isinstance(map_data.get("legend"), Mapping) else {},
        "resources": resources,
        "own": [unit_view(unit) for unit in current.own if 0 <= unit.point.x < width and 0 <= unit.point.y < height],
        "allies": [unit_view(unit) for unit in current.allies if 0 <= unit.point.x < width and 0 <= unit.point.y < height],
        "enemies": [unit_view(unit) for unit in current.enemies if 0 <= unit.point.x < width and 0 <= unit.point.y < height],
    }


def _map_brief(map_data: Mapping[str, Any]) -> dict[str, Any]:
    resources = sorted(
        GridPoint.from_value([item["x"], item["y"]]).as_list()
        for item in map_data.get("resources", [])
    )
    return {
        "width": map_data["width"],
        "height": map_data["height"],
        "resource_cells": resources,
        "terrain_note": "строки рельефа не включены; не делайте выводов о проходимости из этого краткого перечня ресурсов",
    }


def _position_bucket(point: GridPoint, size: int = 8) -> tuple[int, int]:
    """Coarsen movement triggers so one-cell pathing does not spam model calls."""
    return point.x // size, point.y // size


def _progress_band(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, min(10, round(float(value) * 10)))


def _commander_spatial_brief(
    current: Observation,
    map_data: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(map_data, Mapping) or map_data.get("match_id") != current.match_id:
        return None
    width, height = map_data.get("width"), map_data.get("height")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        return None

    columns = rows = 4
    sectors: dict[tuple[int, int], dict[str, Any]] = {}

    def sector_for(point: GridPoint) -> tuple[int, int] | None:
        if not (0 <= point.x < width and 0 <= point.y < height):
            return None
        return min(columns - 1, point.x * columns // width), min(rows - 1, point.y * rows // height)

    for group_name, units in (("own", current.own), ("allies", current.allies), ("visible_enemies", current.enemies)):
        for unit in units:
            key = sector_for(unit.point)
            if key is None:
                continue
            sector = sectors.setdefault(key, {
                "own": {"total": 0, "by_domain": {}, "buildings": 0},
                "allies": {"total": 0, "by_domain": {}},
                "visible_enemies": {"total": 0, "by_type": {}},
            })
            if group_name == "visible_enemies":
                bucket = sector["visible_enemies"]
                bucket["total"] += 1
                bucket["by_type"][unit.type] = bucket["by_type"].get(unit.type, 0) + 1
            else:
                bucket = sector[group_name]
                bucket["total"] += 1
                bucket["by_domain"][unit.domain] = bucket["by_domain"].get(unit.domain, 0) + 1
                if group_name == "own" and unit.building:
                    bucket["buildings"] += 1

    result = []
    for (column, row), values in sorted(sectors.items(), key=lambda item: (item[0][1], item[0][0])):
        if not any(group["total"] for group in values.values()):
            continue
        left, right = column * width // columns, (column + 1) * width // columns
        top, bottom = row * height // rows, (row + 1) * height // rows
        result.append({
            "id": f"{chr(65 + column)}{row + 1}",
            "bounds": {"left": left, "top": top, "right": right, "bottom": bottom},
            **values,
        })
    return {
        "grid": {"columns": columns, "rows": rows},
        "note": "Показаны только свои силы, союзники и обнаруженные противники; пустой сектор не доказывает отсутствие скрытых врагов.",
        "sectors": result,
    }


def _prompt_context_counts(context: Mapping[str, Any]) -> dict[str, int]:
    """Count major prompt collections before JSON encoding; avoid reparsing the prompt."""
    counts: dict[str, int] = {}
    facts = context.get("facts")
    if isinstance(facts, Mapping):
        for key in (
            "own", "allies", "visible_enemies", "production_facilities",
            "unknown_domain_units",
        ):
            value = facts.get(key)
            if isinstance(value, (list, tuple)):
                counts[f"facts.{key}"] = len(value)
        changes = facts.get("changes")
        if isinstance(changes, Mapping):
            for key, value in changes.items():
                if isinstance(value, (list, tuple)):
                    counts[f"facts.changes.{key}"] = len(value)
        spatial = facts.get("spatial")
        if isinstance(spatial, Mapping) and isinstance(spatial.get("sectors"), (list, tuple)):
            counts["facts.spatial.sectors"] = len(spatial["sectors"])

    for key in ("tasks", "inbox", "journal", "roster"):
        value = context.get(key)
        if isinstance(value, (list, tuple)):
            counts[key] = len(value)
    return counts


@lru_cache(maxsize=5)
def _role_agents(role: Role) -> str:
    labels = {
        Role.COMMANDER: "Главнокомандующий",
        Role.LAND: "Средний уровень: армия",
        Role.BUILD: "Средний уровень: строительство",
        Role.AIR: "Средний уровень: авиация",
        Role.NAVY: "Средний уровень: флот",
    }
    permissions = {
        Role.COMMANDER: "`tasks/*.json`",
        Role.BUILD: "`tasks/*.json`, `work_orders/*.json`, `production/*.json`",
        Role.LAND: "`tasks/*.json`, `production/*.json`",
        Role.AIR: "`tasks/*.json`, `production/*.json`",
        Role.NAVY: "`tasks/*.json`, `production/*.json`",
    }
    if role is Role.COMMANDER:
        autonomy = "Без задач нельзя производить игровые действия; вы выражаете командные намерения только через tasks."
    else:
        autonomy = "Без задач нельзя производить игровые действия; в рамках указанных полномочий вы можете самостоятельно создавать или изменять задачи, не дожидаясь утверждения каждого пункта главнокомандующим."
    return f"""# Должностная дисциплина: {labels[role]}

- Каждый раунд опирайтесь только на `facts`, `inbox`, `tasks`, `journal`, `roster`, `examples` из prompt текущего раунда; запрещено искать или читать старые запуски, проектные документы, исходный код или каталоги других ролей.
- Права на файлы: писать можно только {permissions[role]} в текущем каталоге.
- {autonomy}
- Когда нужно действие, пишите JSON-файлы с разрешёнными именами в каталоге своей роли; отвечайте только после записи всех файлов раунда — до ответа содержимое считается черновиком и не исполняется; в ответе лишь кратко перечислите записанное, сам ответ не является задачей или рабочим ордером.
- `target` нового рабочего ордера — клетка левого верхнего угла фактической площади застройки; из `action_details` строительной единицы возьмите настоящие `target_type` и `footprint` для этого действия, `building` должен совпадать с `target_type`, `footprint` скопируйте из реального `[w,h]`, угадывать запрещено. Сверяйте локальный рельеф и реальную площадь постройки клетка за клеткой: морской завод должен полностью находиться в воде, сухопутный завод — полностью на пригодной для застройки земле.
- Все значения игрового времени и версий (`base_seq`, `map_version` и т.п.) берите только из текущих `facts`, не переносите их из примеров или прошлых раундов.
- Запись в медленном слое может занять десятки секунд; для несрочных задач, ордеров и производства закладывайте не менее 300 игровых секунд, а при долгой дороге или стройке — ещё больше; не сокращайте срок из-за коротких примеров.
- В задаче должны быть указаны координаты целевой клетки и наблюдаемые критерии успеха; при изменении задачи с тем же `task_id` увеличивайте `revision` на 1.
- Используйте только условия успеха и неудачи, перечисленные в `predicate_guide` текущего раунда, не придумывайте собственных названий; когда требуются действия единиц, обязательно указывайте исполняющие отряды в `squad_ids`.
- Один отряд одновременно выполняет только одну задачу; несколько построек записывайте по порядку в один рабочий ордер, не создавайте параллельно несколько задач, занимающих один и тот же отряд.
- Быстрый слой отвечает только за бой: включать его можно, лишь когда в задаче явно указаны `kind: \"combat\"` и `fast_enabled: true`; для производства, сбора и обычных перемещений он запрещён. Строительная роль может производить только строительные, монтажные или транспортно-обеспечивающие единицы; боевые рода войск относятся к соответствующим средним ролям.
- Если главнокомандующий назначил вашей роли задачу, выполняйте её в первую очередь; в файлах исполнения используйте именно этот `task_id`, не создавайте дублирующую задачу. Если в условии успеха указан номер ордера, `order_id` должен совпадать.
- Производство единиц записывается только в `production/*.json`; `work_orders/*.json` используется только для строительства зданий, модернизации существующих зданий или их утилизации. Проваленные или завершённые задачи нельзя возрождать — для новых действий берите новый `task_id`.
- Каждый пункт ордера `upgrade` должен явно содержать: `kind` равный `upgrade`, `target_unit_id` (id существующего здания), `target` (текущая клетка здания), `footprint` (текущая площадь), `action` (id действия модернизации этого здания) и `building` (тип здания после модернизации). builders из отряда задачи — лишь строительная бригада, отвечающая за ордер; само действие выбирает только `target_unit_id`; нельзя строить заново, выбирать цель автоматически или перемещать её.
- Квитанция `accepted` у ордера `upgrade` не означает завершения; ордер можно завершить, только убедившись, что тот же `target_unit_id` на прежних `target` и `footprint` превратился в указанное `building` и прогресс постройки достиг 1.
- Экстрактор должен выбираться по точным ресурсным клеткам из `map.resource_cells` текущего раунда; если данных о ресурсах нет, не угадывайте месторождения и не считайте обычные пустые клетки ресурсами.
- Не выдумывайте файлы исполнения `work_orders` или `production` для задач в ожидании; `examples` показывают только формат, примерные значения — не факты, копировать их запрещено.
- После приёма задач или файлов исполнения проверяйте `feedback` и последующие статусы задач; `accepted` означает лишь принятие, а не завершение.
"""


def _role_examples(role: Role) -> dict[str, Any]:
    task = {
        "task_id": f"{role.value}-task-1",
        "issuer": role.value,
        "assignee": Role.BUILD.value if role is Role.COMMANDER else role.value,
        "created_game_s": 10,
        "start_game_s": 10,
        "due_game_s": 360,
        "target": [4, 5],
        "area": {"left": 0, "top": 0, "right": 20, "bottom": 20},
        "success": [{"name": "work_order_observed_done", "args": ["order-1"]}] if role in {Role.COMMANDER, Role.BUILD} else [{"name": "arrived", "args": [f"{role.value[0].upper()}1", "4", "5", "1"]}],
        "failure": [],
        "squad_ids": ["B1"] if role in {Role.COMMANDER, Role.BUILD} else [f"{role.value[0].upper()}1"],
        "base_seq": 1,
        "map_version": 1,
        "revision": 1,
    }
    result = {"task": task, "note": "Замените каждое примерное значение явными текущими боевыми фактами."}
    if role in {Role.COMMANDER, Role.BUILD}:
        result["work_order"] = {
            "order_id": "order-1",
            "request_id": "request-order-1",
            "task_id": task["task_id"],
            "issuer": "build",
            "created_game_s": 10,
            "valid_until_s": 360,
            "base_seq": 1,
            "layout_version": 1,
            "items": [{
                "item_id": "item-1",
                "kind": "build",
                "action": "b_turret",
                "building": "turret",
                "target": [4, 5],
                "footprint": [1, 1],
            }],
        }
        if role is Role.COMMANDER:
            result["work_order"]["issuer"] = "build (этот файл может писать только строительная роль)"
            result["work_order"] = {"written_by": "build", "schema": "Смотрите примеры строительной роли; главнокомандующий пишет только задачи."}
    if role is not Role.COMMANDER:
        result["production"] = {
            "production_id": "production-1",
            "request_id": "request-production-1",
            "task_id": task["task_id"],
            "issuer": role.value,
            "squad_id": task["squad_ids"][0],
            "composition": {"tank": 2},
            "priority": 10,
            "created_game_s": 10,
            "valid_until_s": 360,
            "base_seq": 1,
            "items": [{
                "item_id": "tank-1",
                "factory": 10,
                "action": "s_tank",
                "unit_type": "tank",
                "count": 2,
            }],
            "revision": 1,
        }
    return result
