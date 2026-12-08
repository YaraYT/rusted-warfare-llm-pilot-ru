from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

from bridge.rts.contracts import Command, Role
from bridge.rts.model_rotation import ModelRotation, normalize_models, retryable_model_http_error


DEFAULT_FAST_MODEL_ID = "gpt-4.1-mini"
QWEN_MODEL_ID = "Qwen/Qwen3.5-27B"  # legacy preset constant; not an allow-listed model
DEEPSEEK_MANUAL_BACKUP = "deepseek-ai/DeepSeek-V3.1-Terminus"  # legacy model-id constant only
OPENAI_COMPATIBLE_URL = "https://api.openai.com/v1"
SILICONFLOW_URL = "https://api.siliconflow.cn/v1/chat/completions"  # legacy endpoint constant


class FastError(RuntimeError):
    pass


class FastConfigurationError(FastError):
    pass


class FastServiceError(FastError):
    pass


class FastTransport(Protocol):
    def complete(self, payload: Mapping[str, Any], timeout_s: float) -> str: ...


class OpenAICompatibleTransport:
    def __init__(
        self,
        base_url: str = OPENAI_COMPATIBLE_URL,
        environ: Mapping[str, str] | None = None,
        opener: Callable[..., Any] | None = None,
        api_key_env: str = "RWPILOT_FAST_API_KEY",
        throttle: Any = None,
        model_ids: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.base_url = base_url
        self.api_key_env = api_key_env
        self._environ = os.environ if environ is None else environ
        self._opener = urllib.request.urlopen if opener is None else opener
        self._throttle = throttle
        configured_models = normalize_models(str(model_ids[0]), model_ids[1:]) if model_ids else ()
        self._model_rotation = ModelRotation(configured_models) if configured_models else None
        self.last_model_id: str | None = None

    def set_model_candidates(self, model_ids: tuple[str, ...] | list[str]) -> None:
        self._model_rotation = ModelRotation(model_ids)

    def model_rotation_status(self) -> dict:
        return self._model_rotation.snapshot() if self._model_rotation is not None else {}

    def complete(self, payload: Mapping[str, Any], timeout_s: float) -> str:
        api_key = self._environ.get(self.api_key_env)
        if not api_key:
            raise FastConfigurationError(f"{self.api_key_env} is required")
        endpoint = self.base_url.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint += "/chat/completions"
        raw = None
        selected_model = str(payload.get("model", ""))
        # A concurrent web-panel update installs a new rotation object. Keep
        # this request on the generation it started with.
        rotation = self._model_rotation
        candidates = rotation.candidates() if rotation is not None else (selected_model,)
        last_retryable: FastServiceError | None = None
        for candidate in candidates:
            request_payload = dict(payload)
            request_payload["model"] = candidate
            request = urllib.request.Request(
                endpoint,
                data=json.dumps(request_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            try:
                if self._throttle is not None:
                    self._throttle.wait_turn()
                with self._opener(request, timeout=timeout_s) as response:
                    raw = response.read(65537)
                selected_model = candidate
                if rotation is not None:
                    rotation.succeeded(candidate)
                break
            except TimeoutError:
                raise
            except urllib.error.HTTPError as exc:
                try:
                    error_body = exc.read(8192).decode("utf-8", errors="replace")
                except Exception:
                    error_body = ""
                if rotation is not None and retryable_model_http_error(exc.code, error_body):
                    rotation.failed(candidate, f"HTTP {exc.code}")
                    last_retryable = FastServiceError(f"Provider model unavailable (HTTP {exc.code})")
                    continue
                raise FastServiceError(f"Provider returned HTTP {exc.code}") from None
            except (urllib.error.URLError, OSError):
                raise FastServiceError("OpenAI-compatible provider request failed") from None
        if raw is None:
            if last_retryable is not None:
                raise last_retryable
            raise FastServiceError("No model candidate returned a response")
        self.last_model_id = selected_model
        if len(raw) > 65536:
            raise FastServiceError("Provider response was too large")
        try:
            body = json.loads(raw.decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError, UnicodeError):
            raise FastServiceError("Provider returned an invalid OpenAI-compatible response") from None
        if not isinstance(content, str):
            raise FastServiceError("Provider returned non-text content")
        return content


@dataclass(frozen=True, slots=True)
class FastOption:
    option_id: str
    text: str
    command: Command | None = None

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", self.option_id):
            raise ValueError("option ids must be short alphanumeric tokens")
        if not self.text or len(self.text) > 160:
            raise ValueError("option text must contain 1 to 160 characters")


@dataclass(frozen=True, slots=True)
class FastRequest:
    squad_id: str
    task_id: str
    game_s: int
    valid_until_s: int
    base_seq: int
    team_summary: str
    options: tuple[FastOption, ...]

    def __post_init__(self) -> None:
        if not self.squad_id or not self.task_id:
            raise ValueError("squad and task are required")
        if self.game_s < 0 or self.valid_until_s < self.game_s or self.base_seq < 0:
            raise ValueError("invalid fast request time or state version")
        if not self.team_summary or len(self.team_summary) > 1200:
            raise ValueError("team summary must contain 1 to 1200 characters")
        if not 1 <= len(self.options) <= 4:
            raise ValueError("fast requests require one to four simple options")
        if len({option.option_id for option in self.options}) != len(self.options):
            raise ValueError("duplicate fast option id")


@dataclass(frozen=True, slots=True)
class FastReport:
    outcome: str
    reason: str | None
    game_s: int
    model_id: str
    option_id: str | None = None


@dataclass(frozen=True, slots=True)
class FastDecision:
    command: Command | None
    report: FastReport

    @property
    def option_id(self) -> str | None:
        return self.report.option_id

    @property
    def outcome(self) -> str:
        return self.report.outcome

    @property
    def reason(self) -> str | None:
        return self.report.reason


class FastLayer:
    def __init__(
        self,
        transport: FastTransport | None = None,
        reporter: Callable[[FastReport], None] | None = None,
        timeout_s: float = 8.0,
        model_id: str = DEFAULT_FAST_MODEL_ID,
        monotonic: Callable[[], float] = time.monotonic,
        game_clock: Callable[[], int] | None = None,
    ) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout must be positive")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("fast model id must be a non-empty string")
        # Model identifiers are provider-defined. The transport is OpenAI-compatible,
        # so the bridge must not maintain a vendor/model allow-list here.
        self.transport = transport
        self.reporter = reporter
        self.timeout_s = timeout_s
        self.model_id = model_id
        self._current_model_id = model_id
        self._monotonic = monotonic
        self._game_clock = game_clock

    def set_model_candidates(self, model_ids: tuple[str, ...] | list[str]) -> None:
        candidates = normalize_models(str(model_ids[0]), model_ids[1:])
        self.model_id = candidates[0]
        if self.transport is not None:
            setter = getattr(self.transport, "set_model_candidates", None)
            if callable(setter):
                setter(candidates)
        self._current_model_id = candidates[0]

    def decide(
        self,
        request: FastRequest,
        previous_command: Command | None = None,
    ) -> FastDecision:
        started = self._monotonic()
        if self._now(request) > request.valid_until_s:
            return self._fallback(request, previous_command, "expired")
        try:
            transport = self.transport or OpenAICompatibleTransport()
            text = transport.complete(self._payload(request), self.timeout_s)
            self._current_model_id = getattr(transport, "last_model_id", None) or self.model_id
        except TimeoutError:
            return self._fallback(request, previous_command, "timeout")
        except FastConfigurationError:
            return self._fallback(request, previous_command, "configuration_error")
        except Exception:
            return self._fallback(request, previous_command, "service_error")
        if self._monotonic() - started > self.timeout_s:
            return self._fallback(request, previous_command, "timeout")
        now = self._now(request)
        if now > request.valid_until_s:
            return self._fallback(request, previous_command, "expired", now)
        option = self._parse_answer(text, request.options)
        if option is None:
            return self._fallback(request, previous_command, "invalid_response", now)
        if option.command is None:
            held = self._valid_previous(request, previous_command, now)
            return self._selected(option.option_id, held, now)
        error = self._command_error(request, option.command, now)
        if error is not None:
            return self._fallback(request, previous_command, error, now)
        return self._selected(option.option_id, option.command, now)

    def _payload(self, request: FastRequest) -> dict[str, Any]:
        prompt = json.dumps({
            "squad_id": request.squad_id,
            "task_id": request.task_id,
            "game_s": request.game_s,
            "valid_until_s": request.valid_until_s,
            "base_seq": request.base_seq,
            "team_summary": request.team_summary,
            "options": [
                {"id": option.option_id, "text": option.text}
                for option in request.options
            ],
        }, ensure_ascii=False, separators=(",", ":"))
        return {
            "model": self.model_id,
            "stream": False,
            "max_tokens": 24,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Выберите один из предложенных вариантов только для этого отряда. "
                        "Ответьте ровно одним идентификатором варианта и ничем более. "
                        "Никогда не делите силы, не меняйте производство и не изменяйте задачу."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        }

    def _fallback(
        self,
        request: FastRequest,
        previous_command: Command | None,
        reason: str,
        now: int | None = None,
    ) -> FastDecision:
        game_s = self._now(request) if now is None else now
        previous = self._valid_previous(request, previous_command, game_s)
        outcome = "maintained" if previous is not None else "no_valid_command"
        return self._emit(FastDecision(
            previous,
            FastReport(outcome, reason, game_s, self._current_model_id),
        ))

    def _selected(self, option_id: str, command: Command | None, game_s: int) -> FastDecision:
        return self._emit(FastDecision(
            command,
            FastReport("selected", None, game_s, self._current_model_id, option_id),
        ))

    def _emit(self, decision: FastDecision) -> FastDecision:
        if self.reporter is not None:
            self.reporter(decision.report)
        return decision

    def _now(self, request: FastRequest) -> int:
        return request.game_s if self._game_clock is None else self._game_clock()

    @staticmethod
    def _parse_answer(text: str, options: tuple[FastOption, ...]) -> FastOption | None:
        answer = text.strip()
        matches = [option for option in options if answer == option.option_id]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _valid_previous(
        request: FastRequest,
        command: Command | None,
        game_s: int,
    ) -> Command | None:
        if command is None:
            return None
        if FastLayer._command_error(
            request, command, game_s, allow_older_base_seq=True,
        ) is not None:
            return None
        return command

    @staticmethod
    def _command_error(
        request: FastRequest,
        command: Command,
        game_s: int,
        *,
        allow_older_base_seq: bool = False,
    ) -> str | None:
        if command.expired(game_s):
            return "expired"
        if command.actor != Role.FAST or command.task_id != request.task_id:
            return "invalid_command"
        if allow_older_base_seq:
            if command.base_seq > request.base_seq:
                return "invalid_command"
        elif command.base_seq != request.base_seq:
            return "invalid_command"
        payload = command.payload
        squad_ids = payload.get("squad_ids")
        if payload.get("squad_id") != request.squad_id:
            return "invalid_command"
        if squad_ids is not None and (
            not isinstance(squad_ids, (list, tuple))
            or list(squad_ids) != [request.squad_id]
        ):
            return "invalid_command"
        normalized_verb = re.sub(r"[^a-z0-9]+", "_", command.verb.lower()).strip("_")
        forbidden_verb_parts = (
            "assign",
            "build",
            "coordinate",
            "merge",
            "produc",
            "research",
            "split",
            "task",
            "train",
            "transfer",
            "upgrade",
        )
        if any(part in normalized_verb for part in forbidden_verb_parts):
            return "invalid_command"
        forbidden_payload = {
            "assign_units",
            "build",
            "merge_squad",
            "new_squad",
            "new_task",
            "produce",
            "production",
            "split_squad",
            "task",
            "task_update",
            "train",
            "transfer_units",
        }
        if forbidden_payload.intersection(payload):
            return "invalid_command"
        return None


class SiliconFlowTransport(OpenAICompatibleTransport):
    """Backward-compatible alias for old configs; new code should use OpenAICompatibleTransport."""

    def __init__(self, *args: Any, base_url: str = "https://api.siliconflow.cn/v1", api_key_env: str = "SILICONFLOW_API_KEY", **kwargs: Any) -> None:
        super().__init__(*args, base_url=base_url, api_key_env=api_key_env, **kwargs)
