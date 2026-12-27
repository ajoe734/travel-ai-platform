"""Record per-repo attestation for git repositories created inside pytest tmp_path.

The development orchestrator's scratch cleanup tool must never delete a real
manual git repository or post-exit commit just because it sits under a
`pytest-of-<user>/pytest-<n>` directory. At each test case's teardown (before
`pytest_runtest_logfinish`), this hook inspects only that case's own `tmp_path`
/ `tmpdir` (without following symlinks, never touching repository files, and
never calling `getbasetemp()` if no `tmp_path` was allocated) and freezes
per-repo content/state digests in memory. At session finish, it ONLY writes
those already-frozen proofs to `.pytest-fixture-git-provenance.json` without
rescanning `basetemp`.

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
import sys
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
_ATTESTED_REPOS_KEY = pytest.StashKey[dict[str, dict[str, Any]]]()
_SEALED_CASE_DIRS_KEY = pytest.StashKey[set[Path]]()
_CASE_START_NS_KEY = pytest.StashKey[dict[Path, int]]()
_CREATED_GIT_REPOS_KEY = pytest.StashKey[set[Path]]()
_ACTIVE_CONFIG_STACK: list[pytest.Config] = []
_AUDIT_HOOK_INSTALLED = False


def _parse_git_init_target(executable: Any, cmd_args: Any, cwd: Any) -> Path | None:
    if not isinstance(cmd_args, (list, tuple)) or not cmd_args:
        return None
    try:
        tokens = [os.fsdecode(os.fspath(tok)) for tok in cmd_args]
        exec_name = Path(os.fsdecode(os.fspath(executable))).name if executable is not None else ""
    except (TypeError, OSError):
        return None
    if Path(tokens[0]).name != "git" and exec_name != "git":
        return None
    try:
        base_dir = Path(os.fsdecode(os.fspath(cwd))) if cwd is not None else Path.cwd()
    except (TypeError, OSError):
        return None

    global_with_value = {"-c", "--namespace", "--super-prefix", "--config-env", "--exec-path"}
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-C":
            if idx + 1 >= len(tokens):
                return None
            base_dir = base_dir / tokens[idx + 1]
            idx += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            base_dir = base_dir / tok[2:]
            idx += 1
            continue
        if tok in {"--bare", "--git-dir", "--work-tree"} or tok.startswith(("--git-dir=", "--work-tree=")):
            return None
        if tok in global_with_value:
            if idx + 1 >= len(tokens):
                return None
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        break
    if idx >= len(tokens) or tokens[idx] != "init":
        return None
    idx += 1

    init_with_value = {"-b", "--initial-branch", "--template", "--object-format", "--ref-format"}
    seen_double_dash = False
    target: Path | None = None
    while idx < len(tokens):
        tok = tokens[idx]
        if not seen_double_dash:
            if tok == "--":
                seen_double_dash = True
                idx += 1
                continue
            if tok in {"--bare", "--separate-git-dir"} or tok.startswith("--separate-git-dir="):
                return None
            if tok in init_with_value:
                if idx + 1 >= len(tokens):
                    return None
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
        target = base_dir / tok
        break
    if target is None:
        target = base_dir
    return target.resolve(strict=False)


def _audit_git_init(event: str, args: tuple[Any, ...]) -> None:
    if event != "subprocess.Popen" or not _ACTIVE_CONFIG_STACK:
        return
    try:
        executable, cmd_args, cwd = args[0], args[1], args[2]
        target_resolved = _parse_git_init_target(executable, cmd_args, cwd)
        if target_resolved is None:
            return
        config = _ACTIVE_CONFIG_STACK[-1]
        factory = getattr(config, "_tmp_path_factory", None)
        basetemp = getattr(factory, "_basetemp", None)
        if basetemp is None:
            return
        basetemp_resolved = Path(basetemp).resolve(strict=False)
        if basetemp_resolved not in target_resolved.parents:
            return
        if os.path.lexists(target_resolved / ".git"):
            return
        created = config.stash.get(_CREATED_GIT_REPOS_KEY, None)
        if created is not None:
            created.add(target_resolved)
    except Exception:
        return


def _git_dir_created_after(git_dir: Path, min_ns: int, uid: int) -> bool:
    pending = [git_dir]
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


def _scan_case_dir_for_repo_proofs(
    case_dir: Path,
    basetemp: Path,
    uid: int,
    *,
    case_start_ns: int,
    created_repos: set[Path],
) -> dict[str, dict[str, Any]]:
    repos: dict[str, dict[str, Any]] = {}
    pending = [case_dir]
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
                        if checkout.resolve(strict=False) not in created_repos:
                            continue
                        if not _git_dir_created_after(child_path, case_start_ns, uid):
                            continue
                        proof = _compute_repo_proof(checkout, child_path, uid)
                        if proof is not None:
                            proof["case_created_ns"] = case_start_ns
                            rel_key = checkout.relative_to(basetemp).as_posix()
                            repos[rel_key] = proof
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(child_path)
        except OSError:
            continue
    return repos


def _write_provenance_manifest(
    basetemp: Path,
    uid: int,
    attested_repos: dict[str, dict[str, Any]],
) -> None:
    if not attested_repos:
        return
    basetemp_st = basetemp.lstat()
    manifest = {
        "version": PROVENANCE_VERSION,
        "uid": uid,
        "basetemp_dev": basetemp_st.st_dev,
        "basetemp_ino": basetemp_st.st_ino,
        "recorded_at_ns": time.time_ns(),
        "repos": dict(sorted(attested_repos.items())),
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


def _seal_item_case_dirs(item: pytest.Item) -> None:
    try:
        attested_repos = item.config.stash.get(_ATTESTED_REPOS_KEY, None)
        sealed_dirs = item.config.stash.get(_SEALED_CASE_DIRS_KEY, None)
        case_starts = item.config.stash.get(_CASE_START_NS_KEY, None)
        created_repos = item.config.stash.get(_CREATED_GIT_REPOS_KEY, None)
        if attested_repos is None or sealed_dirs is None or case_starts is None or created_repos is None:
            return
        factory = getattr(item.config, "_tmp_path_factory", None)
        basetemp = getattr(factory, "_basetemp", None)
        if basetemp is None:
            return
        basetemp_path = Path(basetemp)
        uid = os.getuid()
        if not _valid_basetemp(basetemp_path, uid):
            return
        basetemp_resolved = basetemp_path.resolve(strict=False)
        funcargs = getattr(item, "funcargs", None) or {}
        for arg_name in ("tmp_path", "tmpdir"):
            raw_tmp = funcargs.get(arg_name)
            if raw_tmp is None:
                continue
            case_dir = Path(str(raw_tmp))
            try:
                info = case_dir.lstat()
            except OSError:
                continue
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_uid != uid:
                continue
            case_resolved = case_dir.resolve(strict=False)
            if case_resolved == basetemp_resolved or basetemp_resolved not in case_resolved.parents:
                continue
            if case_resolved in sealed_dirs:
                continue
            case_start_ns = case_starts.get(case_resolved)
            if case_start_ns is None:
                continue
            sealed_dirs.add(case_resolved)
            for rel_key, proof in _scan_case_dir_for_repo_proofs(
                case_dir,
                basetemp_path,
                uid,
                case_start_ns=case_start_ns,
                created_repos=created_repos,
            ).items():
                if rel_key not in attested_repos:
                    attested_repos[rel_key] = proof
    except Exception:
        pass


def pytest_configure(config: pytest.Config) -> None:
    global _AUDIT_HOOK_INSTALLED
    config.stash[_ATTESTED_REPOS_KEY] = {}
    config.stash[_SEALED_CASE_DIRS_KEY] = set()
    config.stash[_CASE_START_NS_KEY] = {}
    config.stash[_CREATED_GIT_REPOS_KEY] = set()
    if not _AUDIT_HOOK_INSTALLED:
        sys.addaudithook(_audit_git_init)
        _AUDIT_HOOK_INSTALLED = True


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest) -> Any:
    outcome = yield
    try:
        if fixturedef.argname not in ("tmp_path", "tmpdir"):
            return
        case_starts = request.config.stash.get(_CASE_START_NS_KEY, None)
        if case_starts is None:
            return
        result = outcome.get_result()
        case_dir = Path(str(result))
        case_resolved = case_dir.resolve(strict=False)
        if case_resolved not in case_starts:
            st = case_dir.lstat()
            case_starts[case_resolved] = min(st.st_ctime_ns, st.st_mtime_ns)
    except Exception:
        pass


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Any:
    _ACTIVE_CONFIG_STACK.append(item.config)
    try:
        yield
    finally:
        _ACTIVE_CONFIG_STACK.pop()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Any:
    _ACTIVE_CONFIG_STACK.append(item.config)
    try:
        yield
    finally:
        _ACTIVE_CONFIG_STACK.pop()
    _seal_item_case_dirs(item)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Any:
    yield
    _seal_item_case_dirs(item)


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
        attested_repos = session.config.stash.get(_ATTESTED_REPOS_KEY, None)
        if not attested_repos:
            return
        _write_provenance_manifest(basetemp_path, uid, attested_repos)
    except Exception:
        pass
