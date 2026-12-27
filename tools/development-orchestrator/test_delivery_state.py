from __future__ import annotations

import copy
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from control_plane.domain.resource_admission import decide
from control_plane.domain.worker_lifecycle import ACTIVE_WORKER_STATUSES
from control_plane.infra.runtime_repo import prune_worker_records
from control_plane.runtime import supervisor_runtime as supervisor
from control_plane.usecases.dispatch_runtime import active_worker_agent_counts, active_worker_indexes


class DeliveryStateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        (root / "events.jsonl").write_text("")
        (root / "status.json").write_text('{"tasks": []}')
        self.config = {
            "paths": {"event_queue": str(root / "events.jsonl"), "status_file": str(root / "status.json")},
            "agents": {"claude2": {"id": "claude2", "display_name": "Claude2", "provider": "claude2"}},
            "ready_dispatcher": {"max_tasks_per_agent_by_lane": {"claude2": 1}},
            "supervisor": {"resource_guard": {"max_total_workers": 1}},
        }
        self.report = {"providers": {"claude2": {"installed": True, "auth_ready": True}}}
        self.worker = {
            "run_id": "held-run", "task_id": "HELD", "agent_id": "claude2", "provider": "claude2",
            "status": "suspended_approval", "session_id": "original-session", "queue_event_id": "held-event",
            "deferred_action": "approval-1", "request_snapshot": {"metadata": {"dispatch_role": "reviewer"}},
        }
        self.state = {
            "workers": {"held-run": self.worker},
            "queue": {"events": {"held-event": {"status": "manual_pending", "run_id": "held-run"}}},
            "failure_streaks": {
                "OLD:owner": {"task_id": "OLD", "role": "owner", "agent": "Claude2",
                              "count": 2, "awaiting_chair": True, "last_failure_kind": "terminal"},
            },
        }

    def test_task_failure_does_not_disqualify_its_lane_from_recovery(self):
        self.assertEqual(
            supervisor.choose_chair_reviewer(self.config, self.state, {"tasks": []}, self.report),
            ("claude2", "Claude2"),
        )
        # Recovery selection does not erase the failed assignment or authorize
        # redispatching it. The same task-role gate still applies.
        self.assertTrue(supervisor.task_waiting_on_chair_reassignment(
            self.state, {"id": "OLD"}, reason="owned_in_progress_dispatch", target_agent="Claude2",
        ))

    def test_actual_provider_pause_and_operator_ban_still_block_chair(self):
        for kind in ("auth", "quota", "capacity"):
            with self.subTest(kind=kind):
                self.state["provider_pauses"] = {
                    "claude2": {"lane_id": "claude2", "scope": "lane", "kind": kind, "resume_at": None},
                }
                self.assertIsNone(supervisor.choose_chair_reviewer(
                    self.config, self.state, {"tasks": []}, self.report,
                ))
        self.state["provider_pauses"] = {}
        self.config["ready_dispatcher"]["max_tasks_per_agent_by_lane"]["claude2"] = 0
        self.assertIsNone(supervisor.choose_chair_reviewer(self.config, self.state, {"tasks": []}, self.report))

    def test_suspension_releases_capacity_but_keeps_task_and_attempt(self):
        self.assertEqual(active_worker_indexes(self.state, ACTIVE_WORKER_STATUSES), (set(), {("HELD", "claude2")}))
        self.assertEqual(active_worker_agent_counts(self.state, ACTIVE_WORKER_STATUSES), {})
        admission = decide(self.config, self.state, agent_id="claude2")
        self.assertTrue(admission.allowed)
        self.assertEqual((admission.total_count, admission.lane_count), (0, 0))
        prune_worker_records(self.state)
        self.assertEqual(self.state["workers"]["held-run"], self.worker)
        # A live process waiting for an answer still consumes the slot.
        self.worker["status"] = "waiting_approval"
        self.assertFalse(decide(self.config, self.state, agent_id="claude2").allowed)

    def test_suspended_occupancy_is_pending_once(self):
        supervisor.update_supervisor_mode_metadata(self.state, focus_mode="execution", heartbeat_at="2026-10-18T00:00:00Z")
        self.assertEqual(self.state["supervisor"]["mode_occupancy"]["execution"], {"running": 0, "pending": 1, "queued": 0})

    def test_suspended_attempt_does_not_hide_deadlock_or_clear_quota(self):
        self.state["chair_review"] = {"blocked": {"reason": "approval_triage"}}
        self.state["provider_pauses"] = {
            "claude2": {"lane_id": "claude2", "scope": "lane", "kind": "quota", "resume_at": None},
        }
        original = copy.deepcopy(self.worker)
        with (mock.patch.object(supervisor, "_force_recovery_probe", return_value=self.report) as probe,
              mock.patch.object(supervisor, "write_activity_log")):
            self.assertTrue(supervisor.break_full_deadlock(self.config, self.state, {"tasks": [{"id": "NEXT", "status": "todo"}]}))
        probe.assert_called_once()
        self.assertIn("operator_attention", self.state["deadlock_recovery"])
        self.assertIn("claude2", self.state["provider_pauses"])
        self.assertEqual(self.worker, original)
        self.assertIn("held-event", self.state["queue"]["events"])

    def test_allowed_resume_waits_for_capacity_without_consuming_approval(self):
        approval = {"approval_id": "approval-1", "decision": "allow"}
        self.state["workers"]["busy-run"] = {"status": "running", "agent_id": "claude2"}
        with (mock.patch.object(supervisor, "resume_claude_worker", return_value={"pid": 5555}) as resume,
              mock.patch.object(supervisor, "write_activity_log")):
            self.assertEqual(supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            ), (True, False))
            resume.assert_not_called()
            self.assertNotIn("last_approval_id", self.worker)
            self.assertEqual(self.worker["deferred_action"], "approval-1")
            del self.state["workers"]["busy-run"]
            self.assertEqual(supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            ), (True, True))
        resume.assert_called_once_with(self.config, self.worker, self.report, approval=approval)
        self.assertEqual(self.worker["last_approval_id"], "approval-1")

    def test_pending_user_decision_is_never_expired_or_resumed_by_capacity_change(self):
        approval = {"approval_id": "approval-1", "status": "pending", "expires_at": "2020-01-01T00:00:00Z"}
        before = copy.deepcopy(self.worker)
        with mock.patch.object(supervisor, "resume_claude_worker") as resume:
            self.assertEqual(supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[approval], resolved=[], alive=False,
            ), (True, False))
        resume.assert_not_called()
        self.assertEqual(self.worker, before)
        self.assertEqual(approval["status"], "pending")

    def test_approval_does_not_override_a_provider_pause_on_resume(self):
        self.state["provider_pauses"] = {
            "claude2": {"lane_id": "claude2", "scope": "lane", "kind": "quota", "resume_at": None},
        }
        approval = {"approval_id": "approval-1", "decision": "allow"}
        with mock.patch.object(supervisor, "resume_claude_worker") as resume:
            self.assertEqual(supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            ), (True, False))
        resume.assert_not_called()
        self.assertNotIn("last_approval_id", self.worker)

    def test_committed_handoff_receipt_wins_over_cached_task_phase_on_exit(self):
        self.worker["status"] = "running"
        receipt = {"outcome": "advanced", "command": "handoff", "candidate_sha": "a" * 40}
        fresh_task = {"id": "HELD", "status": "review", "worker_outcomes": {"held-run": receipt}}
        with (mock.patch.object(supervisor, "load_status", return_value={"tasks": [fresh_task]}),
              mock.patch.object(supervisor, "task_index_from_status", return_value={"HELD": fresh_task}),
              mock.patch.object(supervisor, "finalize_queue_event_record") as finalize,
              mock.patch.object(supervisor, "finalize_terminal_worker_outcome") as fail,
              mock.patch.object(supervisor, "write_activity_log")):
            self.assertTrue(supervisor.finalize_exited_worker(
                self.config, self.state, self.worker, current_mode="execution", task_status="in_progress",
                expected_completion_statuses={"review"}, now=datetime.now(timezone.utc),
            ))
        fail.assert_not_called()
        self.assertEqual(self.worker["status"], "completed")
        finalize.assert_called_once_with(self.config, self.state, self.worker, "completed")

    def test_h1_suspended_approval_does_not_spawn_or_consume_under_disk_guard_and_resumes_once(self):
        import types

        root = Path(self.directory.name)
        self.config["paths"].update({
            "state_file": str(root / "state.json"),
            "activity_log": str(root / "ai-activity-log.jsonl"),
        })
        self.config["supervisor"]["disk_guard"] = {"enabled": True, "min_free_gb": 5.0}
        self.state["disk_guard"] = {
            "dispatch_blocked": True,
            "reason": "free 2.00GB < 5.00GB",
            "usage_percent": 96.67,
            "free_gb": 2.0,
        }
        approval = {"approval_id": "approval-1", "decision": "allow"}
        low_usage = types.SimpleNamespace(total=60 * 1024 ** 3, used=58 * 1024 ** 3, free=2 * 1024 ** 3)
        ok_usage = types.SimpleNamespace(total=60 * 1024 ** 3, used=30 * 1024 ** 3, free=30 * 1024 ** 3)
        fake_proc = mock.Mock(pid=4321)

        with (
            mock.patch("shutil.disk_usage", return_value=low_usage),
            mock.patch.object(supervisor, "command_exists", return_value="/usr/bin/claude"),
            mock.patch.object(supervisor, "apply_worker_unit_env", return_value=None),
            mock.patch.object(supervisor, "spawn_background_process", return_value=(fake_proc, None)) as spawn,
            mock.patch.object(supervisor, "background_process_pid", return_value=4321),
        ):
            # Exited suspended_approval under low disk must NOT spawn or consume approval.
            res = supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            )
            self.assertEqual(res[0], True)
            spawn.assert_not_called()
            self.assertEqual(self.worker["status"], "suspended_approval")
            self.assertNotIn("last_approval_id", self.worker)
            self.assertEqual(self.worker["deferred_action"], "approval-1")

            # Direct resume_claude_worker under low disk must also refuse to spawn with explicit deferral.
            deferred_res = supervisor.resume_claude_worker(self.config, self.worker, self.report, approval=approval)
            self.assertIsInstance(deferred_res, dict)
            self.assertTrue(deferred_res.get("deferred"), deferred_res)
            self.assertEqual(deferred_res.get("reason"), "disk_guard:blocked", deferred_res)
            spawn.assert_not_called()

            # Live waiting_approval worker under low disk is NOT interrupted.
            live_worker = dict(self.worker, run_id="live-run", status="waiting_approval", pid=9876)
            supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, live_worker, pending=[], resolved=[approval], alive=True,
            )
            spawn.assert_not_called()
            self.assertEqual(live_worker["last_approval_id"], "approval-1")
            self.assertEqual(live_worker["status"], "running")

        # Disk recovers, but task is already done -> must NOT resume.
        self.state["disk_guard"]["dispatch_blocked"] = False
        (root / "status.json").write_text('{"tasks": [{"id": "HELD", "status": "done"}]}', encoding="utf-8")
        with (
            mock.patch("shutil.disk_usage", return_value=ok_usage),
            mock.patch.object(supervisor, "command_exists", return_value="/usr/bin/claude"),
            mock.patch.object(supervisor, "apply_worker_unit_env", return_value=None),
            mock.patch.object(supervisor, "spawn_background_process", return_value=(fake_proc, None)) as spawn,
            mock.patch.object(supervisor, "background_process_pid", return_value=4321),
        ):
            supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            )
            spawn.assert_not_called()
            self.assertNotIn("last_approval_id", self.worker)

        # Task is active again and approval revoked -> must NOT resume.
        (root / "status.json").write_text('{"tasks": [{"id": "HELD", "status": "in_progress"}]}', encoding="utf-8")
        revoked = {"approval_id": "approval-1", "decision": "allow", "revoked": True}
        with (
            mock.patch("shutil.disk_usage", return_value=ok_usage),
            mock.patch.object(supervisor, "command_exists", return_value="/usr/bin/claude"),
            mock.patch.object(supervisor, "apply_worker_unit_env", return_value=None),
            mock.patch.object(supervisor, "spawn_background_process", return_value=(fake_proc, None)) as spawn,
            mock.patch.object(supervisor, "background_process_pid", return_value=4321),
        ):
            supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[revoked], alive=False,
            )
            spawn.assert_not_called()
            self.assertNotIn("last_approval_id", self.worker)

        # Disk recovered, valid approval, active task -> resumes EXACTLY ONCE across repeated ticks.
        with (
            mock.patch("shutil.disk_usage", return_value=ok_usage),
            mock.patch.object(supervisor, "command_exists", return_value="/usr/bin/claude"),
            mock.patch.object(supervisor, "apply_worker_unit_env", return_value=None),
            mock.patch.object(supervisor, "spawn_background_process", return_value=(fake_proc, None)) as spawn,
            mock.patch.object(supervisor, "background_process_pid", return_value=4321),
        ):
            res1 = supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            )
            res2 = supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            )
            self.assertEqual(res1, (True, True))
            self.assertEqual(res2[0], False)
            spawn.assert_called_once()
            self.assertEqual(self.worker["status"], "running")
            self.assertEqual(self.worker["last_approval_id"], "approval-1")

    def test_h1_transient_disk_drop_during_resume_does_not_consume_approval_or_log_failure(self):
        import json
        import types

        gib = 1024 ** 3
        total = 16 * gib
        root = Path(self.directory.name)
        activity_log = root / "ai-activity-log.jsonl"
        activity_log.write_text("", encoding="utf-8")
        self.config["paths"].update({
            "state_file": str(root / "state.json"),
            "activity_log": str(activity_log),
        })
        self.config["supervisor"]["disk_guard"] = {"enabled": True, "min_free_gb": 5.0}
        self.state["disk_guard"] = {"dispatch_blocked": False}
        approval = {"approval_id": "approval-1", "decision": "allow"}
        fake_proc = mock.Mock(pid=4321)

        seq = [
            5 * gib + 4096,  # outer check in handle_worker_approval_state -> ok
            5 * gib - 4096,  # inner launch check inside resume_claude_worker -> blocked
            5 * gib + 4096,  # recovery / accidental caller re-probe -> ok
        ]
        calls = [0]

        def fake_disk_usage(_path):
            idx = min(calls[0], len(seq) - 1)
            calls[0] += 1
            free = seq[idx]
            return types.SimpleNamespace(total=total, used=total - free, free=free)

        with (
            mock.patch("shutil.disk_usage", side_effect=fake_disk_usage),
            mock.patch.object(supervisor, "command_exists", return_value="/usr/bin/claude"),
            mock.patch.object(supervisor, "apply_worker_unit_env", return_value=None),
            mock.patch.object(supervisor, "spawn_background_process", return_value=(fake_proc, None)) as spawn,
            mock.patch.object(supervisor, "background_process_pid", return_value=4321),
        ):
            r1 = supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            )
            r2 = supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            )

        self.assertEqual(r1, (True, True))
        self.assertEqual(r2[0], True)
        spawn.assert_not_called()
        self.assertNotIn("last_approval_id", self.worker)
        self.assertEqual(self.worker["status"], "suspended_approval")
        self.assertTrue(self.state["disk_guard"]["dispatch_blocked"])
        events = [json.loads(line) for line in activity_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        types_seen = [e.get("type") for e in events]
        self.assertNotIn("worker_resumed", types_seen, events)
        self.assertNotIn("worker_failed", types_seen, events)

        # Once maintain_disk_guard clears the block on sustained recovery, resume spawns exactly once.
        ok_usage = types.SimpleNamespace(total=total, used=total - (5 * gib + 4096), free=5 * gib + 4096)
        self.state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
        with (
            mock.patch("shutil.disk_usage", return_value=ok_usage),
            mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
            mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
            mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
            mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
            mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
            mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
            mock.patch.object(supervisor, "command_exists", return_value="/usr/bin/claude"),
            mock.patch.object(supervisor, "apply_worker_unit_env", return_value=None),
            mock.patch.object(supervisor, "spawn_background_process", return_value=(fake_proc, None)) as spawn,
            mock.patch.object(supervisor, "background_process_pid", return_value=4321),
        ):
            supervisor.maintain_disk_guard(self.config, self.state)
            self.assertFalse(self.state["disk_guard"]["dispatch_blocked"])
            res_ok = supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            )
            res_dup = supervisor.handle_worker_approval_state(
                self.config, self.state, self.report, self.worker, pending=[], resolved=[approval], alive=False,
            )
        self.assertEqual(res_ok, (True, True))
        self.assertEqual(res_dup[0], False)
        spawn.assert_called_once()
        self.assertEqual(self.worker["status"], "running")
        self.assertEqual(self.worker["last_approval_id"], "approval-1")


if __name__ == "__main__":
    unittest.main()
