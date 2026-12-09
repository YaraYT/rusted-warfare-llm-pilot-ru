import json
import socket
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import Command, ReceiptStage, Role
from bridge.rts.game_link import GameLink


HELLO = {"type": "hello", "protocol": 2, "time_unit": "game_seconds", "coordinate_unit": "grid", "multiplayer_allowed": False}
MAP = {
    "type": "map", "complete": True, "match_id": "m1", "seq": 1,
    "game_s": 0, "width": 1, "height": 1, "rows": ["."], "resources": [],
}
SNAPSHOT = {
    "type": "snapshot", "match_id": "m1", "seq": 2, "game_s": 5,
    "team": {"id": 4, "funds": 100}, "own": [{
        "id": 7, "type": "builder", "team": 4, "x": 0, "y": 0, "hp": 100,
        "max_hp": 100, "can_build": True, "building": False,
    }], "visible_enemies": [],
}


def activate_local_player(link, team_id=4, role="client"):
    link._accept_control_context({
        "status": "active", "source": "local_player", "role": role,
        "team_id": team_id, "match_id": "m1", "message": "local player confirmed",
    })


class FakeAgent:
    def __init__(self, old=False):
        self.old = old
        self.commands = []
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        client = None
        reader = None
        try:
            client, _ = self.server.accept()
            reader = client.makefile("r", encoding="utf-8")
            if self.old:
                client.sendall((json.dumps(SNAPSHOT) + "\n").encode())
                return
            messages = (
                HELLO,
                {"type": "match", "match_id": "m1"},
                {"type": "control_context", "status": "active", "source": "local_player",
                 "role": "client", "team_id": 4, "match_id": "m1", "message": "local player confirmed"},
                MAP,
                SNAPSHOT,
            )
            for message in messages:
                client.sendall((json.dumps(message) + "\n").encode())
            line = reader.readline()
            if line:
                self.commands.append(json.loads(line))
                receipt = {
                    "type": "receipt", "request_id": self.commands[0]["request_id"],
                    "task_id": "task-1", "stage": "accepted", "game_s": 6,
                    "accepted_count": 1, "detail": {"evidence": "waypoint"},
                }
                client.sendall((json.dumps(receipt) + "\n").encode())
        except (OSError, ValueError):
            pass
        finally:
            if reader is not None:
                reader.close()
            if client is not None:
                client.close()

    def close(self):
        self.server.close()


class GameLinkTests(unittest.TestCase):
    def test_local_player_role_from_java_is_accepted(self):
        link = GameLink()
        link._dispatch({"type": "match", "match_id": "m1"})
        link._dispatch({
            "type": "control_context", "status": "active", "source": "local_player",
            "role": "local_player", "team_id": 4, "match_id": "m1", "message": "local player confirmed",
        })
        self.assertEqual(link.control_context["status"], "active")
        self.assertEqual(link.control_context["role"], "local_player")

    def test_local_player_control_context_is_bound_to_the_active_match(self):
        link = GameLink()
        link._dispatch({"type": "match", "match_id": "m1"})
        link._dispatch({
            "type": "control_context", "status": "active", "source": "local_player",
            "role": "host", "team_id": 4, "match_id": "m1",
            "message": "ИИ закреплён за локальным игроком-хостом.",
        })
        self.assertEqual(link.control_context["status"], "active")
        self.assertEqual(link.control_context["role"], "host")
        self.assertEqual(link.control_context["team_id"], 4)

    def test_blocked_local_player_context_discards_stale_observations(self):
        link = GameLink()
        activate_local_player(link)
        link._accept_map(MAP)
        link._accept_snapshot(SNAPSHOT)
        self.assertIsNotNone(link.observations.latest)
        link._dispatch({
            "type": "control_context", "status": "blocked", "source": "local_player",
            "role": "client", "team_id": 4, "match_id": "m1",
            "reason": "local_player_changed", "message": "Управление остановлено.",
        })
        self.assertIsNone(link.observations.latest)
        self.assertIsNone(link.observations.previous)
        self.assertEqual(link.control_context["status"], "blocked")

    def test_control_context_preserves_all_local_player_identity_ids(self):
        link = GameLink()
        link._dispatch({"type": "match", "match_id": "m1"})
        link._accept_control_context({
            "status": "active", "source": "local_player", "role": "host",
            "team_id": 4, "match_id": "m1", "message": "local player confirmed",
            "game_local_player_id": 4, "bound_player_id": 4,
            "network_local_player_id": 4, "identity_matches": True,
        })
        self.assertEqual(link.control_context["game_local_player_id"], 4)
        self.assertEqual(link.control_context["bound_player_id"], 4)
        self.assertEqual(link.control_context["network_local_player_id"], 4)
        self.assertIs(link.control_context["identity_matches"], True)

    def test_game_thread_health_heartbeat_is_match_scoped_and_exposes_age(self):
        link = GameLink()
        link._dispatch({"type": "match", "match_id": "m1"})
        heartbeat = {
            "type": "health", "match_id": "m1", "tick": 120,
            "game_ms": 45000, "control_status": "blocked",
            "control_reason": "network_local_player_mismatch",
            "game_local_player_id": 2, "bound_player_id": 4,
            "network_local_player_id": 4, "identity_matches": False,
            "pending_commands": 0, "delegated_units": 12,
            "last_callback_error_stage": "emit_state",
            "last_callback_error": "NullPointerException: snapshot unavailable",
            "last_callback_error_at": 123456,
        }
        link._dispatch(heartbeat)
        health = link.agent_health_summary()
        self.assertTrue(health["responsive"])
        self.assertEqual(health["tick"], 120)
        self.assertEqual(health["game_local_player_id"], 2)
        self.assertEqual(health["network_local_player_id"], 4)
        self.assertIs(health["identity_matches"], False)
        self.assertEqual(health["last_callback_error_stage"], "emit_state")
        self.assertEqual(health["last_callback_error"], "NullPointerException: snapshot unavailable")
        with self.assertRaisesRegex(ValueError, "different match"):
            link._accept_health(dict(heartbeat, match_id="m2"))

    def test_new_match_discards_previous_game_thread_heartbeat(self):
        link = GameLink()
        link._accept_health({
            "type": "health", "match_id": "old", "tick": 5,
            "game_ms": 1000, "control_status": "waiting",
            "pending_commands": 0, "delegated_units": 0,
        })
        self.assertIsNotNone(link.agent_health_summary())
        link._dispatch({"type": "match", "match_id": "new"})
        self.assertIsNone(link.agent_health_summary())

    def test_dedicated_server_role_is_reported_as_server_not_host(self):
        link = GameLink()
        link._dispatch({"type": "match", "match_id": "m1"})
        link._accept_control_context({
            "status": "blocked", "source": "local_player", "role": "server",
            "team_id": None, "match_id": "m1", "reason": "server_player_not_controllable",
            "message": "Служебная серверная запись не является игроком.",
        })
        self.assertEqual(link.control_context["role"], "server")
        self.assertEqual(link.control_context["status"], "blocked")

    def test_control_context_rejects_foreign_match_and_unverified_active_binding(self):
        link = GameLink()
        link._dispatch({"type": "match", "match_id": "m1"})
        with self.assertRaisesRegex(ValueError, "different match"):
            link._accept_control_context({
                "status": "active", "source": "local_player", "role": "client",
                "team_id": 4, "match_id": "m2", "message": "bad",
            })
        with self.assertRaisesRegex(ValueError, "requires team_id and match_id"):
            link._accept_control_context({
                "status": "active", "source": "local_player", "role": "client",
                "team_id": None, "match_id": "m1", "message": "bad",
            })

    def test_snapshot_preserves_real_footprint_offsets_and_unknown(self):
        link = GameLink()
        raw = {
            "id": 8, "type": "factory", "domain": "build", "x": 5, "y": 6,
            "hp": 100, "max_hp": 100, "building": True,
            "footprint": {"w": 3, "h": 2, "ox": -1, "oy": -1},
            "actions": ["b_turret", "s_builder"],
            "action_details": [{
                "id": "b_turret", "target_type": "turret", "building": True,
                "footprint": {"w": 2, "h": 2, "ox": 0, "oy": 0},
            }],
        }
        observed = link._unit(raw)
        self.assertEqual(observed.footprint, (3, 2, -1, -1))
        self.assertEqual(observed.summary()["footprint"], raw["footprint"])
        self.assertEqual(observed.available_actions, ("b_turret", "s_builder"))
        self.assertEqual(observed.summary()["available_actions"], raw["actions"])
        self.assertEqual(observed.summary()["action_details"], raw["action_details"])
        self.assertFalse(observed.delegated)
        raw["delegated"] = True
        self.assertTrue(link._unit(raw).delegated)
        raw["delegated"] = "yes"
        with self.assertRaises(ValueError):
            link._unit(raw)
        del raw["delegated"]
        raw["footprint"] = "unknown"
        self.assertIsNone(link._unit(raw).footprint)
        raw["footprint"] = {"w": 1, "h": 1}
        with self.assertRaises(ValueError):
            link._unit(raw)

    def test_snapshot_rejects_foreign_team_units_from_own_array_and_blocks_context(self):
        link = GameLink()
        activate_local_player(link, team_id=4)
        link._accept_map(MAP)
        link._accept_snapshot(SNAPSHOT)
        self.assertIsNotNone(link.observations.latest)
        snapshot = dict(SNAPSHOT, seq=3)
        snapshot["own"] = [dict(SNAPSHOT["own"][0], team=1)]
        with self.assertRaisesRegex(ValueError, "not owned by the confirmed local player"):
            link._accept_snapshot(snapshot)
        self.assertIsNone(link.observations.latest)
        self.assertEqual(link.control_context["status"], "blocked")

    def test_snapshot_team_id_must_match_local_player_context(self):
        link = GameLink()
        activate_local_player(link, team_id=4)
        link._accept_map(MAP)
        snapshot = dict(SNAPSHOT, team={"id": 2, "funds": 100})
        with self.assertRaisesRegex(ValueError, "does not match the confirmed local player"):
            link._accept_snapshot(snapshot)
        self.assertIsNone(link.observations.latest)

    def test_snapshot_requires_current_local_player_binding(self):
        link = GameLink()
        link._accept_map(MAP)
        with self.assertRaisesRegex(ValueError, "without an active local-player binding"):
            link._accept_snapshot(SNAPSHOT)
        self.assertIsNone(link.observations.latest)

    def test_snapshot_parses_team_identity_and_allies_from_agent(self):
        link = GameLink()
        activate_local_player(link)
        link._accept_map(MAP)
        snapshot = dict(SNAPSHOT)
        snapshot["team"] = {"id": 4, "funds": 250}
        snapshot["allies"] = [{
            "id": 8, "type": "ally_tank", "team": 5, "domain": "land", "x": 1, "y": 0,
            "hp": 80, "max_hp": 100,
        }]
        snapshot["visible_enemies"] = [{
            "id": 9, "type": "enemy_tank", "team": 6, "domain": "land", "x": 2, "y": 0,
            "hp": 70, "max_hp": 100,
        }]
        link._accept_snapshot(snapshot)
        current = link.observations.latest
        self.assertEqual(current.team_id, 4)
        self.assertEqual([unit.unit_id for unit in current.own], [7])
        self.assertEqual(current.allies[0].unit_id, 8)
        self.assertEqual(current.enemies[0].unit_id, 9)
        self.assertEqual(link.observations.commander_summary()["team_id"], 4)

    def test_menu_background_is_not_accepted_as_a_playable_match(self):
        link = GameLink()
        activate_local_player(link)
        menu_map = dict(MAP, path="maps/menu_background/menu3.tmx")
        link._accept_map(menu_map)
        link._accept_snapshot(SNAPSHOT)
        self.assertTrue(link.menu_background)
        self.assertIsNone(link.observations.latest)
        link._accept_map(dict(MAP, path="maps/skirmish/test.tmx"))
        link._accept_snapshot(SNAPSHOT)
        self.assertFalse(link.menu_background)
        self.assertIsNotNone(link.observations.latest)

    def test_build_target_translation_matches_single_and_multi_builder_contracts(self):
        link = GameLink()
        multi = Command(
            "multi", "task-1", Role.BUILD, "build", 1, 20, 2,
            {"builders": [7, 8], "action": "b_turret", "target": [4, 5]},
        )
        translated = link._command_payload(multi)
        self.assertEqual(translated["target"], [4, 5])
        self.assertNotIn("x", translated)
        self.assertNotIn("y", translated)
        single = Command(
            "single", "task-1", Role.BUILD, "build", 1, 20, 2,
            {"builder": 7, "action": "b_turret", "target": [4, 5]},
        )
        translated = link._command_payload(single)
        self.assertEqual((translated["x"], translated["y"]), (4, 5))
        self.assertNotIn("target", translated)

    def test_delegate_combines_squad_and_explicit_production_facility(self):
        link = GameLink()
        command = Command(
            "delegate", "task-1", Role.BUILD, "delegate", 1, 20, 2,
            {"unit_ids": [7], "infrastructure_ids": [9]},
        )
        translated = link._command_payload(command)
        self.assertEqual(translated["unit_ids"], [7, 9])
        self.assertNotIn("infrastructure_ids", translated)

    def test_real_socket_snapshot_command_and_receipt(self):
        agent = FakeAgent()
        link = GameLink(port=agent.port)
        receipts = []
        link.on_receipt = receipts.append
        link.start()
        try:
            deadline = 20
            while link.observations.latest is None and deadline:
                link.wait_for_update(0.05)
                deadline -= 1
            current = link.observations.latest
            self.assertIsNotNone(current)
            self.assertEqual(current.own[0].domain, "build")
            self.assertIsNone(current.income)
            command = Command(
                "req-1", "task-1", Role.BUILD, "build", 1, 20, 2,
                {"builder": 7, "action": "b_extractorT1", "target": [0, 0]},
            )
            self.assertIsNone(link.send(command))
            deadline = 20
            while not receipts and deadline:
                link.wait_for_update(0.05)
                deadline -= 1
            self.assertEqual(receipts[0].stage, ReceiptStage.ACCEPTED)
            sent = agent.commands[0]
            self.assertEqual(sent["valid_until"], 20)
            self.assertEqual(sent["payload"]["x"], 0)
            self.assertEqual(sent["payload"]["builder"], 7)
            self.assertEqual(sent["match_id"], "m1")
        finally:
            link.stop()
            agent.close()

    def test_agent_multiplayer_permission_must_match_current_configuration(self):
        agent = FakeAgent()
        link = GameLink(port=agent.port, allow_multiplayer=True)
        with self.assertRaisesRegex(RuntimeError, "режим мультиплеера агента"):
            link.start()
        link.stop()
        agent.close()

    def test_old_agent_is_rejected(self):
        agent = FakeAgent(old=True)
        link = GameLink(port=agent.port)
        with self.assertRaises(RuntimeError):
            link.start()
        link.stop()
        agent.close()

    def test_game_commands_are_blocked_without_confirmed_local_player(self):
        class CaptureSocket:
            def sendall(self, payload):
                raise AssertionError("blocked command reached socket")

        for status in ("waiting", "blocked"):
            with self.subTest(status=status):
                link = GameLink()
                link._socket = CaptureSocket()
                link._closed = False
                link._match_id = "m1"
                link.control_context = {
                    "status": status, "source": "local_player", "role": "client",
                    "team_id": 4, "match_id": "m1",
                }
                command = Command(
                    "blocked", "task-1", Role.LAND, "move", 1, 20, 2,
                    {"unit_ids": [7], "target": [0, 0]},
                )
                with self.assertRaisesRegex(RuntimeError, "local-player identity is confirmed"):
                    link.send(command)

    def test_current_order_coordinates_and_build_type_survive_snapshot_parsing(self):
        link = GameLink()
        activate_local_player(link)
        link._accept_map(MAP)
        snapshot = dict(SNAPSHOT)
        own = dict(SNAPSHOT["own"][0])
        own["current_order"] = {
            "kind": "build",
            "x": 17,
            "y": 23,
            "build_type": "landFactory",
        }
        snapshot["own"] = [own]
        link._accept_snapshot(snapshot)

        unit = link.observations.latest.own[0]
        self.assertEqual(unit.action, "build")
        self.assertEqual(unit.current_order.summary(), {
            "kind": "build", "x": 17, "y": 23, "build_type": "landFactory",
        })
        self.assertEqual(link.observations.latest.own[0].summary()["current_order"], {
            "kind": "build", "x": 17, "y": 23, "build_type": "landFactory",
        })

    def test_non_positive_or_duplicate_ids_never_reach_socket(self):
        agent = FakeAgent()
        link = GameLink(port=agent.port)
        link.start()
        try:
            while link.observations.latest is None:
                link.wait_for_update(0.05)
            for ids in ([0], [1, 1], []):
                with self.subTest(ids=ids):
                    command = Command(
                        f"bad-{ids}", "task-1", Role.LAND, "move", 1, 20, 2,
                        {"unit_ids": ids, "target": [0, 0]},
                    )
                    with self.assertRaises(ValueError):
                        link.send(command)
        finally:
            link.stop()
            agent.close()


if __name__ == "__main__":
    unittest.main()
