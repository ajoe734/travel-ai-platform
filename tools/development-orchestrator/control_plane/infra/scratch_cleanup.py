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

import fnmatch
import getpass
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from common import canonical_workspace_root, config_path, parse_iso_utc, utc_now, write_activity_log
from control_plane.domain.worker_lifecycle import ACTIVE_WORKER_STATUSES

RUN_DIR_PREFIX = "orch-"
RUN_DIR_PATTERN = re.compile(r"orch-[0-9a-f]{10}")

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
    if report.get("removed") or report.get("errors"):
        write_activity_log(
            config,
            {
                "type": "scratch_cleanup",
                "message": (
                    f"Reclaimed {report.get('removed')} leftover scratch entr(ies), "
                    f"{int(report.get('bytes') or 0) / (1024 ** 3):.1f} GB"
                ),
                "removed": report.get("removed"),
                "bytes": report.get("bytes"),
                "archived": report.get("archived"),
                "kept": report.get("kept"),
                "errors": report.get("errors"),
                "truncated": report.get("truncated"),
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


class Sweep:
    def __init__(
        self,
        settings: dict[str, Any],
        *,
        repo_root: Path,
        state: dict[str, Any],
        documents: Iterable[str] = (),
        open_documents: Iterable[str] = (),
        apply: bool = False,
        proc: Path = Path("/proc"),
        record: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.settings = settings
        self.root = Path(settings["root"]).resolve()
        self.repo_root = repo_root
        self.apply = apply
        self.proc = proc
        self.record = record
        self.uid = os.getuid()
        self.deadline = time.monotonic() + float(settings["max_runtime_seconds"])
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
        self.removed = 0
        self.bytes = 0
        self.archived = 0
        self.truncated = False

    # -- evidence that something still needs an entry

    def refers_to(self, text: str, name: str) -> bool:
        """Whether `text` holds the path of `name`, which is relative to the root.

        Looks for the known name instead of parsing names out of the text: the
        board is written in Chinese, where "。" or "（" follows a path directly.
        """
        path = f"{self.root}/{name}"
        start = text.find(path)
        while start >= 0:
            end = start + len(path)
            after = text[end:end + 1]
            if not (after.isascii() and (after.isalnum() or after in ("_", "-"))):
                return True
            start = text.find(path, end)
        return False

    def in_use(self, name: str) -> bool:
        """Whether a live process refers to `name`, judged on data at most 30s old."""
        taken, text = self._busy
        if time.monotonic() - taken >= 30.0:
            text = "\0".join([*self._process_texts(), *self._registered_worktrees()])
            self._busy = (time.monotonic(), text)
        return self.refers_to(text, name)

    def _process_texts(self) -> Iterable[str]:
        try:
            # The descriptor of a bound socket does not show its path.
            yield os.fsdecode((self.proc / "net" / "unix").read_bytes())
        except OSError:
            pass
        own = str(os.getpid())
        for process in self.proc.iterdir():
            if not process.name.isdigit() or process.name == own:
                continue
            for name in ("cmdline", "environ"):
                try:
                    yield os.fsdecode((process / name).read_bytes())
                except OSError:
                    pass
            links = [process / "cwd", process / "exe"]
            try:
                links.extend((process / "fd").iterdir())
            except OSError:
                pass
            for link in links:
                try:
                    yield os.readlink(link)
                except OSError:
                    pass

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
        self.archive_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        partial = self.archive_root / ".partial"
        partial.mkdir(mode=0o700)
        try:
            # The archive and the copy unpacked from it exist side by side.
            size = sum(4096 + (entry[2] if entry[0] == "file" else 0) for entry in contents.values())
            needed = 2 * size + float(self.settings["archive_min_free_gb"]) * 1024 ** 3
            free = shutil.disk_usage(partial).free
            if free < needed:
                raise OSError(f"archiving needs {needed / 1024 ** 3:.1f} GB free, there are {free / 1024 ** 3:.1f}")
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
        finally:
            self._remove(partial)

    # -- decisions

    def keep(self, reason: str) -> None:
        self.kept[reason] = self.kept.get(reason, 0) + 1

    def consider(self, path: Path, name: str, idle_hours: float) -> None:
        """Remove `path` when nothing needs it. `name` is relative to the root."""
        now = time.time()
        if any(self.refers_to(text, name) for text in self.open_documents):
            return self.keep("open_task")
        if self.in_use(name):
            return self.keep("in_use")
        if self.holds_mount(path):
            return self.keep("mount")
        cutoff = now - idle_hours * 3600.0
        seen = newest, size, repos, mounted = self.inspect(path, cutoff)
        if newest > cutoff:
            return self.keep("recent")
        if mounted:
            return self.keep("mount")
        if any(self.linked_worktree(repo, path) for repo in repos):
            return self.keep("git_worktree")
        protected = newest > now - float(self.settings["protected_idle_hours"]) * 3600.0
        if protected and any(self.refers_to(text, name) for text in self.documents):
            return self.keep("mentioned")
        unsaved = any(self.unsaved_git(repo) for repo in repos)
        if unsaved and protected:
            return self.keep("unsaved_git")
        entry = {"name": name, "bytes": size, "idle_hours": round((now - newest) / 3600, 1)}
        archive: Path | None = None
        if unsaved:
            entry["unsaved_git"] = True
            if self.apply:
                try:
                    archive = self.archive(path, name)
                except BorrowedObjects:
                    return self.keep("git_alternates")
                except Exception as exc:  # Whatever went wrong, there is no proven copy.
                    self.errors.append(f"{name}: not archived: {exc}"[:240])
                    return self.keep("archive_failed")
                entry.update(archive=str(archive), archive_bytes=archive.stat().st_size)
                self._busy = (float("-inf"), "")  # That took a while; look again.
        reason = "in_use" if self.in_use(name) else None
        # Any change since the first look has a newer ctime than all it saw.
        if reason is None and repos and self.inspect(path, cutoff) != seen:
            reason = "changed"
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

    def _pytest_runs(self, base: Path) -> None:
        runs = sorted(
            (path for path in base.iterdir()
             if re.fullmatch(r"pytest-\d+", path.name) and path.is_dir() and not path.is_symlink()),
            key=lambda path: int(path.name.partition("-")[2]),
            reverse=True,
        )
        for path in runs[max(1, int(self.settings["pytest_keep_runs"])):]:
            if self._out_of_time():
                return
            self._guarded(path, f"{base.name}/{path.name}", float(self.settings["pytest_idle_hours"]))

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
        # Oldest first, so a sweep that runs out of time still makes progress.
        found: list[tuple[float, Path]] = []
        for child in os.scandir(self.root):
            try:
                info = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if info.st_uid != self.uid or not (
                stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            ):
                continue
            found.append((info.st_mtime, Path(child.path)))
        pytest_base = f"pytest-of-{getpass.getuser()}"
        for _mtime, path in sorted(found):
            if self._out_of_time():
                break
            name = path.name
            if name == pytest_base:
                if path.is_dir() and not path.is_symlink():
                    self._pytest_runs(path)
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
