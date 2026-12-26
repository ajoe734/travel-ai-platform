"""原卡固定版與現行版的工作台對照。兩版各放入隔離副本，套用同一份現行 Node 測試。

固定版的失敗是保留的反例，不是待修的測試。這裡使用 Node 的最小 DOM 替身，不是瀏覽器或實機。
"""
from collections import Counter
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
ASSERTION = ("ERR_ASSERTION", "AssertionError")
# 固定版的 35 項失敗。兩項 TypeError 是固定版沒有該函式，不是業務斷言，不當作反例。
FIXED_FAILURES = {"thread_workbench_dom": {ASSERTION: 23, ("ERR_TEST_FAILURE", "TypeError"): 1},
                  "thread_timeline": {ASSERTION: 10, ("ERR_TEST_FAILURE", "TypeError"): 1}}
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


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    """兩版各自實跑。測試檔取自同一個 HEAD，只有受測的用戶端不同。"""
    # 資料庫對照會把本檔單獨放進沒有 node_tap 的固定版副本載入，所以不在檔案開頭匯入。
    from tests.full_v1_interaction.node_tap import run_suite, suite_path

    found = {}
    for revision in (FIXED, "HEAD"):
        copy = tmp_path_factory.mktemp("candidate")
        sha = unpack(revision, copy)
        client = [str(p.relative_to(copy)) for p in sorted((copy / CLIENT).iterdir())]
        assert_files_match(sha, copy, client)
        for suite in SUITES:
            (copy / suite_path(suite)).write_bytes(git("show", f"HEAD:{suite_path(suite)}"))
        assert_files_match("HEAD", copy, [suite_path(suite) for suite in SUITES])
        found[revision] = sha, {suite: run_suite(suite, copy) for suite in SUITES}
    return found


@pytest.mark.parametrize("revision", [FIXED, "HEAD"], ids=["fixed", "current"])
def test_workbench_counterexamples(revision, runs, capsys):
    sha, suites = runs[revision]
    node = subprocess.run(["node", "--version"], check=True, capture_output=True, text=True).stdout.strip()
    with capsys.disabled():
        for suite, run in suites.items():
            print(f"\n受測 {sha} {suite}：Node {node}，退出碼 {run.returncode}，{run.counts}")
            for name, reason in run.failures.items():
                print(f"  失敗 {reason} {name}")

    failures = {name: reason for run in suites.values() for name, reason in run.failures.items()}
    names = [name for run in suites.values() for name in run.names]
    for case in COUNTEREXAMPLES:
        assert sum(name.startswith(case) for name in names) == 1, case
    if revision == FIXED:
        assert {suite: Counter(run.failures.values()) for suite, run in suites.items()} == FIXED_FAILURES
        for case in COUNTEREXAMPLES:
            assert [reason for name, reason in failures.items() if name.startswith(case)] == [ASSERTION], case
    else:
        assert failures == {}


def test_both_revisions_ran_the_same_cases(runs):
    for suite in SUITES:
        assert runs[FIXED][1][suite].names == runs["HEAD"][1][suite].names


def test_historical_chromium_baseline_used_the_fixed_pages(tmp_path):
    """DEV-52 的 Chromium 基準（4 通過、15 失敗）所記頁面雜湊等於固定版。這是同檔比對，不是固定版直接實跑。"""
    recorded = (ROOT / "docs/verification/workbench-browser/README.md").read_text(encoding="utf-8")
    # 其他章節也有同名表格列，只讀 DEV-52 那一節的基準欄。
    recorded = recorded.split("\n## Chromium 的歷史紀錄（DEV-52）\n")[1].split("\n## ")[0]
    unpack(FIXED, tmp_path)
    for page in ("thread-workbench.html", "thread-workbench.mjs"):
        baseline = re.search(rf"^\| `{re.escape(page)}` SHA-256 \| `([0-9a-f]{{64}})` \|", recorded, re.M)[1]
        assert hashlib.sha256((tmp_path / CLIENT / page).read_bytes()).hexdigest() == baseline
