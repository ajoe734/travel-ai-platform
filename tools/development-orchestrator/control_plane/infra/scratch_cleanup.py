"""Reclaim the scratch space workers leave behind in the shared temp directory.

Workers and their test runs copy whole checkouts into /tmp and exit without
removing them. The disk guard only knows about registered worktrees and files
under `.orchestrator/`, so nothing here owned that space, and it was patched
with per-machine cron scripts that lived outside the repository.

Two mechanisms, both driven by `supervisor.scratch_cleanup` in the config:

1. Each worker launch gets its own TMPDIR, `<root>/orch-<digest of run id>`.
   Whatever honours TMPDIR (pytest, mktemp, tempfile, node) lands there, and
   the directory is reclaimed once the run is over.
2. Workers also write literal `/tmp/<name>` paths, which TMPDIR cannot
   redirect. A periodic sweep removes those once they are idle and unused.

Two things never expire. What an open card names is kept however old it is.
Unsaved git work is kept for `protected_idle_hours` and after that leaves only as
`<report dir>/archive/<time>-<name>-<digest>.tar.gz`, unpacked and compared with
the original first. `tar -xpzf <archive> -C <root>` puts it back. Nothing deletes
these archives; that is for a person to decide.

The sweep walks hundreds of thousands of files, which takes far longer than a
supervisor tick may. It therefore runs as a child process
(bin/scratch-cleanup.py) and the supervisor only starts it and reads its report.
"""
from __future__ import annotations

import errno
import fnmatch
import getpass
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable

from common import atomic_write_text, canonical_workspace_root, config_path, parse_iso_utc, utc_now, write_activity_log
from control_plane.domain.worker_lifecycle import ACTIVE_WORKER_STATUSES

RUN_DIR_PREFIX = "orch-"
RUN_DIR_PATTERN = re.compile(r"orch-[0-9a-f]{10}")
PYTEST_PROVENANCE_FILENAME = ".pytest-fixture-git-provenance.json"
PYTEST_PROVENANCE_VERSION = 2

# Owned by something else: the desktop, the login session, an agent CLI's live
# session store, or the worktree maintenance in this package.
DEFAULT_EXCLUDE: tuple[str, ...] = (
    ".*",
    "*.lock",
    "claude-[0-9]*",
    "claude-*-cwd",
    "node-compile-cache*",
    "vscode-*",
    "code-*",
    "tmux-*",
    "ssh-*",
    "systemd-private-*",
    "snap-private-tmp",
    "*-worktree-archive",
    "*-worker-worktrees",
)

DEFAULTS: dict[str, Any] = {
    "interval_seconds": 3600.0,
    "run_dirs": True,
    "run_dir_idle_hours": 6.0,
    "idle_hours": 24.0,
    "protected_idle_hours": 72.0,
    "pytest_idle_hours": 24.0,
    "pytest_keep_runs": 3,
    "archive_min_free_gb": 5.0,
    "max_runtime_seconds": 1800.0,
    "log_retention_days": 14.0,
}

LAUNCHER = Path(__file__).resolve().parents[2] / "bin" / "scratch-cleanup.py"


def scratch_cleanup_settings(config: dict[str, Any]) -> dict[str, Any]:
    supervisor = config.get("supervisor") if isinstance(config.get("supervisor"), dict) else {}
    raw = supervisor.get("scratch_cleanup")
    settings = dict(raw) if isinstance(raw, dict) else {}
    # Opt-in like the disk guard: a unit-test config must never sweep the
    # host's real temp directory.
    settings.setdefault("enabled", bool(raw))
    for key, value in DEFAULTS.items():
        settings.setdefault(key, value)
    if "root" not in settings:
        shared = Path(tempfile.gettempdir())
        # Started from inside a worker, TMPDIR is that run's own directory.
        settings["root"] = str(shared.parent if RUN_DIR_PATTERN.fullmatch(shared.name) else shared)
    settings["exclude"] = [*DEFAULT_EXCLUDE, *[str(item) for item in settings.get("exclude") or []]]
    return settings


# --- per-run TMPDIR --------------------------------------------------------


def run_scratch_dir(root: str | Path, run_id: str) -> Path:
    """Short on purpose: unix socket paths below it are capped at 108 bytes."""
    digest = hashlib.sha256(str(run_id).encode("utf-8")).hexdigest()[:10]
    return Path(root) / f"{RUN_DIR_PREFIX}{digest}"


def apply_run_scratch_env(env: dict[str, str], config: dict[str, Any], run_id: str) -> Path | None:
    """Point the worker's temp variables at a directory owned by its run."""
    settings = scratch_cleanup_settings(config)
    if not settings["enabled"] or not settings["run_dirs"]:
        return None
    path = run_scratch_dir(settings["root"], run_id)
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
    except OSError:
        return None  # A worker with the shared temp directory beats no worker.
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return None  # Someone else pre-created the name in a world-writable root.
    for key in ("TMPDIR", "TMP", "TEMP"):
        env[key] = str(path)
    return path


# --- supervisor side -------------------------------------------------------


def _report_dir(config: dict[str, Any]) -> Path:
    return config_path(config, "state_file").parent / "scratch-cleanup"


def maintain_scratch_cleanup(config: dict[str, Any], state: dict[str, Any]) -> bool:
    """Collect a finished sweep's report and start the next one when it is due.

    Never raises: housekeeping must not take down a tick.
    """
    settings = scratch_cleanup_settings(config)
    if not settings["enabled"]:
        return False
    guard = state.setdefault("disk_guard", {})
    # Kept inside disk_guard because the tick carries that record across its
    # state reload; a new top-level key would be dropped there.
    record = guard.setdefault("scratch_cleanup", {})
    try:
        changed = _collect_report(config, record)
        started = parse_iso_utc(record.get("last_started_at"))
        due = started is None or (
            datetime.now(timezone.utc) - started
        ).total_seconds() >= max(60.0, float(settings["interval_seconds"]))
        if not due:
            return changed
        record["last_started_at"] = utc_now()
        _start_sweep(config, settings)
        record.pop("last_error", None)
        return True
    except (KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        record["last_started_at"] = record.get("last_started_at") or utc_now()
        record["last_error"] = f"{type(exc).__name__}: {exc}"[:240]
        return True


def _collect_report(config: dict[str, Any], record: dict[str, Any]) -> bool:
    path = _report_dir(config) / "last-report.json"
    try:
        stamp = path.stat().st_mtime_ns
    except FileNotFoundError:
        return False
    if record.get("report_stamp") == stamp:
        return False
    record["report_stamp"] = stamp
    report = json.loads(path.read_text(encoding="utf-8"))
    record["last_report"] = report
    shortages = report.get("archive_space_shortages") or []
    if shortages:
        record["last_archive_space_shortages"] = shortages
    else:
        record.pop("last_archive_space_shortages", None)
    if report.get("removed") or report.get("errors") or shortages:
        message = (
            f"Reclaimed {report.get('removed')} leftover scratch entr(ies), "
            f"{int(report.get('bytes') or 0) / (1024 ** 3):.1f} GB"
        )
        if shortages:
            sample = ", ".join(str(item.get("name") or "") for item in shortages[:3])
            message += (
                f"; insufficient space to archive {len(shortages)} unsaved entr(ies)"
                f" ({sample})"
            )
        write_activity_log(
            config,
            {
                "type": "scratch_cleanup",
                "message": message,
                "removed": report.get("removed"),
                "bytes": report.get("bytes"),
                "archived": report.get("archived"),
                "kept": report.get("kept"),
                "errors": report.get("errors"),
                "truncated": report.get("truncated"),
                "archive_space_shortage_count": report.get("archive_space_shortage_count", len(shortages)),
                "archive_space_shortages": shortages,
            },
        )
    return True


def _start_sweep(config: dict[str, Any], settings: dict[str, Any]) -> None:
    state_file = config_path(config, "state_file")
    report_dir = _report_dir(config)
    report_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    for key in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID"):
        env.pop(key, None)
    with (report_dir / "stderr.log").open("w", encoding="utf-8") as stderr:
        # The tick's reap_finished_children collects the exit status.
        subprocess.Popen(
            [
                sys.executable,
                str(LAUNCHER),
                "--settings", json.dumps(settings),
                "--repo-root", str(canonical_workspace_root(config)),
                "--state-file", str(state_file),
                "--status-file", str(config_path(config, "status_file")),
                "--report-dir", str(report_dir),
                "--apply",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            env=env,
            start_new_session=True,
        )


# --- sweep (child process) -------------------------------------------------


def open_task_texts(board: dict[str, Any]) -> tuple[str, ...]:
    """Every string the open cards hold, with their handoffs and blockers.

    Taken from the parsed board, because JSON escapes quotes and backslashes. A
    board of another shape raises: it would leave every card unprotected.
    """
    def strings(value: Any) -> Iterable[str]:
        if isinstance(value, str):
            yield value
        elif isinstance(value, (dict, list)):
            for item in value.values() if isinstance(value, dict) else value:
                yield from strings(item)

    tasks = board.get("tasks", [])
    if not isinstance(tasks, list):
        raise ValueError("the board's tasks are not a list")
    cards = [task for task in tasks if str(task.get("status") or "").strip().lower() != "done"]
    ids = {task.get("id") for task in cards}
    notes = [
        note for key in ("handoffs", "blockers") for note in board.get(key) or []
        if note.get("task_id") in ids
    ]
    return tuple(strings([*cards, *notes]))


class BorrowedObjects(Exception):
    """A repository reads objects from outside the entry, so a copy is not whole."""


class InsufficientArchiveSpace(OSError):
    """Not enough free space remains to safely archive unsaved git work."""

    def __init__(self, needed_bytes: int, free_bytes: int, archive_root: Path, message: str | None = None) -> None:
        self.needed_bytes = needed_bytes
        self.free_bytes = free_bytes
        self.archive_root = archive_root
        detail = message or (
            f"insufficient space to archive: needs {needed_bytes / 1024 ** 3:.1f} GB free, "
            f"there are {free_bytes / 1024 ** 3:.1f} GB free"
        )
        super().__init__(errno.ENOSPC, detail)


def _existing_ancestor(path: Path) -> Path:
    candidate = path
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            return Path(path.anchor)
        candidate = parent
    return candidate


def tree_contents(path: Path) -> dict[str, tuple[Any, ...]]:
    """What a copy of `path` must reproduce, by relative path. Raises if unreadable."""
    contents: dict[str, tuple[Any, ...]] = {}
    pending = [path]
    while pending:
        item = pending.pop()
        info = item.lstat()
        mode = stat.S_IMODE(info.st_mode)
        key = str(item.relative_to(path))
        if stat.S_ISDIR(info.st_mode):
            contents[key] = ("directory", mode)
            pending.extend(Path(child.path) for child in os.scandir(item))
        elif stat.S_ISREG(info.st_mode):
            with item.open("rb") as handle:
                contents[key] = ("file", mode, info.st_size, hashlib.file_digest(handle, "sha256").hexdigest())
        elif stat.S_ISLNK(info.st_mode):
            contents[key] = ("symlink", os.readlink(item))
        elif stat.S_ISFIFO(info.st_mode):
            contents[key] = ("fifo", mode)
        elif not stat.S_ISSOCK(info.st_mode):  # A socket without its process is nothing.
            raise OSError(f"cannot archive the special file {key}")
    return contents


def _entry_archive_bytes(kind: str, file_size: int = 0) -> int:
    return 4096 + (file_size if kind == "file" else 0)


def _archive_contents_bytes(contents: dict[str, tuple[Any, ...]]) -> int:
    return sum(_entry_archive_bytes(entry[0], entry[2] if entry[0] == "file" else 0) for entry in contents.values())


def _estimate_archive_source_bytes(path: Path) -> int:
    """Estimate logical archive source bytes matching `archive()` without hashing files."""
    total = 0
    pending = [path]
    while pending:
        item = pending.pop()
        info = item.lstat()
        if stat.S_ISDIR(info.st_mode):
            total += _entry_archive_bytes("directory")
            with os.scandir(item) as children:
                pending.extend(Path(child.path) for child in children)
        elif stat.S_ISREG(info.st_mode):
            total += _entry_archive_bytes("file", info.st_size)
        elif stat.S_ISLNK(info.st_mode):
            total += _entry_archive_bytes("symlink")
        elif stat.S_ISFIFO(info.st_mode):
            total += _entry_archive_bytes("fifo")
        elif not stat.S_ISSOCK(info.st_mode):  # A socket without its process is nothing.
            raise OSError(f"cannot archive the special file {item.relative_to(path)}")
    return total


def borrows_objects(path: Path, contents: Iterable[str]) -> bool:
    for key in contents:
        if not key.endswith("objects/info/alternates"):
            continue
        objects = (path / key).parents[1]
        for line in (path / key).read_text(encoding="utf-8", errors="surrogateescape").splitlines():
            if line and not line.startswith("#"):
                target = (objects / line).resolve(strict=False)
                if target != path and path not in target.parents:
                    return True
    return False


def _fsync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _unsafe_root(root: Path, protected: Iterable[Path]) -> str | None:
    """The sweep deletes top-level entries, so the root must be a temp directory."""
    if not root.is_absolute() or root == Path(root.anchor) or not root.is_dir():
        return f"scratch root is not a usable directory: {root}"
    for path in protected:
        resolved = path.resolve(strict=False)
        if resolved == root or root in resolved.parents or resolved in root.parents:
            return f"scratch root {root} overlaps {resolved}"
    return None


_ABS_PATH_TOKEN_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s\"'`(\[「（，、；：:]))(?:/[^\s\"'`()\[\]<>「」（），、；：:。！？]+)"
)
_REL_PATH_TOKEN_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s\"'`(\[「（，、；：:]))(?:\.{0,2}/)?[A-Za-z0-9._-]+(?:/[^\s\"'`()\[\]<>「」（），、；：:。！？]+)+"
)
_URL_SPAN_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")


def path_is_within_resolved(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def is_too_broad_ancestor(candidate: Path, *, forbidden_roots: Iterable[Path] = ()) -> bool:
    if candidate == Path(candidate.anchor):
        return True
    broad_roots: list[Path] = []
    for raw in (tempfile.gettempdir(), "/tmp", "/var/tmp"):
        try:
            broad_roots.append(Path(raw).resolve(strict=False))
        except OSError:
            pass
    try:
        broad_roots.append(Path.home().resolve(strict=False))
    except OSError:
        pass
    for root in forbidden_roots:
        try:
            broad_roots.append(root.resolve(strict=False))
        except OSError:
            broad_roots.append(root)
    for root in broad_roots:
        if candidate == root or path_is_within_resolved(root, candidate):
            return True
    return False


def extract_path_tokens_from_text(text: str, *, allow_bare_name: bool = True) -> Iterable[str]:
    stripped = text.strip()
    if stripped and "\n" not in stripped and "://" not in stripped and "*" not in stripped and "?" not in stripped:
        if "/" in stripped:
            yield stripped
        if (
            allow_bare_name
            and stripped not in (".", "..")
            and not any(ch.isspace() for ch in stripped)
        ):
            yield stripped
    cleaned = _URL_SPAN_RE.sub(" ", text)
    for pattern in (_ABS_PATH_TOKEN_RE, _REL_PATH_TOKEN_RE):
        for match in pattern.finditer(cleaned):
            token = match.group(0)
            if "*" in token or "?" in token:
                continue
            yield token
            trimmed = token.rstrip(".,;:!?)'\"`]")
            if trimmed != token and "/" in trimmed:
                yield trimmed


def resolve_referenced_paths(
    texts: Iterable[str],
    *,
    base_roots: Iterable[Path] = (),
    allow_bare_name: bool = True,
) -> set[Path]:
    tokens = _reference_tokens(texts, allow_bare_name=allow_bare_name)
    return _resolve_tokens(tokens, base_roots)


def _reference_tokens(texts: Iterable[str], *, allow_bare_name: bool = True) -> set[str]:
    return {
        token for text in texts if text
        for token in extract_path_tokens_from_text(text, allow_bare_name=allow_bare_name)
    }


def _resolve_tokens(tokens: Iterable[str], base_roots: Iterable[Path]) -> set[Path]:
    resolved: set[Path] = set()
    bases = set(base_roots)
    for base in tuple(bases):
        try:
            bases.add(base.resolve(strict=False))
        except (OSError, RuntimeError):
            pass
    for token in tokens:
        if token.startswith(("/", "~/")):
            try:
                candidates = (Path(token).expanduser(),)
            except (OSError, RuntimeError):
                continue
        else:
            candidates = tuple(base / token for base in bases)
        for candidate in candidates:
            try:
                if "/" not in token and not os.path.lexists(candidate):
                    continue
                resolved.add(candidate.resolve(strict=False))
            except (OSError, RuntimeError):
                continue
    return resolved


def resolved_paths_reference_target(
    resolved_refs: Iterable[Path],
    target_paths: Iterable[Path],
    *,
    match_ancestors: bool = True,
    ancestor_within: Path | None = None,
    forbidden_ancestor_roots: Iterable[Path] = (),
) -> bool:
    target_resolved_set: set[Path] = set()
    for target in target_paths:
        try:
            target_resolved_set.add(target.resolve(strict=False))
        except (OSError, RuntimeError):
            target_resolved_set.add(target)
    if not target_resolved_set:
        return False
    ancestor_limit: Path | None = None
    if ancestor_within is not None:
        try:
            ancestor_limit = ancestor_within.resolve(strict=False)
        except (OSError, RuntimeError):
            ancestor_limit = ancestor_within
    for ref_res in resolved_refs:
        for target_res in target_resolved_set:
            if path_is_within_resolved(ref_res, target_res):
                return True
            if match_ancestors and path_is_within_resolved(target_res, ref_res):
                if ancestor_limit is not None and not path_is_within_resolved(ref_res, ancestor_limit):
                    continue
                if is_too_broad_ancestor(ref_res, forbidden_roots=forbidden_ancestor_roots):
                    continue
                try:
                    if ref_res.is_dir():
                        return True
                except OSError:
                    continue
    return False


def path_referenced_in_text(text: str, path_str: str) -> bool:
    """Whether `text` holds `path_str` on a path-safe boundary."""
    if not path_str:
        return False
    start = text.find(path_str)
    while start >= 0:
        end = start + len(path_str)
        after = text[end:end + 1]
        if not (after.isascii() and (after.isalnum() or after in ("_", "-"))):
            return True
        start = text.find(path_str, end)
    return False


def _pid_still_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _check_proc_read_error(
    entry_path: Path,
    exc: OSError,
    *,
    same_uid: bool,
    pid: int,
    my_uid: int,
) -> None:
    """Raise when inspecting a live same-UID process fails (except kernel non-dumpable guards)."""
    if exc.errno in (errno.ENOENT, errno.ESRCH):
        return
    if not same_uid or not _pid_still_exists(pid):
        return
    if exc.errno in (errno.EACCES, errno.EPERM):
        try:
            entry_st = entry_path.lstat()
        except OSError:
            pass
        else:
            if entry_st.st_uid != my_uid:
                return
    raise OSError(
        exc.errno or errno.EIO,
        f"cannot inspect live process {pid} ({entry_path.name}): {exc.strerror or exc}",
    ) from exc


def process_reference_texts(proc: Path = Path("/proc")) -> list[str]:
    """Collect path-bearing strings from live processes under `proc`."""
    texts: list[str] = []
    # The descriptor of a bound socket does not show its path.
    net_dir = proc / "net"
    unix_table = net_dir / "unix"
    try:
        texts.append(os.fsdecode(unix_table.read_bytes()))
    except FileNotFoundError as exc:
        if proc.resolve(strict=False) == Path("/proc") or os.path.lexists(net_dir):
            raise OSError(
                errno.ENOENT,
                f"cannot inspect bound unix sockets ({unix_table}): {exc.strerror or exc}",
            ) from exc
    except OSError as exc:
        raise OSError(
            exc.errno or errno.EIO,
            f"cannot inspect bound unix sockets ({unix_table}): {exc.strerror or exc}",
        ) from exc
    my_uid = os.getuid()
    own = str(os.getpid())
    processes = list(proc.iterdir())
    for process in processes:
        if not process.name.isdigit():
            continue
        pid = int(process.name)
        try:
            proc_st = process.stat()
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ESRCH):
                continue
            raise
        same_uid = proc_st.st_uid == my_uid
        is_own = process.name == own
        if not is_own:
            for name in ("cmdline", "environ"):
                entry = process / name
                try:
                    texts.append(os.fsdecode(entry.read_bytes()))
                except OSError as exc:
                    _check_proc_read_error(entry, exc, same_uid=same_uid, pid=pid, my_uid=my_uid)
        links = [process / "cwd", process / "exe"]
        fd_dir = process / "fd"
        try:
            links.extend(fd_dir.iterdir())
        except OSError as exc:
            _check_proc_read_error(fd_dir, exc, same_uid=same_uid, pid=pid, my_uid=my_uid)
        for link in links:
            try:
                texts.append(os.readlink(link))
            except OSError as exc:
                _check_proc_read_error(link, exc, same_uid=same_uid, pid=pid, my_uid=my_uid)
        maps_entry = process / "maps"
        try:
            maps_raw = maps_entry.read_bytes()
        except OSError as exc:
            _check_proc_read_error(maps_entry, exc, same_uid=same_uid, pid=pid, my_uid=my_uid)
        else:
            seen_mapped: set[str] = set()
            for line in os.fsdecode(maps_raw).splitlines():
                parts = line.split(None, 5)
                if len(parts) < 6:
                    continue
                mapped_path = parts[5]
                if not mapped_path.startswith("/"):
                    continue
                if mapped_path not in seen_mapped:
                    seen_mapped.add(mapped_path)
                    texts.append(mapped_path)
    return texts


@dataclass(frozen=True)
class _PytestRepoContext:
    pytest_of_dir: Path
    pytest_run_dir: Path
    run_num: int
    latest_run_num: int
    run_link: Path
    case_dir: Path
    case_prefix: str
    case_num: int
    latest_case_num: int
    case_link: Path


def _clean_git_env_for_proof(ceiling: Path | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        }
    }
    if ceiling is not None:
        env["GIT_CEILING_DIRECTORIES"] = str(ceiling)
    return env


def _git_dir_timestamps_at_least(git_dir: Path, min_ns: int, uid: int) -> bool:
    try:
        root_st = git_dir.lstat()
    except OSError:
        return False
    if (
        stat.S_ISLNK(root_st.st_mode)
        or not stat.S_ISDIR(root_st.st_mode)
        or root_st.st_uid != uid
        or root_st.st_mtime_ns < min_ns
        or root_st.st_ctime_ns < min_ns
    ):
        return False
    pending = [git_dir]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                for child in it:
                    info = child.stat(follow_symlinks=False)
                    if (
                        stat.S_ISLNK(info.st_mode)
                        or info.st_uid != uid
                        or info.st_mtime_ns < min_ns
                        or info.st_ctime_ns < min_ns
                    ):
                        return False
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(child.path))
        except OSError:
            return False
    return True


def _git_dir_only_owned_non_symlinks(git_dir: Path, uid: int) -> bool:
    pending = [git_dir]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                for child in it:
                    info = child.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or info.st_uid != uid:
                        return False
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(child.path))
        except OSError:
            return False
    return True


def _pytest_worktree_digest(checkout: Path, git_dir: Path, uid: int) -> str | None:
    entries: list[tuple[bytes, Path, os.stat_result]] = []
    pending = [checkout]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                for child in it:
                    child_path = Path(child.path)
                    if child_path == git_dir:
                        continue
                    info = child.stat(follow_symlinks=False)
                    if info.st_uid != uid:
                        return None
                    rel_posix = child_path.relative_to(checkout).as_posix()
                    entries.append((os.fsencode(rel_posix), child_path, info))
                    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                        pending.append(child_path)
        except OSError:
            return None
    entries.sort(key=lambda item: item[0])
    hasher = hashlib.sha256()
    for rel_bytes, path, info in entries:
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISREG(info.st_mode):
            try:
                with path.open("rb") as handle:
                    file_digest = hashlib.file_digest(handle, "sha256").hexdigest()
            except OSError:
                return None
            hasher.update(
                b"F\0" + rel_bytes + b"\0"
                + f"{mode:o}:{info.st_size}".encode("ascii") + b"\0"
                + file_digest.encode("ascii") + b"\0"
            )
        elif stat.S_ISDIR(info.st_mode):
            hasher.update(b"D\0" + rel_bytes + b"\0" + f"{mode:o}".encode("ascii") + b"\0")
        elif stat.S_ISLNK(info.st_mode):
            try:
                target_digest = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
            except OSError:
                return None
            hasher.update(b"L\0" + rel_bytes + b"\0" + target_digest.encode("ascii") + b"\0")
        elif stat.S_ISFIFO(info.st_mode):
            hasher.update(b"P\0" + rel_bytes + b"\0" + f"{mode:o}".encode("ascii") + b"\0")
        else:
            return None
    return hasher.hexdigest()


def _pytest_git_dir_digest(git_dir: Path, uid: int) -> str | None:
    try:
        root_st = git_dir.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode) or root_st.st_uid != uid:
        return None
    entries: list[tuple[bytes, Path, os.stat_result]] = []
    pending = [git_dir]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                for child in it:
                    child_path = Path(child.path)
                    info = child.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or info.st_uid != uid:
                        return None
                    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                        return None
                    rel_posix = child_path.relative_to(git_dir).as_posix()
                    entries.append((os.fsencode(rel_posix), child_path, info))
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(child_path)
        except OSError:
            return None
    entries.sort(key=lambda item: item[0])
    hasher = hashlib.sha256()
    hasher.update(b"R\0" + f"{stat.S_IMODE(root_st.st_mode):o}".encode("ascii") + b"\0")
    for rel_bytes, path, info in entries:
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISREG(info.st_mode):
            try:
                with path.open("rb") as handle:
                    file_digest = hashlib.file_digest(handle, "sha256").hexdigest()
            except OSError:
                return None
            hasher.update(
                b"F\0" + rel_bytes + b"\0"
                + f"{mode:o}:{info.st_size}".encode("ascii") + b"\0"
                + file_digest.encode("ascii") + b"\0"
            )
        else:
            hasher.update(b"D\0" + rel_bytes + b"\0" + f"{mode:o}".encode("ascii") + b"\0")
    return hasher.hexdigest()


def compute_pytest_git_repo_proof(
    checkout: Path,
    git_dir: Path,
    *,
    uid: int | None = None,
) -> dict[str, Any] | None:
    """Compute exact content/state attestation for one pytest-created git repo."""
    owner_uid = os.getuid() if uid is None else uid
    try:
        checkout_st = checkout.lstat()
        git_st = git_dir.lstat()
        if (
            stat.S_ISLNK(checkout_st.st_mode)
            or not stat.S_ISDIR(checkout_st.st_mode)
            or checkout_st.st_uid != owner_uid
            or stat.S_ISLNK(git_st.st_mode)
            or not stat.S_ISDIR(git_st.st_mode)
            or git_st.st_uid != owner_uid
        ):
            return None
        if os.path.lexists(git_dir / "commondir"):
            return None
        head_file = git_dir / "HEAD"
        if not head_file.is_file() or head_file.is_symlink():
            return None
        head_bytes = head_file.read_bytes()
    except OSError:
        return None
    if not _git_dir_only_owned_non_symlinks(git_dir, owner_uid):
        return None
    env = _clean_git_env_for_proof(ceiling=checkout.parent)
    try:
        head_res = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(checkout), "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True, check=False, timeout=30, env=env,
        )
        refs_res = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(checkout),
             "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)"],
            capture_output=True, check=False, timeout=30, env=env,
        )
        objects_res = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(checkout),
             "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
            capture_output=True, check=False, timeout=30, env=env,
        )
        index_res = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(checkout), "ls-files", "--stage", "-z"],
            capture_output=True, check=False, timeout=30, env=env,
        )
        status_res = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(checkout),
             "-c", "core.excludesFile=/dev/null",
             "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"],
            capture_output=True, check=False, timeout=30, env=env,
        )
        config_res = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(checkout), "config", "--local", "--list", "--null"],
            capture_output=True, check=False, timeout=30, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if any(r.returncode != 0 for r in (refs_res, objects_res, index_res, status_res, config_res)):
        return None
    if head_res.returncode == 0:
        head_sha: str | None = head_res.stdout.strip().decode("ascii", errors="strict")
    elif head_res.returncode == 1:
        head_sha = None
    else:
        return None
    wt_digest = _pytest_worktree_digest(checkout, git_dir, owner_uid)
    if wt_digest is None:
        return None
    gd_digest = _pytest_git_dir_digest(git_dir, owner_uid)
    if gd_digest is None:
        return None
    return {
        "checkout_dev": checkout_st.st_dev,
        "checkout_ino": checkout_st.st_ino,
        "git_dir_dev": git_st.st_dev,
        "git_dir_ino": git_st.st_ino,
        "head_sha": head_sha,
        "refs_digest": hashlib.sha256(head_bytes + b"\0" + refs_res.stdout).hexdigest(),
        "objects_digest": hashlib.sha256(objects_res.stdout).hexdigest(),
        "index_digest": hashlib.sha256(index_res.stdout).hexdigest(),
        "status_digest": hashlib.sha256(status_res.stdout).hexdigest(),
        "git_config_digest": hashlib.sha256(config_res.stdout).hexdigest(),
        "git_dir_digest": gd_digest,
        "worktree_digest": wt_digest,
    }


def write_pytest_fixture_git_provenance(
    basetemp: Path,
    *,
    uid: int | None = None,
    case_created_ns: int | None = None,
) -> Path | None:
    """Write v2 `.pytest-fixture-git-provenance.json` for repos under `basetemp`."""
    owner_uid = os.getuid() if uid is None else uid
    basetemp_st = basetemp.lstat()
    repos: dict[str, dict[str, Any]] = {}
    pending = [basetemp]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                for child in it:
                    child_path = Path(child.path)
                    info = child.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or info.st_uid != owner_uid:
                        continue
                    if child.name == ".git":
                        if not stat.S_ISDIR(info.st_mode):
                            continue
                        checkout = child_path.parent
                        rel_parts = checkout.relative_to(basetemp).parts
                        if case_created_ns is not None:
                            effective_case_ns = case_created_ns
                        elif rel_parts:
                            try:
                                case_st = (basetemp / rel_parts[0]).lstat()
                            except OSError:
                                continue
                            effective_case_ns = min(case_st.st_ctime_ns, case_st.st_mtime_ns)
                        else:
                            continue
                        if not _git_dir_timestamps_at_least(child_path, effective_case_ns, owner_uid):
                            continue
                        proof = compute_pytest_git_repo_proof(checkout, child_path, uid=owner_uid)
                        if proof is not None:
                            proof["case_created_ns"] = effective_case_ns
                            proof["init_checkout_dev"] = proof["checkout_dev"]
                            proof["init_checkout_ino"] = proof["checkout_ino"]
                            proof["init_git_dir_dev"] = proof["git_dir_dev"]
                            proof["init_git_dir_ino"] = proof["git_dir_ino"]
                            proof["init_recorded_ns"] = max(effective_case_ns, time.time_ns())
                            rel_key = checkout.relative_to(basetemp).as_posix()
                            repos[rel_key] = proof
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(child_path)
        except OSError:
            continue
    if not repos:
        return None
    recorded_at_ns = max(
        time.time_ns(),
        max((int(p["init_recorded_ns"]) for p in repos.values()), default=0),
    )
    manifest = {
        "version": PYTEST_PROVENANCE_VERSION,
        "uid": owner_uid,
        "basetemp_dev": basetemp_st.st_dev,
        "basetemp_ino": basetemp_st.st_ino,
        "recorded_at_ns": recorded_at_ns,
        "repos": dict(sorted(repos.items())),
    }
    target = basetemp / PYTEST_PROVENANCE_FILENAME
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".pytest-prov-", dir=str(basetemp))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _bound_unix_vfs_ids() -> set[tuple[int, int]] | None:
    """Query Linux NETLINK_SOCK_DIAG for bound AF_UNIX socket VFS (dev, ino) pairs.

    Unlike `/proc/net/unix` (which preserves stale bind-time pathnames after
    rename and renders relative `@`-prefixed filenames identically to abstract
    sockets), UNIX_DIAG_VFS reports the live socket inode's VFS device and inode.
    Returns None when NETLINK_SOCK_DIAG is unavailable.
    """
    netlink_sock_diag = getattr(socket, "NETLINK_SOCK_DIAG", 4)
    af_netlink = getattr(socket, "AF_NETLINK", None)
    if af_netlink is None:
        return None
    sock_diag_by_family = 20
    nlm_f_request = 1
    nlm_f_dump = 0x300
    nlmsg_done = 3
    nlmsg_error = 2
    udiag_show_vfs = 2
    unix_diag_vfs = 1
    diag_sock: socket.socket | None = None
    try:
        diag_sock = socket.socket(af_netlink, socket.SOCK_RAW, netlink_sock_diag)
        diag_sock.settimeout(5.0)
        diag_sock.bind((0, 0))
        req = struct.pack(
            "=BBHIIIQQ",
            socket.AF_UNIX,
            0,
            0,
            0xFFFFFFFF,
            0,
            udiag_show_vfs,
            0,
            0,
        )
        hdr = struct.pack(
            "=IHHII",
            16 + len(req),
            sock_diag_by_family,
            nlm_f_request | nlm_f_dump,
            1,
            0,
        )
        diag_sock.sendall(hdr + req)
        ids: set[tuple[int, int]] = set()
        done = False
        while not done:
            data = diag_sock.recv(65536)
            if not data:
                return None
            off = 0
            while off + 16 <= len(data):
                nlmsg_len, nlmsg_type, _nlmsg_flags, _nlmsg_seq, _nlmsg_pid = struct.unpack_from(
                    "=IHHII", data, off
                )
                if nlmsg_len < 16 or off + nlmsg_len > len(data):
                    return None
                if nlmsg_type == nlmsg_done:
                    done = True
                    break
                if nlmsg_type == nlmsg_error:
                    if nlmsg_len < 20:
                        return None
                    (err,) = struct.unpack_from("=i", data, off + 16)
                    if err != 0:
                        return None
                    done = True
                    break
                attr_off = off + 32
                end_off = off + nlmsg_len
                while attr_off + 4 <= end_off:
                    rta_len, rta_type = struct.unpack_from("=HH", data, attr_off)
                    if rta_len < 4 or attr_off + rta_len > end_off:
                        break
                    if rta_type == unix_diag_vfs and rta_len >= 12:
                        vfs_ino, vfs_dev = struct.unpack_from("=II", data, attr_off + 4)
                        dev = os.makedev(vfs_dev >> 20, vfs_dev & 0xFFFFF)
                        ids.add((dev, vfs_ino))
                    attr_off += (rta_len + 3) & ~3
                off += (nlmsg_len + 3) & ~3
        return ids
    except (OSError, AttributeError, struct.error):
        return None
    finally:
        if diag_sock is not None:
            try:
                diag_sock.close()
            except OSError:
                pass


def _find_socket_entries(path: Path) -> tuple[list[tuple[Path, os.stat_result]], str | None]:
    sockets: list[tuple[Path, os.stat_result]] = []
    try:
        root_st = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return sockets, None
    except OSError as exc:
        return sockets, f"cannot scan sockets under {path}: {exc}"[:240]
    if stat.S_ISSOCK(root_st.st_mode):
        sockets.append((path, root_st))
        return sockets, None
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return sockets, None
    pending = [path]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                for child in it:
                    try:
                        info = child.stat(follow_symlinks=False)
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    except OSError as exc:
                        if exc.errno in (errno.EACCES, errno.EPERM):
                            return sockets, f"cannot scan sockets under {child.path}: {exc}"[:240]
                        continue
                    if stat.S_ISSOCK(info.st_mode):
                        sockets.append((Path(child.path), info))
                    elif stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                        pending.append(Path(child.path))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                return sockets, f"cannot scan sockets under {directory}: {exc}"[:240]
            continue
    return sockets, None


def socket_in_use_reason(path: Path, *, proc: Path = Path("/proc")) -> tuple[str | None, str | None]:
    """Return `(reason, error)` if any AF_UNIX socket under `path` may be bound."""
    sockets, scan_err = _find_socket_entries(path)
    if scan_err is not None:
        return "proc_unreadable", scan_err
    if not sockets:
        return None, None
    unix_table = proc / "net" / "unix"
    try:
        table = os.fsdecode(unix_table.read_bytes())
    except OSError as exc:
        return "proc_unreadable", f"cannot inspect bound unix sockets: {exc}"[:240]
    sock_paths: set[str] = set()
    sock_ids: set[tuple[int, int]] = set()
    sock_vfs_ids: set[tuple[int, int]] = set()
    for sock_path, sock_st in sockets:
        sock_paths.add(str(sock_path))
        sock_paths.add(str(sock_path.resolve(strict=False)))
        sock_ids.add((sock_st.st_dev, sock_st.st_ino))
        sock_vfs_ids.add((sock_st.st_dev, sock_st.st_ino & 0xFFFFFFFF))
    bound_vfs_ids = _bound_unix_vfs_ids()
    # Without NETLINK_SOCK_DIAG VFS identities, /proc/net/unix cannot rule out
    # renamed sockets whose old name was reused or relative @-prefixed binds
    # renamed to another name. Fail closed.
    if bound_vfs_ids is None:
        return "in_use", None
    if sock_vfs_ids & bound_vfs_ids:
        return "in_use", None
    lines = table.splitlines()
    for line in lines[1:]:
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        raw_path = parts[7].rstrip("\r\n")
        if not raw_path:
            continue
        if raw_path.startswith("@"):
            if any(p == raw_path or p.endswith("/" + raw_path) for p in sock_paths):
                return "in_use", None
            continue
        if not raw_path.startswith("/"):
            return "in_use", None
        if raw_path in sock_paths:
            return "in_use", None
        try:
            target_st = os.lstat(raw_path)
        except (FileNotFoundError, NotADirectoryError, OSError):
            continue
        if (target_st.st_dev, target_st.st_ino) in sock_ids:
            return "in_use", None
    return None, None


class _ReferenceIndex:
    """同一組文字只切詞一次。刪除前仍要重新解析可能已換目標的路徑。"""

    def __init__(self, texts: tuple[str, ...], repo_root: Path) -> None:
        self.texts = texts
        self.literal = "\0".join(texts)
        self.repo_root = repo_root

    @cached_property
    def tokens(self) -> set[str]:
        return _reference_tokens(self.texts)

    @cached_property
    def paths(self) -> list[Path]:
        return sorted(_resolve_tokens(self.tokens, (self.repo_root,)))

    def matches(self, targets: tuple[Path, ...], forbidden: tuple[Path, ...], *, fresh: bool) -> bool:
        if not self.tokens:
            return False
        if fresh:
            return resolved_paths_reference_target(
                _resolve_tokens(self.tokens, (self.repo_root,)), targets, forbidden_ancestor_roots=forbidden,
            )
        # Path 依路徑元件排序，子路徑緊跟在其父目錄之後。
        for target in targets:
            try:
                target = target.resolve(strict=False)
            except (OSError, RuntimeError):
                pass
            index = bisect_left(self.paths, target)
            if index < len(self.paths) and self.paths[index].is_relative_to(target):
                return True
            for parent in target.parents:
                index = bisect_left(self.paths, parent)
                if index < len(self.paths) and self.paths[index] == parent:
                    if not is_too_broad_ancestor(parent, forbidden_roots=forbidden) and parent.is_dir():
                        return True
        return False


@dataclass
class _LiveDocument:
    stamp: tuple[int, ...]
    text: str
    data: dict[str, Any]
    open_texts: tuple[str, ...]


class Sweep:
    def __init__(
        self,
        settings: dict[str, Any],
        *,
        repo_root: Path,
        state: dict[str, Any] | None = None,
        state_file: Path | None = None,
        status_file: Path | None = None,
        cursor_file: Path | None = None,
        documents: Iterable[str] = (),
        open_documents: Iterable[str] = (),
        apply: bool = False,
        proc: Path = Path("/proc"),
        record: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.settings = settings
        self._raw_root = Path(settings["root"])
        self.root = self._raw_root.resolve()
        self.repo_root = repo_root
        self.state_file = Path(state_file) if state_file is not None else None
        self.status_file = Path(status_file) if status_file is not None else None
        self.cursor_file = cursor_file if apply else None
        self.apply = apply
        self.proc = proc
        self.record = record
        self.uid = os.getuid()
        self.deadline = time.monotonic() + float(settings["max_runtime_seconds"])
        self._live_files: dict[Path, _LiveDocument] = {}
        # 同輪只保留近期版本，避免看板持續更新使快取無限成長。
        self._references = lru_cache(maxsize=12)(_ReferenceIndex)
        if state is None:
            if self.state_file is None or self.status_file is None:
                raise ValueError("missing state or live files")
            runtime = self._read_live(self.state_file)
            board = self._read_live(self.status_file)
            state = runtime.data
            documents = (runtime.text, board.text)
            open_documents = board.open_texts
        self.documents = tuple(documents)
        self.open_documents = tuple(open_documents)
        archive_root = settings.get("archive_root")
        self.archive_root = Path(archive_root).resolve() if archive_root else None
        self.active_runs = {
            run_scratch_dir(self.root, run_id).name
            for run_id, worker in (state.get("workers") or {}).items()
            if isinstance(worker, dict)
            and str(worker.get("status") or "").strip().lower() in ACTIVE_WORKER_STATUSES
        }
        self._busy: tuple[float, str] = (float("-inf"), "")
        self.entries: list[dict[str, Any]] = []
        self.kept: dict[str, int] = {}
        self.errors: list[str] = []
        self.archive_space_shortages: list[dict[str, Any]] = []
        self._repo_identity_cache: tuple[set[str] | None, Path | None] | None = None
        self._pytest_provenance_cache: dict[Path, dict[str, Any] | None] = {}
        self.removed = 0
        self.bytes = 0
        self.archived = 0
        self.truncated = False

    # -- evidence that something still needs an entry

    @staticmethod
    def _file_stamp(path: Path) -> tuple[int, ...]:
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _read_live(self, path: Path, *, fresh: bool = False) -> _LiveDocument:
        stamp = self._file_stamp(path)
        cached = self._live_files.get(path)
        if cached is not None and not fresh and cached.stamp == stamp:
            return cached
        # 最後一次檢查一律讀內容，連原地等長覆寫都不能沿用舊版。
        text = path.read_text(encoding="utf-8")
        if cached is not None and cached.text == text:
            cached.stamp = stamp
            return cached
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError(f"{path.name} is not a JSON object")
        open_texts = open_task_texts(data) if path == self.status_file else ()
        doc = _LiveDocument(stamp, text, data, open_texts)
        self._live_files[path] = doc
        return doc

    def _entry_target_paths(self, name: str) -> tuple[Path, ...]:
        targets = [self.root / name]
        if str(self._raw_root) != str(self.root):
            targets.append(self._raw_root / name)
        return tuple(targets)

    def _forbidden_ancestor_roots(self) -> tuple[Path, ...]:
        return (self.repo_root, self.root, self._raw_root)

    def _literal_refers_to(self, text: str, name: str) -> bool:
        if path_referenced_in_text(text, f"{self.root}/{name}"):
            return True
        if str(self._raw_root) != str(self.root):
            return path_referenced_in_text(text, f"{self._raw_root}/{name}")
        return False

    def refers_to(self, text: str, name: str, *, resolve_aliases: bool = True) -> bool:
        """Whether `text` holds the path (or alias) of `name`, which is relative to the root.

        Looks for the known name instead of parsing names out of the text: the
        board is written in Chinese, where "。" or "（" follows a path directly.
        Also resolves symlink and repo-relative aliases when `resolve_aliases` is True.
        """
        if not resolve_aliases:
            return self._literal_refers_to(text, name)
        return self._texts_refer_to((text,), name)

    def _texts_refer_to(self, texts: Iterable[str], name: str, *, fresh: bool = False) -> bool:
        index = self._references(tuple(texts), self.repo_root)
        return self._literal_refers_to(index.literal, name) or index.matches(
            self._entry_target_paths(name), self._forbidden_ancestor_roots(), fresh=fresh,
        )

    @staticmethod
    def _pid_is_alive(pid: Any) -> bool:
        if not pid:
            return False
        try:
            os.kill(int(pid), 0)
        except (OSError, ValueError, TypeError):
            return False
        return True

    def _state_protects_entry(self, state_obj: dict[str, Any], name: str, *, fresh: bool = False) -> bool:
        def strings(value: Any) -> Iterable[str]:
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for key, item in value.items():
                    yield key
                    yield from strings(item)
            elif isinstance(value, list):
                for item in value:
                    yield from strings(item)

        references = []
        workers = state_obj.get("workers") or {}
        if isinstance(workers, dict):
            for run_id, worker in workers.items():
                if not isinstance(worker, dict):
                    continue
                status = str(worker.get("status") or "").strip().lower()
                if status in ACTIVE_WORKER_STATUSES or self._pid_is_alive(worker.get("pid")):
                    if run_scratch_dir(self.root, run_id).name == name:
                        return True
                    references.append(worker)
        for lease_key in ("leases", "worker_leases", "active_leases", "locks"):
            lease_data = state_obj.get(lease_key)
            if lease_data:
                references.append(lease_data)
        queue_events = (state_obj.get("queue") or {}).get("events") if isinstance(state_obj.get("queue"), dict) else None
        if isinstance(queue_events, dict):
            for record in queue_events.values():
                if not isinstance(record, dict):
                    continue
                if str(record.get("status") or "").strip().lower() in {"completed", "failed", "done"}:
                    continue
                references.append(record)
        return self._texts_refer_to(strings(references), name, fresh=fresh)

    def _refresh_live_protection(
        self, name: str, *, protected: bool = False, fresh: bool = False,
    ) -> str | None:
        """最終移除前以 fresh=True 複查即時看板、worker 與租約。"""
        if (self.root / name / ".orchestrator-session").exists():
            return "session_claimed"
        if self.status_file is not None:
            try:
                board = self._read_live(self.status_file, fresh=fresh)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                self.errors.append(f"{name}: unreadable status_file: {exc}"[:240])
                return "open_task_unreadable"
            if self._texts_refer_to(board.open_texts, name, fresh=fresh):
                return "open_task"
            if protected and self._texts_refer_to((board.text,), name, fresh=fresh):
                return "mentioned"
        if self.state_file is not None:
            try:
                runtime = self._read_live(self.state_file, fresh=fresh)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                self.errors.append(f"{name}: unreadable state_file: {exc}"[:240])
                return "state_unreadable"
            if self._state_protects_entry(runtime.data, name, fresh=fresh):
                return "active_run"
            if protected and self._texts_refer_to((runtime.text,), name, fresh=fresh):
                return "mentioned"
        if fresh:
            # 查別名或另一份文件時若又換版，這次不刪，下個項目會讀取新版。
            for path, doc in self._live_files.items():
                try:
                    if doc.stamp != self._file_stamp(path):
                        return "changed"
                except OSError as exc:
                    self.errors.append(f"{name}: {path.name}: {exc}"[:240])
                    return "changed"
        return None

    def _in_use_reason(self, name: str, *, fresh: bool = False) -> str | None:
        """Whether a live process refers to `name`, judged on data at most 30s old."""
        taken, text = self._busy
        if fresh or time.monotonic() - taken >= 30.0:
            try:
                proc_texts = list(self._process_texts())
            except OSError as exc:
                self.errors.append(f"{name}: process query failed: {exc}"[:240])
                return "proc_unreadable"
            text = "\0".join([*proc_texts, *self._registered_worktrees()])
            self._busy = (time.monotonic(), text)
        return "in_use" if self.refers_to(text, name, resolve_aliases=False) else None

    def in_use(self, name: str, *, fresh: bool = False) -> bool:
        """Whether a live process refers to `name`, judged on data at most 30s old."""
        return self._in_use_reason(name, fresh=fresh) is not None

    def _process_texts(self) -> Iterable[str]:
        return process_reference_texts(self.proc)

    def _registered_worktrees(self) -> list[str]:
        result = subprocess.run(
            ["git", "-C", str(self.repo_root), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, check=False, timeout=60,
        )
        if result.returncode != 0:
            # Without the list a live worktree looks like litter. Stop.
            raise RuntimeError(f"cannot list worktrees: {result.stderr.strip()[:160]}")
        return [line for line in result.stdout.splitlines() if line.startswith("worktree ")]

    def holds_mount(self, path: Path) -> bool:
        """The walk misses bind mounts of the same device and `path` itself."""
        try:
            table = os.fsdecode((self.proc / "self" / "mountinfo").read_bytes())
        except OSError:
            return False
        for line in table.splitlines():
            point = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), line.split(" ")[4])
            if point == str(path) or point.startswith(f"{path}/"):
                return True
        return False

    def inspect(self, path: Path, cutoff: float) -> tuple[float, int, list[Path], bool]:
        """(newest change, bytes, git directories, holds a mount), stopping at `cutoff`.

        Uses ctime as well as mtime: a freshly unpacked archive carries the
        old mtimes of its contents.
        """
        info = path.lstat()
        newest = max(info.st_mtime, info.st_ctime)
        size = info.st_blocks * 512
        repos: list[Path] = []
        if not stat.S_ISDIR(info.st_mode):
            return newest, size, repos, False
        pending = [path]
        while pending and newest <= cutoff:
            directory = pending.pop()
            try:
                children = list(os.scandir(directory))
            except FileNotFoundError:
                continue
            if directory.name != ".git" and {"HEAD", "objects", "refs"} <= {child.name for child in children}:
                repos.append(directory)  # A bare repository.
            for child in children:
                try:
                    child_info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if child_info.st_dev != info.st_dev:
                    return newest, size, repos, True
                newest = max(newest, child_info.st_mtime, child_info.st_ctime)
                size += child_info.st_blocks * 512
                if child.name == ".git":
                    repos.append(Path(child.path))
                if stat.S_ISDIR(child_info.st_mode):
                    pending.append(Path(child.path))
        return newest, size, repos, False

    def linked_worktree(self, git_entry: Path, entry: Path) -> bool:
        """True when removing `entry` would break a worktree link that leaves it."""
        def outside(target: Path) -> bool:
            resolved = target.resolve(strict=False)
            return resolved.exists() and resolved != entry and entry not in resolved.parents

        try:
            if git_entry.is_file():
                text = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                return text.startswith("gitdir:") and outside(
                    git_entry.parent / text.partition(":")[2].strip()
                )
            return any(
                outside(Path(link.read_text(encoding="utf-8", errors="replace").strip()))
                for link in (git_entry / "worktrees").glob("*/gitdir")
            )
        except OSError:
            return True

    @staticmethod
    def _clean_git_env(ceiling: Path | None = None) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {
                "GIT_DIR",
                "GIT_WORK_TREE",
                "GIT_COMMON_DIR",
                "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            }
        }
        if ceiling is not None:
            env["GIT_CEILING_DIRECTORIES"] = str(ceiling)
        return env

    def _repo_identity(self) -> tuple[set[str] | None, Path | None]:
        """Return (root commits, common git dir) for the canonical project repo.

        Cached per Sweep. Fails closed as (None, None) if git cannot answer
        or if the canonical repository is shallow / grafted.
        """
        if self._repo_identity_cache is not None:
            return self._repo_identity_cache
        env = self._clean_git_env()
        try:
            common_res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(self.repo_root),
                 "rev-parse", "--path-format=absolute", "--git-common-dir", "--is-shallow-repository"],
                capture_output=True, text=True, errors="replace", check=False, timeout=30, env=env,
            )
            roots_res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(self.repo_root),
                 "rev-list", "--max-parents=0", "--all"],
                capture_output=True, text=True, errors="replace", check=False, timeout=30, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            self._repo_identity_cache = (None, None)
            return self._repo_identity_cache
        if common_res.returncode != 0 or roots_res.returncode != 0:
            self._repo_identity_cache = (None, None)
            return self._repo_identity_cache
        common_lines = [line.strip() for line in common_res.stdout.splitlines() if line.strip()]
        if len(common_lines) != 2 or common_lines[1] != "false":
            self._repo_identity_cache = (None, None)
            return self._repo_identity_cache
        common_dir = Path(common_lines[0]).resolve(strict=False)
        if os.path.lexists(common_dir / "shallow") or os.path.lexists(common_dir / "info" / "grafts"):
            self._repo_identity_cache = (None, None)
            return self._repo_identity_cache
        root_commits = {line.strip() for line in roots_res.stdout.splitlines() if line.strip()}
        self._repo_identity_cache = (root_commits, common_dir)
        return self._repo_identity_cache

    @staticmethod
    def _resolve_pytest_current_symlink(
        parent: Path,
        link_name: str,
        expected_prefix: str,
        min_index: int,
        uid: int,
    ) -> tuple[Path, int] | None:
        """Verify a `make_numbered_dir` `<prefix>current` symlink owned by `uid`."""
        link = parent / link_name
        try:
            link_info = link.lstat()
            if not stat.S_ISLNK(link_info.st_mode) or link_info.st_uid != uid:
                return None
            raw_target = os.readlink(link)
            target = (parent / raw_target).resolve(strict=False)
            if target.parent != parent.resolve():
                return None
            match = re.fullmatch(re.escape(expected_prefix) + r"(\d+)", target.name)
            if match is None or int(match.group(1)) < min_index:
                return None
            target_info = target.lstat()
        except OSError:
            return None
        if (
            stat.S_ISDIR(target_info.st_mode)
            and not stat.S_ISLNK(target_info.st_mode)
            and target_info.st_uid == uid
        ):
            return link, int(match.group(1))
        return None

    @staticmethod
    def _valid_pytest_current_symlink(
        parent: Path,
        link_name: str,
        expected_prefix: str,
        min_index: int,
        uid: int,
    ) -> bool:
        """Verify a `make_numbered_dir` `<prefix>current` symlink owned by `uid`."""
        return Sweep._resolve_pytest_current_symlink(parent, link_name, expected_prefix, min_index, uid) is not None

    def _pytest_repo_context(self, entry: Path, git_entry: Path) -> _PytestRepoContext | None:
        """Return pytest layout & symlink provenance context for `git_entry`.

        Accepts only real directories owned by `self.uid` (no `.git` files, no
        symlinks anywhere between `git_entry` and `entry`) AND verifiable
        pytest `make_numbered_dir` markers (`pytest-current` and
        `<case_prefix>current` symlinks). Bare repos are rejected.
        """
        if git_entry.name != ".git":
            return None
        try:
            git_entry.relative_to(entry)
        except ValueError:
            return None
        node = git_entry
        while True:
            try:
                info = node.lstat()
            except OSError:
                return None
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != self.uid:
                return None
            if node == entry:
                break
            parent = node.parent
            if parent == node:
                return None
            node = parent
        pytest_base = f"pytest-of-{getpass.getuser()}"
        checkout = git_entry.parent
        pytest_of_dir: Path | None = None
        pytest_run_dir: Path | None = None
        run_num: int | None = None
        # Case A: top-level `<root>/pytest-of-<user>/pytest-<n>`
        if entry.parent == self.root / pytest_base:
            match_run = re.fullmatch(r"pytest-(\d+)", entry.name)
            if match_run is not None and checkout != entry and entry in checkout.parents:
                pytest_of_dir = entry.parent
                pytest_run_dir = entry
                run_num = int(match_run.group(1))
        # Case B: ended worker run dir `<root>/orch-<hex>/pytest-of-<user>/pytest-<n>/...`
        elif (
            entry.parent == self.root
            and RUN_DIR_PATTERN.fullmatch(entry.name)
            and entry.name not in self.active_runs
        ):
            rel = checkout.relative_to(entry).parts
            if len(rel) >= 3 and rel[0] == pytest_base:
                match_run = re.fullmatch(r"pytest-(\d+)", rel[1])
                if match_run is not None:
                    pytest_of_dir = entry / rel[0]
                    pytest_run_dir = pytest_of_dir / rel[1]
                    run_num = int(match_run.group(1))
        if pytest_of_dir is None or pytest_run_dir is None or run_num is None:
            return None
        try:
            pof_info = pytest_of_dir.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(pof_info.st_mode) or not stat.S_ISDIR(pof_info.st_mode) or pof_info.st_uid != self.uid:
            return None
        run_resolved = self._resolve_pytest_current_symlink(
            pytest_of_dir, "pytest-current", "pytest-", run_num, self.uid
        )
        if run_resolved is None:
            return None
        run_link, latest_run_num = run_resolved
        rel_to_run = checkout.relative_to(pytest_run_dir).parts
        if len(rel_to_run) < 1:
            return None
        case_dir_name = rel_to_run[0]
        case_dir = pytest_run_dir / case_dir_name
        # Try candidate prefix lengths descending (handles function names ending in digits).
        for split_idx in range(min(30, len(case_dir_name) - 1), 0, -1):
            suffix = case_dir_name[split_idx:]
            prefix = case_dir_name[:split_idx]
            if suffix.isdigit() and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", prefix):
                case_num = int(suffix)
                case_resolved = self._resolve_pytest_current_symlink(
                    pytest_run_dir, f"{prefix}current", prefix, case_num, self.uid
                )
                if case_resolved is not None:
                    case_link, latest_case_num = case_resolved
                    return _PytestRepoContext(
                        pytest_of_dir=pytest_of_dir,
                        pytest_run_dir=pytest_run_dir,
                        run_num=run_num,
                        latest_run_num=latest_run_num,
                        run_link=run_link,
                        case_dir=case_dir,
                        case_prefix=prefix,
                        case_num=case_num,
                        latest_case_num=latest_case_num,
                        case_link=case_link,
                    )
        return None

    def _pytest_run_root(self, entry: Path, git_entry: Path) -> Path | None:
        ctx = self._pytest_repo_context(entry, git_entry)
        return ctx.pytest_run_dir if ctx is not None else None

    def _load_pytest_provenance(self, pytest_run_dir: Path) -> dict[str, Any] | None:
        if pytest_run_dir in self._pytest_provenance_cache:
            return self._pytest_provenance_cache[pytest_run_dir]
        manifest: dict[str, Any] | None = None
        prov_path = pytest_run_dir / PYTEST_PROVENANCE_FILENAME
        try:
            basetemp_st = pytest_run_dir.lstat()
            prov_st = prov_path.lstat()
            if (
                stat.S_ISREG(prov_st.st_mode)
                and not stat.S_ISLNK(prov_st.st_mode)
                and prov_st.st_uid == self.uid
            ):
                data = json.loads(prov_path.read_text(encoding="utf-8"))
                recorded_at_ns = data.get("recorded_at_ns") if isinstance(data, dict) else None
                if (
                    isinstance(data, dict)
                    and data.get("version") == PYTEST_PROVENANCE_VERSION
                    and data.get("uid") == self.uid
                    and data.get("basetemp_dev") == basetemp_st.st_dev
                    and data.get("basetemp_ino") == basetemp_st.st_ino
                    and isinstance(recorded_at_ns, int)
                    and not isinstance(recorded_at_ns, bool)
                    and recorded_at_ns > 0
                    and isinstance(data.get("repos"), dict)
                ):
                    manifest = data
        except (OSError, ValueError, TypeError):
            manifest = None
        self._pytest_provenance_cache[pytest_run_dir] = manifest
        return manifest

    def _verify_pytest_repo_provenance(
        self,
        ctx: _PytestRepoContext,
        checkout: Path,
        git_entry: Path,
        entry: Path,
    ) -> bool:
        """Require exact per-repo attestation frozen by pytest at the end of the case."""
        del entry
        manifest = self._load_pytest_provenance(ctx.pytest_run_dir)
        if manifest is None:
            return False
        try:
            rel_key = checkout.relative_to(ctx.pytest_run_dir).as_posix()
        except ValueError:
            return False
        attested = manifest["repos"].get(rel_key)
        if not isinstance(attested, dict):
            return False
        required_keys = (
            "checkout_dev",
            "checkout_ino",
            "git_dir_dev",
            "git_dir_ino",
            "init_checkout_dev",
            "init_checkout_ino",
            "init_git_dir_dev",
            "init_git_dir_ino",
            "case_created_ns",
            "init_recorded_ns",
            "head_sha",
            "refs_digest",
            "objects_digest",
            "index_digest",
            "status_digest",
            "git_config_digest",
            "git_dir_digest",
            "worktree_digest",
        )
        if any(key not in attested for key in required_keys):
            return False
        case_created_ns = attested["case_created_ns"]
        init_recorded_ns = attested["init_recorded_ns"]
        recorded_at_ns = manifest["recorded_at_ns"]
        if (
            not isinstance(case_created_ns, int)
            or isinstance(case_created_ns, bool)
            or case_created_ns <= 0
            or not isinstance(init_recorded_ns, int)
            or isinstance(init_recorded_ns, bool)
            or init_recorded_ns <= 0
            or not (case_created_ns <= init_recorded_ns <= recorded_at_ns)
            or not _git_dir_timestamps_at_least(git_entry, case_created_ns, self.uid)
        ):
            return False
        current = compute_pytest_git_repo_proof(checkout, git_entry, uid=self.uid)
        if current is None:
            return False
        digest_and_id_keys = (
            "checkout_dev",
            "checkout_ino",
            "git_dir_dev",
            "git_dir_ino",
            "head_sha",
            "refs_digest",
            "objects_digest",
            "index_digest",
            "status_digest",
            "git_config_digest",
            "git_dir_digest",
            "worktree_digest",
        )
        if not all(current[key] == attested[key] for key in digest_and_id_keys):
            return False
        return (
            attested["init_checkout_dev"] == attested["checkout_dev"] == current["checkout_dev"]
            and attested["init_checkout_ino"] == attested["checkout_ino"] == current["checkout_ino"]
            and attested["init_git_dir_dev"] == attested["git_dir_dev"] == current["git_dir_dev"]
            and attested["init_git_dir_ino"] == attested["git_dir_ino"] == current["git_dir_ino"]
        )

    @staticmethod
    def _is_synthetic_test_email(email: str) -> bool:
        cleaned = email.strip().lower()
        local, sep, domain = cleaned.partition("@")
        if not sep or not local or not domain or "@" in domain:
            return False
        if domain in {"example.com", "example.net", "example.org", "example.invalid"}:
            return True
        return domain.endswith((".invalid", ".test", ".example"))

    @staticmethod
    def _split_git_lines_bytes(payload: bytes) -> list[bytes]:
        if payload.endswith(b"\n"):
            payload = payload[:-1]
        if not payload:
            return []
        return payload.split(b"\n")

    @staticmethod
    def _is_internal_pytest_remote_url(raw_value: bytes, checkout: Path, resolved_run_dir: Path) -> bool:
        if not raw_value or b"\0" in raw_value or b"\n" in raw_value or b"\r" in raw_value:
            return False
        value = os.fsdecode(raw_value)
        if "://" in value:
            return False
        # Reject SCP-style remote syntax such as user@host:path.
        colon = value.find(":")
        slash = value.find("/")
        if colon >= 0 and (slash < 0 or colon < slash):
            return False
        candidate_path = checkout / value
        git_suffix_path = checkout / f"{value}.git"
        matched_existing = False
        if os.path.lexists(candidate_path):
            target = candidate_path.resolve(strict=False)
            if not target.exists() or resolved_run_dir not in target.parents:
                return False
            matched_existing = True
        if os.path.lexists(git_suffix_path):
            target_git = git_suffix_path.resolve(strict=False)
            if not target_git.exists() or resolved_run_dir not in target_git.parents:
                return False
            matched_existing = True
        return matched_existing

    def _git_dir_has_only_owned_non_symlinks(self, git_entry: Path) -> bool:
        pending = [git_entry]
        while pending:
            directory = pending.pop()
            try:
                with os.scandir(directory) as it:
                    for child in it:
                        info = child.stat(follow_symlinks=False)
                        if stat.S_ISLNK(info.st_mode) or info.st_uid != self.uid:
                            return False
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(Path(child.path))
            except OSError:
                return False
        return True

    def is_pytest_fixture_git(self, git_entry: Path, entry: Path) -> bool:
        """True only when `git_entry` is provably an isolated pytest-created repo.

        Fail-closed: any doubt (missing pytest provenance symlinks, repo
        timestamps outside pytest run/case lifecycle, symlinks inside `.git`,
        `.git` files, worktrees, modules, alternates, shallow/grafted/replace/
        promisor state, remote/insteadOf outside the pytest run dir, config
        includes, shared root or reachable/reflog/object commit with the
        project repo, or unreadable git state) returns False.
        """
        ctx = self._pytest_repo_context(entry, git_entry)
        if ctx is None:
            return False
        checkout = git_entry.parent
        if not self._verify_pytest_repo_provenance(ctx, checkout, git_entry, entry):
            return False
        if not self._git_dir_has_only_owned_non_symlinks(git_entry):
            return False
        pytest_run_dir = ctx.pytest_run_dir
        if (
            os.path.lexists(git_entry / "commondir")
            or os.path.lexists(git_entry / "shallow")
            or os.path.lexists(git_entry / "info" / "grafts")
        ):
            return False
        for subdir in ("worktrees", "modules"):
            target = git_entry / subdir
            if os.path.lexists(target):
                try:
                    if target.is_symlink():
                        return False
                    with os.scandir(target) as it:
                        if any(it):
                            return False
                except OSError:
                    return False
        replace_dir = git_entry / "refs" / "replace"
        if os.path.lexists(replace_dir):
            try:
                if replace_dir.is_symlink() or not replace_dir.is_dir():
                    return False
                with os.scandir(replace_dir) as it:
                    if any(it):
                        return False
            except OSError:
                return False
        pack_dir = git_entry / "objects" / "pack"
        if os.path.lexists(pack_dir):
            try:
                if pack_dir.is_symlink() or not pack_dir.is_dir():
                    return False
                with os.scandir(pack_dir) as it:
                    if any(child.name.endswith(".promisor") for child in it):
                        return False
            except OSError:
                return False
        for alt_name in ("alternates", "http-alternates"):
            alt = git_entry / "objects" / "info" / alt_name
            if os.path.lexists(alt):
                try:
                    if alt.is_symlink() or not alt.is_file():
                        return False
                    lines = alt.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
                except OSError:
                    return False
                if any(line.strip() and not line.strip().startswith("#") for line in lines):
                    return False
        env = self._clean_git_env(ceiling=checkout.parent)
        try:
            rev = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(checkout),
                 "rev-parse", "--path-format=absolute",
                 "--git-dir", "--git-common-dir", "--show-toplevel", "--is-shallow-repository"],
                capture_output=True, check=False, timeout=30, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if rev.returncode != 0:
            return False
        rev_lines = self._split_git_lines_bytes(rev.stdout)
        if len(rev_lines) != 4 or rev_lines[3] != b"false":
            return False
        resolved_git = git_entry.resolve()
        resolved_checkout = checkout.resolve()
        if (
            Path(os.fsdecode(rev_lines[0])).resolve(strict=False) != resolved_git
            or Path(os.fsdecode(rev_lines[1])).resolve(strict=False) != resolved_git
            or Path(os.fsdecode(rev_lines[2])).resolve(strict=False) != resolved_checkout
        ):
            return False
        try:
            cfg = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(checkout), "config", "--local", "--list", "--null"],
                capture_output=True, check=False, timeout=30, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if cfg.returncode != 0:
            return False
        resolved_run_dir = pytest_run_dir.resolve()
        for raw_item in cfg.stdout.split(b"\0"):
            if not raw_item:
                continue
            raw_key, sep, raw_value = raw_item.partition(b"\n")
            key = os.fsdecode(raw_key).lower()
            if key in ("core.worktree", "include.path", "extensions.partialclone") or key.startswith("includeif."):
                return False
            if key.startswith("url.") and (key.endswith(".insteadof") or key.endswith(".pushinsteadof")):
                return False
            if key.startswith("submodule.") and key.endswith(".url"):
                return False
            if key.startswith("remote.") and key.endswith(".promisor"):
                return False
            if key.startswith("remote.") and (key.endswith(".url") or key.endswith(".pushurl")):
                if not sep or not self._is_internal_pytest_remote_url(raw_value, checkout, resolved_run_dir):
                    return False
        # Verify effective fetch and push URLs (covers global/system insteadOf & pushInsteadOf) with raw bytes.
        try:
            remotes_res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(checkout), "remote"],
                capture_output=True, check=False, timeout=30, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if remotes_res.returncode != 0:
            return False
        for raw_remote_name in self._split_git_lines_bytes(remotes_res.stdout):
            if not raw_remote_name or b"\0" in raw_remote_name:
                return False
            remote_name = os.fsdecode(raw_remote_name)
            for url_args in (
                ["remote", "get-url", "--all", "--", remote_name],
                ["remote", "get-url", "--push", "--all", "--", remote_name],
            ):
                try:
                    url_res = subprocess.run(
                        ["git", "--no-optional-locks", "-C", str(checkout), *url_args],
                        capture_output=True, check=False, timeout=30, env=env,
                    )
                except (OSError, subprocess.SubprocessError):
                    return False
                if url_res.returncode != 0:
                    return False
                resolved_urls = self._split_git_lines_bytes(url_res.stdout)
                if not resolved_urls:
                    return False
                if any(
                    not self._is_internal_pytest_remote_url(raw_url, checkout, resolved_run_dir)
                    for raw_url in resolved_urls
                ):
                    return False
        # Verify refs/replace empty and project isolation. Note: working-tree
        # dirtiness, staged changes, untracked/ignored files, and stash are
        # permitted ONLY when attested verbatim by pytest's per-case
        # provenance manifest verified in `_verify_pytest_repo_provenance`.
        try:
            replace_refs = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(checkout), "for-each-ref", "--count=1", "refs/replace/"],
                capture_output=True, text=True, errors="replace", check=False, timeout=30, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if replace_refs.returncode != 0 or replace_refs.stdout.strip():
            return False
        project_roots, project_common_dir = self._repo_identity()
        if project_roots is None or project_common_dir is None:
            return False
        if resolved_git == project_common_dir:
            return False
        try:
            head_res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(checkout), "rev-parse", "--verify", "--quiet", "HEAD"],
                capture_output=True, text=True, errors="replace", check=False, timeout=30, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if head_res.returncode not in (0, 1):
            return False
        rev_args = ["--all", "--reflog", *(["HEAD"] if head_res.returncode == 0 else [])]
        try:
            cand_roots_res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(checkout), "rev-list", "--max-parents=0", *rev_args],
                capture_output=True, text=True, errors="replace", check=False, timeout=30, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if cand_roots_res.returncode != 0:
            return False
        candidate_roots = {line.strip() for line in cand_roots_res.stdout.splitlines() if line.strip()}
        if candidate_roots & project_roots:
            return False
        try:
            cand_commits_res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(checkout), "rev-list", "--max-count=10001", *rev_args],
                capture_output=True, text=True, errors="replace", check=False, timeout=30, env=env,
            )
            all_objects_res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(checkout),
                 "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)"],
                capture_output=True, text=True, errors="replace", check=False, timeout=30, env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if cand_commits_res.returncode != 0 or all_objects_res.returncode != 0:
            return False
        commit_set: dict[str, None] = {}
        for line in cand_commits_res.stdout.splitlines():
            sha = line.strip()
            if sha:
                commit_set[sha] = None
        for line in all_objects_res.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == "commit":
                commit_set[parts[0]] = None
        candidate_commits = list(commit_set.keys())
        if len(candidate_commits) > 10000:
            return False
        if not candidate_commits:
            # Unborn repo with zero commits is accepted only if proven identical
            # to the attested snapshot with head_sha=None.
            return head_res.returncode == 1
        try:
            batch_res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(self.repo_root),
                 "cat-file", "--batch-check=%(objecttype)"],
                input="\n".join(candidate_commits) + "\n",
                capture_output=True, text=True, errors="replace", check=False, timeout=30,
                env=self._clean_git_env(),
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if batch_res.returncode != 0:
            return False
        batch_lines = [line.strip() for line in batch_res.stdout.splitlines() if line.strip()]
        if len(batch_lines) != len(candidate_commits):
            return False
        for sha, line in zip(candidate_commits, batch_lines):
            if line != f"{sha} missing":
                return False
        return True

    def _check_archive_space(self, size: int) -> tuple[int, int]:
        assert self.archive_root is not None
        needed = int(2 * size + float(self.settings["archive_min_free_gb"]) * 1024 ** 3)
        probe_target = _existing_ancestor(self.archive_root)
        free = shutil.disk_usage(probe_target).free
        if free < needed:
            raise InsufficientArchiveSpace(
                needed,
                free,
                self.archive_root,
                f"archiving needs {needed / 1024 ** 3:.1f} GB free, there are {free / 1024 ** 3:.1f} GB free",
            )
        return needed, free

    def _record_archive_space_shortage(self, name: str, exc: InsufficientArchiveSpace) -> None:
        message = str(exc.strerror or exc)
        self.archive_space_shortages.append({
            "name": name,
            "needed_bytes": exc.needed_bytes,
            "free_bytes": exc.free_bytes,
            "archive_root": str(exc.archive_root),
            "message": message,
        })
        self.errors.append(f"{name}: not archived (insufficient space): {message}"[:240])

    @staticmethod
    def unsaved_git(git_entry: Path) -> bool:
        """Work that exists nowhere else, or a repository that cannot tell us.

        A bare repository has no status, so it always counts as unsaved.
        """
        checkout = git_entry.parent if git_entry.name == ".git" else git_entry
        # Or git answers for a repository around one that it cannot read.
        env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(checkout.parent)}
        for args in (
            # Stated because status.showUntrackedFiles can hide new files.
            ["status", "--porcelain", "--untracked-files=normal"],
            # --all rather than --branches: a stash is a ref of its own.
            ["log", "--oneline", "-1", "HEAD", "--all", "--not", "--remotes"],
        ):
            try:
                result = subprocess.run(
                    ["git", "--no-optional-locks", "-C", str(checkout), *args],
                    capture_output=True, text=True, errors="replace", check=False, timeout=120, env=env,
                )
            except (OSError, subprocess.SubprocessError):
                return True
            if result.returncode != 0 or result.stdout.strip():
                return True
        return False

    def archive(self, path: Path, name: str) -> Path:
        """Store `path` outside the root and prove that the copy can be unpacked.

        Raises when it cannot. The caller must then keep the original.
        """
        if self.archive_root is None:
            raise OSError("no archive directory is configured")
        contents = tree_contents(path)
        if borrows_objects(path, contents):
            raise BorrowedObjects(name)
        # The archive and the copy unpacked from it exist side by side.
        size = _archive_contents_bytes(contents)
        needed, free = self._check_archive_space(size)
        try:
            self.archive_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            partial = self.archive_root / ".partial"
            partial.mkdir(mode=0o700)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise InsufficientArchiveSpace(needed, free, self.archive_root, str(exc)) from exc
            raise
        try:
            written = partial / "entry.tar.gz"
            with tarfile.open(written, "w:gz", compresslevel=6) as tar:
                tar.add(path, arcname=name)
            _fsync(written)
            restored = partial / "restored"
            with tarfile.open(written, "r:gz") as tar:
                # Our own files: keep their modes and links exactly as they are.
                tar.extractall(restored, filter="fully_trusted")
            if tree_contents(restored / name) != contents:
                raise OSError("the archive does not reproduce the original")
            slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name)[:80]
            digest = hashlib.sha256(os.fsencode(name)).hexdigest()[:10]
            final = self.archive_root / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{slug}-{digest}.tar.gz"
            written.rename(final)
            _fsync(self.archive_root)
            return final
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                try:
                    free_now = shutil.disk_usage(_existing_ancestor(self.archive_root)).free
                except OSError:
                    free_now = free
                raise InsufficientArchiveSpace(needed, free_now, self.archive_root, str(exc)) from exc
            raise
        finally:
            self._remove(partial)

    # -- decisions

    def keep(self, reason: str) -> None:
        self.kept[reason] = self.kept.get(reason, 0) + 1

    @staticmethod
    def _find_socket_entries(path: Path) -> list[tuple[Path, os.stat_result]]:
        sockets, _err = _find_socket_entries(path)
        return sockets

    def _socket_in_use_reason(self, path: Path, name: str) -> str | None:
        reason, err = socket_in_use_reason(path, proc=self.proc)
        if err is not None:
            self.errors.append(f"{name}: {err}"[:240])
        return reason

    def _pytest_busy(self, path: Path) -> bool:
        """留下活著的 pytest 與無法判讀的鎖。中斷留下的舊 PID 不構成自建證明。"""
        if path.is_symlink() or not path.is_dir():
            return False
        if path.parent == self.root and RUN_DIR_PATTERN.fullmatch(path.name):
            base = path / f"pytest-of-{getpass.getuser()}"
            if base.is_symlink() or not base.is_dir():
                return False
            return any(self._pytest_busy(child) for child in base.iterdir() if re.fullmatch(r"pytest-\d+", child.name))
        if path.parent.name != f"pytest-of-{getpass.getuser()}":
            return False
        lock = path / ".lock"
        try:
            info = lock.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != self.uid or info.st_size > 32:
                return True
            pid = int(lock.read_bytes())
            return pid <= 0 or _pid_still_exists(pid)
        except FileNotFoundError:
            return False
        except (ValueError, OverflowError, OSError):
            return True

    def _reclaim_fixture_runs(
        self, worker: Path, repos: list[Path], real_repos: list[Path], idle_hours: float,
    ) -> None:
        """只分拆完整可證明的 pytest-N。父層仍是使用中、租約與看板檢查的範圍。"""
        if worker.parent != self.root or not RUN_DIR_PATTERN.fullmatch(worker.name):
            return
        # 不切開工作樹、共用物件庫或可能屬於另一倉庫的目錄。
        for repo in real_repos:
            if repo.is_symlink() or not repo.is_dir() or any(
                os.path.lexists(repo / marker)
                for marker in ("commondir", "worktrees", "objects/info/alternates")
            ):
                return
        candidates = {self._pytest_run_root(worker, repo) for repo in set(repos).difference(real_repos)}
        checkouts = [repo.parent if repo.name == ".git" else repo for repo in real_repos]
        # pytest-current 指向最新編號，驗證較早的目錄時仍需要該目標存在。
        runs = (path for path in candidates if path is not None)
        for run in sorted(runs, key=lambda path: int(path.name.removeprefix("pytest-"))):
            if any(repo.is_relative_to(run) or run.is_relative_to(repo) for repo in checkouts):
                continue
            if self._out_of_time():
                return
            self._pytest_provenance_cache.pop(run, None)
            self.consider(run, worker.name, idle_hours, fixture_only=True)

    def consider(self, path: Path, name: str, idle_hours: float, *, fixture_only: bool = False) -> None:
        """檢查 name 指向的整個範圍。混合目錄只移除其中獨立驗證過的 path。"""
        now = time.time()
        if self._texts_refer_to(self.open_documents, name):
            return self.keep("open_task")
        live_reason = self._refresh_live_protection(name, protected=False)
        if live_reason:
            return self.keep(live_reason)
        in_use_reason = self._in_use_reason(name)
        if in_use_reason:
            return self.keep(in_use_reason)
        if self.holds_mount(path):
            return self.keep("mount")
        cutoff = now - idle_hours * 3600.0
        seen = newest, size, repos, mounted = self.inspect(path, cutoff)
        if newest > cutoff:
            return self.keep("recent")
        if mounted:
            return self.keep("mount")
        sock_reason = self._socket_in_use_reason(path, name)
        if sock_reason:
            return self.keep(sock_reason)
        if any(self.linked_worktree(repo, path) for repo in repos):
            return self.keep("git_worktree")
        protected = fixture_only or newest > now - float(self.settings["protected_idle_hours"]) * 3600.0
        if protected and any(self._texts_refer_to((doc,), name) for doc in self.documents):
            return self.keep("mentioned")
        live_reason = self._refresh_live_protection(name, protected=protected)
        if live_reason:
            return self.keep(live_reason)
        guard = self.root / name
        real_repos = [repo for repo in repos if not self.is_pytest_fixture_git(repo, guard)]
        if fixture_only and (not repos or real_repos or (path / ".orchestrator-session").exists()):
            return self.keep("changed")
        pytest_fixture_repos = len(repos) - len(real_repos)
        unsaved = any(self.unsaved_git(repo) for repo in real_repos)
        if unsaved and protected:
            self.keep("unsaved_git")
            if pytest_fixture_repos:
                self._reclaim_fixture_runs(path, repos, real_repos, idle_hours)
            return
        entry = {
            "name": str(path.relative_to(self.root)), "bytes": size,
            "idle_hours": round((now - newest) / 3600, 1),
        }
        if not unsaved and pytest_fixture_repos > 0:
            entry["pytest_fixture_git"] = pytest_fixture_repos
        archive: Path | None = None
        if unsaved:
            entry["unsaved_git"] = True
            if self.apply:
                try:
                    archive = self.archive(path, name)
                except BorrowedObjects:
                    return self.keep("git_alternates")
                except InsufficientArchiveSpace as exc:
                    self._record_archive_space_shortage(name, exc)
                    return self.keep("archive_failed")
                except Exception as exc:  # Whatever went wrong, there is no proven copy.
                    self.errors.append(f"{name}: not archived: {exc}"[:240])
                    return self.keep("archive_failed")
                entry.update(archive=str(archive), archive_bytes=archive.stat().st_size)
                self._busy = (float("-inf"), "")  # That took a while; look again.
            elif self.archive_root is not None:
                try:
                    archive_source_bytes = _estimate_archive_source_bytes(path)
                    self._check_archive_space(archive_source_bytes)
                except InsufficientArchiveSpace as exc:
                    self._record_archive_space_shortage(name, exc)
                    return self.keep("archive_failed")
                except OSError as exc:
                    self.errors.append(f"{name}: not archived: {exc}"[:240])
                    return self.keep("archive_failed")
        reason = self._refresh_live_protection(name, protected=protected)
        if reason is None:
            reason = self._in_use_reason(name, fresh=True)
        if reason is None:
            reason = self._socket_in_use_reason(path, name)
        # Any change since the first look has a newer ctime than all it saw.
        if reason is None and repos and self.inspect(path, cutoff) != seen:
            reason = "changed"
        if reason is None and self._pytest_busy(guard):
            reason = "in_use"
        if reason is None and self.holds_mount(guard):
            reason = "mount"
        # Re-read live board, state, and session claims AFTER expensive proc,
        # socket, and full-tree scans, immediately before logging/removal.
        if reason is None:
            reason = self._refresh_live_protection(name, protected=protected, fresh=True)
        if reason is None and self.status_file is None and self._texts_refer_to(self.open_documents, name, fresh=True):
            reason = "open_task"
        if reason:
            if archive:
                archive.unlink()  # The original stays, so this is a stale duplicate.
            return self.keep(reason)
        # Logged first: a restart of the supervisor kills the sweep mid-removal.
        self._log(entry)
        if self.apply:
            self._remove(path)
            if os.path.lexists(path):
                self.errors.append(f"{name}: not fully removed")
                self._log({**entry, "error": "not fully removed"})
                return self.keep("failed")
        self.removed += 1
        self.bytes += size - entry.get("archive_bytes", 0)
        self.archived += archive is not None
        self.entries.append(entry)

    def _log(self, entry: dict[str, Any]) -> None:
        if self.record is None:
            return
        try:
            self.record({"applied": self.apply, **entry})
        except OSError as exc:
            # A full disk is what the sweep is for, so it goes on without a log.
            self.record = None
            self.errors.append(f"removal log: {exc}")

    @staticmethod
    def _remove(path: Path) -> None:
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
            return

        def retry(function: Any, failed: str, exc: BaseException) -> None:
            # Module caches and pytest leave read-only directories behind.
            if isinstance(exc, FileNotFoundError):
                return
            try:
                for target in (os.path.dirname(failed), failed):
                    # Directories only: a file may be a hard link into a store.
                    if target.startswith(str(path)) and os.path.isdir(target) and not os.path.islink(target):
                        os.chmod(target, 0o700)
                if function in (os.unlink, os.rmdir):
                    function(failed)
                else:
                    shutil.rmtree(failed, ignore_errors=True)
            except OSError:
                pass  # Reported by the caller's existence check.

        # As text: rmtree hands its own argument back to `retry` unchanged.
        shutil.rmtree(str(path), onexc=retry)

    def _pytest_runs(self, base: Path) -> list[Path]:
        runs = sorted(
            (path for path in base.iterdir()
             if re.fullmatch(r"pytest-\d+", path.name) and path.is_dir() and not path.is_symlink()),
            key=lambda path: int(path.name.partition("-")[2]),
            reverse=True,
        )
        return runs[max(1, int(self.settings["pytest_keep_runs"])):]

    def _resume_at(self, entries: list[tuple[int, Path]]) -> int:
        """游標只改變順序。每輪依實際目錄重新選取並檢查項目。"""
        if self.cursor_file is None:
            return 0
        try:
            cursor = json.loads(self.cursor_file.read_text(encoding="utf-8"))
            if cursor["root"] != str(self.root):
                return 0
            name, stamp = cursor["next"], int(cursor["mtime_ns"])
            for index, (_, path) in enumerate(entries):
                if str(path.relative_to(self.root)) == name:
                    return index
            # 下一項已消失時，由同一時間位置續掃。
            return bisect_left(entries, stamp, key=lambda entry: entry[0])
        except (OSError, ValueError, TypeError, KeyError):
            return 0

    def _guarded(self, path: Path, name: str, idle_hours: float) -> None:
        try:
            self.consider(path, name, idle_hours)
        except FileNotFoundError:
            pass
        except OSError as exc:
            self.errors.append(f"{name}: {exc}")
            self.keep("failed")

    def _out_of_time(self) -> bool:
        if time.monotonic() >= self.deadline:
            self.truncated = True
        return self.truncated

    def run(self) -> dict[str, Any]:
        protected = [Path.home(), self.repo_root, *([self.archive_root] if self.archive_root else [])]
        problem = _unsafe_root(self.root, protected)
        if problem:
            raise RuntimeError(problem)
        if self.apply and self.archive_root:
            try:
                self._remove(self.archive_root / ".partial")  # Of a sweep that was killed.
            except OSError:
                pass  # Archiving will fail and say why; the rest can still go.
        # 首輪由最舊開始。pytest 子目錄也各有位置，避免長串保留項目擋住後面的工作。
        found: list[tuple[int, Path]] = []
        for child in os.scandir(self.root):
            try:
                info = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if info.st_uid != self.uid or not (
                stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            ):
                continue
            found.append((info.st_mtime_ns, Path(child.path)))
        pytest_base = f"pytest-of-{getpass.getuser()}"
        entries = []
        for stamp, path in sorted(found):
            if path.name != pytest_base:
                entries.append((stamp, path))
            elif path.is_dir() and not path.is_symlink():
                entries.extend((stamp, run) for run in self._pytest_runs(path))
        start = self._resume_at(entries)
        for stamp, path in entries[start:] + entries[:start]:
            if self._out_of_time():
                if self.cursor_file is not None:
                    atomic_write_text(self.cursor_file, json.dumps({
                        "root": str(self.root), "next": str(path.relative_to(self.root)), "mtime_ns": stamp,
                    }))
                break
            name = path.name
            if path.parent != self.root:
                if path.parent.is_dir() and not path.parent.is_symlink() and path.is_dir() and not path.is_symlink():
                    self._guarded(path, f"{pytest_base}/{name}", float(self.settings["pytest_idle_hours"]))
                continue
            if any(fnmatch.fnmatchcase(name, pattern) for pattern in self.settings["exclude"]):
                self.keep("excluded")
            elif RUN_DIR_PATTERN.fullmatch(name):
                if name in self.active_runs:
                    self.keep("active_run")
                else:
                    self._guarded(path, name, float(self.settings["run_dir_idle_hours"]))
            else:
                self._guarded(path, name, float(self.settings["idle_hours"]))
        else:
            if self.cursor_file is not None:
                self.cursor_file.unlink(missing_ok=True)
        return self.report()

    def report(self) -> dict[str, Any]:
        return {
            "finished_at": utc_now(),
            "applied": self.apply,
            "removed": self.removed,
            "bytes": self.bytes,
            "archived": self.archived,
            "kept": self.kept,
            "truncated": self.truncated,
            "error_count": len(self.errors),
            "errors": self.errors[:10],
            "archive_space_shortage_count": len(self.archive_space_shortages),
            "archive_space_shortages": self.archive_space_shortages[:20],
        }


def append_sweep_log(report_dir: Path, entry: dict[str, Any]) -> None:
    """One JSON line per removed entry, so a missing file can be explained later."""
    log = report_dir / f"{datetime.now(timezone.utc):%Y%m%d}.jsonl"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"ts": utc_now(), **entry}) + "\n")


def prune_sweep_logs(report_dir: Path, retention_days: float) -> None:
    cutoff = time.time() - retention_days * 86400.0
    for old in report_dir.glob("[0-9]*.jsonl"):
        if old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)
