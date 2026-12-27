"""Age out orchestrator run artifacts that nothing still points at.

The disk guard reclaims worktrees and nothing else, so everything the fleet
writes per run accumulated without a ceiling: 491 MB across 3917 worker logs,
7099 chair-review files, 895 worker results. None of it was ever pruned, and
none of it is referenced once the run that produced it is finished -- the
supervisor already treats a missing worker log as normal (`if not
log_path.exists()`).

Evidence is deliberately absent from the targets below. Acceptance evidence is
the record a task's `done` was derived from; ageing that out would quietly
weaken the gate that SUPERVISOR_OPERATING_MODEL.md describes. It is small
(1.5 MB), so there is nothing to trade for.
"""
from __future__ import annotations

import errno
import fcntl
import fnmatch
import json
import os
import stat as stat_mod
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from common import config_path
from control_plane.domain.worker_lifecycle import ACTIVE_WORKER_STATUSES
from control_plane.infra.scratch_cleanup import (
    open_task_texts,
    path_referenced_in_text,
    process_reference_texts,
    resolve_referenced_paths,
    resolved_paths_reference_target,
    socket_in_use_reason,
)
from control_plane.infra.worktree_maintenance import (
    _contains_nested_git_worktree_or_repo,
    _registered_worktrees_checked,
    _worktree_head_unreachable_reason,
    _worktree_hidden_index_entries,
)


# (directory, glob, config key for retention days, default days)
RETENTION_TARGETS: tuple[tuple[str, str, str, float], ...] = (
    ("logs", "*.log", "worker_log_retention_days", 14.0),
    ("chair-reviews", "**/*", "chair_review_retention_days", 14.0),
    ("worker-results", "*", "worker_result_retention_days", 14.0),
)


def artifact_retention_settings(config: dict[str, Any]) -> dict[str, Any]:
    supervisor = config.get("supervisor") if isinstance(config.get("supervisor"), dict) else {}
    raw = supervisor.get("artifact_retention")
    settings = dict(raw) if isinstance(raw, dict) else {}
    settings.setdefault("enabled", True)
    for _directory, _glob, key, default in RETENTION_TARGETS:
        settings.setdefault(key, default)
    settings.setdefault("max_removed_per_sweep", 5000)
    return settings


def referenced_paths(state: dict[str, Any]) -> set[str]:
    """Every filesystem-looking string the live runtime state still points at.

    Deliberately not an allowlist of known fields (`log_path`, `result_path`,
    the chair review's report and decision paths, ...). That document is large
    and grows a new path-shaped field whenever a subsystem is added, so an
    enumeration would be wrong the first time someone forgets to extend it --
    and being wrong here means deleting a file something is about to read.
    """
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str) and "/" in node:
            found.add(node)

    walk(state)
    return found


def _status_fp_from_stat(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _read_open_task_texts_with_fp(
    status_path: Path,
) -> tuple[tuple[str, ...], tuple[int, int, int, int, int]]:
    with status_path.open("rb") as handle:
        st_before = os.fstat(handle.fileno())
        raw = handle.read()
        st_after = os.fstat(handle.fileno())
    fp_before = _status_fp_from_stat(st_before)
    if fp_before != _status_fp_from_stat(st_after):
        raise OSError(errno.EAGAIN, "status_file changed during read")
    board = json.loads(raw.decode("utf-8"))
    return open_task_texts(board), fp_before


def _load_open_task_texts_for_retention(
    config: dict[str, Any],
    base: Path,
) -> tuple[tuple[str, ...] | None, Path, str | None, Path | None, tuple[int, int, int, int, int] | None]:
    paths = config.get("paths") if isinstance(config.get("paths"), dict) else {}
    if paths.get("status_file"):
        try:
            status_path = config_path(config, "status_file")
        except KeyError as exc:
            return None, base.parent.resolve(strict=False), str(exc)[:240], None, None
        repo_root = status_path.parent.resolve(strict=False)
        try:
            open_texts, fp = _read_open_task_texts_with_fp(status_path)
            return open_texts, repo_root, None, status_path, fp
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return None, repo_root, f"unreadable status_file: {exc}"[:240], status_path, None
    repo_root = base.parent.resolve(strict=False)
    default_status = base.parent / "ai-status.json"
    if os.path.lexists(default_status):
        try:
            open_texts, fp = _read_open_task_texts_with_fp(default_status)
            return open_texts, repo_root, None, default_status, fp
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return None, repo_root, f"unreadable status_file: {exc}"[:240], default_status, None
    return (), repo_root, None, None, None


def _refresh_status_if_changed(
    status_path: Path | None,
    status_fp: tuple[int, int, int, int, int] | None,
    open_texts: tuple[str, ...],
    default_status_path: Path | None,
) -> tuple[tuple[str, ...], Path | None, tuple[int, int, int, int, int] | None, str | None]:
    if status_path is None and default_status_path is not None and os.path.lexists(default_status_path):
        status_path = default_status_path
        status_fp = None
    if status_path is None:
        return open_texts, None, None, None
    try:
        current_fp = _status_fp_from_stat(status_path.stat())
    except OSError as exc:
        return open_texts, status_path, status_fp, f"unreadable status_file: {exc}"[:240]
    if current_fp != status_fp:
        try:
            fresh_open_texts, fresh_fp = _read_open_task_texts_with_fp(status_path)
            return fresh_open_texts, status_path, fresh_fp, None
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return open_texts, status_path, status_fp, f"unreadable status_file: {exc}"[:240]
    return open_texts, status_path, status_fp, None


def _path_candidates(path: Path, repo_root: Path | None) -> set[str]:
    candidates = {str(path)}
    try:
        resolved = path.resolve(strict=False)
        candidates.add(str(resolved))
    except OSError:
        resolved = path
    if repo_root is not None:
        roots = {repo_root}
        try:
            roots.add(repo_root.resolve(strict=False))
        except OSError:
            pass
        for item in (path, resolved):
            for root in roots:
                try:
                    rel = item.relative_to(root).as_posix()
                except ValueError:
                    continue
                if rel and rel != ".":
                    candidates.add(rel)
                    candidates.add(f"./{rel}")
    return candidates


def _has_relative_leading_boundary(text: str, start: int) -> bool:
    if start <= 0:
        return True
    before = text[start - 1]
    if before == "/":
        return False
    return not (before.isascii() and (before.isalnum() or before in ("_", "-", ".")))


def _candidate_referenced_in_text(text: str, candidate: str) -> bool:
    if not candidate:
        return False
    if candidate.startswith("/"):
        return path_referenced_in_text(text, candidate)
    start = text.find(candidate)
    while start >= 0:
        end = start + len(candidate)
        after = text[end:end + 1]
        if _has_relative_leading_boundary(text, start) and not (
            after.isascii() and (after.isalnum() or after in ("_", "-"))
        ):
            return True
        start = text.find(candidate, end)
    return False


def _dir_referenced_in_text(text: str, dir_str: str) -> bool:
    """True when `text` references directory `dir_str` itself (with optional trailing `/`).

    Avoids matching a specific sibling/child file path like `<dir_str>/other.md`
    as a reference to the whole directory, and prevents relative candidates from
    matching inside an unrelated absolute path.
    """
    normalized = dir_str.rstrip("/")
    if not normalized:
        return False
    is_abs = normalized.startswith("/")
    start = text.find(normalized)
    while start >= 0:
        end = start + len(normalized)
        after = text[end:end + 1]
        if is_abs or _has_relative_leading_boundary(text, start):
            if after == "/":
                after2 = text[end + 1:end + 2]
                if not (after2 and after2.isascii() and (after2.isalnum() or after2 in ("_", "-", "."))):
                    return True
                if after2 == "." and text[end + 2:end + 3] in ("", "/"):
                    return True
            elif not (after and after.isascii() and (after.isalnum() or after in ("_", "-", "."))):
                return True
        start = text.find(normalized, end)
    return False


def _ancestor_dir_candidates(path: Path, stop_root: Path, repo_root: Path | None) -> set[str]:
    candidates: set[str] = set()
    try:
        stop_resolved = stop_root.resolve(strict=False)
    except OSError:
        stop_resolved = stop_root
    roots = {repo_root} if repo_root is not None else set()
    if repo_root is not None:
        try:
            roots.add(repo_root.resolve(strict=False))
        except OSError:
            pass
    node = path.parent
    while True:
        candidates.add(str(node))
        try:
            node_resolved = node.resolve(strict=False)
        except OSError:
            node_resolved = node
        candidates.add(str(node_resolved))
        for base in roots:
            for item in (node, node_resolved):
                try:
                    rel = item.relative_to(base).as_posix()
                except ValueError:
                    continue
                if rel and rel != ".":
                    candidates.add(rel)
                    candidates.add(f"./{rel}")
        if node == stop_root or node_resolved == stop_resolved:
            break
        parent = node.parent
        if parent == node:
            break
        node = parent
    return candidates


def _protected(
    path: Path,
    referenced: set[str],
    *,
    open_texts: tuple[str, ...] = (),
    proc_texts: list[str] | tuple[str, ...] = (),
    repo_root: Path | None = None,
    target_root: Path | None = None,
    resolved_refs: set[Path] | None = None,
) -> bool:
    candidates = _path_candidates(path, repo_root)
    if any(candidate in referenced for candidate in candidates):
        return True
    if referenced and any(
        _candidate_referenced_in_text(text, candidate)
        for text in referenced
        for candidate in candidates
    ):
        return True
    if open_texts and any(
        _candidate_referenced_in_text(text, candidate)
        for text in open_texts
        for candidate in candidates
    ):
        return True
    proc_candidates = _path_candidates(path, None)
    if proc_texts and any(
        path_referenced_in_text(text, candidate)
        for text in proc_texts
        for candidate in proc_candidates
    ):
        return True
    if target_root is not None:
        dir_candidates = _ancestor_dir_candidates(path, target_root, repo_root)
        if dir_candidates:
            for texts in (referenced, open_texts):
                if texts and any(
                    _dir_referenced_in_text(text, candidate)
                    for text in texts
                    for candidate in dir_candidates
                ):
                    return True
        proc_dir_candidates = _ancestor_dir_candidates(path, target_root, None)
        if proc_dir_candidates and proc_texts and any(
            _dir_referenced_in_text(text, candidate)
            for text in proc_texts
            for candidate in proc_dir_candidates
        ):
            return True
    base_roots = (repo_root,) if repo_root is not None else ()
    if resolved_refs is not None:
        eff_resolved = resolved_refs
    elif referenced or open_texts:
        eff_resolved = resolve_referenced_paths((*referenced, *open_texts), base_roots=base_roots)
    else:
        eff_resolved = set()
    if eff_resolved and resolved_paths_reference_target(
        eff_resolved,
        (path,),
        match_ancestors=(target_root is not None),
        ancestor_within=target_root,
        forbidden_ancestor_roots=base_roots,
    ):
        return True
    return False


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _candidates(root: Path, glob: str) -> Iterable[Path]:
    """Yield regular non-symlink files inside `root` without following symlinks."""
    try:
        root_st = root.lstat()
    except FileNotFoundError:
        return ()
    if stat_mod.S_ISLNK(root_st.st_mode) or not stat_mod.S_ISDIR(root_st.st_mode):
        raise OSError(errno.ELOOP, f"refused symlink or non-directory retention target: {root}")
    root_resolved = root.resolve()
    recursive = glob.startswith("**/")
    pattern = glob[3:] if recursive else glob
    found: list[Path] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                for child in it:
                    try:
                        info = child.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat_mod.S_ISLNK(info.st_mode):
                        continue
                    child_path = Path(child.path)
                    if stat_mod.S_ISDIR(info.st_mode):
                        if recursive and _is_within(child_path, root_resolved):
                            pending.append(child_path)
                        continue
                    if (
                        stat_mod.S_ISREG(info.st_mode)
                        and fnmatch.fnmatch(child.name, pattern)
                        and _is_within(child_path, root_resolved)
                    ):
                        found.append(child_path)
        except OSError:
            continue
    return found


def prune_runtime_artifacts(
    config: dict[str, Any],
    state: dict[str, Any],
    settings: dict[str, Any] | None = None,
    *,
    proc: Path = Path("/proc"),
) -> dict[str, Any]:
    """Remove run artifacts older than their retention, keeping referenced ones.

    Returns a per-directory report; the caller decides whether it is worth
    logging. An empty sweep is reported as zeros rather than omitted, so
    "retention ran and found nothing" is distinguishable from "retention never
    ran" -- the ambiguity that let the disk guard look healthy while reclaiming
    nothing for two weeks.
    """
    resolved = artifact_retention_settings(config)
    if isinstance(settings, dict):
        resolved.update(settings)
    if not resolved.get("enabled", True):
        return {"enabled": False, "removed": 0, "bytes": 0, "directories": {}}

    empty_dirs = {
        directory: {"removed": 0, "kept": 0, "skipped_referenced": 0, "bytes": 0}
        for directory, _glob, _key, _default in RETENTION_TARGETS
    }
    try:
        base = config_path(config, "state_file").parent
    except KeyError as exc:
        # Housekeeping must never take down its caller. The disk guard is a
        # dispatch-safety mechanism; it does not get to fail because a log
        # directory could not be located.
        return {"enabled": True, "removed": 0, "bytes": 0, "directories": {}, "errors": [str(exc)]}
    try:
        base_st = base.lstat()
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return {"enabled": True, "removed": 0, "bytes": 0, "directories": empty_dirs, "errors": []}
        return {
            "enabled": True,
            "removed": 0,
            "bytes": 0,
            "directories": empty_dirs,
            "errors": [f"retention base unreadable: {exc}"[:240]],
        }
    if stat_mod.S_ISLNK(base_st.st_mode) or not stat_mod.S_ISDIR(base_st.st_mode):
        return {
            "enabled": True,
            "removed": 0,
            "bytes": 0,
            "directories": empty_dirs,
            "errors": [f"refused symlink or non-directory retention base: {base}"[:240]],
        }
    base_resolved = base.resolve()
    open_texts, repo_root, board_err, status_path, status_fp = _load_open_task_texts_for_retention(config, base)
    if board_err is not None or open_texts is None:
        return {
            "enabled": True,
            "removed": 0,
            "bytes": 0,
            "directories": empty_dirs,
            "errors": [board_err or "unreadable status_file"],
        }
    default_status_path = base.parent / "ai-status.json"
    try:
        proc_texts = process_reference_texts(proc)
    except OSError as exc:
        return {
            "enabled": True,
            "removed": 0,
            "bytes": 0,
            "directories": empty_dirs,
            "errors": [f"process query failed: {exc}"[:240]],
        }
    referenced = referenced_paths(state)
    budget = max(0, int(resolved.get("max_removed_per_sweep", 5000)))
    now = time.time()

    removed_total = 0
    bytes_total = 0
    directories: dict[str, dict[str, int]] = {}
    errors: list[str] = []
    aborted = False

    for directory, glob, key, _default in RETENTION_TARGETS:
        retention_days = max(0.0, float(resolved.get(key, 0.0)))
        cutoff = now - retention_days * 86400.0
        removed = kept = skipped_referenced = 0
        freed = 0
        target_root = base / directory
        target_st: os.stat_result | None = None
        if not aborted:
            try:
                target_st = target_root.lstat()
            except FileNotFoundError:
                candidate_iter: Iterable[Path] = ()
                target_resolved = None
            except OSError as exc:
                errors.append(f"retention target unreadable: {target_root}: {exc}"[:240])
                candidate_iter = ()
                target_resolved = None
            else:
                if stat_mod.S_ISLNK(target_st.st_mode) or not stat_mod.S_ISDIR(target_st.st_mode):
                    errors.append(f"refused symlink or non-directory retention target: {target_root}"[:240])
                    candidate_iter = ()
                    target_resolved = None
                else:
                    target_resolved = target_root.resolve()
                    if not _is_within(target_resolved, base_resolved) or target_resolved == base_resolved:
                        errors.append(f"refused out-of-bounds retention target: {target_root}"[:240])
                        candidate_iter = ()
                        target_resolved = None
                    else:
                        try:
                            candidate_iter = _candidates(target_root, glob)
                        except OSError as exc:
                            errors.append(str(exc)[:240])
                            candidate_iter = ()
                            target_resolved = None
            for path in candidate_iter:
                if removed_total >= budget:
                    break
                try:
                    stat = path.lstat()
                except OSError:
                    continue
                if stat_mod.S_ISLNK(stat.st_mode) or not stat_mod.S_ISREG(stat.st_mode):
                    continue
                if stat.st_mtime > cutoff:
                    kept += 1
                    continue
                if _protected(
                    path,
                    referenced,
                    open_texts=open_texts,
                    proc_texts=proc_texts,
                    repo_root=repo_root,
                    target_root=target_root,
                ):
                    skipped_referenced += 1
                    continue
                try:
                    proc_texts = process_reference_texts(proc)
                except OSError as exc:
                    errors.append(f"process query failed: {exc}"[:240])
                    aborted = True
                    break
                open_texts, status_path, status_fp, refresh_err = _refresh_status_if_changed(
                    status_path, status_fp, open_texts, default_status_path
                )
                if refresh_err is not None:
                    errors.append(refresh_err)
                    aborted = True
                    break
                if _protected(
                    path,
                    referenced,
                    open_texts=open_texts,
                    proc_texts=proc_texts,
                    repo_root=repo_root,
                    target_root=target_root,
                ):
                    skipped_referenced += 1
                    continue
                if target_resolved is None or target_st is None:
                    break
                try:
                    t_recheck = target_root.lstat()
                    p_recheck = path.lstat()
                except OSError:
                    continue
                if (
                    stat_mod.S_ISLNK(t_recheck.st_mode)
                    or not stat_mod.S_ISDIR(t_recheck.st_mode)
                    or (t_recheck.st_dev, t_recheck.st_ino) != (target_st.st_dev, target_st.st_ino)
                    or stat_mod.S_ISLNK(p_recheck.st_mode)
                    or not stat_mod.S_ISREG(p_recheck.st_mode)
                    or not _is_within(path, target_resolved)
                ):
                    errors.append(f"refused unsafe retention unlink: {path}"[:240])
                    continue
                if (
                    _status_fp_from_stat(p_recheck) != _status_fp_from_stat(stat)
                    or p_recheck.st_mtime > cutoff
                ):
                    kept += 1
                    continue
                prev_fp = status_fp
                open_texts, status_path, status_fp, refresh_err = _refresh_status_if_changed(
                    status_path, status_fp, open_texts, default_status_path
                )
                if refresh_err is not None:
                    errors.append(refresh_err)
                    aborted = True
                    break
                # Always re-check with freshly resolved symlinks right before unlink.
                if _protected(
                    path,
                    referenced,
                    open_texts=open_texts,
                    proc_texts=proc_texts,
                    repo_root=repo_root,
                    target_root=target_root,
                ):
                    skipped_referenced += 1
                    continue
                try:
                    path.unlink()
                except OSError as exc:
                    if len(errors) < 10:
                        errors.append(f"{path}: {exc}")
                    continue
                removed += 1
                removed_total += 1
                freed += stat.st_size
                bytes_total += stat.st_size
        directories[directory] = {
            "removed": removed,
            "kept": kept,
            "skipped_referenced": skipped_referenced,
            "bytes": freed,
        }

    if not aborted:
        open_texts, status_path, status_fp, refresh_err = _refresh_status_if_changed(
            status_path, status_fp, open_texts, default_status_path
        )
        if refresh_err is not None:
            errors.append(refresh_err)
        else:
            _prune_empty_dirs(
                base / "chair-reviews",
                referenced=referenced,
                open_texts=open_texts,
                proc_texts=proc_texts,
                repo_root=repo_root,
            )

    return {
        "enabled": True,
        "removed": removed_total,
        "bytes": bytes_total,
        "directories": directories,
        "errors": errors,
    }


def _pid_alive(pid: Any) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False
    return True


def _protected_state_refs(state: dict[str, Any]) -> set[str]:
    refs: set[str] = set()
    for key, value in state.items():
        if key == "workers":
            continue
        refs.update(referenced_paths({key: value}))
    workers = state.get("workers")
    if isinstance(workers, dict):
        for worker in workers.values():
            if not isinstance(worker, dict):
                continue
            status = str(worker.get("status") or "").strip().lower()
            if status in ACTIVE_WORKER_STATUSES or _pid_alive(worker.get("pid")):
                refs.update(referenced_paths(worker))
    return refs


def _release_is_protected(
    release_path: Path,
    *,
    repo_root: Path,
    artifact_root: Path,
    state_refs: set[str],
    open_texts: tuple[str, ...],
    proc_texts: list[str] | tuple[str, ...],
) -> bool:
    candidates = _path_candidates(release_path, repo_root) | _path_candidates(release_path, artifact_root)
    if any(cand in state_refs for cand in candidates):
        return True
    for texts in (state_refs, open_texts):
        if texts and any(_candidate_referenced_in_text(text, cand) for text in texts for cand in candidates):
            return True
    proc_candidates = _path_candidates(release_path, None)
    if proc_texts and any(path_referenced_in_text(text, cand) for text in proc_texts for cand in proc_candidates):
        return True
    if state_refs or open_texts:
        base_roots = (repo_root, artifact_root)
        resolved_refs = resolve_referenced_paths((*state_refs, *open_texts), base_roots=base_roots)
        if resolved_refs and resolved_paths_reference_target(
            resolved_refs,
            (release_path,),
            match_ancestors=False,
        ):
            return True
    return False


def _append_release_audit(artifact_root: Path, payload: dict[str, Any]) -> None:
    audit_log = artifact_root / ".orchestrator" / "release-lifecycle.jsonl"
    try:
        audit_log.parent.mkdir(parents=True, exist_ok=True)
        with audit_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
    except OSError:
        pass


def _live_protected_release_names(
    artifact_root: Path,
    releases_dir: Path,
    keep: int,
) -> tuple[set[str] | None, str | None]:
    protected: set[str] = set()
    manifest_path = artifact_root / "orchestrator-release.json"
    if os.path.lexists(manifest_path):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            return None, f"unreadable release manifest: {exc}"[:240]
        if not isinstance(manifest, dict):
            return None, "unreadable release manifest: not a JSON object"
        active_name = manifest.get("active")
        if isinstance(active_name, str) and active_name:
            protected.add(active_name)
        previous = manifest.get("previous")
        if isinstance(previous, list):
            for name in previous:
                if isinstance(name, str) and name:
                    protected.add(name)
    try:
        entries = list(releases_dir.iterdir())
    except OSError as exc:
        return None, f"unreadable releases_dir: {exc}"[:240]
    real_dirs: list[tuple[float, str]] = []
    for entry in entries:
        try:
            st = entry.lstat()
        except OSError:
            continue
        if stat_mod.S_ISLNK(st.st_mode):
            try:
                protected.add(entry.resolve(strict=False).name)
            except OSError:
                pass
            try:
                protected.add(Path(os.readlink(entry)).name)
            except OSError:
                pass
        elif stat_mod.S_ISDIR(st.st_mode):
            real_dirs.append((st.st_mtime, entry.name))
    real_dirs.sort(key=lambda item: item[0], reverse=True)
    for _mtime, name in real_dirs[:max(0, keep)]:
        protected.add(name)
    return protected, None


def prune_stale_releases(
    config: dict[str, Any],
    settings: dict[str, Any] | None = None,
    *,
    state: dict[str, Any] | None = None,
    proc: Path = Path("/proc"),
) -> dict[str, Any]:
    """Run the release lifecycle's dry-run planner, then apply only unprotected removals.

    bin/release-lifecycle.py already handles manifest/pointer/keep/grace/dirty
    checks and writes a dry-run audit record. Before removing any eligible
    release, this wrapper acquires the release activation lock, re-reads the
    live manifest/pointers/keep set/age, verifies open task references, active
    worker/runtime state references, live process references (including cwd/fd),
    registered worktree status, nested repos, hidden index flags, reachable
    HEAD, and full untracked cleanliness, and fails closed whenever any check
    cannot run.
    """
    resolved = dict(settings or {})
    if not resolved.get("prune_releases", True):
        return {"enabled": False}
    keep = int(resolved.get("release_keep", 3))
    min_age_hours = float(resolved.get("release_min_age_hours", 24.0))
    script = Path(__file__).resolve().parents[2] / "bin" / "release-lifecycle.py"
    try:
        state_file = config_path(config, "state_file")
        base = state_file.parent
        repo_root = base.parent
    except KeyError as exc:
        return {"enabled": True, "ok": False, "removed": 0, "error": str(exc)[:240]}

    default_status_path = base.parent / "ai-status.json"
    open_texts, open_repo_root, board_err, status_path, status_fp = _load_open_task_texts_for_retention(config, base)
    if board_err is not None or open_texts is None:
        return {"enabled": True, "ok": False, "removed": 0, "error": board_err or "unreadable status_file"}
    try:
        proc_texts = process_reference_texts(proc)
    except OSError as exc:
        return {"enabled": True, "ok": False, "removed": 0, "error": f"process query failed: {exc}"[:240]}

    if state is not None:
        effective_state = state if isinstance(state, dict) else {}
    elif os.path.lexists(state_file):
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return {"enabled": True, "ok": False, "removed": 0, "error": "unreadable state_file: not a JSON object"}
            effective_state = loaded
        except (OSError, ValueError, TypeError) as exc:
            return {"enabled": True, "ok": False, "removed": 0, "error": f"unreadable state_file: {exc}"[:240]}
    else:
        effective_state = {}
    state_refs = _protected_state_refs(effective_state)

    try:
        result = subprocess.run(
            [
                sys.executable,
                str(script),
                "--repo-root",
                str(repo_root),
                "--keep",
                str(keep),
                "--min-age-hours",
                str(min_age_hours),
                "prune",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"enabled": True, "ok": False, "removed": 0, "error": str(exc)[:240]}
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().replace("\n", " | ")
        return {"enabled": True, "ok": False, "removed": 0, "error": detail[:240]}
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        return {"enabled": True, "ok": False, "removed": 0, "error": f"invalid release-lifecycle JSON: {exc}"[:240]}
    if not isinstance(payload, dict) or not isinstance(payload.get("releases"), list):
        return {"enabled": True, "ok": False, "removed": 0, "error": "invalid release-lifecycle output shape"}

    artifact_root = Path(os.environ.get("ORCH_ARTIFACT_ROOT") or str(repo_root / ".artifacts")).resolve()
    releases_dir = artifact_root / "releases"
    removed: list[str] = []
    skipped_protected: list[str] = []

    for entry in payload["releases"]:
        if not isinstance(entry, dict) or not entry.get("eligible"):
            continue
        rel_name = str(entry.get("release") or "")
        if entry.get("cleanup_action") != "git_worktree_remove":
            skipped_protected.append(rel_name)
            continue
        raw_path = str(entry.get("path") or "")
        if not raw_path:
            skipped_protected.append(rel_name)
            continue
        release_path = Path(raw_path)
        try:
            releases_st = releases_dir.lstat()
        except OSError as exc:
            return {
                "enabled": True,
                "ok": False,
                "removed": len(removed),
                "releases": removed[:10],
                "skipped_protected": len(skipped_protected),
                "error": f"releases_dir unreadable: {exc}"[:240],
            }
        if stat_mod.S_ISLNK(releases_st.st_mode) or not stat_mod.S_ISDIR(releases_st.st_mode):
            return {
                "enabled": True,
                "ok": False,
                "removed": len(removed),
                "releases": removed[:10],
                "skipped_protected": len(skipped_protected),
                "error": f"refused symlink or non-directory releases_dir: {releases_dir}"[:240],
            }
        lock_path = releases_dir / ".activation.lock"
        try:
            lock_ctx = lock_path.open("a+", encoding="utf-8")
        except OSError as exc:
            return {
                "enabled": True,
                "ok": False,
                "removed": len(removed),
                "releases": removed[:10],
                "skipped_protected": len(skipped_protected),
                "error": f"cannot open activation lock: {exc}"[:240],
            }
        with lock_ctx as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                releases_recheck = releases_dir.lstat()
            except OSError as exc:
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": f"releases_dir unreadable: {exc}"[:240],
                }
            if (
                stat_mod.S_ISLNK(releases_recheck.st_mode)
                or not stat_mod.S_ISDIR(releases_recheck.st_mode)
                or (releases_recheck.st_dev, releases_recheck.st_ino) != (releases_st.st_dev, releases_st.st_ino)
            ):
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": "releases_dir changed during prune",
                }
            live_protected, prot_err = _live_protected_release_names(artifact_root, releases_dir, keep)
            if prot_err is not None or live_protected is None:
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": prot_err or "cannot determine protected releases",
                }
            if rel_name in live_protected:
                skipped_protected.append(rel_name)
                continue
            try:
                rel_recheck = release_path.lstat()
            except OSError:
                skipped_protected.append(rel_name)
                continue
            if (
                stat_mod.S_ISLNK(rel_recheck.st_mode)
                or not stat_mod.S_ISDIR(rel_recheck.st_mode)
                or not _is_within(release_path, releases_dir)
                or release_path.resolve(strict=False) == releases_dir.resolve(strict=False)
                or os.path.lexists(release_path / ".orchestrator-session")
            ):
                skipped_protected.append(rel_name)
                continue
            if max(0.0, time.time() - rel_recheck.st_mtime) < min_age_hours * 3600.0:
                skipped_protected.append(rel_name)
                continue

            # Re-check live process, board, and state references under the lock.
            try:
                proc_texts = process_reference_texts(proc)
            except OSError as exc:
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": f"process query failed: {exc}"[:240],
                }
            open_texts, status_path, status_fp, refresh_err = _refresh_status_if_changed(
                status_path, status_fp, open_texts, default_status_path
            )
            if refresh_err is not None:
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": refresh_err,
                }
            if state is None and os.path.lexists(state_file):
                try:
                    loaded = json.loads(state_file.read_text(encoding="utf-8"))
                    if not isinstance(loaded, dict):
                        return {
                            "enabled": True,
                            "ok": False,
                            "removed": len(removed),
                            "releases": removed[:10],
                            "skipped_protected": len(skipped_protected),
                            "error": "unreadable state_file: not a JSON object",
                        }
                    state_refs = _protected_state_refs(loaded)
                except (OSError, ValueError, TypeError) as exc:
                    return {
                        "enabled": True,
                        "ok": False,
                        "removed": len(removed),
                        "releases": removed[:10],
                        "skipped_protected": len(skipped_protected),
                        "error": f"unreadable state_file: {exc}"[:240],
                    }
            if _release_is_protected(
                release_path,
                repo_root=open_repo_root,
                artifact_root=artifact_root,
                state_refs=state_refs,
                open_texts=open_texts,
                proc_texts=proc_texts,
            ):
                skipped_protected.append(rel_name)
                continue
            sock_reason, sock_err = socket_in_use_reason(release_path, proc=proc)
            if sock_reason == "proc_unreadable":
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": sock_err or "cannot inspect bound unix sockets",
                }
            if sock_reason is not None:
                skipped_protected.append(rel_name)
                continue

            wt_records, wt_err = _registered_worktrees_checked(repo_root)
            if wt_err is not None or wt_records is None:
                skipped_protected.append(rel_name)
                continue
            rel_resolved = release_path.resolve()
            registered_paths = {
                Path(str(rec.get("path") or "")).expanduser().resolve()
                for rec in wt_records
                if str(rec.get("path") or "").strip()
            }
            if rel_resolved not in registered_paths:
                skipped_protected.append(rel_name)
                continue

            if _contains_nested_git_worktree_or_repo(release_path, repo_root) is not None:
                skipped_protected.append(rel_name)
                continue
            hidden_paths, _ls_files_v_raw, hidden_err = _worktree_hidden_index_entries(release_path)
            if hidden_err is not None or hidden_paths:
                skipped_protected.append(rel_name)
                continue
            if _worktree_head_unreachable_reason(repo_root, release_path) is not None:
                skipped_protected.append(rel_name)
                continue
            try:
                git_status = subprocess.run(
                    ["git", "-C", str(release_path), "status", "--porcelain", "--untracked-files=all"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
            except (OSError, subprocess.SubprocessError):
                skipped_protected.append(rel_name)
                continue
            if git_status.returncode != 0 or git_status.stdout.strip():
                skipped_protected.append(rel_name)
                continue

            # Re-check live usage, bound sockets, session claim, board, and state
            # immediately before removing the release worktree.
            if os.path.lexists(release_path / ".orchestrator-session"):
                skipped_protected.append(rel_name)
                continue
            try:
                proc_texts = process_reference_texts(proc)
            except OSError as exc:
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": f"process query failed: {exc}"[:240],
                }
            sock_reason, sock_err = socket_in_use_reason(release_path, proc=proc)
            if sock_reason == "proc_unreadable":
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": sock_err or "cannot inspect bound unix sockets",
                }
            if sock_reason is not None:
                skipped_protected.append(rel_name)
                continue
            open_texts, status_path, status_fp, refresh_err = _refresh_status_if_changed(
                status_path, status_fp, open_texts, default_status_path
            )
            if refresh_err is not None:
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": refresh_err,
                }
            if state is None and os.path.lexists(state_file):
                try:
                    loaded = json.loads(state_file.read_text(encoding="utf-8"))
                    if not isinstance(loaded, dict):
                        return {
                            "enabled": True,
                            "ok": False,
                            "removed": len(removed),
                            "releases": removed[:10],
                            "skipped_protected": len(skipped_protected),
                            "error": "unreadable state_file: not a JSON object",
                        }
                    state_refs = _protected_state_refs(loaded)
                except (OSError, ValueError, TypeError) as exc:
                    return {
                        "enabled": True,
                        "ok": False,
                        "removed": len(removed),
                        "releases": removed[:10],
                        "skipped_protected": len(skipped_protected),
                        "error": f"unreadable state_file: {exc}"[:240],
                    }
            if _release_is_protected(
                release_path,
                repo_root=open_repo_root,
                artifact_root=artifact_root,
                state_refs=state_refs,
                open_texts=open_texts,
                proc_texts=proc_texts,
            ):
                skipped_protected.append(rel_name)
                continue
            try:
                rm_res = subprocess.run(
                    ["git", "-C", str(repo_root), "worktree", "remove", str(release_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": str(exc)[:240],
                }
            if rm_res.returncode != 0:
                detail = (rm_res.stderr or rm_res.stdout or "").strip().replace("\n", " | ")
                return {
                    "enabled": True,
                    "ok": False,
                    "removed": len(removed),
                    "releases": removed[:10],
                    "skipped_protected": len(skipped_protected),
                    "error": f"failed to remove {rel_name}: {detail[:180]}",
                }
            removed.append(rel_name)

    if removed or skipped_protected:
        _append_release_audit(
            artifact_root,
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "mode": "guarded_apply",
                "removed": removed,
                "skipped_protected": skipped_protected,
            },
        )
    return {
        "enabled": True,
        "ok": True,
        "removed": len(removed),
        "releases": removed[:10],
        "skipped_protected": len(skipped_protected),
    }


def _prune_empty_dirs(
    root: Path,
    *,
    referenced: set[str] = set(),
    open_texts: tuple[str, ...] = (),
    proc_texts: list[str] | tuple[str, ...] = (),
    repo_root: Path | None = None,
) -> None:
    """Chair reviews nest per run, so emptied parents would linger as inodes."""
    try:
        root_st = root.lstat()
    except OSError:
        return
    if stat_mod.S_ISLNK(root_st.st_mode) or not stat_mod.S_ISDIR(root_st.st_mode):
        return
    root_resolved = root.resolve()
    subdirs: list[Path] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                for child in it:
                    try:
                        info = child.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat_mod.S_ISLNK(info.st_mode) or not stat_mod.S_ISDIR(info.st_mode):
                        continue
                    child_path = Path(child.path)
                    if _is_within(child_path, root_resolved):
                        subdirs.append(child_path)
                        pending.append(child_path)
        except OSError:
            continue
    base_roots = (repo_root,) if repo_root is not None else ()
    resolved_refs = (
        resolve_referenced_paths((*referenced, *open_texts), base_roots=base_roots)
        if (referenced or open_texts)
        else set()
    )
    for path in sorted(subdirs, key=lambda item: len(item.parts), reverse=True):
        dir_cands = _ancestor_dir_candidates(path / "_", root, repo_root)
        proc_dir_cands = _ancestor_dir_candidates(path / "_", root, None)
        if (
            any(
                _dir_referenced_in_text(text, cand)
                for texts in (referenced, open_texts)
                for text in texts
                for cand in dir_cands
            )
            or (
                proc_texts
                and any(
                    _dir_referenced_in_text(text, cand)
                    for text in proc_texts
                    for cand in proc_dir_cands
                )
            )
            or (
                resolved_refs
                and resolved_paths_reference_target(
                    resolved_refs,
                    (path,),
                    match_ancestors=True,
                    ancestor_within=root,
                    forbidden_ancestor_roots=base_roots,
                )
            )
        ):
            continue
        try:
            next(path.iterdir())
        except StopIteration:
            try:
                path.rmdir()
            except OSError:
                continue
        except OSError:
            continue
