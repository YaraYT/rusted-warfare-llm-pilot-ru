from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge import webui


class RuntimeEndpointTests(unittest.TestCase):
    def test_dashboard_uses_only_endpoint_owned_by_current_controller_pid(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            endpoint = Path(directory) / "runtime-endpoint.json"
            endpoint.write_text(json.dumps({"pid": 4242, "host": "127.0.0.1", "port": 49152}), encoding="utf-8")
            self.assertEqual(
                webui.runtime_debug_base_url({"running": True, "pid": 4242}, endpoint),
                "http://127.0.0.1:49152",
            )
            self.assertIsNone(webui.runtime_debug_base_url({"running": True, "pid": 4243}, endpoint))
            endpoint.write_text(json.dumps({"pid": 4242, "host": "0.0.0.0", "port": 49152}), encoding="utf-8")
            self.assertIsNone(webui.runtime_debug_base_url({"running": True, "pid": 4242}, endpoint))
            endpoint.write_text(json.dumps({"pid": 4242, "host": "127.0.0.1", "port": 65536}), encoding="utf-8")
            self.assertIsNone(webui.runtime_debug_base_url({"running": True, "pid": 4242}, endpoint))


class DashboardConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        webui.ensure_config()

    def test_role_save_changes_only_roles_and_keeps_toml_valid(self):
        original = webui.CONFIG.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(original, encoding="utf-8")
            with patch.object(webui, "CONFIG", config):
                webui.save_roles(["build", "navy"])
                import tomllib
                updated = tomllib.loads(config.read_text(encoding="utf-8"))
                self.assertEqual(updated["runtime"]["roles"], ["build", "navy"])
                self.assertEqual(updated["models"], tomllib.loads(original)["models"])
                self.assertEqual(updated["runtime"]["match_directory"], "matches")

    def test_invalid_roles_do_not_modify_config(self):
        original = webui.CONFIG.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(original, encoding="utf-8")
            with patch.object(webui, "CONFIG", config):
                with self.assertRaises(ValueError):
                    webui.save_roles(["build", "build"])
                self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_model_save_preserves_existing_custom_api_key_environment_names(self):
        import tomllib
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        template = template.replace('api_key_env = "OPENAI_API_KEY"', 'api_key_env = "CUSTOM_EXISTING_TOKEN"')
        template = template.replace('api_key_env = "RWPILOT_FAST_API_KEY"', 'api_key_env = "CUSTOM_FAST_TOKEN"')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.toml"
            config.write_text(template, encoding="utf-8")
            roles = {
                role: {"model": "vendor/model", "base_url": "https://gateway.example/v1", "effort": "none"}
                for role in webui.ROLES
            }
            body = {
                "model_mode": "individual",
                "models": roles,
                "fast": {"model": "vendor/fast", "base_url": "https://gateway.example/v1"},
                "throttle": {},
            }
            with patch.object(webui, "CONFIG", config), patch.object(webui, "ROOT", root):
                webui.save_configuration(body)
            saved = tomllib.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(saved["models"]["commander"]["api_key_env"], "CUSTOM_EXISTING_TOKEN")
            self.assertEqual(saved["models"]["fast"]["api_key_env"], "CUSTOM_FAST_TOKEN")

    def test_model_rotation_fallbacks_are_saved_and_returned_for_each_role_and_fast_layer(self):
        import tomllib
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.toml"
            config.write_text(template, encoding="utf-8")
            roles = {
                role: {
                    "model": f"vendor/{role}",
                    "fallback_models": [f"vendor/{role}-backup", f"vendor/{role}-backup"],
                    "base_url": "https://gateway.example/v1",
                }
                for role in webui.ROLES
            }
            body = {
                "model_mode": "individual",
                "models": roles,
                "fast": {"model": "vendor/fast", "fallback_models": ["vendor/fast-backup"], "base_url": "https://gateway.example/v1"},
                "throttle": {},
            }
            with patch.object(webui, "CONFIG", config), patch.object(webui, "ROOT", root):
                webui.save_configuration(body)
                returned = webui.read_config()
            saved = tomllib.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(saved["models"]["commander"]["fallback_models"], ["vendor/commander-backup"])
            self.assertEqual(saved["models"]["fast"]["fallback_models"], ["vendor/fast-backup"])
            self.assertEqual(returned["models"]["commander"]["fallback_models"], ["vendor/commander-backup"])
            self.assertEqual(returned["fast_fallback_models"], ["vendor/fast-backup"])

    def test_dashboard_contains_model_rotation_and_ai_management_controls(self):
        html = (Path(__file__).resolve().parents[1] / "bridge" / "web" / "index.html").read_text(encoding="utf-8")
        script = (Path(__file__).resolve().parents[1] / "bridge" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('data-tab="control"', html)
        self.assertIn('id="ai-toggle"', html)
        self.assertIn('id="ai-restart"', html)
        self.assertIn('id="agent-rebuild"', html)
        self.assertIn('id="shared-fallbacks"', html)
        self.assertIn('id="fast-fallbacks"', html)
        self.assertIn('/api/runtime/model-rotation', script)
        self.assertIn("model_rotation", script)


    def test_agent_rebuild_selects_a_source_fingerprinted_jar_for_next_launch(self):
        from bridge.rts import game_launcher
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent = root / "agent"
            source_dir = agent / "src" / "rw" / "rebuild" / "agent"
            source_dir.mkdir(parents=True)
            (source_dir / "Agent.java").write_text("class Agent {}", encoding="utf-8")
            (agent / "sources.txt").write_text("src/rw/rebuild/agent/Agent.java\n", encoding="utf-8")
            (agent / "manifest.txt").write_text("Premain-Class: rw.rebuild.agent.Agent\n", encoding="utf-8")
            (agent / "build.py").write_text("# build\n", encoding="utf-8")
            config = root / "config.toml"
            config.write_text('[game]\ndirectory = "unused"\n', encoding="utf-8")
            game = root / "game"
            game.mkdir()

            def fake_build(_root, _game, jar_path):
                jar_path.parent.mkdir(parents=True, exist_ok=True)
                jar_path.write_bytes(b"new-version")

            with patch.object(webui, "ROOT", root), patch.object(webui, "CONFIG", config), \
                 patch.object(webui.os, "name", "nt"), \
                 patch.object(game_launcher, "discover_game_dir", return_value=game), \
                 patch.object(game_launcher, "_build_agent", side_effect=fake_build) as build:
                result = webui.rebuild_game_agent()

            self.assertTrue(result["ok"])
            self.assertTrue(result["built"])
            self.assertTrue(result["applies_after_game_restart"])
            self.assertTrue(result["jar"].startswith("agent/dist/rw-rebuild-agent-"))
            jar = root / result["jar"]
            self.assertEqual(jar.read_bytes(), b"new-version")
            pointer = agent / "dist" / game_launcher.AGENT_ACTIVE_POINTER
            self.assertEqual(pointer.read_text(encoding="ascii").strip(), jar.name)
            build.assert_called_once()

    def test_first_run_config_is_created_from_template_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "config.example.toml"
            template.write_text('[runtime]\nroles = ["commander"]\n', encoding="utf-8")
            created = webui.ensure_config(root)
            self.assertEqual(created.read_text(encoding="utf-8"), template.read_text(encoding="utf-8"))
            created.write_text("user-owned-config", encoding="utf-8")
            webui.ensure_config(root)
            self.assertEqual(created.read_text(encoding="utf-8"), "user-owned-config")

    def test_multiplayer_requires_explicit_consent_and_persists_setting(self):
        import tomllib
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.toml"
            config.write_text(template, encoding="utf-8")
            with patch.object(webui, "CONFIG", config), patch.object(webui, "ROOT", root), patch.object(webui.CONTROLLER, "status", return_value={"running": False}):
                with self.assertRaises(ValueError):
                    webui.save_multiplayer_permission(True, False)
                enabled = webui.save_multiplayer_permission(True, True)
                self.assertTrue(enabled["allow_multiplayer"])
                saved = tomllib.loads(config.read_text(encoding="utf-8"))
                self.assertTrue(saved["runtime"]["allow_multiplayer"])
                webui.save_multiplayer_permission(False, False)
                saved = tomllib.loads(config.read_text(encoding="utf-8"))
                self.assertFalse(saved["runtime"]["allow_multiplayer"])

    def test_multiplayer_permission_cannot_change_while_controller_runs(self):
        with patch.object(webui.CONTROLLER, "status", return_value={"running": True}):
            with self.assertRaises(RuntimeError):
                webui.save_multiplayer_permission(False, False)

    def test_dashboard_refuses_non_loopback_bind(self):
        import argparse
        from unittest.mock import patch as mock_patch
        with mock_patch("argparse.ArgumentParser.parse_args", return_value=argparse.Namespace(host="0.0.0.0", port=8765)):
            with self.assertRaises(SystemExit):
                webui.main()

    def test_controller_captures_stdout_and_stderr_in_ignored_log(self):
        from unittest.mock import Mock
        controller = webui.Controller()
        fake_process = Mock()
        fake_process.poll.return_value = None
        fake_process.pid = 12345
        with tempfile.TemporaryDirectory() as directory:
            controller.log_path = Path(directory) / "logs" / "controller.log"
            with patch("bridge.webui.subprocess.Popen", return_value=fake_process) as popen:
                controller.start(["commander"], "test")
            self.assertTrue(controller.log_path.is_file())
            self.assertIn(b"roles=commander", controller.log_path.read_bytes())
            self.assertIs(popen.call_args.kwargs["stderr"], webui.subprocess.STDOUT)
            self.assertEqual(popen.call_args.kwargs["stdout"].name, str(controller.log_path))

    def test_controller_late_exit_includes_log_tail_in_status(self):
        from unittest.mock import Mock
        controller = webui.Controller()
        process = Mock()
        process.poll.return_value = 7
        process.returncode = 7
        with tempfile.TemporaryDirectory() as directory:
            controller.log_path = Path(directory) / "logs" / "controller.log"
            controller.log_path.parent.mkdir(parents=True)
            controller.log_path.write_text("ImportError: simulated startup failure", encoding="utf-8")
            controller.process = process
            with patch.object(webui, "ROOT", Path(directory)):
                status = controller.status()
            self.assertIn("ImportError: simulated startup failure", status["last_error"])

    def test_controller_exit_reports_log_path(self):
        from unittest.mock import Mock
        controller = webui.Controller()
        process = Mock()
        process.poll.return_value = 1
        process.returncode = 1
        controller.process = process
        controller.log_path = webui.ROOT / "logs" / "controller.log"
        status = controller.status()
        self.assertIn("logs/controller.log", status["last_error"])

    def test_dashboard_contains_live_map_canvas_and_parallelism_controls(self):
        html = (webui.WEB / "index.html").read_text(encoding="utf-8")
        script = (webui.WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="match-map"', html)
        self.assertIn('id="map-empty"', html)
        self.assertIn('id="parallelism-enabled"', html)
        self.assertIn('id="parallelism-max"', html)
        self.assertIn("putImageData", script)
        self.assertIn("summary.map", script)

    def test_dashboard_fixes_map_visibility_and_exposes_model_exchange_counters(self):
        root = Path(__file__).resolve().parents[1] / "bridge" / "web"
        html = (root / "index.html").read_text(encoding="utf-8")
        script = (root / "app.js").read_text(encoding="utf-8")
        style = (root / "style.css").read_text(encoding="utf-8")
        self.assertIn('id="model-event-summary"', html)
        self.assertIn("fitMapCanvas", script)
        self.assertIn("requestAnimationFrame(fitMapCanvas)", script)
        self.assertIn('"ОТПРАВЛЕНО МОДЕЛИ"', script)
        self.assertIn('"ОТВЕТ МОДЕЛИ"', script)
        self.assertIn("Фактически отправленные сообщения:", script)
        self.assertIn("Схема инструментов, переданная провайдеру:", script)
        self.assertIn("Вызовы инструментов, возвращённые моделью:", script)
        self.assertIn("текст ответа ограничен первыми 8 000 символами", script)
        self.assertIn("Неуспешных запросов:", script)
        self.assertIn("[hidden] {", style)
        self.assertIn("display: none !important", style)

    def test_dashboard_contains_model_summary_mount_and_multiplayer_consent(self):
        html = (webui.WEB / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="models"', html)
        self.assertIn('id="multiplayer-consent"', html)
        self.assertIn('id="consent-confirm"', html)

    def test_dashboard_suppresses_duplicate_controller_error_events(self):
        script = (webui.WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn("lastControllerError", script)
        self.assertIn("!saveInProgress", script)


    def test_parallelism_settings_are_saved_and_returned(self):
        import tomllib
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.toml"
            config.write_text(template, encoding="utf-8")
            body = {
                "model_mode": "shared",
                "shared": {"model": "shared-model", "base_url": "https://gateway.example/v1"},
                "fast": {"model": "fast-model", "base_url": "https://gateway.example/v1"},
                "compatibility_modes": {role: True for role in webui.ROLES},
                "throttle": {}, "parallelism": {"enabled": True, "max_requests": 2},
            }
            with patch.object(webui, "CONFIG", config), patch.object(webui, "ROOT", root):
                webui.save_configuration(body)
                saved = tomllib.loads(config.read_text(encoding="utf-8"))
                self.assertEqual(saved["runtime"]["parallelism"], {"enabled": True, "max_requests": 2})
                self.assertEqual(webui.read_config()["parallelism"], {"enabled": True, "max_requests": 2})

    def test_compatibility_modes_are_saved_independently_for_each_role(self):
        import tomllib
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.toml"
            config.write_text(template, encoding="utf-8")
            modes = {role: role in {"commander", "build", "navy"} for role in webui.ROLES}
            body = {
                "model_mode": "shared",
                "shared": {"model": "shared-model", "base_url": "https://gateway.example/v1"},
                "fast": {"model": "fast-model", "base_url": "https://gateway.example/v1"},
                "compatibility_modes": modes,
                "throttle": {},
            }
            with patch.object(webui, "CONFIG", config), patch.object(webui, "ROOT", root):
                webui.save_configuration(body)
                saved = tomllib.loads(config.read_text(encoding="utf-8"))
                self.assertEqual(saved["runtime"]["compatibility"], modes)
                self.assertEqual(webui.read_config()["compatibility_modes"], modes)

    def test_compatibility_modes_reject_non_boolean_values_without_writing(self):
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.toml"
            config.write_text(template, encoding="utf-8")
            body = {
                "model_mode": "individual",
                "models": {role: {"model": "m", "base_url": "https://gateway.example/v1"} for role in webui.ROLES},
                "fast": {"model": "fast", "base_url": "https://gateway.example/v1"},
                "compatibility_modes": {**{role: True for role in webui.ROLES}, "air": "yes"},
                "throttle": {},
            }
            before = config.read_text(encoding="utf-8")
            with patch.object(webui, "CONFIG", config), patch.object(webui, "ROOT", root):
                with self.assertRaisesRegex(ValueError, "логическим значением"):
                    webui.save_configuration(body)
            self.assertEqual(config.read_text(encoding="utf-8"), before)

    def test_controller_reports_immediate_child_startup_failure(self):
        from unittest.mock import Mock
        controller = webui.Controller()
        failed = Mock()
        failed.poll.return_value = 1
        failed.returncode = 1
        with tempfile.TemporaryDirectory() as directory:
            controller.log_path = Path(directory) / "logs" / "controller.log"
            with patch("bridge.webui.subprocess.Popen", return_value=failed):
                with self.assertRaisesRegex(RuntimeError, "завершился сразу после запуска"):
                    controller.start(["commander"], "test")
            self.assertIsNone(controller.process)
            self.assertIn("завершился сразу после запуска", controller.last_error)

    def test_direct_script_import_works_outside_project_working_directory(self):
        import subprocess
        import sys
        project = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, str(project / "bridge" / "webui.py"), "--help"],
            cwd=project.parent,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Локальная веб-панель", result.stdout)
        self.assertNotIn("ModuleNotFoundError", result.stderr)

    def test_legacy_secret_loader_import_remains_available_from_webui(self):
        from bridge.rts.bootstrap import load_secrets_into_environment
        self.assertIs(webui.load_secrets_into_environment, load_secrets_into_environment)


if __name__ == "__main__":
    unittest.main()
