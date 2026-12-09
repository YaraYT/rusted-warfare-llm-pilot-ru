from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import Role
from .model_rotation import normalize_models


@dataclass(frozen=True, slots=True)
class ModelSettings:
    alias: str
    effort: str
    provider: str = "default"
    model: str = ""
    base_url: str = ""
    api_key_env: str = "RWPILOT_API_KEY"
    fallback_models: tuple[str, ...] = ()

    @property
    def model_candidates(self) -> tuple[str, ...]:
        return normalize_models(self.model, self.fallback_models)


@dataclass(frozen=True, slots=True)
class Settings:
    roles: tuple[Role, ...]
    models: dict[str, ModelSettings]
    fast_model: str
    fast_base_url: str
    fast_key_env: str
    fast_fallback_models: tuple[str, ...]
    fast_enabled: bool
    allow_multiplayer: bool
    allow_forced_interrupt: bool
    match_directory: Path
    model_mode: str = "individual"
    artificial_delay_enabled: bool = False
    artificial_delay_seconds: float = 0.0
    rate_limit_enabled: bool = False
    requests_per_minute: int = 60
    compatibility_modes: dict[str, bool] | None = None
    parallelism_enabled: bool = False
    max_parallel_requests: int = 1


def _table(value: Any, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} должен быть TOML-таблицей")
    return value


def _check_keys(value: dict, allowed: set[str], label: str) -> None:
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ValueError(f"Неизвестный параметр в {label}: {', '.join(unknown)}")


def _bool(value: Any, label: str, default: bool | None = None) -> bool:
    if value is None and default is not None:
        return default
    if type(value) is not bool:
        raise ValueError(f"{label} должен быть логическим значением true/false")
    return value


def _string(value: Any, label: str, *, default: str | None = None) -> str:
    if value is None and default is not None:
        return default
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} должен быть непустой строкой")
    return value.strip()


def _fallbacks(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{label} должен быть массивом строк")
    return tuple(value)


def load_settings(path: str | Path) -> Settings:
    config_path = Path(path)
    with config_path.open("rb") as handle:
        raw = tomllib.load(handle)

    _check_keys(raw, {"runtime", "game", "providers", "models"}, "корневом уровне")
    runtime = _table(raw.get("runtime"), "runtime")
    _check_keys(
        runtime,
        {
            "roles", "model_mode", "fast_enabled", "allow_multiplayer",
            "allow_forced_interrupt", "match_directory", "compatibility",
            "parallelism", "throttle",
        },
        "runtime",
    )
    game = _table(raw.get("game", {}), "game")
    _check_keys(game, {"directory"}, "game")

    role_values = runtime.get("roles")
    if not isinstance(role_values, list) or any(not isinstance(role, str) for role in role_values):
        raise ValueError("runtime.roles должен быть массивом строк")
    try:
        roles = tuple(Role(role) for role in role_values)
    except ValueError as exc:
        raise ValueError(f"Неизвестная роль в runtime.roles: {exc}") from None
    allowed = {Role.COMMANDER, Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}
    if not roles or not set(roles) <= allowed or len(set(roles)) != len(roles):
        raise ValueError("Выберите одну или несколько различных ролей медленного слоя")

    model_mode = _string(runtime.get("model_mode"), "runtime.model_mode", default="individual")
    if model_mode not in {"shared", "individual"}:
        raise ValueError("runtime.model_mode должен быть shared или individual")

    providers = _table(raw.get("providers", {}), "providers")
    for provider_name, provider_value in providers.items():
        provider = _table(provider_value, f"providers.{provider_name}")
        _check_keys(provider, {"base_url", "api_key_env"}, f"providers.{provider_name}")

    all_models = _table(raw.get("models", {}), "models")
    known_model_tables = {role.value for role in Role} | {"shared", "fast"}
    _check_keys(all_models, known_model_tables, "models")
    shared_item = _table(all_models.get("shared", {}), "models.shared")
    _check_keys(
        shared_item,
        {"provider", "model", "alias", "base_url", "api_key_env", "effort", "fallback_models"},
        "models.shared",
    )

    models: dict[str, ModelSettings] = {}
    for role in roles:
        if model_mode == "shared":
            item = shared_item or _table(all_models.get("commander", {}), "models.commander")
        else:
            item = _table(all_models.get(role.value), f"models.{role.value}")
        _check_keys(
            item,
            {"provider", "model", "alias", "base_url", "api_key_env", "effort", "fallback_models"},
            f"models.{role.value if model_mode == 'individual' else 'shared'}",
        )
        provider_name = _string(
            item.get("provider"), "provider модели", default="shared" if model_mode == "shared" else "custom"
        )
        provider = providers.get(provider_name, {})
        model_id = _string(item.get("model", item.get("alias", "")), f"models.{role.value}.model")
        base_url = _string(
            item.get("base_url", provider.get("base_url", "")), f"models.{role.value}.base_url"
        )
        default_key_env = (
            "RWPILOT_SHARED_API_KEY" if model_mode == "shared"
            else f"RWPILOT_{role.value.upper()}_API_KEY"
        )
        key_env = _string(
            item.get("api_key_env", provider.get("api_key_env", default_key_env)),
            f"models.{role.value}.api_key_env",
        )
        effort = _string(
            item.get("effort", "high" if role == Role.COMMANDER else "max"),
            f"models.{role.value}.effort",
        ).lower()
        if effort not in {"none", "low", "medium", "high", "max"}:
            raise ValueError(f"models.{role.value}.effort должен быть none, low, medium, high или max")
        fallbacks = _fallbacks(item.get("fallback_models", []), f"models.{role.value}.fallback_models")
        candidates = normalize_models(model_id, fallbacks)
        models[role.value] = ModelSettings(
            model_id, effort, provider_name, model_id, base_url, key_env, candidates[1:]
        )

    compatibility_raw = _table(runtime.get("compatibility", {}), "runtime.compatibility")
    _check_keys(compatibility_raw, {Role.COMMANDER.value, Role.LAND.value, Role.BUILD.value, Role.AIR.value, Role.NAVY.value}, "runtime.compatibility")
    compatibility_modes: dict[str, bool] = {}
    for role in roles:
        compatibility_modes[role.value] = _bool(
            compatibility_raw.get(role.value), f"runtime.compatibility.{role.value}", True
        )

    throttle = _table(runtime.get("throttle", {}), "runtime.throttle")
    _check_keys(
        throttle,
        {"delay_enabled", "delay_seconds", "rate_limit_enabled", "requests_per_minute"},
        "runtime.throttle",
    )
    delay_raw = throttle.get("delay_seconds", 0.0)
    if isinstance(delay_raw, bool) or not isinstance(delay_raw, (int, float)):
        raise ValueError("runtime.throttle.delay_seconds должен быть числом")
    delay_seconds = float(delay_raw)
    rpm_raw = throttle.get("requests_per_minute", 60)
    if type(rpm_raw) is not int:
        raise ValueError("runtime.throttle.requests_per_minute должен быть целым числом")
    requests_per_minute = rpm_raw
    if not math.isfinite(delay_seconds) or not 0 <= delay_seconds <= 3600:
        raise ValueError("runtime.throttle.delay_seconds должен быть от 0 до 3600")
    if not 1 <= requests_per_minute <= 10000:
        raise ValueError("runtime.throttle.requests_per_minute должен быть от 1 до 10000")

    parallelism = _table(runtime.get("parallelism", {}), "runtime.parallelism")
    _check_keys(parallelism, {"enabled", "max_requests"}, "runtime.parallelism")
    enabled_parallelism = _bool(parallelism.get("enabled"), "runtime.parallelism.enabled", False)
    raw_max_parallel = parallelism.get("max_requests", 1)
    if type(raw_max_parallel) is not int:
        raise ValueError("runtime.parallelism.max_requests должен быть целым числом")
    if not 1 <= raw_max_parallel <= 5:
        raise ValueError("runtime.parallelism.max_requests должен быть от 1 до 5")

    fast_enabled = _bool(runtime.get("fast_enabled"), "runtime.fast_enabled", False)
    fast = _table(all_models.get("fast", {}), "models.fast")
    _check_keys(
        fast,
        {"model", "base_url", "api_key_env", "fallback_models", "enable_thinking"},
        "models.fast",
    )
    fast_model_raw = fast.get("model", "gpt-4.1-mini")
    fast_base_url_raw = fast.get("base_url", "https://api.openai.com/v1")
    fast_key_env_raw = fast.get("api_key_env", "RWPILOT_FAST_API_KEY")
    fast_model = _string(fast_model_raw, "models.fast.model")
    fast_base_url = _string(fast_base_url_raw, "models.fast.base_url")
    fast_key_env = _string(fast_key_env_raw, "models.fast.api_key_env")
    if fast_enabled and not all((fast.get("model"), fast.get("base_url"), fast.get("api_key_env", "RWPILOT_FAST_API_KEY"))):
        raise ValueError("При runtime.fast_enabled=true укажите models.fast.model, base_url и api_key_env")
    if "enable_thinking" in fast and type(fast["enable_thinking"]) is not bool:
        raise ValueError("models.fast.enable_thinking должен быть логическим значением")
    fast_fallbacks = _fallbacks(fast.get("fallback_models", []), "models.fast.fallback_models")
    fast_candidates = normalize_models(fast_model, fast_fallbacks)

    match_directory_raw = runtime.get("match_directory", "matches")
    if not isinstance(match_directory_raw, str) or not match_directory_raw.strip():
        raise ValueError("runtime.match_directory должен быть непустой строкой")
    match_dir = Path(match_directory_raw)
    if not match_dir.is_absolute():
        match_dir = config_path.parent / match_dir

    return Settings(
        roles=roles,
        models=models,
        fast_model=fast_candidates[0],
        fast_base_url=fast_base_url,
        fast_key_env=fast_key_env,
        fast_fallback_models=fast_candidates[1:],
        fast_enabled=fast_enabled,
        allow_multiplayer=_bool(runtime.get("allow_multiplayer"), "runtime.allow_multiplayer", False),
        allow_forced_interrupt=_bool(runtime.get("allow_forced_interrupt"), "runtime.allow_forced_interrupt", False),
        match_directory=match_dir,
        model_mode=model_mode,
        artificial_delay_enabled=_bool(throttle.get("delay_enabled"), "runtime.throttle.delay_enabled", False),
        artificial_delay_seconds=delay_seconds,
        rate_limit_enabled=_bool(throttle.get("rate_limit_enabled"), "runtime.throttle.rate_limit_enabled", False),
        requests_per_minute=requests_per_minute,
        compatibility_modes=compatibility_modes,
        parallelism_enabled=enabled_parallelism,
        max_parallel_requests=raw_max_parallel,
    )
