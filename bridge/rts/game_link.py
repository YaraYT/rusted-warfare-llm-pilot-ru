from __future__ import annotations

import hashlib
import json
import socket
import threading
import time
from collections import deque
from typing import Any, Callable, Mapping

from .contracts import Command, GridPoint, Receipt, ReceiptStage
from .observations import Observation, ObservationStore, UnitObservation


class GameLink:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 41234,
        *,
        domain_overrides: Mapping[str, str] | None = None,
        allow_multiplayer: bool | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.domain_overrides = dict(domain_overrides or {})
        self.expected_multiplayer = allow_multiplayer
        self.multiplayer_allowed: bool | None = None
        self.control_context: dict[str, Any] = {
            "status": "waiting",
            "source": "local_player",
            "role": "unknown",
            "team_id": None,
            "reason": "awaiting_match",
            "message": "Ожидается подтверждение локального игрока игры.",
        }
        self.observations = ObservationStore()
        self.map_data: dict[str, Any] | None = None
        self.menu_background = False
        self.receipts: dict[str, Receipt] = {}
        self.errors: deque[str] = deque(maxlen=50)
        self.on_receipt: Callable[[Receipt], Any] | None = None
        self._socket: socket.socket | None = None
        self._reader_file: Any = None
        self._reader: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._condition = threading.Condition()
        self._closed = False
        self._match_id: str | None = None
        self._map_hash: str | None = None
        self._map_version = 0

    @property
    def connected(self) -> bool:
        return self._socket is not None and not self._closed

    @property
    def match_id(self) -> str | None:
        return self._match_id

    @property
    def map_version(self) -> int:
        return self._map_version

    def start(self, timeout_s: float = 5.0) -> None:
        if self._socket is not None:
            return
        if timeout_s <= 0:
            raise ValueError("timeout must be positive")
        try:
            sock = socket.create_connection((self.host, self.port), timeout=timeout_s)
            sock.settimeout(timeout_s)
            reader = sock.makefile("r", encoding="utf-8", newline="\n")
            self._socket = sock
            self._reader_file = reader
            line = reader.readline(65537)
            if not line or len(line) > 65536:
                raise RuntimeError("invalid agent handshake")
            hello = json.loads(line)
            if (
                hello.get("type") != "hello"
                or hello.get("protocol") != 2
                or hello.get("time_unit") != "game_seconds"
                or hello.get("coordinate_unit") != "grid"
                or (self.expected_multiplayer is not None and not isinstance(hello.get("multiplayer_allowed"), bool))
            ):
                raise RuntimeError("refusing to connect to an old or incompatible agent")
            self.multiplayer_allowed = hello.get("multiplayer_allowed")
            if self.expected_multiplayer is not None and self.multiplayer_allowed != self.expected_multiplayer:
                expected = "разрешён" if self.expected_multiplayer else "запрещён"
                actual = "разрешён" if self.multiplayer_allowed else "запрещён"
                raise RuntimeError(
                    f"режим мультиплеера агента ({actual}) не совпадает с конфигурацией ({expected}). "
                    "Полностью закройте Rusted Warfare и запустите контроллер заново, чтобы внедрить агент с нужным разрешением."
                )
            sock.settimeout(None)
            self._closed = False
        except Exception:
            self._close_socket()
            raise
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="rts-game-link")
        self._reader.start()

    def send(self, command: Command) -> Receipt | None:
        if not isinstance(command, Command):
            raise TypeError("game link accepts only contracts.Command")
        if self._socket is None or self._closed:
            raise RuntimeError("game link is not connected")
        if not self._match_id:
            raise RuntimeError("no active match")
        context = self.control_context
        if context.get("status") != "active" or context.get("match_id") != self._match_id:
            raise RuntimeError("game commands are blocked until the local-player identity is confirmed")
        if context.get("team_id") is None:
            raise RuntimeError("game commands are blocked because the local-player team is unknown")
        payload = self._command_payload(command)
        line = json.dumps({
            "type": "command",
            "request_id": command.request_id,
            "task_id": command.task_id,
            "actor": command.actor.value,
            "verb": command.verb,
            "created_game_s": command.created_game_s,
            "valid_until": command.valid_until_s,
            "base_seq": command.base_seq,
            "match_id": self._match_id,
            "payload": payload,
        }, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            self._socket.sendall(line.encode("utf-8"))
        return None

    def wait_for_update(self, timeout_s: float = 1.0) -> bool:
        with self._condition:
            return self._condition.wait(timeout=timeout_s)

    def stop(self) -> None:
        self._closed = True
        self._close_socket()
        if self._reader is not None:
            self._reader.join(timeout=2)
            self._reader = None

    def _close_socket(self) -> None:
        sock = self._socket
        reader = self._reader_file
        self._socket = None
        self._reader_file = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        if reader is not None:
            try:
                reader.close()
            except OSError:
                pass

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                line = self._reader_file.readline(65537)
                if not line:
                    break
                if len(line) > 65536:
                    self._error("oversize_agent_message")
                    continue
                try:
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        raise ValueError("agent message must be an object")
                    self._dispatch(message)
                except (ValueError, TypeError, KeyError) as exc:
                    self._error(f"invalid_agent_message: {exc}")
        except (OSError, ValueError) as exc:
            if not self._closed:
                self._error(f"game_link_closed: {exc}")
        finally:
            self._closed = True
            with self._condition:
                self._condition.notify_all()

    def _dispatch(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "match":
            self._match_id = _required_string(message, "match_id")
            self.observations.clear()
            self.control_context = {
                "status": "waiting",
                "source": "local_player",
                "role": "unknown",
                "team_id": None,
                "reason": "awaiting_local_player",
                "message": "Матч начался; ожидается подтверждение локального игрока.",
            }
        elif kind == "control_context":
            self._accept_control_context(message)
        elif kind == "map":
            if message.get("complete") is True:
                self._accept_map(message)
        elif kind == "snapshot":
            self._accept_snapshot(message)
        elif kind == "receipt":
            self._accept_receipt(message)
        elif kind == "error":
            self._error(str(message.get("error") or "agent_error"))
            return
        else:
            self._error(f"unknown_agent_message: {kind}")
            return
        with self._condition:
            self._condition.notify_all()

    def _accept_control_context(self, message: dict[str, Any]) -> None:
        status = message.get("status")
        if status not in {"active", "blocked", "waiting"}:
            raise ValueError("invalid local-player control status")
        if message.get("source") != "local_player":
            raise ValueError("unsupported control identity source")
        role = message.get("role") or "unknown"
        if role not in {"singleplayer", "host", "client", "local_player", "server", "unknown"}:
            raise ValueError("invalid local-player role")
        team_id = message.get("team_id")
        if team_id is not None and (type(team_id) is not int or team_id < 0):
            raise ValueError("team_id must be a non-negative integer or null")
        match_id = message.get("match_id")
        if match_id is not None and (not isinstance(match_id, str) or not match_id):
            raise ValueError("match_id must be a non-empty string or null")
        if status == "active" and (team_id is None or match_id is None):
            raise ValueError("active local-player context requires team_id and match_id")
        if self._match_id is not None and match_id is not None and match_id != self._match_id:
            raise ValueError("control context belongs to a different match")
        if self._match_id is None and match_id is not None:
            self._match_id = match_id
        reason = message.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 160):
            raise ValueError("invalid control-context reason")
        detail = message.get("message")
        if not isinstance(detail, str) or len(detail) > 1000:
            raise ValueError("invalid control-context message")
        self.control_context = {
            "status": status,
            "source": "local_player",
            "role": role,
            "team_id": team_id,
            "match_id": match_id,
            "reason": reason,
            "message": detail,
        }
        if status != "active":
            self.observations.clear()

    def _accept_map(self, message: dict[str, Any]) -> None:
        path = str(message.get("path") or "").replace("\\", "/").lower()
        self.menu_background = path.startswith("maps/menu_background/")
        width = _integer(message, "width", minimum=1)
        height = _integer(message, "height", minimum=1)
        rows = message.get("rows")
        if not isinstance(rows, list) or len(rows) != height or any(
            not isinstance(row, str) or len(row) != width for row in rows
        ):
            raise ValueError("invalid map rows")
        self._match_id = _required_string(message, "match_id")
        digest = hashlib.sha256(json.dumps({
            "width": width,
            "height": height,
            "rows": rows,
            "resources": message.get("resources") or [],
        }, sort_keys=True).encode("utf-8")).hexdigest()
        if digest != self._map_hash:
            self._map_hash = digest
            self._map_version += 1
        self.map_data = message

    def _block_untrusted_snapshot(self, reason: str) -> None:
        self.observations.clear()
        self.control_context = {
            **self.control_context,
            "status": "blocked",
            "reason": "snapshot_identity_mismatch",
            "message": "Снимок не совпадает с подтверждённым локальным игроком; наблюдения очищены до нового подтверждения агента.",
        }
        raise ValueError(reason)

    def _accept_snapshot(self, message: dict[str, Any]) -> None:
        if self.menu_background:
            return
        if self._map_version == 0:
            raise ValueError("snapshot arrived before a complete map")
        snapshot_match_id = _required_string(message, "match_id")
        context = self.control_context
        if context.get("status") == "blocked":
            self.observations.clear()
            return
        if context.get("status") != "active":
            self.observations.clear()
            raise ValueError("snapshot arrived without an active local-player binding")
        if context.get("match_id") != snapshot_match_id:
            self._block_untrusted_snapshot("snapshot match does not match the confirmed local-player context")
        if self._match_id is not None and snapshot_match_id != self._match_id:
            self._block_untrusted_snapshot("snapshot belongs to a different active match")
        team = message.get("team")
        if not isinstance(team, dict):
            self._block_untrusted_snapshot("snapshot is missing local-player team data")
        try:
            team_id = _integer(team, "id", minimum=0)
        except (ValueError, TypeError):
            self._block_untrusted_snapshot("snapshot has an invalid local-player team id")
            raise AssertionError("unreachable")
        if team_id != context.get("team_id"):
            self._block_untrusted_snapshot("snapshot team does not match the confirmed local player")
        own_payload = _unit_array(message, "own")
        for raw_unit in own_payload:
            try:
                owner_id = _integer(raw_unit, "team", minimum=0) if isinstance(raw_unit, dict) else None
            except (ValueError, TypeError):
                owner_id = None
            if owner_id != team_id:
                self._block_untrusted_snapshot("own unit is not owned by the confirmed local player")
        self._match_id = snapshot_match_id
        observation = Observation(
            match_id=self._match_id,
            seq=_integer(message, "seq"),
            game_s=_integer(message, "game_s"),
            map_version=self._map_version,
            own=tuple(self._unit(value) for value in own_payload),
            enemies=tuple(self._unit(value) for value in _unit_array(message, "visible_enemies")),
            funds=_number(team, "funds", default=0),
            income=_number(team, "income", default=None),
            team_id=team_id,
            allies=tuple(self._unit(value) for value in _optional_unit_array(message, "allies")),
        )
        self.observations.ingest(observation)

    def _unit(self, value: Any) -> UnitObservation:
        if not isinstance(value, dict):
            raise ValueError("unit must be an object")
        unit_id = _integer(value, "id", minimum=1)
        unit_type = _required_string(value, "type")
        domain = value.get("domain") or self.domain_overrides.get(unit_type)
        if domain is None:
            domain = "build" if value.get("can_build") or value.get("building") else "unknown"
        if domain not in {"land", "build", "air", "navy", "unknown"}:
            raise ValueError("unknown unit domain")
        order = value.get("current_order") or {}
        hp = _number(value, "hp", default=1)
        max_hp = _number(value, "max_hp", default=max(1, hp))
        actions = value.get("actions", [])
        if not isinstance(actions, list):
            raise ValueError("actions must be an array")
        production_queue = value.get("production_queue", [])
        if not isinstance(production_queue, list) or any(not isinstance(item, dict) for item in production_queue):
            raise ValueError("production_queue must be an array of objects")
        action_details = value.get("action_details", [])
        if not isinstance(action_details, list) or any(not isinstance(item, dict) for item in action_details):
            raise ValueError("action_details must be an array of objects")
        return UnitObservation(
            unit_id=unit_id,
            type=unit_type,
            domain=domain,
            point=GridPoint(_integer(value, "x"), _integer(value, "y")),
            hp=hp,
            max_hp=max_hp,
            building=bool(value.get("building", False)),
            progress=float(value.get("construction_progress", 1.0)),
            action=str(order.get("kind") or "idle"),
            footprint=_snapshot_footprint(value.get("footprint", "unknown")),
            delegated=_boolean(value, "delegated", False),
            available_actions=tuple(actions),
            production_queue=tuple(production_queue),
            action_details=tuple(action_details),
        )

    def _accept_receipt(self, message: dict[str, Any]) -> None:
        request_id = _required_string(message, "request_id")
        detail = dict(message.get("detail") or {})
        for key in ("task_id", "verb", "match_id", "error", "base_seq", "valid_until"):
            if key in message:
                detail.setdefault(key, message[key])
        receipt = Receipt(
            request_id=request_id,
            stage=ReceiptStage(_required_string(message, "stage")),
            game_s=_integer(message, "game_s"),
            accepted_count=_integer(message, "accepted_count"),
            detail=detail,
        )
        self.receipts[request_id] = receipt
        if self.on_receipt is not None:
            self.on_receipt(receipt)

    def _command_payload(self, command: Command) -> dict[str, Any]:
        payload = dict(command.payload)
        if "target" in payload and command.verb == "build" and "builders" in payload:
            payload["target"] = GridPoint.from_value(payload["target"]).as_list()
        elif "target" in payload:
            point = GridPoint.from_value(payload.pop("target"))
            payload["x"], payload["y"] = point.x, point.y
        if command.verb in {"move", "delegate"}:
            values = payload.pop("unit_ids", payload.pop("units", None))
            if command.verb == "delegate":
                values = list(values or []) + payload.pop("infrastructure_ids", [])
            payload["unit_ids"] = _positive_ids(values)
        elif command.verb == "build":
            if "builders" in payload:
                payload["builders"] = _positive_ids(payload["builders"])
            if "builder" in payload:
                payload["builder"] = _positive_ids([payload["builder"]])[0]
        for key in ("x", "y", "factory"):
            if key in payload and type(payload[key]) is not int:
                raise ValueError(f"{key} must be an integer")
        return payload

    def _error(self, text: str) -> None:
        self.errors.append(text)


def _snapshot_footprint(value: Any) -> tuple[int, int, int, int] | None:
    if value == "unknown":
        return None
    if not isinstance(value, dict) or set(value) != {"w", "h", "ox", "oy"}:
        raise ValueError("footprint must be unknown or contain w, h, ox and oy")
    return value["w"], value["h"], value["ox"], value["oy"]


def _required_string(value: Mapping[str, Any], key: str) -> str:
    result = value.get(key)
    if not isinstance(result, str) or not result:
        raise ValueError(f"{key} must be a non-empty string")
    return result


def _integer(value: Mapping[str, Any], key: str, minimum: int = 0) -> int:
    result = value.get(key)
    if type(result) is not int or result < minimum:
        raise ValueError(f"{key} must be an integer >= {minimum}")
    return result


def _boolean(value: Mapping[str, Any], key: str, default: bool) -> bool:
    result = value.get(key, default)
    if type(result) is not bool:
        raise ValueError(f"{key} must be boolean")
    return result


def _number(value: Mapping[str, Any], key: str, default: Any) -> Any:
    raw = value.get(key, default)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{key} must be numeric")
    return int(round(raw))


def _optional_unit_array(message: Mapping[str, Any], key: str) -> list[Any]:
    if key not in message:
        return []
    return _unit_array(message, key)


def _unit_array(message: Mapping[str, Any], key: str) -> list[Any]:
    value = message.get(key)
    if not isinstance(value, list):
        raise ValueError(f"{key} must be an array")
    return value


def _positive_ids(values: Any) -> list[int]:
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("unit ids must be a non-empty array")
    result = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError("unit ids must be integers or numeric strings")
        parsed = int(value)
        if parsed <= 0:
            raise ValueError("unit ids must be positive")
        if parsed in result:
            raise ValueError("duplicate unit id")
        result.append(parsed)
    return result
