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
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

PROVENANCE_FILENAME = ".pytest-fixture-git-provenance.json"
PROVENANCE_VERSION = 2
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
_CREATED_GIT_REPOS_KEY = pytest.StashKey[dict[Path, dict[str, int]]]()
_ACTIVE_CONFIG_STACK: list[pytest.Config] = []
_ORIG_RUN = subprocess.run
_ORIG_CALL = subprocess.call
_RUN_SIG = inspect.signature(_ORIG_RUN)
_CALL_SIG = inspect.signature(_ORIG_CALL)
_POPEN_SIG = inspect.signature(subprocess.Popen)
_NONEMPTY_ENV_UNSAFE = {"GIT_TEMPLATE_DIR", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG"}
_UNSAFE_GIT_CONFIG_KEYS = {"core.bare", "core.worktree", "init.templatedir", "core.hookspath", "include.path"}
_SAFE_GLOBAL_FLAGS = {
    "--no-pager",
    "--no-replace-objects",
    "--no-optional-locks",
    "--literal-pathspecs",
    "--glob-pathspecs",
    "--noglob-pathspecs",
    "--icase-pathspecs",
}
_SAFE_INIT_FLAGS = {"-q", "--quiet"}
_SAFE_INIT_VALUE_PREFIXES = ("--initial-branch=", "--object-format=", "--ref-format=")
_SAFE_INIT_VALUE_FLAGS = {"-b", "--initial-branch", "--object-format", "--ref-format"}
_REAL_GIT = shutil.which("git")
_SUBPROCESS_HOOK_INSTALLED = False


def _is_unsafe_config_key(cfg_key: str) -> bool:
    key = cfg_key.strip().lower()
    if not key:
        return True
    if key in _UNSAFE_GIT_CONFIG_KEYS or key.startswith("includeif."):
        return True
    if key.startswith("url.") and (key.endswith(".insteadof") or key.endswith(".pushinsteadof")):
        return True
    return False


def _parse_git_init_target(executable: Any, cmd_args: Any, cwd: Any) -> tuple[Path, Path, bool, str] | None:
    if not isinstance(cmd_args, (list, tuple)) or not cmd_args:
        return None
    try:
        tokens = [os.fsdecode(os.fspath(tok)) for tok in cmd_args]
        exec_str = os.fsdecode(os.fspath(executable)) if executable is not None else ""
        exec_name = Path(exec_str).name if executable is not None else ""
    except (TypeError, OSError):
        return None
    if executable is not None:
        if exec_name != "git":
            return None
        git_cmd = exec_str
    else:
        if Path(tokens[0]).name != "git":
            return None
        git_cmd = tokens[0]
    try:
        if cwd is not None:
            base_dir = Path(os.fsdecode(os.fspath(cwd)))
            if not base_dir.is_dir():
                return None
            base_dir = base_dir.resolve(strict=True)
        else:
            base_dir = Path.cwd().resolve(strict=True)
    except (TypeError, OSError):
        return None

    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-C":
            if idx + 1 >= len(tokens):
                return None
            try:
                next_dir = base_dir / tokens[idx + 1]
                if not next_dir.is_dir():
                    return None
                base_dir = next_dir.resolve(strict=True)
            except OSError:
                return None
            idx += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            try:
                next_dir = base_dir / tok[2:]
                if not next_dir.is_dir():
                    return None
                base_dir = next_dir.resolve(strict=True)
            except OSError:
                return None
            idx += 1
            continue
        if tok == "-c":
            if idx + 1 >= len(tokens) or "=" not in tokens[idx + 1]:
                return None
            cfg_key = tokens[idx + 1].partition("=")[0]
            if _is_unsafe_config_key(cfg_key):
                return None
            idx += 2
            continue
        if tok.startswith("-c") and len(tok) > 2:
            expr = tok[2:]
            if "=" not in expr or _is_unsafe_config_key(expr.partition("=")[0]):
                return None
            idx += 1
            continue
        if tok in _SAFE_GLOBAL_FLAGS:
            idx += 1
            continue
        # Strict allowlist: reject unknown flags, abbreviations, --config-env,
        # --git-dir, --work-tree, --exec-path, --namespace, --bare, etc.
        if tok.startswith("-"):
            return None
        break
    if idx >= len(tokens) or tokens[idx] != "init":
        return None
    idx += 1

    seen_double_dash = False
    target: Path | None = None
    while idx < len(tokens):
        tok = tokens[idx]
        if not seen_double_dash:
            if tok == "--":
                seen_double_dash = True
                idx += 1
                continue
            if tok in _SAFE_INIT_FLAGS:
                idx += 1
                continue
            if tok in _SAFE_INIT_VALUE_FLAGS:
                if idx + 1 >= len(tokens):
                    return None
                idx += 2
                continue
            if (tok.startswith("-b") and len(tok) > 2) or tok.startswith(_SAFE_INIT_VALUE_PREFIXES):
                idx += 1
                continue
            # Strict allowlist: reject --template, --templ=..., --bare,
            # --separate-git-dir, --shared, and any unknown flag/abbreviation.
            if tok.startswith("-"):
                return None
        if target is not None:
            return None
        target = base_dir / tok
        idx += 1
    has_positional_target = target is not None
    if target is None:
        target = base_dir
    return target.resolve(strict=False), base_dir, has_positional_target, git_cmd


def _effective_git_config_is_safe(
    git_cmd: str,
    effective_cwd: Path,
    effective_env: Mapping[Any, Any],
) -> bool:
    if not _REAL_GIT or not effective_cwd.is_dir():
        return False
    try:
        probe_env = {os.fsdecode(k): os.fsdecode(v) for k, v in effective_env.items()}
        resolved_git = shutil.which(git_cmd, path=probe_env.get("PATH", os.defpath))
        if not resolved_git:
            return False
        if Path(resolved_git).resolve(strict=False) != Path(_REAL_GIT).resolve(strict=False):
            return False
        res = _ORIG_RUN(
            [_REAL_GIT, "--no-optional-locks", "config", "--list", "--null", "--includes", "--show-scope"],
            cwd=str(effective_cwd),
            env=probe_env,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, TypeError, subprocess.SubprocessError):
        return False
    if res.returncode != 0:
        return False
    tokens = res.stdout.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    if len(tokens) % 2 != 0:
        return False
    for idx in range(0, len(tokens), 2):
        scope = os.fsdecode(tokens[idx]).strip().lower()
        if scope in ("local", "worktree"):
            continue
        raw_key, _sep, _raw_val = tokens[idx + 1].partition(b"\n")
        key = os.fsdecode(raw_key).strip().lower()
        if _is_unsafe_config_key(key):
            return False
    return True


def _ancestors_owned_non_symlinks(path: Path, stop_dir: Path, uid: int, *, require_exist: bool) -> bool:
    """Verify every ancestor from `path` up to `stop_dir` (inclusive) is a real dir owned by `uid`."""
    node = path
    while True:
        try:
            st = node.lstat()
        except FileNotFoundError:
            if require_exist or node == stop_dir:
                return False
            parent = node.parent
            if parent == node:
                return False
            node = parent
            continue
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            return False
        if node == stop_dir:
            return True
        parent = node.parent
        if parent == node:
            return False
        node = parent


def _cleanup_precreated_git_dirs(git_dir: Path, created_dirs: list[Path]) -> None:
    try:
        os.rmdir(git_dir)
    except OSError:
        pass
    for directory in reversed(created_dirs):
        try:
            os.rmdir(directory)
        except OSError:
            pass


def _has_relative_config_env(effective_env: Mapping[Any, Any]) -> bool:
    """True when any Git config location env var depends on the active cwd."""
    home_val = effective_env.get("HOME")
    home_str = os.fsdecode(home_val) if home_val is not None else ""
    if home_str != "" and not os.path.isabs(home_str):
        return True
    for var in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "XDG_CONFIG_HOME"):
        raw = effective_env.get(var)
        if raw is None:
            continue
        val = os.fsdecode(raw)
        if val == "" or os.path.isabs(val):
            continue
        if val == "~" or val.startswith("~/"):
            if home_str == "" or not os.path.isabs(home_str):
                return True
        else:
            return True
    return False


def _prepare_git_init_watch(sig: inspect.Signature, pargs: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Any, ...] | None:
    if not _ACTIVE_CONFIG_STACK:
        return None
    created_dirs: list[Path] = []
    git_dir_created: Path | None = None
    try:
        outer = sig.bind_partial(*pargs, **kwargs)
        popenargs = outer.arguments.get("popenargs", ())
        popen_kwargs = outer.arguments.get("kwargs", {})
        if not isinstance(popen_kwargs, Mapping):
            return None
        popen_bound = _POPEN_SIG.bind_partial(*popenargs, **popen_kwargs)
        args = popen_bound.arguments.get("args")
        if (
            popen_bound.arguments.get("shell")
            or popen_bound.arguments.get("user") is not None
            or popen_bound.arguments.get("group") is not None
            or popen_bound.arguments.get("extra_groups") is not None
            or popen_bound.arguments.get("preexec_fn") is not None
        ):
            return None
        umask_arg = popen_bound.arguments.get("umask", -1)
        if umask_arg is not None and umask_arg != -1:
            return None
        env = popen_bound.arguments.get("env")
        if env is not None:
            if not isinstance(env, Mapping):
                return None
            effective_env: Mapping[Any, Any] = env
        else:
            effective_env = os.environ
        for raw_key, raw_val in effective_env.items():
            key = os.fsdecode(raw_key)
            if key in _GIT_ENV_STRIP:
                return None
            if key in _NONEMPTY_ENV_UNSAFE and os.fsdecode(raw_val) != "":
                return None
        executable = popen_bound.arguments.get("executable")
        cwd = popen_bound.arguments.get("cwd")
        parsed = _parse_git_init_target(executable, args, cwd)
        if parsed is None:
            return None
        target_resolved, effective_cwd, has_positional_target, git_cmd = parsed
        config = _ACTIVE_CONFIG_STACK[-1]
        created = config.stash.get(_CREATED_GIT_REPOS_KEY, None)
        if created is None or target_resolved in created:
            return None
        factory = getattr(config, "_tmp_path_factory", None)
        basetemp = getattr(factory, "_basetemp", None)
        if basetemp is None:
            return None
        basetemp_resolved = Path(basetemp).resolve(strict=False)
        if basetemp_resolved not in target_resolved.parents:
            return None
        uid = os.getuid()
        if not _ancestors_owned_non_symlinks(
            target_resolved, basetemp_resolved, uid, require_exist=not has_positional_target
        ):
            return None
        if not _effective_git_config_is_safe(git_cmd, effective_cwd, effective_env):
            return None
        if target_resolved != effective_cwd:
            if os.path.lexists(target_resolved):
                pre_st = target_resolved.lstat()
                if stat.S_ISLNK(pre_st.st_mode) or not stat.S_ISDIR(pre_st.st_mode) or pre_st.st_uid != uid:
                    return None
                if not _effective_git_config_is_safe(git_cmd, target_resolved, effective_env):
                    return None
            elif _has_relative_config_env(effective_env):
                # Do not pre-create target_resolved when config env paths are relative:
                # Git resolves relative config paths against cwd when target is absent
                # and against target after chdir when target already exists.
                return None
        git_dir = target_resolved / ".git"
        if os.path.lexists(git_dir):
            return None

        if os.path.lexists(target_resolved):
            pre_st = target_resolved.lstat()
            if stat.S_ISLNK(pre_st.st_mode) or not stat.S_ISDIR(pre_st.st_mode) or pre_st.st_uid != uid:
                return None
        else:
            if not has_positional_target:
                return None
            missing: list[Path] = []
            node = target_resolved
            while not os.path.lexists(node):
                if node == basetemp_resolved or node.parent == node:
                    return None
                missing.append(node)
                node = node.parent
            anc_st = node.lstat()
            if stat.S_ISLNK(anc_st.st_mode) or not stat.S_ISDIR(anc_st.st_mode) or anc_st.st_uid != uid:
                return None
            for part in reversed(missing):
                os.mkdir(part)
                created_dirs.append(part)

        os.mkdir(git_dir)
        git_dir_created = git_dir
        checkout_st = target_resolved.lstat()
        git_st = git_dir.lstat()
        if (
            stat.S_ISLNK(checkout_st.st_mode)
            or not stat.S_ISDIR(checkout_st.st_mode)
            or checkout_st.st_uid != uid
            or stat.S_ISLNK(git_st.st_mode)
            or not stat.S_ISDIR(git_st.st_mode)
            or git_st.st_uid != uid
        ):
            _cleanup_precreated_git_dirs(git_dir_created, created_dirs)
            return None
        expected_checkout_id = (checkout_st.st_dev, checkout_st.st_ino)
        expected_git_dir_id = (git_st.st_dev, git_st.st_ino)
        init_start_ns = min(git_st.st_ctime_ns, git_st.st_mtime_ns)
        return (
            config,
            basetemp_resolved,
            target_resolved,
            expected_checkout_id,
            expected_git_dir_id,
            init_start_ns,
            uid,
            created_dirs,
        )
    except Exception:
        if git_dir_created is not None:
            _cleanup_precreated_git_dirs(git_dir_created, created_dirs)
        else:
            for directory in reversed(created_dirs):
                try:
                    os.rmdir(directory)
                except OSError:
                    pass
        return None


def _finalize_git_init_watch(watch: tuple[Any, ...] | None, returncode: int | None) -> None:
    if watch is None:
        return
    (
        config,
        basetemp_resolved,
        target_resolved,
        expected_checkout_id,
        expected_git_dir_id,
        init_start_ns,
        uid,
        created_dirs,
    ) = watch
    git_dir = target_resolved / ".git"
    if returncode != 0:
        _cleanup_precreated_git_dirs(git_dir, created_dirs)
        return
    try:
        if not _ancestors_owned_non_symlinks(git_dir, basetemp_resolved, uid, require_exist=True):
            return
        if os.path.lexists(git_dir / "commondir"):
            return
        checkout_st = target_resolved.lstat()
        git_st = git_dir.lstat()
        if (
            stat.S_ISLNK(checkout_st.st_mode)
            or not stat.S_ISDIR(checkout_st.st_mode)
            or checkout_st.st_uid != uid
            or stat.S_ISLNK(git_st.st_mode)
            or not stat.S_ISDIR(git_st.st_mode)
            or git_st.st_uid != uid
        ):
            return
        if (checkout_st.st_dev, checkout_st.st_ino) != expected_checkout_id:
            return
        if (git_st.st_dev, git_st.st_ino) != expected_git_dir_id:
            return
        if not _git_dir_created_after(git_dir, init_start_ns, uid):
            return
        env = _clean_git_env(target_resolved.parent)
        head_res = _ORIG_RUN(
            ["git", "--no-optional-locks", "-C", str(target_resolved), "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True, check=False, timeout=30, env=env,
        )
        refs_res = _ORIG_RUN(
            ["git", "--no-optional-locks", "-C", str(target_resolved), "for-each-ref"],
            capture_output=True, check=False, timeout=30, env=env,
        )
        objs_res = _ORIG_RUN(
            ["git", "--no-optional-locks", "-C", str(target_resolved), "cat-file", "--batch-all-objects", "--batch-check"],
            capture_output=True, check=False, timeout=30, env=env,
        )
        if (
            head_res.returncode != 1
            or refs_res.returncode != 0
            or refs_res.stdout.strip()
            or objs_res.returncode != 0
            or objs_res.stdout.strip()
        ):
            return
        created = config.stash.get(_CREATED_GIT_REPOS_KEY, None)
        if created is None or target_resolved in created:
            return
        init_recorded_ns = max(time.time_ns(), git_st.st_ctime_ns, git_st.st_mtime_ns)
        created[target_resolved] = {
            "checkout_dev": checkout_st.st_dev,
            "checkout_ino": checkout_st.st_ino,
            "git_dir_dev": git_st.st_dev,
            "git_dir_ino": git_st.st_ino,
            "init_recorded_ns": init_recorded_ns,
        }
    except Exception:
        return


def _wrapped_run(*pargs: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    watch = _prepare_git_init_watch(_RUN_SIG, pargs, kwargs)
    try:
        result = _ORIG_RUN(*pargs, **kwargs)
    except BaseException:
        _finalize_git_init_watch(watch, None)
        raise
    _finalize_git_init_watch(watch, result.returncode)
    return result


def _wrapped_call(*pargs: Any, **kwargs: Any) -> int:
    watch = _prepare_git_init_watch(_CALL_SIG, pargs, kwargs)
    try:
        rc = _ORIG_CALL(*pargs, **kwargs)
    except BaseException:
        _finalize_git_init_watch(watch, None)
        raise
    _finalize_git_init_watch(watch, rc)
    return rc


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


def _git_dir_digest(git_dir: Path, uid: int) -> str | None:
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
    gd_digest = _git_dir_digest(git_dir, uid)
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


def _scan_case_dir_for_repo_proofs(
    case_dir: Path,
    basetemp: Path,
    uid: int,
    *,
    case_start_ns: int,
    created_repos: dict[Path, dict[str, int]],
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
                        init_rec = created_repos.get(checkout.resolve(strict=False))
                        if init_rec is None:
                            continue
                        if not _git_dir_created_after(child_path, case_start_ns, uid):
                            continue
                        proof = _compute_repo_proof(checkout, child_path, uid)
                        if proof is not None:
                            if (
                                proof["checkout_dev"] != init_rec["checkout_dev"]
                                or proof["checkout_ino"] != init_rec["checkout_ino"]
                                or proof["git_dir_dev"] != init_rec["git_dir_dev"]
                                or proof["git_dir_ino"] != init_rec["git_dir_ino"]
                            ):
                                continue
                            proof["case_created_ns"] = case_start_ns
                            proof["init_checkout_dev"] = init_rec["checkout_dev"]
                            proof["init_checkout_ino"] = init_rec["checkout_ino"]
                            proof["init_git_dir_dev"] = init_rec["git_dir_dev"]
                            proof["init_git_dir_ino"] = init_rec["git_dir_ino"]
                            proof["init_recorded_ns"] = max(case_start_ns, init_rec["init_recorded_ns"])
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
    recorded_at_ns = max(
        time.time_ns(),
        max((int(p["init_recorded_ns"]) for p in attested_repos.values()), default=0),
    )
    manifest = {
        "version": PROVENANCE_VERSION,
        "uid": uid,
        "basetemp_dev": basetemp_st.st_dev,
        "basetemp_ino": basetemp_st.st_ino,
        "recorded_at_ns": recorded_at_ns,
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
    global _SUBPROCESS_HOOK_INSTALLED
    config.stash[_ATTESTED_REPOS_KEY] = {}
    config.stash[_SEALED_CASE_DIRS_KEY] = set()
    config.stash[_CASE_START_NS_KEY] = {}
    config.stash[_CREATED_GIT_REPOS_KEY] = {}
    if not _SUBPROCESS_HOOK_INSTALLED:
        subprocess.run = _wrapped_run  # type: ignore[assignment]
        subprocess.call = _wrapped_call  # type: ignore[assignment]
        _SUBPROCESS_HOOK_INSTALLED = True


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
