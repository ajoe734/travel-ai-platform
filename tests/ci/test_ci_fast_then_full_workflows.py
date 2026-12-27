"""Workflow contract: PR updates are fast; only ci-full starts the full jobs."""
import json
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def stale_full_ids_from_workflow(workflow: str, workflow_path: str) -> list[str]:
    """Execute the jq program embedded in the cancel-only workflow job."""
    match = re.search(
        r'jq -r --arg workflow_path "\$WORKFLOW_PATH" --arg head "\$CURRENT_HEAD_SHA" '
        r'--argjson pr "\$PR_NUMBER" \'\n(.*?)\' >> "\$stale_runs"',
        workflow,
        re.DOTALL,
    )
    assert match, "cancel-stale-full jq program must remain executable by this test"
    api_response = {
        "workflow_runs": [
            # GitHub's real API shape when workflow `run-name` is set: both
            # names are the display title rather than workflow `name:`.
            {"id": 101, "name": "pr-full old-head", "display_title": "pr-full old-head", "path": workflow_path, "pull_requests": [{"number": 577}], "head_sha": "old-head"},
            {"id": 102, "name": "pr-full current-head", "display_title": "pr-full current-head", "path": workflow_path, "pull_requests": [{"number": 577}], "head_sha": "current-head"},
            {"id": 103, "name": "pr-fast old-head", "display_title": "pr-fast old-head", "path": workflow_path, "pull_requests": [{"number": 577}], "head_sha": "old-head"},
            {"id": 104, "name": "pr-label-only old-head", "display_title": "pr-label-only old-head", "path": workflow_path, "pull_requests": [{"number": 577}], "head_sha": "old-head"},
            {"id": 105, "name": "pr-full old-head", "display_title": "pr-full old-head", "path": ".github/workflows/other.yml", "pull_requests": [{"number": 577}], "head_sha": "old-head"},
            {"id": 106, "name": "pr-full old-head", "display_title": "pr-full old-head", "path": workflow_path, "pull_requests": [{"number": 42}], "head_sha": "old-head"},
            {"id": 107, "name": "pr-full old-head", "display_title": "Push old-head", "path": workflow_path, "pull_requests": [], "head_sha": "old-head"},
        ]
    }
    result = subprocess.run(
        ["jq", "-r", "--arg", "workflow_path", workflow_path, "--arg", "head", "current-head", "--argjson", "pr", "577", match.group(1)],
        input=json.dumps(api_response),
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.splitlines()


def test_labeled_full_rerun_never_cancels_the_same_head() -> None:
    """Regression for a007: a second ci-full label must preserve the first full run."""
    expected = (
        "cancel-in-progress: ${{ github.event_name == 'pull_request' && github.event.action != 'labeled' }}"
    )
    for relative_path in (
        ".github/workflows/repository-validation.yml",
        ".github/workflows/workbench-browser.yml",
    ):
        workflow = read(relative_path)
        assert expected in workflow
        # The head-SHA full group keeps stale heads separate. The labeled-event
        # condition above is what prevents a second label for this same group
        # from cancelling the existing full run.
        assert "format('full-{0}-{1}', github.event.pull_request.number, github.event.pull_request.head.sha)" in workflow


def test_repository_validation_keeps_fast_and_full_paths_distinct() -> None:
    workflow = read(".github/workflows/repository-validation.yml")

    assert "types: [opened, synchronize, reopened, labeled]" in workflow
    assert "'pr-fast'" in workflow
    assert "'pr-full'" in workflow
    assert "name: ${{ github.event_name == 'pull_request'" in workflow
    assert "'validate-fast'" in workflow
    assert "python3 scripts/ci_select_tests.py --base HEAD^1 --run -v" in workflow
    assert "if: &full github.event_name == 'push' || (github.event.action == 'labeled' && github.event.label.name == 'ci-full')" in workflow
    assert "db-migration-lifecycle:\n    if: *full" in workflow
    assert "db-repository-tests:\n    if: *full" in workflow
    assert "branches: [dev, main]" in workflow


def test_pr_update_cancels_only_an_older_full_head_without_a_shared_group() -> None:
    """The synchronize fence cannot race the same-head full run it is preserving."""
    workflow = read(".github/workflows/repository-validation.yml")

    full_group = "format('full-{0}-{1}', github.event.pull_request.number, github.event.pull_request.head.sha)"
    assert full_group in workflow
    assert "cancel-stale-full:\n    if: github.event_name == 'pull_request' && github.event.action == 'synchronize'" in workflow
    cancellation_job = workflow[workflow.index("  cancel-stale-full:") : workflow.index("\n  validate:")]
    assert "concurrency:" not in cancellation_job
    assert "actions: write" in workflow
    assert "Fork PR token is read-only; cannot cancel older full runs." in cancellation_job
    assert "WORKFLOW_PATH: .github/workflows/repository-validation.yml" in cancellation_job
    assert "select(.path == $workflow_path)" in cancellation_job
    assert "select(.pull_requests | any(.number == $pr))" in cancellation_job
    assert "select(.head_sha != $head)" in cancellation_job
    assert "-X POST" in cancellation_job
    assert "format('fast-{0}', github.event.pull_request.number)" in workflow
    assert "format('full-{0}', github.event.pull_request.number)" not in workflow
    assert stale_full_ids_from_workflow(workflow, ".github/workflows/repository-validation.yml") == ["101"]


def test_workbench_browser_cancels_stale_full_on_update_but_only_runs_browsers_for_pr_full() -> None:
    workflow = read(".github/workflows/workbench-browser.yml")

    assert "types: [synchronize, labeled]" in workflow
    assert "'pr-full'" in workflow
    assert "cancel-stale-full:\n    if: github.event_name == 'pull_request' && github.event.action == 'synchronize'" in workflow
    assert "format('full-{0}-{1}', github.event.pull_request.number, github.event.pull_request.head.sha)" in workflow
    cancellation_job = workflow[workflow.index("  cancel-stale-full:") : workflow.index("\n  workbench-browser:")]
    assert "concurrency:" not in cancellation_job
    assert "actions: write" in workflow
    assert "Fork PR token is read-only; cannot cancel older full runs." in cancellation_job
    assert "WORKFLOW_PATH: .github/workflows/workbench-browser.yml" in cancellation_job
    assert "select(.path == $workflow_path)" in cancellation_job
    assert "select(.pull_requests | any(.number == $pr))" in cancellation_job
    assert "select(.head_sha != $head)" in cancellation_job
    assert "-X POST" in cancellation_job
    assert "workbench-browser:\n    if: &full" in workflow
    assert "workbench-api-browser:\n    if: *full" in workflow
    assert "branches: [dev, main]" in workflow
    assert "clients/full_v1/**" in workflow
    assert "tests/full_v1_browser/**" in workflow
    assert stale_full_ids_from_workflow(workflow, ".github/workflows/workbench-browser.yml") == ["101"]
