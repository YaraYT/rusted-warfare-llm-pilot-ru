from __future__ import annotations

import threading
import time
import unittest

from bridge.rts.fast import FastDecision, FastOption, FastReport, FastRequest
from bridge.rts.fast_async import AsyncFastRunner


def request(squad_id: str) -> FastRequest:
    return FastRequest(
        squad_id=squad_id,
        task_id=f"task-{squad_id}",
        game_s=10,
        valid_until_s=20,
        base_seq=1,
        team_summary="test team",
        options=(FastOption("KEEP", "Сохранить текущий приказ"),),
    )


class AsyncFastRunnerTests(unittest.TestCase):
    def test_worker_limit_and_duplicate_squad_guard(self):
        started = threading.Event()
        release = threading.Event()

        class Layer:
            def decide(self, item, previous):
                started.set()
                release.wait(timeout=2)
                return FastDecision(None, FastReport("kept", None, item.game_s, "test", "KEEP"))

        runner = AsyncFastRunner(Layer(), max_workers=1)
        try:
            self.assertTrue(runner.submit(request("L1")))
            self.assertTrue(started.wait(timeout=1))
            self.assertFalse(runner.submit(request("L1")))
            self.assertFalse(runner.submit(request("L2")))
            self.assertEqual(runner.status()["in_flight"], 1)
            release.set()
            self.assertTrue(self._wait_until(lambda: bool(runner.drain())))
            self.assertEqual(runner.status()["in_flight"], 0)
        finally:
            release.set()
            runner.close()

    def test_reset_discards_old_generation_result(self):
        old_started = threading.Event()
        release_old = threading.Event()
        new_finished = threading.Event()
        lock = threading.Lock()
        calls = 0

        class Layer:
            def decide(self, item, previous):
                nonlocal calls
                with lock:
                    calls += 1
                    call_number = calls
                if call_number == 1:
                    old_started.set()
                    release_old.wait(timeout=3)
                else:
                    new_finished.set()
                return FastDecision(None, FastReport("kept", None, item.game_s, f"model-{call_number}", "KEEP"))

        runner = AsyncFastRunner(Layer(), max_workers=1)
        try:
            self.assertTrue(runner.submit(request("L1")))
            self.assertTrue(old_started.wait(timeout=1))
            runner.reset()
            self.assertTrue(runner.submit(request("L1")))
            self.assertTrue(new_finished.wait(timeout=1))
            results = self._wait_drain(runner)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].decision.report.model_id, "model-2")
            release_old.set()
            self.assertEqual(runner.drain(), ())
        finally:
            release_old.set()
            runner.close()

    @staticmethod
    def _wait_until(predicate, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    @classmethod
    def _wait_drain(cls, runner: AsyncFastRunner):
        result = []
        def collect():
            drained = runner.drain()
            if drained:
                result.extend(drained)
            return bool(result)
        if not cls._wait_until(collect):
            raise AssertionError("fast worker did not finish in time")
        return tuple(result)


if __name__ == "__main__":
    unittest.main()
