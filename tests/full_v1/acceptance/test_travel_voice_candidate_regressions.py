"""原卡固定版與現行版的工作台對照。兩版各放入隔離副本，套用同一份現行 Node 測試。

固定版的失敗是保留的反例，不是待修的測試。這裡使用 Node 的最小 DOM 替身，不是瀏覽器或實機。
"""
import hashlib
import io
from pathlib import Path
import re
import subprocess
import tarfile

import pytest

ROOT = Path(__file__).resolve().parents[3]
# 原卡 VOICE-E2E-TRAVEL-01 的固定驗收版，不得改成其他版本。
FIXED = "867d35bb051211f51088048266e9557c6a30ea83"
SUITES = ("thread_workbench_dom", "thread_timeline")
CLIENT = "clients/full_v1/"
# 固定版必須因業務斷言失敗、現行版必須通過的案例，以名稱開頭辨識。
COUNTEREXAMPLES = (
    "human_workflow：交還續辦 work.return-to-ai 送出中再按一次交還",
    "take-over 前租約已變動：409 顯示衝突且不登出",
    "轉接已生效但回應遺失：以原鍵查到 REQUESTED",
    "接手與交還成立後，同一按鈕留在原位但不能再送出",
    "其他人持有租約或租約到期時說明原因",
    "上一通已轉接而同一 Thread 還有另一通時",
    "可用操作依租約狀態、目前接手者、會話與寫入權限產生",
)


def git(*args):
    return subprocess.run(("git", "-C", ROOT, *args), check=True, capture_output=True).stdout


def unpack(revision, target):
    """把指定提交放入隔離副本，不動工作樹。回傳完整 SHA。"""
    try:
        git("cat-file", "-e", revision + "^{commit}")
    except subprocess.CalledProcessError:
        # actions/checkout 只取一個提交。只補取這個固定版本。
        git("fetch", "--no-tags", "--depth=1", "origin", revision)
    with tarfile.open(fileobj=io.BytesIO(git("archive", revision))) as archive:
        archive.extractall(target, filter="data")
    return git("rev-parse", revision + "^{commit}").decode().strip()


def assert_files_match(sha, copy, paths):
    """逐檔比對 Git blob，證明副本載入的就是該提交的內容。"""
    expected = {}
    for line in git("ls-tree", "-r", sha).decode().splitlines():
        kind, path = line.split("\t", 1)
        expected[path] = kind.split()[2]
    assert paths
    for path in paths:
        data = (copy / path).read_bytes()
        assert hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == expected[path], path


def run_suite(copy, suite):
    """回傳退出碼、各計數，以及失敗案例名稱與錯誤代碼。"""
    result = subprocess.run(["node", "--test", "--test-reporter=tap", f"tests/full_v1_interaction/{suite}.test.mjs"],
                            cwd=copy, capture_output=True, text=True, timeout=120)
    counts = {key: int(value) for key, value in re.findall(
        r"^# (tests|pass|fail|cancelled|skipped|todo) (\d+)$", result.stdout, re.M)}
    assert counts and counts["cancelled"] == counts["skipped"] == counts["todo"] == 0, result.stdout + result.stderr
    failures = {name.replace("\\#", "#"): re.search(r"^  code: '(\w+)'$", body, re.M)[1] for name, body in
                re.findall(r"^not ok \d+ - (.*?)\n  ---\n(.*?)^  \.\.\.$", result.stdout, re.M | re.S)}
    assert len(failures) == counts["fail"]
    names = [name for _, name in re.findall(r"^(not )?ok \d+ - (.*)$", result.stdout, re.M)]
    return result.returncode, counts, failures, names


@pytest.mark.parametrize("revision", [FIXED, "HEAD"], ids=["fixed", "current"])
def test_workbench_counterexamples(revision, tmp_path, capsys):
    sha = unpack(revision, tmp_path)
    client = [str(p.relative_to(tmp_path)) for p in sorted((tmp_path / CLIENT).iterdir())]
    assert_files_match(sha, tmp_path, client)
    for suite in SUITES:
        name = f"tests/full_v1_interaction/{suite}.test.mjs"
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    runs = {suite: run_suite(tmp_path, suite) for suite in SUITES}
    with capsys.disabled():
        for suite, (code, counts, failures, _) in runs.items():
            print(f"\n受測 {sha} {suite}：退出碼 {code}，{counts}")
            for name, reason in failures.items():
                print(f"  失敗 {reason} {name}")

    failures = {name: reason for run in runs.values() for name, reason in run[2].items()}
    names = [name for run in runs.values() for name in run[3]]
    for case in COUNTEREXAMPLES:
        assert sum(name.startswith(case) for name in names) == 1, case
    if revision == FIXED:
        assert all(run[0] == 1 and run[1]["pass"] for run in runs.values())
        for case in COUNTEREXAMPLES:
            assert [reason for name, reason in failures.items() if name.startswith(case)] == ["ERR_ASSERTION"], case
    else:
        assert failures == {} and all(run[0] == 0 for run in runs.values())


def test_historical_chromium_baseline_used_the_fixed_pages(tmp_path):
    """DEV-52 的 Chromium 基準（4 通過、15 失敗）所記頁面雜湊等於固定版。這是同檔比對，不是固定版直接實跑。"""
    recorded = (ROOT / "docs/verification/workbench-browser/README.md").read_text(encoding="utf-8")
    # 其他章節也有同名表格列，只讀 DEV-52 那一節的基準欄。
    recorded = recorded.split("\n## Chromium 的歷史紀錄（DEV-52）\n")[1].split("\n## ")[0]
    unpack(FIXED, tmp_path)
    for page in ("thread-workbench.html", "thread-workbench.mjs"):
        baseline = re.search(rf"^\| `{re.escape(page)}` SHA-256 \| `([0-9a-f]{{64}})` \|", recorded, re.M)[1]
        assert hashlib.sha256((tmp_path / CLIENT / page).read_bytes()).hexdigest() == baseline
