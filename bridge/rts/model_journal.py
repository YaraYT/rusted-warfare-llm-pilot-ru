from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .persistence import append_jsonl

_SECRET_KEYS = re.compile(r"(?:api[_-]?key|authorization|access[_-]?token|refresh[_-]?token|password|secret|credential)", re.I)
_MAX_TEXT = 8_000
_BEARER_VALUE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_INLINE_SECRET = re.compile(
    r"(?i)\b((?:api[_-]?key|authorization|access[_-]?token|refresh[_-]?token|password|secret)\s*[:=]\s*)(?:'[^']*'|\"[^\"]*\"|[^\s,;}]+)"
)


def _safe(value: Any, *, key: str = "", depth: int = 0) -> Any:
    if _SECRET_KEYS.search(key):
        return "[скрыто]"
    if depth > 8:
        return "[ограниченная глубина]"
    if isinstance(value, str):
        if value.startswith("data:image/"):
            return "[изображение скрыто; сохранены только метаданные]"
        value = _BEARER_VALUE.sub("Bearer [скрыто]", value)
        value = _INLINE_SECRET.sub(r"\1[скрыто]", value)
        return value[:_MAX_TEXT] + ("…" if len(value) > _MAX_TEXT else "")
    if value is None or type(value) in {bool, int, float}:
        return value
    if isinstance(value, Mapping):
        result = {}
        for child_key, child_value in list(value.items())[:100]:
            name = str(child_key)[:100]
            result[name] = _safe(child_value, key=name, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_safe(item, depth=depth + 1) for item in list(value)[:100]]
    return str(value)[:500]


class ModelEventJournal:
    """Bounded local timeline of provider/model interaction events."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        max_events: int = 600,
        retention_seconds: int = 7 * 24 * 60 * 60,
        max_file_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        if type(max_events) is not int or max_events < 1:
            raise ValueError("max_events must be positive")
        if type(retention_seconds) is not int or retention_seconds < 60:
            raise ValueError("retention_seconds must be at least one minute")
        if type(max_file_bytes) is not int or max_file_bytes < 1024:
            raise ValueError("max_file_bytes must be at least 1024")
        self.path = Path(path) if path is not None else None
        self.max_events = max_events
        self.retention_seconds = retention_seconds
        self.max_file_bytes = max_file_bytes
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._lock = threading.RLock()
        if self.path is not None:
            self._load_existing()

    def publish(self, event: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(event, Mapping):
            raise TypeError("model event must be an object")
        now = time.time()
        item = _safe(dict(event))
        item.setdefault("event_id", uuid.uuid4().hex)
        item.setdefault("timestamp", datetime.fromtimestamp(now, timezone.utc).isoformat())
        item["timestamp_unix"] = now
        with self._lock:
            pruned = self._prune(now)
            self._events.append(item)
            if self.path is not None:
                if pruned or self._rotate_if_needed():
                    self._rewrite()
                else:
                    append_jsonl(self.path, item)
        return dict(item)

    def stats(self) -> dict[str, Any]:
        """Return counters for provider attempts represented in the retained event window."""
        with self._lock:
            events = list(self._events)
        attempts = 0
        failures = 0
        responses = 0
        failures_by_role: dict[str, int] = {}
        failures_by_model: dict[str, int] = {}
        attempts_by_role: dict[str, int] = {}
        attempts_by_model: dict[str, int] = {}
        for event in events:
            phase = event.get("phase")
            role = str(event.get("role") or "unknown")
            model = str(event.get("model") or "unknown")
            if phase == "request_sent":
                attempts += 1
                attempts_by_role[role] = attempts_by_role.get(role, 0) + 1
                attempts_by_model[model] = attempts_by_model.get(model, 0) + 1
            elif phase in {"request_failed", "response_invalid"}:
                failures += 1
                failures_by_role[role] = failures_by_role.get(role, 0) + 1
                failures_by_model[model] = failures_by_model.get(model, 0) + 1
            elif phase == "response_received":
                responses += 1
        return {
            "window_events": len(events),
            "sent_attempts": attempts,
            "failed_requests": failures,
            "received_responses": responses,
            "failures_by_role": failures_by_role,
            "failures_by_model": failures_by_model,
            "attempts_by_role": attempts_by_role,
            "attempts_by_model": attempts_by_model,
        }

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 300:
            raise ValueError("limit must be between 1 and 300")
        with self._lock:
            if self._prune(time.time()) and self.path is not None:
                self._rewrite()
            return [dict(event) for event in list(self._events)[-limit:]]

    def _load_existing(self) -> None:
        assert self.path is not None
        try:
            if not self.path.is_file():
                return
            size = self.path.stat().st_size
            with self.path.open("rb") as stream:
                if size > self.max_file_bytes:
                    stream.seek(size - self.max_file_bytes)
                    stream.readline()  # discard a possibly truncated first record
                raw = stream.read(self.max_file_bytes + 1)
            records = []
            for line in raw.decode("utf-8", "replace").splitlines():
                try:
                    value = json.loads(line)
                except (ValueError, json.JSONDecodeError):
                    continue
                if isinstance(value, dict) and isinstance(value.get("timestamp_unix"), (int, float)):
                    records.append(_safe(value))
            for item in records:
                self._events.append(item)
            pruned = self._prune(time.time())
            if pruned or len(records) > len(self._events):
                self._rewrite()
        except OSError:
            # Existing history is optional and must not prevent startup.
            return

    def _prune(self, now: float) -> bool:
        cutoff = now - self.retention_seconds
        removed = False
        while self._events and float(self._events[0].get("timestamp_unix", now)) < cutoff:
            self._events.popleft()
            removed = True
        return removed

    def _rewrite(self) -> None:
        assert self.path is not None
        temporary = self.path.with_name(f".{self.path.name}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with temporary.open("w", encoding="utf-8", newline="\n") as stream:
                for event in self._events:
                    stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
                stream.flush()
            temporary.replace(self.path)
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _rotate_if_needed(self) -> bool:
        assert self.path is not None
        try:
            if not self.path.exists() or self.path.stat().st_size <= self.max_file_bytes:
                return False
            # Compact rather than archive unbounded old records.
            return True
        except OSError:
            # Logging must never break model requests.
            return False
