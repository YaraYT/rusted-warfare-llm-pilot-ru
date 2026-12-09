#!/usr/bin/env python3
"""Build the Rusted Warfare rebuild-agent JAR on Windows."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCES = ROOT / "sources.txt"
MANIFEST = ROOT / "manifest.txt"
CLASSES = ROOT / "classes"
REPO_ROOT = ROOT.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from bridge.rts.game_launcher import configured_game_directory, discover_game_dir

DEFAULT_DIST = ROOT / "dist"
AGENT_CLASS = "rw/rebuild/agent/Agent.class"


def source_fingerprint() -> str:
    """Hash every input that can change the produced agent JAR."""
    inputs = [ROOT / "build.py", SOURCES, MANIFEST]
    inputs.extend(sorted((ROOT / "src").rglob("*.java")))
    digest = hashlib.sha256()
    for path in inputs:
        if not path.is_file():
            fail(f"Missing build input: {path}")
        digest.update(path.relative_to(ROOT).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def default_output_jar() -> Path:
    return DEFAULT_DIST / f"rw-rebuild-agent-{source_fingerprint()}.jar"


@contextmanager
def exclusive_build_lock():
    """Serialize concurrent builds because javac shares the classes staging directory."""
    DEFAULT_DIST.mkdir(parents=True, exist_ok=True)
    lock_path = DEFAULT_DIST / ".agent-build.lock"
    with lock_path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.seek(0)
        windows_lock = None
        if os.name == "nt":
            try:
                import msvcrt
                windows_lock = msvcrt
            except ImportError:
                windows_lock = None
        if windows_lock is not None:
            deadline = time.monotonic() + 180.0
            while True:
                try:
                    windows_lock.locking(lock_file.fileno(), windows_lock.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for another agent build to finish")
                    time.sleep(0.1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            lock_file.seek(0)
            if windows_lock is not None:
                windows_lock.locking(lock_file.fileno(), windows_lock.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def fail(message: str, code: int = 1) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(code)


def env_path(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return os.path.expandvars(value)


def valid_game_dir(path: Path) -> bool:
    return path.is_dir() and (path / "game-lib.jar").is_file()


def resolve_game_dir() -> Path:
    configured = env_path("GAME_DIR")
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            path = REPO_ROOT / path
        if valid_game_dir(path):
            return path.resolve()
        fail(f"Некорректный GAME_DIR: {path}\nВ этой папке должен находиться game-lib.jar.")

    try:
        return discover_game_dir(
            REPO_ROOT, configured_game_directory(REPO_ROOT / "config.toml")
        )
    except RuntimeError as discovery_error:
        message = (
            "Не удалось найти Rusted Warfare автоматически. Укажите GAME_DIR "
            "или задайте [game].directory в config.toml. Введите папку с game-lib.jar:"
        )
        if not sys.stdin.isatty():
            fail(f"{message}\n{discovery_error}")
        print(message, file=sys.stderr)

    while True:
        try:
            raw = input("> ").strip()
        except EOFError:
            fail("Папка игры не указана.")
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        path = Path(os.path.expandvars(raw)).expanduser()
        if not path.is_absolute():
            path = REPO_ROOT / path
        if valid_game_dir(path):
            return path.resolve()
        print(f"Некорректная папка игры: {path}", file=sys.stderr)


def read_sources() -> list[tuple[Path, Path]]:
    if not SOURCES.is_file():
        fail(f"Missing source list: {SOURCES}")
    try:
        lines = SOURCES.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        fail(f"Cannot read {SOURCES}: {exc}")

    result: list[tuple[Path, Path]] = []
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        relative = Path(line)
        if relative.is_absolute():
            fail(f"Absolute source path on line {number}: {line}")
        absolute = (ROOT / relative).resolve()
        try:
            absolute.relative_to(ROOT)
        except ValueError:
            fail(f"Source path escapes agent directory on line {number}: {line}")
        if absolute.suffix.lower() != ".java" or not absolute.is_file():
            fail(f"Missing or invalid Java source on line {number}: {absolute}")
        result.append((relative, absolute))

    if not result:
        fail(f"No Java sources listed in {SOURCES}")
    return result


def run(command: list[str], *, quiet: bool = False) -> None:
    try:
        subprocess.run(
            command, cwd=ROOT, check=True,
            stdout=subprocess.DEVNULL if quiet else None,
        )
    except subprocess.CalledProcessError as exc:
        fail(f"{Path(command[0]).name} failed (exit code {exc.returncode}).", exc.returncode)
    except OSError as exc:
        fail(f"Cannot start {command[0]}: {exc}")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    if os.name != "nt":
        fail("Run this Windows build script with Windows Python.")

    tools = {name: shutil.which(name) for name in ("javac", "jar", "javap")}
    for name, path in tools.items():
        if path is None:
            fail(f"JDK tool not found on PATH: {name}")

    game_dir = resolve_game_dir()
    sources = read_sources()
    if not MANIFEST.is_file():
        fail(f"Missing JAR manifest: {MANIFEST}")

    raw_out = env_path("OUT_JAR")
    out_jar = Path(raw_out).expanduser() if raw_out else default_output_jar()
    if not out_jar.is_absolute():
        # The old build.sh changed to agent/ before using OUT_JAR.
        out_jar = ROOT / out_jar
    out_jar = out_jar.resolve()

    with exclusive_build_lock():
        if CLASSES.exists():
            shutil.rmtree(CLASSES)
        CLASSES.mkdir(parents=True)
        (ROOT / "logs").mkdir(exist_ok=True)

        # Passing each path as its own subprocess argument safely handles spaces.
        classpath = f"{game_dir / 'game-lib.jar'};{game_dir / 'libs' / '*'}"
        run([
            tools["javac"], "--release", "8", "-Xlint:-options",
            "-encoding", "UTF-8", "-cp", classpath,
            "-d", str(CLASSES), *(str(path) for _, path in sources),
        ])

        expected_classes: set[str] = set()
        for relative, _ in sources:
            parts = relative.parts[1:] if relative.parts and relative.parts[0].casefold() == "src" else relative.parts
            class_relative = Path(*parts).with_suffix(".class")
            class_file = CLASSES / class_relative
            if not class_file.is_file() or class_file.stat().st_size == 0:
                fail(f"Missing or empty compiled class: {class_file}")
            expected_classes.add(class_relative.as_posix())

        # Build to a temporary JAR; keep the previous output if any check fails.
        out_jar.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".rw-agent-build-", dir=out_jar.parent) as temp:
            staged_jar = Path(temp) / out_jar.name
            run([tools["jar"], "cfm", str(staged_jar), str(MANIFEST), "-C", str(CLASSES), "."])
            try:
                listing = subprocess.run(
                    [tools["jar"], "tf", str(staged_jar)], cwd=ROOT,
                    check=True, capture_output=True, text=True, errors="replace",
                ).stdout
            except subprocess.CalledProcessError as exc:
                fail(f"Could not inspect JAR (exit code {exc.returncode}).", exc.returncode)
            jar_entries = {line.strip() for line in listing.splitlines() if line.strip()}
            missing = expected_classes - jar_entries
            if missing:
                fail("JAR is missing compiled classes: " + ", ".join(sorted(missing)))
            if AGENT_CLASS not in jar_entries:
                fail(f"JAR is missing {AGENT_CLASS}")
            run([tools["javap"], "-classpath", str(staged_jar), "-public", "rw.rebuild.agent.Agent"], quiet=True)
            try:
                os.replace(staged_jar, out_jar)
            except OSError as exc:
                fail(f"Cannot replace output JAR {out_jar}: {exc}")

        # Publish a small pointer for the next launch. The JAR itself is immutable
        # per source fingerprint and is never replaced while a game may have it open.
        if out_jar.parent.resolve() == DEFAULT_DIST.resolve() and out_jar.name.startswith("rw-rebuild-agent-") and out_jar.suffix.lower() == ".jar":
            import re
            if re.fullmatch(r"rw-rebuild-agent-[0-9a-f]{16}\.jar", out_jar.name):
                pointer = DEFAULT_DIST / "active-agent.txt"
                staged_pointer = pointer.with_suffix(pointer.suffix + ".tmp")
                staged_pointer.write_text(out_jar.name + "\n", encoding="ascii")
                try:
                    os.replace(staged_pointer, pointer)
                except OSError as exc:
                    fail(f"Cannot update active agent pointer {pointer}: {exc}")

    print(f"{sha256(out_jar)}  {out_jar}")
    print(f"OK: {out_jar}")
    print(f"GAME_DIR={game_dir}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
