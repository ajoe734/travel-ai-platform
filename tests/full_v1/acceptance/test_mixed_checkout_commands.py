"""FV1-ACCEPT-DEV-10：同一檢出步驟的每次 git log 都須能核實。"""
import pytest

from test_checkout_boundary import check_receipt
from test_ci_receipt_import import CANDIDATE, MERGE, log_text


def check_mixed(tmp_path, extra, first, count):
    lines = log_text(CANDIDATE).splitlines(keepends=True)
    # 在既有命令前或其 SHA 後插入，保留同一個 checkout 群組。
    lines.insert(2 if first else 4, extra + "\n")
    text = "".join(lines)
    check_receipt(tmp_path, text, count)
    assert (tmp_path / "job.log").read_bytes() == text.encode("utf-8")


@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("output", [MERGE, None, CANDIDATE])
def test_unverified_command(tmp_path, first, output):
    command = "[command]/usr/bin/git log -1 --format %H"
    check_mixed(tmp_path, command if output is None else f"{command}\n{output}", first, 0)


@pytest.mark.parametrize("command,count", [
    ("[command]git log", 0),
    ("[command]/usr/bin/git log --oneline", 0),
    ("[command]git log -1 --format=%H", 2),
    ("[command]/usr/bin/echo git log -1 --format %H", 1),
    ("[command]git log-helper", 1),
    ("##[group]Run diagnostics\n[command]/usr/bin/git log -1 --format %H", 1),
])
def test_command_boundaries(tmp_path, command, count):
    output = CANDIDATE if count == 2 else MERGE
    check_mixed(tmp_path, f"{command}\n{output}", False, count)
