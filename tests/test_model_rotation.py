from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.error
import os
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Role
from bridge.rts.fast import OpenAICompatibleTransport
from bridge.rts.model_rotation import ModelRotation, normalize_models, retryable_model_http_error
from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig


class ModelRotationTests(unittest.TestCase):
    def test_primary_returns_to_first_place_after_cooldown(self):
        now = [100.0]
        rotation = ModelRotation(("primary", "backup-a", "backup-b"), cooldown_s=20, monotonic=lambda: now[0])
        self.assertEqual(rotation.candidates(), ("primary", "backup-a", "backup-b"))
        rotation.failed("primary", "HTTP 503")
        self.assertEqual(rotation.candidates(), ("backup-a", "backup-b"))
        rotation.failed("backup-a", "HTTP 429")
        self.assertEqual(rotation.candidates(), ("backup-b",))
        now[0] += 21
        self.assertEqual(rotation.candidates(), ("primary", "backup-a", "backup-b"))
        self.assertEqual(rotation.snapshot()["preferred"], "primary")

    def test_when_all_models_are_cooling_the_earliest_is_retried(self):
        now = [10.0]
        rotation = ModelRotation(("main", "spare"), cooldown_s=12, monotonic=lambda: now[0])
        rotation.failed("main", "HTTP 503")
        rotation.failed("spare", "HTTP 503")
        self.assertEqual(rotation.candidates(), ("main", "spare"))
        now[0] += 12.1
        self.assertEqual(rotation.candidates(), ("main", "spare"))

    def test_retry_classifier_does_not_rotate_invalid_credentials(self):
        self.assertTrue(retryable_model_http_error(503, "model overloaded"))
        self.assertTrue(retryable_model_http_error(400, "model_not_available"))
        self.assertTrue(retryable_model_http_error(404, "model_not_found"))
        self.assertFalse(retryable_model_http_error(404, "route not found"))
        self.assertFalse(retryable_model_http_error(401, "invalid api key"))
        self.assertFalse(retryable_model_http_error(403, "insufficient balance"))
        self.assertFalse(retryable_model_http_error(400, "invalid tool schema"))

    def test_model_list_is_normalized_and_bounded(self):
        self.assertEqual(normalize_models(" main ", ["backup", "main", "backup-2"]), ("main", "backup", "backup-2"))
        with self.assertRaises(ValueError):
            normalize_models("main", [f"m{i}" for i in range(9)])

    def test_fast_transport_fails_over_with_the_same_api_key(self):
        calls = []

        def opener(request, timeout):
            model = json.loads(request.data.decode("utf-8"))["model"]
            calls.append((model, request.get_header("Authorization")))
            if model == "primary":
                raise urllib.error.HTTPError(request.full_url, 503, "unavailable", {}, io.BytesIO(b"model_overloaded"))
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": "A"}}]}).encode("utf-8"))

        transport = OpenAICompatibleTransport(
            "https://api.example.test/v1",
            environ={"RWPILOT_FAST_API_KEY": "same-secret"},
            opener=opener,
            model_ids=("primary", "backup"),
        )
        response = transport.complete({"model": "ignored", "messages": []}, 2)
        self.assertEqual(response, "A")
        self.assertEqual([model for model, _ in calls], ["primary", "backup"])
        self.assertEqual({authorization for _, authorization in calls}, {"Bearer same-secret"})
        self.assertEqual(transport.last_model_id, "backup")


    def test_slow_role_fails_over_between_models_with_the_same_key_and_endpoint(self):
        calls = []

        def opener(request, timeout):
            model = json.loads(request.data.decode("utf-8"))["model"]
            calls.append((model, request.full_url, request.get_header("Authorization")))
            if model == "role-primary":
                raise urllib.error.HTTPError(request.full_url, 503, "unavailable", {}, io.BytesIO(b"model_overloaded"))
            return io.BytesIO(json.dumps({
                "choices": [{"message": {"content": json.dumps({"files": [], "summary": "ok"})}, "finish_reason": "stop"}],
            }).encode("utf-8"))

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"RWPILOT_SHARED_API_KEY": "same-role-secret"}):
            seat = OpenAICompatibleSeat(
                OpenAISeatConfig(
                    Role.COMMANDER, "role-primary", "https://gateway.example/v1",
                    "RWPILOT_SHARED_API_KEY", compatibility_mode=True,
                    fallback_models=("role-backup",),
                ),
                directory,
                opener=opener,
            )
            seat.start()
            reply = seat.prompt("test", timeout_s=2)

        self.assertIn('"summary": "ok"', reply.text)
        self.assertEqual([call[0] for call in calls], ["role-primary", "role-backup"])
        self.assertEqual({call[1] for call in calls}, {"https://gateway.example/v1/chat/completions"})
        self.assertEqual({call[2] for call in calls}, {"Bearer same-role-secret"})


    def test_dead_vision_model_fails_over_before_text_only_image_fallback(self):
        calls = []

        def opener(request, timeout):
            body = json.loads(request.data.decode("utf-8"))
            calls.append((body["model"], isinstance(body["messages"][1]["content"], list)))
            if body["model"] == "vision-primary":
                raise urllib.error.HTTPError(request.full_url, 400, "unavailable", {}, io.BytesIO(b"model_not_available"))
            return io.BytesIO(json.dumps({
                "choices": [{"message": {"content": json.dumps({"files": [], "summary": "ok"})}, "finish_reason": "stop"}],
            }).encode("utf-8"))

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"RWPILOT_SHARED_API_KEY": "same-vision-secret"}):
            seat = OpenAICompatibleSeat(
                OpenAISeatConfig(
                    Role.COMMANDER, "vision-primary", "https://gateway.example/v1",
                    "RWPILOT_SHARED_API_KEY", compatibility_mode=True,
                    fallback_models=("vision-backup",),
                ),
                directory,
                opener=opener,
            )
            seat.start()
            reply = seat.prompt_with_image(
                "test map", "data:image/png;base64,AAAA", image_metadata={"width": 1, "height": 1}, timeout_s=2,
            )

        self.assertIn('"summary": "ok"', reply.text)
        self.assertEqual(calls, [("vision-primary", True), ("vision-backup", True)])

    def test_openai_seat_updates_candidate_ids_without_changing_key_or_endpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            seat = OpenAICompatibleSeat(
                OpenAISeatConfig(Role.COMMANDER, "primary", "https://api.example.test/v1", "RWPILOT_SHARED_API_KEY"),
                directory,
                opener=lambda *args, **kwargs: None,
            )
            seat.set_model_candidates(("new-primary", "new-backup"))
            self.assertEqual(seat.config.model, "new-primary")
            self.assertEqual(seat.config.fallback_models, ("new-backup",))
            self.assertEqual(seat.config.api_key_env, "RWPILOT_SHARED_API_KEY")
            self.assertEqual(seat.config.base_url, "https://api.example.test/v1")
            self.assertEqual(seat.model_rotation_status()["models"][1]["model"], "new-backup")


if __name__ == "__main__":
    unittest.main()
