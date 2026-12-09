import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Role
from bridge.rts.runtime import RTSRuntime
from bridge.rts.settings import load_settings
from bridge.rts.single_instance import ControlLock


class SettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from bridge.webui import ensure_config
        ensure_config(Path(__file__).resolve().parents[1])

    def test_parallelism_settings_default_off_and_validate_limit(self):
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(template, encoding="utf-8")
            settings = load_settings(config)
            self.assertFalse(settings.parallelism_enabled)
            self.assertEqual(settings.max_parallel_requests, 1)
            config.write_text(template.replace("max_requests = 1", "max_requests = 6"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "от 1 до 5"):
                load_settings(config)

    def test_config_rejects_misspelled_throttle_keys_and_unknown_effort(self):
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(template.replace("delay_seconds = 0.0", "delay_second = 0.0"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Неизвестный параметр.*delay_second"):
                load_settings(config)
            config.write_text(template.replace('effort = "none"', 'effort = "heigh"', 1), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "effort должен быть"):
                load_settings(config)

    def test_fast_model_table_is_optional_only_when_fast_layer_is_disabled(self):
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        fast_start = template.index("[models.fast]")
        without_fast = template[:fast_start].rstrip() + "\n"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(without_fast, encoding="utf-8")
            settings = load_settings(config)
            self.assertFalse(settings.fast_enabled)
            self.assertEqual(settings.fast_model, "gpt-4.1-mini")
            config.write_text(without_fast.replace("fast_enabled = false", "fast_enabled = true"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "fast_enabled=true"):
                load_settings(config)

    def test_config_has_five_roles_and_selected_models(self):
        root = Path(__file__).resolve().parents[1]
        settings = load_settings(root / "config.toml")
        self.assertEqual(len(settings.roles), 5)
        self.assertEqual(settings.models[Role.COMMANDER.value].effort, "none")
        self.assertEqual(settings.models[Role.LAND.value].effort, "none")
        self.assertEqual(settings.fast_model, "gpt-4.1-mini")
        self.assertFalse(settings.allow_forced_interrupt)
        self.assertNotIn("key", settings.match_directory.name.lower())

    def test_shared_mode_uses_one_canonical_model_for_every_role(self):
        root = Path(__file__).resolve().parents[1]
        config = root.joinpath("config.toml").read_text(encoding="utf-8")
        config = config.replace('model_mode = "individual"', 'model_mode = "shared"')
        config += '\n[models.shared]\nprovider = "shared"\nmodel = "one-model-for-all"\neffort = "none"\napi_key_env = "RWPILOT_SHARED_API_KEY"\n'
        config = config.replace('model = "gpt-4.1-mini"', 'model = "stale-role-specific-model"', 1)
        with tempfile.TemporaryDirectory(prefix="rts-shared-settings-test-") as directory:
            path = Path(directory) / "config.toml"
            path.write_text(config, encoding="utf-8")
            settings = load_settings(path)
        self.assertEqual({item.model for item in settings.models.values()}, {"one-model-for-all"})
        self.assertEqual({item.api_key_env for item in settings.models.values()}, {"RWPILOT_SHARED_API_KEY"})

    def test_openai_compatible_models_accept_arbitrary_endpoints_keys_and_model_ids(self):
        config = """
[runtime]
roles = ["commander"]
model_mode = "individual"
fast_enabled = true
allow_forced_interrupt = false
match_directory = "matches"

[models.commander]
model = "vendor/model-v9"
base_url = "https://gateway.example/v1"
api_key_env = "CUSTOM_COMMANDER_TOKEN"
effort = "none"

[models.fast]
model = "another-vendor/fast-model"
base_url = "https://fast.example/v1"
api_key_env = "CUSTOM_FAST_TOKEN"
"""
        with tempfile.TemporaryDirectory(prefix="rts-compatible-settings-") as directory:
            path = Path(directory) / "config.toml"
            path.write_text(config, encoding="utf-8")
            settings = load_settings(path)
        model = settings.models[Role.COMMANDER.value]
        self.assertEqual(model.model, "vendor/model-v9")
        self.assertEqual(model.base_url, "https://gateway.example/v1")
        self.assertEqual(model.api_key_env, "CUSTOM_COMMANDER_TOKEN")
        self.assertEqual(settings.fast_model, "another-vendor/fast-model")
        self.assertEqual(settings.fast_key_env, "CUSTOM_FAST_TOKEN")

    def test_config_can_select_only_the_seats_needed_for_a_test(self):
        root = Path(__file__).resolve().parents[1]
        config = root.joinpath("config.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="rts-settings-test-") as directory:
            path = Path(directory) / "config.toml"
            path.write_text(
                config.replace(
                    'roles = ["commander", "land", "build", "air", "navy"]',
                    'roles = ["build"]',
                ),
                encoding="utf-8",
            )
            settings = load_settings(path)
        self.assertEqual(settings.roles, (Role.BUILD,))
        self.assertEqual(set(settings.models), {"build"})

    def test_local_fast_key_loads_without_printing_and_environment_wins(self):
        import os
        from unittest.mock import patch
        from bridge.rts.bootstrap import load_secrets_into_environment

        with tempfile.TemporaryDirectory(prefix="rts-secret-test-") as directory:
            root = Path(directory)
            root.joinpath("config.toml").write_text(
                '[models.fast]\napi_key_env = "RWPILOT_FAST_API_KEY"\n', encoding="utf-8"
            )
            root.joinpath("secret.toml").write_text('[fast]\napi_key = "test-only-key"\n', encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                load_secrets_into_environment(root)
                self.assertEqual(os.environ["RWPILOT_FAST_API_KEY"], "test-only-key")
                os.environ["RWPILOT_FAST_API_KEY"] = "existing-key"
                load_secrets_into_environment(root)
                self.assertEqual(os.environ["RWPILOT_FAST_API_KEY"], "existing-key")

    def test_secret_key_map_loads_arbitrary_configured_environment_names(self):
        import os
        from unittest.mock import patch
        from bridge.rts.bootstrap import load_secrets_into_environment

        with tempfile.TemporaryDirectory(prefix="rts-generic-secrets-") as directory:
            root = Path(directory)
            root.joinpath("config.toml").write_text(
                '[models.fast]\napi_key_env = "VENDOR_FAST_TOKEN"\n', encoding="utf-8"
            )
            root.joinpath("secret.toml").write_text(
                '[keys]\nVENDOR_FAST_TOKEN = "fast-secret"\nCUSTOM_ROLE_TOKEN = "role-secret"\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                load_secrets_into_environment(root)
                self.assertEqual(os.environ["VENDOR_FAST_TOKEN"], "fast-secret")
                self.assertEqual(os.environ["CUSTOM_ROLE_TOKEN"], "role-secret")



class RealRunDirectoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from bridge.webui import ensure_config
        ensure_config(Path(__file__).resolve().parents[1])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="rts-real-run-tests-")
        root = Path(__file__).resolve().parents[1]
        self.settings = replace(
            load_settings(root / "config.toml"),
            match_directory=Path(self.temporary.name) / "matches",
        )
        self.runtimes = []

    def tearDown(self):
        for runtime in self.runtimes:
            runtime.close()
        self.temporary.cleanup()

    def create_runtime(self, **kwargs):
        runtime = RTSRuntime.create_real(self.settings, **kwargs)
        self.runtimes.append(runtime)
        return runtime

    def test_debug_panel_publishes_and_removes_its_actual_ephemeral_port(self):
        import json
        import os
        runtime = self.create_runtime()
        endpoint = Path(self.temporary.name) / "runtime-endpoint.json"
        runtime._debug_endpoint_path = lambda: endpoint
        runtime.start(connect=False, start_seats=False, start_panel=True)
        payload = json.loads(endpoint.read_text(encoding="utf-8"))
        self.assertEqual(payload["pid"], os.getpid())
        self.assertEqual(payload["host"], "127.0.0.1")
        self.assertEqual(payload["port"], runtime.debug_panel.port)
        self.assertGreater(payload["port"], 0)
        runtime.close()
        self.assertFalse(endpoint.exists())

    def test_default_start_uses_new_independent_run_directory_every_time(self):
        legacy_build = self.settings.match_directory / "controller" / "roles" / "build"
        (legacy_build / "tasks").mkdir(parents=True)
        (legacy_build / "tasks" / "legacy.json").write_text("{}", encoding="utf-8")
        (legacy_build / "feedback.jsonl").write_text('{"text":"legacy"}\n', encoding="utf-8")

        first = self.create_runtime()
        first_root = first.work_root
        first.role_paths[Role.BUILD].tasks.joinpath("previous.json").write_text("{}", encoding="utf-8")
        first.role_paths[Role.BUILD].feedback.write_text('{"text":"previous run"}\n', encoding="utf-8")
        first.close()

        second = self.create_runtime()
        second_root = second.work_root
        runs_root = (self.settings.match_directory / "runs").resolve()
        self.assertEqual(first_root.parent, runs_root)
        self.assertEqual(second_root.parent, runs_root)
        self.assertTrue(first_root.name.startswith("run-"))
        self.assertTrue(second_root.name.startswith("run-"))
        self.assertNotEqual(first_root, second_root)
        self.assertNotEqual(second_root, self.settings.match_directory / "controller")
        self.assertTrue(second_root.is_dir())
        self.assertEqual(second.tasks.tasks, {})
        self.assertFalse(second.role_paths[Role.BUILD].tasks.joinpath("legacy.json").exists())
        self.assertFalse(second.role_paths[Role.BUILD].tasks.joinpath("previous.json").exists())
        self.assertFalse(second.role_paths[Role.BUILD].feedback.exists())

    def test_explicit_work_root_keeps_existing_directory_behavior(self):
        explicit = self.settings.match_directory / "controller"
        workbook = explicit / "roles" / "build" / "workbook.json"
        workbook.parent.mkdir(parents=True)
        workbook.write_text('{"role":"build","marker":"preserved"}', encoding="utf-8")

        runtime = self.create_runtime(work_root=explicit)

        self.assertEqual(runtime.work_root, explicit.resolve())
        self.assertFalse((self.settings.match_directory / "runs").exists())
        self.assertEqual(json.loads(workbook.read_text(encoding="utf-8"))["marker"], "preserved")

    def test_role_receives_exact_resource_cells_without_full_map_dump(self):
        runtime = self.create_runtime()
        runtime.game_link.map_data = {
            "width": 300, "height": 200,
            "rows": ["not sent to the role"],
            "resources": [{"x": 223, "y": 130}, {"x": 203, "y": 130}],
        }
        brief = runtime.role_input(Role.BUILD)["map"]
        self.assertEqual(brief["width"], 300)
        self.assertEqual(brief["height"], 200)
        self.assertEqual(brief["resource_cells"], [[203, 130], [223, 130]])
        self.assertNotIn("rows", brief)

    def test_run_directory_creation_failure_is_not_hidden_by_legacy_fallback(self):
        match_directory = Path(self.temporary.name) / "blocked-matches"
        legacy = match_directory / "controller"
        legacy.mkdir(parents=True)
        marker = legacy / "marker.txt"
        marker.write_text("must not be used", encoding="utf-8")
        (match_directory / "runs").write_text("not a directory", encoding="utf-8")
        settings = replace(self.settings, match_directory=match_directory)

        with self.assertRaises(OSError):
            RTSRuntime.create_real(settings)

        self.assertEqual(marker.read_text(encoding="utf-8"), "must not be used")


class ControlLockTests(unittest.TestCase):
    def test_second_controller_is_rejected(self):
        first = ControlLock(port=42391)
        second = ControlLock(port=42391)
        first.acquire()
        try:
            with self.assertRaises(RuntimeError):
                second.acquire()
        finally:
            first.release()
        second.acquire()
        second.release()


if __name__ == "__main__":
    unittest.main()


class ModelFileResponseTests(unittest.TestCase):
    def test_stateless_model_response_is_decoded_as_json_files(self):
        from bridge.rts.runtime import _decode_model_file_response
        payload = _decode_model_file_response('{"files":[{"path":"tasks/initial-plan.json","content":{"task_id":"x"}}],"summary":"plan"}')
        self.assertEqual(payload["files"][0]["path"], "tasks/initial-plan.json")
        self.assertEqual(payload["summary"], "plan")

    def test_model_response_rejects_prose_and_unknown_root_fields(self):
        from bridge.rts.runtime import _decode_model_file_response
        with self.assertRaises(ValueError):
            _decode_model_file_response("Я построю базу.")
        with self.assertRaises(ValueError):
            _decode_model_file_response('{"files":[],"shell":"rm -rf"}')

class CompatibilitySettingsTests(unittest.TestCase):
    def test_per_role_compatibility_defaults_on_and_can_be_disabled(self):
        import tempfile
        from pathlib import Path
        from bridge.rts.settings import load_settings
        from bridge.rts.contracts import Role
        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(template.replace('commander = true', 'commander = false'), encoding="utf-8")
            settings = load_settings(config)
        self.assertFalse(settings.compatibility_modes[Role.COMMANDER.value])
        self.assertTrue(settings.compatibility_modes[Role.LAND.value])
