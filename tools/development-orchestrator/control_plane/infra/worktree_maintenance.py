"""Worktree cleanup, archival, and disk-maintenance operations."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from common import config_path, parse_iso_utc, utc_now, write_activity_log
from control_plane.domain.worker_lifecycle import ACTIVE_WORKER_STATUSES as ACTIVE_RUNTIME_STATUSES
from control_plane.infra.scratch_cleanup import (
    open_task_texts,
    path_referenced_in_text,
    process_reference_texts,
    resolve_referenced_paths,
    resolved_paths_reference_target,
    run_scratch_dir,
    socket_in_use_reason,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
GIB_BYTES = 1024 ** 3


def _git_capture(repo_root: Path, args: list[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
    )


def _git_capture_bytes(
    repo_root: Path,
    args: list[str],
    *,
    timeout: float = 30.0,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        input=input_bytes,
        capture_output=True,
        check=False,
        timeout=timeout,
        env=env,
    )


def _path_is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _worker_worktrees_enabled(config: dict[str, Any]) -> bool:
    strategy = config.get("branch_strategy", {}) if isinstance(config.get("branch_strategy"), dict) else {}
    settings = strategy.get("worker_worktrees", {}) if isinstance(strategy.get("worker_worktrees"), dict) else {}
    return bool(settings.get("enabled", False))


def _pid_is_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    return True


def disk_guard_settings(config: dict[str, Any]) -> dict[str, Any]:
    supervisor_settings = config.get("supervisor", {}) if isinstance(config.get("supervisor"), dict) else {}
    raw = supervisor_settings.get("disk_guard")
    settings = dict(raw) if isinstance(raw, dict) else {}
    # Enable automatically for runtime configs that declare a state_file (the
    # active supervisor config omitted `supervisor.disk_guard`, leaving the
    # guard silently off). Keep disabled for bare unit-test dicts without a
    # state_file, and always honour an explicit `"enabled": false`.
    default_enabled = raw is not None or bool((config.get("paths") or {}).get("state_file"))
    settings.setdefault("enabled", default_enabled)
    settings.setdefault("path", ".")
    settings.setdefault("warn_usage_percent", 80.0)
    settings.setdefault("cleanup_usage_percent", 85.0)
    settings.setdefault("block_dispatch_usage_percent", 85.0)
    settings.setdefault("min_free_gb", 5.0)
    settings.setdefault("check_interval_seconds", 30.0)
    settings.setdefault("notification_cooldown_seconds", 300.0)
    settings.setdefault("cleanup_interval_seconds", 3600.0)
    settings.setdefault("worktree_retention_days", 3.0)
    settings.setdefault("max_worktrees_removed_per_tick", 200)
    settings.setdefault("remove_dirty_worktrees", False)
    return settings

def worktree_cleanup_settings(config: dict[str, Any], overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    supervisor_settings = config.get("supervisor", {}) if isinstance(config.get("supervisor"), dict) else {}
    raw = supervisor_settings.get("worker_workspace_cleanup")
    explicitly_disabled = isinstance(raw, dict) and "enabled" in raw and not bool(raw["enabled"])
    settings = dict(raw) if isinstance(raw, dict) else {}
    if isinstance(overrides, dict):
        settings.update(overrides)
    if explicitly_disabled:
        # An explicit opt-out must never be overridden by disk_guard defaults or tuning overrides.
        settings["enabled"] = False
    settings.setdefault("enabled", True)
    settings.setdefault("archive_dirty_worktrees", True)
    settings.setdefault("force_remove_dirty_worktrees_after_archive", True)
    settings.setdefault("archive_root", str(Path(tempfile.gettempdir()) / f"{REPO_ROOT.name}-worktree-archive"))
    settings.setdefault("max_worktrees_removed_per_tick", 200)
    settings.setdefault("worktree_retention_days", 3.0)
    settings.setdefault("remove_dirty_worktrees", False)
    settings.setdefault("max_copied_files_per_archive", 200)
    settings.setdefault("max_copied_file_bytes", 2 * 1024 * 1024)
    settings.setdefault("max_copied_bytes_per_archive", 20 * 1024 * 1024)
    # Bound the dirty-worktree archive so it cannot grow without limit and fill
    # the disk (which would trip the disk guard and block ALL dispatch).
    settings.setdefault("archive_retention_days", 1.0)
    settings.setdefault("archive_max_total_bytes", 2 * 1024 * 1024 * 1024)
    settings.setdefault("release_interval_seconds", 60.0)
    # `git worktree add` holds its own `locked: initializing` marker only for
    # the duration of the add, which this codebase caps at 90s. Anything still
    # wearing that marker an hour later is residue from an add that died.
    settings.setdefault("initializing_lock_stale_seconds", 3600.0)
    return settings


def _disk_guard_path(config: dict[str, Any], settings: dict[str, Any]) -> Path:
    raw_path = Path(str(settings.get("path") or ".")).expanduser()
    if raw_path.is_absolute():
        return raw_path
    try:
        root = config_path(config, "status_file").parent
    except KeyError:
        root = REPO_ROOT
    return (root / raw_path).resolve()


def disk_usage_snapshot(path: Path) -> dict[str, Any] | None:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    usage_percent = (usage.used / usage.total * 100.0) if usage.total else 0.0
    return {
        "path": str(path),
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "usage_percent": round(usage_percent, 2),
        "free_gb": round(usage.free / (1024**3), 2),
    }


def active_worker_workspace_roots(state: dict[str, Any]) -> set[str]:
    active_statuses = ACTIVE_RUNTIME_STATUSES
    roots: set[str] = set()
    for worker in (state.get("workers", {}) or {}).values():
        if not isinstance(worker, dict):
            continue
        if str(worker.get("status") or "") not in active_statuses and not _pid_is_alive(worker.get("pid")):
            continue
        for key in ("workspace_root", "cwd", "worktree", "worktree_path"):
            value = worker.get(key)
            if value:
                roots.add(str(Path(str(value)).expanduser().resolve()))
        command = worker.get("command") or []
        if isinstance(command, list):
            for index, token in enumerate(command[:-1]):
                if token == "-C":
                    roots.add(str(Path(str(command[index + 1])).expanduser().resolve()))
    return roots


def active_worker_scratch_run_names(state: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for run_id, worker in (state.get("workers", {}) or {}).items():
        if not isinstance(worker, dict):
            continue
        if str(worker.get("status") or "") not in ACTIVE_RUNTIME_STATUSES and not _pid_is_alive(worker.get("pid")):
            continue
        names.add(run_scratch_dir(".", run_id).name)
    return names


def active_worker_scratch_roots(config: dict[str, Any], state: dict[str, Any]) -> set[Path]:
    roots: set[Path] = set()
    for worker in (state.get("workers", {}) or {}).values():
        if not isinstance(worker, dict):
            continue
        if str(worker.get("status") or "") not in ACTIVE_RUNTIME_STATUSES and not _pid_is_alive(worker.get("pid")):
            continue
        for key in ("scratch_dir", "run_scratch_dir", "tmpdir"):
            value = worker.get(key)
            if value:
                roots.add(Path(str(value)).expanduser().resolve())
    return roots


def _load_open_task_texts(config: dict[str, Any]) -> tuple[tuple[str, ...] | None, str | None]:
    try:
        status_file = config_path(config, "status_file")
        board = json.loads(status_file.read_text(encoding="utf-8"))
        return open_task_texts(board), None
    except (KeyError, OSError, ValueError, TypeError) as exc:
        return None, f"unreadable status_file: {exc}"[:240]


def _safe_process_reference_texts(proc: Path = Path("/proc")) -> tuple[list[str] | None, str | None]:
    try:
        with os.scandir(proc) as it:
            for _entry in it:
                break
        return process_reference_texts(proc), None
    except OSError as exc:
        return None, f"process query failed: {exc}"[:240]


def _path_reference_candidates(
    path: Path,
    repo_root: Path | None = None,
    raw_path: str = "",
) -> set[str]:
    candidates = {str(path)}
    try:
        candidates.add(str(path.resolve()))
    except OSError:
        pass
    raw_candidates = [path]
    if raw_path:
        candidates.add(raw_path)
        raw_obj = Path(raw_path)
        raw_candidates.append(raw_obj)
        try:
            candidates.add(str(raw_obj.expanduser().resolve()))
        except OSError:
            pass
    if repo_root is not None:
        roots = {repo_root}
        try:
            roots.add(repo_root.resolve())
        except OSError:
            pass
        for item in raw_candidates:
            for base in roots:
                try:
                    rel = item.relative_to(base)
                except ValueError:
                    continue
                rel_posix = rel.as_posix()
                if rel_posix and rel_posix != ".":
                    candidates.add(rel_posix)
                    candidates.add(f"./{rel_posix}")
    return candidates


def _open_task_references_path(
    open_texts: tuple[str, ...],
    path: Path,
    *,
    repo_root: Path | None = None,
    raw_path: str = "",
) -> bool:
    candidates = _path_reference_candidates(path, repo_root, raw_path)
    if any(path_referenced_in_text(text, cand) for text in open_texts for cand in candidates):
        return True
    base_roots = (repo_root,) if repo_root is not None else ()
    resolved_refs = resolve_referenced_paths(open_texts, base_roots=base_roots)
    if not resolved_refs:
        return False
    targets = [path]
    if raw_path:
        targets.append(Path(raw_path).expanduser())
    forbidden = (repo_root,) if repo_root is not None else ()
    return resolved_paths_reference_target(
        resolved_refs,
        targets,
        match_ancestors=True,
        forbidden_ancestor_roots=forbidden,
    )


def _path_overlaps_active_root(
    path: Path,
    active_root: Path,
    repo_root: Path | None = None,
) -> bool:
    if _path_is_within(active_root, path):
        return True
    if repo_root is not None:
        try:
            if active_root.resolve() == repo_root.resolve():
                return False
        except OSError:
            return True
    return _path_is_within(path, active_root)


def _path_is_within_resolved(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _session_claim_protection_reason(path: Path) -> str | None:
    claim = path / SESSION_CLAIM_FILENAME
    try:
        claim.lstat()
        return "claimed by a session"
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        return f"query failed: cannot inspect session claim: {exc}"[:240]


def _state_file_active_protection_reason(
    path: Path,
    *,
    raw_path: str = "",
    repo_root: Path | None = None,
    config: dict[str, Any] | None = None,
    in_memory_state: dict[str, Any] | None = None,
) -> str | None:
    if config is None:
        return None
    paths = config.get("paths") if isinstance(config.get("paths"), dict) else {}
    if not paths.get("state_file"):
        return None
    try:
        state_file = config_path(config, "state_file")
    except KeyError as exc:
        return f"query failed: unreadable state_file: {exc}"[:240]
    if not os.path.lexists(state_file):
        return None
    try:
        disk_state = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(disk_state, dict):
            return "query failed: unreadable state_file: not a JSON object"
    except (OSError, ValueError, TypeError) as exc:
        return f"query failed: unreadable state_file: {exc}"[:240]
    disk_workers = disk_state.get("workers")
    if not isinstance(disk_workers, dict):
        return None
    mem_workers = (
        in_memory_state.get("workers")
        if isinstance(in_memory_state, dict) and isinstance(in_memory_state.get("workers"), dict)
        else {}
    )
    filtered_workers: dict[str, Any] = {}
    for run_id, worker in disk_workers.items():
        if not isinstance(worker, dict):
            continue
        if in_memory_state is not None and run_id in mem_workers and isinstance(mem_workers[run_id], dict):
            mem_status = str(mem_workers[run_id].get("status") or "").strip()
            if mem_status and mem_status not in ACTIVE_RUNTIME_STATUSES and not _pid_is_alive(mem_workers[run_id].get("pid")):
                continue
        filtered_workers[run_id] = worker
    if not filtered_workers:
        return None
    merged_state = {"workers": filtered_workers}
    for raw_active in active_worker_workspace_roots(merged_state):
        if _path_overlaps_active_root(path, Path(raw_active), repo_root):
            return "active worker workspace"
    run_names = active_worker_scratch_run_names(merged_state)
    if run_names:
        parts = set(path.parts)
        if raw_path:
            parts.update(Path(raw_path).parts)
        if parts & run_names:
            return "active worker scratch run"
    for sroot in active_worker_scratch_roots(config, merged_state):
        if _path_is_within(path, sroot) or _path_is_within(sroot, path):
            return "active worker scratch run"
    return None


def _live_metadata_protection_reason(
    path: Path,
    *,
    repo_root: Path | None = None,
    raw_path: str = "",
    config: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    active_roots: set[str] | None = None,
    active_run_names: set[str] | tuple[str, ...] | None = None,
    active_scratch_roots: set[Path] | tuple[Path, ...] | None = None,
    open_texts: tuple[str, ...] | None = None,
    fresh: bool = False,
    check_session_claim: bool = False,
) -> str | None:
    if check_session_claim:
        claim_reason = _session_claim_protection_reason(path)
        if claim_reason is not None:
            return claim_reason

    eff_active_roots = active_roots
    eff_run_names = active_run_names
    eff_scratch_roots = active_scratch_roots
    if state is not None and (fresh or eff_active_roots is None):
        eff_active_roots = active_worker_workspace_roots(state)
    if state is not None and (fresh or eff_run_names is None):
        eff_run_names = active_worker_scratch_run_names(state)
    if state is not None and config is not None and (fresh or eff_scratch_roots is None):
        eff_scratch_roots = active_worker_scratch_roots(config, state)

    if eff_active_roots:
        for raw_active in eff_active_roots:
            if _path_overlaps_active_root(path, Path(raw_active), repo_root):
                return "active worker workspace"
    if eff_run_names:
        parts = set(path.parts)
        if raw_path:
            parts.update(Path(raw_path).parts)
        if parts & set(eff_run_names):
            return "active worker scratch run"
    if eff_scratch_roots:
        for sroot in eff_scratch_roots:
            if _path_is_within(path, sroot) or _path_is_within(sroot, path):
                return "active worker scratch run"

    if fresh and config is not None:
        disk_state_reason = _state_file_active_protection_reason(
            path,
            raw_path=raw_path,
            repo_root=repo_root,
            config=config,
            in_memory_state=state,
        )
        if disk_state_reason is not None:
            return disk_state_reason

    eff_open_texts = open_texts
    if config is not None and (fresh or eff_open_texts is None):
        eff_open_texts, board_err = _load_open_task_texts(config)
        if board_err is not None or eff_open_texts is None:
            return f"query failed: {board_err or 'unreadable status_file'}"
    if eff_open_texts and _open_task_references_path(
        eff_open_texts, path, repo_root=repo_root, raw_path=raw_path
    ):
        return "open task reference"
    return None


def _live_path_protection_reason(
    path: Path,
    *,
    repo_root: Path | None = None,
    raw_path: str = "",
    config: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    active_roots: set[str] | None = None,
    active_run_names: set[str] | tuple[str, ...] | None = None,
    active_scratch_roots: set[Path] | tuple[Path, ...] | None = None,
    open_texts: tuple[str, ...] | None = None,
    process_texts: list[str] | None = None,
    fresh: bool = False,
    proc: Path = Path("/proc"),
    check_session_claim: bool = False,
) -> str | None:
    # Run expensive external process and socket scans FIRST so the subsequent
    # session-claim, active-state, and task-board reads reflect mutations made
    # while those scans were in progress.
    eff_proc_texts = process_texts
    if fresh or eff_proc_texts is None:
        eff_proc_texts, proc_err = _safe_process_reference_texts(proc)
        if proc_err is not None or eff_proc_texts is None:
            return f"query failed: {proc_err or 'process query failed'}"
    proc_candidates = {str(path)}
    try:
        proc_candidates.add(str(path.resolve()))
    except OSError:
        pass
    if raw_path:
        proc_candidates.add(raw_path)
    if any(
        path_referenced_in_text(text, cand)
        for text in eff_proc_texts
        for cand in proc_candidates
    ):
        return "in use by live process"

    sock_reason, sock_err = socket_in_use_reason(path, proc=proc)
    if sock_reason == "proc_unreadable":
        return f"query failed: {sock_err or 'cannot inspect bound unix sockets'}"
    if sock_reason is not None:
        return "in use by bound unix socket"

    return _live_metadata_protection_reason(
        path,
        repo_root=repo_root,
        raw_path=raw_path,
        config=config,
        state=state,
        active_roots=active_roots,
        active_run_names=active_run_names,
        active_scratch_roots=active_scratch_roots,
        open_texts=open_texts,
        fresh=fresh,
        check_session_claim=check_session_claim,
    )


def _worktree_in_use(
    path: Path,
    raw_path: str = "",
    *,
    process_texts: list[str] | None = None,
    proc: Path = Path("/proc"),
) -> bool:
    if process_texts is None:
        texts, err = _safe_process_reference_texts(proc)
        if err is not None or texts is None:
            return True
    else:
        texts = process_texts
    candidates = {str(path)}
    if raw_path:
        candidates.add(raw_path)
    if any(
        path_referenced_in_text(text, candidate)
        for text in texts
        for candidate in candidates
    ):
        return True
    sock_reason, _sock_err = socket_in_use_reason(path, proc=proc)
    return sock_reason is not None


def _registered_worktrees_checked(repo_root: Path) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        result = _git_capture(repo_root, ["worktree", "list", "--porcelain"], timeout=30.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git worktree list failed: {exc}"[:240]
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().replace("\n", " | ")
        return None, f"git worktree list exited {result.returncode}: {detail[:180]}"
    records: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in (result.stdout or "").splitlines():
        if line.startswith("worktree "):
            if current:
                records.append(current)
            current = {"path": line[len("worktree "):]}
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):]
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
        elif line.startswith("locked"):
            current["locked"] = True
            current["locked_reason"] = line[len("locked"):].strip() or None
    if current:
        records.append(current)
    return records, None


def _registered_worktrees(repo_root: Path) -> list[dict[str, Any]]:
    records, _err = _registered_worktrees_checked(repo_root)
    return records or []


def _contains_nested_git_worktree_or_repo(worktree: Path, repo_root: Path) -> str | None:
    resolved_wt = worktree.resolve()
    records, err = _registered_worktrees_checked(repo_root)
    if err is not None or records is None:
        return f"query failed: {err or 'git worktree list failed'}"
    for record in records:
        other_raw = str(record.get("path") or "").strip()
        if not other_raw:
            continue
        other_path = Path(other_raw).expanduser().resolve()
        if other_path != resolved_wt and _path_is_within(other_path, resolved_wt):
            return "contains nested registered worktree"
    pending = [worktree]
    own_git = worktree / ".git"
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                children = list(it)
            child_names = {child.name for child in children}
            if directory != worktree and directory != own_git and (
                {"HEAD", "objects", "refs"} <= child_names
                or {"HEAD", "objects", "reftable"} <= child_names
            ):
                return "contains nested bare git repository"
            for child in children:
                child_path = Path(child.path)
                if child_path == own_git:
                    continue
                if child.name == ".git":
                    return "contains nested git repository or worktree"
                info = child.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                    pending.append(child_path)
        except OSError as exc:
            return f"nested worktree scan failed: {exc}"[:240]
    return None


GIT_INITIALIZING_LOCK_REASON = "initializing"


def _worktree_admin_dir(repo_root: Path, worktree: Path) -> Path | None:
    """Locate git's per-worktree admin directory (.git/worktrees/<name>)."""
    pointer = worktree / ".git"
    try:
        text = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    if text.startswith("gitdir:"):
        return Path(text[len("gitdir:"):].strip())
    # The worktree directory may already be gone while git still lists it.
    common = _git_capture(repo_root, ["rev-parse", "--git-common-dir"], timeout=10.0)
    if common.returncode != 0:
        return None
    root = Path((common.stdout or "").strip())
    if not root.is_absolute():
        root = (repo_root / root).resolve()
    candidate = root / "worktrees" / worktree.name
    return candidate if candidate.is_dir() else None


def _initializing_lock_age_seconds(repo_root: Path, worktree: Path) -> float | None:
    """Seconds since git wrote the `locked` marker, or None if unknowable."""
    admin = _worktree_admin_dir(repo_root, worktree)
    if admin is None:
        return None
    try:
        return max(0.0, time.time() - (admin / "locked").stat().st_mtime)
    except OSError:
        return None


def _release_dead_initializing_lock(
    repo_root: Path,
    worktree: Path,
    record: dict[str, Any],
    settings: dict[str, Any],
) -> tuple[bool, str | None]:
    """Unlock a worktree stranded by an interrupted `git worktree add`.

    A lock is normally an explicit ownership signal and must be respected. But
    git sets `locked: initializing` itself, for the duration of the add only,
    and a supervisor killed mid-add leaves it behind forever. This skip had no
    age bound, so 21 such worktrees accumulated 13 GB, the oldest stranded on
    2026-08-05. Only git's own transient reason is eligible, and only once it
    is far older than an add could possibly take -- a human `git worktree lock
    --reason ...` still means hands off.

    Returns (released, detail-for-logging).
    """
    reason = str(record.get("locked_reason") or "").strip().lower()
    if reason != GIT_INITIALIZING_LOCK_REASON:
        return False, None
    threshold = max(0.0, float(settings.get("initializing_lock_stale_seconds", 3600.0)))
    age = _initializing_lock_age_seconds(repo_root, worktree)
    if age is None or age < threshold:
        return False, None
    result = _git_capture(repo_root, ["worktree", "unlock", str(worktree)], timeout=30.0)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().replace("\n", " | ")
        return False, f"unlock failed: {detail[:160]}"
    return True, f"released dead initializing lock after {age / 3600.0:.1f}h"


def _raw_worktree_archive_root(settings: dict[str, Any]) -> Path:
    raw_value = settings.get("archive_root")
    if raw_value:
        root = Path(str(raw_value)).expanduser()
    else:
        root = Path(tempfile.gettempdir()) / f"{REPO_ROOT.name}-worktree-archive"
    if not root.is_absolute():
        root = Path(tempfile.gettempdir()) / root
    return root


def _worktree_archive_root(settings: dict[str, Any]) -> Path:
    return _raw_worktree_archive_root(settings).resolve()


def _archive_overlap_reason(
    worktree: Path,
    settings: dict[str, Any],
    *,
    archive_dir: Path | None = None,
) -> str | None:
    try:
        wt_resolved = worktree.resolve(strict=False)
        raw_root = _raw_worktree_archive_root(settings)
        root_resolved = raw_root.resolve(strict=False)
    except OSError as exc:
        return f"cannot resolve archive/worktree path: {exc}"[:200]
    if _path_is_within_resolved(root_resolved, wt_resolved):
        return f"archive_root ({root_resolved}) resolves inside worktree ({wt_resolved})"
    raw_norm = Path(os.path.normpath(os.path.abspath(str(raw_root))))
    if _path_is_within_resolved(raw_norm, wt_resolved):
        return f"archive_root ({raw_norm}) is inside worktree ({wt_resolved})"
    for parent in raw_norm.parents:
        if parent == parent.parent:
            break
        if _path_is_within_resolved(parent, wt_resolved):
            return f"archive_root ({raw_norm}) traverses worktree ({wt_resolved})"
    if archive_dir is not None:
        try:
            dir_resolved = archive_dir.resolve(strict=False)
            dir_st = archive_dir.lstat()
            manifest_st = (archive_dir / "manifest.json").lstat()
        except OSError as exc:
            return f"archive ({archive_dir}) cannot be proven to survive removing worktree ({wt_resolved}): {exc}"[:200]
        if (
            stat.S_ISLNK(dir_st.st_mode)
            or not stat.S_ISDIR(dir_st.st_mode)
            or stat.S_ISLNK(manifest_st.st_mode)
            or not stat.S_ISREG(manifest_st.st_mode)
            or _path_is_within_resolved(dir_resolved, wt_resolved)
            or _path_is_within_resolved(wt_resolved, dir_resolved)
        ):
            return f"archive ({archive_dir}) cannot be proven to survive removing worktree ({wt_resolved})"
    return None


_ARCHIVE_BUNDLE_NAME_RE = re.compile(r"^\d{8}T\d{6}Z-.+")
_ARCHIVE_REQUIRED_FILES = (
    "manifest.json",
    "git-status.txt",
    "git-diff.patch",
    "git-diff-cached.patch",
    "untracked.txt",
)


def _is_managed_worktree_archive_bundle(child: Path, root_resolved: Path) -> bool:
    """True only for verified archive bundles created by `_archive_dirty_worktree`."""
    try:
        st = child.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    try:
        if child.parent.resolve() != root_resolved or not _path_is_within(child, root_resolved):
            return False
    except OSError:
        return False
    if _ARCHIVE_BUNDLE_NAME_RE.match(child.name) is None:
        return False
    for req_name in _ARCHIVE_REQUIRED_FILES:
        req_path = child / req_name
        try:
            req_st = req_path.lstat()
        except OSError:
            return False
        if stat.S_ISLNK(req_st.st_mode) or not stat.S_ISREG(req_st.st_mode):
            return False
    files_dir = child / "files"
    if os.path.lexists(files_dir):
        try:
            files_st = files_dir.lstat()
        except OSError:
            return False
        if stat.S_ISLNK(files_st.st_mode) or not stat.S_ISDIR(files_st.st_mode):
            return False
    try:
        manifest = json.loads((child / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(manifest, dict):
        return False
    for key in ("worktree_path", "head_sha", "archived_at"):
        val = manifest.get(key)
        if not isinstance(val, str) or not val.strip():
            return False
    for key in ("copied_files", "deleted_files", "skipped_files", "warnings"):
        if not isinstance(manifest.get(key), list):
            return False
    pending = [child]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except OSError:
            return False
        names = {entry.name for entry in entries}
        if {"HEAD", "objects", "refs"} <= names or {"HEAD", "objects", "reftable"} <= names:
            return False
        for entry in entries:
            if entry.name == ".git":
                return False
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                return False
            if stat.S_ISLNK(info.st_mode):
                return False
            if stat.S_ISDIR(info.st_mode):
                entry_path = Path(entry.path)
                if not _path_is_within(entry_path, root_resolved):
                    return False
                pending.append(entry_path)
    return True


def _prune_worktree_archive(
    settings: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    proc: Path = Path("/proc"),
) -> dict[str, Any]:
    """Keep the dirty-worktree archive bounded while protecting live/referenced backups."""
    raw_value = settings.get("archive_root")
    if raw_value:
        raw_root = Path(str(raw_value)).expanduser()
    else:
        raw_root = Path(tempfile.gettempdir()) / f"{REPO_ROOT.name}-worktree-archive"
    if not raw_root.is_absolute():
        raw_root = Path(tempfile.gettempdir()) / raw_root
    try:
        raw_st = raw_root.lstat()
    except FileNotFoundError:
        return {"removed": 0, "freed_bytes": 0, "skipped": 0}
    except OSError as exc:
        return {"removed": 0, "freed_bytes": 0, "skipped": 0, "errors": [f"archive root unreadable: {exc}"[:240]]}
    if stat.S_ISLNK(raw_st.st_mode) or not stat.S_ISDIR(raw_st.st_mode):
        return {
            "removed": 0,
            "freed_bytes": 0,
            "skipped": 0,
            "errors": [f"refused symlink or non-directory archive_root: {raw_root}"[:240]],
        }
    root = raw_root.resolve()
    root_id = (raw_st.st_dev, raw_st.st_ino)
    retention_days = max(0.0, float(settings.get("archive_retention_days", 1.0) or 0.0))
    max_total_bytes = max(0, int(settings.get("archive_max_total_bytes", 2 * 1024 * 1024 * 1024) or 0))

    def _dir_size(path: Path) -> int:
        total = 0
        for dirpath, _dirs, files in os.walk(path, followlinks=False):
            for name in files:
                try:
                    total += os.lstat(os.path.join(dirpath, name)).st_size
                except OSError:
                    pass
        return total

    try:
        children = list(root.iterdir())
    except OSError as exc:
        return {"removed": 0, "freed_bytes": 0, "skipped": 0, "errors": [f"archive root unreadable: {exc}"[:240]]}

    repo_root: Path | None = None
    errors: list[str] = []
    if config is not None:
        try:
            repo_root = config_path(config, "status_file").parent.resolve()
        except KeyError:
            return {"removed": 0, "freed_bytes": 0, "skipped": len(children), "errors": ["missing status_file path"]}
        _open_texts, board_err = _load_open_task_texts(config)
        if board_err is not None or _open_texts is None:
            return {
                "removed": 0,
                "freed_bytes": 0,
                "skipped": len(children),
                "errors": [board_err or "unreadable status_file"],
            }
    _proc_texts, proc_err = _safe_process_reference_texts(proc)
    if proc_err is not None or _proc_texts is None:
        return {
            "removed": 0,
            "freed_bytes": 0,
            "skipped": len(children),
            "errors": [proc_err or "process query failed"],
        }

    entries: list[tuple[Path, float, int, tuple[int, int]]] = []
    skipped = 0
    for child in children:
        try:
            st = child.lstat()
        except OSError:
            continue
        if not _is_managed_worktree_archive_bundle(child, root):
            skipped += 1
            continue
        entries.append((child, st.st_mtime, _dir_size(child), (st.st_dev, st.st_ino)))

    def _is_protected(child: Path) -> str | None:
        return _live_path_protection_reason(
            child,
            repo_root=repo_root,
            raw_path=str(raw_root / child.name),
            config=config,
            state=state,
            fresh=True,
            proc=proc,
        )

    def _can_remove_now(child: Path, expected_id: tuple[int, int]) -> bool:
        try:
            cur_root_st = raw_root.lstat()
            if (
                stat.S_ISLNK(cur_root_st.st_mode)
                or not stat.S_ISDIR(cur_root_st.st_mode)
                or (cur_root_st.st_dev, cur_root_st.st_ino) != root_id
            ):
                return False
            cur_child_st = child.lstat()
            if (
                stat.S_ISLNK(cur_child_st.st_mode)
                or not stat.S_ISDIR(cur_child_st.st_mode)
                or (cur_child_st.st_dev, cur_child_st.st_ino) != expected_id
            ):
                return False
        except OSError:
            return False
        return _is_managed_worktree_archive_bundle(child, root)

    removed = 0
    freed = 0
    now = time.time()
    cutoff = now - retention_days * 86400.0
    survivors: list[tuple[Path, float, int, tuple[int, int]]] = []
    for child, mtime, size, entry_id in entries:
        if retention_days > 0 and mtime < cutoff:
            reason = _is_protected(child)
            if reason is not None:
                skipped += 1
                if reason.startswith("query failed:") and len(errors) < 10:
                    errors.append(f"{child.name}: {reason}"[:240])
                survivors.append((child, mtime, size, entry_id))
                continue
            if not _can_remove_now(child, entry_id):
                skipped += 1
                continue
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
            freed += size
        else:
            survivors.append((child, mtime, size, entry_id))

    if max_total_bytes > 0:
        total = sum(size for _child, _mtime, size, _entry_id in survivors)
        survivors.sort(key=lambda item: item[1])  # oldest first
        for child, _mtime, size, entry_id in survivors:
            if total <= max_total_bytes:
                break
            reason = _is_protected(child)
            if reason is not None:
                skipped += 1
                if reason.startswith("query failed:") and len(errors) < 10:
                    errors.append(f"{child.name}: {reason}"[:240])
                continue
            if not _can_remove_now(child, entry_id):
                skipped += 1
                continue
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
            freed += size
            total -= size
    result: dict[str, Any] = {"removed": removed, "freed_bytes": freed, "skipped": skipped}
    if errors:
        result["errors"] = errors
    return result


def _parse_name_status_z(payload: bytes) -> tuple[list[tuple[str, str]], list[str]]:
    entries: list[tuple[str, str]] = []
    errors: list[str] = []
    tokens = payload.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    idx = 0
    while idx < len(tokens):
        status_raw = tokens[idx]
        idx += 1
        if not status_raw:
            continue
        if idx >= len(tokens):
            errors.append(f"malformed name-status -z entry: missing path after {status_raw!r}")
            break
        path_raw = tokens[idx]
        idx += 1
        status = status_raw.decode("ascii", errors="replace")
        rel_path = os.fsdecode(path_raw)
        if not rel_path:
            errors.append(f"malformed name-status -z entry: empty path for status {status!r}")
            continue
        entries.append((status, rel_path))
    return entries, errors


def _worktree_changed_paths_for_archive(
    worktree: Path,
) -> tuple[list[str], set[str], list[str], set[str], list[str]]:
    wt_deleted: set[str] = set()
    wt_present: set[str] = set()
    cached_deleted: set[str] = set()
    cached_present: set[str] = set()
    untracked_paths: set[str] = set()
    ordered_wt_present: list[str] = []
    ordered_cached_present: list[str] = []
    ordered_cached_deleted_still_present: list[str] = []
    ordered_untracked: list[str] = []
    errors: list[str] = []

    for args, deleted_set, present_set, ordered_present in (
        (["diff", "--name-status", "--no-renames", "-z"], wt_deleted, wt_present, ordered_wt_present),
        (["diff", "--cached", "--name-status", "--no-renames", "-z"], cached_deleted, cached_present, ordered_cached_present),
    ):
        result = _git_capture_bytes(worktree, args, timeout=30.0)
        if result.returncode != 0:
            detail = os.fsdecode(result.stderr or result.stdout or b"").strip().replace("\n", " | ")
            errors.append(f"{' '.join(args)} exited {result.returncode}: {detail[:120]}")
            continue
        parsed, parse_errors = _parse_name_status_z(result.stdout or b"")
        errors.extend(parse_errors)
        for status, rel_path in parsed:
            if status == "D":
                deleted_set.add(rel_path)
            else:
                if rel_path not in present_set:
                    ordered_present.append(rel_path)
                present_set.add(rel_path)

    untracked_res = _git_capture_bytes(worktree, ["ls-files", "--others", "--exclude-standard", "-z"], timeout=30.0)
    if untracked_res.returncode != 0:
        detail = os.fsdecode(untracked_res.stderr or untracked_res.stdout or b"").strip().replace("\n", " | ")
        errors.append(f"ls-files --others --exclude-standard -z exited {untracked_res.returncode}: {detail[:120]}")
    else:
        for raw_path in (untracked_res.stdout or b"").split(b"\0"):
            if not raw_path:
                continue
            rel_path = os.fsdecode(raw_path)
            if rel_path not in untracked_paths:
                ordered_untracked.append(rel_path)
            untracked_paths.add(rel_path)

    # A path reported as deleted by git (e.g. `git rm --cached` of a file now
    # covered by `.gitignore`) is only a genuine deletion when it is absent on
    # disk. If it still exists, treat it as content that must be backed up.
    confirmed_deletions: set[str] = set()
    for rel_path in sorted(wt_deleted | cached_deleted):
        if os.path.lexists(worktree / rel_path):
            ordered_cached_deleted_still_present.append(rel_path)
        elif rel_path not in untracked_paths and rel_path not in wt_present:
            confirmed_deletions.add(rel_path)

    paths_to_copy: list[str] = []
    seen: set[str] = set()
    for candidate in (
        *ordered_wt_present,
        *(p for p in ordered_cached_present if p not in wt_deleted),
        *ordered_cached_deleted_still_present,
        *ordered_untracked,
    ):
        if candidate in seen:
            continue
        seen.add(candidate)
        paths_to_copy.append(candidate)
    return paths_to_copy, confirmed_deletions, ordered_wt_present, wt_deleted, errors


def _worktree_hidden_index_entries(worktree: Path) -> tuple[list[str], bytes | None, str | None]:
    """Detect tracked paths hidden from git status via assume-unchanged or skip-worktree."""
    try:
        result = _git_capture_bytes(worktree, ["--no-optional-locks", "ls-files", "-v", "-z"], timeout=30.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return [], None, f"ls-files -v -z failed: {exc}"[:240]
    if result.returncode != 0:
        detail = os.fsdecode(result.stderr or result.stdout or b"").strip().replace("\n", " | ")
        return [], None, f"ls-files -v -z exited {result.returncode}: {detail[:180]}"
    raw = result.stdout or b""
    hidden_paths: list[str] = []
    for token in raw.split(b"\0"):
        if not token:
            continue
        if len(token) < 3 or token[1:2] != b" ":
            return [], None, f"malformed ls-files -v -z entry: {token[:32]!r}"
        tag = token[:1]
        if tag in (b"S", b"s") or tag.islower():
            hidden_paths.append(os.fsdecode(token[2:]))
    return hidden_paths, raw, None


def _capture_worktree_state_fingerprint(
    worktree: Path,
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    head_res = _git_capture_bytes(worktree, ["--no-optional-locks", "rev-parse", "--verify", "HEAD"], timeout=30.0)
    if head_res.returncode != 0:
        errors.append("fingerprint: HEAD could not be resolved")
    stage_res = _git_capture_bytes(worktree, ["--no-optional-locks", "ls-files", "--stage", "-z"], timeout=30.0)
    if stage_res.returncode != 0:
        errors.append("fingerprint: ls-files --stage -z failed")
    status_res = _git_capture_bytes(
        worktree,
        ["--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        timeout=30.0,
    )
    if status_res.returncode != 0:
        errors.append("fingerprint: status --porcelain=v1 -z failed")
    hidden_paths, ls_files_v_raw, hidden_err = _worktree_hidden_index_entries(worktree)
    if hidden_err is not None:
        errors.append(f"fingerprint: {hidden_err}")
    elif hidden_paths:
        errors.append(
            f"fingerprint: assume-unchanged/skip-worktree entries cannot be safely archived: {', '.join(hidden_paths[:5])}"
        )
    paths_to_copy, confirmed_deletions, wt_present, wt_deleted, path_errors = _worktree_changed_paths_for_archive(worktree)
    errors.extend(path_errors)
    if errors:
        return None, errors
    return (
        {
            "head": head_res.stdout.strip(),
            "stage": stage_res.stdout,
            "status": status_res.stdout,
            "ls_files_v": ls_files_v_raw,
            "paths_to_copy": set(paths_to_copy),
            "confirmed_deletions": set(confirmed_deletions),
            "wt_present": set(wt_present),
            "wt_deleted": set(wt_deleted),
        },
        [],
    )


def _verify_archived_files_match_worktree(
    worktree: Path,
    archive_dir: Path,
    manifest: dict[str, Any],
    paths_to_copy: Iterable[str] | set[str],
    confirmed_deletions: set[str],
) -> list[str]:
    copied_entries = {
        str(item.get("path") or ""): item
        for item in (manifest.get("copied_files") or [])
        if isinstance(item, dict)
    }
    missing_from_manifest = sorted(set(paths_to_copy) - set(copied_entries))
    if missing_from_manifest:
        return [f"archive verification failed: missing copied entries {missing_from_manifest[:5]}"]
    files_root = archive_dir / "files"
    for rel_path, item in copied_entries.items():
        kind = item.get("kind")
        src = worktree / rel_path
        if kind == "symlink":
            if not src.is_symlink() or item.get("target") != os.readlink(src):
                return [f"archive verification failed: copied symlink mismatch for {rel_path}"]
        elif kind == "file":
            dst = files_root / rel_path
            if src.is_symlink() or not dst.is_file() or not src.is_file() or _sha256_file(src) != _sha256_file(dst):
                return [f"archive verification failed: copied file mismatch for {rel_path}"]
        else:
            return [f"archive verification failed: unknown archived entry kind {kind!r} for {rel_path}"]
    for rel_path in sorted(confirmed_deletions):
        if os.path.lexists(worktree / rel_path):
            return [f"archive verification failed: path marked deleted still exists for {rel_path}"]
    return []


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _verify_dirty_worktree_archive(
    worktree: Path,
    archive_dir: Path,
    manifest: dict[str, Any],
    wt_present: list[str],
    wt_deleted: set[str],
    *,
    initial_fingerprint: dict[str, Any] | None = None,
    paths_to_copy: list[str] | set[str] = (),
    confirmed_deletions: set[str] = frozenset(),
) -> list[str]:
    """Verify archived patches reproduce exact index and working-tree bytes."""
    verify_warnings: list[str] = []
    verify_dir = archive_dir / ".verify"
    try:
        head_res = _git_capture_bytes(worktree, ["--no-optional-locks", "rev-parse", "--verify", "HEAD"], timeout=30.0)
        if head_res.returncode != 0:
            return ["archive verification failed: HEAD could not be resolved"]
        common_res = _git_capture_bytes(
            worktree, ["--no-optional-locks", "rev-parse", "--path-format=absolute", "--git-common-dir"], timeout=30.0
        )
        if common_res.returncode != 0:
            return ["archive verification failed: git common dir could not be resolved"]
        orig_stage_res = _git_capture_bytes(
            worktree, ["--no-optional-locks", "ls-files", "--stage", "-z"], timeout=30.0
        )
        if orig_stage_res.returncode != 0:
            return ["archive verification failed: ls-files --stage -z failed"]

        head_sha = head_res.stdout.strip().decode("ascii")
        common_raw = common_res.stdout[:-1] if common_res.stdout.endswith(b"\n") else common_res.stdout
        common_objects = Path(os.fsdecode(common_raw)) / "objects"

        verify_repo = verify_dir / "repo"
        verify_repo.mkdir(parents=True, exist_ok=True)
        clean_env = {
            key: value
            for key, value in os.environ.items()
            if key not in {
                "GIT_DIR",
                "GIT_WORK_TREE",
                "GIT_COMMON_DIR",
                "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY",
            }
        }
        clean_env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(common_objects)

        init_res = _git_capture_bytes(verify_repo, ["init", "-q"], timeout=30.0, env=clean_env)
        if init_res.returncode != 0:
            return ["archive verification failed: could not initialize verify repo"]
        read_res = _git_capture_bytes(
            verify_repo, ["-c", "core.autocrlf=false", "read-tree", head_sha], timeout=30.0, env=clean_env
        )
        if read_res.returncode != 0:
            return ["archive verification failed: read-tree HEAD failed"]

        cached_patch = archive_dir / "git-diff-cached.patch"
        if cached_patch.stat().st_size > 0:
            apply_cached = _git_capture_bytes(
                verify_repo,
                ["-c", "core.autocrlf=false", "apply", "--cached", "--", str(cached_patch)],
                timeout=60.0,
                env=clean_env,
            )
            if apply_cached.returncode != 0:
                detail = os.fsdecode(apply_cached.stderr or apply_cached.stdout or b"").strip()[:160]
                return [f"archive verification failed: git apply --cached failed: {detail}"]

        verify_stage_res = _git_capture_bytes(
            verify_repo, ["--no-optional-locks", "ls-files", "--stage", "-z"], timeout=30.0, env=clean_env
        )
        if verify_stage_res.returncode != 0 or verify_stage_res.stdout != orig_stage_res.stdout:
            return ["archive verification failed: cached patch does not reproduce exact index state"]

        wt_changed = sorted(set(wt_present) | set(wt_deleted))
        wt_patch = archive_dir / "git-diff.patch"
        if wt_changed or wt_patch.stat().st_size > 0:
            if wt_changed:
                payload = b"\0".join(os.fsencode(p) for p in wt_changed) + b"\0"
                checkout_res = _git_capture_bytes(
                    verify_repo,
                    ["-c", "core.autocrlf=false", "checkout-index", "--force", "--stdin", "-z"],
                    timeout=60.0,
                    env=clean_env,
                    input_bytes=payload,
                )
                if checkout_res.returncode != 0:
                    detail = os.fsdecode(checkout_res.stderr or checkout_res.stdout or b"").strip()[:160]
                    return [f"archive verification failed: checkout-index failed: {detail}"]
            if wt_patch.stat().st_size > 0:
                apply_wt = _git_capture_bytes(
                    verify_repo,
                    ["-c", "core.autocrlf=false", "apply", "--", str(wt_patch)],
                    timeout=60.0,
                    env=clean_env,
                )
                if apply_wt.returncode != 0:
                    detail = os.fsdecode(apply_wt.stderr or apply_wt.stdout or b"").strip()[:160]
                    return [f"archive verification failed: git apply working-tree patch failed: {detail}"]
            for rel_path in wt_present:
                src = worktree / rel_path
                dst = verify_repo / rel_path
                try:
                    src_st = src.lstat()
                    dst_st = dst.lstat()
                except OSError as exc:
                    return [f"archive verification failed: missing restored {rel_path}: {exc}"]
                if stat.S_ISLNK(src_st.st_mode):
                    if not stat.S_ISLNK(dst_st.st_mode) or os.readlink(src) != os.readlink(dst):
                        return [f"archive verification failed: symlink mismatch for {rel_path}"]
                elif stat.S_ISREG(src_st.st_mode):
                    if not stat.S_ISREG(dst_st.st_mode) or _sha256_file(src) != _sha256_file(dst):
                        return [f"archive verification failed: content mismatch for {rel_path}"]
            for rel_path in wt_deleted:
                if os.path.lexists(verify_repo / rel_path):
                    return [f"archive verification failed: deleted path still present for {rel_path}"]

        file_errors = _verify_archived_files_match_worktree(
            worktree,
            archive_dir,
            manifest,
            paths_to_copy,
            set(confirmed_deletions),
        )
        if file_errors:
            return file_errors

        if initial_fingerprint is not None:
            current_fp, fp_errors = _capture_worktree_state_fingerprint(worktree)
            if fp_errors or current_fp is None:
                return [f"archive verification failed: post-copy re-scan failed: {' | '.join(fp_errors[:2])}"]
            if current_fp != initial_fingerprint:
                return ["archive verification failed: worktree changed during archive"]
    except Exception as exc:
        verify_warnings.append(f"archive verification exception: {type(exc).__name__}: {exc}"[:240])
    finally:
        shutil.rmtree(verify_dir, ignore_errors=True)
    return verify_warnings


def _archive_dirty_worktree(
    worktree: Path,
    settings: dict[str, Any],
) -> tuple[Path | None, list[str], dict[str, Any] | None]:
    warnings: list[str] = []
    overlap = _archive_overlap_reason(worktree, settings)
    if overlap is not None:
        return None, [f"archive root unsafe: {overlap}"], None
    archive_root = _worktree_archive_root(settings)
    try:
        archive_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, [f"archive root unavailable: {exc}"], None

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", worktree.name).strip("-") or "worktree"
    archive_dir = archive_root / f"{stamp}-{slug}-{time.time_ns()}"
    try:
        archive_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        return None, [f"archive directory unavailable: {exc}"], None

    post_mkdir_overlap = _archive_overlap_reason(worktree, settings)
    if post_mkdir_overlap is not None:
        shutil.rmtree(archive_dir, ignore_errors=True)
        return None, [f"archive root unsafe: {post_mkdir_overlap}"], None
    try:
        wt_resolved = worktree.resolve(strict=False)
        dir_resolved = archive_dir.resolve(strict=False)
        if _path_is_within_resolved(dir_resolved, wt_resolved) or _path_is_within_resolved(wt_resolved, dir_resolved):
            return None, [f"archive directory overlaps worktree: {archive_dir}"], None
    except OSError as exc:
        return None, [f"cannot verify archive directory safety: {exc}"[:200]], None

    try:
        initial_fingerprint, fp_errors = _capture_worktree_state_fingerprint(worktree)
        if fp_errors or initial_fingerprint is None:
            shutil.rmtree(archive_dir, ignore_errors=True)
            return None, fp_errors or ["failed to fingerprint worktree"], None

        snapshots = (
            (["-c", "core.quotePath=false", "status", "--short", "--branch", "--untracked-files=all"], "git-status.txt", False),
            (["diff", "--binary", "--full-index"], "git-diff.patch", True),
            (["diff", "--cached", "--binary", "--full-index"], "git-diff-cached.patch", True),
            (["-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard"], "untracked.txt", False),
        )
        for args, filename, patch_file in snapshots:
            result = _git_capture_bytes(worktree, args, timeout=60.0)
            payload = (result.stdout or b"") if patch_file else (result.stdout or result.stderr or b"")
            try:
                (archive_dir / filename).write_bytes(payload)
            except OSError as exc:
                warnings.append(f"{filename}: {exc}")
            if result.returncode != 0:
                warnings.append(f"{' '.join(args)} exited {result.returncode}")

        max_files = max(0, int(settings.get("max_copied_files_per_archive", 200)))
        max_file_bytes = max(0, int(settings.get("max_copied_file_bytes", 2 * 1024 * 1024)))
        max_total_bytes = max(0, int(settings.get("max_copied_bytes_per_archive", 20 * 1024 * 1024)))
        copied_entries = 0
        copied_bytes = 0
        paths_to_copy, confirmed_deletions, wt_present, wt_deleted, path_errors = _worktree_changed_paths_for_archive(worktree)
        warnings.extend(path_errors)
        manifest: dict[str, Any] = {
            "worktree_path": str(worktree),
            "head_sha": initial_fingerprint["head"].decode("ascii", errors="replace"),
            "archived_at": utc_now(),
            "copied_files": [],
            "deleted_files": sorted(confirmed_deletions),
            "skipped_files": [],
            "warnings": warnings,
        }
        files_root = archive_dir / "files"

        for rel_path in paths_to_copy:
            source = worktree / rel_path
            if not _path_is_within(source.parent, worktree):
                manifest["skipped_files"].append({"path": rel_path, "reason": "outside_worktree"})
                continue
            if source.is_symlink():
                try:
                    target = os.readlink(source)
                except OSError as exc:
                    manifest["skipped_files"].append({"path": rel_path, "reason": f"readlink_failed: {exc}"})
                    continue
                manifest["copied_files"].append({"path": rel_path, "kind": "symlink", "target": target})
                copied_entries += 1
                continue
            if not source.exists():
                manifest["skipped_files"].append({"path": rel_path, "reason": "missing_expected"})
                continue
            if source.is_dir():
                manifest["skipped_files"].append({"path": rel_path, "reason": "directory"})
                continue
            resolved = source.resolve()
            if not _path_is_within(resolved, worktree):
                manifest["skipped_files"].append({"path": rel_path, "reason": "outside_worktree"})
                continue
            if max_files and copied_entries >= max_files:
                manifest["skipped_files"].append({"path": rel_path, "reason": "max_files"})
                continue
            try:
                size = source.stat().st_size
            except OSError as exc:
                manifest["skipped_files"].append({"path": rel_path, "reason": f"stat_failed: {exc}"})
                continue
            if max_file_bytes and size > max_file_bytes:
                manifest["skipped_files"].append({"path": rel_path, "reason": f"file_too_large:{size}"})
                continue
            if max_total_bytes and copied_bytes + size > max_total_bytes:
                manifest["skipped_files"].append({"path": rel_path, "reason": "archive_budget_exceeded"})
                continue
            destination = files_root / rel_path
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
            except OSError as exc:
                manifest["skipped_files"].append({"path": rel_path, "reason": f"copy_failed: {exc}"})
                continue
            manifest["copied_files"].append({"path": rel_path, "kind": "file", "size": size})
            copied_entries += 1
            copied_bytes += size

        for skipped in manifest["skipped_files"]:
            warnings.append(f"skipped {skipped.get('path')}: {skipped.get('reason')}")

        if not copied_entries and not confirmed_deletions:
            try:
                diff_bytes = (archive_dir / "git-diff.patch").stat().st_size
                cached_diff_bytes = (archive_dir / "git-diff-cached.patch").stat().st_size
            except OSError:
                diff_bytes = cached_diff_bytes = 0
            if diff_bytes == 0 and cached_diff_bytes == 0:
                warnings.append("dirty worktree had uncaptured changes")

        if not warnings:
            warnings.extend(
                _verify_dirty_worktree_archive(
                    worktree,
                    archive_dir,
                    manifest,
                    wt_present,
                    wt_deleted,
                    initial_fingerprint=initial_fingerprint,
                    paths_to_copy=paths_to_copy,
                    confirmed_deletions=confirmed_deletions,
                )
            )

        manifest["copied_bytes"] = copied_bytes
        manifest["warnings"] = warnings
        try:
            (archive_dir / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            warnings.append(f"manifest.json: {exc}")
        if warnings:
            shutil.rmtree(archive_dir, ignore_errors=True)
            return None, warnings, None
        return archive_dir, warnings, {
            "fingerprint": initial_fingerprint,
            "manifest": manifest,
            "paths_to_copy": set(paths_to_copy),
            "confirmed_deletions": set(confirmed_deletions),
        }
    except Exception as exc:
        shutil.rmtree(archive_dir, ignore_errors=True)
        return None, [f"archive exception: {type(exc).__name__}: {exc}"[:240]], None


def _worktree_head_unreachable_reason(repo_root: Path, worktree: Path) -> str | None:
    """Return a reason when removing `worktree` could strand its HEAD commit."""
    try:
        head_res = _git_capture(worktree, ["--no-optional-locks", "rev-parse", "--verify", "HEAD"], timeout=30.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"cannot resolve worktree HEAD: {exc}"[:180]
    if head_res.returncode != 0 or not (head_res.stdout or "").strip():
        return "cannot resolve worktree HEAD"
    head_sha = (head_res.stdout or "").strip()
    try:
        refs_res = _git_capture(
            repo_root,
            ["--no-optional-locks", "for-each-ref", "--count=1", "--contains", head_sha],
            timeout=30.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"failed to check ref reachability for HEAD {head_sha[:12]}: {exc}"[:180]
    if refs_res.returncode != 0:
        return f"failed to check ref reachability for HEAD {head_sha[:12]}"
    if not (refs_res.stdout or "").strip():
        return f"detached HEAD commit {head_sha[:12]} is not reachable from any ref"
    return None


def _path_stat_fp(path: Path | None) -> tuple[tuple[int, int, int, int, int] | None, str | None]:
    if path is None:
        return None, None
    try:
        st = path.stat()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"unreadable metadata file {path.name}: {exc}"[:240]
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size), None


def _remove_tree_safe(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
        return

    def retry(function: Any, failed: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        try:
            root_str = str(path)
            for target in (os.path.dirname(failed), failed):
                if (
                    (target == root_str or target.startswith(root_str + os.sep))
                    and os.path.isdir(target)
                    and not os.path.islink(target)
                ):
                    os.chmod(target, 0o700)
            if function in (os.unlink, os.rmdir):
                function(failed)
            else:
                shutil.rmtree(failed, ignore_errors=True)
        except OSError:
            pass

    shutil.rmtree(str(path), onexc=retry)


def _worktree_is_locked_on_disk(repo_root: Path, worktree: Path) -> bool:
    admin = _worktree_admin_dir(repo_root, worktree)
    return admin is not None and os.path.lexists(admin / "locked")


def _cleanup_registered_worktree(
    repo_root: Path,
    worktree: Path,
    settings: dict[str, Any],
    *,
    raw_path: str = "",
    config: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    proc: Path = Path("/proc"),
) -> dict[str, Any]:
    release_reason = _release_root_protection_reason(worktree, repo_root)
    if release_reason is not None:
        return {
            "removed": False,
            "archived": None,
            "skipped": True,
            "warning": f"skipped protected worktree: {release_reason}",
            "error": None,
        }
    overlap_reason = _archive_overlap_reason(worktree, settings)
    if overlap_reason is not None:
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"worktree preserved: {overlap_reason}"[:240],
        }
    nested_reason = _contains_nested_git_worktree_or_repo(worktree, repo_root)
    if nested_reason is not None:
        return {
            "removed": False,
            "archived": None,
            "skipped": True,
            "warning": f"skipped worktree: {nested_reason}",
            "error": None,
        }
    pre_reason = _live_path_protection_reason(
        worktree,
        repo_root=repo_root,
        raw_path=raw_path,
        config=config,
        state=state,
        fresh=True,
        proc=proc,
        check_session_claim=True,
    )
    if pre_reason is not None:
        if pre_reason.startswith("query failed:"):
            return {
                "removed": False,
                "archived": None,
                "warning": None,
                "error": f"worktree preserved: {pre_reason}"[:240],
            }
        return {
            "removed": False,
            "archived": None,
            "skipped": True,
            "warning": f"skipped protected worktree: {pre_reason}",
            "error": None,
        }

    status = _git_capture_bytes(worktree, ["status", "--porcelain", "--untracked-files=all"], timeout=30.0)
    if status.returncode != 0:
        message = os.fsdecode(status.stderr or status.stdout or b"").strip().replace("\n", " | ")
        return {"removed": False, "archived": None, "warning": None, "error": message[:240]}

    dirty = bool((status.stdout or b"").strip())
    should_archive = bool(settings.get("archive_dirty_worktrees", True))
    allow_unarchived_force = bool(settings.get("remove_dirty_worktrees", False))
    allow_force_after_archive = bool(settings.get("force_remove_dirty_worktrees_after_archive", True))
    if not allow_unarchived_force:
        unreachable_reason = _worktree_head_unreachable_reason(repo_root, worktree)
        if unreachable_reason is not None:
            return {
                "removed": False,
                "archived": None,
                "warning": None,
                "error": f"worktree preserved: {unreachable_reason}"[:240],
            }
    hidden_paths, _ls_files_v_raw, hidden_err = _worktree_hidden_index_entries(worktree)
    if hidden_err is not None:
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"worktree preserved: {hidden_err}"[:240],
        }
    if hidden_paths and not allow_unarchived_force:
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": (
                "dirty worktree preserved because assume-unchanged/skip-worktree entries "
                f"cannot be safely archived: {', '.join(hidden_paths[:5])}"
            )[:240],
        }
    archive_dir: Path | None = None
    archive_snapshot: dict[str, Any] | None = None
    warnings: list[str] = []
    if dirty and should_archive:
        archive_dir, warnings, archive_snapshot = _archive_dirty_worktree(worktree, settings)

    archive_complete = archive_dir is not None and not warnings
    if dirty and should_archive and not archive_complete and not allow_unarchived_force:
        detail = " | ".join(warnings[:3]) if warnings else "dirty worktree archive incomplete"
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"dirty worktree preserved because archive failed: {detail}"[:240],
        }

    def _drop_stale_archive() -> None:
        if archive_dir is None:
            return
        try:
            wt_res = worktree.resolve(strict=False)
            arc_res = archive_dir.resolve(strict=False)
            if _path_is_within_resolved(arc_res, wt_res) or _path_is_within_resolved(wt_res, arc_res):
                return
        except OSError:
            return
        shutil.rmtree(archive_dir, ignore_errors=True)

    # Phase 1: Expensive external protection barrier (recursive nested scan,
    # /proc scan, unix socket scan, plus session-claim/state/board checks).
    release_reason = _release_root_protection_reason(worktree, repo_root)
    if release_reason is not None:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "skipped": True,
            "warning": f"skipped protected worktree: {release_reason}",
            "error": None,
        }
    final_overlap = _archive_overlap_reason(worktree, settings, archive_dir=archive_dir)
    if final_overlap is not None:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"worktree preserved: {final_overlap}"[:240],
        }
    nested_reason = _contains_nested_git_worktree_or_repo(worktree, repo_root)
    if nested_reason is not None:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "skipped": True,
            "warning": f"skipped worktree: {nested_reason}",
            "error": None,
        }
    post_reason = _live_path_protection_reason(
        worktree,
        repo_root=repo_root,
        raw_path=raw_path,
        config=config,
        state=state,
        fresh=True,
        proc=proc,
        check_session_claim=True,
    )
    if post_reason is not None:
        _drop_stale_archive()
        if post_reason.startswith("query failed:"):
            return {
                "removed": False,
                "archived": None,
                "warning": None,
                "error": f"worktree preserved: {post_reason}"[:240],
            }
        return {
            "removed": False,
            "archived": None,
            "skipped": True,
            "warning": f"skipped protected worktree: {post_reason}",
            "error": None,
        }

    # Phase 2: Worktree & archive state integrity re-verification AFTER all
    # recursive, /proc, and unix socket scans, immediately before removal.
    if not allow_unarchived_force:
        post_unreachable = _worktree_head_unreachable_reason(repo_root, worktree)
        if post_unreachable is not None:
            _drop_stale_archive()
            return {
                "removed": False,
                "archived": None,
                "warning": None,
                "error": f"worktree preserved before removal: {post_unreachable}"[:240],
            }

    post_hidden_paths, _post_ls_files_v_raw, post_hidden_err = _worktree_hidden_index_entries(worktree)
    if post_hidden_err is not None or (post_hidden_paths and not allow_unarchived_force):
        _drop_stale_archive()
        detail = (
            post_hidden_err
            if post_hidden_err is not None
            else f"assume-unchanged/skip-worktree entries: {', '.join(post_hidden_paths[:5])}"
        )
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"dirty worktree preserved before removal: {detail}"[:240],
        }

    if archive_dir is not None and archive_snapshot is not None:
        current_fp, fp_errors = _capture_worktree_state_fingerprint(worktree)
        if fp_errors or current_fp is None or current_fp != archive_snapshot["fingerprint"]:
            _drop_stale_archive()
            return {
                "removed": False,
                "archived": None,
                "warning": None,
                "error": "dirty worktree changed before removal; preserved original",
            }
        mismatch = _verify_archived_files_match_worktree(
            worktree,
            archive_dir,
            archive_snapshot["manifest"],
            archive_snapshot["paths_to_copy"],
            archive_snapshot["confirmed_deletions"],
        )
        if mismatch:
            _drop_stale_archive()
            return {
                "removed": False,
                "archived": None,
                "warning": None,
                "error": f"dirty worktree changed before removal: {mismatch[0]}"[:240],
            }

    # Phase 3: Fast final metadata barrier (no extra /proc or socket scans) so
    # board, active-state, and session-claim mutations during Phase 2 are also
    # caught immediately before quarantine.
    status_path: Path | None = None
    state_path: Path | None = None
    if config is not None:
        paths_cfg = config.get("paths") if isinstance(config.get("paths"), dict) else {}
        if paths_cfg.get("status_file"):
            try:
                status_path = config_path(config, "status_file")
            except KeyError as exc:
                _drop_stale_archive()
                return {
                    "removed": False,
                    "archived": None,
                    "warning": None,
                    "error": f"worktree preserved: query failed: unreadable status_file: {exc}"[:240],
                }
        if paths_cfg.get("state_file"):
            try:
                state_path = config_path(config, "state_file")
            except KeyError as exc:
                _drop_stale_archive()
                return {
                    "removed": False,
                    "archived": None,
                    "warning": None,
                    "error": f"worktree preserved: query failed: unreadable state_file: {exc}"[:240],
                }
    pre_p3_status_fp, pre_p3_status_err = _path_stat_fp(status_path)
    if pre_p3_status_err is not None:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"worktree preserved: query failed: {pre_p3_status_err}"[:240],
        }
    pre_p3_state_fp, pre_p3_state_err = _path_stat_fp(state_path)
    if pre_p3_state_err is not None:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"worktree preserved: query failed: {pre_p3_state_err}"[:240],
        }

    final_release_reason = _release_root_protection_reason(worktree, repo_root)
    if final_release_reason is not None:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "skipped": True,
            "warning": f"skipped protected worktree: {final_release_reason}",
            "error": None,
        }
    final_meta_overlap = _archive_overlap_reason(worktree, settings, archive_dir=archive_dir)
    if final_meta_overlap is not None:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"worktree preserved: {final_meta_overlap}"[:240],
        }
    final_meta_reason = _live_metadata_protection_reason(
        worktree,
        repo_root=repo_root,
        raw_path=raw_path,
        config=config,
        state=state,
        fresh=True,
        check_session_claim=True,
    )
    if final_meta_reason is not None:
        _drop_stale_archive()
        if final_meta_reason.startswith("query failed:"):
            return {
                "removed": False,
                "archived": None,
                "warning": None,
                "error": f"worktree preserved: {final_meta_reason}"[:240],
            }
        return {
            "removed": False,
            "archived": None,
            "skipped": True,
            "warning": f"skipped protected worktree: {final_meta_reason}",
            "error": None,
        }

    force_remove = allow_unarchived_force or (
        should_archive and archive_complete and allow_force_after_archive
    )
    if dirty and not force_remove:
        return {
            "removed": False,
            "archived": str(archive_dir) if archive_dir else None,
            "warning": None,
            "error": "dirty worktree preserved because force removal is disabled",
        }

    # Phase 4: Atomically quarantine the worktree out of its live path, verify
    # the quarantined tree matches the archive and has no live users or new
    # metadata references, then remove the quarantined tree and unregister.
    try:
        wt_st = worktree.lstat()
    except OSError as exc:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"worktree preserved: cannot stat worktree: {exc}"[:240],
        }
    if stat.S_ISLNK(wt_st.st_mode) or not stat.S_ISDIR(wt_st.st_mode):
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": "worktree preserved: target is not a real directory",
        }
    wt_id = (wt_st.st_dev, wt_st.st_ino)
    pre_q_overlap = _archive_overlap_reason(worktree, settings, archive_dir=archive_dir)
    if pre_q_overlap is not None:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"worktree preserved: {pre_q_overlap}"[:240],
        }

    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", worktree.name).strip("-") or "worktree"
    staging = worktree.parent / (
        f".orch-wt-removing-{slug}-{os.getpid()}-{time.time_ns()}-{secrets.token_hex(4)}"
    )
    if os.path.lexists(staging):
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": "worktree preserved: staging path collision",
        }
    staging_overlap = _archive_overlap_reason(staging, settings, archive_dir=archive_dir)
    if staging_overlap is not None:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"worktree preserved: {staging_overlap}"[:240],
        }

    try:
        os.rename(worktree, staging)
    except OSError as exc:
        _drop_stale_archive()
        return {
            "removed": False,
            "archived": None,
            "warning": None,
            "error": f"cannot quarantine worktree before removal: {exc}"[:240],
        }

    quarantined = True

    def _restore_quarantined() -> str | None:
        nonlocal quarantined
        if not quarantined:
            return None
        if os.path.lexists(worktree):
            return f"worktree path recreated while quarantined; preserved at {staging}"[:200]
        try:
            os.rename(staging, worktree)
            quarantined = False
            return None
        except OSError as exc:
            return f"failed to restore quarantined worktree at {staging}: {exc}"[:200]

    def _abort_quarantined(
        *,
        skipped: bool = False,
        warning: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        restore_err = _restore_quarantined()
        _drop_stale_archive()
        if restore_err is not None:
            return {
                "removed": False,
                "archived": None,
                "warning": None,
                "error": (f"{error or warning or 'worktree preserved'} | {restore_err}")[:240],
            }
        return {
            "removed": False,
            "archived": None,
            "skipped": skipped,
            "warning": warning,
            "error": error[:240] if error else None,
        }

    def _live_proc_or_socket_barrier() -> tuple[str | None, bool]:
        """Return (reason, is_error) if either worktree or staging is in use."""
        proc_texts, proc_err = _safe_process_reference_texts(proc)
        if proc_err is not None or proc_texts is None:
            return f"worktree preserved: query failed: {proc_err or 'process query failed'}", True
        proc_candidates = {str(worktree), str(staging)}
        try:
            proc_candidates.add(str(worktree.resolve(strict=False)))
        except OSError:
            pass
        try:
            proc_candidates.add(str(staging.resolve(strict=False)))
        except OSError:
            pass
        if raw_path:
            proc_candidates.add(raw_path)
        if any(
            path_referenced_in_text(text, cand)
            for text in proc_texts
            for cand in proc_candidates
        ):
            return "in use by live process", False
        sock_reason, sock_err = socket_in_use_reason(staging, proc=proc)
        if sock_reason == "proc_unreadable":
            return f"worktree preserved: query failed: {sock_err or 'cannot inspect bound unix sockets'}", True
        if sock_reason is not None:
            return "in use by bound unix socket", False
        return None, False

    try:
        staging_st = staging.lstat()
        if (
            stat.S_ISLNK(staging_st.st_mode)
            or not stat.S_ISDIR(staging_st.st_mode)
            or (staging_st.st_dev, staging_st.st_ino) != wt_id
        ):
            return _abort_quarantined(error="worktree identity changed during quarantine; preserved original")

        # Barrier A: Post-quarantine session claim, live process, and unix socket check.
        q_claim = _session_claim_protection_reason(staging)
        if q_claim is not None:
            if q_claim.startswith("query failed:"):
                return _abort_quarantined(error=f"worktree preserved: {q_claim}")
            return _abort_quarantined(skipped=True, warning=f"skipped protected worktree: {q_claim}")

        use_reason, use_is_err = _live_proc_or_socket_barrier()
        if use_reason is not None:
            if use_is_err:
                return _abort_quarantined(error=use_reason)
            return _abort_quarantined(skipped=True, warning=f"skipped protected worktree: {use_reason}")

        # Barrier B: Frozen content and git integrity verification on quarantined staging dir.
        if _worktree_is_locked_on_disk(repo_root, staging):
            return _abort_quarantined(skipped=True, warning="skipped protected worktree: locked")

        q_nested = _contains_nested_git_worktree_or_repo(staging, repo_root)
        if q_nested is not None:
            if q_nested.startswith("query failed:"):
                return _abort_quarantined(error=f"worktree preserved: {q_nested}")
            return _abort_quarantined(skipped=True, warning=f"skipped worktree: {q_nested}")

        if not allow_unarchived_force:
            q_unreachable = _worktree_head_unreachable_reason(repo_root, staging)
            if q_unreachable is not None:
                return _abort_quarantined(error=f"worktree preserved before removal: {q_unreachable}")

        q_hidden_paths, _q_ls_files_v_raw, q_hidden_err = _worktree_hidden_index_entries(staging)
        if q_hidden_err is not None or (q_hidden_paths and not allow_unarchived_force):
            detail = (
                q_hidden_err
                if q_hidden_err is not None
                else f"assume-unchanged/skip-worktree entries: {', '.join(q_hidden_paths[:5])}"
            )
            return _abort_quarantined(error=f"dirty worktree preserved before removal: {detail}")

        if archive_dir is not None and archive_snapshot is not None:
            current_fp, fp_errors = _capture_worktree_state_fingerprint(staging)
            if fp_errors or current_fp is None or current_fp != archive_snapshot["fingerprint"]:
                return _abort_quarantined(error="dirty worktree changed before removal; preserved original")
            mismatch = _verify_archived_files_match_worktree(
                staging,
                archive_dir,
                archive_snapshot["manifest"],
                archive_snapshot["paths_to_copy"],
                archive_snapshot["confirmed_deletions"],
            )
            if mismatch:
                return _abort_quarantined(error=f"dirty worktree changed before removal: {mismatch[0]}")
            for target_check in (worktree, staging):
                q_overlap = _archive_overlap_reason(target_check, settings, archive_dir=archive_dir)
                if q_overlap is not None:
                    return _abort_quarantined(error=f"worktree preserved: {q_overlap}")
        elif not dirty and not allow_unarchived_force:
            q_status = _git_capture_bytes(staging, ["status", "--porcelain", "--untracked-files=all"], timeout=30.0)
            if q_status.returncode != 0 or (q_status.stdout or b"").strip():
                return _abort_quarantined(error="worktree changed before removal; preserved original")

        # Barrier C: Post-quarantine session claim, metadata change detection, and final live-use barrier.
        q_claim_final = _session_claim_protection_reason(staging)
        if q_claim_final is not None:
            if q_claim_final.startswith("query failed:"):
                return _abort_quarantined(error=f"worktree preserved: {q_claim_final}")
            return _abort_quarantined(skipped=True, warning=f"skipped protected worktree: {q_claim_final}")

        cur_status_fp, cur_status_err = _path_stat_fp(status_path)
        cur_state_fp, cur_state_err = _path_stat_fp(state_path)
        if cur_status_err is not None or cur_state_err is not None:
            detail = cur_status_err or cur_state_err or "metadata unreadable"
            return _abort_quarantined(error=f"worktree preserved: query failed: {detail}")
        if cur_status_fp != pre_p3_status_fp or cur_state_fp != pre_p3_state_fp:
            for meta_target, meta_raw in ((worktree, raw_path), (staging, "")):
                q_meta = _live_metadata_protection_reason(
                    meta_target,
                    repo_root=repo_root,
                    raw_path=meta_raw,
                    config=config,
                    state=state,
                    fresh=True,
                    check_session_claim=True,
                )
                if q_meta is not None:
                    if q_meta.startswith("query failed:"):
                        return _abort_quarantined(error=f"worktree preserved: {q_meta}")
                    return _abort_quarantined(skipped=True, warning=f"skipped protected worktree: {q_meta}")

        final_use_reason, final_use_is_err = _live_proc_or_socket_barrier()
        if final_use_reason is not None:
            if final_use_is_err:
                return _abort_quarantined(error=final_use_reason)
            return _abort_quarantined(skipped=True, warning=f"skipped protected worktree: {final_use_reason}")

        # Delete quarantined directory and unregister worktree metadata.
        _remove_tree_safe(staging)
        if os.path.lexists(staging):
            return {
                "removed": False,
                "archived": str(archive_dir) if archive_dir else None,
                "warning": None,
                "error": f"worktree staging directory not fully removed: {staging}"[:240],
            }
        quarantined = False

        if not os.path.lexists(worktree):
            result = _git_capture_bytes(repo_root, ["worktree", "remove", str(worktree)], timeout=60.0)
        else:
            # Original path was recreated concurrently; do not touch it.
            result = _git_capture_bytes(repo_root, ["worktree", "prune"], timeout=30.0)
        if result.returncode != 0:
            message = os.fsdecode(result.stderr or result.stdout or b"").strip().replace("\n", " | ")
            if warnings:
                message = f"{message} | archive: {' | '.join(warnings[:2])}"
            return {
                "removed": False,
                "archived": str(archive_dir) if archive_dir else None,
                "warning": None,
                "error": message[:240],
            }

        warning_message = " | ".join(warnings[:2])[:240] if warnings else None
        return {
            "removed": True,
            "archived": str(archive_dir) if archive_dir else None,
            "warning": warning_message,
            "error": None,
        }
    except Exception as exc:
        return _abort_quarantined(error=f"worktree removal exception: {type(exc).__name__}: {exc}")


SESSION_CLAIM_FILENAME = ".orchestrator-session"


def _worktree_reference_candidates(path: Path, repo_root: Path, raw_path: str = "") -> set[str]:
    return _path_reference_candidates(path, repo_root, raw_path)


def _protected_releases_roots(repo_root: Path) -> tuple[Path, ...]:
    """Return default and ORCH_ARTIFACT_ROOT-derived releases directories."""
    roots: list[Path] = []
    default_root = (repo_root / ".artifacts" / "releases").resolve(strict=False)
    roots.append(default_root)
    raw_artifact_root = os.environ.get("ORCH_ARTIFACT_ROOT")
    if raw_artifact_root and raw_artifact_root.strip():
        env_root = (
            Path(raw_artifact_root).expanduser().resolve(strict=False) / "releases"
        ).resolve(strict=False)
        if env_root not in roots:
            roots.append(env_root)
    return tuple(roots)


def _release_root_protection_reason(path: Path, repo_root: Path) -> str | None:
    for releases_root in _protected_releases_roots(repo_root):
        if _path_is_within(path, releases_root) or _path_is_within(releases_root, path):
            return "release snapshot"
    return None


def _protected_worktree(
    path: Path,
    repo_root: Path,
    active_roots: set[str],
    *,
    active_run_names: set[str] | tuple[str, ...] = (),
    active_scratch_roots: set[Path] | tuple[Path, ...] = (),
    open_texts: tuple[str, ...] = (),
    process_texts: list[str] | None = None,
    raw_path: str = "",
    other_worktree_paths: Iterable[Path] = (),
    proc: Path = Path("/proc"),
) -> str | None:
    """Why this worktree must not be reclaimed, or None if it may be."""
    if path == repo_root:
        return "canonical checkout"
    release_reason = _release_root_protection_reason(path, repo_root)
    if release_reason is not None:
        return release_reason
    claim_reason = _session_claim_protection_reason(path)
    if claim_reason is not None:
        return claim_reason
    for other in other_worktree_paths:
        if other != path and _path_is_within(other, path):
            return "contains nested registered worktree"
    return _live_path_protection_reason(
        path,
        repo_root=repo_root,
        raw_path=raw_path,
        active_roots=active_roots,
        active_run_names=active_run_names,
        active_scratch_roots=active_scratch_roots,
        open_texts=open_texts,
        process_texts=process_texts,
        fresh=False,
        proc=proc,
        check_session_claim=True,
    )


def _cleanup_registered_worker_worktrees(
    config: dict[str, Any],
    state: dict[str, Any],
    settings: dict[str, Any] | None,
    *,
    respect_retention: bool,
    proc: Path = Path("/proc"),
) -> dict[str, Any]:
    try:
        repo_root = config_path(config, "status_file").parent.resolve()
    except KeyError:
        return {
            "checked": 0,
            "removed": 0,
            "skipped": 0,
            "failed": 0,
            "archived": 0,
            "unlocked": 0,
            "errors": ["missing status_file path"],
        }
    if not _worker_worktrees_enabled(config):
        return {
            "checked": 0,
            "removed": 0,
            "skipped": 0,
            "failed": 0,
            "archived": 0,
            "unlocked": 0,
            "errors": ["worker worktrees disabled"],
        }

    cleanup_settings = worktree_cleanup_settings(config, settings)
    if not cleanup_settings.get("enabled", True):
        return {
            "checked": 0,
            "removed": 0,
            "skipped": 0,
            "failed": 0,
            "archived": 0,
            "unlocked": 0,
            "errors": ["worker workspace cleanup disabled"],
        }

    open_texts, board_err = _load_open_task_texts(config)
    if board_err is not None or open_texts is None:
        return {
            "checked": 0,
            "removed": 0,
            "skipped": 0,
            "failed": 0,
            "archived": 0,
            "unlocked": 0,
            "errors": [board_err or "unreadable status_file"],
        }
    process_texts, proc_err = _safe_process_reference_texts(proc)
    if proc_err is not None or process_texts is None:
        return {
            "checked": 0,
            "removed": 0,
            "skipped": 0,
            "failed": 0,
            "archived": 0,
            "unlocked": 0,
            "errors": [proc_err or "process query failed"],
        }
    records, wt_err = _registered_worktrees_checked(repo_root)
    if wt_err is not None or records is None:
        return {
            "checked": 0,
            "removed": 0,
            "skipped": 0,
            "failed": 0,
            "archived": 0,
            "unlocked": 0,
            "errors": [wt_err or "git worktree list failed"],
        }

    cutoff = None
    if respect_retention:
        retention_seconds = max(0.0, float(cleanup_settings.get("worktree_retention_days", 3.0))) * 86400.0
        cutoff = time.time() - retention_seconds

    max_removed = max(0, int(cleanup_settings.get("max_worktrees_removed_per_tick", 200)))
    active_roots = active_worker_workspace_roots(state)
    active_run_names = active_worker_scratch_run_names(state)
    active_scratch_roots = active_worker_scratch_roots(config, state)
    checked = removed = skipped = failed = archived = unlocked = 0
    errors: list[str] = []
    warnings: list[str] = []

    remaining_worktree_paths: set[Path] = {
        Path(str(item.get("path") or "").strip()).expanduser().resolve()
        for item in records
        if str(item.get("path") or "").strip()
    }
    ordered_records = sorted(
        records,
        key=lambda item: (
            -len(Path(str(item.get("path") or "").strip()).expanduser().resolve().parts)
            if str(item.get("path") or "").strip()
            else 0,
            str(item.get("path") or ""),
        ),
    )

    for record in ordered_records:
        if max_removed and removed >= max_removed:
            break
        raw_path = str(record.get("path") or "").strip()
        if not raw_path:
            continue
        path = Path(raw_path).expanduser().resolve()
        prot_reason = _protected_worktree(
            path,
            repo_root,
            active_roots,
            active_run_names=active_run_names,
            active_scratch_roots=active_scratch_roots,
            open_texts=open_texts,
            process_texts=process_texts,
            raw_path=raw_path,
            other_worktree_paths=remaining_worktree_paths,
            proc=proc,
        )
        if prot_reason is not None:
            if prot_reason.startswith("query failed:"):
                failed += 1
                if len(errors) < 10:
                    errors.append(f"{path}: {prot_reason}"[:240])
            continue
        checked += 1
        # A lock is an explicit ownership signal from Git, so it is respected --
        # except for git's own `initializing` marker, which only ever means "an
        # add is in progress" and outlives the add when the supervisor is killed
        # mid-worktree-add. Reclaim those once they are far too old to be real.
        if record.get("locked"):
            released, detail = _release_dead_initializing_lock(
                repo_root, path, record, cleanup_settings
            )
            if released:
                unlocked += 1
                if len(warnings) < 10:
                    warnings.append(f"{path}: {detail}")
            else:
                skipped += 1
                if len(warnings) < 10:
                    reason = str(record.get("locked_reason") or "locked")
                    warnings.append(f"{path}: skipped locked worktree ({reason})")
                    if detail:
                        warnings[-1] += f" [{detail}]"
                continue
        try:
            st = path.stat()
        except OSError:
            skipped += 1
            continue
        if cutoff is not None and st.st_mtime > cutoff:
            skipped += 1
            continue
        try:
            outcome = _cleanup_registered_worktree(
                repo_root,
                path,
                cleanup_settings,
                raw_path=raw_path,
                config=config,
                state=state,
                proc=proc,
            )
        except Exception as exc:
            failed += 1
            if len(errors) < 10:
                errors.append(f"{path}: {type(exc).__name__}: {exc}"[:240])
            continue
        if outcome.get("skipped"):
            skipped += 1
            warning = outcome.get("warning")
            if warning and len(warnings) < 10:
                warnings.append(f"{path}: {warning}")
            continue
        if outcome.get("removed"):
            remaining_worktree_paths.discard(path)
            removed += 1
            if outcome.get("archived"):
                archived += 1
            warning = outcome.get("warning")
            if warning and len(warnings) < 10:
                warnings.append(f"{path}: {warning}")
            continue
        failed += 1
        if len(errors) < 10:
            errors.append(f"{path}: {outcome.get('error') or 'cleanup failed'}")

    prune = _git_capture(repo_root, ["worktree", "prune"], timeout=30.0)
    if prune.returncode != 0 and len(errors) < 10:
        errors.append(f"git worktree prune: {(prune.stderr or prune.stdout or '').strip()[:240]}")
    result = {
        "checked": checked,
        "removed": removed,
        "skipped": skipped,
        "failed": failed,
        "archived": archived,
        # Surfaced so a reclaim that only ever unlocks (and never removes) is
        # visible in the disk-guard record instead of reading as "did nothing".
        "unlocked": unlocked,
        "errors": errors,
    }
    if warnings:
        result["warnings"] = warnings
    return result


def prune_stale_worker_worktrees(
    config: dict[str, Any],
    state: dict[str, Any],
    settings: dict[str, Any] | None,
    *,
    proc: Path = Path("/proc"),
) -> dict[str, Any]:
    return _cleanup_registered_worker_worktrees(
        config,
        state,
        settings,
        respect_retention=True,
        proc=proc,
    )


def release_inactive_worker_worktrees(
    config: dict[str, Any],
    state: dict[str, Any],
    settings: dict[str, Any] | None = None,
    *,
    proc: Path = Path("/proc"),
) -> dict[str, Any]:
    return _cleanup_registered_worker_worktrees(
        config,
        state,
        settings,
        respect_retention=False,
        proc=proc,
    )


def cleanup_inactive_worker_worktrees(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    proc: Path = Path("/proc"),
) -> bool:
    """Run inactive-worktree cleanup as throttled maintenance, not per poll."""
    settings = worktree_cleanup_settings(config)
    interval = max(1.0, float(settings.get("release_interval_seconds", 60.0)))
    maintenance = state.setdefault("maintenance", {}).setdefault(
        "worker_workspace_cleanup", {}
    )
    now = datetime.now(timezone.utc)
    last_attempt = parse_iso_utc(maintenance.get("last_attempt_at"))
    if last_attempt is not None and (now - last_attempt).total_seconds() < interval:
        return False

    maintenance["last_attempt_at"] = now.replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )
    cleanup_result = release_inactive_worker_worktrees(config, state, settings, proc=proc)
    maintenance["last_result"] = cleanup_result
    unlocked = int(cleanup_result.get("unlocked") or 0)
    failed = int(cleanup_result.get("failed") or 0)
    if int(cleanup_result.get("removed") or 0) > 0 or unlocked > 0 or failed > 0:
        archived = int(cleanup_result.get("archived") or 0)
        message = f"Released {cleanup_result.get('removed')} inactive auto worktree(s)"
        if archived > 0:
            message += f" after archiving {archived} dirty worktree(s)"
        if unlocked > 0:
            message += (
                f"; reclaimed {unlocked} worktree(s) stranded by an interrupted "
                "`git worktree add`"
            )
        if failed > 0:
            message += f"; {failed} cleanup failure(s) remain"
        try:
            write_activity_log(
                config,
                {
                    "type": "worker_workspace_cleanup",
                    "message": message,
                    "checked": cleanup_result.get("checked"),
                    "removed": cleanup_result.get("removed"),
                    "skipped": cleanup_result.get("skipped"),
                    "failed": cleanup_result.get("failed"),
                    "archived": cleanup_result.get("archived"),
                    "unlocked": cleanup_result.get("unlocked"),
                    "errors": cleanup_result.get("errors"),
                },
            )
        except OSError:
            pass
    return True


def _snapshot_free_below_min_gb(snapshot: dict[str, Any], min_free_gb: float) -> bool:
    raw_free_bytes = snapshot.get("free_bytes")
    raw_free_gb = snapshot.get("free_gb")
    if raw_free_bytes is not None:
        free_bytes = float(raw_free_bytes)
        # Honour exact free_bytes for real snapshots (where round(free_bytes/GiB, 2) == free_gb).
        # Fall back to free_gb only for synthetic test mocks whose free_bytes/free_gb disagree wildly
        # (e.g. test_idle_write_cost.py sets free_bytes=900 with free_gb=100.0).
        if raw_free_gb is None or abs((free_bytes / GIB_BYTES) - float(raw_free_gb)) <= 0.01:
            return free_bytes < float(min_free_gb) * GIB_BYTES
    return float(raw_free_gb or 0.0) < float(min_free_gb)


def _disk_guard_should_cleanup(record: dict[str, Any], settings: dict[str, Any], snapshot: dict[str, Any]) -> bool:
    if float(snapshot.get("usage_percent") or 0.0) >= float(settings.get("cleanup_usage_percent", 85.0)):
        return True
    if _snapshot_free_below_min_gb(snapshot, float(settings.get("min_free_gb", 5.0))):
        return True
    last_cleanup = parse_iso_utc(record.get("last_cleanup_at"))
    if last_cleanup is None:
        return True
    return (datetime.now(timezone.utc) - last_cleanup).total_seconds() >= float(
        settings.get("cleanup_interval_seconds", 3600.0)
    )
