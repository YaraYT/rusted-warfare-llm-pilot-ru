from __future__ import annotations

import hashlib
import os
import re
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Callable

AGENT_PORT = 41234
AGENT_DIST_DIR = Path("agent") / "dist"
AGENT_ACTIVE_POINTER = "active-agent.txt"


def agent_jar_for_sources(root: Path) -> Path:
    """Return an immutable, source-fingerprinted JAR path.

    Rebuilding changed Java code while a game is running must not replace the
    JAR currently loaded by the JVM. A new source fingerprint therefore gets
    a new filename; the active pointer is used by the next game launch.
    """
    agent_root = root / "agent"
    inputs = [agent_root / "build.py", agent_root / "sources.txt", agent_root / "manifest.txt"]
    inputs.extend(sorted((agent_root / "src").rglob("*.java")))
    digest = hashlib.sha256()
    for path in inputs:
        if not path.is_file():
            raise RuntimeError(f"Не найден файл сборки игрового агента: {path.relative_to(root)}")
        digest.update(path.relative_to(agent_root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError as exc:
            raise RuntimeError(f"Не удалось прочитать файл агента {path.name}: {exc}") from exc
        digest.update(b"\0")
    return root / AGENT_DIST_DIR / f"rw-rebuild-agent-{digest.hexdigest()[:16]}.jar"


def activate_agent_jar(root: Path, jar_path: Path) -> None:
    """Atomically select a built JAR for the next game launch."""
    dist = (root / AGENT_DIST_DIR).resolve()
    resolved = jar_path.resolve()
    try:
        resolved.relative_to(dist)
    except ValueError as exc:
        raise ValueError("JAR игрового агента должен находиться в agent/dist") from exc
    if not resolved.is_file() or not re.fullmatch(r"rw-rebuild-agent-[0-9a-f]{16}\.jar", resolved.name):
        raise ValueError("Некорректный JAR игрового агента")
    dist.mkdir(parents=True, exist_ok=True)
    pointer = dist / AGENT_ACTIVE_POINTER
    temporary = pointer.with_suffix(pointer.suffix + ".tmp")
    temporary.write_text(resolved.name + "\n", encoding="ascii")
    os.replace(temporary, pointer)


def valid_game_dir(path: Path) -> bool:
    return (path / "game-lib.jar").is_file() and (path / "jvm64" / "bin" / "java.exe").is_file()


def _steam_roots() -> list[Path]:
    roots: list[Path] = []
    if os.name == "nt":
        try:
            import winreg
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for key_name in (
                    r"Software\Valve\Steam",
                    r"Software\WOW6432Node\Valve\Steam",
                ):
                    try:
                        with winreg.OpenKey(hive, key_name) as key:
                            value, _ = winreg.QueryValueEx(key, "SteamPath")
                            roots.append(Path(value))
                    except OSError:
                        pass
        except ImportError:
            pass
    for drive in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        roots.extend((
            Path(f"{drive}:/Steam"),
            Path(f"{drive}:/SteamLibrary"),
            Path(f"{drive}:/Games/Steam"),
        ))
    return roots


def discover_game_dir(root: Path, configured: str = "") -> Path:
    candidates: list[Path] = []
    env_value = os.environ.get("GAME_DIR", "").strip().strip('"')
    if configured.strip():
        candidates.append(Path(os.path.expandvars(configured.strip().strip('"'))))
    if env_value:
        candidates.append(Path(os.path.expandvars(env_value)))

    for steam_root in _steam_roots():
        candidates.append(steam_root / "steamapps" / "common" / "Rusted Warfare")
        library_file = steam_root / "steamapps" / "libraryfolders.vdf"
        try:
            text = library_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Steam's VDF stores library paths in quoted "path" values.
        import re
        for raw in re.findall(r'"path"\s*"([^"]+)"', text, flags=re.IGNORECASE):
            library = Path(raw.replace("\\\\", "\\"))
            candidates.append(library / "steamapps" / "common" / "Rusted Warfare")

    candidates.extend((
        Path("D:/SteamLibrary/steamapps/common/Rusted Warfare"),
        Path("E:/Games/Rusted Warfare"),
        Path("C:/Program Files (x86)/Steam/steamapps/common/Rusted Warfare"),
        Path("C:/Program Files/Steam/steamapps/common/Rusted Warfare"),
    ))

    seen: set[str] = set()
    for candidate in candidates:
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        marker = os.path.normcase(str(resolved))
        if marker in seen:
            continue
        seen.add(marker)
        if valid_game_dir(resolved):
            return resolved
    raise RuntimeError(
        "Не удалось найти Rusted Warfare автоматически. Укажите папку игры в "
        "config.toml: [game] directory = \"путь\". Это папка, где лежат game-lib.jar "
        "и jvm64\\bin\\java.exe."
    )


def _agent_is_listening(host: str = "127.0.0.1", port: int = AGENT_PORT) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


def _game_process_exists() -> bool:
    if os.name != "nt":
        return False
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "$p = Get-CimInstance Win32_Process -Filter \"Name='java.exe'\" | "
             "Where-Object { $_.CommandLine -and $_.CommandLine.Contains('com.corrodinggames.rts.java.Main') }; "
             "if ($p) { exit 0 } else { exit 1 }"],
            capture_output=True, timeout=5, check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _build_agent(root: Path, game_dir: Path, jar_path: Path, *, force: bool = False) -> None:
    sources = list((root / "agent" / "src").rglob("*.java"))
    # Fingerprinted JARs are immutable snapshots. Do not rebuild them merely
    # because checkout timestamps are newer: the same file may be loaded by
    # a currently running JVM. Changed source bytes produce a different name.
    fingerprinted_path = jar_path == agent_jar_for_sources(root)
    needs_build = force or not jar_path.is_file() or (
        not fingerprinted_path and any(
            source.stat().st_mtime > jar_path.stat().st_mtime for source in sources
        )
    )
    if not needs_build:
        return
    if os.name != "nt":
        raise RuntimeError("Сборка игрового агента автоматически поддерживается только в Windows.")
    env = os.environ.copy()
    env["GAME_DIR"] = str(game_dir)
    # build.py supports OUT_JAR; keep the output immutable per source revision
    # so a live Rusted Warfare JVM never has its javaagent JAR replaced.
    env["OUT_JAR"] = str(jar_path)
    try:
        result = subprocess.run(
            [sys.executable, str(root / "agent" / "build.py")],
            cwd=root / "agent", env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Не удалось собрать игровой агент: {exc}") from exc
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "нет подробностей").strip()
        raise RuntimeError(
            "Не удалось собрать Java-агент. Проверьте, что JDK (javac, jar, javap) "
            f"доступен в PATH. Подробности: {details[-2500:]}"
        )
    if not jar_path.is_file():
        raise RuntimeError(f"Сборка завершилась без создания JAR игрового агента: {jar_path.name}.")


def ensure_game_agent(
    root: Path,
    *,
    configured_directory: str = "",
    allow_multiplayer: bool = False,
    host: str = "127.0.0.1",
    port: int = AGENT_PORT,
    timeout_s: float = 35.0,
    popen: Callable = subprocess.Popen,
    wait: Callable[[float], None] = time.sleep,
) -> subprocess.Popen | None:
    """Start the game with the instrumentation agent and wait until its socket is ready.

    Returns the launched game process, or None if an agent is already listening.
    """
    if _agent_is_listening(host, port):
        return None
    if _game_process_exists():
        raise RuntimeError(
            "Rusted Warfare уже запущена без подключённого агента. Закройте игру и "
            "нажмите «Запустить контроллер» ещё раз: внедрить javaagent в уже "
            "работающий JVM-процесс нельзя."
        )
    game_dir = discover_game_dir(root, configured_directory)
    jar_path = agent_jar_for_sources(root)
    _build_agent(root, game_dir, jar_path)
    activate_agent_jar(root, jar_path)
    java = game_dir / "jvm64" / "bin" / "java.exe"
    log_path = root / "agent" / "logs" / "rw-rebuild-agent.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    options = f"log={log_path},port={port},allowMultiplayer={str(allow_multiplayer).lower()}"
    command = [
        str(java), f"-javaagent:{jar_path}={options}", "-Xmx1000M",
        "-Dfile.encoding=UTF-8", "-Djava.library.path=.",
        "-cp", "game-lib.jar;libs/*", "com.corrodinggames.rts.java.Main",
    ]
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if os.name == "nt" else 0
    try:
        process = popen(command, cwd=game_dir, stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=flags)
    except OSError as exc:
        raise RuntimeError(f"Не удалось запустить Rusted Warfare: {exc}") from exc

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _agent_is_listening(host, port):
            return process
        code = process.poll()
        if code is not None:
            try:
                log = log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
            except OSError:
                log = ""
            raise RuntimeError(
                f"Процесс Rusted Warfare завершился при запуске (код {code}). "
                f"Лог агента: {log_path}. {log}"
            )
        wait(0.25)
    raise RuntimeError(
        f"Игра запущена, но агент не открыл порт {port} за {timeout_s:.0f} с. "
        f"Проверьте лог {log_path}; вероятная причина — несовместимая сборка игры "
        "или ошибка загрузки javaagent."
    )


def configured_game_directory(config_path: Path) -> str:
    try:
        with config_path.open("rb") as stream:
            return str(tomllib.load(stream).get("game", {}).get("directory", ""))
    except (OSError, tomllib.TOMLDecodeError):
        return ""
