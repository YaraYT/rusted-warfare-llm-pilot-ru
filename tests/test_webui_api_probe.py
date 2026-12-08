import io
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from bridge import webui


class _Response:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, size=-1):
        return json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode()


class ApiProbeTests(unittest.TestCase):
    def test_probe_sends_chat_completion_request(self):
        with patch.object(urllib.request, "urlopen", return_value=_Response()) as opener:
            result = webui.test_openai_compatible(
                {"base_url": "https://example.test/v1", "model": "model-x", "api_key": "secret"},
                "TEST_KEY", "test role",
            )
        self.assertTrue(result["ok"])
        request = opener.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        self.assertEqual(json.loads(request.data)["model"], "model-x")

    def test_probe_rejects_non_local_http(self):
        with self.assertRaises(ValueError):
            webui.test_openai_compatible(
                {"base_url": "http://example.test/v1", "model": "model-x", "api_key": "secret"},
                "TEST_KEY", "test role",
            )

    def test_upstream_http_failure_is_returned_as_a_probe_result(self):
        def reject(request, timeout):
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"private upstream body")
            )

        with patch.object(webui, "_secret_for", return_value="not-logged"), \
             patch.object(urllib.request, "urlopen", side_effect=reject):
            result = webui._api_probe_result(
                {"base_url": "https://example.test/v1", "model": "model-x", "api_key": "not-logged"},
                "TEST_KEY", "shared", "shared",
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 429)
        self.assertIn("HTTP 429", result["message"])
        self.assertNotIn("private upstream body", result["message"])
        self.assertNotIn("not-logged", json.dumps(result))

    def test_individual_mode_checks_every_role_and_keeps_each_result(self):
        called = []

        def probe(item, env_name, label, target):
            called.append(target)
            success = target != "land"
            return {
                "target": target,
                "ok": success,
                "status": 200 if success else 400,
                "model": item["model"],
                "message": "connected" if success else "HTTP 400",
            }

        models = {role: {"model": f"model-{role}"} for role in webui.ROLES}
        config = {"models": {role: {"api_key_env": f"KEY_{role}"} for role in webui.ROLES}}
        with patch.object(webui, "_api_probe_result", side_effect=probe):
            result = webui.test_provider_configuration(
                {"model_mode": "individual", "models": models}, config,
            )
        self.assertFalse(result["ok"])
        self.assertEqual(called, list(webui.ROLES))
        self.assertEqual([item["target"] for item in result["results"]], list(webui.ROLES))
        self.assertEqual(result["results"][1]["status"], 400)
        self.assertIn("land", result["message"])

    def test_fast_probe_uses_the_configured_fast_key_environment(self):
        fast = {"model": "fast-model", "base_url": "https://example.test/v1"}
        with patch.object(webui, "_api_probe_result", return_value={"target": "fast", "ok": True, "status": 200, "model": "fast-model", "message": "ok"}) as probe:
            result = webui.test_fast_configuration({"fast": fast}, {"fast_key_env": "CUSTOM_FAST_KEY"})
        probe.assert_called_once_with(fast, "CUSTOM_FAST_KEY", "Быстрый слой", "fast")
        self.assertTrue(result["ok"])
        self.assertEqual(result["results"][0]["target"], "fast")

    def test_dashboard_api_route_returns_failed_upstream_result_in_json_body(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/test-fast",
                data=json.dumps({"fast": {"base_url": "https://example.test/v1", "model": "fast-model", "api_key": "x"}}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with patch.object(webui, "read_config", return_value={"fast_key_env": "FAST_KEY"}), \
                 patch.object(webui, "test_openai_compatible", side_effect=webui.ApiProbeError("Провайдер вернул HTTP 401.", 401)):
                with urllib.request.urlopen(request, timeout=3) as response:
                    payload = json.loads(response.read().decode())
                    self.assertEqual(response.status, 200)  # probe completed; provider status is in payload
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["results"][0]["status"], 401)
            self.assertEqual(payload["results"][0]["target"], "fast")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_read_config_reports_environment_key_even_when_secret_file_exists(self):
        import os
        import tempfile
        from pathlib import Path

        template = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.toml"
            config.write_text(template, encoding="utf-8")
            (root / "secret.toml").write_text('[keys]\nSOME_OTHER_KEY = "present"\n', encoding="utf-8")
            with patch.object(webui, "ROOT", root), patch.object(webui, "CONFIG", config), \
                 patch.dict(os.environ, {"OPENAI_API_KEY": "environment-token", "RWPILOT_FAST_API_KEY": "fast-token"}):
                result = webui.read_config()
        self.assertTrue(result["role_keys_configured"]["commander"])
        self.assertTrue(result["fast_key_configured"])

    def test_dashboard_api_route_returns_successful_upstream_result_in_json_body(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/test-fast",
                data=json.dumps({"fast": {"base_url": "https://example.test/v1", "model": "fast-model", "api_key": "x"}}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            success = {"ok": True, "status": 200, "model": "fast-model", "message": "Соединение установлено, модель ответила."}
            with patch.object(webui, "read_config", return_value={"fast_key_env": "FAST_KEY"}), \
                 patch.object(webui, "test_openai_compatible", return_value=success):
                with urllib.request.urlopen(request, timeout=3) as response:
                    payload = json.loads(response.read().decode())
                    self.assertEqual(response.status, 200)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["results"][0]["status"], 200)
            self.assertEqual(payload["results"][0]["target"], "fast")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_dashboard_has_inline_api_probe_targets_for_each_configuration(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        html = (root / "bridge" / "web" / "index.html").read_text(encoding="utf-8")
        script = (root / "bridge" / "web" / "app.js").read_text(encoding="utf-8")
        style = (root / "bridge" / "web" / "style.css").read_text(encoding="utf-8")
        self.assertIn('id="shared-api-result"', html)
        self.assertIn('id="fast-api-result"', html)
        self.assertIn("role-api-result-${role}", script)
        self.assertIn("ПОДКЛЮЧЕНИЕ НЕ УДАЛОСЬ", script)
        self.assertIn('source: "dashboard"', script)
        self.assertIn("error.status = response.status", script)
        self.assertIn(".api-probe-result.is-failure", style)
        self.assertIn("@media (max-width: 850px)", style)



if __name__ == "__main__":
    unittest.main()
