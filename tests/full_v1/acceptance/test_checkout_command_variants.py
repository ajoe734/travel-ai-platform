"""FV1-ACCEPT-DEV-16：以合成日誌逐列比對正式 CLI 和 audit。"""
import hashlib

import pytest

from test_ci_receipt_import import CANDIDATE, MERGE, audit, rows_for
from test_mixed_checkout_commands import check_mixed


@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("output", [MERGE, None, CANDIDATE])
@pytest.mark.parametrize("prefix", ["git  log", "git -C . log", "git\tlog", "git log"])
def test_checkout_query(tmp_path, prefix, output, first):
    command = f"[command]/usr/bin/{prefix} -1 --format=%H"
    extra = command if output is None else f"{command}\n{output}"
    check_mixed(tmp_path, extra, first, 2 if output == CANDIDATE else 0)
    if output == CANDIDATE:
        raw, = audit(tmp_path, rows_for(CANDIDATE))["raw_receipts"]
        assert raw["raw_sha256"] == hashlib.sha256((tmp_path / "job.log").read_bytes()).hexdigest()


@pytest.mark.parametrize("args", [
    "-C other log", "-c color.ui=false log", "--no-pager log", "--git-dir=.git log",
    "-C . --no-pager log", "-C . log --oneline",
])
def test_unsupported_query(tmp_path, args):
    check_mixed(tmp_path, f"[command]git {args} -1 --format=%H\n{CANDIDATE}", False, 0)


@pytest.mark.parametrize("command", [
    "git -C . status -- log", "git -C . log-helper", "git config --get log",
    "git -c key=log status", "git -C . fetch origin log",
    "echo git -C . log", "git -C log status",
    "git  log", "git -C . log",
])
def test_command_scope(tmp_path, command):
    step = "##[group]Run diagnostics\n" if command in ("git  log", "git -C . log") else ""
    check_mixed(tmp_path, f"{step}[command]{command} -1 --format=%H\n{MERGE}", False, 1)
