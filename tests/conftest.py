"""Record per-repo attestation for git repositories created inside pytest tmp_path.

The development orchestrator's scratch cleanup tool must never delete a real
manual git repository or post-exit commit just because it sits under a
`pytest-of-<user>/pytest-<n>` directory. At session finish, this hook walks
only the active pytest session's own `basetemp` (without following symlinks,
never touching repository files, and never calling `getbasetemp()` if no
`tmp_path` was allocated), computes content/state digests for each isolated
git repository it finds, and writes `.pytest-fixture-git-provenance.json`.

No raw file contents, environment variables, remote URLs, or credentials are
written into the manifest.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

PROVENANCE_FILENAME = ".pytest-fixture-git-provenance.json"
PROVENANCE_VERSION = 1
_REPO_ROOT = Path(__file__).resolve().parents[1]
_GIT_ENV_STRIP = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
}
_SESSION_DIRS_KEY = pytest.StashKey[set[Path]]()


def _clean_git_env(ceiling: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
    env["GIT_CEILING_DIRECTORIES"] = str(ceiling)
    return env


def _valid_basetemp(basetemp: Path, uid: int) -> bool:
    try:
        info = basetemp.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_uid != uid:
            return False
        parent = basetemp.parent
        parent_info = parent.lstat()
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or stat.S_ISLNK(parent_info.st_mode)
            or parent_info.st_uid != uid
        ):
            return False
    except OSError:
        return False
    if parent.name != f"pytest-of-{getpass.getuser()}":
        return False
    if re.fullmatch(r"pytest-\d+", basetemp.name) is None:
        return False
    resolved = basetemp.resolve(strict=False)
    if resolved == Path.home().resolve(strict=False):
        return False
    repo_resolved = _REPO_ROOT.resolve(strict=False)
    if resolved == repo_resolved or repo_resolved in resolved.parents:
        return False
    return True


def _git_dir_has_only_owned_non_symlinks(git_dir: Path, uid: int) -> bool:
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


def _worktree_digest(checkout: Path, git_dir: Path, uid: int) -> str | None:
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


def _compute_repo_proof(checkout: Path, git_dir: Path, uid: int) -> dict[str, Any] | None:
    try:
        checkout_st = checkout.lstat()
        git_st = git_dir.lstat()
        if (
            stat.S_ISLNK(checkout_st.st_mode)
            or not stat.S_ISDIR(checkout_st.st_mode)
            or checkout_st.st_uid != uid
            or stat.S_ISLNK(git_st.st_mode)
            or not stat.S_ISDIR(git_st.st_mode)
            or git_st.st_uid != uid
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
    if not _git_dir_has_only_owned_non_symlinks(git_dir, uid):
        return None
    env = _clean_git_env(checkout.parent)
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
    wt_digest = _worktree_digest(checkout, git_dir, uid)
    if wt_digest is None:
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
        "worktree_digest": wt_digest,
    }


def _write_provenance_manifest(basetemp: Path, uid: int, allowed_roots: set[Path] | None = None) -> None:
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
                    if stat.S_ISLNK(info.st_mode) or info.st_uid != uid:
                        continue
                    if child.name == ".git":
                        if not stat.S_ISDIR(info.st_mode):
                            continue
                        checkout = child_path.parent
                        if allowed_roots is not None:
                            checkout_resolved = checkout.resolve(strict=False)
                            if not any(
                                checkout_resolved == root or root in checkout_resolved.parents
                                for root in allowed_roots
                            ):
                                continue
                        proof = _compute_repo_proof(checkout, child_path, uid)
                        if proof is not None:
                            rel_key = checkout.relative_to(basetemp).as_posix()
                            repos[rel_key] = proof
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(child_path)
        except OSError:
            continue
    if not repos:
        return
    manifest = {
        "version": PROVENANCE_VERSION,
        "uid": uid,
        "basetemp_dev": basetemp_st.st_dev,
        "basetemp_ino": basetemp_st.st_ino,
        "recorded_at_ns": time.time_ns(),
        "repos": dict(sorted(repos.items())),
    }
    target = basetemp / PROVENANCE_FILENAME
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


def pytest_configure(config: pytest.Config) -> None:
    config.stash[_SESSION_DIRS_KEY] = set()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Any:
    yield
    try:
        session_dirs = item.config.stash.get(_SESSION_DIRS_KEY, None)
        if session_dirs is None:
            return
        funcargs = getattr(item, "funcargs", None) or {}
        raw_tmp = funcargs.get("tmp_path")
        if raw_tmp is not None:
            session_dirs.add(Path(raw_tmp).resolve(strict=False))
    except Exception:
        pass


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    del exitstatus
    try:
        factory = getattr(session.config, "_tmp_path_factory", None)
        basetemp = getattr(factory, "_basetemp", None)
        if basetemp is None:
            return
        basetemp_path = Path(basetemp)
        uid = os.getuid()
        if not _valid_basetemp(basetemp_path, uid):
            return
        session_dirs = session.config.stash.get(_SESSION_DIRS_KEY, None)
        allowed = session_dirs if session_dirs else None
        _write_provenance_manifest(basetemp_path, uid, allowed_roots=allowed)
    except Exception:
        pass
