"""Workflow contract: PR updates are fast; only ci-full starts the full jobs."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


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


def test_pr_update_cancellation_claims_the_same_full_group_without_cancelling_fast() -> None:
    """A synchronize fence shares the full group, while the workflow itself remains fast."""
    workflow = read(".github/workflows/repository-validation.yml")

    # This is deliberately a group-relationship assertion, rather than merely proving
    # that two labels exist: the job group must resolve to the workflow full group.
    full_group = "format('full-{0}', github.event.pull_request.number)"
    cancel_group = "group: ${{ github.workflow }}-full-${{ github.event.pull_request.number }}"
    assert full_group in workflow
    assert cancel_group in workflow
    assert "cancel-stale-full:\n    if: github.event_name == 'pull_request' && github.event.action == 'synchronize'" in workflow
    assert "cancel-in-progress: true" in workflow
    assert "format('fast-{0}', github.event.pull_request.number)" in workflow
    assert workflow.index("cancel-stale-full:") < workflow.index("  validate:")


def test_workbench_browser_cancels_stale_full_on_update_but_only_runs_browsers_for_pr_full() -> None:
    workflow = read(".github/workflows/workbench-browser.yml")

    assert "types: [synchronize, labeled]" in workflow
    assert "'pr-full'" in workflow
    assert "cancel-stale-full:\n    if: github.event_name == 'pull_request' && github.event.action == 'synchronize'" in workflow
    assert "group: ${{ github.workflow }}-full-${{ github.event.pull_request.number }}" in workflow
    assert "cancel-in-progress: true" in workflow
    assert "workbench-browser:\n    if: &full" in workflow
    assert "workbench-api-browser:\n    if: *full" in workflow
    assert "branches: [dev, main]" in workflow
    assert "clients/full_v1/**" in workflow
    assert "tests/full_v1_browser/**" in workflow
