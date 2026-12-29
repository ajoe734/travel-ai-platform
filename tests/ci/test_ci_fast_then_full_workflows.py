"""重播兩個流程的分流和取消條件。只替換 GitHub HTTP 邊界，執行原始 Bash 與 jq。"""
import json
import os
from pathlib import Path
import shlex
import subprocess
import textwrap

import pytest

from scripts import ci_select_tests as ci


ROOT = Path(__file__).resolve().parents[2]
VALIDATION = ".github/workflows/repository-validation.yml"
BROWSER = ".github/workflows/workbench-browser.yml"
HEAD = "a" * 40
OLD = "b" * 40


def workflow(path):
    return (ROOT / path).read_text(encoding="utf-8")


def cancellation_step():
    before_checkout = workflow(VALIDATION).split("      - name: Checkout")[0]
    assert "uses:" not in before_checkout
    return before_checkout.split("        id: cancel-stale-full\n")[1]


def test_repository_validation_keeps_fast_and_full_paths_distinct():
    validation = workflow(VALIDATION)
    browser = workflow(BROWSER)
    assert "types: [opened, synchronize, reopened, labeled]" in validation
    assert "paths:" not in validation.split("permissions:")[0]
    assert "types: [labeled]\n    paths: *paths" in browser
    assert "'pr-fast'" in validation and "'validate-fast'" in validation
    assert "git diff --check HEAD^1 HEAD" in validation
    assert "python3 -m py_compile --" in validation
    assert "db-migration-lifecycle:\n    if: *full" in validation
    assert "db-repository-tests:\n    if: *full" in validation
    assert "workbench-browser:\n    if: &full" in browser
    assert "workbench-api-browser:\n    if: *full" in browser
    for source in (validation, browser):
        assert "branches: [dev, main]" in source
        assert "if: &full github.event_name == 'push' || (github.event.action == 'labeled' && github.event.label.name == 'ci-full')" in source
        assert "github.event.label.name == 'ci-full' && 'pr-full' || 'pr-label-only'" in source
        assert "format('run-{0}', github.run_id)" in source


def test_inventory_gate_then_exactly_one_regression_path():
    validate = workflow(VALIDATION).split("  validate:\n")[1].split("\n  db-migration-lifecycle:")[0]
    gate = "python3 scripts/full_v1_inventory.py"
    fast = "python3 scripts/ci_select_tests.py --base HEAD^1 --parallel-selected --run -v"
    node = "node tests/workbench_frontend_test.cjs"
    commands = [line.strip().removeprefix("run: ") for line in validate.splitlines()
                if not line.lstrip().startswith("#")]
    assert [cmd for cmd in commands if cmd in (gate, fast, node, "make test")] == [gate, fast, node, "make test"]
    assert not any("tests/full_v1/inventory" in cmd or "-m pytest" in cmd for cmd in commands)
    assert f"      - name: Full V1 OSS inventory gate\n        run: {gate}\n" in validate
    assert validate.split("      - name: Select affected tests from the PR merge base\n")[1].strip() == (
        "if: github.event_name == 'pull_request' && github.event.action != 'labeled'\n"
        f"        run: |\n          {fast}\n          {node}\n"
        "      - name: Full unit regression\n"
        "        if: &full github.event_name == 'push' || (github.event.action == 'labeled' && github.event.label.name == 'ci-full')\n"
        "        run: make test")
    plan = subprocess.check_output(["make", "--no-print-directory", "--dry-run", "test"], cwd=ROOT, text=True)
    assert [shlex.split(line) for line in plan.splitlines()] == [
        ["python3", "-m", "pytest", *ci.FULL_ARGS, "-v", "-p", "scripts.ci_select_tests"],
        shlex.split(node),
    ]


def test_browser_paths_cover_api_fixture_and_locked_install():
    browser = workflow(BROWSER)
    push, pr = browser.split("  pull_request:\n", 1)
    paths = [line.removeprefix("      - ") for line in push.split("    paths: &paths\n")[1].splitlines()
             if line.startswith("      - ")]
    assert pr.startswith("    types: [labeled]\n    paths: *paths\n")
    # 整個目錄涵蓋新輔助模組，不再另外維護逐檔清單。
    for directory in ("tests/db/", "tests/full_v1/"):
        assert [path for path in paths if path.startswith(directory)] == [directory + "**"]
    assert {"scripts/full_v1_recovery.py", "scripts/ragflow_holdout.py"} <= set(paths)
    lock = "docs/architecture/oss-inventory/environment.lock"
    assert lock in paths

    api = browser.split("  workbench-api-browser:\n")[1]
    assert "working-directory: tests/full_v1_browser" in api
    step = api.split("      - name: Install database dependencies\n")[1].split("      - name:")[0]
    commands = [line.strip() for line in step.splitlines()]
    pip = '"$RUNNER_TEMP/venv/bin/pip"'
    install = commands.index(f"{pip} install -r ../../db/requirements.txt -c ../../{lock}")
    check = commands.index(f"{pip} check")
    assert install < check < commands.index('echo "PYTHON=$RUNNER_TEMP/venv/bin/python" >> "$GITHUB_ENV"')


def test_labeled_full_rerun_never_cancels_the_same_head():
    """a007 的第二次標籤不應取消同一 SHA 的執行。重跑不能取消正在執行的 fast。"""
    validation = workflow(VALIDATION)
    browser = workflow(BROWSER)
    for source in (validation, browser):
        assert "format('full-{0}-{1}', github.event.pull_request.number, github.event.pull_request.head.sha)" in source
    assert "cancel-in-progress: false" in browser
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' && github.event.action == 'synchronize' && github.run_attempt == 1 }}" in validation
    assert "github.event.action != 'labeled' &&\n        format('fast-{0}', github.event.pull_request.number)" in validation
    # Workbench 可能已不命中 paths，兩者由無路徑限制的同一個工作處理。
    assert "if: github.event_name == 'pull_request' && github.event.action == 'synchronize'" in cancellation_step()
    validate = validation.split("  validate:\n")[1].split("\n  db-migration-lifecycle:")[0]
    assert "actions: write" in validate and "actions: write" not in validation.replace(validate, "") + browser
    assert "GH_TOKEN" not in validate.split("      - name: Checkout")[1]
    assert "persist-credentials: false" in validate


def full(run_id, path=VALIDATION, sha=OLD, **overrides):
    # #577 的 REST 回應中 name 和 display_title 均被 run-name 覆寫。
    title = f"pr-full {sha}"
    return dict(id=run_id, name=title, display_title=title, path=path, event="pull_request",
                head_sha=sha, status="in_progress", pull_requests=[{"number": 577}]) | overrides


# 在獨立 shell 中攔下所有 gh 呼叫。其餘指令（分頁解析、去重、失敗處理）照原工作執行。
GH = r"""
gh() {
  echo "$*" >> "$RUNNER_TEMP/requests"
  case "$*" in
    "api --paginate --method GET repos/test/repo/actions/runs -f event=pull_request -f branch=feature -F per_page=100")
      cat "$RUNNER_TEMP/pages"
      ;;
    "api repos/test/repo/pulls/577 --jq .head.sha")
      echo "$LIVE_HEAD"
      ;;
    "api --silent --method POST repos/test/repo/actions/runs/"*/cancel)
      echo "${!#}" >> "$RUNNER_TEMP/posts"
      [[ -z "$AFTER_ERROR" ]]
      ;;
    "api repos/test/repo/actions/runs/"*" --jq .status")
      echo "$AFTER_ERROR"
      ;;
    *) echo "unexpected gh command $*" >&2; return 2 ;;
  esac
}
"""


def cancel(tmp_path, *pages, live_head=HEAD, fork=False, after_error=""):
    script = textwrap.dedent(cancellation_step().split("        run: |\n")[1])
    (tmp_path / "pages").write_text("\n".join(json.dumps({"workflow_runs": page}) for page in pages))
    output = tmp_path / "posts"
    output.write_text("")
    result = subprocess.run(
        ["bash", "-c", GH + script], text=True, capture_output=True,
        env={"PATH": os.environ["PATH"], "GITHUB_REPOSITORY": "test/repo", "PR_NUMBER": "577",
             "HEAD_REF": "feature", "HEAD_SHA": HEAD, "LIVE_HEAD": live_head, "IS_FORK": str(fork).lower(),
             "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "RUNNER_TEMP": str(tmp_path),
             "AFTER_ERROR": after_error},
    )
    return result, output.read_text().splitlines()


def test_pr_update_cancels_only_older_full_heads_across_both_workflows(tmp_path):
    result, posts = cancel(tmp_path, [
        full(101), full(102, sha=HEAD), full(103, BROWSER, sha=HEAD),
        full(104, path=".github/workflows/deploy.yml"), full(105, pull_requests=[{"number": 42}]),
        full(106, event="push"), full(107, status="completed"), full(108, pull_requests=[]),
        full(109, display_title="cutover 前的 PR"), full(110, display_title=f"pr-full {HEAD}"),
        full(111, display_title=f"pr-label-only {OLD}"), full(112, display_title=f"pr-fast {OLD}"),
    ], [full(101), full(201, BROWSER, status="queued")])
    assert result.returncode == 0, result.stderr
    assert posts == ["repos/test/repo/actions/runs/101/cancel", "repos/test/repo/actions/runs/201/cancel"]


@pytest.mark.parametrize("path", [VALIDATION, BROWSER])
def test_delayed_synchronize_cannot_cancel_newer_head(tmp_path, path):
    result, posts = cancel(tmp_path, [full(101, path)], live_head=OLD)
    assert result.returncode == 0 and not posts, result.stderr


def test_fork_never_writes_or_queries_actions(tmp_path):
    result, posts = cancel(tmp_path, [full(101)], fork=True)
    assert result.returncode == 0 and not posts, result.stderr
    assert not (tmp_path / "requests").exists()
    assert "read-only" in (tmp_path / "summary").read_text()


@pytest.mark.parametrize("status, expected", [("completed", 0), ("in_progress", 1)])
def test_cancellation_error_is_only_benign_if_the_run_finished(tmp_path, status, expected):
    result, posts = cancel(tmp_path, [full(101)], after_error=status)
    assert result.returncode == expected, result.stderr
    assert posts == ["repos/test/repo/actions/runs/101/cancel"]
