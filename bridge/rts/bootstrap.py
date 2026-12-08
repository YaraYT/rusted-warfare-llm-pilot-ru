from __future__ import annotations

import logging
import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOGGER = logging.getLogger("rwpilot")

def ensure_config(root: str | Path = ROOT) -> Path:
    """Create a first-run config from the tracked example, without overwriting user data."""
    root = Path(root)
    config_path = root / "config.toml"
    if config_path.is_file():
        return config_path
    template = root / "config.example.toml"
    if not template.is_file():
        raise FileNotFoundError(
            f"Не найден config.toml и отсутствует шаблон {template.name}. "
            "Восстановите шаблон конфигурации из дистрибутива."
        )
    config_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with config_path.open("xb") as target:
            target.write(template.read_bytes())
            target.flush()
            os.fsync(target.fileno())
        LOGGER.info("Создана начальная конфигурация: %s", config_path.name)
    except FileExistsError:
        # Another dashboard request may have won the first-run race.
        pass
    return config_path


def load_secrets_into_environment(root: str | Path = ROOT) -> None:
    """Load local secrets into configured environment names; never log secret contents."""
    root = Path(root)
    config_path = ensure_config(root)
    with config_path.open("rb") as stream:
        config = tomllib.load(stream)
    secret_path = root / "secret.toml"
    if not secret_path.is_file():
        return
    with secret_path.open("rb") as stream:
        secrets = tomllib.load(stream)
    keys = secrets.get("keys", {})
    if isinstance(keys, dict):
        for env_name, value in keys.items():
            if isinstance(env_name, str) and isinstance(value, str) and value and not os.environ.get(env_name):
                os.environ[env_name] = value
    # Backward-compatible fast key format used by earlier project versions.
    fast_key = secrets.get("fast", {}).get("api_key") if isinstance(secrets.get("fast", {}), dict) else None
    fast_env = config.get("models", {}).get("fast", {}).get("api_key_env", "RWPILOT_FAST_API_KEY")
    if isinstance(fast_key, str) and fast_key and not os.environ.get(fast_env):
        os.environ[fast_env] = fast_key
    # Provider and role sections are accepted as a convenient local format.
    configured = config.get("providers", {})
    for provider_name, provider in configured.items():
        secret = secrets.get("providers", {}).get(provider_name, {})
        env_name = provider.get("api_key_env") if isinstance(provider, dict) else None
        value = secret.get("api_key") if isinstance(secret, dict) else None
        if env_name and isinstance(value, str) and value and not os.environ.get(env_name):
            os.environ[env_name] = value

