from __future__ import annotations

import threading
import time
from typing import Callable, Iterable


def normalize_models(primary: str, fallbacks: Iterable[str] = ()) -> tuple[str, ...]:
    """Return a stable, duplicate-free model list with the primary first."""
    values: list[str] = []
    for value in (primary, *tuple(fallbacks)):
        if not isinstance(value, str):
            continue
        candidate = value.strip()
        if candidate and candidate not in values:
            if len(candidate) > 200:
                raise ValueError("model identifiers must be at most 200 characters")
            values.append(candidate)
    if not values:
        raise ValueError("at least one model identifier is required")
    if len(values) > 9:
        raise ValueError("model rotation supports at most 9 models per API key")
    return tuple(values)


def retryable_model_http_error(status: int, body: str = "") -> bool:
    """Classify model-scoped availability failures without rotating on bad credentials."""
    if status in {408, 409, 425, 429, 500, 502, 503, 504, 529}:
        return True
    # A generic 404 often means a malformed endpoint or route. Rotate only
    # when the response explicitly identifies the requested model as missing.
    if status not in {400, 404}:
        return False
    message = body.casefold().replace("-", "_").replace(" ", "_")
    markers = (
        "model_not_found", "model_not_available", "model_unavailable",
        "unknown_model", "model_does_not_exist", "model_is_not_available",
        "model_disabled", "model_decommissioned", "model_overloaded",
        "temporarily_unavailable", "model_unavailable_error",
    )
    return any(marker in message for marker in markers)


class ModelRotation:
    """Primary-first failover with a cooldown that lets recovered models rejoin."""

    def __init__(
        self,
        models: Iterable[str],
        *,
        cooldown_s: float = 45.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        normalized = normalize_models("", models)
        if cooldown_s <= 0:
            raise ValueError("model cooldown must be positive")
        self.models = normalized
        self.cooldown_s = float(cooldown_s)
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._cooldowns: dict[str, float] = {}
        self._last_error: dict[str, str] = {}

    def candidates(self) -> tuple[str, ...]:
        """Try configured order, skipping models still in cooldown.

        The primary model is deliberately re-tested as soon as its cooldown expires,
        even after a fallback has been successful. This lets a recovered provider
        model automatically become primary again without cycling API keys.
        """
        with self._lock:
            now = self._monotonic()
            ready = [model for model in self.models if self._cooldowns.get(model, 0.0) <= now]
            if ready:
                return tuple(ready)
            # All candidates are cooling down. Keep the system usable by trying
            # the model whose cooldown expires first.
            return tuple(sorted(
                self.models,
                key=lambda model: (self._cooldowns.get(model, 0.0), self.models.index(model)),
            ))

    def succeeded(self, model: str) -> None:
        with self._lock:
            if model in self.models:
                self._cooldowns.pop(model, None)
                self._last_error.pop(model, None)

    def failed(self, model: str, reason: str) -> None:
        with self._lock:
            if model not in self.models:
                return
            self._cooldowns[model] = self._monotonic() + self.cooldown_s
            self._last_error[model] = str(reason)[:120]

    def snapshot(self) -> dict:
        with self._lock:
            now = self._monotonic()
            return {
                "primary": self.models[0],
                "preferred": next(
                    (model for model in self.models if self._cooldowns.get(model, 0.0) <= now),
                    min(self.models, key=lambda model: self._cooldowns.get(model, 0.0)),
                ),
                "models": [
                    {
                        "model": model,
                        "available": self._cooldowns.get(model, 0.0) <= now,
                        "retry_in_s": round(max(0.0, self._cooldowns.get(model, 0.0) - now), 1),
                        "last_error": self._last_error.get(model),
                    }
                    for model in self.models
                ],
            }
