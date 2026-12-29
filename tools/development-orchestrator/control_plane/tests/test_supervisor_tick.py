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

from control_plane.infra.queue_repo import enqueue_event
from control_plane.infra.runtime_repo import load_runtime_state, save_runtime_state
from control_plane.runtime import supervisor_runtime as supervisor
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
        self.assertLess(calls.index("scan"), calls.index("expire_pauses"))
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
        self.assertLess(saves[0], calls.index("disk_guard"))
        self.assertLess(calls.index("process_queue"), saves[1])
        self.assertLess(saves[1], calls.index("github_sync"))
        self.assertLess(calls.index("github_sync"), saves[2])
        self.assertLess(saves[2], calls.index("refresh_summary"))
        ordered = [
            "migrate_candidate",
            "poll_workers",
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


class PersistedTickProgressTests(unittest.TestCase):
    """What another process can read from state.json while a tick is still inside
    a slow call. Runs the shipped run_once and state repository; only the clock
    and the calls named in each test are replaced."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config, _ = write_config(Path(tmp.name))
        self.state_path = Path(self.config["paths"]["state_file"])
        self.now = datetime(2027, 1, 1, tzinfo=timezone.utc)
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
        for port in ("cleanup_inactive_worker_worktrees", "sync_github_bus"):
            for name, ending in self.endings():
                with self.subTest(during=port, ending=name):
                    self.setUp()
                    stale = load_runtime_state(self.config)

                    def slow(*_args: Any) -> bool:
                        # Loaded before this tick reaped "exited".
                        stale["workers"]["other"] = worker_record(
                            "other", "T-HELD", self.alive.pid
                        )
                        save_runtime_state(self.config, stale)
                        if ending is not None:
                            raise ending
                        return False

                    self.run_to(ending, watch=False, **{port: slow})
                    workers = self.on_disk()["workers"]
                    self.assertEqual(workers["other"]["status"], "running")
                    self.assertEqual(workers["alive"]["status"], "running")
                    self.assertEqual(workers["exited"]["status"], "completed")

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


if __name__ == "__main__":
    unittest.main()
