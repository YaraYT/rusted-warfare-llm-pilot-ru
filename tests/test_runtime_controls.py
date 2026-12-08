from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Role
from bridge.rts.executor import RecordingTransport
from bridge.rts.game_link import GameLink
from bridge.rts.fast import FastLayer
from bridge.rts.observations import ObservationStore
from bridge.rts.runtime import RTSRuntime


class FakeSeat:
    def __init__(self):
        self.config = SimpleNamespace(model="primary", fallback_models=(), api_key_env="RWPILOT_SHARED_API_KEY", base_url="https://api.example.test/v1")
        self.models = ("primary",)
        self.started = False
        self.start_count = 0
        self.close_count = 0

    def set_model_candidates(self, model_ids):
        self.models = tuple(model_ids)
        self.config.model = self.models[0]
        self.config.fallback_models = self.models[1:]

    def model_rotation_status(self):
        return {"primary": self.models[0], "preferred": self.models[0], "models": [{"model": value, "available": True, "retry_in_s": 0} for value in self.models]}

    def start(self, timeout_s=None):
        self.started = True
        self.start_count += 1
        return f"session-{self.start_count}"

    def close(self):
        self.started = False
        self.close_count += 1

    def prompt(self, prompt, timeout_s=None):
        return SimpleNamespace(text="ok", tool_calls=())


class FakeFastTransport:
    def __init__(self):
        self.models = ("fast-primary",)

    def set_model_candidates(self, models):
        self.models = tuple(models)

    def model_rotation_status(self):
        return {"primary": self.models[0], "preferred": self.models[0], "models": [{"model": value, "available": True, "retry_in_s": 0} for value in self.models]}

    def complete(self, payload, timeout_s):
        return "KEEP"


class RuntimeControlTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="rts-control-tests-")

    def tearDown(self):
        self.temporary.cleanup()

    def make_runtime(self):
        self.seat = FakeSeat()
        self.fast_transport = FakeFastTransport()
        self.game_link = GameLink()
        self.runtime = RTSRuntime(
            game_link=self.game_link,
            transport=RecordingTransport(lambda command: None),
            observations=ObservationStore(),
            seats={Role.COMMANDER: self.seat},
            fast_layer=FastLayer(self.fast_transport),
            work_root=Path(self.temporary.name) / "runtime",
        )
        return self.runtime

    def test_ai_can_be_paused_and_resumed_without_closing_game_runtime(self):
        runtime = self.make_runtime()
        try:
            paused = runtime.set_ai_enabled(False)
            self.assertFalse(paused["ai_enabled"])
            self.assertFalse(runtime.summary()["ai_enabled"])
            resumed = runtime.set_ai_enabled(True)
            self.assertTrue(resumed["ai_enabled"])
            self.assertTrue(runtime.summary()["ai_enabled"])
            self.assertIs(runtime.game_link, self.game_link)
        finally:
            runtime.close()

    def test_restart_ai_marks_model_sessions_pending_but_preserves_match_link(self):
        runtime = self.make_runtime()
        try:
            result = runtime.restart_ai()
            self.assertTrue(result["game_link_preserved"])
            self.assertEqual(result["restart"], "pending")
            self.assertTrue(runtime.summary()["ai_enabled"])
            self.assertTrue(runtime.fanout.status()["commander"]["restart_pending"])
        finally:
            runtime.close()

    def test_model_rotation_updates_live_seats_and_fast_transport_with_existing_key(self):
        runtime = self.make_runtime()
        try:
            result = runtime.update_model_rotation({
                "models": {"commander": {"model": "new-primary", "fallback_models": ["backup-1", "backup-2"]}},
                "fast": {"model": "fast-new", "fallback_models": ["fast-backup"]},
            })
            self.assertTrue(result["applied"])
            self.assertEqual(self.seat.models, ("new-primary", "backup-1", "backup-2"))
            self.assertEqual(self.fast_transport.models, ("fast-new", "fast-backup"))
            self.assertEqual(self.seat.config.api_key_env, "RWPILOT_SHARED_API_KEY")
            self.assertEqual(self.seat.config.base_url, "https://api.example.test/v1")
            self.assertFalse(result["key_rotation"])
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
