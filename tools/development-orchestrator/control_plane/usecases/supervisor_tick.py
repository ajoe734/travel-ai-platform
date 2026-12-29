from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable


class TickPhase(str, Enum):
    RECONCILE = "reconcile"
    PLANNING = "planning"
    EXECUTION = "execution"
    DELIVERY = "delivery"
    FINALIZE = "finalize"


class TickStage(str, Enum):
    """Persisted progress of one tick, split where a slow call can block it."""

    RECONCILE = "reconcile"
    # Local worktree work: disk/worktree upkeep, planning, launching workers.
    DISPATCH = "dispatch"
    GITHUB_SYNC = "github_sync"


# Only the supervisor maintains these. Everything else in runtime state, such as
# provider and dispatch pauses, can be edited by another process during a slow call.
SUPERVISOR_OWNED_STATE = frozenset(
    {"supervisor", "workers", "queue", "disk_guard", "resource_guard", "maintenance"}
)


@dataclass(frozen=True)
class TickPlan:
    focus_mode: str
    phases: tuple[TickPhase, ...]


@dataclass(frozen=True)
class SupervisorTickOptions:
    watch: bool
    replay: bool = False
    quiet: bool = False
    verbose: bool = False
    once: bool = False
    manage_pid_file: bool = True


@dataclass(frozen=True)
class TickResult:
    changed: bool
    saved: bool
    focus_mode: str
    phases: tuple[TickPhase, ...]


@dataclass(frozen=True)
class SupervisorTickPorts:
    utc_now: Callable[[], str]
    current_pid: Callable[[], int]
    notify: Callable[[str], None]
    load_runtime_state: Callable[[dict[str, Any]], dict[str, Any]]
    save_runtime_state: Callable[[dict[str, Any], dict[str, Any]], None]
    refresh_control_plane_summary: Callable[..., None]
    load_status: Callable[[dict[str, Any]], dict[str, Any]]
    load_provider_report: Callable[[dict[str, Any]], dict[str, Any]]
    safe_load_approval_state: Callable[[dict[str, Any]], dict[str, Any]]
    ensure_candidate_lifecycle_migration: Callable[[dict[str, Any], dict[str, Any]], bool]
    write_supervisor_pid: Callable[[dict[str, Any]], None]
    write_activity_log: Callable[[dict[str, Any], dict[str, Any]], None]
    console_log: Callable[..., None]
    desired_focus_mode: Callable[[dict[str, Any]], str]
    update_mode_metadata: Callable[..., None]
    reap_finished_children: Callable[[], int]
    maintain_disk_guard: Callable[[dict[str, Any], dict[str, Any]], bool]
    expire_provider_pauses: Callable[..., list[str]]
    prune_stale_approvals: Callable[[dict[str, Any]], int]
    run_scan: Callable[..., bool]
    poll_workers: Callable[..., bool]
    cleanup_inactive_worker_worktrees: Callable[[dict[str, Any], dict[str, Any]], bool]
    reconcile_queue_records: Callable[[dict[str, Any], dict[str, Any]], bool]
    prune_event_queue: Callable[[dict[str, Any], dict[str, Any]], bool]
    prune_completed_dispatch_pauses: Callable[..., bool]
    prune_unmatched_provider_pauses: Callable[..., bool]
    prune_failure_streaks: Callable[[dict[str, Any], dict[str, Any]], bool]
    refresh_chair_review_state: Callable[..., bool]
    ensure_planning_baton_dispatch: Callable[..., bool]
    queue_chair_review: Callable[..., bool]
    break_full_deadlock: Callable[..., bool]
    dispatch_ready_tasks: Callable[..., bool]
    process_queue: Callable[..., bool]
    sync_github_bus: Callable[[dict[str, Any], dict[str, Any]], bool]
    trim_worker_history: Callable[[dict[str, Any], int], None]
    trim_seen_events: Callable[[dict[str, Any], int], None]
    log_runtime_summary: Callable[..., None]


def build_tick_plan(focus_mode: str) -> TickPlan:
    mode = "planning" if str(focus_mode).strip().lower() == "planning" else "execution"
    mode_phase = TickPhase.PLANNING if mode == "planning" else TickPhase.EXECUTION
    return TickPlan(
        focus_mode=mode,
        phases=(
            TickPhase.RECONCILE,
            mode_phase,
            TickPhase.DELIVERY,
            TickPhase.FINALIZE,
        ),
    )


class SupervisorTickRunner:
    def __init__(self, ports: SupervisorTickPorts) -> None:
        self.ports = ports

    def run(
        self,
        config: dict[str, Any],
        options: SupervisorTickOptions,
    ) -> TickResult:
        state = self.ports.load_runtime_state(config)
        previous_heartbeat = state.get("supervisor", {}).get("last_heartbeat_at")
        try:
            changed, saved, plan, provider_report = self._run_stages(
                config, options, state
            )
        except BaseException as exc:
            # Includes SupervisorShutdown: its handler reloads this file, and must
            # find the workers this tick already launched or finished.
            self._record_failure(config, state, exc, quiet=options.quiet)
            raise
        if not saved:
            return TickResult(changed, False, plan.focus_mode, plan.phases)
        try:
            self.ports.refresh_control_plane_summary(
                config,
                state,
                provider_report,
            )
        except Exception as exc:
            try:
                self.ports.write_activity_log(
                    config,
                    {
                        "type": "control_plane_summary_refresh_failed",
                        "message": f"{type(exc).__name__}: {exc}",
                    },
                )
            except Exception:
                pass
        self.ports.log_runtime_summary(
            state,
            self.ports.safe_load_approval_state(config),
            changed=changed,
            quiet=options.quiet,
            verbose=options.verbose,
            previous_heartbeat=previous_heartbeat,
            warn_after_seconds=float(
                config.get("supervisor", {}).get(
                    "heartbeat_warn_after_seconds", 10.0
                )
            ),
            once=options.once,
        )
        return TickResult(changed, True, plan.focus_mode, plan.phases)

    def _run_stages(
        self,
        config: dict[str, Any],
        options: SupervisorTickOptions,
        state: dict[str, Any],
    ) -> tuple[bool, bool, TickPlan, dict[str, Any]]:
        changed = False
        reaped_children = self.ports.reap_finished_children()
        if reaped_children:
            changed = True
            self.ports.write_activity_log(
                config,
                {
                    "type": "worker_child_processes_reaped",
                    "message": (
                        f"Reaped {reaped_children} finished supervisor child process(es)."
                    ),
                    "count": reaped_children,
                },
            )
        if options.manage_pid_file:
            self.ports.write_supervisor_pid(config)

        status = self.ports.load_status(config)
        if self.ports.ensure_candidate_lifecycle_migration(config, status):
            changed = True
            status = self.ports.load_status(config)
        focus_mode = self.ports.desired_focus_mode(status)
        self.ports.notify("WATCHDOG=1")
        started_at = self._stamp(state, focus_mode)
        supervisor_state = state["supervisor"]
        supervisor_state.setdefault("tick", {}).update(
            started_at=started_at, active_stage=TickStage.RECONCILE.value
        )
        if self.ports.prune_stale_approvals(config):
            changed = True

        if options.watch:
            # The scan persists the state it is given, including the stamp above.
            changed = self.ports.run_scan(
                config,
                state,
                replay=options.replay,
            ) or changed
            state.update(self.ports.load_runtime_state(config))
            state["supervisor"] = supervisor_state

        provider_report = self.ports.load_provider_report(config)
        # Apply expiry once to the state that will actually be dispatched.
        changed = bool(self.ports.expire_provider_pauses(config, state, provider_report)) or changed

        status = self.ports.load_status(config)
        changed = self.ports.poll_workers(config, state, provider_report) or changed
        changed = self._reconcile_queue(config, state, status, provider_report, changed)
        committed = self._commit(
            config,
            state,
            focus_mode,
            completed=TickStage.RECONCILE,
            active=TickStage.DISPATCH,
            quiet=options.quiet,
        )

        try:
            changed = self.ports.maintain_disk_guard(config, state) or changed
            changed = self.ports.cleanup_inactive_worker_worktrees(config, state) or changed
        finally:
            if committed:
                self._adopt_external_updates(config, state, quiet=options.quiet)
        changed = self.ports.refresh_chair_review_state(
            config, state, provider_report
        ) or changed

        status = self.ports.load_status(config)
        plan = build_tick_plan(self.ports.desired_focus_mode(status))
        saved = False
        for phase in plan.phases[1:]:
            if phase == TickPhase.PLANNING:
                changed = self.ports.ensure_planning_baton_dispatch(
                    config, state, status
                ) or changed
            elif phase == TickPhase.EXECUTION:
                changed = self._execute_mode_work(
                    config, state, status, provider_report, changed
                )
            elif phase == TickPhase.DELIVERY:
                changed = self._deliver(config, state, provider_report, changed)
            elif phase == TickPhase.FINALIZE:
                status = self.ports.load_status(config)
                changed = self._reconcile_queue(config, state, status, provider_report, changed)
                changed, saved = self._finalize(
                    config, state, plan.focus_mode, changed, quiet=options.quiet
                )
        return changed, saved, plan, provider_report

    def _finalize(
        self,
        config: dict[str, Any],
        state: dict[str, Any],
        focus_mode: str,
        changed: bool,
        *,
        quiet: bool,
    ) -> tuple[bool, bool]:
        self.ports.trim_worker_history(
            state, int(config.get("supervisor", {}).get("max_worker_history", 200))
        )
        self.ports.trim_seen_events(
            state, int(config.get("watcher", {}).get("max_seen_events", 2000))
        )
        committed = self._commit(
            config,
            state,
            focus_mode,
            completed=TickStage.DISPATCH,
            active=TickStage.GITHUB_SYNC,
            quiet=quiet,
        )
        try:
            changed = self.ports.sync_github_bus(config, state) or changed
        finally:
            if committed:
                self._adopt_external_updates(config, state, quiet=quiet)
        saved = self._commit(
            config,
            state,
            focus_mode,
            completed=TickStage.GITHUB_SYNC,
            active=None,
            quiet=quiet,
        )
        return changed, saved

    def _stamp(self, state: dict[str, Any], focus_mode: str) -> str:
        heartbeat_at = self.ports.utc_now()
        supervisor_state = state.setdefault("supervisor", {})
        previous_pid = supervisor_state.get("pid")
        current_pid = self.ports.current_pid()
        supervisor_state["pid"] = current_pid
        supervisor_state["last_heartbeat_at"] = heartbeat_at
        supervisor_state["lifecycle"] = "running"
        if not supervisor_state.get("started_at") or previous_pid != current_pid:
            supervisor_state["started_at"] = heartbeat_at
        self.ports.update_mode_metadata(
            state,
            focus_mode=focus_mode,
            heartbeat_at=heartbeat_at,
        )
        return heartbeat_at

    def _commit(
        self,
        config: dict[str, Any],
        state: dict[str, Any],
        focus_mode: str,
        *,
        completed: TickStage,
        active: TickStage | None,
        quiet: bool,
    ) -> bool:
        """Persist a finished stage before the next one gets a chance to block."""
        completed_at = self._stamp(state, focus_mode)
        tick = state["supervisor"].setdefault("tick", {})
        tick.update(
            completed_stage=completed.value,
            completed_stage_at=completed_at,
            active_stage=active.value if active else None,
        )
        if active is None:
            tick["completed_at"] = completed_at
        try:
            self.ports.save_runtime_state(config, state)
        except OSError as exc:
            self.ports.console_log(f"unable to save runtime state: {exc}", quiet=quiet)
            return False
        return True

    def _adopt_external_updates(
        self, config: dict[str, Any], state: dict[str, Any], *, quiet: bool
    ) -> None:
        """Keep what other processes wrote while a slow call held this tick.

        Valid only right after a successful commit: until then the file is older
        than memory. An unreadable file leaves the committed copy in place.
        """
        try:
            fresh = self.ports.load_runtime_state(config)
        except Exception as exc:  # noqa: BLE001 - must not mask a slow call's own error
            self.ports.console_log(
                f"unable to reload runtime state: {type(exc).__name__}: {exc}",
                quiet=quiet,
            )
            return
        state.update(
            {
                key: value
                for key, value in fresh.items()
                if key not in SUPERVISOR_OWNED_STATE
            }
        )

    def _record_failure(
        self,
        config: dict[str, Any],
        state: dict[str, Any],
        exc: BaseException,
        *,
        quiet: bool,
    ) -> None:
        """Persist where the tick stopped, without masking why it stopped."""
        try:
            tick = state.setdefault("supervisor", {}).setdefault("tick", {})
            tick["last_failure"] = {
                "stage": tick.get("active_stage"),
                "failed_at": self.ports.utc_now(),
                "error": f"{type(exc).__name__}: {exc}"[:240],
            }
            tick["active_stage"] = None
            self.ports.save_runtime_state(config, state)
        except Exception as save_exc:  # noqa: BLE001
            self.ports.console_log(
                f"unable to record tick failure: {type(save_exc).__name__}: {save_exc}",
                quiet=quiet,
            )

    def _execute_mode_work(
        self,
        config: dict[str, Any],
        state: dict[str, Any],
        status: dict[str, Any],
        provider_report: dict[str, Any],
        changed: bool,
    ) -> bool:
        changed = self.ports.queue_chair_review(
            config, state, status, provider_report
        ) or changed
        changed = self.ports.break_full_deadlock(
            config, state, status, provider_report=provider_report
        ) or changed
        changed = self.ports.dispatch_ready_tasks(
            config, state, provider_report
        ) or changed
        return changed

    def _deliver(
        self,
        config: dict[str, Any],
        state: dict[str, Any],
        provider_report: dict[str, Any],
        changed: bool,
    ) -> bool:
        changed = self.ports.process_queue(config, state, provider_report) or changed
        return self.ports.poll_workers(config, state, provider_report) or changed

    def _reconcile_queue(
        self,
        config: dict[str, Any],
        state: dict[str, Any],
        status: dict[str, Any],
        provider_report: dict[str, Any],
        changed: bool,
    ) -> bool:
        changed = self.ports.reconcile_queue_records(config, state) or changed
        changed = self.ports.prune_event_queue(config, state) or changed
        changed = self.ports.prune_completed_dispatch_pauses(
            state, status, config=config, provider_report=provider_report
        ) or changed
        changed = self.ports.prune_unmatched_provider_pauses(
            config, config, state, provider_report
        ) or changed
        changed = self.ports.prune_failure_streaks(state, status) or changed
        return changed
