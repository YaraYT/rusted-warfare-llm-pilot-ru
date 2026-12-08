import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.request_throttle import RequestThrottle


class FakeTime:
    def __init__(self, value=119.0):
        self.value = value
        self.sleeps = []

    def clock(self):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds


class RequestThrottleTests(unittest.TestCase):
    def test_fixed_minute_limit_resets_on_system_minute_boundary(self):
        fake = FakeTime(119.0)
        throttle = RequestThrottle(
            rate_limit_enabled=True,
            requests_per_minute=1,
            clock=fake.clock,
            sleeper=fake.sleep,
        )
        throttle.wait_turn()
        self.assertEqual(throttle.status()["requests_used_this_minute"], 1)
        throttle.wait_turn()
        self.assertAlmostEqual(fake.value, 120.0)
        self.assertEqual(throttle.status()["requests_used_this_minute"], 1)

    def test_artificial_delay_is_global_between_requests(self):
        fake = FakeTime(10.0)
        throttle = RequestThrottle(
            delay_enabled=True,
            delay_seconds=2.5,
            clock=fake.clock,
            sleeper=fake.sleep,
        )
        throttle.wait_turn()
        throttle.wait_turn()
        self.assertEqual(fake.sleeps, [2.5])
        self.assertEqual(fake.value, 12.5)

    def test_disabled_throttle_does_not_sleep(self):
        fake = FakeTime()
        throttle = RequestThrottle(clock=fake.clock, sleeper=fake.sleep)
        throttle.wait_turn()
        self.assertEqual(fake.sleeps, [])


if __name__ == "__main__":
    unittest.main()
