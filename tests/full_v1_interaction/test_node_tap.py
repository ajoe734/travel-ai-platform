"""node_tap 的拒收回歸。基準樣本與異常情境盡量由真的 Node 產生，其餘在真實輸出上改動一處。"""
import subprocess

import pytest

from tests.full_v1_interaction import node_tap
from tests.full_v1_interaction.node_tap import CASES, parse, run_node, run_suite, suite_path

HEAD = "import test from 'node:test'; import assert from 'node:assert';\n"
SAMPLE = HEAD + r"""
test('甲 # \\ 一', () => {});
test('乙', () => assert.deepEqual([1], [2]));
test('丙', () => { throw new TypeError("缺少函式\n  ...\nnot ok 9 - 假\n  code: 'ERR_ASSERTION'"); });
"""


def execute(tmp_path, source):
    (tmp_path / "x.test.mjs").write_text(source, encoding="utf-8")
    return run_node("x.test.mjs", tmp_path)


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    return execute(tmp_path_factory.mktemp("tap"), SAMPLE)


def test_failures_keep_their_own_reason(sample):
    run = parse(sample, 3)
    assert run.returncode == 1 and run.names == ["甲 # \\ 一", "乙", "丙"]
    # 丙的訊息含有假的 TAP 與 ERR_ASSERTION，不得改變它的分類。
    assert run.failures == {"乙": ("ERR_ASSERTION", "AssertionError"), "丙": ("ERR_TEST_FAILURE", "TypeError")}
    assert run.counts == {"tests": 3, "suites": 0, "pass": 1, "fail": 2, "cancelled": 0, "skipped": 0, "todo": 0}


@pytest.mark.parametrize("old, new, reason", [
    ("TAP version 13\n", "", "預期版本"),
    ("TAP version 13\n", "TAP version 13\nok 1 - 雜訊\n", "預期計畫數"),
    ("# Subtest: 乙\n", "", "預期計畫數"),
    ("ok 2 - 乙\n", "ok 2 - 別的\n", "結果與案例名稱不同"),
    ("ok 2 - 乙\n", "ok 3 - 乙\n", "案例編號不連續"),
    ("not ok 2 - 乙\n", "ok 2 - 乙\n", "通過的案例帶有失敗診斷"),
    ("ok 1 - 甲", "not ok 1 - 甲", "不是案例本身失敗"),
    ("乙", "丙", "案例名稱重複"),
    ("  type: 'test'\n", "  type: 'suite'\n", "不是單一案例"),
    ("  code: 'ERR_ASSERTION'\n", "", "失敗沒有錯誤代碼"),
    ("  code: 'ERR_ASSERTION'\n", "  code: 'ERR_ASSERTION'\n  code: 'ERR_X'\n", "診斷欄位重複"),
    ("testCodeFailure", "hookFailed", "不是案例本身失敗"),
    ("1..3\n", "", "預期計畫數"),
    ("1..3\n", "1..4\n", "計畫 4"),
    ("# tests 3\n", "# tests 4\n", "統計與逐案結果不符"),
    ("# pass 1\n", "# pass 2\n", "統計與逐案結果不符"),
    ("# fail 2\n", "# fail 1\n", "統計與逐案結果不符"),
    ("# suites 0\n", "# suites 1\n", "統計與逐案結果不符"),
    ("# cancelled 0\n", "# cancelled 1\n", "統計與逐案結果不符"),
    ("# skipped 0\n", "# skipped 1\n", "統計與逐案結果不符"),
    ("# todo 0\n", "# todo 1\n", "統計與逐案結果不符"),
    ("# todo 0\n", "", "預期統計 todo"),
    ("# pass 1\n", "# pass 1\n# pass 1\n", "預期統計 fail"),
])
def test_contradictory_output_is_rejected(sample, old, new, reason):
    assert old in sample.stdout
    changed = subprocess.CompletedProcess([], 1, sample.stdout.replace(old, new), "")
    with pytest.raises(AssertionError, match=reason):
        parse(changed, 3)


def test_every_truncation_is_rejected(sample):
    lines = sample.stdout.splitlines(keepends=True)
    cuts = ["".join(lines[:end]) for end in range(len(lines))] + [sample.stdout[:-1], sample.stdout + lines[-1]]
    for text in cuts:
        with pytest.raises(AssertionError, match="^TAP 第"):
            parse(subprocess.CompletedProcess([], 1, text, ""), 3)


@pytest.mark.parametrize("code", [0, 7, -9])
def test_exit_code_must_match_failures(sample, code):
    with pytest.raises(AssertionError, match="退出碼與逐案結果不符"):
        parse(subprocess.CompletedProcess([], code, sample.stdout, ""), 3)


@pytest.mark.parametrize("expected", [2, 4])
def test_missing_or_extra_cases_are_rejected(sample, expected):
    with pytest.raises(AssertionError, match=f"應有 {expected} 案，計畫 3，收到 3"):
        parse(sample, expected)


@pytest.mark.parametrize("source, reason", [
    ("test('甲', {skip: true}, () => {});", "略過或待辦"),
    ("test('甲', {skip: '原因'}, () => {});", "略過或待辦"),
    ("test('甲', {todo: true}, () => {});", "略過或待辦"),
    ("test('甲', {todo: true}, () => assert.fail());", "略過或待辦"),
    ("test('甲', {timeout: 5}, () => new Promise(done => setTimeout(done, 500)));", "不是案例本身失敗"),
    ("test('甲', async t => { await t.test('子', () => {}); });", "預期案例結果"),
    ("test('甲', () => {}); test('甲', () => {});", "案例名稱重複"),
    ("test('甲', () => {}); console.log('ok 2 - 乙');", "預期版本"),
    ("test('甲', () => { process.exit(0); });", "預期版本"),
    ("test('甲', () => { process.kill(process.pid, 'SIGKILL'); });", "預期版本"),
    ("test('甲', () => { setTimeout(() => { throw new Error('晚到'); }, 5); });", "預期統計 tests"),
    ("test('甲', () => {}); process.on('exit', () => { process.exitCode = 3; });", "退出碼與逐案結果不符"),
    ("test('甲', () => {}); throw new Error('載入失敗');", "TAP 第"),
    ("", "預期版本"),
])
def test_abnormal_node_runs_are_rejected(tmp_path, source, reason):
    with pytest.raises(AssertionError, match=reason):
        parse(execute(tmp_path, HEAD + source), 1)


def test_file_summary_is_rejected(tmp_path):
    """`node --test` 收不到逐案回報時，真的會輸出一筆以檔名為名的通過，且退出碼是 0。"""
    (tmp_path / "x.test.mjs").write_text("", encoding="utf-8")
    result = subprocess.run(["node", "--test", "--test-reporter=tap", "x.test.mjs"], cwd=tmp_path,
                            capture_output=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0 and "# pass 1\n" in result.stdout
    with pytest.raises(AssertionError, match="這是檔案摘要"):
        parse(result, 1)


@pytest.mark.parametrize("name, value", [
    ("NODE_TEST_CONTEXT", "child-v8"), ("NODE_OPTIONS", "--test-name-pattern=甲"),
    ("NODE_OPTIONS", "--test-reporter=spec"),
])
def test_outer_node_settings_do_not_change_collection(tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert parse(execute(tmp_path, SAMPLE), 3).names[1:] == ["乙", "丙"]


@pytest.mark.parametrize("suite", CASES)
def test_formal_entry_rejects_a_dropped_case(tmp_path, suite):
    """正式入口用的案例數有效：同一套少收集一案就拒收。"""
    target = tmp_path / suite_path(suite)
    target.parent.mkdir(parents=True)
    target.write_text(HEAD + f"for (let i = 1; i < {CASES[suite]}; i++) test(`案 ${{i}}`, () => {{}});", encoding="utf-8")
    with pytest.raises(AssertionError, match=f"應有 {CASES[suite]} 案，計畫 {CASES[suite] - 1}"):
        run_suite(suite, tmp_path)


def test_every_suite_file_has_an_entry():
    found = {path.name.removesuffix(".test.mjs") for path in (node_tap.ROOT / suite_path("x")).parent.glob("*.test.mjs")}
    assert found == set(CASES)
