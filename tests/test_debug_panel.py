import json
import sys
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.debug_panel import DebugPanel


class DebugPanelTests(unittest.TestCase):
    def test_read_only_summary_is_served_over_loopback(self):
        panel = DebugPanel(lambda: {"game_s": 20, "task": "task-1", "status": "failed"}, port=0)
        panel.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{panel.port}/api/summary", timeout=2) as response:
                self.assertEqual(json.loads(response.read())["status"], "failed")
            with urllib.request.urlopen(f"http://127.0.0.1:{panel.port}/", timeout=2) as response:
                self.assertIn("Только для внутренней проверки".encode("utf-8"), response.read())
        finally:
            panel.stop()
        self.assertIsNone(panel.server)


    def test_events_endpoint_and_dynamic_image_control(self):
        applied = []
        panel = DebugPanel(
            lambda: {"game_s": 20},
            port=0,
            events=lambda limit: [{"phase": "response_received", "seq": 7}][:limit],
            event_stats=lambda: {"sent_attempts": 4, "failed_requests": 2, "window_events": 9},
            control=lambda name, payload: applied.append((name, payload)) or {
                "accepted": True, "applied": True, "map_image_enabled": payload.get("enabled")
            },
        )
        panel.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{panel.port}/api/events?limit=5", timeout=2) as response:
                event_payload = json.loads(response.read())
                self.assertEqual(event_payload["events"][0]["seq"], 7)
                self.assertEqual(event_payload["stats"]["failed_requests"], 2)
            request = urllib.request.Request(
                f"http://127.0.0.1:{panel.port}/api/control/map-image",
                data=json.dumps({"enabled": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertTrue(json.loads(response.read())["applied"])
            self.assertEqual(applied, [("map-image", {"enabled": True})])
        finally:
            panel.stop()

    def test_ai_and_model_rotation_controls_reach_runtime_callback(self):
        applied = []
        panel = DebugPanel(lambda: {}, port=0, control=lambda name, payload: applied.append((name, payload)) or {"accepted": True, "applied": True})
        panel.start()
        try:
            operations = [
                ("/api/control/ai-enabled", {"enabled": False}, "ai-enabled"),
                ("/api/control/ai-restart", {}, "ai-restart"),
                ("/api/control/model-rotation", {"models": {"commander": {"model": "p", "fallback_models": ["b"]}}}, "model-rotation"),
            ]
            for path, payload, _ in operations:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{panel.port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with urllib.request.urlopen(request, timeout=2) as response:
                    self.assertTrue(json.loads(response.read())["applied"])
            self.assertEqual([name for name, _ in applied], [item[2] for item in operations])
        finally:
            panel.stop()

    def test_dynamic_control_rejects_cross_origin_and_wrong_content_type(self):
        panel = DebugPanel(lambda: {}, port=0, control=lambda name, payload: {"applied": True})
        panel.start()
        try:
            url = f"http://127.0.0.1:{panel.port}/api/control/map-image"
            cross_origin = urllib.request.Request(
                url, data=b'{"enabled":true}',
                headers={"Content-Type": "application/json", "Origin": "http://attacker.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(cross_origin, timeout=2)
            self.assertEqual(caught.exception.code, 403)
            wrong_type = urllib.request.Request(
                url, data=b'{"enabled":true}',
                headers={"Content-Type": "text/plain"}, method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(wrong_type, timeout=2)
            self.assertEqual(caught.exception.code, 415)
        finally:
            panel.stop()

if __name__ == "__main__":
    unittest.main()
