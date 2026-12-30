from __future__ import annotations

import contextvars
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping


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
    # The tick returned. Says nothing about GitHub: the bus reports a skipped or
    # offline sync the same way as a successful one.
    FINALIZE = "finalize"


# Only the supervisor maintains these. Everything else in runtime state, such as
# provider and dispatch pauses, can be edited by another process during a slow call.
SUPERVISOR_OWNED_STATE = frozenset(
    {"supervisor", "workers", "queue", "disk_guard", "resource_guard", "maintenance"}
)
# Operators edit these while a tick runs. When both sides set the same entry, the
# operator's hold wins over the pause this tick derived.
PAUSE_STATE = frozenset({"provider_pauses", "dispatch_pauses"})
_HYDRATED_PAUSE_FIELDS = frozenset({"resume_at", "resume_at_source"})
_WATCHER_INIT_STATE = frozenset(
    {"initialized_at", "last_scan_at", "watcher", "pending_handoff_keys", "seen_event_keys"}
)

_MISSING: Any = object()


def _noop_lock(_config: dict[str, Any]) -> Any:
    return nullcontext()


def _no_github_skip_reason(_config: dict[str, Any]) -> str | None:
    return None


def _noop_bool(*_args: Any, **_kwargs: Any) -> bool:
    return False


def _pauses_by_identity(pauses: Any) -> dict[tuple[str, ...], Any]:
    """Key a pause list as upsert_dispatch_pause does, keeping duplicates apart."""
    keyed: dict[tuple[str, ...], Any] = {}
    for pause in pauses if isinstance(pauses, list) else []:
        fields = pause if isinstance(pause, dict) else {}
        key = tuple(
            str(fields.get(name) or "") for name in ("task_id", "worker_run_id", "provider")
        )
        while key in keyed:
            key += ("",)
        keyed[key] = pause
    return keyed


def _is_provider_pause_enrichment(before: Any, ours: Any) -> bool:
    """True when ``ours`` only hydrated reason-hint fields on ``before``."""
    if not (isinstance(before, dict) and isinstance(ours, dict)):
        return False
    for key in set(before) | set(ours):
        if key in _HYDRATED_PAUSE_FIELDS:
            continue
        if before.get(key) != ours.get(key):
            return False
    return before.get("resume_at") is None and ours.get("resume_at_source") == "reason_hint"


def _is_empty_reset_state(fresh: Mapping[str, Any]) -> bool:
    supervisor = fresh.get("supervisor") if isinstance(fresh.get("supervisor"), Mapping) else {}
    return (
        not fresh.get("initialized_at")
        and not fresh.get("last_scan_at")
        and not supervisor.get("pid")
        and not supervisor.get("last_heartbeat_at")
        and not fresh.get("workers")
        and not fresh.get("provider_pauses")
        and not fresh.get("dispatch_pauses")
    )


def _merge_entries(
    base: Mapping[Any, Any],
    mine: Mapping[Any, Any],
    theirs: Mapping[Any, Any],
    *,
    prefer_theirs: bool,
    enrichment_only: Callable[[Any, Any], bool] | None = None,
) -> dict[Any, Any]:
    """Three-way merge, one entry at a time. An absent entry is a removal."""
    merged: dict[Any, Any] = {}
    for key in dict.fromkeys([*mine, *theirs]):
        before = base.get(key, _MISSING)
        ours = mine.get(key, _MISSING)
        other = theirs.get(key, _MISSING)
        if ours == before:
            value = other
        elif prefer_theirs and other != before:
            if other is not _MISSING:
                value = other
            elif enrichment_only is not None and before is not _MISSING and enrichment_only(before, ours):
                value = _MISSING
            else:
                value = ours
        else:
            value = ours
        if value is not _MISSING:
            merged[key] = value
    return merged


class TickState:
    """One tick's working copy of the state file, reconciled with other writers.

    ``data`` keeps its identity for the whole tick, because every port mutates it.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        # Records this tick has held. One that is on disk but no longer in memory
        # was retired here, and an older snapshot must not bring it back.
        self._held: tuple[set[str], set[str]] = (set(), set())
        self.mark_synced(data)

    def _ledgers(self, state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            state.setdefault("workers", {}),
            state.setdefault("queue", {}).setdefault("events", {}),
        )

    def mark_synced(self, on_disk: dict[str, Any]) -> None:
        self._base = deepcopy(
            {k: v for k, v in on_disk.items() if k not in SUPERVISOR_OWNED_STATE}
        )
        for held, ledger in zip(self._held, self._ledgers(self.data)):
            held.update(ledger)

    def absorb(self, fresh: dict[str, Any]) -> None:
        """Take what other processes added or removed since the last sync."""
        pre_init_snapshot = bool(
            self._base.get("initialized_at") and not fresh.get("initialized_at")
        )
        if pre_init_snapshot and _is_empty_reset_state(fresh):
            return  # the file was reset; memory is the only copy left
        for key in dict.fromkeys([*self._base, *fresh]):
            if key in SUPERVISOR_OWNED_STATE:
                continue
            if pre_init_snapshot and key in _WATCHER_INIT_STATE:
                continue
            before = self._base.get(key, _MISSING)
            theirs = fresh.get(key, _MISSING)
            if theirs == before:
                continue
            mine = self.data.get(key, _MISSING)
            if theirs is _MISSING:
                if mine == before:
                    self.data.pop(key, None)
                continue
            prefer_theirs = key in PAUSE_STATE
            if key == "dispatch_pauses":
                merged = _merge_entries(
                    _pauses_by_identity(before),
                    _pauses_by_identity(mine),
                    _pauses_by_identity(theirs),
                    prefer_theirs=prefer_theirs,
                )
                self.data[key] = deepcopy(list(merged.values()))
            elif isinstance(mine, dict) and isinstance(theirs, dict):
                self.data[key] = deepcopy(
                    _merge_entries(
                        before if isinstance(before, dict) else {},
                        mine,
                        theirs,
                        prefer_theirs=prefer_theirs,
                        enrichment_only=(
                            _is_provider_pause_enrichment if key == "provider_pauses" else None
                        ),
                    )
                )
            elif mine == before:
                self.data[key] = deepcopy(theirs)
        ledgers = zip(self._held, self._ledgers(self.data), self._ledgers(fresh))
        for held, mine, theirs in ledgers:
            # The supervisor's own record is authoritative; only adopt new ones.
            for key, record in theirs.items():
                if key not in mine and key not in held:
                    mine[key] = deepcopy(record)
        self.mark_synced(fresh)
        if pre_init_snapshot:
            for key in _WATCHER_INIT_STATE:
                if key in self.data:
                    self._base[key] = deepcopy(self.data[key])


class _CommitFailed(Exception):
    """The state file cannot be written, so nothing slow may start."""


# State a tick could not write, kept for the next tick in this process: it holds
# the only record of workers that tick launched.
_UNSAVED: dict[str, TickState] = {}


def peek_unsaved_tick_state(config: dict[str, Any]) -> TickState | None:
    """Return buffered unsaved tick state for ``config`` without removing it."""
    state_file = str((config.get("paths") or {}).get("state_file") or "")
    return _UNSAVED.get(state_file) if state_file else None


def pop_unsaved_tick_state(config: dict[str, Any]) -> TickState | None:
    """Remove and return buffered unsaved tick state for ``config``."""
    state_file = str((config.get("paths") or {}).get("state_file") or "")
    return _UNSAVED.pop(state_file, None) if state_file else None

_ACTIVE_TICK_CONTEXT: contextvars.ContextVar[
    tuple[
        dict[str, Any],
        TickState,
        Callable[[dict[str, Any]], dict[str, Any]],
        Callable[[dict[str, Any]], Any],
    ]
    | None
] = contextvars.ContextVar("supervisor_active_tick_context", default=None)


def refresh_active_tick_state(config: dict[str, Any], state: dict[str, Any]) -> bool:
    """Briefly lock, reload, and absorb external updates into the active tick state."""
    ctx = _ACTIVE_TICK_CONTEXT.get()
    if ctx is None:
        return False
    active_state, work, load_fn, lock_fn = ctx
    if active_state is not state:
        return False
    try:
        with lock_fn(config):
            work.absorb(load_fn(config))
    except (OSError, ValueError):
        return True
    return True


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
    runtime_state_lock: Callable[[dict[str, Any]], Any] = _noop_lock
    github_sync_skip_reason: Callable[[dict[str, Any]], str | None] = _no_github_skip_reason
    process_deferred_reassignments: Callable[..., bool] = _noop_bool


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
        fresh = self.ports.load_runtime_state(config)
        state_file = str((config.get("paths") or {}).get("state_file") or "")
        carried = _UNSAVED.pop(state_file, None) if state_file else None
        if carried is not None:
            carried.absorb(fresh)
        work = carried or TickState(fresh)
        state = work.data
        previous_heartbeat = state.setdefault("supervisor", {}).get("last_heartbeat_at")
        self._begin(state)
        ctx_token = _ACTIVE_TICK_CONTEXT.set(
            (state, work, self.ports.load_runtime_state, self.ports.runtime_state_lock)
        )
        try:
            changed, plan, provider_report = self._run_stages(config, options, work)
        except _CommitFailed as exc:
            # Not raised: the loop stops for good after repeated failed ticks, and
            # a full disk needs it alive to keep reclaiming space.
            plan = build_tick_plan(state["supervisor"].get("focus_mode"))
            if not self._record_failure(config, work, exc, quiet=options.quiet):
                if state_file:
                    _UNSAVED[state_file] = work
                if carried is None:
                    self._log_unsaved(config, exc)
            return TickResult(True, False, plan.focus_mode, plan.phases)
        except BaseException as exc:
            # Includes SupervisorShutdown: its handler reloads this file, and must
            # find the workers this tick already launched or finished.
            if not self._record_failure(config, work, exc, quiet=options.quiet):
                if state_file:
                    _UNSAVED[state_file] = work
            raise
        finally:
            _ACTIVE_TICK_CONTEXT.reset(ctx_token)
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
        work: TickState,
    ) -> tuple[bool, TickPlan, dict[str, Any]]:
        state = work.data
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
        self._stamp(state, focus_mode)
        if self.ports.prune_stale_approvals(config):
            changed = True

        if options.watch:
            # The scan updates memory only; the first commit writes it together
            # with reaped workers and heartbeat under the shared state lock.
            changed = self.ports.run_scan(
                config,
                state,
                replay=options.replay,
            ) or changed

        # Reap exited workers and commit heartbeat before slow provider probes,
        # disk/worktree maintenance, retries, or any worker spawn.
        changed = self.ports.poll_workers(config, state, None, allow_launch=False) or changed
        changed = self.ports.reconcile_queue_records(config, state) or changed
        changed = self.ports.prune_event_queue(config, state) or changed
        changed = self.ports.prune_failure_streaks(state, status) or changed
        self._commit(
            config,
            work,
            focus_mode,
            completed=TickStage.RECONCILE,
            active=TickStage.DISPATCH,
            quiet=options.quiet,
        )

        provider_report = self.ports.load_provider_report(config)
        self._refresh(config, work, quiet=options.quiet)
        # Apply expiry once to the state that will actually be dispatched.
        changed = bool(self.ports.expire_provider_pauses(config, state, provider_report)) or changed
        changed = self.ports.process_deferred_reassignments(config, state, provider_report) or changed

        status = self.ports.load_status(config)
        changed = self.ports.prune_completed_dispatch_pauses(
            state, status, config=config, provider_report=provider_report
        ) or changed
        changed = self.ports.prune_unmatched_provider_pauses(
            config, config, state, provider_report
        ) or changed
        changed = self.ports.maintain_disk_guard(config, state) or changed
        changed = self.ports.cleanup_inactive_worker_worktrees(config, state) or changed
        self._refresh(config, work, quiet=options.quiet)
        changed = self.ports.refresh_chair_review_state(
            config, state, provider_report
        ) or changed

        status = self.ports.load_status(config)
        plan = build_tick_plan(self.ports.desired_focus_mode(status))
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
                changed = self._finalize(
                    config, work, plan.focus_mode, changed, quiet=options.quiet
                )
        return changed, plan, provider_report

    def _finalize(
        self,
        config: dict[str, Any],
        work: TickState,
        focus_mode: str,
        changed: bool,
        *,
        quiet: bool,
    ) -> bool:
        state = work.data
        self.ports.trim_worker_history(
            state, int(config.get("supervisor", {}).get("max_worker_history", 200))
        )
        self.ports.trim_seen_events(
            state, int(config.get("watcher", {}).get("max_seen_events", 2000))
        )
        bus_enabled = bool((config.get("github_bus") or {}).get("enabled", False))
        committed_before_sync = False

        def commit_before_sync() -> None:
            nonlocal committed_before_sync
            if committed_before_sync:
                return
            committed_before_sync = True
            self._commit(
                config,
                work,
                focus_mode,
                completed=TickStage.DISPATCH,
                active=TickStage.GITHUB_SYNC,
                quiet=quiet,
            )

        if bus_enabled and getattr(self.ports.sync_github_bus, "_accepts_before_sync", False):
            raw_sync = self.ports.sync_github_bus(config, state, before_sync=commit_before_sync)
        else:
            skip_reason = (
                self.ports.github_sync_skip_reason(config) if bus_enabled else "disabled"
            )
            if bus_enabled and skip_reason is None:
                # Skip this extra write when the bus is disabled, in backoff, or
                # inside its poll interval so idle ticks only write twice.
                commit_before_sync()
            raw_sync = self.ports.sync_github_bus(config, state)
        sync_at = self.ports.utc_now()
        if hasattr(raw_sync, "status"):
            sync_changed = bool(raw_sync.changed)
            sync_status = str(raw_sync.status)
            sync_reason = getattr(raw_sync, "reason", None)
            sync_error = getattr(raw_sync, "error", None)
        else:
            sync_changed = bool(raw_sync)
            sync_status = "succeeded" if bus_enabled else "disabled"
            sync_reason = None if bus_enabled else "disabled"
            sync_error = None
        changed = sync_changed or changed
        sync_record: dict[str, Any] = {"status": sync_status, "at": sync_at}
        if sync_reason:
            sync_record["reason"] = sync_reason
        if sync_error:
            sync_record["error"] = str(sync_error)[:240]
        if sync_status == "succeeded":
            sync_record["changed"] = sync_changed
        tick = work.data["supervisor"]["tick"]
        tick["github_sync"] = sync_record
        if sync_status == "succeeded":
            tick["last_github_sync_at"] = sync_at
        self._commit(
            config,
            work,
            focus_mode,
            completed=TickStage.FINALIZE,
            active=None,
            quiet=quiet,
        )
        return changed

    def _begin(self, state: dict[str, Any]) -> None:
        """Mark this tick before anything can fail, in the last known mode."""
        focus_mode = build_tick_plan(state["supervisor"].get("focus_mode")).focus_mode
        started_at = self._stamp(state, focus_mode)
        state["supervisor"].setdefault("tick", {}).update(
            started_at=started_at, active_stage=TickStage.RECONCILE.value
        )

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
        work: TickState,
        focus_mode: str,
        *,
        completed: TickStage,
        active: TickStage | None,
        quiet: bool,
    ) -> None:
        """Persist a finished stage before the next one gets a chance to block.

        Raises when the file stays unwritable after one disk reclaim.
        """
        tick = work.data["supervisor"]["tick"]
        previous = dict(tick)

        def apply_stage() -> None:
            completed_at = self._stamp(work.data, focus_mode)
            tick.update(
                completed_stage=completed.value,
                completed_stage_at=completed_at,
                active_stage=active.value if active else None,
            )
            if active is None:
                tick["completed_at"] = completed_at

        try:
            self._store(config, work, prepare_write=apply_stage)
            return
        except (OSError, ValueError) as exc:
            tick.clear()
            tick.update(previous)
            self.ports.console_log(f"unable to save runtime state: {exc}", quiet=quiet)
        try:
            self.ports.maintain_disk_guard(config, work.data)
        except Exception as exc:  # noqa: BLE001 - the retry below decides
            self.ports.console_log(
                f"disk reclaim failed: {type(exc).__name__}: {exc}", quiet=quiet
            )
        try:
            self._store(config, work, prepare_write=apply_stage)
        except (OSError, ValueError) as exc:
            # The stage did not become durable, so it is still the active one.
            tick.clear()
            tick.update(previous)
            raise _CommitFailed(f"{type(exc).__name__}: {exc}") from exc

    def _store(
        self,
        config: dict[str, Any],
        work: TickState,
        *,
        prepare_write: Callable[[], None] | None = None,
    ) -> None:
        """Merge with what is on disk now, then write. Holds no slow work."""
        with self.ports.runtime_state_lock(config):
            work.absorb(self.ports.load_runtime_state(config))
            if prepare_write is not None:
                prepare_write()
            self.ports.save_runtime_state(config, work.data)
            work.mark_synced(work.data)

    def _refresh(self, config: dict[str, Any], work: TickState, *, quiet: bool) -> None:
        """Pick up pauses other processes changed during a slow call."""
        try:
            work.absorb(self.ports.load_runtime_state(config))
        except (OSError, ValueError) as exc:
            # Memory still holds everything; the next commit merges again.
            self.ports.console_log(
                f"unable to reload runtime state: {type(exc).__name__}: {exc}",
                quiet=quiet,
            )

    def _record_failure(
        self,
        config: dict[str, Any],
        work: TickState,
        exc: BaseException,
        *,
        quiet: bool,
    ) -> bool:
        """Persist where the tick stopped, without masking why it stopped."""
        try:
            tick = work.data["supervisor"]["tick"]
            failed_stage = tick.get("active_stage")
            error_text = f"{type(exc).__name__}: {exc}"[:240]
            tick["last_failure"] = {
                "stage": failed_stage,
                "failed_at": self.ports.utc_now(),
                "error": error_text,
            }
            tick["active_stage"] = None

            def apply_failure() -> None:
                failed_at = self.ports.utc_now()
                tick["last_failure"] = {
                    "stage": failed_stage,
                    "failed_at": failed_at,
                    "error": error_text,
                }
                tick["active_stage"] = None
                focus_mode = build_tick_plan(
                    work.data.get("supervisor", {}).get("focus_mode")
                ).focus_mode
                self.ports.update_mode_metadata(
                    work.data,
                    focus_mode=focus_mode,
                    heartbeat_at=failed_at,
                )

            self._store(config, work, prepare_write=apply_failure)
        except Exception as save_exc:  # noqa: BLE001
            self.ports.console_log(
                f"unable to record tick failure: {type(save_exc).__name__}: {save_exc}",
                quiet=quiet,
            )
            return False
        return True

    def _log_unsaved(self, config: dict[str, Any], exc: BaseException) -> None:
        try:
            self.ports.write_activity_log(
                config,
                {
                    "type": "supervisor_state_unsaved",
                    "message": f"Tick stopped before its next slow stage: {exc}",
                },
            )
        except Exception:  # noqa: BLE001 - the same disk may refuse this too
            pass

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
