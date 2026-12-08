from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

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


def load_settings(path: str | Path) -> Settings:
    config_path = Path(path)
    with config_path.open("rb") as handle:
        raw = tomllib.load(handle)
    runtime = raw["runtime"]
    roles = tuple(Role(role) for role in runtime["roles"])
    allowed = {Role.COMMANDER, Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}
    if not roles or not set(roles) <= allowed or len(set(roles)) != len(roles):
        raise ValueError("select one or more distinct slow roles")
    providers = raw.get("providers", {})
    model_mode = str(runtime.get("model_mode", "individual"))
    if model_mode not in {"shared", "individual"}:
        raise ValueError("runtime.model_mode must be shared or individual")
    models: dict[str, ModelSettings] = {}
    shared_item = raw.get("models", {}).get("shared", {})
    for role in roles:
        if model_mode == "shared":
            item = shared_item or raw["models"].get("commander", {})
        else:
            item = raw["models"][role.value]
        provider_name = str(item.get("provider", "shared" if model_mode == "shared" else "custom"))
        provider = providers.get(provider_name, {})
        model_id = str(item.get("model", item.get("alias", ""))).strip()
        base_url = str(item.get("base_url", provider.get("base_url", ""))).strip()
        default_key_env = "RWPILOT_SHARED_API_KEY" if model_mode == "shared" else f"RWPILOT_{role.value.upper()}_API_KEY"
        key_env = str(item.get("api_key_env", provider.get("api_key_env", default_key_env))).strip()
        effort = str(item.get("effort", "high" if role == Role.COMMANDER else "max"))
        if not model_id or not base_url or not key_env:
            raise ValueError(f"incomplete provider/model configuration for {role.value}")
        fallbacks_raw = item.get("fallback_models", [])
        if not isinstance(fallbacks_raw, list) or any(not isinstance(value, str) for value in fallbacks_raw):
            raise ValueError(f"models.{role.value}.fallback_models must be a string array")
        candidates = normalize_models(model_id, fallbacks_raw)
        models[role.value] = ModelSettings(model_id, effort, provider_name, model_id, base_url, key_env, candidates[1:])
    compatibility_raw = runtime.get("compatibility", {})
    if not isinstance(compatibility_raw, dict):
        raise ValueError("runtime.compatibility must be a role-to-boolean table")
    compatibility_modes: dict[str, bool] = {}
    for role in roles:
        value = compatibility_raw.get(role.value, True)
        if not isinstance(value, bool):
            raise ValueError(f"runtime.compatibility.{role.value} must be a boolean")
        compatibility_modes[role.value] = value
    throttle = runtime.get("throttle", {})
    delay_seconds = float(throttle.get("delay_seconds", 0.0))
    requests_per_minute = int(throttle.get("requests_per_minute", 60))
    if not 0 <= delay_seconds <= 3600:
        raise ValueError("runtime.throttle.delay_seconds must be between 0 and 3600")
    if not 1 <= requests_per_minute <= 10000:
        raise ValueError("runtime.throttle.requests_per_minute must be between 1 and 10000")
    parallelism = runtime.get("parallelism", {})
    if not isinstance(parallelism, dict):
        raise ValueError("runtime.parallelism must be a table")
    enabled_parallelism = parallelism.get("enabled", False)
    raw_max_parallel = parallelism.get("max_requests", 1)
    if type(enabled_parallelism) is not bool or type(raw_max_parallel) is not int:
        raise ValueError("runtime.parallelism requires boolean enabled and integer max_requests")
    max_parallel_requests = raw_max_parallel
    if not 1 <= max_parallel_requests <= 5:
        raise ValueError("runtime.parallelism.max_requests must be between 1 and 5")
    fast = raw["models"]["fast"]
    fast_fallbacks_raw = fast.get("fallback_models", [])
    if not isinstance(fast_fallbacks_raw, list) or any(not isinstance(value, str) for value in fast_fallbacks_raw):
        raise ValueError("models.fast.fallback_models must be a string array")
    fast_candidates = normalize_models(str(fast.get("model", "")).strip(), fast_fallbacks_raw)
    # `enable_thinking` was a vendor-specific extension in older configs.
    # It is accepted for backwards compatibility but never required or sent.
    match_dir = Path(runtime["match_directory"])
    if not match_dir.is_absolute():
        match_dir = config_path.parent / match_dir
    return Settings(
        roles=roles,
        models=models,
        fast_model=fast["model"],
        fast_base_url=fast["base_url"],
        fast_key_env=fast.get("api_key_env", "RWPILOT_FAST_API_KEY"),
        fast_fallback_models=fast_candidates[1:],
        fast_enabled=bool(runtime["fast_enabled"]),
        allow_multiplayer=bool(runtime.get("allow_multiplayer", False)),
        allow_forced_interrupt=bool(runtime["allow_forced_interrupt"]),
        match_directory=match_dir,
        model_mode=model_mode,
        artificial_delay_enabled=bool(throttle.get("delay_enabled", False)),
        artificial_delay_seconds=delay_seconds,
        rate_limit_enabled=bool(throttle.get("rate_limit_enabled", False)),
        requests_per_minute=requests_per_minute,
        compatibility_modes=compatibility_modes,
        parallelism_enabled=enabled_parallelism,
        max_parallel_requests=max_parallel_requests,
    )
