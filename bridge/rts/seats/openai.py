from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
import time
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from bridge.rts.persistence import atomic_write_json
from bridge.rts.model_rotation import ModelRotation, normalize_models, retryable_model_http_error

from bridge.rts.seats.protocol import SeatReply


class OpenAISeatError(RuntimeError):
    pass


class ModelUnavailableError(OpenAISeatError):
    """A configured model is temporarily unavailable; retry after cooldown."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class TransientTransportError(OpenAISeatError):
    """A request failed at the transport layer and can be retried."""


class ProviderRejectedRequest(OpenAISeatError):
    """The provider rejected the request; changing game state is required."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class InvalidModelResponseError(OpenAISeatError):
    """The provider returned an unsupported or malformed response."""


class SeatCancelledError(OpenAISeatError):
    """The seat was closed while a request was in progress."""


@dataclass(frozen=True, slots=True)
class OpenAISeatConfig:
    role: Any
    model: str
    base_url: str
    api_key_env: str
    effort: str = "high"
    compatibility_mode: bool = True
    fallback_models: tuple[str, ...] = ()


class OpenAICompatibleSeat:
    """Stateless role seat backed by the OpenAI Chat Completions wire format."""

    def __init__(self, config: OpenAISeatConfig, cwd: str, opener: Callable[..., Any] | None = None, throttle: Any = None):
        self.config = config
        self._model_rotation = ModelRotation(normalize_models(config.model, config.fallback_models))
        self.cwd = cwd
        self._opener = opener or urllib.request.urlopen
        self._throttle = throttle
        self._session_id: str | None = None
        self._started = False
        self._written_files: list[str] = []
        self._event_callback: Callable[[dict[str, Any]], Any] | None = None
        self._event_context: dict[str, Any] = {}
        self._closing = threading.Event()

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def started(self) -> bool:
        return self._started

    def start(self, session_id: str | None = None, timeout_s: float | None = None) -> str:
        if session_id:
            raise OpenAISeatError("OpenAI-compatible seats do not support resuming remote sessions")
        if not self.config.model or not self.config.base_url or not self.config.api_key_env:
            raise OpenAISeatError(f"Не полностью настроен провайдер роли {self.config.role.value}")
        self._closing.clear()
        self._session_id = uuid.uuid4().hex
        self._started = True
        return self._session_id

    def model_rotation_status(self) -> dict[str, Any]:
        return self._model_rotation.snapshot()

    def set_model_candidates(self, model_ids: tuple[str, ...] | list[str]) -> None:
        candidates = normalize_models(str(model_ids[0]), model_ids[1:])
        self.config = replace(self.config, model=candidates[0], fallback_models=candidates[1:])
        self._model_rotation = ModelRotation(candidates)

    def set_event_callback(self, callback: Callable[[dict[str, Any]], Any] | None) -> None:
        self._event_callback = callback

    def _emit(self, phase: str, **fields: Any) -> None:
        callback = self._event_callback
        if callback is None:
            return
        event = {
            "phase": phase,
            "role": self.config.role.value,
            "model": self.config.model,
            **self._event_context,
            **fields,
        }
        try:
            callback(event)
        except Exception:
            # Observability must not affect game control or provider calls.
            return

    def prompt(self, text: str, timeout_s: float | None = None):
        return self.prompt_with_context(text, request_context={}, timeout_s=timeout_s)

    def prompt_with_image(
        self,
        text: str,
        image_data_url: str,
        *,
        image_metadata: Mapping[str, Any] | None = None,
        timeout_s: float | None = None,
    ):
        return self.prompt_with_context(
            text,
            request_context={},
            image_data_url=image_data_url,
            image_metadata=image_metadata,
            timeout_s=timeout_s,
        )

    def prompt_with_context(
        self,
        text: str,
        *,
        request_context: Mapping[str, Any] | None = None,
        image_data_url: str | None = None,
        image_metadata: Mapping[str, Any] | None = None,
        timeout_s: float | None = None,
    ):
        if self._closing.is_set():
            raise SeatCancelledError("Сессия модельной роли закрыта")
        context = {}
        if isinstance(request_context, Mapping):
            for key in ("match_id", "observation_seq", "game_s", "valid_until_s"):
                value = request_context.get(key)
                if isinstance(value, (str, int)) and not isinstance(value, bool):
                    context[key] = value
            role_instruction = request_context.get("role_instruction")
            if isinstance(role_instruction, str) and role_instruction.strip():
                context["role_instruction"] = role_instruction[:20_000]
            raw_counts = request_context.get("context_counts")
            if isinstance(raw_counts, Mapping):
                context["context_counts"] = {
                    str(name)[:100]: count
                    for name, count in raw_counts.items()
                    if isinstance(name, str) and type(count) is int and 0 <= count <= 1_000_000
                }
        self._event_context = context
        if image_data_url is not None:
            if not isinstance(image_data_url, str) or not image_data_url.startswith("data:image/png;base64,"):
                self._emit("image_skipped", reason="invalid_image_payload", image=image_metadata)
                image_data_url = None
            elif len(image_data_url) > 5_000_000:
                self._emit("image_skipped", reason="image_payload_too_large", image=image_metadata)
                image_data_url = None
        try:
            return self._prompt(
                text,
                timeout_s=timeout_s,
                image_data_url=image_data_url,
                image_metadata=dict(image_metadata or {}) if image_data_url is not None else None,
                request_context=context,
            )
        except OpenAISeatError as exc:
            if image_data_url is None or "провайдер отклонил изображение" not in str(exc):
                raise
            self._emit(
                "image_unsupported",
                reason="provider_rejected_image; этот запрос повторён в текстовом режиме",
                image=image_metadata,
            )
            # Keep the strategic round usable when an OpenAI-compatible provider
            # accepts text but not image_url content.
            return self._prompt(
                text,
                timeout_s=timeout_s,
                image_data_url=None,
                image_metadata=None,
                request_context=context,
            )

    def _prompt(
        self,
        text: str,
        *,
        timeout_s: float | None,
        image_data_url: str | None,
        image_metadata: Mapping[str, Any] | None,
        request_context: Mapping[str, Any] | None,
    ):
        self._event_context = dict(request_context or {})
        if not self._started or not self._session_id:
            raise OpenAISeatError("Роль ещё не запущена")
        key = os.environ.get(self.config.api_key_env, "")
        if not key:
            raise OpenAISeatError(f"Не задан API-ключ в переменной {self.config.api_key_env}")
        url = self.config.base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        self._written_files = []
        if self.config.compatibility_mode:
            system_prompt = (
                "Ты — специализированная роль управления в Rusted Warfare. "
                "У тебя нет инструментов файловой системы и ты не можешь записывать файлы напрямую. "
                "Верни строго один JSON-объект без Markdown: {\"files\":[{\"path\":\"tasks/name.json\",\"content\":{...}}],\"summary\":\"...\"}. "
                "Используй только пути из output_contract.allowed_paths во входных данных. "
                "Каждый content — JSON-объект. Не описывай запись словами: передавай фактическое содержимое в files. "
                "Если действий не требуется, верни files как пустой массив и объясни причину в summary."
            )
            tools = None
        else:
            system_prompt = (
                "Ты — специализированная роль управления в Rusted Warfare. "
                "Для создания игровых задач используй инструмент write_json_file. "
                "Передавай относительный путь и JSON-объект content. "
                "Разрешены только категории и пути из output_contract.allowed_paths. "
                "Не имитируй запись текстом и не используй Markdown. "
                "Если действий не требуется, вызови finish_without_action и укажи краткую причину. "
                "Не заканчивай ход обычным текстом без вызова одного из инструментов."
            )
            tools = [{
                "type": "function",
                "function": {
                    "name": "write_json_file",
                    "description": "Создать или обновить один разрешённый JSON-файл игровой задачи, ордера или плана производства.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Относительный POSIX-путь, например tasks/defend.json"},
                            "content": {"type": "object", "description": "Полное содержимое JSON-файла"},
                        },
                        "required": ["path", "content"],
                        "additionalProperties": False,
                    },
                },
            }, {
                "type": "function",
                "function": {
                    "name": "finish_without_action",
                    "description": "Завершить ход без игровых изменений, если сейчас нет обоснованного действия.",
                    "parameters": {
                        "type": "object",
                        "properties": {"summary": {"type": "string"}},
                        "required": ["summary"],
                        "additionalProperties": False,
                    },
                },
            }]
        role_instruction = (request_context or {}).get("role_instruction")
        if isinstance(role_instruction, str) and role_instruction.strip():
            system_prompt = f"{system_prompt}\n\nДОЛЖНОСТНАЯ ДИСЦИПЛИНА ЭТОЙ РОЛИ:\n{role_instruction.strip()}"
        user_content: Any = text
        if image_data_url is not None:
            user_content = [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": image_data_url, "detail": "low"}},
            ]
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        call_id = uuid.uuid4().hex
        max_rounds = 4
        last_tool_error: str | None = None
        no_action_summary: str | None = None
        for round_index in range(max_rounds):
            if self._closing.is_set():
                raise SeatCancelledError("Запрос отменён при закрытии сессии")
            payload: dict[str, Any] = {
                "model": self.config.model,
                "messages": messages,
                "stream": False,
            }
            if tools is not None:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"
            if self.config.effort and self.config.effort != "none":
                payload["reasoning_effort"] = "high" if self.config.effort == "max" else self.config.effort
            visible_messages = []
            for item in messages:
                content_value = item.get("content")
                if isinstance(content_value, str):
                    visible_text = content_value
                    visible_messages.append({
                        "role": item.get("role"), "text": visible_text[:8000],
                        "text_chars": len(visible_text), "truncated": len(visible_text) > 8000,
                    })
                elif isinstance(content_value, list):
                    text_parts = [part.get("text", "") for part in content_value if isinstance(part, dict) and part.get("type") == "text"]
                    visible_text = "\n".join(text_parts)
                    visible_messages.append({
                        "role": item.get("role"), "text": visible_text[:8000],
                        "text_chars": len(visible_text), "truncated": len(visible_text) > 8000,
                        "image_attached": any(isinstance(part, dict) and part.get("type") == "image_url" for part in content_value),
                    })
                else:
                    visible_messages.append({"role": item.get("role"), "text": "", "text_chars": 0, "truncated": False})
            self._emit(
                "request_started",
                call_id=call_id,
                request_round=round_index + 1,
                message_count=len(visible_messages),
                message_text_chars=sum(item.get("text_chars", 0) for item in visible_messages),
                tool_count=len(tools or []),
                image=image_metadata if image_data_url is not None else None,
                reasoning_effort=payload.get("reasoning_effort"),
                # Exact character/byte sizes are cheaper and more reliable than a
                # local token estimate. Provider token usage is recorded on reply.
                system_prompt_chars=len(system_prompt),
                user_prompt_chars=len(text),
                user_prompt_bytes=len(text.encode("utf-8")),
                role_instruction_chars=(
                    len(role_instruction) if isinstance(role_instruction, str) else 0
                ),
                context_counts=(
                    dict(request_context.get("context_counts", {}))
                    if isinstance(request_context, Mapping) and isinstance(request_context.get("context_counts"), Mapping) else {}
                ),
            )
            request_started = time.monotonic()
            raw = None
            model_used = self.config.model
            last_rotation_error: ModelUnavailableError | None = None
            # Keep one immutable rotation generation for this HTTP round. A live
            # settings update may install a new generation while this request is in
            # flight; its result must not mutate the replacement generation.
            rotation = self._model_rotation
            candidates = rotation.candidates()
            for attempt_index, candidate in enumerate(candidates, 1):
                try:
                    if self._closing.is_set():
                        raise SeatCancelledError("Запрос отменён при закрытии сессии")
                    if self._throttle is not None:
                        self._throttle.wait_turn()
                    if self._closing.is_set():
                        raise SeatCancelledError("Запрос отменён при закрытии сессии")
                    payload["model"] = candidate
                    # Serialize once for this exact model candidate. The same bytes
                    # are sent and measured; image Base64 is never serialized again
                    # merely to populate diagnostics.
                    request_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    request = urllib.request.Request(
                        url,
                        data=request_body,
                        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"},
                        method="POST",
                    )
                    # Count/log the attempt only when it is about to be handed to the
                    # HTTP opener; waiting in the local throttle is not a sent request.
                    self._emit(
                        "request_sent",
                        call_id=call_id,
                        request_round=round_index + 1,
                        attempt=attempt_index,
                        model=candidate,
                        messages=visible_messages,
                        tools=tools or [],
                        tool_choice=payload.get("tool_choice"),
                        stream=payload.get("stream"),
                        tool_count=len(tools or []),
                        image=image_metadata if image_data_url is not None else None,
                        reasoning_effort=payload.get("reasoning_effort"),
                        request_payload_bytes=len(request_body),
                    )
                    with self._opener(request, timeout=timeout_s or 120) as response:
                        raw = response.read(2_000_001)
                    if self._closing.is_set():
                        raise SeatCancelledError("Ответ отброшен при закрытии сессии")
                    model_used = candidate
                    rotation.succeeded(candidate)
                    break
                except urllib.error.HTTPError as exc:
                    try:
                        error_body = exc.read(8192).decode("utf-8", errors="replace")
                    except Exception:
                        error_body = ""
                    self._emit(
                        "request_failed",
                        call_id=call_id,
                        request_round=round_index + 1,
                        model=candidate,
                        latency_ms=round((time.monotonic() - request_started) * 1000, 1),
                        error=f"HTTP {exc.code}",
                    )
                    # Model-scoped unavailability takes precedence over an image
                    # rejection: otherwise a dead vision model would be retried in
                    # text mode instead of failing over to the next configured model.
                    if retryable_model_http_error(exc.code, error_body):
                        last_rotation_error = ModelUnavailableError(
                            f"{self.config.role.value}: модель недоступна (HTTP {exc.code})",
                            status=exc.code,
                        )
                        rotation.failed(candidate, f"HTTP {exc.code}")
                        candidate_index = candidates.index(candidate)
                        self._emit(
                            "model_rotation",
                            model=candidate,
                            failed_model=candidate,
                            next_model=candidates[candidate_index + 1] if candidate_index + 1 < len(candidates) else None,
                            status=exc.code,
                            reason="model_unavailable",
                            rotation=rotation.snapshot(),
                        )
                        continue
                    if image_data_url is not None and exc.code in {400, 415, 422}:
                        raise ProviderRejectedRequest(
                            f"{self.config.role.value}: провайдер отклонил изображение (HTTP {exc.code}); "
                            "проверьте поддержку image_url моделью и провайдером.",
                            status=exc.code,
                        ) from None
                    if not self.config.compatibility_mode and exc.code in {400, 404, 422}:
                        raise ProviderRejectedRequest(
                            f"{self.config.role.value}: провайдер не принял tool calling (HTTP {exc.code}); "
                            "включите режим совместимости для этой роли.",
                            status=exc.code,
                        ) from None
                    raise ProviderRejectedRequest(
                        f"{self.config.role.value}: HTTP {exc.code}", status=exc.code
                    ) from None
                except (urllib.error.URLError, OSError, TimeoutError) as exc:
                    self._emit(
                        "request_failed",
                        call_id=call_id,
                        request_round=round_index + 1,
                        model=candidate,
                        latency_ms=round((time.monotonic() - request_started) * 1000, 1),
                        error=type(exc).__name__,
                    )
                    raise TransientTransportError(
                        f"{self.config.role.value}: ошибка соединения: {type(exc).__name__}"
                    ) from None
            if raw is None:
                if last_rotation_error is not None:
                    raise last_rotation_error
                raise OpenAISeatError(f"{self.config.role.value}: все модели ротации недоступны")
            self._emit(
                "model_selected",
                call_id=call_id,
                request_round=round_index + 1,
                model=model_used,
                rotation=rotation.snapshot(),
            )
            if len(raw) > 2_000_000:
                self._emit("response_invalid", call_id=call_id, request_round=round_index + 1, model=model_used,
                           error="response_too_large")
                raise InvalidModelResponseError("Ответ провайдера превысил допустимый размер")
            if self._closing.is_set():
                raise SeatCancelledError("Ответ отброшен при закрытии сессии")
            try:
                data = json.loads(raw.decode("utf-8"))
                choice = data["choices"][0]
                message = choice["message"]
                content = message.get("content")
                tool_calls = message.get("tool_calls") or []
                finish_reason = choice.get("finish_reason")
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
                # Only a provider-supplied public summary field is surfaced. Hidden
                # reasoning content is deliberately neither read nor reconstructed.
                reasoning_summary = message.get("reasoning_summary")
            except (ValueError, KeyError, IndexError, TypeError, UnicodeError):
                self._emit("response_invalid", call_id=call_id, request_round=round_index + 1)
                raise InvalidModelResponseError("Провайдер вернул ответ неизвестного формата") from None
            if isinstance(content, list):
                content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
            if content is None:
                content = ""
            if not isinstance(content, str):
                self._emit("response_invalid", call_id=call_id, request_round=round_index + 1, model=model_used,
                           error="unsupported_content_type")
                raise InvalidModelResponseError("Провайдер вернул пустой или неподдерживаемый ответ")
            safe_calls = []
            for call in tool_calls if isinstance(tool_calls, list) else []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                raw_arguments = function.get("arguments", "")
                try:
                    arguments_view = json.loads(raw_arguments) if isinstance(raw_arguments, str) else raw_arguments
                except (TypeError, ValueError, json.JSONDecodeError):
                    arguments_view = str(raw_arguments)[:8000]
                safe_calls.append({
                    "id": str(call.get("id", ""))[:100],
                    "name": str(function.get("name", ""))[:100],
                    "arguments": arguments_view,
                })
            safe_usage = {
                str(key): value for key, value in (usage or {}).items()
                if str(key) in {"prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens", "prompt_tokens_details", "completion_tokens_details"}
                and (type(value) in {int, float} or isinstance(value, dict))
            }
            self._emit(
                "response_received",
                call_id=call_id,
                request_round=round_index + 1,
                model=model_used,
                latency_ms=round((time.monotonic() - request_started) * 1000, 1),
                text=content,
                text_chars=len(content),
                text_truncated=len(content) > 8_000,
                tool_calls=safe_calls,
                finish_reason=finish_reason,
                usage=safe_usage,
                reasoning_summary=reasoning_summary if isinstance(reasoning_summary, str) else None,
                reasoning_summary_available=isinstance(reasoning_summary, str) and bool(reasoning_summary.strip()),
            )
            if not tool_calls:
                if not self.config.compatibility_mode:
                    if self._written_files:
                        self._emit("call_completed", call_id=call_id, stop_reason="tool_calls_completed", written_files=list(self._written_files))
                        return SeatReply(self._session_id, content, "tool_calls_completed", tuple(self._written_files))
                    self._emit("response_invalid", call_id=call_id, request_round=round_index + 1,
                               model=model_used, error="required_tool_call_missing")
                    raise OpenAISeatError(
                        f"{self.config.role.value}: модель не вызвала write_json_file. "
                        "Если провайдер не поддерживает tool calling, включите режим совместимости для этой роли."
                    )
                self._emit("call_completed", call_id=call_id, stop_reason="completed", written_files=[])
                return SeatReply(self._session_id, content, "completed")
            if self.config.compatibility_mode:
                self._emit("response_invalid", call_id=call_id, request_round=round_index + 1,
                           model=model_used, error="tool_calls_in_compatibility_mode")
                raise OpenAISeatError("Внутренняя ошибка: tool calls получены в режиме совместимости")
            messages.append({"role": "assistant", "content": content or None, "tool_calls": tool_calls})
            for call in tool_calls:
                if self._closing.is_set():
                    raise SeatCancelledError("Вызов инструмента отменён при закрытии сессии")
                if len(self._written_files) >= 30:
                    self._emit("response_invalid", call_id=call_id, request_round=round_index + 1,
                               model=model_used, error="tool_call_limit_exceeded")
                    raise OpenAISeatError("За один ответ разрешено не более 30 файлов")
                tool_call_id = str(call.get("id", ""))
                function = call.get("function", {})
                try:
                    arguments = json.loads(function.get("arguments", "{}"))
                    if function.get("name") == "write_json_file":
                        relative = self._write_role_file(arguments)
                        self._written_files.append(relative)
                        result = {"ok": True, "path": relative}
                        self._emit("tool_result", call_id=call_id, tool_call_id=tool_call_id, tool="write_json_file", result=result, effect="файл роли записан; игровая команда ещё не исполнена")
                    elif function.get("name") == "finish_without_action":
                        if not isinstance(arguments, dict) or set(arguments) != {"summary"} or not isinstance(arguments["summary"], str):
                            raise ValueError("finish_without_action требует строковое поле summary")
                        no_action_summary = arguments["summary"][:1000]
                        result = {"ok": True, "finished_without_action": True}
                        self._emit("tool_result", call_id=call_id, tool_call_id=tool_call_id, tool="finish_without_action", result=result)
                    else:
                        result = {"ok": False, "error": "Неизвестный инструмент"}
                except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
                    last_tool_error = str(exc)
                    result = {"ok": False, "error": last_tool_error[:300]}
                    self._emit("tool_result", call_id=call_id, tool_call_id=tool_call_id, tool=str(function.get("name", "unknown")), result=result)
                messages.append({"role": "tool", "tool_call_id": tool_call_id, "content": json.dumps(result, ensure_ascii=False)})
            if no_action_summary is not None:
                self._emit("call_completed", call_id=call_id, stop_reason="tool_calls_completed", written_files=list(self._written_files))
                return SeatReply(self._session_id, no_action_summary, "tool_calls_completed", tuple(self._written_files))
        if self._written_files:
            self._emit("call_completed", call_id=call_id, stop_reason="tool_cycle_limit", written_files=list(self._written_files))
            return SeatReply(self._session_id, "Лимит циклов tool calling достигнут; созданные файлы переданы runtime.", "tool_calls_completed", tuple(self._written_files))
        if last_tool_error:
            self._emit("response_invalid", call_id=call_id, error="tool_write_rejected")
            raise OpenAISeatError(f"Инструмент отклонил запись: {last_tool_error}")
        self._emit("response_invalid", call_id=call_id, error="tool_cycle_limit_without_files")
        raise OpenAISeatError("Модель превысила лимит циклов tool calling, не создав игровых файлов")

    def _write_role_file(self, arguments: object) -> str:
        if not isinstance(arguments, dict) or set(arguments) != {"path", "content"}:
            raise ValueError("Инструмент требует только поля path и content")
        relative = arguments["path"]
        content = arguments["content"]
        if not isinstance(relative, str) or "\\" in relative:
            raise ValueError("Путь должен быть относительным POSIX-путём")
        parts = relative.split("/")
        allowed = {
            "commander": {"tasks"},
            "build": {"tasks", "work_orders", "production"},
            "land": {"tasks", "production"},
            "air": {"tasks", "production"},
            "navy": {"tasks", "production"},
        }.get(self.config.role.value, set())
        if len(parts) != 2 or parts[0] not in allowed or parts[1] in {"", ".", ".."} or not parts[1].endswith(".json"):
            raise ValueError(f"Роль {self.config.role.value} не может записывать файл {relative!r}")
        if not isinstance(content, dict):
            raise ValueError("content должен быть JSON-объектом")
        root = Path(self.cwd).resolve()
        directory = root / parts[0]
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / parts[1]
        if directory.is_symlink() or directory.resolve().parent != root:
            raise ValueError("Каталог роли перенаправлен по небезопасной ссылке")
        if target.is_symlink() or target.resolve().parent != directory.resolve():
            raise ValueError("Запись по небезопасному пути запрещена")
        atomic_write_json(target, content)
        return relative

    def close(self, timeout_s: float | None = None) -> None:
        # urllib cannot safely interrupt an already-running socket read. Mark the
        # seat as closing so the worker will not begin another round/tool action
        # after that read returns, and detach diagnostics before the runtime exits.
        self._closing.set()
        self._started = False
        self._event_callback = None

    def cancel(self) -> bool:
        self._closing.set()
        self._started = False
        self._event_callback = None
        return True
