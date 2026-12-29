"""工作台四套 Node 測試的唯一執行與 TAP 解析。

每套以獨立 Node 程序直接執行測試檔，不用 `node --test`。後者另開子程序回報，沙箱擋下 socket 查詢時
回報會遺失，只剩一筆以檔名為名的通過，退出碼仍是 0。`--test-isolation=none` 也能避開，但 Node 22 不認得。

這四套都是單層案例，輸出必須逐行符合單層 TAP。多一行、少一行或互相矛盾都拒收，不推測。
"""
import os
from pathlib import Path
import re
import subprocess
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
# 各套應有的案例數。增刪案例時一併更新，少收集才不會被當成通過。
CASES = {"interaction": 55, "thread_timeline": 31, "thread_workbench_dom": 89, "workbench_decisions": 200}
STATS = ("tests", "suites", "pass", "fail", "cancelled", "skipped", "todo")


class Run(NamedTuple):
    returncode: int
    counts: dict
    names: list
    failures: dict  # 案例名稱 -> (錯誤代碼, 錯誤類別)


def suite_path(suite):
    return f"tests/full_v1_interaction/{suite}.test.mjs"


def run_node(path, cwd):
    # 外層的這兩個變數會改掉輸出格式、篩掉案例，或讓 Node 不執行測試卻回傳 0。
    env = {key: value for key, value in os.environ.items() if key not in ("NODE_OPTIONS", "NODE_TEST_CONTEXT")}
    return subprocess.run(["node", "--test-reporter=tap", path], cwd=cwd, env=env,
                          capture_output=True, encoding="utf-8", timeout=120)


def run_suite(suite, root=ROOT):
    return parse(run_node(suite_path(suite), root), CASES[suite])


def parse(result, expected):
    """回傳 Run。案例可以失敗，但輸出必須完整且與退出碼一致，否則 AssertionError。"""
    lines = result.stdout.split("\n")
    at = 0

    def check(condition, message):
        if not condition:
            nearby = "\n".join(lines[max(at - 10, 0):at + 3])
            raise AssertionError(f"TAP 第 {at} 行：{message}\n退出碼 {result.returncode}\n{nearby}\n{result.stderr}")

    def take(pattern, what):
        nonlocal at
        line = lines[at] if at < len(lines) else ""
        at += 1
        match = re.fullmatch(pattern, line)
        check(match, f"預期{what}，收到 {line!r}")
        return match

    take("TAP version 13", "版本")
    names, failures = [], {}
    while at < len(lines) and lines[at].startswith("# Subtest: "):
        title = take("# Subtest: (.+)", "案例名稱")[1]
        failed, number, reported = take(r"(not )?ok (\d+) - (.+)", "案例結果").groups()
        check(not re.search(r" # (SKIP|TODO)\b", reported), "略過或待辦")
        check(reported == title, "結果與案例名稱不同")
        name = re.sub(r"\\([\\#])", r"\1", title)
        check(not name.endswith(".mjs"), "這是檔案摘要，不是案例")
        check(int(number) == len(names) + 1, "案例編號不連續")
        check(name not in names, "案例名稱重複")
        names.append(name)

        take("  ---", "診斷開頭")
        fields = {}
        while at < len(lines) and lines[at] != "  ...":
            # 縮排四格以上是多行內容，可能含有看似 TAP 的文字，不解讀。
            key, value = take(r"  (?:(\w+):(?: (.+))?|  .*)", "診斷內容").groups()
            if key:
                check(key not in fields, "診斷欄位重複")
                fields[key] = (value or "").strip("'")
        take(r"  \.\.\.", "診斷結尾")
        check(fields.get("type") == "test", "不是單一案例")
        if failed:
            check(fields.get("failureType") == "testCodeFailure", "不是案例本身失敗")
            check(re.fullmatch(r"\w+", fields.get("code", "")), "失敗沒有錯誤代碼")
            failures[name] = fields["code"], fields.get("name")
        else:
            check(set(fields) == {"duration_ms", "type"}, "通過的案例帶有失敗診斷")

    plan = int(take(r"1\.\.(\d+)", "計畫數")[1])
    counts = {key: int(take(rf"# {key} (\d+)", f"統計 {key}")[1]) for key in STATS}
    take(r"# duration_ms [\d.]+", "統計 duration_ms")
    take("", "結尾換行")
    check(at == len(lines), "統計之後還有輸出")
    check(counts == {"tests": len(names), "suites": 0, "pass": len(names) - len(failures),
                     "fail": len(failures), "cancelled": 0, "skipped": 0, "todo": 0}, "統計與逐案結果不符")
    check(plan == len(names) == expected, f"應有 {expected} 案，計畫 {plan}，收到 {len(names)}")
    check(result.returncode == (1 if failures else 0), "退出碼與逐案結果不符")
    return Run(result.returncode, counts, names, failures)
