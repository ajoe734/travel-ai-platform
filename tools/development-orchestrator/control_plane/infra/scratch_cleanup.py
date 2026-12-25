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
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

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
    settings.setdefault("root", tempfile.gettempdir())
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
        apply: bool = False,
        proc: Path = Path("/proc"),
    ) -> None:
        self.settings = settings
        self.root = Path(settings["root"]).resolve()
        self.repo_root = repo_root
        self.apply = apply
        self.proc = proc
        self.uid = os.getuid()
        self.deadline = time.monotonic() + float(settings["max_runtime_seconds"])
        self._name = re.compile(re.escape(str(self.root)) + r"/([^/\s\"'`:,;)\]}>\\\x00]+)")
        self._run_name = re.compile(re.escape(str(self.root)) + r"/(pytest-of-[^/\s]+/pytest-\d+)")
        self.mentioned = {name for text in documents for name in self._name.findall(text)}
        self.active_runs = {
            run_scratch_dir(self.root, run_id).name
            for run_id, worker in (state.get("workers") or {}).items()
            if isinstance(worker, dict)
            and str(worker.get("status") or "").strip().lower() in ACTIVE_WORKER_STATUSES
        }
        self._busy: tuple[float, set[str]] = (float("-inf"), set())
        self.entries: list[dict[str, Any]] = []
        self.kept: dict[str, int] = {}
        self.errors: list[str] = []
        self.removed = 0
        self.bytes = 0
        self.truncated = False

    # -- evidence that something still needs an entry

    def busy(self) -> set[str]:
        """Names under the root that a live process refers to, at most 30s old."""
        taken, names = self._busy
        if time.monotonic() - taken < 30.0:
            return names
        names = set()
        own = str(os.getpid())
        for process in self.proc.iterdir():
            if not process.name.isdigit() or process.name == own:
                continue
            texts: list[str] = []
            for name in ("cmdline", "environ"):
                try:
                    texts.append((process / name).read_bytes().decode("utf-8", "replace"))
                except OSError:
                    pass
            links = [process / "cwd", process / "exe"]
            try:
                links.extend((process / "fd").iterdir())
            except OSError:
                pass
            for link in links:
                try:
                    target = os.readlink(link)
                except OSError:
                    continue
                texts.append(target)
                if target.startswith(f"{self.root}/"):
                    # A real path, so unlike free text it may contain spaces.
                    names.add(target[len(str(self.root)) + 1:].split("/", 1)[0])
            for text in texts:
                names.update(self._name.findall(text))
                names.update(self._run_name.findall(text))
        names |= self._registered_worktrees()
        self._busy = (time.monotonic(), names)
        return names

    def _registered_worktrees(self) -> set[str]:
        result = subprocess.run(
            ["git", "-C", str(self.repo_root), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, check=False, timeout=60,
        )
        if result.returncode != 0:
            # Without the list a live worktree looks like litter. Stop.
            raise RuntimeError(f"cannot list worktrees: {result.stderr.strip()[:160]}")
        return {
            name
            for line in result.stdout.splitlines()
            if line.startswith("worktree ")
            for name in self._name.findall(line)
        }

    def inspect(self, path: Path, cutoff: float) -> tuple[float, int, list[Path], bool]:
        """(newest change, bytes, git entries, holds a mount), stopping at `cutoff`.

        Uses ctime as well as mtime: a freshly unpacked archive carries the
        old mtimes of its contents.
        """
        info = path.lstat()
        newest = max(info.st_mtime, info.st_ctime)
        size = info.st_blocks * 512
        repos: list[Path] = []
        if not stat.S_ISDIR(info.st_mode):
            return newest, size, repos, False
        pending = [(path, 0)]
        while pending and newest <= cutoff:
            directory, depth = pending.pop()
            try:
                children = list(os.scandir(directory))
            except FileNotFoundError:
                continue
            for child in children:
                try:
                    child_info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if child_info.st_dev != info.st_dev:
                    return newest, size, repos, True
                newest = max(newest, child_info.st_mtime, child_info.st_ctime)
                size += child_info.st_blocks * 512
                if child.name == ".git" and depth < 4:
                    repos.append(Path(child.path))
                if stat.S_ISDIR(child_info.st_mode):
                    pending.append((Path(child.path), depth + 1))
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
    def unsaved_git(checkout: Path) -> bool:
        """Work that exists nowhere else, or a repository that cannot tell us."""
        for args in (
            ["status", "--porcelain"],
            ["log", "--oneline", "-1", "HEAD", "--branches", "--not", "--remotes"],
        ):
            try:
                result = subprocess.run(
                    ["git", "--no-optional-locks", "-C", str(checkout), *args],
                    capture_output=True, text=True, errors="replace", check=False, timeout=120,
                )
            except (OSError, subprocess.SubprocessError):
                return True
            if result.returncode != 0 or result.stdout.strip():
                return True
        return False

    # -- decisions

    def keep(self, reason: str) -> None:
        self.kept[reason] = self.kept.get(reason, 0) + 1

    def consider(self, path: Path, name: str, idle_hours: float) -> None:
        """Remove `path` when nothing needs it. `name` is relative to the root."""
        now = time.time()
        if name in self.busy():
            return self.keep("in_use")
        cutoff = now - idle_hours * 3600.0
        newest, size, repos, mounted = self.inspect(path, cutoff)
        if newest > cutoff:
            return self.keep("recent")
        if mounted:
            return self.keep("mount")
        if any(self.linked_worktree(repo, path) for repo in repos):
            return self.keep("git_worktree")
        if newest > now - float(self.settings["protected_idle_hours"]) * 3600.0:
            if name in self.mentioned:
                return self.keep("mentioned")
            if any(self.unsaved_git(repo.parent) for repo in repos):
                return self.keep("unsaved_git")
        if name in self.busy():
            return self.keep("in_use")
        if self.apply:
            self._remove(path)
            if os.path.lexists(path):
                self.errors.append(f"{name}: not fully removed")
                return self.keep("failed")
        self.removed += 1
        self.bytes += size
        self.entries.append({"name": name, "bytes": size, "idle_hours": round((now - newest) / 3600, 1)})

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
                    if target.startswith(str(path)) and not os.path.islink(target):
                        os.chmod(target, 0o700)
                if function in (os.unlink, os.rmdir):
                    function(failed)
                else:
                    shutil.rmtree(failed, ignore_errors=True)
            except OSError:
                pass  # Reported by the caller's existence check.

        shutil.rmtree(path, onexc=retry)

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
        problem = _unsafe_root(self.root, [Path.home(), self.repo_root])
        if problem:
            raise RuntimeError(problem)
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
        return {
            "finished_at": utc_now(),
            "applied": self.apply,
            "removed": self.removed,
            "bytes": self.bytes,
            "kept": self.kept,
            "truncated": self.truncated,
            "error_count": len(self.errors),
            "errors": self.errors[:10],
        }


def write_sweep_log(report_dir: Path, sweep: Sweep, retention_days: float) -> None:
    """One JSON line per removed entry, so a missing file can be explained later."""
    log = report_dir / f"{datetime.now(timezone.utc):%Y%m%d}.jsonl"
    with log.open("a", encoding="utf-8") as handle:
        for entry in sweep.entries:
            handle.write(json.dumps({"ts": utc_now(), "applied": sweep.apply, **entry}) + "\n")
    cutoff = time.time() - retention_days * 86400.0
    for old in report_dir.glob("[0-9]*.jsonl"):
        if old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)
