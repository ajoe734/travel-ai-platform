# DEV-FIX-9ED733FCA047F00E unblock diagnosis

Date: 2026-12-28

## Result

The dependency-ready parent remains blocked by a real hosted CI failure, not by
the cancelled-run reconciliation defect that its candidate repairs.

- Parent candidate: `eb121ea7cbfb4e90e7144ba6c989f677e37300cf`
- Parent PR: [#586](https://github.com/ajoe734/travel-ai-platform/pull/586)
- Hosted run: [52171938542](https://github.com/ajoe734/travel-ai-platform/actions/runs/52171938542)
- Failed check: `Repository validation / validate`
- Failed command in the check: `python3 -m pytest tests --ignore=tests/db -v`

The check reports three failures, all in the fast-test selector's new
repository-wide assertion:

1. `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository[services/billing/export.py-...]`
2. `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository[tools/development-orchestrator/common.py-...]`
3. `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository[AGENTS.md-...]`

Each is an assertion that the selection must *exclude*
`tests/voice_evidence_test.py`. The assertion is false for the current
repository graph.

## Scope attribution

`git diff --name-only 7c4303f9..eb121ea7` shows that the parent candidate only
changes:

- `tools/development-orchestrator/github_bus.py`
- `tools/development-orchestrator/test_github_bus.py`

It does not change `scripts/ci_select_tests.py` or
`tests/ci/test_ci_select_tests.py`. Those selector files entered the parent
base in `7c4303f9` (`CI-FAST-THEN-FULL-20261227-DEV`, PR #546). Therefore this
task must not patch the selector or rewrite parent candidate history merely to
make #586 green.

## Verification evidence

| Finding / acceptance | Evidence and result | Command / source |
| --- | --- | --- |
| Determine why parent is blocked | #586 is open, approved for `eb121ea7`, but its required `validate` job is `FAILURE`; DB jobs are successful. | `gh pr view 586 --json ...`; hosted run 52171938542 |
| Classify failure | Hosted log records the three selector assertion failures above; 8,620 other tests passed. | `gh run view 52171938542 --log-failed` |
| Exclude parent diff as cause | Parent diff excludes both selector files. | `git diff --name-only 7c4303f9..eb121ea7` |
| Current-base reproduction | `python3 -m pytest tests/ci/test_ci_select_tests.py -q` at `7c4303f9` failed. Its cache records the same three cases as hosted CI plus two broader collection-coverage assertions. This confirms the problem is present in the parent base; the additional local assertions are not claimed as hosted failures. | Local, no service/browser/DB started; `.pytest_cache/v/cache/lastfailed` |
| Exact selector cause | All three changed paths select `tests/voice_evidence_test.py` because `services/application/__main__.py:197` is conservatively marked “source location too complex to trace”, so the selector includes it every time. | Static probe, exit 0; `/tmp/dev-fix-9ed-selector-probe.log` (ephemeral local evidence) |

## Concrete next step for the parent

The parent must stay blocked; it cannot be merged or used to repair the
original task until required hosted CI is green. Assign the selector regression
to the owner of `CI-FAST-THEN-FULL-20261227-DEV` / PR #546 (or create a
dedicated `scripts/ci_select_tests.py` repair task). That repair must first
prove whether `tests/voice_evidence_test.py` is genuinely reachable from each
of the three changed paths, then either correct the selector graph or correct
the three over-strict exclusions with regression coverage. After its merge,
re-run or update the parent candidate through a fresh review/CI lifecycle;
do not manually override the #586 failure.

## Limits

This helper task changes only this diagnosis artifact. It does not alter the
parent branch, hosted CI, the active release, or task-board state files.
