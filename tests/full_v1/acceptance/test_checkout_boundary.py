"""FV1-ACCEPT-DEV-6 的合成收據，僅驗證離線解析與認列。"""
import json
import subprocess
import sys

import pytest

from test_ci_receipt_import import (
    CANDIDATE, MERGE, audit, evidence, issues, log_text, rows_for, write_log,
)


def check_receipt(tmp_path, text, expected_count):
    write_log(tmp_path, text)
    rows = rows_for(CANDIDATE)
    report = audit(tmp_path, rows)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(rows), encoding="utf-8")
    result = subprocess.run([sys.executable, evidence.__file__, CANDIDATE, manifest],
                            capture_output=True, text=True)
    # 只有兩案，整份矩陣必然未完成。逐案核對 CLI 與 audit 的判定。
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout) == report
    if expected_count:
        assert report["counts"]["passed"] == 2
        assert [r["checkout_count"] for r in report["raw_receipts"]] == [expected_count]
    else:
        assert report["counts"]["passed"] == 0
        assert report["raw_receipts"] == []
        for row in rows[:2]:
            assert issues(report)[row["id"]] == ["ambiguous_checkout_sha"]


@pytest.mark.parametrize("header,count", [
    ("actions/checkout@ v4", 0),
    ("actions/checkout @v4", 0),
    ("actions/checkout@v4 extra", 0),
    ("actions/checkout@v4", 0),
    ("actions/checkout-helper@v4", 1),
    ("actions/checkout/subaction@v4", 1),
])
def test_second_header(tmp_path, header, count):
    text = log_text(CANDIDATE, checkouts=[CANDIDATE, MERGE])
    before, _, after = text.rpartition("actions/checkout@v4")
    check_receipt(tmp_path, before + header + after, count)


@pytest.mark.parametrize("token", ["%H", CANDIDATE])
@pytest.mark.parametrize("quotes,count", [("'{0}", 0), ("{0}'", 0), ("{0}", 2), ("'{0}'", 2)])
def test_second_checkout_quotes(tmp_path, token, quotes, count):
    text = log_text(CANDIDATE, checkouts=[CANDIDATE, CANDIDATE])
    before, _, after = text.rpartition(f"'{token}'")
    check_receipt(tmp_path, before + quotes.format(token) + after, count)


def test_unpaired_command_before_valid_command(tmp_path):
    command = "[command]/usr/bin/git log -1 --format="
    text = log_text(CANDIDATE).replace(command, f"{command}'%H\n'{CANDIDATE}'\n{command}")
    check_receipt(tmp_path, text, 0)
