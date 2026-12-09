from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import tempfile
import signal
import subprocess
import sys
import threading
import time
import tomllib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

# Direct ``python bridge\webui.py`` execution puts bridge/ rather than the
# project root at sys.path[0]. Resolve the root before importing project modules.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge.rts.bootstrap import ensure_config, load_secrets_into_environment

# Public re-export retained for older pilot.py copies that imported secrets here.

CONFIG = ROOT / "config.toml"
WEB = Path(__file__).with_name("web")
ROLES = ("commander", "land", "build", "air", "navy")
LOG_DIR = ROOT / "logs"
LOGGER = logging.getLogger("rwpilot")


def configure_logging() -> None:
    """Configure bounded UTF-8 logs without touching API-key values."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if LOGGER.handlers:
        return
    handler = RotatingFileHandler(
        LOG_DIR / "dashboard.log", maxBytes=2_000_000, backupCount=4, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(threadName)s] %(message)s"
    ))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


class Controller:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.process: subprocess.Popen | None = None
        self.started_at: str | None = None
        self.last_error: str | None = None
        self.log_path = ROOT / "logs" / "controller.log"

    def _log_tail(self, limit: int = 6000) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-limit:].strip()
        except OSError:
            return ""

    def status(self) -> dict:
        with self.lock:
            process = self.process
            running = process is not None and process.poll() is None
            if process is not None and not running:
                details = self._log_tail(4000)
                self.last_error = (
                    f"Контроллер завершился с кодом {process.returncode}; "
                    f"журнал: {self.log_path.relative_to(ROOT).as_posix()}"
                    + (f"\n{details}" if details else "")
                )
                self.process = None
            return {
                "running": running,
                "pid": process.pid if running else None,
                "started_at": self.started_at if running else None,
                "last_error": self.last_error,
            }

    def start(self, roles: list[str], objective: str) -> dict:
        if not roles or len(set(roles)) != len(roles) or any(role not in ROLES for role in roles):
            raise ValueError("Выберите одну или несколько допустимых ролей.")
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                raise RuntimeError("Контроллер уже запущен.")
            command = [
                sys.executable, "-u", str(ROOT / "bridge" / "pilot.py"),
                "--roles", ",".join(roles), "--objective", objective[:4000],
            ]
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if self.log_path.exists() and self.log_path.stat().st_size > 8 * 1024 * 1024:
                for index in range(3, 0, -1):
                    source = self.log_path.with_suffix(self.log_path.suffix + f".{index}")
                    target = self.log_path.with_suffix(self.log_path.suffix + f".{index + 1}")
                    if source.exists():
                        if index == 3 and target.exists():
                            target.unlink()
                        source.replace(target)
                self.log_path.replace(self.log_path.with_suffix(self.log_path.suffix + ".1"))
            log_handle = self.log_path.open("ab")
            try:
                log_handle.write(
                    (f"\n\n===== Controller start {datetime.now(timezone.utc).isoformat()} "
                     f"roles={','.join(roles)} =====\n").encode("utf-8")
                )
                log_handle.flush()
                self.process = subprocess.Popen(
                    command, cwd=ROOT, stdin=subprocess.DEVNULL,
                    stdout=log_handle, stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                )
            except Exception:
                LOGGER.exception("Unable to start controller process")
                log_handle.close()
                raise
            else:
                log_handle.close()
            # Catch import/configuration failures immediately instead of reporting a
            # misleading successful launch while the child is already exiting.
            time.sleep(0.25)
            exit_code = self.process.poll() if self.process is not None else None
            if exit_code is not None:
                self.process = None
                tail = self._log_tail(6000)
                detail = tail or "Подробности отсутствуют; проверьте logs/controller.log."
                self.last_error = f"Контроллер завершился сразу после запуска (код {exit_code}).\n{detail}"
                raise RuntimeError(self.last_error)
            self.started_at = datetime.now(timezone.utc).isoformat()
            self.last_error = None
            return self.status()

    def stop(self) -> dict:
        with self.lock:
            process = self.process
            if process is None or process.poll() is not None:
                self.process = None
                return self.status()
            try:
                if os.name == "nt":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.send_signal(signal.SIGINT)
                process.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
            self.process = None
            return self.status()


CONTROLLER = Controller()
RUNTIME_ENDPOINT = LOG_DIR / "runtime-endpoint.json"
AGENT_BUILD_LOCK = threading.Lock()


def runtime_debug_base_url(
    controller_status: dict | None = None, endpoint_path: Path | None = None
) -> str | None:
    """Resolve the debug API only when its endpoint belongs to our child process."""
    status = controller_status if controller_status is not None else CONTROLLER.status()
    if not isinstance(status, dict) or status.get("running") is not True:
        return None
    pid = status.get("pid")
    if type(pid) is not int or pid <= 0:
        return None
    source = endpoint_path or RUNTIME_ENDPOINT
    try:
        endpoint = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(endpoint, dict) or endpoint.get("pid") != pid:
        return None
    host = endpoint.get("host")
    port = endpoint.get("port")
    if host != "127.0.0.1" or type(port) is not int or not 1 <= port <= 65535:
        return None
    return f"http://{host}:{port}"


def _atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as temp:
            temp_name = temp.name
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp_name, path)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def _toml_value(value: object) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return repr(value)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise ValueError(f"Неподдерживаемое значение TOML: {type(value).__name__}")


def _dump_toml(data: dict) -> str:
    lines: list[str] = []

    def emit(table: dict, prefix: tuple[str, ...] = ()) -> None:
        scalars = [(key, value) for key, value in table.items() if not isinstance(value, dict)]
        children = [(key, value) for key, value in table.items() if isinstance(value, dict)]
        if prefix:
            if lines:
                lines.append("")
            lines.append("[" + ".".join(prefix) + "]")
        for key, value in scalars:
            lines.append(f"{key} = {_toml_value(value)}")
        for key, child in children:
            emit(child, prefix + (key,))

    emit(data)
    return "\n".join(lines) + "\n"


def read_config() -> dict:
    ensure_config()
    with CONFIG.open("rb") as stream:
        raw = tomllib.load(stream)
    runtime = raw.get("runtime", {})
    models = raw.get("models", {})
    mode = str(runtime.get("model_mode", "individual"))
    providers = raw.get("providers", {})
    shared = models.get("shared") or models.get("commander", {})
    shared_provider_name = str(shared.get("provider", "openai"))
    shared_provider = providers.get(shared_provider_name, {})
    role_models = {}
    for role in ROLES:
        item = shared if mode == "shared" else models.get(role, {})
        provider_name = str(item.get("provider", "shared" if mode == "shared" else "openai"))
        provider = providers.get(provider_name, {})
        role_models[role] = {
            "model": str(item.get("model", item.get("alias", ""))),
            "fallback_models": list(item.get("fallback_models", [])) if isinstance(item.get("fallback_models", []), list) else [],
            "base_url": str(item.get("base_url", provider.get("base_url", ""))),
            "effort": str(item.get("effort", "none")),
            "api_key_env": str(item.get("api_key_env", provider.get("api_key_env", "RWPILOT_SHARED_API_KEY" if mode == "shared" else f"RWPILOT_{role.upper()}_API_KEY"))),
        }
    fast = models.get("fast", {})
    fast_key_env = str(fast.get("api_key_env", "RWPILOT_FAST_API_KEY"))
    key_names = {item["api_key_env"] for item in role_models.values()} | {fast_key_env}
    configured_keys: set[str] = {name for name in key_names if os.environ.get(name)}
    secret_path = ROOT / "secret.toml"
    if secret_path.is_file():
        try:
            with secret_path.open("rb") as stream:
                secret = tomllib.load(stream)
            configured_keys.update(
                name for name, value in secret.get("keys", {}).items()
                if name in key_names and isinstance(value, str) and bool(value)
            )
            if secret.get("fast", {}).get("api_key"):
                configured_keys.add(fast_key_env)
        except (OSError, tomllib.TOMLDecodeError, AttributeError):
            LOGGER.exception("Unable to inspect secret.toml metadata")
    return {
        "roles": [role for role in runtime.get("roles", []) if role in ROLES],
        "model_mode": mode,
        "fast_enabled": bool(runtime.get("fast_enabled", False)),
        "allow_multiplayer": bool(runtime.get("allow_multiplayer", False)),
        "compatibility_modes": {
            role: runtime.get("compatibility", {}).get(role, True)
            for role in ROLES
        },
        "models": role_models,
        "shared_model": str(shared.get("model", "")),
        "shared_fallback_models": list(shared.get("fallback_models", [])) if isinstance(shared.get("fallback_models", []), list) else [],
        "shared_base_url": str(shared.get("base_url", shared_provider.get("base_url", ""))),
        "shared_effort": str(shared.get("effort", "none")),
        "shared_api_key_env": str(shared.get("api_key_env", shared_provider.get("api_key_env", "RWPILOT_SHARED_API_KEY"))),
        "fast_model": str(fast.get("model", "")),
        "fast_fallback_models": list(fast.get("fallback_models", [])) if isinstance(fast.get("fallback_models", []), list) else [],
        "fast_base_url": str(fast.get("base_url", "")),
        "fast_key_env": fast_key_env,
        "fast_key_configured": fast_key_env in configured_keys,
        "role_keys_configured": {role: item["api_key_env"] in configured_keys for role, item in role_models.items()},
        "throttle": runtime.get("throttle", {}),
        "parallelism": runtime.get("parallelism", {}),
    }


def save_roles(roles: list[str]) -> None:
    ensure_config()
    if not isinstance(roles, list) or not roles or any(not isinstance(role, str) for role in roles) or len(set(roles)) != len(roles) or any(role not in ROLES for role in roles):
        raise ValueError("Некорректный список ролей.")
    raw = CONFIG.read_text(encoding="utf-8")
    import re
    replacement = "roles = [" + ", ".join(json.dumps(role) for role in roles) + "]"
    updated, count = re.subn(r"(?m)^roles\s*=\s*\[[^\]]*\]\s*$", replacement, raw, count=1)
    if count != 1:
        raise RuntimeError("Не удалось безопасно обновить runtime.roles в config.toml.")
    tomllib.loads(updated)
    _atomic_text(CONFIG, updated)


def save_configuration(body: dict) -> None:
    import re
    ensure_config()
    mode = body.get("model_mode", "shared")
    if mode not in {"shared", "individual"}:
        raise ValueError("model_mode должен быть shared или individual")
    current = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    runtime = current.setdefault("runtime", {})
    models = current.setdefault("models", {})
    providers = current.setdefault("providers", {})
    secrets: dict = {}
    secret_path = ROOT / "secret.toml"
    if secret_path.is_file():
        with secret_path.open("rb") as stream:
            secrets = tomllib.load(stream)
    keys = secrets.setdefault("keys", {})

    def clean_model(item: object, label: str) -> tuple[str, str, str, str | None, list[str]]:
        if not isinstance(item, dict):
            raise ValueError(f"Не заданы параметры модели: {label}")
        model = str(item.get("model", "")).strip()
        base_url = str(item.get("base_url", "")).strip().rstrip("/")
        effort = str(item.get("effort", "none"))
        api_key = item.get("api_key")
        if not model or len(model) > 200:
            raise ValueError(f"Укажите техническое имя модели для {label} (до 200 символов).")
        if not (base_url.startswith("https://") or base_url.startswith("http://127.0.0.1") or base_url.startswith("http://localhost")):
            raise ValueError(f"Некорректный Base URL для {label}: требуется HTTPS или локальный HTTP.")
        if effort not in {"none", "low", "medium", "high", "max"}:
            raise ValueError(f"Некорректный reasoning effort для {label}.")
        if api_key is not None and not isinstance(api_key, str):
            raise ValueError(f"Некорректный API-ключ для {label}.")
        fallbacks_raw = item.get("fallback_models", [])
        if isinstance(fallbacks_raw, str):
            fallbacks_raw = fallbacks_raw.splitlines()
        if not isinstance(fallbacks_raw, list) or any(not isinstance(value, str) for value in fallbacks_raw):
            raise ValueError(f"Список резервных моделей для {label} должен быть массивом строк.")
        fallbacks: list[str] = []
        for candidate in fallbacks_raw:
            candidate = candidate.strip()
            if not candidate or candidate == model or candidate in fallbacks:
                continue
            if len(candidate) > 200:
                raise ValueError(f"Имя резервной модели для {label} длиннее 200 символов.")
            fallbacks.append(candidate)
        if len(fallbacks) > 8:
            raise ValueError(f"Для {label} разрешено не более 8 резервных моделей.")
        return model, base_url, effort, api_key or None, fallbacks

    if mode == "shared":
        model, base_url, effort, api_key, fallbacks = clean_model(body.get("shared"), "общей модели")
        previous_shared = models.get("shared") or models.get("commander", {})
        previous_provider = providers.get(previous_shared.get("provider", ""), {})
        env_name = str(previous_shared.get("api_key_env", previous_provider.get("api_key_env", "RWPILOT_SHARED_API_KEY")))
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
            raise ValueError("Некорректное имя переменной API-ключа в существующей конфигурации.")
        models["shared"] = {"provider": "shared", "model": model, "fallback_models": fallbacks, "effort": effort, "api_key_env": env_name}
        providers["shared"] = {"base_url": base_url, "api_key_env": env_name}
        if api_key:
            keys[env_name] = api_key
    else:
        role_payload = body.get("models")
        if not isinstance(role_payload, dict):
            raise ValueError("Не переданы настройки моделей ролей.")
        for role in ROLES:
            model, base_url, effort, api_key, fallbacks = clean_model(role_payload.get(role), role)
            previous_item = models.get(role, {})
            previous_provider = providers.get(previous_item.get("provider", ""), {})
            env_name = str(previous_item.get("api_key_env", previous_provider.get("api_key_env", f"RWPILOT_{role.upper()}_API_KEY")))
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
                raise ValueError(f"Некорректное имя переменной API-ключа для роли {role}.")
            provider_name = f"role_{role}"
            models[role] = {"provider": provider_name, "model": model, "fallback_models": fallbacks, "effort": effort, "api_key_env": env_name}
            providers[provider_name] = {"base_url": base_url, "api_key_env": env_name}
            if api_key:
                keys[env_name] = api_key

    fast_model, fast_url, _, fast_key, fast_fallbacks = clean_model(body.get("fast"), "быстрого слоя")
    fast_env = str(current.get("models", {}).get("fast", {}).get("api_key_env", "RWPILOT_FAST_API_KEY"))
    models["fast"] = {
        "model": fast_model, "fallback_models": fast_fallbacks, "base_url": fast_url,
        "api_key_env": fast_env, "enable_thinking": False,
    }
    if fast_key:
        keys[fast_env] = fast_key
    runtime["model_mode"] = mode
    compatibility = body.get("compatibility_modes", runtime.get("compatibility", {}))
    if not isinstance(compatibility, dict):
        raise ValueError("compatibility_modes должен быть объектом с настройками ролей.")
    normalized_compatibility: dict[str, bool] = {}
    for role in ROLES:
        value = compatibility.get(role, True)
        if not isinstance(value, bool):
            raise ValueError(f"Режим совместимости для роли {role} должен быть логическим значением.")
        normalized_compatibility[role] = value
    runtime["compatibility"] = normalized_compatibility
    throttle = body.get("throttle", {})
    if not isinstance(throttle, dict):
        raise ValueError("Некорректные настройки ограничения запросов.")
    delay = float(throttle.get("delay_seconds", 0))
    rpm = int(throttle.get("requests_per_minute", 60))
    if not 0 <= delay <= 3600 or not 1 <= rpm <= 10000:
        raise ValueError("Задержка должна быть 0–3600 секунд, лимит — 1–10000 запросов/мин.")
    runtime["throttle"] = {
        "delay_enabled": bool(throttle.get("delay_enabled", False)),
        "delay_seconds": delay,
        "rate_limit_enabled": bool(throttle.get("rate_limit_enabled", False)),
        "requests_per_minute": rpm,
    }
    parallelism = body.get("parallelism", runtime.get("parallelism", {}))
    if not isinstance(parallelism, dict):
        raise ValueError("Некорректные настройки параллельности.")
    enabled_parallelism = parallelism.get("enabled", False)
    max_parallel = parallelism.get("max_requests", 1)
    if type(enabled_parallelism) is not bool or type(max_parallel) is not int:
        raise ValueError("Флаг параллельности должен быть логическим, лимит — целым числом.")
    if not 1 <= max_parallel <= 5:
        raise ValueError("Параллельность должна быть от 1 до 5 запросов.")
    runtime["parallelism"] = {
        "enabled": enabled_parallelism,
        "max_requests": max_parallel,
    }
    rendered = _dump_toml(current)
    tomllib.loads(rendered)
    _atomic_text(CONFIG, rendered)
    _atomic_text(secret_path, _dump_toml(secrets))
    LOGGER.info("Saved provider configuration; mode=%s, roles=%s", mode, ",".join(ROLES))


def save_multiplayer_permission(enabled: object, consent_confirmed: object = False) -> dict:
    if not isinstance(enabled, bool):
        raise ValueError("Параметр allow_multiplayer должен быть логическим значением.")
    if enabled and consent_confirmed is not True:
        raise ValueError("Для включения мультиплеера требуется явное подтверждение согласия всех участников.")
    if CONTROLLER.status()["running"]:
        raise RuntimeError("Сначала остановите контроллер. Разрешение мультиплеера применяется при следующем запуске игры с агентом.")
    ensure_config()
    raw = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    raw.setdefault("runtime", {})["allow_multiplayer"] = enabled
    rendered = _dump_toml(raw)
    tomllib.loads(rendered)
    _atomic_text(CONFIG, rendered)
    LOGGER.info("Multiplayer permission changed: enabled=%s; consent_confirmed=%s", enabled, consent_confirmed is True)
    return {"allow_multiplayer": enabled}


def _secret_for(env_name: str, supplied: object = None) -> str:
    if isinstance(supplied, str) and supplied.strip():
        return supplied.strip()
    existing = os.environ.get(env_name, "")
    if existing:
        return existing
    secret_path = ROOT / "secret.toml"
    if secret_path.is_file():
        with secret_path.open("rb") as stream:
            secret = tomllib.load(stream)
        value = secret.get("keys", {}).get(env_name)
        if isinstance(value, str) and value:
            return value
        if env_name in {"SILICONFLOW_API_KEY", "RWPILOT_FAST_API_KEY"}:
            value = secret.get("fast", {}).get("api_key")
            if isinstance(value, str) and value:
                return value
    raise ValueError(f"Не найден API-ключ для {env_name}. Введите его или сохраните в secret.toml.")


def rebuild_game_agent() -> dict:
    """Build a new immutable agent JAR without touching the running game."""
    from bridge.rts.game_launcher import (
        _build_agent, activate_agent_jar, agent_jar_for_sources,
        configured_game_directory, discover_game_dir,
    )
    if os.name != "nt":
        raise RuntimeError("Пересборка Java-агента через панель доступна только в Windows.")
    with AGENT_BUILD_LOCK:
        game_dir = discover_game_dir(ROOT, configured_game_directory(CONFIG))
        jar_path = agent_jar_for_sources(ROOT)
        built = not jar_path.is_file()
        _build_agent(ROOT, game_dir, jar_path)
        if not jar_path.is_file():
            raise RuntimeError("Сборка не создала JAR игрового агента.")
        activate_agent_jar(ROOT, jar_path)
        import hashlib
        digest = hashlib.sha256(jar_path.read_bytes()).hexdigest()
        return {
            "ok": True,
            "built": built,
            "jar": jar_path.relative_to(ROOT).as_posix(),
            "sha256": digest,
            "changed": built,
            "applies_after_game_restart": True,
            "message": (
                "Создана новая сборка и назначена для следующего запуска Rusted Warfare."
                if built else
                "Сборка уже соответствует текущим исходникам; эта версия назначена для следующего запуска Rusted Warfare."
            ),
        }


class ApiProbeError(RuntimeError):
    """A provider probe failure with an optional upstream HTTP status."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def test_openai_compatible(item: object, env_name: str, label: str) -> dict:
    """Send a minimal Chat Completions request without persisting form data."""
    import urllib.error
    import urllib.request

    if not isinstance(item, dict):
        raise ValueError(f"Не переданы параметры для {label}.")
    model = str(item.get("model", "")).strip()
    base_url = str(item.get("base_url", "")).strip().rstrip("/")
    if not model or len(model) > 200:
        raise ValueError(f"Укажите техническое имя модели для {label}.")
    if not (base_url.startswith("https://") or base_url.startswith("http://127.0.0.1") or base_url.startswith("http://localhost")):
        raise ValueError(f"Некорректный Base URL для {label}.")
    key = _secret_for(env_name, item.get("api_key"))
    endpoint = base_url if base_url.endswith("/chat/completions") else base_url + "/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 8,
        "stream": False,
    }
    effort = str(item.get("effort", "none"))
    if effort in {"low", "medium", "high", "max"}:
        payload["reasoning_effort"] = effort
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(65537)
            status = response.status
    except urllib.error.HTTPError as exc:
        # Never expose upstream bodies: gateways may echo request headers or secrets.
        raise ApiProbeError(f"Провайдер вернул HTTP {exc.code}.", exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = "тайм-аут ожидания ответа" if isinstance(exc, TimeoutError) else "ошибка соединения или TLS"
        raise ApiProbeError(f"{reason}.") from None
    if len(raw) > 65536:
        raise ApiProbeError("Ответ провайдера слишком большой.", status)
    try:
        result = json.loads(raw.decode("utf-8"))
        content = result["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError, UnicodeError):
        raise ApiProbeError("Получен некорректный ответ Chat Completions.", status) from None
    if not isinstance(content, (str, list)) or not content:
        raise ApiProbeError("Модель вернула пустой или неподдерживаемый ответ.", status)
    return {"ok": True, "status": status, "model": model, "message": "Соединение установлено, модель ответила."}


def _api_probe_result(item: object, env_name: str, label: str, target: str) -> dict:
    model = item.get("model", "") if isinstance(item, dict) else ""
    try:
        result = test_openai_compatible(item, env_name, label)
        return {"target": target, **result}
    except ApiProbeError as exc:
        LOGGER.info("API probe failed: target=%s status=%s", target, exc.status or "connection")
        return {
            "target": target,
            "ok": False,
            "status": exc.status,
            "model": str(model)[:200],
            "message": str(exc),
        }
    except (ValueError, RuntimeError, OSError) as exc:
        LOGGER.info("API probe rejected: target=%s reason=%s", target, type(exc).__name__)
        return {
            "target": target,
            "ok": False,
            "status": None,
            "model": str(model)[:200],
            "message": str(exc),
        }


def test_provider_configuration(body: dict, config: dict) -> dict:
    mode = body.get("model_mode", config.get("model_mode", "individual"))
    if mode == "shared":
        result = _api_probe_result(
            body.get("shared"),
            config.get("shared_api_key_env", "RWPILOT_SHARED_API_KEY"),
            "Общая модель",
            "shared",
        )
        return {"ok": result["ok"], "mode": mode, "results": [result], "message": result["message"]}
    if mode != "individual":
        raise ValueError("Неизвестный режим моделей.")
    models = body.get("models")
    if not isinstance(models, dict):
        raise ValueError("Не переданы настройки моделей ролей.")
    results = []
    for role in ROLES:
        role_config = config.get("models", {}).get(role, {})
        env_name = role_config.get("api_key_env", f"RWPILOT_{role.upper()}_API_KEY")
        results.append(_api_probe_result(models.get(role), env_name, role, role))
    failed = [result["target"] for result in results if not result["ok"]]
    ok_count = len(results) - len(failed)
    message = (
        f"Проверка успешна: {ok_count}/{len(results)} API ролей."
        if not failed else f"Не прошли проверку: {', '.join(failed)} ({ok_count}/{len(results)} успешно)."
    )
    return {"ok": not failed, "mode": mode, "results": results, "message": message}


def _role_label(role: str) -> str:
    return {
        "commander": "Главнокомандующий",
        "land": "Сухопутные войска",
        "build": "Строительство",
        "air": "Авиация",
        "navy": "Флот",
    }[role]


def test_single_role_configuration(body: dict, config: dict) -> dict:
    role = body.get("role")
    if role not in ROLES:
        raise ValueError("Неизвестная роль модели.")
    models = body.get("models")
    if not isinstance(models, dict):
        raise ValueError("Не переданы настройки моделей ролей.")
    env_name = config.get("models", {}).get(role, {}).get("api_key_env", f"RWPILOT_{role.upper()}_API_KEY")
    result = _api_probe_result(models.get(role), env_name, _role_label(role), role)
    return {"ok": result["ok"], "results": [result], "message": result["message"]}


def test_fast_configuration(body: dict, config: dict) -> dict:
    result = _api_probe_result(
        body.get("fast"),
        config.get("fast_key_env", "RWPILOT_FAST_API_KEY"),
        "Быстрый слой",
        "fast",
    )
    return {"ok": result["ok"], "results": [result], "message": result["message"]}


class Handler(BaseHTTPRequestHandler):
    server_version = "RWPilotDashboard/1.0"

    def log_message(self, fmt: str, *args) -> None:
        LOGGER.info("HTTP %s - %s", self.client_address[0], fmt % args)

    def _json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > 16_384:
            raise ValueError("Некорректный размер запроса.")
        value = json.loads(self.rfile.read(length))
        if not isinstance(value, dict):
            raise ValueError("Ожидался JSON-объект.")
        return value

    def do_GET(self) -> None:
        try:
            self._do_get()
        except (BrokenPipeError, ConnectionResetError):
            LOGGER.debug("Client disconnected while receiving GET response")
        except Exception:
            LOGGER.exception("Unhandled GET failure for %s", self.path)
            try:
                self._json(500, {"error": "Внутренняя ошибка панели. Подробности записаны в logs/dashboard.log."})
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _do_get(self) -> None:
        path = urlparse(self.path).path
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            return
        if path == "/api/status":
            self._json(200, {"controller": CONTROLLER.status(), "config": read_config()})
            return
        if path in {"/api/runtime", "/api/model-events"}:
            import urllib.error
            import urllib.request
            upstream_path = "/api/summary" if path == "/api/runtime" else "/api/events?limit=100"
            try:
                base_url = runtime_debug_base_url()
                if base_url is None:
                    raise OSError("Runtime debug endpoint is unavailable")
                with urllib.request.urlopen(f"{base_url}{upstream_path}", timeout=0.5) as response:
                    payload = json.loads(response.read(2_000_000).decode("utf-8"))
                if path == "/api/runtime":
                    self._json(200, {"available": True, "summary": payload})
                else:
                    self._json(200, {"available": True, **payload})
            except (OSError, urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError):
                if path == "/api/runtime":
                    self._json(200, {"available": False, "summary": None})
                else:
                    self._json(200, {"available": False, "events": []})
            return
        if path == "/api/logs":
            lines = []
            if CONTROLLER.log_path.is_file():
                try:
                    with CONTROLLER.log_path.open("r", encoding="utf-8", errors="replace") as stream:
                        lines = stream.readlines()[-100:]
                except OSError:
                    LOGGER.exception("Unable to read controller log")
            self._json(200, {"lines": "".join(lines)})
            return
        if path == "/":
            target = WEB / "index.html"
        elif path == "/app.js":
            target = WEB / "app.js"
        elif path == "/style.css":
            target = WEB / "style.css"
        else:
            self.send_error(404)
            return
        if not target.is_file():
            self.send_error(404)
            return
        content = target.read_bytes()
        content_type = "text/html; charset=utf-8" if target.suffix == ".html" else (
            "text/javascript; charset=utf-8" if target.suffix == ".js" else "text/css; charset=utf-8"
        )
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self) -> None:
        try:
            self._do_post()
        except (BrokenPipeError, ConnectionResetError):
            LOGGER.debug("Client disconnected while receiving POST response")
        except Exception:
            LOGGER.exception("Unhandled POST failure for %s", self.path)
            try:
                self._json(500, {"error": "Внутренняя ошибка панели. Подробности записаны в logs/dashboard.log."})
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _do_post(self) -> None:
        # The service binds only to loopback; reject foreign Host headers as an extra guard.
        host_header = self.headers.get("Host", "")
        host = (urlparse("//" + host_header).hostname or "").lower()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            self._json(403, {"error": "Доступ разрешён только с этого компьютера."})
            return
        origin = self.headers.get("Origin")
        if origin:
            parsed_origin = urlparse(origin)
            if parsed_origin.scheme != "http" or parsed_origin.netloc.lower() != host_header.lower():
                self._json(403, {"error": "Межсайтовый запрос отклонён."})
                return
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "Требуется Content-Type: application/json."})
            return
        try:
            body = self._body()
            path = urlparse(self.path).path
            if path in {"/api/runtime/map-image", "/api/runtime/ai", "/api/runtime/ai/restart", "/api/runtime/model-rotation"}:
                import urllib.error
                import urllib.request
                operation = {
                    "/api/runtime/map-image": ("map-image", {"enabled": body.get("enabled")}),
                    "/api/runtime/ai": ("ai-enabled", {"enabled": body.get("enabled")}),
                    "/api/runtime/ai/restart": ("ai-restart", {}),
                    "/api/runtime/model-rotation": ("model-rotation", body),
                }[path]
                base_url = runtime_debug_base_url()
                if base_url is None:
                    self._json(409, {"error": "Runtime недоступен. Сначала запустите контроллер."})
                    return
                request = urllib.request.Request(
                    base_url + "/api/control/" + operation[0],
                    data=json.dumps(operation[1]).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(request, timeout=1.0) as response:
                        result = json.loads(response.read(65536).decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    self._json(409, {"error": f"Runtime отклонил изменение (HTTP {exc.code})."})
                    return
                except (OSError, urllib.error.URLError, TimeoutError):
                    self._json(409, {"error": "Runtime недоступен. Сначала запустите контроллер."})
                    return
            elif path == "/api/agent/rebuild":
                result = rebuild_game_agent()
            elif path == "/api/start":
                result = CONTROLLER.start(body.get("roles", []), str(body.get("objective", "")))
            elif path == "/api/stop":
                result = CONTROLLER.stop()
            elif path == "/api/config/multiplayer":
                result = save_multiplayer_permission(body.get("allow_multiplayer"), body.get("consent_confirmed", False))
                result["config"] = read_config()
            elif path == "/api/config/roles":
                save_roles(body.get("roles", []))
                result = {"config": read_config()}
            elif path == "/api/config":
                save_configuration(body)
                result = {"config": read_config()}
            elif path == "/api/test-provider":
                result = test_provider_configuration(body, read_config())
            elif path == "/api/test-role":
                result = test_single_role_configuration(body, read_config())
            elif path == "/api/test-fast":
                result = test_fast_configuration(body, read_config())
            else:
                self._json(404, {"error": "Неизвестный API-маршрут."})
                return
            self._json(200, result)
        except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)})


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Локальная веб-панель Rusted Warfare LLM Pilot RU")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("Веб-панель разрешено публиковать только на loopback-интерфейсе.")
    configure_logging()
    ensure_config()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    LOGGER.info("Dashboard started at http://%s:%s", args.host, args.port)
    print(f"Веб-панель: http://127.0.0.1:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        CONTROLLER.stop()
        server.server_close()
        LOGGER.info("Dashboard stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
