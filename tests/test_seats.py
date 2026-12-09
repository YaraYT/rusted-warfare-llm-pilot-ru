import json
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Role
from bridge.rts.seats import (
    ACPConfigurationError,
    ACPError,
    ACPSeat,
    ACPTimeoutError,
    SEAT_CONFIGS,
    SLOW_ROLES,
    SeatConfig,
    SeatPool,
    SubprocessACPTransport,
)


class FakeTransport:
    def __init__(self, role, barrier=None):
        self.role = role
        self.barrier = barrier
        self.start_count = 0
        self.closed = False
        self.requests = []
        self.notifications = []
        self.notification_handler = lambda method, params: None
        self.request_handler = None
        self.current_model = "kimi-code/k3.1-pro"
        self.current_thinking = "high"
        self.current_mode = "default"
        self.available_models = {"kimi-code/k3.1-pro", "kimi-code/kimi-for-coding"}
        self.session_id = f"{role.value}-session"

    def start(self):
        self.start_count += 1

    def set_notification_handler(self, handler):
        self.notification_handler = handler

    def set_request_handler(self, handler):
        self.request_handler = handler

    def request(self, method, params=None, timeout_s=None):
        params = dict(params or {})
        self.requests.append((method, params))
        if method == "initialize":
            return {
                "agentInfo": {"name": "Kimi Code CLI", "version": "fake"},
                "agentCapabilities": {
                    "loadSession": True,
                    "sessionCapabilities": {"resume": {}, "close": {}},
                },
            }
        if method == "session/new":
            return self._session_result(self.session_id)
        if method == "session/resume":
            self.session_id = params["sessionId"]
            return {"configOptions": self._options()}
        if method == "session/set_config_option":
            if params["configId"] == "model":
                self.current_model = params["value"]
            elif params["configId"] == "thinking":
                self.current_thinking = params["value"]
            elif params["configId"] == "mode":
                self.current_mode = params["value"]
            else:
                raise AssertionError("unexpected config id")
            return {"configOptions": self._options()}
        if method == "session/prompt":
            if self.barrier is not None:
                self.barrier.wait(timeout=2)
            text = params["prompt"][0]["text"]
            self.notification_handler("session/update", {
                "sessionId": params["sessionId"],
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"{self.role.value}:{text}"},
                },
            })
            return {"stopReason": "end_turn"}
        if method == "session/close":
            return {}
        raise AssertionError(f"unexpected method {method}")

    def notify(self, method, params=None):
        self.notifications.append((method, dict(params or {})))

    def close(self):
        self.closed = True

    def _session_result(self, session_id):
        return {"sessionId": session_id, "configOptions": self._options()}

    def _options(self):
        return [
            {
                "id": "model",
                "name": "Model",
                "category": "model",
                "type": "select",
                "currentValue": self.current_model,
                "options": [
                    {"value": model, "name": model}
                    for model in sorted(self.available_models)
                ],
            },
            {
                "id": "thinking",
                "name": "Thinking",
                "category": "thought_level",
                "type": "select",
                "currentValue": self.current_thinking,
                "options": [
                    {"value": value, "name": value}
                    for value in ("low", "high", "max")
                ],
            },
            {
                "id": "mode",
                "name": "Session Mode",
                "category": "mode",
                "type": "select",
                "currentValue": self.current_mode,
                "options": [
                    {"value": value, "name": value}
                    for value in ("default", "plan", "auto", "yolo")
                ],
            },
        ]


class TimeoutTransport(FakeTransport):
    def request(self, method, params=None, timeout_s=None):
        if method == "session/prompt":
            self.requests.append((method, dict(params or {})))
            raise ACPTimeoutError("fake timeout")
        return super().request(method, params, timeout_s)


class CloseFailTransport(FakeTransport):
    def request(self, method, params=None, timeout_s=None):
        if method == "session/close":
            self.requests.append((method, dict(params or {})))
            raise ACPError("fake close failure")
        return super().request(method, params, timeout_s)


class SeatConfigurationTests(unittest.TestCase):
    def test_five_roles_use_verified_models_thinking_and_mode(self):
        self.assertEqual(
            set(SLOW_ROLES),
            {Role.COMMANDER, Role.LAND, Role.BUILD, Role.AIR, Role.NAVY},
        )
        self.assertEqual(SEAT_CONFIGS[Role.COMMANDER].model_id, "kimi-code/k3.1-pro")
        self.assertEqual(SEAT_CONFIGS[Role.COMMANDER].thinking, "high")
        for role in (Role.LAND, Role.BUILD, Role.AIR, Role.NAVY):
            self.assertEqual(SEAT_CONFIGS[role].model_id, "kimi-code/kimi-for-coding")
            self.assertEqual(SEAT_CONFIGS[role].thinking, "max")
        for role in SLOW_ROLES:
            self.assertEqual(SEAT_CONFIGS[role].mode, "auto")

    def test_seat_mode_rejects_yolo(self):
        with self.assertRaises(ValueError):
            SeatConfig(
                Role.COMMANDER, "kimi-code/k3.1-pro", "high", mode="yolo",
            )

    def test_missing_advertised_model_fails_instead_of_falling_back(self):
        transport = FakeTransport(Role.COMMANDER)
        transport.available_models = {"another-model"}
        seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], ".", transport)
        with self.assertRaises(ACPConfigurationError):
            seat.start()
        self.assertNotIn(
            "session/set_model",
            [method for method, params in transport.requests],
        )

    def test_missing_mode_selector_fails_instead_of_using_default(self):
        transport = FakeTransport(Role.COMMANDER)
        original_options = transport._options
        transport._options = lambda: [
            option for option in original_options() if option["category"] != "mode"
        ]
        seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], ".", transport)
        with self.assertRaises(ACPConfigurationError):
            seat.start()


class SeatSessionTests(unittest.TestCase):
    def test_new_session_sets_and_verifies_auto_mode(self):
        transport = FakeTransport(Role.COMMANDER)
        seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], ".", transport)
        seat.start()
        mode_changes = [
            params for method, params in transport.requests
            if method == "session/set_config_option" and params["configId"] == "mode"
        ]
        self.assertEqual(len(mode_changes), 1)
        self.assertEqual(mode_changes[0]["value"], "auto")
        self.assertEqual(transport.current_mode, "auto")

    def test_prompt_reuses_one_process_and_explicit_session(self):
        transport = FakeTransport(Role.LAND)
        seat = ACPSeat(SEAT_CONFIGS[Role.LAND], ".", transport)
        session_id = seat.start()
        first = seat.prompt("first")
        second = seat.prompt("second")
        self.assertEqual(first.session_id, session_id)
        self.assertEqual(second.session_id, session_id)
        self.assertEqual(first.text, "land:first")
        self.assertEqual(second.text, "land:second")
        self.assertEqual(transport.start_count, 1)
        methods = [method for method, params in transport.requests]
        self.assertEqual(methods.count("session/new"), 1)
        self.assertEqual(methods.count("session/prompt"), 2)
        self.assertNotIn("session/list", methods)

    def test_resume_uses_explicit_id_and_restores_auto_mode(self):
        transport = FakeTransport(Role.AIR)
        transport.current_model = "kimi-code/kimi-for-coding"
        transport.current_thinking = "max"
        seat = ACPSeat(SEAT_CONFIGS[Role.AIR], ".", transport)
        self.assertEqual(seat.start("air-explicit-id"), "air-explicit-id")
        methods = [method for method, params in transport.requests]
        self.assertIn("session/resume", methods)
        self.assertNotIn("session/new", methods)
        self.assertNotIn("session/list", methods)
        resume = next(params for method, params in transport.requests if method == "session/resume")
        self.assertEqual(resume["sessionId"], "air-explicit-id")
        mode_changes = [
            params for method, params in transport.requests
            if method == "session/set_config_option" and params["configId"] == "mode"
        ]
        self.assertEqual(len(mode_changes), 1)
        self.assertEqual(mode_changes[0]["value"], "auto")
        self.assertEqual(transport.current_mode, "auto")

    def test_timeout_does_not_force_cancel_or_stack_another_prompt(self):
        transport = TimeoutTransport(Role.NAVY)
        transport.current_model = "kimi-code/kimi-for-coding"
        transport.current_thinking = "max"
        seat = ACPSeat(SEAT_CONFIGS[Role.NAVY], ".", transport)
        seat.start()
        with self.assertRaises(ACPTimeoutError):
            seat.prompt("slow", timeout_s=0.01)
        self.assertFalse(seat.cancel())
        self.assertEqual(transport.notifications, [])
        with self.assertRaises(ACPError):
            seat.prompt("must not stack")

    def test_force_cancel_requires_explicit_opt_in(self):
        transport = FakeTransport(Role.COMMANDER)
        seat = ACPSeat(
            SEAT_CONFIGS[Role.COMMANDER],
            ".",
            transport,
            allow_force_abort=True,
        )
        seat.start()
        self.assertTrue(seat.cancel())
        self.assertEqual(transport.notifications, [
            ("session/cancel", {"sessionId": "commander-session"}),
        ])

    def test_close_failure_still_closes_transport(self):
        transport = CloseFailTransport(Role.COMMANDER)
        seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], ".", transport)
        seat.start()
        with self.assertRaises(ACPError):
            seat.close()
        self.assertTrue(transport.closed)
        self.assertFalse(seat.started)
        self.assertEqual(transport.notifications, [])

    def test_pool_prompts_all_roles_in_parallel_without_sharing_sessions(self):
        barrier = threading.Barrier(5)
        seats = [
            ACPSeat(SEAT_CONFIGS[role], ".", FakeTransport(role, barrier))
            for role in SLOW_ROLES
        ]
        pool = SeatPool(seats)
        try:
            started = pool.start_all()
            self.assertTrue(all(result.ok for result in started.values()))
            prompts = {role: f"work-{role.value}" for role in SLOW_ROLES}
            results = pool.prompt_all(prompts, timeout_s=2)
            self.assertTrue(all(result.ok for result in results.values()), results)
            self.assertEqual(
                {result.session_id for result in results.values()},
                {f"{role.value}-session" for role in SLOW_ROLES},
            )
            for role in SLOW_ROLES:
                self.assertEqual(results[role].text, f"{role.value}:work-{role.value}")
                self.assertEqual(seats[list(SLOW_ROLES).index(role)].transport.start_count, 1)
        finally:
            pool.close()

    def test_pool_rejects_shared_or_empty_resume_ids_before_starting(self):
        seats = [
            ACPSeat(SEAT_CONFIGS[role], ".", FakeTransport(role))
            for role in SLOW_ROLES
        ]
        for ids in (
            {Role.LAND: "shared", Role.BUILD: "shared"},
            {Role.AIR: ""},
        ):
            with self.subTest(ids=ids):
                pool = SeatPool(seats)
                try:
                    with self.assertRaises(ValueError):
                        pool.start_all(ids)
                    self.assertTrue(all(seat.transport.start_count == 0 for seat in seats))
                finally:
                    pool.close()


class FakeStdout:
    def __init__(self):
        self.lines = queue.Queue()

    def __iter__(self):
        return self

    def __next__(self):
        line = self.lines.get()
        if line == "":
            raise StopIteration
        return line


class FakeStdin:
    def __init__(self, process):
        self.process = process
        self.closed = False

    def write(self, line):
        if self.closed:
            raise OSError("closed")
        self.process.respond(json.loads(line))

    def flush(self):
        pass

    def close(self):
        if not self.closed:
            self.closed = True
            self.process.finish()


class FakeProcess:
    def __init__(self):
        self.stdin = FakeStdin(self)
        self.stdout = FakeStdout()
        self.returncode = None
        self.messages = []

    def respond(self, message):
        self.messages.append(message)
        if "id" not in message:
            return
        method = message["method"]
        params = message.get("params", {})
        if method == "initialize":
            result = {
                "agentInfo": {"name": "Kimi Code CLI", "version": "fake-process"},
                "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
            }
        elif method == "session/new":
            result = {
                "sessionId": "fake-process-session",
                "configOptions": [
                    {
                        "id": "model",
                        "category": "model",
                        "currentValue": "kimi-code/k3.1-pro",
                        "options": [{"value": "kimi-code/k3.1-pro", "name": "K3.1 Pro"}],
                    },
                    {
                        "id": "thinking",
                        "category": "thought_level",
                        "currentValue": "high",
                        "options": [{"value": "high", "name": "High"}],
                    },
                    {
                        "id": "mode",
                        "category": "mode",
                        "currentValue": "auto",
                        "options": [
                            {"value": value, "name": value}
                            for value in ("default", "plan", "auto", "yolo")
                        ],
                    },
                ],
            }
        elif method == "session/prompt":
            self.stdout.lines.put(json.dumps({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": params["sessionId"],
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "fake-process-reply"},
                    },
                },
            }) + "\n")
            result = {"stopReason": "end_turn"}
        elif method == "session/close":
            result = {}
        else:
            raise AssertionError(method)
        self.stdout.lines.put(json.dumps({
            "jsonrpc": "2.0",
            "id": message["id"],
            "result": result,
        }) + "\n")

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.finish()
        return 0

    def finish(self):
        if self.returncode is None:
            self.returncode = 0
            self.stdout.lines.put("")


class StubbornStdin(FakeStdin):
    def close(self):
        self.closed = True


class StubbornProcess(FakeProcess):
    def __init__(self):
        super().__init__()
        self.stdin = StubbornStdin(self)
        self.wait_timeouts = []
        self.terminate_count = 0
        self.kill_count = 0

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self.returncode is None:
            raise subprocess.TimeoutExpired("kimi", timeout)
        return self.returncode

    def terminate(self):
        self.terminate_count += 1

    def kill(self):
        self.kill_count += 1
        self.finish()


class SubprocessTransportTests(unittest.TestCase):
    def test_json_rpc_adapter_uses_one_fake_long_lived_process(self):
        process = FakeProcess()
        launches = []

        def popen(*args, **kwargs):
            launches.append((args, kwargs))
            return process

        with tempfile.TemporaryDirectory() as directory:
            transport = SubprocessACPTransport(directory, popen_factory=popen)
            seat = ACPSeat(SEAT_CONFIGS[Role.COMMANDER], directory, transport)
            seat.start()
            self.assertEqual(seat.prompt("one").text, "fake-process-reply")
            self.assertEqual(seat.prompt("two").text, "fake-process-reply")
            seat.close()
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0][0][0], ["kimi", "acp"])
        methods = [message["method"] for message in process.messages]
        self.assertEqual(methods.count("session/new"), 1)
        self.assertEqual(methods.count("session/prompt"), 2)

    def test_stubborn_process_is_terminated_then_killed_on_transport_close(self):
        process = StubbornProcess()
        transport = SubprocessACPTransport(
            ".", popen_factory=lambda *args, **kwargs: process,
        )
        transport.start()
        transport.close()
        self.assertTrue(process.stdin.closed)
        self.assertEqual(process.wait_timeouts, [2, 1, 1])
        self.assertEqual(process.terminate_count, 1)
        self.assertEqual(process.kill_count, 1)
        self.assertEqual(process.poll(), 0)

    def test_transport_refuses_cwd_recent_session_shortcuts(self):
        launches = []

        def popen(*args, **kwargs):
            launches.append((args, kwargs))
            return FakeProcess()

        transport = SubprocessACPTransport(
            ".", command=("kimi", "--continue"), popen_factory=popen,
        )
        with self.assertRaises(ValueError):
            transport.start()
        self.assertEqual(launches, [])


if __name__ == "__main__":
    unittest.main()

class OpenAICompatibleSeatTests(unittest.TestCase):
    def test_close_cancels_an_inflight_request_before_any_followup_action(self):
        import json
        import os
        import threading
        from unittest.mock import patch
        from bridge.rts.seats.openai import (
            OpenAICompatibleSeat, OpenAISeatConfig, SeatCancelledError,
        )
        from bridge.rts.contracts import Role

        entered = threading.Event()
        release = threading.Event()
        events = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size):
                return json.dumps({"choices": [{"message": {"content": "late answer"}}]}).encode()
        def opener(request, timeout):
            entered.set()
            release.wait(timeout=2)
            return Response()

        seat = OpenAICompatibleSeat(
            OpenAISeatConfig(Role.LAND, "m", "https://provider.test/v1", "CANCEL_KEY", "none"),
            ".", opener=opener,
        )
        seat.set_event_callback(events.append)
        failures = []
        with patch.dict(os.environ, {"CANCEL_KEY": "secret"}):
            seat.start()
            worker = threading.Thread(
                target=lambda: self._capture_exception(seat, failures), daemon=True
            )
            worker.start()
            self.assertTrue(entered.wait(timeout=1))
            seat.cancel()
            release.set()
            worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], SeatCancelledError)
        self.assertFalse(any(event["phase"] == "response_received" for event in events))

    @staticmethod
    def _capture_exception(seat, failures):
        try:
            seat.prompt("test")
        except Exception as exc:
            failures.append(exc)

    def test_role_seat_uses_openai_chat_completions_and_configured_key(self):
        import json
        import os
        from unittest.mock import patch
        from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig
        from bridge.rts.contracts import Role

        captured = {}
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size): return json.dumps({"choices": [{"message": {"content": "{\\\"ok\\\":true}"}}]}).encode()
        def opener(request, timeout):
            captured["url"] = request.full_url
            captured["auth"] = request.get_header("Authorization")
            captured["payload"] = json.loads(request.data)
            return Response()
        config = OpenAISeatConfig(Role.LAND, "test/model", "https://provider.test/v1", "TEST_ROLE_KEY", "high")
        seat = OpenAICompatibleSeat(config, ".", opener=opener)
        with patch.dict(os.environ, {"TEST_ROLE_KEY": "secret"}):
            session = seat.start()
            reply = seat.prompt('{"snapshot":1}')
        self.assertEqual(reply.session_id, session)
        self.assertIn("/chat/completions", captured["url"])
        self.assertEqual(captured["auth"], "Bearer secret")
        self.assertEqual(captured["payload"]["model"], "test/model")
        self.assertEqual(captured["payload"]["messages"][1]["content"], '{"snapshot":1}')
        self.assertEqual(captured["payload"]["messages"][0]["role"], "system")
        self.assertIn("нет инструментов файловой системы", captured["payload"]["messages"][0]["content"])
        seat.close()

    def test_tool_call_mode_writes_authorized_role_file(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig
        from bridge.rts.contracts import Role

        calls = []
        responses = [
            {"choices": [{"message": {"content": None, "tool_calls": [{
                "id": "call-1", "type": "function", "function": {
                    "name": "write_json_file",
                    "arguments": json.dumps({"path": "tasks/plan.json", "content": {"task_id": "tool-task"}}),
                },
            }]}}]},
            {"choices": [{"message": {"content": "Задача создана.", "tool_calls": []}}]},
        ]
        class Response:
            def __init__(self, value): self.value = value
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size): return json.dumps(self.value).encode()
        def opener(request, timeout):
            payload = json.loads(request.data)
            calls.append(payload)
            return Response(responses.pop(0))
        with tempfile.TemporaryDirectory() as directory:
            config = OpenAISeatConfig(Role.LAND, "tool-model", "https://provider.test/v1", "TOOL_KEY", "none", False)
            seat = OpenAICompatibleSeat(config, directory, opener=opener)
            with patch.dict(os.environ, {"TOOL_KEY": "secret"}):
                seat.start()
                reply = seat.prompt('{"snapshot":true}')
            self.assertEqual(reply.stop_reason, "tool_calls_completed")
            self.assertEqual(reply.written_files, ("tasks/plan.json",))
            self.assertEqual(json.loads((Path(directory) / "tasks" / "plan.json").read_text()), {"task_id": "tool-task"})
            self.assertIn("tools", calls[0])
            self.assertEqual(calls[1]["messages"][-1]["role"], "tool")

    def test_tool_call_mode_rejects_unauthorized_role_path(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig
        from bridge.rts.contracts import Role

        response = {"choices": [{"message": {"content": None, "tool_calls": [{
            "id": "call-1", "type": "function", "function": {
                "name": "write_json_file",
                "arguments": json.dumps({"path": "work_orders/nope.json", "content": {}}),
            },
        }]}}]}
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size): return json.dumps(response).encode()
        def opener(request, timeout): return Response()
        with tempfile.TemporaryDirectory() as directory:
            seat = OpenAICompatibleSeat(OpenAISeatConfig(Role.LAND, "m", "https://p.test/v1", "TOOL_KEY", "none", False), directory, opener=opener)
            with patch.dict(os.environ, {"TOOL_KEY": "secret"}):
                seat.start()
                with self.assertRaisesRegex(Exception, "Инструмент отклонил запись"):
                    seat.prompt("do it")
            self.assertFalse((Path(directory) / "work_orders" / "nope.json").exists())

    def test_tool_call_mode_requires_compatibility_for_text_only_models(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig
        from bridge.rts.contracts import Role
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size): return json.dumps({"choices": [{"message": {"content": "Обычный текст"}}]}).encode()
        with tempfile.TemporaryDirectory() as directory:
            seat = OpenAICompatibleSeat(OpenAISeatConfig(Role.NAVY, "m", "https://p.test/v1", "TOOL_KEY", "none", False), directory, opener=lambda *a, **k: Response())
            with patch.dict(os.environ, {"TOOL_KEY": "secret"}):
                seat.start()
                with self.assertRaisesRegex(Exception, "включите режим совместимости"):
                    seat.prompt("do it")
    def test_tool_call_mode_can_finish_without_game_action(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig
        from bridge.rts.contracts import Role
        response = {"choices": [{"message": {"content": None, "tool_calls": [{
            "id": "call-finish", "type": "function", "function": {
                "name": "finish_without_action", "arguments": json.dumps({"summary": "Нет безопасной задачи."}),
            },
        }]}}]}
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size): return json.dumps(response).encode()
        with tempfile.TemporaryDirectory() as directory:
            seat = OpenAICompatibleSeat(OpenAISeatConfig(Role.AIR, "m", "https://p.test/v1", "TOOL_KEY", "none", False), directory, opener=lambda *a, **k: Response())
            with patch.dict(os.environ, {"TOOL_KEY": "secret"}):
                seat.start()
                reply = seat.prompt("wait")
            self.assertEqual(reply.stop_reason, "tool_calls_completed")
            self.assertEqual(reply.text, "Нет безопасной задачи.")
            self.assertEqual(reply.written_files, ())


    def test_role_instruction_reaches_system_prompt_and_prompt_metrics_are_recorded(self):
        import json
        import os
        from unittest.mock import patch
        from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig
        from bridge.rts.contracts import Role

        captured = {}
        events = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size):
                return json.dumps({"choices": [{"message": {"content": "Принято."}, "finish_reason": "stop"}]}).encode()

        def opener(request, timeout):
            captured["payload"] = json.loads(request.data)
            return Response()

        prompt = json.dumps({
            "role": "land",
            "facts": {
                "own": [{"id": 1}, {"id": 2}],
                "visible_enemies": [{"id": 9}],
                "allies": [],
                "changes": {"enemy_moved": [{"id": 9}]},
            },
            "tasks": [{"task_id": "t1"}],
            "inbox": [{"message_id": "m1"}],
            "journal": [],
            "roster": [{"squad_id": "L1"}],
        }, ensure_ascii=False, separators=(",", ":"))
        role_instruction = "ТЕСТОВАЯ ДИСЦИПЛИНА РОЛИ LAND"
        seat = OpenAICompatibleSeat(
            OpenAISeatConfig(Role.LAND, "test-model", "https://provider.test/v1", "ROLE_KEY", "none"),
            ".", opener=opener,
        )
        seat.set_event_callback(events.append)
        with patch.dict(os.environ, {"ROLE_KEY": "secret"}):
            seat.start()
            reply = seat.prompt_with_context(
                prompt,
                request_context={
                    "role_instruction": role_instruction,
                    "context_counts": {
                        "facts.own": 2,
                        "facts.visible_enemies": 1,
                        "facts.allies": 0,
                        "facts.changes.enemy_moved": 1,
                        "tasks": 1,
                        "inbox": 1,
                        "journal": 0,
                        "roster": 1,
                    },
                },
            )
        self.assertEqual(reply.text, "Принято.")
        system_prompt = captured["payload"]["messages"][0]["content"]
        self.assertIn(role_instruction, system_prompt)
        event = next(item for item in events if item["phase"] == "request_started")
        sent = next(item for item in events if item["phase"] == "request_sent")
        self.assertEqual(sent["model"], "test-model")
        self.assertEqual(sent["messages"][0]["role"], "system")
        self.assertIn(role_instruction, sent["messages"][0]["text"])
        self.assertEqual(sent["messages"][1]["role"], "user")
        self.assertEqual(sent["messages"][1]["text"], prompt)
        self.assertEqual(sent["tools"], [])
        self.assertIs(sent["stream"], False)
        self.assertFalse(sent["messages"][1]["truncated"])
        self.assertEqual(event["user_prompt_chars"], len(prompt))
        self.assertEqual(event["user_prompt_bytes"], len(prompt.encode("utf-8")))
        self.assertEqual(event["role_instruction_chars"], len(role_instruction))
        self.assertEqual(event["context_counts"], {
            "facts.own": 2,
            "facts.visible_enemies": 1,
            "facts.allies": 0,
            "facts.changes.enemy_moved": 1,
            "tasks": 1,
            "inbox": 1,
            "journal": 0,
            "roster": 1,
        })
        self.assertGreater(event["system_prompt_chars"], len(role_instruction))
        self.assertNotIn("messages", event)
        self.assertNotIn("request_payload_bytes", event)
        self.assertGreater(sent["request_payload_bytes"], event["user_prompt_bytes"])
        seat.close()

    def test_multimodal_payload_and_request_context_are_journaled_without_base64(self):
        import json
        import os
        from unittest.mock import patch
        from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig
        from bridge.rts.contracts import Role

        captured = {}
        events = []
        image = "data:image/png;base64,QUJDREVGRw=="
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size):
                return json.dumps({"choices": [{"message": {
                    "content": "Карта получена.",
                    "reasoning_summary": "На западе заметна вода.",
                }, "finish_reason": "stop"}], "usage": {"prompt_tokens": 30, "completion_tokens": 8, "total_tokens": 38}}).encode()
        def opener(request, timeout):
            captured["payload"] = json.loads(request.data)
            return Response()
        seat = OpenAICompatibleSeat(
            OpenAISeatConfig(Role.COMMANDER, "vision-model", "https://provider.test/v1", "VISION_KEY", "high"),
            ".", opener=opener,
        )
        seat.set_event_callback(events.append)
        with patch.dict(os.environ, {"VISION_KEY": "secret"}):
            seat.start()
            seat.prompt_with_context(
                '{"map":"current"}',
                request_context={"match_id": "match-9", "observation_seq": 17, "game_s": 90},
                image_data_url=image,
                image_metadata={"image_width": 64, "image_height": 32},
            )
        user_content = captured["payload"]["messages"][1]["content"]
        self.assertEqual(user_content[0]["text"], '{"map":"current"}')
        self.assertEqual(user_content[1]["type"], "image_url")
        self.assertEqual(user_content[1]["image_url"]["url"], image)
        self.assertIn("match-9", [item.get("match_id") for item in events])
        self.assertIn(17, [item.get("observation_seq") for item in events])
        response_event = next(item for item in events if item["phase"] == "response_received")
        self.assertEqual(response_event["reasoning_summary"], "На западе заметна вода.")
        self.assertEqual(response_event["usage"]["total_tokens"], 38)
        self.assertNotIn(image, json.dumps(events))
        seat.close()

    def test_provider_rejection_retries_as_text_and_records_the_fallback(self):
        import io
        import json
        import os
        import urllib.error
        from unittest.mock import patch
        from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig
        from bridge.rts.contracts import Role

        requests = []
        events = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size): return json.dumps({"choices": [{"message": {"content": "Текстовый ответ"}}]}).encode()
        def opener(request, timeout):
            payload = json.loads(request.data)
            requests.append(payload)
            if len(requests) == 1:
                raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b""))
            return Response()
        seat = OpenAICompatibleSeat(
            OpenAISeatConfig(Role.LAND, "text-model", "https://provider.test/v1", "VISION_KEY", "none"),
            ".", opener=opener,
        )
        seat.set_event_callback(events.append)
        with patch.dict(os.environ, {"VISION_KEY": "secret"}):
            seat.start()
            reply = seat.prompt_with_context(
                "Текст",
                request_context={"match_id": "match-1", "observation_seq": 4},
                image_data_url="data:image/png;base64,QUJD",
                image_metadata={"image_width": 8, "image_height": 8},
            )
        self.assertEqual(reply.text, "Текстовый ответ")
        self.assertIsInstance(requests[0]["messages"][1]["content"], list)
        self.assertEqual(requests[1]["messages"][1]["content"], "Текст")
        self.assertTrue(any(item["phase"] == "image_unsupported" for item in events))
        self.assertTrue(all(item.get("match_id") == "match-1" for item in events))
        seat.close()

    def test_tool_call_events_keep_conversation_and_tool_ids_separate(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        from bridge.rts.seats.openai import OpenAICompatibleSeat, OpenAISeatConfig
        from bridge.rts.contracts import Role

        responses = [
            {"choices": [{"message": {"content": None, "tool_calls": [{
                "id": "provider-tool-17", "type": "function", "function": {
                    "name": "write_json_file",
                    "arguments": json.dumps({"path": "tasks/plan.json", "content": {"task_id": "ok"}}),
                },
            }]}}]},
            {"choices": [{"message": {"content": "Готово.", "tool_calls": []}}]},
        ]
        events = []
        class Response:
            def __init__(self, value): self.value = value
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size): return json.dumps(self.value).encode()
        def opener(request, timeout): return Response(responses.pop(0))
        with tempfile.TemporaryDirectory() as directory:
            seat = OpenAICompatibleSeat(
                OpenAISeatConfig(Role.LAND, "tool-model", "https://provider.test/v1", "TOOL_KEY", "none", False),
                directory, opener=opener,
            )
            seat.set_event_callback(events.append)
            with patch.dict(os.environ, {"TOOL_KEY": "secret"}):
                seat.start()
                seat.prompt_with_context("Задача", request_context={"match_id": "m", "observation_seq": 2})
            conversation_ids = {item.get("call_id") for item in events if item.get("call_id")}
            self.assertEqual(len(conversation_ids), 1)
            tool_event = next(item for item in events if item["phase"] == "tool_result")
            self.assertEqual(tool_event["tool_call_id"], "provider-tool-17")
            self.assertNotEqual(tool_event["call_id"], tool_event["tool_call_id"])
            self.assertIn("игровая команда ещё не исполнена", tool_event["effect"])
