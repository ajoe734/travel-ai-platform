import importlib.util
import os
from pathlib import Path
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location("agy2_registry_test_api", Path(__file__).parent / "bin" / "ai_status.py")
assert SPEC is not None and SPEC.loader is not None
api = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(api)


class SecondAntigravityTests(unittest.TestCase):
    def setUp(self):
        self.state = {"tasks": [], "agents": []}
        self.enterContext(mock.patch.dict(os.environ, {"AI_NAME": "Supervisor"}, clear=True))
        self.enterContext(mock.patch.object(api, "append_log"))

    def test_registry(self):
        for alias in ("agy2", "AGY2", "Antigravity2", "antigravity2"):
            with self.subTest(alias=alias):
                self.assertEqual(api.canonical_agent_name(alias), "Antigravity2")
                agent = api.ensure_agent(alias)
                self.assertIn("spec-review", agent["capability_lane"])
                self.assertIn("api-implementation", agent["capability_lane"])
                self.assertEqual(agent["target_workload"], 0)
        for alias in ("agy", "AGY", "antigravity", "Antigravity"):
            self.assertEqual(api.canonical_agent_name(alias), "Antigravity")
        self.assertNotEqual(api.get_agent(self.state, "agy")["branch"], api.get_agent(self.state, "agy2")["branch"])

    def test_distinct_roles_in_both_directions(self):
        for owner, reviewer, expected in (
            ("agy", "agy2", ("Antigravity", "Antigravity2")),
            ("agy2", "agy", ("Antigravity2", "Antigravity")),
        ):
            with self.subTest(owner=owner):
                api.command_assign(self.state, ["TASK-001", owner, reviewer, "Registry test"])
                task = api.get_task(self.state, "TASK-001")
                self.assertEqual((task["owner"], task["reviewer"]), expected)

    def test_reject_self_review_and_unregistered_roles(self):
        for owner, reviewer, error in (
            ("agy2", "Antigravity2", "Reviewer cannot equal owner"),
            ("agy", "Antigravity", "Reviewer cannot equal owner"),
            ("agy3", "agy", "Unknown agent: agy3"),
            ("agy", "agy3", "Unknown agent: agy3"),
        ):
            with self.subTest(owner=owner, reviewer=reviewer):
                with self.assertRaisesRegex(SystemExit, error):
                    api.command_assign(self.state, ["TASK-001", owner, reviewer])
                self.assertEqual(self.state["tasks"], [])
