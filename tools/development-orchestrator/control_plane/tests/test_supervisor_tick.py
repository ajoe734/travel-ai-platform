from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from control_plane.infra import agent_directory
from control_plane.infra.queue_repo import enqueue_event
from control_plane.infra.runtime_repo import (
    load_runtime_state,
    save_runtime_state,
    update_runtime_state,
)
from control_plane.runtime import supervisor_runtime as supervisor
from orchestrator_test_support import DiskUsageIsolation, ResourceGuardInputIsolation
from control_plane.usecases import supervisor_tick
from control_plane.usecases.supervisor_tick import (
    SupervisorTickOptions,
    SupervisorTickPorts,
    SupervisorTickRunner,
    TickPhase,
    build_tick_plan,
)

TOOL_DIR = Path(__file__).resolve().parents[2]
ENTRYPOINT = TOOL_DIR / "control_plane" / "runtime" / "supervisor_runtime.py"
CONFIG_EXAMPLE = TOOL_DIR / "config" / "config.example.json"


def recording_ports(calls: list[str], *, focus_mode: str) -> SupervisorTickPorts:
    state: dict[str, Any] = {
        "supervisor": {},
        "workers": {},
        "queue": {"events": {}},
    }

    def record(name: str, result: Any = False):
        def callback(*_args: Any, **_kwargs: Any) -> Any:
            calls.append(name)
            return result

        return callback

    return SupervisorTickPorts(
        utc_now=record("utc_now", "2026-07-18T00:00:00Z"),
        current_pid=record("current_pid", 42),
        notify=record("notify", None),
        load_runtime_state=record("load_runtime_state", state),
        save_runtime_state=record("save_runtime_state", None),
        refresh_control_plane_summary=record("refresh_summary", None),
        load_status=record("load_status", {"execution_mode": focus_mode}),
        load_provider_report=record("load_provider_report", {}),
        safe_load_approval_state=record("load_approvals", {"pending": []}),
        ensure_candidate_lifecycle_migration=record("migrate_candidate", False),
        write_supervisor_pid=record("write_pid", None),
        write_activity_log=record("activity_log", None),
        console_log=record("console_log", None),
        desired_focus_mode=record("desired_focus_mode", focus_mode),
        update_mode_metadata=record("update_mode", None),
        reap_finished_children=record("reap_children", 0),
        maintain_disk_guard=record("disk_guard", False),
        expire_provider_pauses=record("expire_pauses", []),
        prune_stale_approvals=record("prune_approvals", []),
        run_scan=record("scan", False),
        poll_workers=record("poll_workers", False),
        cleanup_inactive_worker_worktrees=record("cleanup_worktrees", False),
        reconcile_queue_records=record("reconcile_queue", False),
        prune_event_queue=record("prune_queue", False),
        prune_completed_dispatch_pauses=record("prune_dispatch_pauses", False),
        prune_unmatched_provider_pauses=record("prune_provider_pauses", False),
        prune_failure_streaks=record("prune_failure_streaks", False),
        refresh_chair_review_state=record("refresh_chair", False),
        ensure_planning_baton_dispatch=record("planning_baton", False),
        queue_chair_review=record("queue_chair", False),
        break_full_deadlock=record("break_deadlock", False),
        dispatch_ready_tasks=record("dispatch_ready", False),
        process_queue=record("process_queue", False),
        sync_github_bus=record("github_sync", False),
        trim_worker_history=record("trim_workers", None),
        trim_seen_events=record("trim_events", None),
        log_runtime_summary=record("runtime_summary", None),
    )


class SupervisorTickPlanTests(unittest.TestCase):
    def test_planning_mode_has_no_execution_phase(self) -> None:
        plan = build_tick_plan("planning")

        self.assertEqual(
            plan.phases,
            (
                TickPhase.RECONCILE,
                TickPhase.PLANNING,
                TickPhase.DELIVERY,
                TickPhase.FINALIZE,
            ),
        )

    def test_unknown_mode_fails_closed_to_execution_plan(self) -> None:
        plan = build_tick_plan("unexpected")

        self.assertEqual(plan.focus_mode, "execution")
        self.assertIn(TickPhase.EXECUTION, plan.phases)


class SupervisorTickRunnerTests(unittest.TestCase):
    def test_scan_expires_pauses_once_on_the_final_snapshot(self) -> None:
        calls: list[str] = []
        runner = SupervisorTickRunner(recording_ports(calls, focus_mode="execution"))
        runner.run({"supervisor": {}, "watcher": {}}, SupervisorTickOptions(watch=True))
        self.assertEqual(calls.count("load_provider_report"), 1)
        self.assertEqual(calls.count("reconcile_queue"), 2)
        self.assertEqual(calls.count("expire_pauses"), 1)
        saves = [i for i, name in enumerate(calls) if name == "save_runtime_state"]
        self.assertLess(calls.index("scan"), saves[0])
        self.assertLess(calls.index("poll_workers"), saves[0])
        self.assertLess(saves[0], calls.index("load_provider_report"))
        self.assertLess(saves[0], calls.index("expire_pauses"))
        self.assertLess(calls.index("expire_pauses"), calls.index("dispatch_ready"))

    def test_planning_tick_excludes_execution_policies(self) -> None:
        calls: list[str] = []
        runner = SupervisorTickRunner(recording_ports(calls, focus_mode="planning"))

        result = runner.run(
            {"supervisor": {}, "watcher": {}},
            SupervisorTickOptions(watch=False, manage_pid_file=False),
        )

        self.assertEqual(result.focus_mode, "planning")
        self.assertIn("planning_baton", calls)
        self.assertNotIn("queue_chair", calls)
        self.assertNotIn("dispatch_ready", calls)
        self.assertLess(calls.index("save_runtime_state"), calls.index("refresh_summary"))
        self.assertLess(calls.index("refresh_summary"), calls.index("runtime_summary"))

    def test_execution_tick_orders_reconcile_policy_delivery_finalize(self) -> None:
        calls: list[str] = []
        runner = SupervisorTickRunner(recording_ports(calls, focus_mode="execution"))

        result = runner.run(
            {"supervisor": {}, "watcher": {}, "github_bus": {"enabled": True}},
            SupervisorTickOptions(watch=False, manage_pid_file=False),
        )

        self.assertEqual(result.focus_mode, "execution")
        # Stages are persisted before worktree upkeep, before GitHub, and at the end.
        self.assertEqual(calls.count("save_runtime_state"), 3)
        self.assertEqual(calls.count("poll_workers"), 2)
        saves = [i for i, name in enumerate(calls) if name == "save_runtime_state"]
        self.assertLess(calls.index("poll_workers"), saves[0])
        self.assertLess(saves[0], calls.index("load_provider_report"))
        self.assertLess(saves[0], calls.index("disk_guard"))
        self.assertLess(calls.index("process_queue"), saves[1])
        self.assertLess(saves[1], calls.index("github_sync"))
        self.assertLess(calls.index("github_sync"), saves[2])
        self.assertLess(saves[2], calls.index("refresh_summary"))
        ordered = [
            "migrate_candidate",
            "poll_workers",
            "load_provider_report",
            "expire_pauses",
            "disk_guard",
            "cleanup_worktrees",
            "refresh_chair",
            "queue_chair",
            "dispatch_ready",
            "process_queue",
            "github_sync",
            "refresh_summary",
        ]
        positions = [calls.index(name) for name in ordered]
        self.assertEqual(positions, sorted(positions))


def write_config(root: Path) -> tuple[dict[str, Any], Path]:
    """Example config on temporary paths, unable to probe or launch a provider."""
    config = json.loads(CONFIG_EXAMPLE.read_text(encoding="utf-8"))
    for key, value in config["paths"].items():
        target = root / value if value.startswith(".orchestrator") else root / Path(value).name
        target.parent.mkdir(parents=True, exist_ok=True)
        config["paths"][key] = str(target)
    config["supervisor"].update(
        poll_interval_seconds=0.2, provider_capabilities_refresh_interval_seconds=0
    )
    config["supervisor"]["disk_guard"]["enabled"] = False
    config["ready_dispatcher"]["enabled"] = False
    config["github_bus"]["enabled"] = True
    config["chair_review"]["enabled"] = False
    config_path = root / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    Path(config["paths"]["approval_queue"]).write_text(
        '{"pending": [], "history": []}\n', encoding="utf-8"
    )
    return config, config_path


def worker_record(run_id: str, task_id: str, pid: int) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "task_id": task_id,
        "agent_id": "claude",
        "provider": "claude",
        "status": "running",
        "pid": pid,
        "last_event_at": supervisor.utc_now(),
        "request_snapshot": {"reason": "owned_in_progress_dispatch", "metadata": {}},
    }


def held_event() -> dict[str, Any]:
    return {
        "event_id": "evt-held",
        "created_at": supervisor.utc_now(),
        "task_id": "T-HELD",
        # A lane of its own: "alive" already fills Claude's only slot.
        "target_agent": "claude2",
        "target_display_name": "Claude2",
        "provider": "claude2",
        "reason": "owned_in_progress_dispatch",
        "message": "continue",
        "context_files": [],
        "target_files": [],
        "metadata": {
            "mode": "execution",
            "task": {"id": "T-HELD", "title": "t", "status": "in_progress",
                     "owner": "Claude2", "reviewer": "Codex"},
        },
    }


class PersistedTickProgressTests(DiskUsageIsolation, ResourceGuardInputIsolation, unittest.TestCase):
    """What another process can read from state.json while a tick is still inside
    a slow call. Runs the shipped run_once and state repository; only the clock
    and the calls named in each test are replaced."""

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config, _ = write_config(Path(tmp.name))
        self.state_path = Path(self.config["paths"]["state_file"])
        self.now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        existing_age_patch = getattr(self, "_provider_report_age_patch", None)
        if existing_age_patch is not None:
            existing_age_patch.stop()
            self._provider_report_age_patch = None
        real_provider_report_age = agent_directory.provider_report_age_seconds
        age_patch = mock.patch.object(
            supervisor,
            "provider_report_age_seconds",
            side_effect=lambda path, report, *, now=None: real_provider_report_age(
                path, report, now=self.now if now is None else now
            ),
        )
        age_patch.start()
        self._provider_report_age_patch = age_patch
        if not getattr(self, "_provider_report_age_cleanup_registered", False):
            self._provider_report_age_cleanup_registered = True
            self.addCleanup(self._stop_provider_report_age_patch)
        self.alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(self.alive.wait)
        self.addCleanup(self.alive.kill)
        exited = subprocess.Popen([sys.executable, "-c", ""])
        exited.wait()
        Path(self.config["paths"]["status_file"]).write_text(
            json.dumps(
                {
                    "execution_mode": "supervisor_managed_execution",
                    "tasks": [
                        {"id": "T-EXITED", "title": "t", "status": "review",
                         "owner": "Claude", "reviewer": "Codex"},
                        {"id": "T-ALIVE", "title": "t", "status": "in_progress",
                         "owner": "Claude", "reviewer": "Codex"},
                        {"id": "T-HELD", "title": "t", "status": "in_progress",
                         "owner": "Claude2", "reviewer": "Codex"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        save_runtime_state(
            self.config,
            {
                "supervisor": {"pid": 1, "last_heartbeat_at": "2026-12-31T00:00:00Z"},
                "workers": {
                    "exited": worker_record("exited", "T-EXITED", exited.pid),
                    "alive": worker_record("alive", "T-ALIVE", self.alive.pid),
                },
            },
        )

    def _stop_provider_report_age_patch(self) -> None:
        age_patch = getattr(self, "_provider_report_age_patch", None)
        self._provider_report_age_patch = None
        self._provider_report_age_cleanup_registered = False
        if age_patch is not None:
            age_patch.stop()

    def clock(self) -> str:
        return self.now.isoformat().replace("+00:00", "Z")

    def advance(self, seconds: int) -> str:
        self.now += timedelta(seconds=seconds)
        return self.clock()

    def on_disk(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def run_once(self, *, watch: bool = True, **slow_calls: Any) -> bool:
        ports = replace(
            supervisor.supervisor_tick_ports(), utc_now=self.clock, notify=lambda _m: None,
            **{"sync_github_bus": lambda *_: False, **slow_calls},
        )
        with mock.patch.object(supervisor, "supervisor_tick_ports", return_value=ports):
            return supervisor.run_once(self.config, watch=watch, quiet=True)

    def external_pause(self) -> None:
        """Another process parks a lane and a task while the tick is blocked."""
        state = load_runtime_state(self.config)
        state["provider_pauses"]["codex"] = {
            "kind": "auth", "scope": "lane", "lane_id": "codex", "reason": "maintenance",
        }
        state["dispatch_pauses"].append(
            {"task_id": "T-HELD", "provider": "claude", "failure_kind": "auth"}
        )
        save_runtime_state(self.config, state)

    def test_state_is_current_while_each_slow_call_is_still_blocked(self) -> None:
        for port, completed, active in (
            ("maintain_disk_guard", "reconcile", "dispatch"),
            ("cleanup_inactive_worker_worktrees", "reconcile", "dispatch"),
            ("process_queue", "reconcile", "dispatch"),
            ("sync_github_bus", "dispatch", "github_sync"),
        ):
            for watch in (True, False):
                with self.subTest(blocked=port, watch=watch):
                    self.setUp()
                    entered, release = threading.Event(), threading.Event()
                    errors: list[BaseException] = []

                    def blocked(*_args: Any) -> bool:
                        entered.set()
                        release.wait(30)
                        return False

                    def tick() -> None:
                        try:
                            self.run_once(watch=watch, **{port: blocked})
                        except BaseException as exc:  # noqa: BLE001
                            errors.append(exc)

                    started_at = self.clock()
                    thread = threading.Thread(target=tick)
                    thread.start()
                    try:
                        self.assertTrue(entered.wait(30), errors)
                        state = self.on_disk()
                        ended_at = self.advance(600)
                    finally:
                        release.set()
                        thread.join(30)
                    self.assertEqual(errors, [])

                    self.assertEqual(state["supervisor"]["last_heartbeat_at"], started_at)
                    self.assertEqual(state["supervisor"]["pid"], os.getpid())
                    self.assertEqual(state["workers"]["exited"]["status"], "completed")
                    self.assertEqual(state["workers"]["alive"]["status"], "running")
                    self.assertEqual(
                        state["supervisor"]["tick"],
                        {
                            "started_at": started_at,
                            "active_stage": active,
                            "completed_stage": completed,
                            "completed_stage_at": started_at,
                        },
                    )

                    finished = self.on_disk()["supervisor"]
                    self.assertEqual(finished["last_heartbeat_at"], ended_at)
                    self.assertEqual(
                        finished["tick"],
                        {
                            "started_at": started_at,
                            "active_stage": None,
                            "completed_stage": "finalize",
                            "completed_stage_at": ended_at,
                            "completed_at": ended_at,
                            "github_sync": {
                                "status": "succeeded",
                                "at": ended_at,
                                "changed": False,
                            },
                            "last_github_sync_at": ended_at,
                        },
                    )

    def test_failed_slow_call_records_stage_time_and_last_finished_scan(self) -> None:
        self.run_once()
        first_scan = self.clock()
        for port, stage, completed in (
            ("cleanup_inactive_worker_worktrees", "dispatch", "reconcile"),
            ("sync_github_bus", "github_sync", "dispatch"),
        ):
            with self.subTest(failed=port):
                reached_at = self.advance(60)

                def fail(*_args: Any) -> bool:
                    self.external_pause()
                    self.advance(30)
                    raise RuntimeError("boom")

                with self.assertRaisesRegex(RuntimeError, "boom"):
                    self.run_once(**{port: fail})
                state = self.on_disk()
                self.assertEqual(
                    state["supervisor"]["tick"],
                    {
                        "started_at": reached_at,
                        "active_stage": None,
                        "completed_stage": completed,
                        "completed_stage_at": reached_at,
                        "completed_at": first_scan,
                        "github_sync": {
                            "status": "succeeded",
                            "at": first_scan,
                            "changed": False,
                        },
                        "last_github_sync_at": first_scan,
                        "last_failure": {
                            "stage": stage,
                            "failed_at": self.clock(),
                            "error": "RuntimeError: boom",
                        },
                    },
                )
                self.assertEqual(state["workers"]["alive"]["status"], "running")
                self.assertIn("codex", state["provider_pauses"])

    def endings(self) -> tuple[tuple[str, BaseException | None], ...]:
        return (
            ("returned", None),
            ("failed", RuntimeError("boom")),
            ("stopped", supervisor.SupervisorShutdown(signal.SIGTERM)),
        )

    def run_to(self, ending: BaseException | None, **options: Any) -> None:
        if ending is None:
            self.run_once(**options)
        else:
            with self.assertRaises(type(ending)):
                self.run_once(**options)

    def test_external_pause_changes_survive_every_slow_call(self) -> None:
        for port in (
            "load_provider_report",
            "cleanup_inactive_worker_worktrees",
            "process_queue",
            "sync_github_bus",
        ):
            for name, ending in self.endings():
                with self.subTest(during=port, ending=name):
                    self.setUp()
                    held = load_runtime_state(self.config)
                    held["provider_pauses"]["gemini"] = {
                        "kind": "auth", "scope": "lane", "lane_id": "gemini",
                    }
                    held["dispatch_pauses"].append(
                        {"task_id": "T-ALIVE", "provider": "gemini", "failure_kind": "auth"}
                    )
                    save_runtime_state(self.config, held)

                    def slow(_config: Any, *args: Any) -> Any:
                        if args:
                            # What this tick decided must survive next to the edits.
                            args[0]["provider_pauses"]["claude2"] = {
                                "kind": "auth", "scope": "lane", "lane_id": "claude2",
                            }
                        self.external_pause()
                        cleared = load_runtime_state(self.config)
                        cleared["provider_pauses"].pop("gemini")
                        cleared["dispatch_pauses"] = [
                            item for item in cleared["dispatch_pauses"]
                            if item["provider"] != "gemini"
                        ]
                        save_runtime_state(self.config, cleared)
                        if ending is not None:
                            raise ending
                        return False if args else {}

                    self.run_to(ending, **{port: slow})
                    state = self.on_disk()
                    ours = set() if port == "load_provider_report" else {"claude2"}
                    self.assertEqual(set(state["provider_pauses"]), {"codex"} | ours)
                    self.assertEqual(
                        [item["task_id"] for item in state["dispatch_pauses"]], ["T-HELD"]
                    )
                    self.assertEqual(state["workers"]["alive"]["pid"], self.alive.pid)

    def test_operator_hold_beats_a_pause_this_tick_derived_for_the_same_lane(self) -> None:
        def launch(_config: Any, state: dict[str, Any], _report: Any) -> bool:
            state["provider_pauses"]["codex"] = {
                "kind": "quota", "scope": "lane", "lane_id": "codex", "resume_at": 1,
            }
            self.external_pause()
            return True

        self.run_once(process_queue=launch)
        self.assertEqual(self.on_disk()["provider_pauses"]["codex"]["reason"], "maintenance")

    def test_pause_written_while_a_real_launch_builds_its_workspace(self) -> None:
        enqueue_event(self.config, held_event())

        def workspace(*_args: Any) -> Any:
            self.external_pause()
            raise RuntimeError("boom")

        with mock.patch.object(supervisor, "ensure_execution_workspace", side_effect=workspace):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                self.run_once()
        state = self.on_disk()
        self.assertIn("codex", state["provider_pauses"])
        self.assertEqual(
            [item["task_id"] for item in state["dispatch_pauses"]], ["T-HELD"]
        )

    def test_lease_added_by_another_process_survives_without_reviving_reaped_ones(self) -> None:
        for watch in (True, False):
            for port in ("cleanup_inactive_worker_worktrees", "sync_github_bus"):
                for name, ending in self.endings():
                    with self.subTest(watch=watch, during=port, ending=name):
                        self.setUp()
                        stale = load_runtime_state(self.config)

                        def slow(*_args: Any) -> bool:
                            # Loaded before this tick reaped "exited" (and before watch init).
                            stale["workers"]["other"] = worker_record(
                                "other", "T-HELD", self.alive.pid
                            )
                            stale["provider_pauses"]["codex"] = {
                                "kind": "auth",
                                "scope": "lane",
                                "lane_id": "codex",
                                "reason": "maintenance",
                            }
                            save_runtime_state(self.config, stale)
                            if ending is not None:
                                raise ending
                            return False

                        self.run_to(ending, watch=watch, **{port: slow})
                        state = self.on_disk()
                        workers = state["workers"]
                        self.assertEqual(workers["other"]["status"], "running")
                        self.assertEqual(workers["alive"]["status"], "running")
                        self.assertEqual(workers["exited"]["status"], "completed")
                        self.assertIn("codex", state["provider_pauses"])
                        if watch:
                            self.assertTrue(state.get("initialized_at"))

    def test_new_lease_is_visible_during_sync_and_after_interrupted_launch(self) -> None:
        def launch(_config: Any, state: dict[str, Any], _report: Any) -> bool:
            state["workers"]["new"] = worker_record("new", "T-ALIVE", self.alive.pid)
            return True

        seen: list[dict[str, Any]] = []
        self.run_once(
            process_queue=launch,
            sync_github_bus=lambda *_: bool(seen.append(self.on_disk())),
        )
        self.assertEqual(seen[0]["workers"]["new"]["pid"], self.alive.pid)

        self.setUp()

        def launch_then_stop(*args: Any) -> bool:
            launch(*args)
            raise supervisor.SupervisorShutdown(signal.SIGTERM)

        with self.assertRaises(supervisor.SupervisorShutdown):
            self.run_once(process_queue=launch_then_stop)
        state = self.on_disk()
        self.assertEqual(state["workers"]["new"]["pid"], self.alive.pid)
        self.assertEqual(state["supervisor"]["tick"]["last_failure"]["stage"], "dispatch")

    def launch_and_pause(self, _config: Any, state: dict[str, Any], _report: Any) -> bool:
        state["workers"]["new"] = worker_record("new", "T-HELD", self.alive.pid)
        state["provider_pauses"]["claude"] = {"kind": "auth", "lane_id": "claude"}
        return True

    def test_one_failed_write_is_retried_before_the_next_slow_call(self) -> None:
        for broken in ("save_runtime_state", "load_runtime_state"):
            # The first load starts the tick; there is nothing to protect yet.
            for failing in (1, 2, 3) if broken == "save_runtime_state" else (2, 3, 4, 5, 6):
                with self.subTest(broken=broken, failing=failing):
                    self.setUp()
                    real = getattr(supervisor.supervisor_tick_ports(), broken)
                    calls = 0
                    seen: dict[str, dict[str, Any]] = {}

                    def flaky(*args: Any) -> Any:
                        nonlocal calls
                        calls += 1
                        if calls == failing:
                            raise OSError("unavailable")
                        return real(*args)

                    def slow(port: str) -> Any:
                        def call(*_args: Any) -> bool:
                            seen[port] = self.on_disk()
                            self.external_pause()
                            return False

                        return call

                    self.run_once(
                        process_queue=self.launch_and_pause,
                        cleanup_inactive_worker_worktrees=slow("cleanup"),
                        sync_github_bus=slow("github"),
                        **{broken: flaky},
                    )
                    self.assertEqual(
                        seen["cleanup"]["workers"]["exited"]["status"], "completed"
                    )
                    self.assertEqual(seen["github"]["workers"]["new"]["pid"], self.alive.pid)
                    state = self.on_disk()
                    self.assertEqual(set(state["provider_pauses"]), {"claude", "codex"})
                    self.assertEqual(state["supervisor"]["tick"]["completed_stage"], "finalize")
                    self.assertIsNone(state["supervisor"]["tick"]["active_stage"])

    def test_unwritable_state_stops_before_slow_work_and_keeps_the_lease(self) -> None:
        for writes, stage, blocked in (
            (0, "reconcile", "cleanup_inactive_worker_worktrees"),
            (1, "dispatch", "sync_github_bus"),
            (2, "github_sync", "refresh_control_plane_summary"),
        ):
            with self.subTest(stage=stage):
                self.setUp()
                self.addCleanup(supervisor_tick._UNSAVED.clear)
                real = supervisor.supervisor_tick_ports().save_runtime_state
                saves = 0

                def full(*args: Any) -> None:
                    nonlocal saves
                    saves += 1
                    if saves > writes:
                        raise OSError(28, "No space left on device")
                    real(*args)

                entered: list[str] = []
                reclaimed: list[str] = []

                def record(port: str) -> Any:
                    return lambda *_args: bool(entered.append(port))

                self.run_once(
                    save_runtime_state=full,
                    process_queue=self.launch_and_pause,
                    maintain_disk_guard=lambda *_: bool(reclaimed.append("disk")),
                    **{blocked: record(blocked)},
                )
                failed_at = self.clock()
                self.assertEqual(entered, [])
                self.assertTrue(reclaimed)

                # The disk has room again and an operator edited pauses meanwhile.
                self.external_pause()
                self.advance(60)
                self.run_once(process_queue=lambda *_: False)
                state = self.on_disk()
                self.assertEqual(state["workers"]["alive"]["status"], "running")
                self.assertIn("codex", state["provider_pauses"])
                if writes:
                    self.assertEqual(state["workers"]["new"]["pid"], self.alive.pid)
                    self.assertIn("claude", state["provider_pauses"])
                failure = state["supervisor"]["tick"]["last_failure"]
                self.assertEqual((failure["stage"], failure["failed_at"]), (stage, failed_at))
                self.assertIn("No space left", failure["error"])
                self.assertEqual(supervisor_tick._UNSAVED, {})

    def test_failure_before_the_first_commit_belongs_to_the_new_tick(self) -> None:
        self.run_once()
        finished_at = self.clock()
        started_at = self.advance(60)

        def unreadable(_config: Any) -> dict[str, Any]:
            raise RuntimeError("board unavailable")

        with self.assertRaisesRegex(RuntimeError, "board unavailable"):
            self.run_once(load_status=unreadable)
        tick = self.on_disk()["supervisor"]["tick"]
        self.assertEqual(tick["started_at"], started_at)
        self.assertEqual(tick["completed_at"], finished_at)
        self.assertEqual(tick["last_failure"]["stage"], "reconcile")
        self.assertEqual(tick["last_failure"]["failed_at"], started_at)

    def test_reaps_exited_worker_before_retry_builds_workspace(self) -> None:
        for watch in (True, False):
            with self.subTest(watch=watch):
                self.setUp()
                event = held_event()
                enqueue_event(self.config, event)
                state = load_runtime_state(self.config)
                due = worker_record("due-retry", "T-HELD", self.alive.pid)
                due.update(
                    {
                        "agent_id": "claude2",
                        "provider": "claude2",
                        "status": "retry_backoff",
                        "queue_event_id": event["event_id"],
                        "next_retry_at": "2020-01-01T00:00:00Z",
                        "request_snapshot": {},
                    }
                )
                state["workers"]["due-retry"] = due
                save_runtime_state(self.config, state)
                started_at = self.advance(60)
                seen: list[dict[str, Any]] = []
                order: list[str] = []
                real_retry = supervisor.retry_due_workers
                real_disk_guard = supervisor.maintain_disk_guard

                def tracked_disk_guard(*args: Any, **kwargs: Any) -> bool:
                    order.append("disk_guard")
                    return real_disk_guard(*args, **kwargs)

                def tracked_retry(*args: Any, **kwargs: Any) -> bool:
                    order.append("retry_due_workers")
                    return real_retry(*args, **kwargs)

                def blocked_workspace(*_args: Any) -> Any:
                    seen.append(self.on_disk())
                    raise RuntimeError("workspace-probe")

                with (
                    mock.patch.object(supervisor, "maintain_disk_guard", side_effect=tracked_disk_guard),
                    mock.patch.object(supervisor, "retry_due_workers", side_effect=tracked_retry),
                    mock.patch.object(supervisor, "ensure_execution_workspace", side_effect=blocked_workspace),
                ):
                    with self.assertRaisesRegex(RuntimeError, "workspace-probe"):
                        self.run_once(watch=watch)

                self.assertTrue(seen, "retry did not reach ensure_execution_workspace")
                self.assertEqual(seen[0]["supervisor"]["last_heartbeat_at"], started_at)
                self.assertEqual(seen[0]["workers"]["exited"]["status"], "completed")
                self.assertEqual(seen[0]["supervisor"]["tick"]["completed_stage"], "reconcile")
                self.assertEqual(seen[0]["supervisor"]["tick"]["active_stage"], "dispatch")
                self.assertEqual(order.count("retry_due_workers"), 1)
                self.assertLess(order.index("disk_guard"), order.index("retry_due_workers"))

    def test_reaps_exited_worker_before_stale_provider_probe(self) -> None:
        import provider_permissions

        for watch in (True, False):
            with self.subTest(watch=watch):
                self.setUp()
                self.config["supervisor"]["provider_capabilities_refresh_interval_seconds"] = 60
                caps_path = Path(self.config["paths"]["provider_capabilities"])
                caps_path.write_text(
                    json.dumps({"generated_at": "2020-01-01T00:00:00Z", "providers": {}}),
                    encoding="utf-8",
                )
                started_at = self.advance(60)
                seen: list[dict[str, Any]] = []

                def blocked_probe(*_args: Any, **_kwargs: Any) -> Any:
                    seen.append(self.on_disk())
                    return subprocess.CompletedProcess([], 1, "", "unavailable")

                real_load_report = supervisor.load_provider_report
                with mock.patch.object(provider_permissions, "run_command", side_effect=blocked_probe):
                    self.run_once(watch=watch, load_provider_report=real_load_report)

                self.assertTrue(seen, "stale provider report did not trigger probe")
                self.assertEqual(seen[0]["supervisor"]["last_heartbeat_at"], started_at)
                self.assertEqual(seen[0]["workers"]["exited"]["status"], "completed")
                self.assertEqual(seen[0]["supervisor"]["tick"]["completed_stage"], "reconcile")
                self.assertEqual(seen[0]["supervisor"]["tick"]["active_stage"], "dispatch")

    def test_mark_supervisor_stopped_preserves_pauses_written_during_termination(self) -> None:
        def terminate_with_external_edit(_pids: list[int]) -> dict[int, bool]:
            self.external_pause()
            return {}

        with mock.patch.object(
            supervisor, "terminate_worker_pids", side_effect=terminate_with_external_edit
        ):
            changed = supervisor.mark_supervisor_stopped(
                self.config, reason="signal:SIGTERM", signum=signal.SIGTERM, terminate_workers=True
            )
        self.assertTrue(changed)
        state = self.on_disk()
        self.assertEqual(state["supervisor"]["lifecycle"], "stopped")
        self.assertIn("codex", state["provider_pauses"])
        self.assertEqual([p["task_id"] for p in state["dispatch_pauses"]], ["T-HELD"])

    def test_real_provider_pause_cli_clear_survives_slow_tick(self) -> None:
        config_path = Path(self.config["paths"]["state_file"]).parent / "cli-config.json"
        config_path.write_text(json.dumps(self.config), encoding="utf-8")
        caps_path = Path(self.config["paths"]["provider_capabilities"])
        caps_path.write_text(
            json.dumps(
                {
                    "generated_at": self.clock(),
                    "providers": {
                        "gemini": {"auth_ready": True, "installed": True, "identity": {"fingerprint": "fp-g"}}
                    },
                }
            ),
            encoding="utf-8",
        )
        state = load_runtime_state(self.config)
        state["provider_pauses"]["gemini"] = {
            "schema": 3, "scope": "lane", "lane_id": "gemini", "kind": "auth",
        }
        save_runtime_state(self.config, state)
        cli_script = TOOL_DIR / "bin" / "provider-pause.py"

        def clear_via_cli(*_args: Any) -> bool:
            result = subprocess.run(
                [sys.executable, str(cli_script), "--config", str(config_path), "clear", "gemini"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            return False

        self.run_once(sync_github_bus=clear_via_cli)
        self.assertNotIn("gemini", self.on_disk()["provider_pauses"])

    def test_trim_worker_history_keeps_active_lease_under_small_cap_and_cooldowns(self) -> None:
        for max_entries, cooldown_count in ((1, 0), (200, 199)):
            with self.subTest(max_entries=max_entries, cooldown_count=cooldown_count):
                self.setUp()
                self.config["supervisor"]["max_worker_history"] = max_entries
                # Synchronize record timestamps with the actual UTC clock read by
                # poll_workers (300s stall check) and trim_worker_history (cooldown).
                judge_now = datetime.now(timezone.utc).replace(microsecond=0)
                alive_event_at = (judge_now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
                recent_event_at = judge_now.isoformat().replace("+00:00", "Z")
                cooldown_until = (judge_now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
                state = load_runtime_state(self.config)
                state["workers"]["alive"]["last_event_at"] = alive_event_at
                state["workers"]["done-new"] = {
                    "run_id": "done-new",
                    "task_id": "T-EXITED",
                    "agent_id": "claude",
                    "provider": "claude",
                    "status": "completed",
                    "last_event_at": recent_event_at,
                }
                for i in range(cooldown_count):
                    state["workers"][f"cool-{i}"] = {
                        "run_id": f"cool-{i}",
                        "task_id": "T-HELD",
                        "agent_id": "claude2",
                        "provider": "claude2",
                        "status": "completed",
                        "terminal_outcome": "progress",
                        "redispatch_after": cooldown_until,
                        "last_event_at": recent_event_at,
                    }
                save_runtime_state(self.config, state)
                seen: list[dict[str, Any]] = []
                self.run_once(
                    sync_github_bus=lambda *_: bool(seen.append(self.on_disk()))
                )
                self.assertIn("alive", seen[0]["workers"])
                self.assertEqual(
                    seen[0]["supervisor"]["mode_occupancy"]["execution"]["running"], 1
                )

    def test_github_sync_timeout_backoff_and_recovery_are_distinct(self) -> None:
        import github_bus

        self.config["github_bus"].update(
            {
                "enabled": True,
                "repo": "example/repo",
                "poll_interval_seconds": 30,
                "offline_backoff_seconds": 300,
            }
        )
        Path(self.config["paths"]["github_bus_state"]).write_text(
            json.dumps(
                {
                    "version": 1,
                    "repo": "example/repo",
                    "last_sync_at": None,
                    "offline_until": None,
                    "last_error": None,
                    "processed_review_ids": [],
                    "processed_comment_ids": [],
                    "processed_webhook_deliveries": [],
                    "tasks": {"T-ALIVE": {"ops_issue": {"number": 42}}},
                }
            ),
            encoding="utf-8",
        )
        should_timeout = {"value": True}

        def fake_gh(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
            if should_timeout["value"] and any("issues" in str(a) and "comments" in str(a) for a in args):
                raise subprocess.TimeoutExpired(["gh", *args], 30)
            return subprocess.CompletedProcess(["gh", *args], 0, "[]", "")

        def run_with_real_bus() -> dict[str, Any]:
            with (
                mock.patch.object(github_bus, "run_gh_process", side_effect=fake_gh),
                mock.patch.object(github_bus, "sync_outbound", return_value=False),
                mock.patch.object(github_bus, "reconcile_candidate_lifecycle", return_value=False),
                mock.patch.object(github_bus, "poll_pr_reviews", return_value=False),
                mock.patch.object(github_bus, "trigger_candidate_full_ci", return_value=False),
                mock.patch.object(github_bus, "request_candidate_auto_merge", return_value=False),
                mock.patch.object(github_bus, "utc_now", side_effect=self.clock),
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: self.now),
            ):
                self.run_once(
                    sync_github_bus=supervisor._sync_github_bus_for_tick,
                    github_sync_skip_reason=supervisor._github_sync_skip_reason_for_tick,
                )
            return self.on_disk()["supervisor"]["tick"]

        # 1. Timeout marks offline, not succeeded.
        self.advance(60)
        tick1 = run_with_real_bus()
        self.assertEqual(tick1["completed_stage"], "finalize")
        self.assertEqual(tick1["github_sync"]["status"], "offline")
        self.assertNotIn("last_github_sync_at", tick1)

        # 2. Next tick inside backoff is marked skipped (offline_backoff).
        self.advance(10)
        tick2 = run_with_real_bus()
        self.assertEqual(tick2["completed_stage"], "finalize")
        self.assertEqual(tick2["github_sync"]["status"], "skipped")
        self.assertEqual(tick2["github_sync"]["reason"], "offline_backoff")
        self.assertNotIn("last_github_sync_at", tick2)

        # 3. After backoff expires and gh succeeds, status is succeeded and timestamp updates.
        should_timeout["value"] = False
        self.advance(360)
        recovered_at = self.clock()
        tick3 = run_with_real_bus()
        self.assertEqual(tick3["github_sync"]["status"], "succeeded")
        self.assertEqual(tick3["last_github_sync_at"], recovered_at)

    def test_idle_tick_atomic_replace_count(self) -> None:
        import github_bus

        state = load_runtime_state(self.config)
        state["workers"] = {}
        state["initialized_at"] = self.clock()
        save_runtime_state(self.config, state)
        state_path = self.state_path.resolve()
        real_replace = Path.replace
        replaces: list[str] = []

        def counting_replace(self_path: Path, target: Any) -> Path:
            if Path(target).resolve() == state_path:
                replaces.append(str(target))
            return real_replace(self_path, target)

        # Bus disabled + watch=True: 2 replaces per tick (reconcile + finalize).
        import watch_events

        self.config["github_bus"]["enabled"] = False
        with (
            mock.patch.object(Path, "replace", new=counting_replace),
            mock.patch.object(watch_events, "utc_now", side_effect=self.clock),
        ):
            for _ in range(2):
                replaces.clear()
                tick_at = self.advance(60)
                self.run_once(
                    watch=True,
                    sync_github_bus=supervisor._sync_github_bus_for_tick,
                    github_sync_skip_reason=supervisor._github_sync_skip_reason_for_tick,
                )
                self.assertEqual(len(replaces), 2)
                saved = self.on_disk()
                self.assertEqual(saved["supervisor"]["last_heartbeat_at"], tick_at)
                self.assertEqual(saved["last_scan_at"], tick_at)
                self.assertEqual(saved["supervisor"]["tick"]["completed_stage"], "finalize")
                self.assertEqual(saved["supervisor"]["tick"]["completed_at"], tick_at)
                self.assertIsNone(saved["supervisor"]["tick"]["active_stage"])

        # Bus enabled: 3 replaces when sync runs, 2 when skipped by poll_interval.
        self.config["github_bus"].update(
            {"enabled": True, "repo": "example/repo", "poll_interval_seconds": 30}
        )
        observed_before_sync: list[str | None] = []

        def observe_sync(cfg: dict[str, Any], st: dict[str, Any]) -> Any:
            observed_before_sync.append(self.on_disk()["supervisor"]["tick"]["active_stage"])
            return github_bus.sync_github_bus_result(cfg, st)

        with (
            mock.patch.object(Path, "replace", new=counting_replace),
            mock.patch.object(github_bus, "sync_outbound", return_value=False),
            mock.patch.object(github_bus, "reconcile_candidate_lifecycle", return_value=False),
            mock.patch.object(github_bus, "poll_pr_reviews", return_value=False),
            mock.patch.object(github_bus, "trigger_candidate_full_ci", return_value=False),
            mock.patch.object(github_bus, "request_candidate_auto_merge", return_value=False),
            mock.patch.object(github_bus, "poll_issue_comments", return_value=False),
            mock.patch.object(github_bus, "utc_now", side_effect=self.clock),
            mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: self.now),
        ):
            replaces.clear()
            self.advance(60)
            self.run_once(
                watch=True,
                sync_github_bus=observe_sync,
                github_sync_skip_reason=supervisor._github_sync_skip_reason_for_tick,
            )
            self.assertEqual(observed_before_sync, ["github_sync"])
            self.assertEqual(len(replaces), 3)

            replaces.clear()
            self.advance(5)
            self.run_once(
                watch=True,
                sync_github_bus=supervisor._sync_github_bus_for_tick,
                github_sync_skip_reason=supervisor._github_sync_skip_reason_for_tick,
            )
            self.assertEqual(len(replaces), 2)
            self.assertEqual(
                self.on_disk()["supervisor"]["tick"]["github_sync"]["reason"],
                "poll_interval",
            )

    def test_premature_exit_commits_before_stale_provider_probe(self) -> None:
        import provider_permissions

        for watch in (True, False):
            with self.subTest(watch=watch):
                self.setUp()
                self.config["supervisor"]["provider_capabilities_refresh_interval_seconds"] = 60
                self.config["chair_review"]["enabled"] = False
                self.config["worker_reassignment"]["enabled"] = True
                Path(self.config["paths"]["provider_capabilities"]).write_text(
                    json.dumps({"generated_at": "2020-01-01T00:00:00Z", "providers": {}}),
                    encoding="utf-8",
                )
                state = load_runtime_state(self.config)
                state["workers"]["exited"].update(
                    {"task_id": "T-HELD", "agent_id": "claude2", "provider": "claude2"}
                )
                save_runtime_state(self.config, state)
                started_at = self.advance(60)
                seen: list[dict[str, Any]] = []

                def blocked_probe(*_args: Any, **_kwargs: Any) -> Any:
                    seen.append(self.on_disk())
                    return subprocess.CompletedProcess([], 1, "", "unavailable")

                real_load_report = supervisor.load_provider_report
                with mock.patch.object(
                    provider_permissions, "run_command", side_effect=blocked_probe
                ):
                    self.run_once(watch=watch, load_provider_report=real_load_report)

                self.assertTrue(seen, "stale provider report did not trigger probe")
                self.assertEqual(seen[0]["supervisor"]["last_heartbeat_at"], started_at)
                self.assertEqual(seen[0]["supervisor"]["pid"], os.getpid())
                self.assertEqual(seen[0]["workers"]["exited"]["status"], "failed")
                self.assertEqual(seen[0]["supervisor"]["tick"]["completed_stage"], "reconcile")
                self.assertEqual(seen[0]["supervisor"]["tick"]["active_stage"], "dispatch")

    def test_failure_signal_reassignment_waits_for_provider_report(self) -> None:
        self.config["chair_review"]["enabled"] = False
        self.config["worker_reassignment"]["enabled"] = True
        self.config["worker_reassignment"]["owner_fallbacks"] = {
            "Claude2": ["Claude", "Gemini"]
        }
        self.config["supervisor"]["provider_capabilities_refresh_interval_seconds"] = 3600
        Path(self.config["paths"]["provider_capabilities"]).write_text(
            json.dumps(
                {
                    "generated_at": self.clock(),
                    "providers": {
                        "claude": {"auth_ready": False, "installed": True},
                        "gemini": {"auth_ready": True, "installed": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        log_path = Path(self.config["paths"]["state_file"]).parent / "exited-401.log"
        log_path.write_text("API Error: 401 Unauthorized\n", encoding="utf-8")
        state = load_runtime_state(self.config)
        state["workers"]["exited"].update(
            {
                "task_id": "T-HELD",
                "agent_id": "claude2",
                "provider": "claude2",
                "log_path": str(log_path),
            }
        )
        save_runtime_state(self.config, state)
        picked: list[tuple[str, str, str]] = []

        def fake_reassign(
            _cfg: dict[str, Any],
            *,
            task_id: str,
            new_owner: str,
            new_reviewer: str,
            **_kwargs: Any,
        ) -> bool:
            picked.append((task_id, new_owner, new_reviewer))
            return True

        with (
            mock.patch.object(
                supervisor, "persist_task_reassignment", side_effect=fake_reassign
            ),
            mock.patch.object(
                supervisor,
                "build_provider_capabilities",
                side_effect=AssertionError("fresh provider report must not reprobe"),
            ),
        ):
            self.run_once(watch=False)

        self.assertEqual(picked, [("T-HELD", "Gemini", "Codex")])
        self.assertEqual(self.on_disk()["workers"]["exited"]["status"], "reassigned")

    def test_provider_report_freshness_valid_boundary_and_expired(self) -> None:
        for case, advance_seconds, expect_reprobe, expected_owner in (
            ("valid_before_expiry", 3599, False, "Gemini"),
            ("at_expiry_boundary", 3600, True, "Claude"),
            ("expired_past_boundary", 3601, True, "Claude"),
        ):
            with self.subTest(case=case):
                self.setUp()
                self.config["chair_review"]["enabled"] = False
                self.config["worker_reassignment"]["enabled"] = True
                self.config["worker_reassignment"]["owner_fallbacks"] = {
                    "Claude2": ["Claude", "Gemini"]
                }
                self.config["supervisor"]["provider_capabilities_refresh_interval_seconds"] = 3600
                caps_path = Path(self.config["paths"]["provider_capabilities"])
                caps_path.write_text(
                    json.dumps(
                        {
                            "generated_at": self.clock(),
                            "providers": {
                                "claude": {"auth_ready": False, "installed": True},
                                "gemini": {"auth_ready": True, "installed": True},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                self.advance(advance_seconds)
                refreshed = {
                    "generated_at": self.clock(),
                    "providers": {
                        "claude": {"auth_ready": True, "installed": True},
                        "gemini": {"auth_ready": True, "installed": True},
                    },
                }
                log_path = Path(self.config["paths"]["state_file"]).parent / "exited-401.log"
                log_path.write_text("API Error: 401 Unauthorized\n", encoding="utf-8")
                state = load_runtime_state(self.config)
                state["workers"]["exited"].update(
                    {
                        "task_id": "T-HELD",
                        "agent_id": "claude2",
                        "provider": "claude2",
                        "log_path": str(log_path),
                    }
                )
                save_runtime_state(self.config, state)
                picked: list[tuple[str, str, str]] = []

                def fake_reassign(
                    _cfg: dict[str, Any],
                    *,
                    task_id: str,
                    new_owner: str,
                    new_reviewer: str,
                    **_kwargs: Any,
                ) -> bool:
                    picked.append((task_id, new_owner, new_reviewer))
                    return True

                with (
                    mock.patch.object(
                        supervisor, "persist_task_reassignment", side_effect=fake_reassign
                    ),
                    mock.patch.object(
                        supervisor, "build_provider_capabilities", return_value=refreshed
                    ) as build_mock,
                ):
                    self.run_once(watch=False)

                if expect_reprobe:
                    build_mock.assert_called_once()
                    self.assertEqual(json.loads(caps_path.read_text(encoding="utf-8")), refreshed)
                else:
                    build_mock.assert_not_called()
                self.assertEqual(picked, [("T-HELD", expected_owner, "Codex")])
                self.assertEqual(self.on_disk()["workers"]["exited"]["status"], "reassigned")

    def test_normal_completion_and_disabled_reassignment_do_not_reassign(self) -> None:
        import provider_permissions

        for case in ("normal_completion", "reassignment_disabled"):
            with self.subTest(case=case):
                self.setUp()
                self.config["supervisor"]["provider_capabilities_refresh_interval_seconds"] = 60
                self.config["chair_review"]["enabled"] = False
                if case == "reassignment_disabled":
                    self.config["worker_reassignment"]["enabled"] = False
                    self.config["worker_reassignment"]["reassign_on_terminal_failure"] = False
                    state = load_runtime_state(self.config)
                    state["workers"]["exited"].update(
                        {"task_id": "T-HELD", "agent_id": "claude2", "provider": "claude2"}
                    )
                    save_runtime_state(self.config, state)
                    expected_status = "failed"
                else:
                    expected_status = "completed"
                Path(self.config["paths"]["provider_capabilities"]).write_text(
                    json.dumps({"generated_at": "2020-01-01T00:00:00Z", "providers": {}}),
                    encoding="utf-8",
                )
                seen: list[dict[str, Any]] = []

                def blocked_probe(*_args: Any, **_kwargs: Any) -> Any:
                    seen.append(self.on_disk())
                    return subprocess.CompletedProcess([], 1, "", "unavailable")

                with (
                    mock.patch.object(
                        provider_permissions, "run_command", side_effect=blocked_probe
                    ),
                    mock.patch.object(
                        supervisor,
                        "persist_task_reassignment",
                        side_effect=AssertionError("must not reassign"),
                    ),
                ):
                    self.run_once(watch=False, load_provider_report=supervisor.load_provider_report)

                self.assertTrue(seen)
                self.assertEqual(seen[0]["workers"]["exited"]["status"], expected_status)
                self.assertEqual(self.on_disk()["workers"]["exited"]["status"], expected_status)

    def test_pause_and_concurrent_lease_revalidate_before_delivery(self) -> None:
        class FakeResult:
            ok = True
            mode = "test"
            adapter = "test"
            run_id = "new"
            session_id = None
            resume_token = None
            pr_url = None
            session_url = None
            command = None
            log_path = None
            payload_path = None
            notes = ""
            metadata: dict[str, Any] = {}
            manual_confirmation_required = False
            auto_delivered = True
            error = None

            def __init__(self, pid: int) -> None:
                self.pid = pid

            def as_dict(self) -> dict[str, Any]:
                return {}

        for kind in ("queue", "retry"):
            for hook in ("none", "cleanup", "workspace", "concurrent_lease"):
                if kind == "retry" and hook == "concurrent_lease":
                    continue
                with self.subTest(kind=kind, hook=hook):
                    self.setUp()
                    event = held_event()
                    enqueue_event(self.config, event)
                    if kind == "retry":
                        state = load_runtime_state(self.config)
                        due = worker_record("due-retry", "T-HELD", self.alive.pid)
                        due.update(
                            {
                                "agent_id": "claude2",
                                "provider": "claude2",
                                "status": "retry_backoff",
                                "queue_event_id": event["event_id"],
                                "next_retry_at": "2020-01-01T00:00:00Z",
                                "request_snapshot": {},
                            }
                        )
                        state["workers"]["due-retry"] = due
                        save_runtime_state(self.config, state)
                    delivered: list[str] = []

                    def inject(*_args: Any, **_kwargs: Any) -> bool:
                        if hook in ("cleanup", "workspace"):
                            update_runtime_state(
                                self.config,
                                lambda s: supervisor.pause_provider(
                                    s,
                                    "claude2",
                                    "maintenance",
                                    kind="capacity",
                                    reset_seconds=600,
                                ),
                            )
                        elif hook == "concurrent_lease":
                            other = worker_record("other-live", "T-HELD", self.alive.pid)
                            other.update(
                                {
                                    "agent_id": "claude2",
                                    "provider": "claude2",
                                    "queue_event_id": event["event_id"],
                                }
                            )
                            update_runtime_state(
                                self.config,
                                lambda s: s["workers"].__setitem__("other-live", other),
                            )
                        return False

                    class FakeAdapter:
                        def deliver(self_adapter: Any, req: Any) -> Any:
                            delivered.append(req.task_id)
                            return FakeResult(self.alive.pid)

                    def fake_workspace(*_args: Any, **_kwargs: Any) -> Any:
                        if hook in ("workspace", "concurrent_lease"):
                            inject()
                        return (
                            Path(self.config["paths"]["state_file"]).parent,
                            "b",
                            "dev",
                            "existing_worktree",
                        )

                    with (
                        mock.patch.object(
                            supervisor, "ensure_execution_workspace", side_effect=fake_workspace
                        ),
                        mock.patch.object(
                            supervisor, "build_adapter", return_value=FakeAdapter()
                        ),
                    ):
                        self.run_once(
                            watch=False,
                            **(
                                {"cleanup_inactive_worker_worktrees": inject}
                                if hook == "cleanup"
                                else {}
                            ),
                        )

                    disk = self.on_disk()
                    if hook == "none":
                        self.assertEqual(delivered, ["T-HELD"])
                        self.assertEqual(disk["workers"]["new"]["status"], "running")
                    else:
                        self.assertEqual(delivered, [])
                        self.assertNotIn("new", disk["workers"])
                        if hook == "concurrent_lease":
                            running_held = [
                                w
                                for w in disk["workers"].values()
                                if w.get("task_id") == "T-HELD" and w.get("status") == "running"
                            ]
                            self.assertEqual(len(running_held), 1)
                        elif kind == "queue":
                            self.assertEqual(
                                disk["queue"]["events"][event["event_id"]]["status"],
                                "waiting_capacity",
                            )
                        else:
                            self.assertEqual(
                                disk["workers"]["due-retry"]["status"], "retry_backoff"
                            )

    def test_rotation_and_approval_resume_defer_on_pause_or_concurrent_lease(self) -> None:
        # 1. Rotation defers cleanly to waiting_capacity instead of pausing/failing lane.
        self.config["providers"]["gemini"] = {
            "adapter": "antigravity",
            "antigravity": {
                "model_rotation": {
                    "enabled": True,
                    "primary": "m1",
                    "fallback": "m2",
                    "cooldown_seconds": 900,
                }
            },
        }
        self.config["agents"]["gemini"] = {
            "id": "gemini",
            "display_name": "Gemini",
            "provider": "gemini",
            "adapter": "antigravity",
        }
        event = held_event()
        event.update(
            {
                "event_id": "evt-rot",
                "target_agent": "gemini",
                "target_display_name": "Gemini",
                "provider": "gemini",
            }
        )
        enqueue_event(self.config, event)
        state = load_runtime_state(self.config)
        rot_worker = worker_record("rot-1", "T-HELD", self.alive.pid)
        rot_worker.update(
            {
                "agent_id": "gemini",
                "provider": "gemini",
                "queue_event_id": "evt-rot",
                "metadata": {"rotation_slot": "primary"},
            }
        )
        state["workers"]["rot-1"] = rot_worker
        save_runtime_state(self.config, state)
        with (
            mock.patch.object(supervisor, "terminate_worker_pid", return_value=True),
            mock.patch.object(supervisor, "record_rotation_cooldown", return_value={}),
            mock.patch.object(
                supervisor,
                "start_worker_for_request",
                return_value=(False, "resource_admission:provider_paused", None),
            ),
        ):
            handled = supervisor.maybe_rotate_antigravity_lane(
                self.config,
                state,
                {"providers": {}},
                rot_worker,
                {"kind": "capacity", "label": "capacity"},
                "429",
                authorized=True,
                allow_launch=True,
            )
        self.assertTrue(handled)
        self.assertEqual(rot_worker["status"], "rotated")
        self.assertEqual(state["queue"]["events"]["evt-rot"]["status"], "waiting_capacity")
        self.assertNotIn("gemini", state["provider_pauses"])

        # 2. Approval resume re-reads disk and keeps suspended_approval on pause.
        state = load_runtime_state(self.config)
        app_worker = worker_record("app-1", "T-HELD", 999999)
        app_worker.update(
            {
                "agent_id": "claude2",
                "provider": "claude2",
                "status": "suspended_approval",
                "mode": "claude_cli",
                "session_id": "sess-1",
                "queue_event_id": "evt-app",
                "request_snapshot": {"metadata": {"task": {"id": "T-HELD"}}},
            }
        )
        state["workers"]["app-1"] = app_worker
        save_runtime_state(self.config, state)
        # Another process pauses claude2 after state was loaded.
        update_runtime_state(
            self.config,
            lambda s: supervisor.pause_provider(
                s, "claude2", "maintenance", kind="capacity", reset_seconds=600
            ),
        )
        with (
            mock.patch.object(supervisor, "worker_supports_approval_resume", return_value=True),
            mock.patch.object(
                supervisor,
                "resume_claude_worker",
                side_effect=AssertionError("must not resume while paused"),
            ),
        ):
            stop, _changed = supervisor.handle_worker_approval_state(
                self.config,
                state,
                {"providers": {}},
                app_worker,
                pending=[],
                resolved=[{"approval_id": "apr-1", "decision": "allow"}],
                alive=False,
                allow_launch=True,
            )
        self.assertTrue(stop)
        self.assertEqual(app_worker["status"], "suspended_approval")
        self.assertIsNone(app_worker.get("last_approval_id"))

    def test_real_provider_pause_cli_clear_wins_over_reason_hint_hydration(self) -> None:
        config_path = Path(self.config["paths"]["state_file"]).parent / "cli-config-hint.json"
        config_path.write_text(json.dumps(self.config), encoding="utf-8")
        Path(self.config["paths"]["provider_capabilities"]).write_text(
            json.dumps(
                {
                    "generated_at": self.clock(),
                    "providers": {
                        "gemini": {
                            "auth_ready": True,
                            "installed": True,
                            "identity": {"fingerprint": "fp-g"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        state = load_runtime_state(self.config)
        state["provider_pauses"]["gemini"] = {
            "schema": 3,
            "scope": "lane",
            "lane_id": "gemini",
            "kind": "quota",
            "resume_at": None,
            "reason": "retry time of Jan 1, 2099 12:58 AM.",
        }
        save_runtime_state(self.config, state)
        cli_script = TOOL_DIR / "bin" / "provider-pause.py"

        def clear_via_cli(*_args: Any) -> bool:
            result = subprocess.run(
                [sys.executable, str(cli_script), "--config", str(config_path), "clear", "gemini"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertNotIn("gemini", self.on_disk()["provider_pauses"])
            return False

        self.run_once(watch=False, cleanup_inactive_worker_worktrees=clear_via_cli)
        self.assertNotIn("gemini", self.on_disk()["provider_pauses"])

        # Paired control: a genuinely new fault recorded after external clear survives.
        state = load_runtime_state(self.config)
        state["provider_pauses"]["gemini"] = {
            "schema": 3,
            "scope": "lane",
            "lane_id": "gemini",
            "kind": "quota",
            "resume_at": None,
            "reason": "retry time of Jan 1, 2099 12:58 AM.",
        }
        save_runtime_state(self.config, state)

        def clear_then_new_fault(_cfg: Any, cur_state: dict[str, Any], *_args: Any) -> bool:
            clear_via_cli()
            supervisor.pause_provider(
                cur_state, "gemini", "new 429 fault", kind="capacity", reset_seconds=600
            )
            return False

        self.run_once(watch=False, cleanup_inactive_worker_worktrees=clear_then_new_fault)
        self.assertEqual(
            self.on_disk()["provider_pauses"]["gemini"]["reason"], "new 429 fault"
        )

    def test_github_sync_boundary_crossing_uses_single_skip_decision(self) -> None:
        import github_bus

        for case in ("poll_interval", "offline_until"):
            for first_offset in (0, 1):
                with self.subTest(case=case, first_offset=first_offset):
                    self.setUp()
                    self.config["github_bus"].update(
                        {
                            "enabled": True,
                            "repo": "example/repo",
                            "poll_interval_seconds": 30,
                        }
                    )
                    bus = {
                        "version": 1,
                        "repo": "example/repo",
                        "last_sync_at": None,
                        "offline_until": None,
                        "last_error": None,
                        "processed_review_ids": [],
                        "processed_comment_ids": [],
                        "processed_webhook_deliveries": [],
                        "tasks": {},
                    }
                    if case == "poll_interval":
                        bus["last_sync_at"] = (
                            (self.now - timedelta(seconds=29))
                            .isoformat()
                            .replace("+00:00", "Z")
                        )
                    else:
                        bus["offline_until"] = (
                            (self.now + timedelta(seconds=1))
                            .isoformat()
                            .replace("+00:00", "Z")
                        )
                    Path(self.config["paths"]["github_bus_state"]).write_text(
                        json.dumps(bus), encoding="utf-8"
                    )
                    times = iter(
                        [
                            self.now + timedelta(seconds=first_offset),
                            self.now + timedelta(seconds=1),
                        ]
                    )
                    seen: list[tuple[bool, str | None, str | None]] = []

                    def fake_outbound(*_args: Any) -> bool:
                        disk = self.on_disk()
                        seen.append(
                            (
                                "new" in disk["workers"],
                                disk["supervisor"]["tick"].get("active_stage"),
                                disk["supervisor"]["tick"].get("completed_stage"),
                            )
                        )
                        raise supervisor.SupervisorShutdown(signal.SIGTERM)

                    def launch(_cfg: Any, st: dict[str, Any], _report: Any) -> bool:
                        st["workers"]["new"] = worker_record(
                            "new", "T-ALIVE", self.alive.pid
                        )
                        return True

                    state_path = self.state_path.resolve()
                    real_replace = Path.replace
                    replaces: list[str] = []

                    def counting_replace(self_path: Path, target: Any) -> Path:
                        if Path(target).resolve() == state_path:
                            replaces.append(str(target))
                        return real_replace(self_path, target)

                    with (
                        mock.patch.object(Path, "replace", new=counting_replace),
                        mock.patch.object(
                            github_bus,
                            "_iso_now_dt",
                            side_effect=lambda: next(
                                times, self.now + timedelta(seconds=1)
                            ),
                        ),
                        mock.patch.object(
                            github_bus, "sync_outbound", side_effect=fake_outbound
                        ),
                    ):
                        if first_offset == 0:
                            self.run_once(
                                watch=False,
                                process_queue=launch,
                                sync_github_bus=supervisor._sync_github_bus_for_tick,
                                github_sync_skip_reason=supervisor._github_sync_skip_reason_for_tick,
                            )
                        else:
                            with self.assertRaises(supervisor.SupervisorShutdown):
                                self.run_once(
                                    watch=False,
                                    process_queue=launch,
                                    sync_github_bus=supervisor._sync_github_bus_for_tick,
                                    github_sync_skip_reason=supervisor._github_sync_skip_reason_for_tick,
                                )

                    tick = self.on_disk()["supervisor"]["tick"]
                    if first_offset == 0:
                        self.assertEqual(seen, [])
                        self.assertEqual(len(replaces), 2)
                        expected_reason = (
                            "poll_interval" if case == "poll_interval" else "offline_backoff"
                        )
                        self.assertEqual(tick["github_sync"]["reason"], expected_reason)
                    else:
                        self.assertEqual(seen, [(True, "github_sync", "dispatch")])
                        self.assertEqual(tick["last_failure"]["stage"], "github_sync")

    def test_mark_supervisor_stopped_includes_unsaved_state_and_failure(self) -> None:
        self.addCleanup(supervisor_tick._UNSAVED.clear)
        new_proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"]
        )
        self.addCleanup(new_proc.wait)
        self.addCleanup(new_proc.kill)
        real_save = supervisor.supervisor_tick_ports().save_runtime_state
        saves = 0

        def full(*args: Any) -> None:
            nonlocal saves
            saves += 1
            if saves > 1:
                raise OSError(28, "No space left on device")
            real_save(*args)

        def launch(_cfg: Any, st: dict[str, Any], _report: Any) -> bool:
            st["workers"]["new"] = worker_record("new", "T-HELD", new_proc.pid)
            return True

        self.run_once(save_runtime_state=full, process_queue=launch)
        termed: list[int] = []
        with mock.patch.object(
            supervisor,
            "terminate_worker_pids",
            side_effect=lambda pids: termed.extend(pids) or {p: True for p in pids},
        ):
            supervisor.mark_supervisor_stopped(
                self.config,
                reason="signal:SIGTERM",
                signum=signal.SIGTERM,
                terminate_workers=True,
            )

        self.assertIn(new_proc.pid, termed)
        disk = self.on_disk()
        self.assertEqual(disk["workers"]["new"]["status"], "interrupted")
        self.assertIsNone(disk["workers"]["new"]["pid"])
        self.assertEqual(disk["workers"]["new"]["stopped_pid"], new_proc.pid)
        self.assertEqual(disk["supervisor"]["tick"]["last_failure"]["stage"], "dispatch")
        self.assertEqual(supervisor_tick._UNSAVED, {})

    def test_mark_supervisor_stopped_preserves_concurrent_lease_added_during_termination(
        self,
    ) -> None:
        other_proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"]
        )
        self.addCleanup(other_proc.wait)
        self.addCleanup(other_proc.kill)
        termed: list[int] = []

        def terminate_with_concurrent_launch(pids: list[int]) -> dict[int, bool]:
            termed.extend(pids)
            update_runtime_state(
                self.config,
                lambda s: s["workers"].__setitem__(
                    "other", worker_record("other", "T-HELD", other_proc.pid)
                ),
            )
            return {p: True for p in pids}

        with mock.patch.object(
            supervisor,
            "terminate_worker_pids",
            side_effect=terminate_with_concurrent_launch,
        ):
            supervisor.mark_supervisor_stopped(
                self.config,
                reason="signal:SIGTERM",
                signum=signal.SIGTERM,
                terminate_workers=True,
            )

        self.assertNotIn(other_proc.pid, termed)
        disk = self.on_disk()
        self.assertEqual(disk["workers"]["alive"]["status"], "interrupted")
        self.assertIsNone(disk["workers"]["alive"]["pid"])
        self.assertEqual(disk["workers"]["other"]["status"], "running")
        self.assertEqual(disk["workers"]["other"]["pid"], other_proc.pid)

    def test_github_sync_blocked_task_issue_list_timeout_backoff_and_recovery(self) -> None:
        import github_bus

        self.config["github_bus"].update(
            {
                "enabled": True,
                "repo": "example/repo",
                "poll_interval_seconds": 30,
                "offline_backoff_seconds": 300,
            }
        )
        Path(self.config["paths"]["status_file"]).write_text(
            json.dumps(
                {
                    "execution_mode": "supervisor_managed_execution",
                    "tasks": [
                        {
                            "id": "T-BLK",
                            "title": "blocked",
                            "status": "blocked",
                            "owner": "Claude",
                            "reviewer": "Codex",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        Path(self.config["paths"]["github_bus_state"]).write_text(
            json.dumps(
                {
                    "version": 1,
                    "repo": "example/repo",
                    "last_sync_at": None,
                    "offline_until": None,
                    "last_error": None,
                    "processed_review_ids": [],
                    "processed_comment_ids": [],
                    "processed_webhook_deliveries": [],
                    "tasks": {},
                }
            ),
            encoding="utf-8",
        )
        should_timeout = {"value": True}

        def fake_gh(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
            if should_timeout["value"] and "issue" in args and "list" in args:
                raise subprocess.TimeoutExpired(["gh", *args], 30)
            if "issue" in args and "create" in args:
                return subprocess.CompletedProcess(
                    ["gh", *args], 0, "https://github.com/example/repo/issues/7\n", ""
                )
            return subprocess.CompletedProcess(["gh", *args], 0, "[]", "")

        def run_with_real_bus() -> dict[str, Any]:
            with (
                mock.patch.object(github_bus, "run_gh_process", side_effect=fake_gh),
                mock.patch.object(github_bus, "utc_now", side_effect=self.clock),
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: self.now),
            ):
                self.run_once(
                    watch=False,
                    sync_github_bus=supervisor._sync_github_bus_for_tick,
                    github_sync_skip_reason=supervisor._github_sync_skip_reason_for_tick,
                )
            return self.on_disk()["supervisor"]["tick"]

        tick1 = run_with_real_bus()
        self.assertEqual(tick1["github_sync"]["status"], "offline")
        self.assertNotIn("last_github_sync_at", tick1)
        activity = Path(self.config["paths"]["activity_log"]).read_text(encoding="utf-8")
        self.assertIn("github_ops_issue_failed", activity)

        self.advance(10)
        tick2 = run_with_real_bus()
        self.assertEqual(tick2["github_sync"]["status"], "skipped")
        self.assertEqual(tick2["github_sync"]["reason"], "offline_backoff")
        self.assertNotIn("last_github_sync_at", tick2)

        should_timeout["value"] = False
        self.advance(360)
        recovered_at = self.clock()
        tick3 = run_with_real_bus()
        self.assertEqual(tick3["github_sync"]["status"], "succeeded")
        self.assertEqual(tick3["last_github_sync_at"], recovered_at)

    def test_occupancy_and_retry_timestamps_recomputed_after_absorb(self) -> None:
        # 1. Worker added during sync updates final mode_occupancy.execution.running.
        def add_second_worker(*_args: Any) -> bool:
            update_runtime_state(
                self.config,
                lambda s: s["workers"].__setitem__(
                    "w2", worker_record("w2", "T-HELD", self.alive.pid)
                ),
            )
            return False

        self.run_once(watch=False, sync_github_bus=add_second_worker)
        disk = self.on_disk()
        running = sum(
            1 for w in disk["workers"].values() if w.get("status") == "running"
        )
        self.assertEqual(running, 2)
        self.assertEqual(disk["supervisor"]["mode_occupancy"]["execution"]["running"], 2)

        # 2. Retry after disk reclaim refreshes completed_at/completed_stage_at/last_heartbeat_at.
        self.setUp()
        real_save = supervisor.supervisor_tick_ports().save_runtime_state
        saves = 0

        def flaky(*args: Any) -> None:
            nonlocal saves
            saves += 1
            if saves == 3:
                raise OSError(28, "temp full")
            real_save(*args)

        def reclaim(*_args: Any) -> bool:
            self.advance(90)
            return True

        self.run_once(
            watch=False, save_runtime_state=flaky, maintain_disk_guard=reclaim
        )
        expected_at = self.clock()
        sup = self.on_disk()["supervisor"]
        self.assertEqual(sup["last_heartbeat_at"], expected_at)
        self.assertEqual(sup["tick"]["completed_at"], expected_at)
        self.assertEqual(sup["tick"]["completed_stage_at"], expected_at)


def stop_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 5
    while supervisor.pid_is_alive(pid):
        if time.monotonic() > deadline:
            raise AssertionError(f"process {pid} survived SIGKILL")
        time.sleep(0.02)


class RealEntrypointBlockedSyncTests(unittest.TestCase):
    """The shipped entrypoint, stopped inside a GitHub CLI call that never returns."""

    def test_state_is_current_during_the_call_and_after_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config, config_path = write_config(root)
            config["github_bus"]["repo"] = "example/repo"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            sha = "a" * 40
            Path(config["paths"]["status_file"]).write_text(
                json.dumps(
                    {
                        "execution_mode": "supervisor_managed_execution",
                        "tasks": [
                            {"id": "T-SYNC", "title": "t", "status": "integrating",
                             "owner": "Claude", "reviewer": "Codex",
                             "candidate_sha": sha, "candidate_branch": "claude/t-sync"},
                            {"id": "T-EXITED", "title": "t", "status": "review",
                             "owner": "Claude", "reviewer": "Codex"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            exited = subprocess.Popen([sys.executable, "-c", ""])
            exited.wait()
            state_path = Path(config["paths"]["state_file"])
            save_runtime_state(
                config,
                {"workers": {"exited": worker_record("exited", "T-EXITED", exited.pid)}},
            )
            called = root / "gh-called"
            gh = root / "bin" / "gh"
            gh.parent.mkdir()
            gh.write_text(
                f"#!/bin/sh\necho $$ > '{called}.tmp'\nmv '{called}.tmp' '{called}'\n"
                "exec sleep 60\n",
                encoding="utf-8",
            )
            gh.chmod(0o755)

            began = supervisor.utc_now()
            proc = subprocess.Popen(
                [sys.executable, str(ENTRYPOINT), "--config", str(config_path), "--quiet"],
                cwd=str(TOOL_DIR),
                env={**os.environ, "PATH": f"{gh.parent}:{os.environ['PATH']}",
                     "ORCH_STATUS_ROOT": str(root), "AI_STATUS_ROOT": str(root)},
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 30
                while not called.exists() and time.monotonic() < deadline:
                    self.assertIsNone(proc.poll(), "supervisor exited before syncing")
                    time.sleep(0.02)
                self.assertTrue(called.exists(), "supervisor never reached GitHub")
                blocked = json.loads(state_path.read_text(encoding="utf-8"))
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=supervisor.SHUTDOWN_TOTAL_BUDGET_SECONDS)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if called.exists():
                    # gh runs in its own session, so stopping the supervisor
                    # leaves it behind.
                    stop_process_group(int(called.read_text(encoding="utf-8")))
            stopped = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(blocked["supervisor"]["pid"], proc.pid)
        self.assertGreaterEqual(blocked["supervisor"]["last_heartbeat_at"], began)
        self.assertEqual(blocked["workers"]["exited"]["status"], "completed")
        self.assertEqual(blocked["supervisor"]["tick"]["completed_stage"], "dispatch")
        self.assertEqual(blocked["supervisor"]["tick"]["active_stage"], "github_sync")
        self.assertNotIn("completed_at", blocked["supervisor"]["tick"])

        self.assertEqual(proc.returncode, 128 + signal.SIGTERM)
        self.assertEqual(stopped["supervisor"]["lifecycle"], "stopped")
        self.assertEqual(stopped["supervisor"]["tick"]["completed_stage"], "dispatch")
        self.assertEqual(
            stopped["supervisor"]["tick"]["last_failure"]["stage"], "github_sync"
        )


class DeferredRotationDispatchRegressionTests(DiskUsageIsolation, unittest.TestCase):
    """Deferred Antigravity rotation must still redeliver candidate repair and
    owner verification events without bypassing duplicate-replay or staleness guards."""

    def setUp(self) -> None:
        super().setUp()
        from adapters.base import DeliveryResult

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.orch = self.root / ".orchestrator"
        self.orch.mkdir(parents=True, exist_ok=True)
        self.repo = "ajoe734/travel-ai-platform"
        self.candidate_sha = "1" * 40
        self.head_sha = "2" * 40
        self.branch = "antigravity/t-rot"
        self.pr_url = f"https://github.com/{self.repo}/pull/628"
        self.ci_run_url = f"https://github.com/{self.repo}/actions/runs/123456"
        self.config, _ = write_config(self.root)
        self.config["paths"].update(
            {
                "state_file": str(self.orch / "state.json"),
                "status_file": str(self.root / "ai-status.json"),
                "event_queue": str(self.orch / "event-queue.jsonl"),
                "activity_log": str(self.root / "ai-activity-log.jsonl"),
                "approval_state": str(self.orch / "approval-state.json"),
                "github_bus_state": str(self.orch / "github-bus-state.json"),
                "provider_capabilities": str(self.orch / "provider-capabilities.json"),
                "chair_review_dir": str(self.orch / "chair-reviews"),
                "pid_file": str(self.orch / "supervisor.pid"),
                "antigravity_rotation": str(self.orch / "antigravity-rotation.json"),
                "evidence_dir": str(self.orch / "evidence"),
            }
        )
        self.config["agents"]["antigravity"] = {
            "id": "antigravity",
            "display_name": "Antigravity",
            "provider": "antigravity",
            "adapter": "antigravity",
            "max_concurrent": 1,
        }
        self.config["providers"]["antigravity"] = {
            "antigravity": {
                "model_rotation": {
                    "enabled": True,
                    "primary": "",
                    "fallback": "claude-sonnet-4-6",
                    "cooldown_seconds": 60,
                }
            }
        }
        self.config["github_bus"].update(
            {
                "enabled": True,
                "repo": self.repo,
                "default_branch": "dev",
                "candidate_reconcile_enabled": True,
                "poll_interval_seconds": 0,
            }
        )
        self.config["supervisor"]["disk_guard"] = {"enabled": True, "min_free_gb": 5.0}
        self.config["supervisor"]["resource_guard"] = {
            "enabled": True,
            "worker_memory_hard_bytes": 2 * 1024 ** 3,
        }
        self.config["supervisor"]["dispatch_defer_retry_seconds"] = 15
        self.config["ready_dispatcher"]["enabled"] = True
        self.config["ready_dispatcher"]["max_concurrent_workers"] = 2
        self.config["ready_dispatcher"]["active_worker_statuses"] = [
            "running",
            "started",
            "waiting_approval",
            "suspended_approval",
            "manual_pending",
            "retry_backoff",
            "stalled",
            "fallback",
        ]
        Path(self.config["paths"]["event_queue"]).write_text("", encoding="utf-8")
        Path(self.config["paths"]["activity_log"]).write_text("", encoding="utf-8")
        Path(self.config["paths"]["approval_state"]).write_text(
            json.dumps({"pending": [], "history": []}), encoding="utf-8"
        )
        Path(self.config["paths"]["provider_capabilities"]).write_text(
            json.dumps({"providers": {}}), encoding="utf-8"
        )
        Path(self.config["paths"]["github_bus_state"]).write_text(
            json.dumps({"repo": self.repo, "tasks": {}}), encoding="utf-8"
        )
        save_runtime_state(self.config, {"workers": {}, "queue": {"events": {}}})

        self.workspace = self.root / "isolated-worktree"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.log_paths: dict[str, Path] = {}
        self.pids: dict[str, int] = {}
        self.alive_pids: set[int] = set()
        self.deliver_calls: list[Any] = []
        self.next_pid = 910001
        self._delivery_result_cls = DeliveryResult

        self.enterContext(mock.patch.object(supervisor, "ensure_task_brief"))
        self.enterContext(
            mock.patch.object(
                supervisor,
                "ensure_execution_workspace",
                return_value=(self.workspace, self.branch, "dev", "existing_worktree"),
            )
        )
        self.enterContext(mock.patch.object(supervisor, "load_provider_report", return_value={"providers": {}}))
        self.enterContext(mock.patch.object(supervisor, "sync_github_bus_result", return_value=None))
        self.enterContext(mock.patch.object(supervisor, "terminate_worker_pid", return_value=True))
        self.enterContext(
            mock.patch.object(
                supervisor,
                "pid_is_alive",
                side_effect=lambda pid: pid in self.alive_pids,
            )
        )
        self.adapter = mock.Mock()
        self.adapter.deliver.side_effect = self._fake_deliver
        self.enterContext(mock.patch.object(supervisor, "build_adapter", return_value=self.adapter))

    def _fake_deliver(self, request: Any) -> Any:
        self.deliver_calls.append(request)
        idx = len(self.deliver_calls)
        run_id = f"antigravity-run-{idx}"
        pid = self.next_pid
        self.next_pid += 1
        log_path = self.orch / f"{run_id}.log"
        log_path.write_text("", encoding="utf-8")
        self.log_paths[run_id] = log_path
        self.pids[run_id] = pid
        self.alive_pids.add(pid)
        slot = "gemini" if idx == 1 else "claude"
        return self._delivery_result_cls(
            ok=True,
            adapter="test_sink",
            mode="antigravity",
            target=request.agent_id,
            auto_delivered=True,
            manual_confirmation_required=False,
            run_id=run_id,
            pid=pid,
            log_path=str(log_path),
            metadata={"rotation_slot": slot},
        )

    def _activity_events(self) -> list[dict[str, Any]]:
        path = Path(self.config["paths"]["activity_log"])
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _write_board(self, task: dict[str, Any]) -> None:
        Path(self.config["paths"]["status_file"]).write_text(
            json.dumps(
                {
                    "execution_mode": "supervisor_managed_execution",
                    "tasks": [task],
                    "handoffs": [],
                    "blockers": [],
                }
            ),
            encoding="utf-8",
        )

    def _repair_task(self) -> dict[str, Any]:
        task_id = "T-REPAIR-ROT"
        fp = "a" * 64
        base = {
            "owner": "Antigravity",
            "reviewer": "Claude",
            "candidate_sha": self.candidate_sha,
            "candidate_branch": self.branch,
            "candidate_generation": "gen-r1",
            "pr_url": self.pr_url,
            "ci_run_url": self.ci_run_url,
            "reviewed_sha": self.candidate_sha,
            "ci_sha": self.candidate_sha,
            "ci_status": "failure",
        }
        return {
            "id": task_id,
            "title": "Repair candidate CI failure",
            "status": "in_progress",
            "execution_branch": self.branch,
            "depends_on": [],
            **base,
            "candidate_ci_repair": {
                **base,
                "task_id": task_id,
                "failed_job": "validate",
                "blocker_fingerprint": fp,
                "depends_on": [],
            },
        }

    def _verification_task(self) -> tuple[dict[str, Any], dict[str, Any]]:
        task_id = "T-VERIFY-ROT"
        identity = {
            "owner": "Antigravity",
            "reviewer": "Claude",
            "candidate_sha": self.candidate_sha,
            "candidate_branch": self.branch,
            "candidate_generation": "gen-v1",
            "task_id": task_id,
            "pr": 628,
            "head_sha": self.head_sha,
            "repo": self.repo,
        }
        task = {
            "id": task_id,
            "title": "Verify drifted candidate",
            "status": "integrating",
            "owner": "Antigravity",
            "reviewer": "Claude",
            "candidate_sha": self.candidate_sha,
            "candidate_branch": self.branch,
            "candidate_generation": "gen-v1",
            "reviewed_sha": self.candidate_sha,
            "ci_sha": self.candidate_sha,
            "ci_status": "success",
            "pr_url": self.pr_url,
            "mutates_canonical": True,
            "depends_on": [],
            "candidate_review_handoff": {
                "owner": "Antigravity",
                "reviewer": "Claude",
                "candidate_sha": self.candidate_sha,
                "candidate_branch": self.branch,
                "candidate_generation": "gen-v1",
            },
        }
        bus = {
            "repo": self.repo,
            "tasks": {
                task_id: {
                    "owner_verification": {
                        "identity": identity,
                        "foreign_tasks": ["OTHER-1"],
                    }
                }
            },
        }
        return task, bus

    def _run_once(self) -> bool:
        ok_usage = mock.Mock(total=60 * 1024 ** 3, used=10 * 1024 ** 3, free=50 * 1024 ** 3)
        with (
            mock.patch("shutil.disk_usage", return_value=ok_usage),
            mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
            mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
            mock.patch.object(supervisor, "cleanup_inactive_worker_worktrees", return_value=False),
        ):
            return supervisor.run_once(self.config, watch=False, quiet=True)

    def test_candidate_ci_repair_deferred_rotation_delivers_second_time_then_stops(self) -> None:
        task = self._repair_task()
        self._write_board(task)
        state = load_runtime_state(self.config)
        supervisor.dispatch_ready_tasks(self.config, state, provider_report={"providers": {}})
        supervisor.process_queue(self.config, state, {"providers": {}})
        save_runtime_state(self.config, state)
        self.assertEqual(self.adapter.deliver.call_count, 1)
        self.assertEqual(
            state["ready_dispatcher"]["candidate_repairs"].get(task["id"]),
            task["candidate_generation"],
        )

        # Simulate primary model quota exhaustion and worker exit.
        self.log_paths["antigravity-run-1"].write_text(
            "RESOURCE_EXHAUSTED: quota exceeded, Resets in 2h\n", encoding="utf-8"
        )
        self.alive_pids.discard(self.pids["antigravity-run-1"])

        self._run_once()
        state = load_runtime_state(self.config)
        events = self._activity_events()
        self.assertEqual(self.adapter.deliver.call_count, 2)
        self.assertEqual(state["workers"]["antigravity-run-1"]["status"], "rotated")
        self.assertEqual(
            state["workers"]["antigravity-run-1"].get("rotation_redispatch_run_id"),
            "antigravity-run-2",
        )
        self.assertEqual(
            state["workers"]["antigravity-run-2"].get("parent_run_id"),
            "antigravity-run-1",
        )
        self.assertTrue(
            any(e.get("type") == "antigravity_rotation_redispatch" for e in events),
            events,
        )
        self.assertFalse(
            any(
                e.get("type") == "wake_skipped"
                and "Owner already received this candidate repair." in str(e.get("message") or "")
                for e in events
            ),
            events,
        )

        # After the rotated worker finishes, neither repeated ticks nor a replay event redelivers.
        self.alive_pids.discard(self.pids["antigravity-run-2"])
        self._run_once()
        self._run_once()
        orig_event = supervisor.load_event_queue(self.config)
        replay_source = orig_event[0] if orig_event else None
        if replay_source is None:
            state = load_runtime_state(self.config)
            replay_source = {
                "event_id": "replay",
                "task_id": task["id"],
                "target_agent": "antigravity",
                "target_display_name": "Antigravity",
                "provider": "antigravity",
                "reason": "owned_in_progress_dispatch",
                "message": "replay repair",
                "metadata": {"mode": "execution", "task": task},
            }
        else:
            replay_source = {**replay_source, "event_id": "replay"}
        enqueue_event(self.config, replay_source)
        state = load_runtime_state(self.config)
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 2)

    def test_owner_verification_deferred_rotation_delivers_second_time_then_stops(self) -> None:
        task, bus = self._verification_task()
        self._write_board(task)
        Path(self.config["paths"]["github_bus_state"]).write_text(json.dumps(bus), encoding="utf-8")
        state = load_runtime_state(self.config)
        supervisor.dispatch_ready_tasks(self.config, state, provider_report={"providers": {}})
        supervisor.process_queue(self.config, state, {"providers": {}})
        save_runtime_state(self.config, state)
        self.assertEqual(self.adapter.deliver.call_count, 1)
        first_event = supervisor.load_event_queue(self.config)[0]
        event_key = first_event["event_key"]
        self.assertEqual(
            state["ready_dispatcher"]["owner_verifications"][task["id"]]["keys"],
            [event_key],
        )

        # Simulate primary model quota exhaustion and worker exit.
        self.log_paths["antigravity-run-1"].write_text(
            "RESOURCE_EXHAUSTED: quota exceeded, Resets in 2h\n", encoding="utf-8"
        )
        self.alive_pids.discard(self.pids["antigravity-run-1"])

        self._run_once()
        state = load_runtime_state(self.config)
        events = self._activity_events()
        self.assertEqual(self.adapter.deliver.call_count, 2)
        self.assertEqual(state["workers"]["antigravity-run-1"]["status"], "rotated")
        self.assertEqual(
            state["workers"]["antigravity-run-1"].get("rotation_redispatch_run_id"),
            "antigravity-run-2",
        )
        self.assertEqual(
            state["workers"]["antigravity-run-2"].get("parent_run_id"),
            "antigravity-run-1",
        )
        self.assertTrue(
            any(e.get("type") == "antigravity_rotation_redispatch" for e in events),
            events,
        )
        self.assertFalse(
            any(
                e.get("type") == "wake_skipped"
                and "Owner already received this candidate verification." in str(e.get("message") or "")
                for e in events
            ),
            events,
        )
        self.assertEqual(
            state["ready_dispatcher"]["owner_verifications"][task["id"]]["keys"],
            [event_key],
        )

        # After the rotated worker finishes, neither repeated ticks nor a replay event redelivers.
        self.alive_pids.discard(self.pids["antigravity-run-2"])
        self._run_once()
        self._run_once()
        enqueue_event(self.config, {**first_event, "event_id": "replay"})
        state = load_runtime_state(self.config)
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 2)

    def test_deferred_rotation_waiting_capacity_and_pause_resume_and_stale_guard(self) -> None:
        from control_plane.infra.runtime_repo import _rebuild_queue_records

        # Case A: candidate_ci_repair rotation deferred into waiting_capacity by memory cap,
        # survives reconcile/prune/rebuild, then redelivers once capacity clears.
        repair = self._repair_task()
        self._write_board(repair)
        state = load_runtime_state(self.config)
        supervisor.dispatch_ready_tasks(self.config, state, provider_report={"providers": {}})
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 1)
        repair_event = supervisor.load_event_queue(self.config)[0]
        event_id = repair_event["event_id"]

        state["resource_guard"] = {"worker_memory_current_bytes": 3 * 1024 ** 3}
        self.alive_pids.discard(self.pids["antigravity-run-1"])
        handled = supervisor.maybe_rotate_antigravity_lane(
            self.config,
            state,
            {"providers": {}},
            state["workers"]["antigravity-run-1"],
            {"kind": "quota_terminal"},
            "RESOURCE_EXHAUSTED: quota exceeded",
            authorized=True,
            allow_launch=True,
        )
        self.assertTrue(handled)
        self.assertEqual(state["queue"]["events"][event_id]["status"], "waiting_capacity")
        supervisor.reconcile_queue_records(self.config, state)
        supervisor.prune_event_queue(self.config, state)
        _rebuild_queue_records(state, supervisor.load_event_queue(self.config))
        self.assertEqual(state["queue"]["events"][event_id]["status"], "waiting_capacity")

        state["resource_guard"]["worker_memory_current_bytes"] = 512 * 1024 ** 2
        state["queue"]["events"][event_id]["next_retry_at"] = "2026-01-01T00:00:00Z"
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 2)
        self.assertEqual(
            state["workers"]["antigravity-run-1"].get("rotation_redispatch_run_id"),
            "antigravity-run-2",
        )
        self.alive_pids.discard(self.pids["antigravity-run-2"])
        supervisor.reconcile_queue_records(self.config, state)
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 2)

        # Case B: owner_verification rotation deferred to queued, held by provider_pauses
        # into waiting_capacity, then redelivers once pause clears and stops.
        Path(self.config["paths"]["event_queue"]).write_text("", encoding="utf-8")
        Path(self.config["paths"]["antigravity_rotation"]).write_text("{}", encoding="utf-8")
        save_runtime_state(self.config, {"workers": {}, "queue": {"events": {}}})
        self.deliver_calls.clear()
        self.adapter.deliver.reset_mock()
        verify, bus = self._verification_task()
        self._write_board(verify)
        Path(self.config["paths"]["github_bus_state"]).write_text(json.dumps(bus), encoding="utf-8")
        state = load_runtime_state(self.config)
        supervisor.dispatch_ready_tasks(self.config, state, provider_report={"providers": {}})
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 1)
        verify_event = supervisor.load_event_queue(self.config)[0]
        v_event_id = verify_event["event_id"]

        self.alive_pids.discard(self.pids["antigravity-run-1"])
        handled = supervisor.maybe_rotate_antigravity_lane(
            self.config,
            state,
            {"providers": {}},
            state["workers"]["antigravity-run-1"],
            {"kind": "quota_terminal"},
            "RESOURCE_EXHAUSTED: quota exceeded",
            authorized=True,
            allow_launch=False,
        )
        self.assertTrue(handled)
        self.assertEqual(state["queue"]["events"][v_event_id]["status"], "queued")

        supervisor.pause_provider(state, "antigravity", "maintenance", kind="capacity", reset_seconds=600)
        save_runtime_state(self.config, state)
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 1)
        self.assertEqual(state["queue"]["events"][v_event_id]["status"], "waiting_capacity")

        supervisor.clear_provider_pause(state, "antigravity")
        state["queue"]["events"][v_event_id]["next_retry_at"] = "2026-01-01T00:00:00Z"
        save_runtime_state(self.config, state)
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 2)
        self.assertEqual(
            state["workers"]["antigravity-run-1"].get("rotation_redispatch_run_id"),
            "antigravity-run-2",
        )
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 2)

        # Case C: stale task change still skips a waiting_capacity rotation event,
        # and an active sibling lease still holds it without delivering.
        Path(self.config["paths"]["event_queue"]).write_text("", encoding="utf-8")
        Path(self.config["paths"]["antigravity_rotation"]).write_text("{}", encoding="utf-8")
        save_runtime_state(self.config, {"workers": {}, "queue": {"events": {}}})
        self.deliver_calls.clear()
        self.adapter.deliver.reset_mock()
        stale_repair = self._repair_task()
        self._write_board(stale_repair)
        state = load_runtime_state(self.config)
        supervisor.dispatch_ready_tasks(self.config, state, provider_report={"providers": {}})
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 1)
        s_event_id = supervisor.load_event_queue(self.config)[0]["event_id"]
        self.alive_pids.discard(self.pids["antigravity-run-1"])
        supervisor.maybe_rotate_antigravity_lane(
            self.config,
            state,
            {"providers": {}},
            state["workers"]["antigravity-run-1"],
            {"kind": "quota_terminal"},
            "RESOURCE_EXHAUSTED: quota exceeded",
            authorized=True,
            allow_launch=False,
        )
        state["queue"]["events"][s_event_id]["status"] = "waiting_capacity"
        state["queue"]["events"][s_event_id]["next_retry_at"] = "2026-01-01T00:00:00Z"
        state["workers"]["active-lease"] = {
            "run_id": "active-lease",
            "task_id": stale_repair["id"],
            "agent_id": "codex",
            "provider": "codex",
            "status": "running",
        }
        save_runtime_state(self.config, state)
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 1)
        self.assertEqual(state["queue"]["events"][s_event_id]["status"], "waiting_capacity")

        state["workers"].pop("active-lease", None)
        state["queue"]["events"][s_event_id]["next_retry_at"] = "2026-01-01T00:00:00Z"
        drifted = {**stale_repair, "candidate_sha": "f" * 40}
        self._write_board(drifted)
        save_runtime_state(self.config, state)
        supervisor.process_queue(self.config, state, {"providers": {}})
        self.assertEqual(self.adapter.deliver.call_count, 1)
        self.assertEqual(state["queue"]["events"][s_event_id]["status"], "completed")
        self.assertEqual(state["queue"]["events"][s_event_id].get("skip_reason"), "stale_dispatch_event")


if __name__ == "__main__":
    unittest.main()
