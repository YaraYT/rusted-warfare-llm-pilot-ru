from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bridge.rts import game_launcher


class GameLauncherTests(unittest.TestCase):
    def make_agent(self, root: Path) -> Path:
        agent = root / "agent"
        (agent / "src" / "rw" / "rebuild" / "agent").mkdir(parents=True)
        (agent / "src" / "rw" / "rebuild" / "agent" / "Agent.java").write_text("class Agent {}", encoding="utf-8")
        (agent / "sources.txt").write_text("src/rw/rebuild/agent/Agent.java\n", encoding="utf-8")
        (agent / "manifest.txt").write_text("Premain-Class: rw.rebuild.agent.Agent\n", encoding="utf-8")
        (agent / "build.py").write_text("# build\n", encoding="utf-8")
        return agent

    def make_game(self, root: Path) -> Path:
        game = root / "Rusted Warfare"
        (game / "jvm64" / "bin").mkdir(parents=True)
        (game / "game-lib.jar").write_bytes(b"game")
        (game / "jvm64" / "bin" / "java.exe").write_bytes(b"java")
        return game

    def test_discovery_prefers_explicit_configured_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            game = self.make_game(root)
            with patch.object(game_launcher, "_steam_roots", return_value=[]):
                found = game_launcher.discover_game_dir(root, str(game))
            self.assertEqual(found, game.resolve())

    def test_existing_agent_is_reused_without_launching_another_game(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(game_launcher, "_agent_is_listening", return_value=True), \
                 patch.object(game_launcher, "_game_process_exists") as exists, \
                 patch.object(game_launcher.subprocess, "Popen") as popen:
                result = game_launcher.ensure_game_agent(Path(directory))
            self.assertIsNone(result)
            exists.assert_not_called()
            popen.assert_not_called()

    def test_starts_game_with_javaagent_and_waits_for_agent_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            game = self.make_game(root)
            self.make_agent(root)
            jar = game_launcher.agent_jar_for_sources(root)
            process = Mock()
            process.poll.return_value = None

            def build(_root, _game, jar_path):
                jar_path.parent.mkdir(parents=True, exist_ok=True)
                jar_path.write_bytes(b"agent")

            with patch.object(game_launcher, "_agent_is_listening", side_effect=[False, False, True]), \
                 patch.object(game_launcher, "_game_process_exists", return_value=False), \
                 patch.object(game_launcher, "_build_agent", side_effect=build), \
                 patch.object(game_launcher.subprocess, "Popen", return_value=process) as popen:
                result = game_launcher.ensure_game_agent(
                    root, configured_directory=str(game), allow_multiplayer=True,
                    wait=lambda _delay: None, popen=popen,
                )

            self.assertIs(result, process)
            args, kwargs = popen.call_args
            command = args[0]
            self.assertIn(f"-javaagent:{jar}=", command[1])
            self.assertIn("allowMultiplayer=true", command[1])
            self.assertTrue(os.path.samefile(kwargs["cwd"], game))
            pointer = root / "agent" / "dist" / game_launcher.AGENT_ACTIVE_POINTER
            self.assertEqual(pointer.read_text(encoding="ascii").strip(), jar.name)


    def test_agent_jar_name_changes_when_java_sources_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent = self.make_agent(root)
            first = game_launcher.agent_jar_for_sources(root)
            source = agent / "src" / "rw" / "rebuild" / "agent" / "Agent.java"
            source.write_text("class Agent { int version = 2; }", encoding="utf-8")
            second = game_launcher.agent_jar_for_sources(root)
            self.assertNotEqual(first.name, second.name)
            self.assertRegex(second.name, r"^rw-rebuild-agent-[0-9a-f]{16}\.jar$")

    def test_active_agent_pointer_rejects_paths_outside_dist(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_agent(root)
            outside = root / "agent" / "outside.jar"
            outside.write_bytes(b"not allowed")
            with self.assertRaises(ValueError):
                game_launcher.activate_agent_jar(root, outside)


    def test_build_script_and_launcher_use_the_same_source_fingerprint(self):
        from agent import build as build_module
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent = self.make_agent(root)
            with patch.object(build_module, "ROOT", agent), \
                 patch.object(build_module, "SOURCES", agent / "sources.txt"), \
                 patch.object(build_module, "MANIFEST", agent / "manifest.txt"), \
                 patch.object(build_module, "DEFAULT_DIST", agent / "dist"):
                build_path = build_module.default_output_jar()
            launcher_path = game_launcher.agent_jar_for_sources(root)
            self.assertEqual(build_path, launcher_path)

    def test_fingerprinted_jar_is_not_overwritten_due_to_checkout_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_agent(root)
            jar = game_launcher.agent_jar_for_sources(root)
            jar.parent.mkdir(parents=True, exist_ok=True)
            jar.write_bytes(b"built once")
            with patch.object(game_launcher.os, "name", "nt"), \
                 patch.object(game_launcher.subprocess, "run") as run:
                game_launcher._build_agent(root, root, jar)
            run.assert_not_called()
            self.assertEqual(jar.read_bytes(), b"built once")


    def test_build_agent_passes_the_source_fingerprinted_output_path_to_build_script(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_agent(root)
            game = self.make_game(root)
            jar = game_launcher.agent_jar_for_sources(root)
            captured = {}

            def fake_run(command, **kwargs):
                captured["command"] = command
                captured["env"] = kwargs["env"]
                jar.parent.mkdir(parents=True, exist_ok=True)
                jar.write_bytes(b"compiled-agent")
                return SimpleNamespace(returncode=0, stderr="", stdout="")

            with patch.object(game_launcher.os, "name", "nt"), \
                 patch.object(game_launcher.subprocess, "run", side_effect=fake_run):
                game_launcher._build_agent(root, game, jar)

            self.assertEqual(captured["env"]["OUT_JAR"], str(jar))
            self.assertEqual(captured["env"]["GAME_DIR"], str(game))
            self.assertTrue(jar.is_file())

    def test_running_game_without_agent_returns_actionable_error(self):
        with patch.object(game_launcher, "_agent_is_listening", return_value=False), \
             patch.object(game_launcher, "_game_process_exists", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "Закройте игру"):
                game_launcher.ensure_game_agent(Path("."))


if __name__ == "__main__":
    unittest.main()
