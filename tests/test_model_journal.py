import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.model_journal import ModelEventJournal


class ModelEventJournalTests(unittest.TestCase):
    def test_redacts_secrets_and_omits_image_payloads(self):
        journal = ModelEventJournal()
        event = journal.publish({
            "phase": "response_received",
            "api_key": "top-secret",
            "headers": {"Authorization": "Bearer do-not-store"},
            "text": "provider says api_key=inline-secret and Bearer inline-token",
            "image_data": "data:image/png;base64,very-large-payload",
            "image": {"image_width": 100, "image_height": 50},
            "usage": {"prompt_tokens": 10, "completion_tokens": 4},
        })
        self.assertEqual(event["api_key"], "[скрыто]")
        self.assertEqual(event["headers"]["Authorization"], "[скрыто]")
        self.assertNotIn("top-secret", json.dumps(event))
        self.assertNotIn("do-not-store", json.dumps(event))
        self.assertNotIn("inline-secret", event["text"])
        self.assertNotIn("inline-token", event["text"])
        self.assertEqual(event["image_data"], "[изображение скрыто; сохранены только метаданные]")
        self.assertEqual(event["usage"]["prompt_tokens"], 10)
        self.assertEqual(event["image"]["image_width"], 100)

    def test_event_count_is_bounded_and_persisted_as_jsonl(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            journal = ModelEventJournal(path, max_events=2)
            for index in range(3):
                journal.publish({"phase": "test", "index": index})
            self.assertEqual([item["index"] for item in journal.recent(2)], [1, 2])
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual(json.loads(lines[-1])["index"], 2)

    def test_expired_persisted_events_are_removed_on_load(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            expired = {"phase": "old", "timestamp_unix": time.time() - 3_600}
            path.write_text(json.dumps(expired) + "\n", encoding="utf-8")
            journal = ModelEventJournal(path, retention_seconds=60)
            self.assertEqual(journal.recent(10), [])
            self.assertEqual(path.read_text(encoding="utf-8"), "")

    def test_request_counters_count_sent_attempts_failures_and_responses(self):
        journal = ModelEventJournal(max_events=20)
        journal.publish({"phase": "request_sent", "role": "land", "model": "vendor/a"})
        journal.publish({"phase": "request_failed", "role": "land", "model": "vendor/a"})
        journal.publish({"phase": "request_sent", "role": "build", "model": "vendor/b"})
        journal.publish({"phase": "response_invalid", "role": "build", "model": "vendor/b"})
        journal.publish({"phase": "response_received", "role": "commander", "model": "vendor/c"})
        stats = journal.stats()
        self.assertEqual(stats["sent_attempts"], 2)
        self.assertEqual(stats["failed_requests"], 2)
        self.assertEqual(stats["received_responses"], 1)
        self.assertEqual(stats["failures_by_role"], {"land": 1, "build": 1})
        self.assertEqual(stats["failures_by_model"], {"vendor/a": 1, "vendor/b": 1})
        self.assertEqual(stats["attempts_by_role"], {"land": 1, "build": 1})

    def test_invalid_limit_is_rejected(self):
        journal = ModelEventJournal()
        with self.assertRaises(ValueError):
            journal.recent(0)


if __name__ == "__main__":
    unittest.main()
