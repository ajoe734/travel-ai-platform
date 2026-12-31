#!/usr/bin/env python3
from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import github_bus
from control_plane.usecases.task_board_commands import run_task_board_command
from github_command_parser import GitHubCommand
from orchestrator_test_support import DispatchEnvironmentIsolation


class BoundCandidatePRReadinessTests(unittest.TestCase):
    """Exercise real upsert/observation code; double only GitHub and log I/O."""

    REPO = "ajoe734/travel-ai-platform"
    CASES = (
        (
            "PAX-FARE-COPY-20261015", 2724,
            "a06e2010bbee0fda55f449250bb2159a8ab2b2de",
            "codex/pax-fare-copy-20261015-delivery-r2-20261016",
        ),
        (
            "TENANT-RULES-SLA-WEBHOOK-DURABLE-FLOW-20261015", 2708,
            "3f4a0218380d5384611fd950b342f7c4798a5c33",
            "codex/tenant-rules-sla-webhook-durable-flow-20261015-delivery-r4-20261015",
        ),
    )

    def setUp(self) -> None:
        self.config = {"github_bus": {"default_branch": "dev"}}
        self.calls = []
        self.failure = None
        self.gh = self.enterContext(mock.patch.object(github_bus, "run_gh", side_effect=self.github))
        self.enterContext(mock.patch.object(github_bus, "write_activity_log"))
        self.metadata = self.enterContext(mock.patch.object(github_bus, "sync_optional_pr_metadata"))
        self.board = self.enterContext(mock.patch.object(github_bus, "run_ai_status"))
        self.configure_case(self.CASES[0])

    def configure_case(self, case, cache="cold", draft=True) -> None:
        task_id, self.number, sha, branch = case
        self.task = {
            "id": task_id, "title": "Original candidate", "status": "integrating",
            "owner": "Codex", "reviewer": "Claude2", "mutates_canonical": True,
            "candidate_sha": sha, "candidate_branch": branch,
            "pr_url": f"https://github.com/{self.REPO}/pull/{self.number}",
        }
        self.bound = {
            "number": self.number, "url": self.task["pr_url"],
            "branch": branch, "head_sha": sha, "state": "bound",
        }
        self.observation = {
            "url": self.task["pr_url"], "state": "OPEN", "isDraft": draft,
            "headRefName": branch, "headRefOid": sha, "statusCheckRollup": [],
        }
        self.state = {"tasks": {}}
        entry = github_bus.task_bus_entry(self.state, task_id)
        if cache == "warm":
            entry["review_pr"] = copy.deepcopy(self.bound)
        elif cache == "stale":
            entry["review_pr"] = {
                "number": 1404, "url": f"https://github.com/{self.REPO}/pull/1404",
                "branch": "codex/older-candidate", "head_sha": "b" * 40, "state": "open",
            }
            entry["last_review_hash"] = "preserved stale metadata"
        self.calls.clear()

    def github(self, args):
        self.calls.append(args)
        if args == self.view_argv():
            if self.failure == "observe":
                raise github_bus.GitHubBusOffline("observation unavailable")
            return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(self.observation), "")
        if args == self.ready_argv():
            if self.failure == "ready":
                raise github_bus.GitHubBusError("ready failed")
            self.observation["isDraft"] = False
            return subprocess.CompletedProcess(["gh", *args], 0, "", "")
        self.fail(f"Unexpected GitHub create/edit/search/alternate call: {args}")

    def view_argv(self):
        return [
            "pr", "view", str(self.number), "--repo", self.REPO, "--json",
            "url,state,isDraft,isCrossRepository,baseRefName,headRefName,headRefOid,mergeStateStatus,reviewDecision,autoMergeRequest,mergeCommit,statusCheckRollup,changedFiles",
        ]

    def ready_argv(self):
        return ["pr", "ready", str(self.number), "--repo", self.REPO]

    def upsert(self):
        status = {"tasks": [self.task], "agents": [{"name": "Codex", "branch": "codex/stale"}]}
        original = copy.deepcopy(status)
        result = github_bus.upsert_review_pr(self.config, self.state, status, self.REPO, self.task)
        self.assertEqual(status, original)
        self.metadata.assert_not_called()
        self.board.assert_not_called()
        return result

    def test_sealed_real_four_cases_observe_and_ready_bound_candidate(self) -> None:
        # The two sealed identities, each with cold and actual identical bound cache.
        for case in self.CASES:
            for cache in ("cold", "warm"):
                with self.subTest(task=case[0], cache=cache):
                    self.configure_case(case, cache)
                    self.assertTrue(self.upsert())
                    self.assertEqual(self.calls, [self.view_argv(), self.ready_argv()])
                    self.assertEqual(self.state["tasks"][case[0]]["review_pr"], self.bound)
                    # A fresh observation on the next tick proves no redundant ready.
                    self.assertFalse(self.upsert())
                    self.assertEqual(self.calls, [self.view_argv(), self.ready_argv(), self.view_argv()])

    def test_already_ready_is_observed_without_mutation_even_with_identical_cache(self) -> None:
        for cache in ("cold", "warm"):
            with self.subTest(cache=cache):
                self.configure_case(self.CASES[0], cache, draft=False)
                self.assertEqual(self.upsert(), cache == "cold")
                self.assertFalse(self.upsert())
                self.assertEqual(self.calls, [self.view_argv(), self.view_argv()])
                self.assertEqual(self.state["tasks"][self.task["id"]]["review_pr"], self.bound)

    def test_bound_handoff_wins_over_stale_cached_pr(self) -> None:
        self.configure_case(self.CASES[0], "stale")
        self.assertTrue(self.upsert())
        self.assertEqual(self.calls, [self.view_argv(), self.ready_argv()])
        entry = self.state["tasks"][self.task["id"]]
        self.assertEqual(entry["review_pr"], self.bound)
        self.assertEqual(entry["last_review_hash"], "preserved stale metadata")

    def test_drift_closed_or_untrustworthy_observation_defers_and_preserves_cache(self) -> None:
        overrides = (
            {"headRefOid": "b" * 40}, {"headRefOid": ""},
            {"headRefName": "codex/other"}, {"headRefName": ""},
            {"state": "CLOSED"}, {"state": "MERGED"}, {"state": ""},
            {"isDraft": "true"}, {"isDraft": None}, {"isDraft": 1},
        )
        for cache in ("cold", "warm", "stale"):
            for override in overrides:
                with self.subTest(cache=cache, override=override):
                    self.configure_case(self.CASES[0], cache)
                    self.observation.update(override)
                    before = copy.deepcopy(self.state)
                    self.assertFalse(self.upsert())
                    self.assertEqual(self.calls, [self.view_argv()])
                    self.assertEqual(self.state, before)

    def test_missing_or_noncanonical_locked_candidate_never_falls_back_to_other_pr(self) -> None:
        overrides = (
            {"candidate_sha": None}, {"candidate_sha": ""},
            {"candidate_sha": "not_applicable"}, {"candidate_sha": "abc123"},
            {"candidate_sha": "z" * 40}, {"candidate_branch": None},
            {"candidate_branch": ""}, {"candidate_branch": "not_applicable"},
            {"mutates_canonical": False},
        )
        for cache in ("cold", "warm", "stale"):
            for override in overrides:
                with self.subTest(cache=cache, override=override):
                    self.configure_case(self.CASES[0], cache)
                    self.task.update(override)
                    before = copy.deepcopy(self.state)
                    self.assertFalse(self.upsert())
                    self.assertEqual(self.calls, [])
                    self.assertEqual(self.state, before)

    def test_observation_and_ready_failures_preserve_metadata_and_retry_normally(self) -> None:
        for cache in ("cold", "warm", "stale"):
            for failure in ("observe", "ready", "bad_payload"):
                with self.subTest(cache=cache, failure=failure):
                    self.configure_case(self.CASES[0], cache)
                    self.failure = failure
                    if failure == "bad_payload":
                        self.observation = []
                    before = copy.deepcopy(self.state)
                    original_task = copy.deepcopy(self.task)
                    with self.assertRaises(github_bus.GitHubBusError):
                        self.upsert()
                    expected = [self.view_argv()]
                    if failure == "ready":
                        expected.append(self.ready_argv())
                    self.assertEqual(self.calls, expected)
                    self.assertEqual(self.state, before)
                    self.assertEqual(self.task, original_task)
                    self.board.assert_not_called()
                    self.metadata.assert_not_called()
                    # Failure is not cached as success; ordinary next call retries.
                    self.failure = None
                    self.observation = {
                        "state": "OPEN", "isDraft": True,
                        "headRefOid": self.task["candidate_sha"],
                        "headRefName": self.task["candidate_branch"],
                    }
                    self.assertTrue(self.upsert())
                    self.assertEqual(self.calls, expected + [self.view_argv(), self.ready_argv()])


class CandidateCiRecoveryPollingTests(DispatchEnvironmentIsolation, unittest.TestCase):
    """Poll a real board: real handoff/start/reconcile transactions and log.

    Only the `gh` process is doubled, and only the filesystem root is isolated.
    """

    REPO = "ajoe734/travel-ai-platform"
    BRANCH = "claude2/ci-recovery"
    PR_URL = f"https://github.com/{REPO}/pull/486"
    TASK_ID = "CI-RECOVERY"
    IDENTITY = ("owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation")

    def setUp(self) -> None:
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.board_path = self.root / "ai-status.json"
        self.log_path = self.root / "ai-activity-log.jsonl"
        self.config = {
            "paths": {
                "status_file": str(self.board_path),
                "activity_log": str(self.log_path),
                "github_bus_state": str(self.root / "github-bus-state.json"),
            },
            "github_bus": {
                "enabled": True, "repo": self.REPO, "default_branch": "dev", "poll_interval_seconds": 0,
            },
        }
        self.git("init", "-q")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                 "commit", "-q", "--allow-empty", "--no-verify", "-m", "candidate")
        self.sha = self.git("rev-parse", "HEAD")
        self.enterContext(mock.patch.object(github_bus, "run_gh", side_effect=self.github))
        self.pr = {}
        self.workflow = {}
        self.rebuild()

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()

    def rebuild(self) -> None:
        """Start from a candidate the owner formally handed to the reviewer."""
        for path in (self.log_path, self.root / "github-bus-state.json"):
            path.unlink(missing_ok=True)
        self.board_path.write_text(json.dumps({
            "sprint": "test", "objective": "CI recovery polling", "handoffs": [], "blockers": [],
            "tasks": [{
                "id": self.TASK_ID, "title": "Candidate", "phase": "test", "status": "in_progress", "owner": "Claude2",
                "reviewer": "Antigravity2", "depends_on": [], "artifacts": [], "next": "Implementing",
                "last_update": "2026-12-24T04:00:00Z", "mutates_canonical": True, "candidate_lifecycle_version": 1,
            }],
        }))
        self.command("handoff", "Antigravity2", "Ready for review", actor="Claude2",
                     CANDIDATE_SHA=self.sha, CANDIDATE_BRANCH=self.BRANCH, PR_URL=self.PR_URL)
        self.pr = {
            "url": self.PR_URL, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
            "baseRefName": "dev", "headRefName": self.BRANCH, "headRefOid": self.sha,
            "mergeStateStatus": "BLOCKED", "mergeCommit": None,
        }

    def command(self, name: str, *args: str, actor: str, **env: str) -> None:
        result = run_task_board_command(self.config, name, [self.TASK_ID, *args], environ={"AI_NAME": actor, **env})
        self.assertTrue(result.ok, result.error)

    def github(self, args):
        if args[:2] == ["pr", "view"]:
            payload = self.pr
        elif args[0] == "api" and "/actions/runs?" in args[1]:
            payload = [{"workflow_runs": [self.workflow]}]
        elif args[0] == "api" and "/reviews?" in args[1]:
            payload = []
        else:
            self.fail(f"Unexpected GitHub call: {args}")
        return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(payload), "")

    def observe(self, ci: str, run_id: int = 51506462896) -> None:
        """The same workflow run, as GitHub reports it around `gh run rerun`."""
        status, conclusion = {
            "failure": ("completed", "failure"), "running": ("in_progress", None), "success": ("completed", "success"),
        }[ci]
        url = f"https://github.com/{self.REPO}/actions/runs/{run_id}"
        self.workflow = {
            "id": run_id, "workflow_id": 7, "event": "pull_request", "head_branch": self.BRANCH,
            "head_sha": self.pr["headRefOid"], "pull_requests": [{"number": 486}],
            "created_at": "2026-12-24T04:08:39Z", "status": status, "conclusion": conclusion, "html_url": url,
        }
        self.pr["statusCheckRollup"] = [{
            "workflowName": "CI", "name": "db-migration-lifecycle", "status": status.upper(),
            "conclusion": (conclusion or "").upper(), "startedAt": "2026-12-24T04:09:37Z", "detailsUrl": f"{url}/job/1",
        }]

    def tick(self, ci: str | None = None, **kwargs) -> bool:
        if ci:
            self.observe(ci, **kwargs)
        changed = github_bus.sync_github_bus(self.config, {})
        # sync_github_bus records its own failures instead of raising them.
        self.assertIsNone(github_bus.load_bus_state(self.config)["last_error"])
        return changed

    def task(self) -> dict:
        return json.loads(self.board_path.read_text())["tasks"][0]

    def put_task(self, task: dict) -> None:
        board = json.loads(self.board_path.read_text())
        self.board_path.write_text(json.dumps({**board, "tasks": [task]}))

    def log_types(self) -> list[str]:
        return [json.loads(line)["type"] for line in self.log_path.read_text().splitlines()]

    def fail_ci(self) -> None:
        self.rebuild()
        self.tick("failure")
        task = self.task()
        self.assertEqual((task["status"], task["ci_status"]), ("in_progress", "failure"))

    def assert_board_untouched_by(self, *observations: str) -> None:
        before = self.board_path.read_bytes()
        for ci in observations:
            self.tick(ci)
            self.assertEqual(self.board_path.read_bytes(), before, ci)

    def test_same_candidate_rerun_returns_to_the_original_reviewer(self) -> None:
        for recovery in (("running", "success"), ("success",)):
            with self.subTest(recovery=recovery):
                self.fail_ci()
                before = self.task()
                for ci in recovery:
                    self.assertTrue(self.tick(ci))
                    self.assertEqual((self.task()["status"], self.task()["ci_status"]), ("review", ci))
                task = self.task()
                self.assertEqual({k: task[k] for k in self.IDENTITY}, {k: before[k] for k in self.IDENTITY})
                self.assertEqual(task["candidate_review_handoff"], {k: task[k] for k in self.IDENTITY})
                self.assertEqual(task["candidate_sha"], self.sha)
                self.assertNotIn("reviewed_sha", task)
                self.assertEqual(self.log_types().count("candidate_reconciled"), 1 + len(recovery))

    def test_repeated_observation_never_writes_a_second_transaction(self) -> None:
        self.fail_ci()
        self.assert_board_untouched_by("failure", "failure")
        self.tick("success")
        self.assert_board_untouched_by("success", "success")
        self.assertEqual(self.log_types().count("candidate_reconciled"), 2)

    def test_another_failure_keeps_the_owner_progress_message(self) -> None:
        self.fail_ci()
        self.command("progress", "Reran the failed job; reading its log", actor="Claude2")
        before = self.board_path.read_bytes()
        self.tick("failure", run_id=51506462999)
        self.assertEqual(self.board_path.read_bytes(), before)
        # The progress report did not take the candidate back from the reviewer.
        self.tick("success")
        self.assertEqual(self.task()["status"], "review")

    def test_owner_start_requires_a_fresh_handoff(self) -> None:
        self.fail_ci()
        self.command("start", "Repairing the candidate", actor="Claude2")
        self.assert_board_untouched_by("running", "success")
        self.assertEqual(self.task()["next"], "Repairing the candidate")
        self.command("handoff", "Antigravity2", "Same SHA, handed off again", actor="Claude2",
                     CANDIDATE_SHA=self.sha, CANDIDATE_BRANCH=self.BRANCH, PR_URL=self.PR_URL)
        self.tick("success")
        self.assertEqual((self.task()["status"], self.task()["ci_status"]), ("review", "success"))

    def test_missing_or_stale_handoff_is_not_polled(self) -> None:
        self.fail_ci()
        failed = self.task()
        handoff = failed["candidate_review_handoff"]
        cases = [{"candidate_review_handoff": {**handoff, key: "stale"}} for key in self.IDENTITY]
        cases += [{"candidate_review_handoff": None}, {"reviewed_sha": self.sha}, {"ci_status": "running"}]
        # The transaction still honours pre-handoff-record receipts; polling does not.
        legacy = {k: v for k, v in failed.items() if k != "candidate_review_handoff"}
        legacy["worker_outcomes"] = {"run-1": {
            "command": "handoff", "outcome": "advanced", "role": "owner", "agent": failed["owner"],
            "candidate_sha": self.sha, "candidate_generation": failed["candidate_generation"],
        }}
        for task in [{**failed, **changes} for changes in cases] + [legacy]:
            with self.subTest(task=task):
                self.put_task(task)
                self.assert_board_untouched_by("running", "success")

    def test_a_drifted_pr_head_leaves_the_owner_task_alone(self) -> None:
        self.fail_ci()
        self.command("progress", "Pushed a repair checkpoint", actor="Claude2")
        self.pr["headRefOid"] = "b" * 40
        self.assert_board_untouched_by("running", "success", "success")
        self.assertEqual(self.log_types().count("github_candidate_head_mismatch"), 1)
        self.assertNotIn("candidate_invalidated", self.log_types())

    def test_superseded_head_cancellation_never_fails_either_candidate(self) -> None:
        """A newer PR version cancels the older run; only the current head's PR run counts."""
        self.tick("running")
        old = self.sha
        before = self.task()
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                 "commit", "-q", "--allow-empty", "--no-verify", "-m", "next version")
        self.sha = self.git("rev-parse", "HEAD")
        self.pr["headRefOid"] = self.sha
        self.tick("running", run_id=51506462999)
        # The old candidate waits for a new handoff instead of being failed.
        self.assertEqual({**self.task(), "last_update": None}, {**before, "last_update": None})
        self.assertEqual(self.log_types().count("github_candidate_head_mismatch"), 1)

        self.command("start", "Replacing the candidate", actor="Claude2")
        self.command("handoff", "Antigravity2", "New version", actor="Claude2",
                     CANDIDATE_SHA=self.sha, CANDIDATE_BRANCH=self.BRANCH, PR_URL=self.PR_URL)
        # Even if GitHub returns the cancelled old-head run too, it is not this candidate's.
        cancelled = {**self.workflow, "id": 51506462896, "head_sha": old, "status": "completed", "conclusion": "cancelled"}
        for ci in ("running", "success"):
            self.observe(ci, run_id=51506462999)
            current = self.workflow
            with mock.patch.object(github_bus, "run_gh", side_effect=lambda args: (
                    subprocess.CompletedProcess(args, 0, json.dumps([{"workflow_runs": [cancelled, current]}]), "")
                    if args[0] == "api" and "/actions/runs?" in args[1] else self.github(args))):
                self.tick()
            task = self.task()
            self.assertEqual((task["status"], task["ci_status"], task["ci_sha"]), ("review", ci, self.sha))

    def test_closed_or_conflicting_pr_needs_owner_repair(self) -> None:
        for observed, ci in (({"state": "CLOSED"}, "closed"), ({"mergeStateStatus": "DIRTY"}, "merge_conflict")):
            with self.subTest(ci=ci):
                self.fail_ci()
                healthy = dict(self.pr)
                self.pr.update(observed)
                self.tick("success")
                task = self.task()
                self.assertEqual((task["status"], task["ci_status"]), ("in_progress", ci))
                self.assertIsNone(task["candidate_review_handoff"])
                # Reopening the PR or clearing the conflict does not revive it.
                self.pr = healthy
                self.assert_board_untouched_by("success")

    def test_other_statuses_are_still_not_polled(self) -> None:
        self.fail_ci()
        self.observe("success")
        for status in ("backlog", "todo", "blocked", "acceptance", "done"):
            with self.subTest(status=status):
                task = {**self.task(), "status": status}
                with mock.patch.object(github_bus, "run_ai_status") as board:
                    self.assertFalse(github_bus.reconcile_candidate_lifecycle(
                        self.config, {"tasks": {}}, {"tasks": [task]}, self.REPO))
                board.assert_not_called()


class GitHubBusCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = {
            "github_bus": {
                "reviewers": {
                    "Claude": ["ajoe734"],
                    "Codex": ["ajoe734"],
                }
            }
        }
        self.bus_state = {"tasks": {}}

    def test_pr_head_drift_never_replaces_a_handoff_candidate(self) -> None:
        task = {"id": "DRIFT-001", "status": "review", "candidate_sha": "reviewed-sha", "candidate_branch": "claude/drift"}
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=77),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value={"headRefOid": "later-wip-sha", "headRefName": "claude/drift"}),
            mock.patch.object(github_bus, "run_ai_status") as reconcile,
            mock.patch.object(github_bus, "write_activity_log") as activity_log,
        ):
            changed = github_bus.reconcile_candidate_lifecycle(self.config, self.bus_state, {"tasks": [task]}, "ajoe734/pantheon")

        self.assertTrue(changed)
        reconcile.assert_not_called()
        self.assertEqual(
            self.bus_state["tasks"]["DRIFT-001"]["candidate_head_mismatch"],
            {"candidate_sha": "reviewed-sha", "head_sha": "later-wip-sha", "pr": 77},
        )
        self.assertEqual(activity_log.call_args.args[1]["type"], "github_candidate_head_mismatch")

    def test_a_matching_head_clears_a_stale_drift_marker(self) -> None:
        task = {"id": "DRIFT-002", "status": "review", "candidate_sha": "reviewed-sha", "candidate_branch": "claude/drift"}
        self.bus_state["tasks"]["DRIFT-002"] = {"candidate_head_mismatch": {"candidate_sha": "reviewed-sha", "head_sha": "old", "pr": 77}}
        observation = {"headRefOid": "reviewed-sha", "headRefName": "claude/drift", "state": "OPEN", "mergeStateStatus": "CLEAN", "mergeCommit": None, "statusCheckRollup": []}
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=77),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=observation),
            mock.patch.object(github_bus, "run_ai_status"),
            mock.patch.object(github_bus, "write_activity_log"),
        ):
            github_bus.reconcile_candidate_lifecycle(self.config, self.bus_state, {"tasks": [task]}, "ajoe734/pantheon")

        self.assertNotIn("candidate_head_mismatch", self.bus_state["tasks"]["DRIFT-002"])

    def test_apply_bus_command_review_approve_uses_reviewer_actor(self) -> None:
        status = {
            "tasks": [
                {
                    "id": "LIN-001",
                    "status": "review",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "candidate_sha": "abc123",
                    "candidate_branch": "feature/lin-001",
                    "next": "ready for review",
                }
            ]
        }
        command = GitHubCommand(verb="approve", target="LIN-001", raw="/approve LIN-001")

        with (
            mock.patch.object(github_bus, "run_ai_status") as run_ai_status,
            mock.patch.object(github_bus, "write_activity_log"),
        ):
            changed, reply = github_bus.apply_bus_command(
                self.config,
                self.bus_state,
                status,
                "ajoe734/pantheon",
                command,
                "ajoe734",
                issue_number=4,
            )

        self.assertTrue(changed)
        self.assertEqual(reply, "Applied `/approve` to `LIN-001`.")
        run_ai_status.assert_called_once_with(
            self.config,
            "approve",
            "LIN-001",
            "GitHub approval bus approved via issue #4 by @ajoe734.",
            actor="Claude",
            extra_env={"REVIEWED_SHA": "abc123"},
        )

    def test_poll_pr_reviews_approved_uses_reviewer_approval(self) -> None:
        status = {
            "tasks": [
                {
                    "id": "LIN-001",
                    "status": "review",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "candidate_sha": "abc123",
                    "candidate_branch": "feature/lin-001",
                    "next": "ready for review",
                }
            ]
        }
        bus_state = {
            "processed_review_ids": [],
            "tasks": {
                "LIN-001": {
                    "review_pr": {"number": 12},
                }
            },
        }

        with (
            mock.patch.object(
                github_bus,
                "gh_json",
                return_value=[
                    {
                        "id": 999,
                        "state": "APPROVED",
                        "body": "looks good",
                        "user": {"login": "ajoe734"},
                        "commit_id": "abc123",
                    }
                ],
            ),
            mock.patch.object(github_bus, "run_ai_status") as run_ai_status,
            mock.patch.object(github_bus, "write_activity_log") as write_activity_log,
        ):
            changed = github_bus.poll_pr_reviews(self.config, bus_state, status, "ajoe734/pantheon")

        self.assertTrue(changed)
        run_ai_status.assert_called_once_with(
            self.config,
            "approve",
            "LIN-001",
            "GitHub PR approved via PR #12 by @ajoe734.",
            actor="Claude",
            extra_env={"REVIEWED_SHA": "abc123"},
        )
        self.assertEqual(bus_state["processed_review_ids"], ["review:999"])
        write_activity_log.assert_called_once()

    def test_poll_pr_reviews_only_polls_tasks_inside_the_candidate_lifecycle(self) -> None:
        """147 done tasks' PRs were polled serially every sync -- a 104s stall per tick."""
        status = {
            "tasks": [
                {"id": "DONE-001", "status": "done", "reviewer": "Claude"},
                {"id": "BLOCKED-001", "status": "blocked", "reviewer": "Claude"},
                {"id": "TODO-001", "status": "todo", "reviewer": "Claude"},
                {"id": "LIVE-001", "status": "review", "reviewer": "Claude", "candidate_sha": "abc123"},
                {"id": "LIVE-002", "status": "integrating", "reviewer": "Claude", "candidate_sha": "def456"},
            ]
        }
        bus_state = {
            "processed_review_ids": [],
            "tasks": {tid: {"review_pr": {"number": n}} for tid, n in
                      (("DONE-001", 1), ("BLOCKED-001", 2), ("TODO-001", 3), ("LIVE-001", 4), ("LIVE-002", 5))},
        }
        with (
            mock.patch.object(github_bus, "gh_json", return_value=[]) as gh_json,
            mock.patch.object(github_bus, "run_ai_status"),
            mock.patch.object(github_bus, "write_activity_log"),
        ):
            github_bus.poll_pr_reviews(self.config, bus_state, status, "ajoe734/pantheon")

        polled = sorted(call.args[0][1] for call in gh_json.call_args_list)
        self.assertEqual(
            polled,
            ["repos/ajoe734/pantheon/pulls/4/reviews?per_page=100", "repos/ajoe734/pantheon/pulls/5/reviews?per_page=100"],
        )

    def test_poll_issue_comments_asks_github_only_for_comments_since_the_previous_sync(self) -> None:
        """16 open tasks' issue threads were re-read in full every sync, ~2s each, inside the tick."""
        status = {"tasks": [{"id": "BLOCKED-001", "status": "blocked"}]}
        bus_state = {
            "processed_comment_ids": [],
            "last_sync_at": "2026-09-22T05:30:00Z",
            "tasks": {"BLOCKED-001": {"ops_issue": {"number": 8}}},
        }
        with mock.patch.object(github_bus, "gh_json", return_value=[]) as gh_json:
            github_bus.poll_issue_comments(self.config, bus_state, status, "ajoe734/pantheon")

        self.assertEqual(
            [call.args[0][1] for call in gh_json.call_args_list],
            ["repos/ajoe734/pantheon/issues/8/comments?per_page=100&since=2026-09-22T05:20:00Z"],
        )

    def test_the_first_sync_reads_every_comment(self) -> None:
        status = {"tasks": [{"id": "BLOCKED-001", "status": "blocked"}]}
        bus_state = {"processed_comment_ids": [], "tasks": {"BLOCKED-001": {"ops_issue": {"number": 8}}}}
        with mock.patch.object(github_bus, "gh_json", return_value=[]) as gh_json:
            github_bus.poll_issue_comments(self.config, bus_state, status, "ajoe734/pantheon")

        self.assertEqual([call.args[0][1] for call in gh_json.call_args_list],
                         ["repos/ajoe734/pantheon/issues/8/comments?per_page=100"])

    def test_poll_issue_comments_skips_done_tasks(self) -> None:
        status = {
            "tasks": [
                {"id": "DONE-001", "status": "done"},
                {"id": "BLOCKED-001", "status": "blocked"},
            ]
        }
        bus_state = {
            "processed_comment_ids": [],
            "tasks": {"DONE-001": {"ops_issue": {"number": 7}}, "BLOCKED-001": {"ops_issue": {"number": 8}}},
        }
        with mock.patch.object(github_bus, "gh_json", return_value=[]) as gh_json:
            github_bus.poll_issue_comments(self.config, bus_state, status, "ajoe734/pantheon")

        self.assertEqual([call.args[0][1] for call in gh_json.call_args_list],
                         ["repos/ajoe734/pantheon/issues/8/comments?per_page=100"])

    def test_run_ai_status_uses_in_process_task_board_gateway(self) -> None:
        result = mock.Mock(ok=True, error="")
        with mock.patch.object(
            github_bus, "run_task_board_command", return_value=result
        ) as gateway:
            github_bus.run_ai_status(
                self.config,
                "reconcile-candidate",
                "LIN-001",
                "Reconciled",
                actor="Supervisor",
                extra_env={"CANDIDATE_HEAD_SHA": "abc123"},
            )

        gateway.assert_called_once_with(
            self.config,
            "reconcile-candidate",
            ["LIN-001", "Reconciled"],
            environ={"AI_NAME": "Supervisor", "CANDIDATE_HEAD_SHA": "abc123"},
        )

    def test_upsert_review_pr_creates_core_pr_before_optional_metadata(self) -> None:
        config = {
            "github_bus": {
                "default_branch": "dev",
                "auto_request_reviewers": True,
                "reviewers": {"Claude": ["ajoe734"]},
                "labels": {"review": ["pantheon-bus", "pantheon-review"]},
                "templates": {"review_pr": "tools/development-orchestrator/templates/github_review_pr.md"},
            }
        }
        bus_state = {"tasks": {}}
        status = {
            "agents": [{"name": "Codex", "branch": "feature/lin-001"}],
            "tasks": [],
        }
        task = {
            "id": "LIN-001",
            "title": "Lineage task",
            "summary_zh": "review me",
            "status": "review",
            "owner": "Codex",
            "reviewer": "Claude",
            "depends_on": [],
            "artifacts": ["foo.md"],
            "next": "ready for review",
            "candidate_sha": "abc123",
            "candidate_branch": "feature/lin-001",
        }

        with (
            mock.patch.object(github_bus, "branch_exists", return_value=True),
            mock.patch.object(github_bus, "branch_has_diff", return_value=True),
            mock.patch.object(github_bus, "find_existing_pr", return_value=None),
            mock.patch.object(github_bus, "build_template_body", return_value="body\n"),
            mock.patch.object(
                github_bus,
                "run_gh",
                return_value=subprocess.CompletedProcess(
                    ["gh"],
                    0,
                    "https://github.com/ajoe734/pantheon/pull/12\n",
                    "",
                ),
            ) as run_gh,
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value={"isDraft": True, "workflowRuns": []}),
        ):
            changed = github_bus.upsert_review_pr(config, bus_state, status, "ajoe734/pantheon", task)

        self.assertTrue(changed)
        self.assertEqual(run_gh.call_count, 3)
        args = run_gh.call_args_list[0].args[0]
        self.assertNotIn("--label", args)
        self.assertNotIn("--add-label", args)
        self.assertNotIn("--reviewer", args)
        self.assertIn("--draft", args)
        metadata_args = run_gh.call_args_list[1].args[0]
        self.assertIn("--add-label", metadata_args)
        self.assertIn("--add-reviewer", metadata_args)
        self.assertEqual(run_gh.call_args_list[2].args[0][:3], ["pr", "ready", "12"])

    def test_find_existing_pr_uses_exact_head_and_base(self) -> None:
        with mock.patch.object(github_bus, "gh_json", return_value=[]) as gh_json:
            found = github_bus.find_existing_pr(
                "ajoe734/pantheon", "feature/lin-001", "dev"
            )

        self.assertIsNone(found)
        args = gh_json.call_args.args[0]
        self.assertEqual(args[args.index("--head") + 1], "feature/lin-001")
        self.assertEqual(args[args.index("--base") + 1], "dev")
        self.assertNotIn("--search", args)

    def test_upsert_review_pr_adopts_existing_branch_pr_with_any_title(self) -> None:
        config = {
            "github_bus": {
                "default_branch": "dev",
                "auto_request_reviewers": False,
                "templates": {
                    "review_pr": "tools/development-orchestrator/templates/github_review_pr.md"
                },
            }
        }
        task = {
            "id": "LIN-001",
            "title": "Lineage task",
            "status": "integrating",
            "owner": "Codex",
            "reviewer": "Claude",
            "candidate_sha": "abc123",
            "candidate_branch": "feature/lin-001",
        }
        bus_state = {"tasks": {}}
        with (
            mock.patch.object(github_bus, "branch_has_diff", return_value=True),
            mock.patch.object(github_bus, "build_template_body", return_value="body\n"),
            mock.patch.object(
                github_bus,
                "find_existing_pr",
                return_value={
                    "number": 1393,
                    "url": "https://github.com/ajoe734/pantheon/pull/1393",
                    "title": "Release candidate",
                    "headRefOid": "abc123",
                },
            ) as find_existing,
            mock.patch.object(github_bus, "run_gh") as run_gh,
            mock.patch.object(
                github_bus, "candidate_pr_observation", return_value={"isDraft": False}
            ),
            mock.patch.object(github_bus, "write_activity_log"),
        ):
            changed = github_bus.upsert_review_pr(
                config, bus_state, {"tasks": [task]}, "ajoe734/pantheon", task
            )

        self.assertTrue(changed)
        find_existing.assert_called_once_with(
            "ajoe734/pantheon", "feature/lin-001", "dev"
        )
        self.assertEqual(bus_state["tasks"]["LIN-001"]["review_pr"]["number"], 1393)
        self.assertEqual(run_gh.call_count, 1)

    def test_optional_pr_metadata_failure_does_not_fail_lifecycle(self) -> None:
        config = {
            "github_bus": {
                "auto_request_reviewers": False,
            }
        }
        with (
            mock.patch.object(
                github_bus, "run_gh", side_effect=github_bus.GitHubBusError("label missing")
            ),
            mock.patch.object(github_bus, "write_activity_log") as write_activity_log,
        ):
            github_bus.sync_optional_pr_metadata(
                config,
                "ajoe734/pantheon",
                {"id": "LIN-001"},
                12,
                ["pantheon-bus"],
            )

        write_activity_log.assert_called_once()

    def test_upsert_ops_issue_creates_core_issue_before_optional_labels(self) -> None:
        config = {
            "github_bus": {
                "labels": {"ops": ["pantheon-bus", "pantheon-blocked"]},
                "templates": {
                    "ops_issue": "tools/development-orchestrator/templates/github_ops_issue.md"
                },
            }
        }
        bus_state = {"tasks": {}}
        task = {
            "id": "LIN-001",
            "title": "Blocked lineage task",
            "status": "blocked",
            "owner": "Codex",
            "reviewer": "Claude",
        }

        def run_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
            if args[:2] == ["issue", "create"]:
                return subprocess.CompletedProcess(
                    ["gh"],
                    0,
                    "https://github.com/ajoe734/pantheon/issues/44\n",
                    "",
                )
            raise github_bus.GitHubBusError("label missing")

        with (
            mock.patch.object(github_bus, "find_existing_issue", return_value=None),
            mock.patch.object(github_bus, "build_template_body", return_value="body\n"),
            mock.patch.object(github_bus, "run_gh", side_effect=run_gh) as run_gh_mock,
            mock.patch.object(github_bus, "write_activity_log") as write_activity_log,
        ):
            changed = github_bus.upsert_ops_issue(
                config,
                bus_state,
                "ajoe734/pantheon",
                task,
                "blocked",
                "details",
            )

        self.assertTrue(changed)
        self.assertEqual(run_gh_mock.call_count, 2)
        create_args = run_gh_mock.call_args_list[0].args[0]
        self.assertNotIn("--label", create_args)
        self.assertNotIn("--add-label", create_args)
        metadata_args = run_gh_mock.call_args_list[1].args[0]
        self.assertIn("--add-label", metadata_args)
        self.assertEqual(bus_state["tasks"]["LIN-001"]["ops_issue"]["number"], 44)
        self.assertEqual(
            [call.args[1]["type"] for call in write_activity_log.call_args_list],
            ["github_ops_issue_metadata_failed", "github_ops_issue_synced"],
        )

    def test_upsert_review_pr_skips_support_only_task(self) -> None:
        task = {
            "id": "LIN-001-SIDECAR-REVIEW",
            "title": "Support review",
            "status": "review",
            "candidate_sha": "not_applicable",
        }
        with (
            mock.patch.object(github_bus, "run_gh") as run_gh,
            mock.patch.object(github_bus, "write_activity_log"),
        ):
            changed = github_bus.upsert_review_pr(
                self.config,
                self.bus_state,
                {"tasks": [task]},
                "ajoe734/pantheon",
                task,
            )

        self.assertTrue(changed)
        run_gh.assert_not_called()
        self.assertEqual(self.bus_state["tasks"][task["id"]]["review_pr"]["state"], "skipped_no_candidate")

    def test_sync_outbound_opens_pr_after_fast_review_reaches_integrating(self) -> None:
        task = {
            "id": "LIN-001",
            "status": "integrating",
            "candidate_sha": "abc123",
            "candidate_branch": "feature/lin-001",
        }
        status = {"tasks": [task], "blockers": []}

        with mock.patch.object(github_bus, "upsert_review_pr", return_value=True) as upsert:
            changed = github_bus.sync_outbound(
                self.config,
                self.bus_state,
                status,
                {},
                "ajoe734/pantheon",
            )

        self.assertTrue(changed)
        upsert.assert_called_once_with(
            self.config,
            self.bus_state,
            status,
            "ajoe734/pantheon",
            task,
        )

    def test_candidate_ci_status_requires_all_checks_to_complete(self) -> None:
        running, _ = github_bus.candidate_ci_status(
            {
                "state": "OPEN",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [{"status": "IN_PROGRESS", "conclusion": None}],
            }
        )
        failed, _ = github_bus.candidate_ci_status(
            {
                "state": "OPEN",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}],
            }
        )
        successful, _ = github_bus.candidate_ci_status(
            {
                "state": "OPEN",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        )

        self.assertEqual(running, "running")
        self.assertEqual(failed, "failure")
        self.assertEqual(successful, "success")

    def test_candidate_ci_status_ignores_a_cancelled_run_superseded_by_a_rerun(self) -> None:
        # A concurrency-group rerun cancels the older run for the same job
        # name but GitHub keeps both entries in statusCheckRollup. Only the
        # most recently started entry per name should decide the outcome.
        status, _ = github_bus.candidate_ci_status(
            {
                "state": "OPEN",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [
                    {
                        "workflowName": "CI",
                        "name": "Smoke acceptance",
                        "status": "COMPLETED",
                        "conclusion": "CANCELLED",
                        "startedAt": "2026-08-23T05:19:49Z",
                    },
                    {
                        "workflowName": "CI",
                        "name": "Smoke acceptance",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                        "startedAt": "2026-08-23T05:20:16Z",
                    },
                ],
            }
        )

        self.assertEqual(status, "success")

    def test_candidate_ci_status_still_fails_when_the_latest_run_failed(self) -> None:
        status, _ = github_bus.candidate_ci_status(
            {
                "state": "OPEN",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [
                    {
                        "workflowName": "CI",
                        "name": "unit",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                        "startedAt": "2026-08-23T05:19:49Z",
                    },
                    {
                        "workflowName": "CI",
                        "name": "unit",
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "startedAt": "2026-08-23T05:20:16Z",
                    },
                ],
            }
        )

        self.assertEqual(status, "failure")

    def test_reconcile_skips_an_unchanged_same_sha_observation(self) -> None:
        task = {
            "id": "LIN-001",
            "status": "integrating",
            "candidate_sha": "abc123",
            "candidate_branch": "feature/lin-001",
            "ci_sha": "abc123",
            "ci_status": "success",
            "pr_url": "https://github.com/ajoe734/pantheon/pull/12",
            "ci_run_url": "https://github.com/ajoe734/pantheon/actions/runs/99",
            "merge_sha": "",
        }
        bus_state = {"tasks": {"LIN-001": {"review_pr": {"number": 12}}}}
        observation = {
            "url": task["pr_url"],
            "state": "OPEN",
            "headRefName": task["candidate_branch"],
            "headRefOid": task["candidate_sha"],
            "mergeStateStatus": "CLEAN",
            "mergeCommit": None,
            "statusCheckRollup": [
                {
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "detailsUrl": task["ci_run_url"],
                }
            ],
        }
        with (
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=observation),
            mock.patch.object(github_bus, "run_ai_status") as run_ai_status,
        ):
            changed = github_bus.reconcile_candidate_lifecycle(
                self.config, bus_state, {"tasks": [task]}, "ajoe734/pantheon"
            )

        self.assertFalse(changed)
        run_ai_status.assert_not_called()

    def test_candidate_pr_prefers_handoff_bound_pr_over_stale_cache(self) -> None:
        task = {
            "id": "LIN-001",
            "candidate_sha": "new-sha",
            "candidate_branch": "codex/lin-001-clean",
            "pr_url": "https://github.com/ajoe734/pantheon/pull/1419",
        }
        bus_state = {
            "tasks": {
                "LIN-001": {
                    "review_pr": {
                        "number": 1404,
                        "branch": "codex/lin-001",
                        "head_sha": "old-sha",
                    }
                }
            }
        }

        number = github_bus.candidate_pr_for_task(self.config, bus_state, "ajoe734/pantheon", task)

        self.assertEqual(number, 1419)
        self.assertEqual(bus_state["tasks"]["LIN-001"]["review_pr"]["head_sha"], "new-sha")

    def test_candidate_pr_discards_unbound_stale_cache_before_branch_lookup(self) -> None:
        self.config["github_bus"]["default_branch"] = "main"
        task = {
            "id": "LIN-001",
            "candidate_sha": "new-sha",
            "candidate_branch": "codex/lin-001-clean",
        }
        bus_state = {
            "tasks": {
                "LIN-001": {
                    "review_pr": {
                        "number": 1404,
                        "branch": "codex/lin-001",
                        "head_sha": "old-sha",
                    }
                }
            }
        }
        found = {
            "number": 1419,
            "url": "https://github.com/ajoe734/pantheon/pull/1419",
            "headRefName": "codex/lin-001-clean",
            "headRefOid": "new-sha",
            "state": "OPEN",
        }

        with mock.patch.object(github_bus, "find_existing_pr", return_value=found) as find_existing:
            number = github_bus.candidate_pr_for_task(self.config, bus_state, "ajoe734/pantheon", task)

        self.assertEqual(number, 1419)
        find_existing.assert_called_once_with("ajoe734/pantheon", "codex/lin-001-clean", "main")
        self.assertEqual(bus_state["tasks"]["LIN-001"]["review_pr"]["head_sha"], "new-sha")

    def test_upsert_review_pr_does_not_edit_stale_candidate_pr(self) -> None:
        config = {
            "github_bus": {
                "default_branch": "dev",
                "auto_request_reviewers": False,
                "templates": {
                    "review_pr": "tools/development-orchestrator/templates/github_review_pr.md"
                },
            }
        }
        task = {
            "id": "LIN-001",
            "title": "Lineage task",
            "summary_zh": "review me",
            "status": "review",
            "owner": "Codex",
            "reviewer": "Claude",
            "depends_on": [],
            "artifacts": ["foo.md"],
            "next": "ready for review",
            "candidate_sha": "new-sha",
            "candidate_branch": "codex/lin-001-clean",
        }
        bus_state = {
            "tasks": {
                "LIN-001": {
                    "review_pr": {
                        "number": 1404,
                        "branch": "codex/lin-001",
                        "head_sha": "old-sha",
                    }
                }
            }
        }
        found = {
            "number": 1419,
            "url": "https://github.com/ajoe734/pantheon/pull/1419",
            "headRefName": "codex/lin-001-clean",
            "headRefOid": "new-sha",
        }

        with (
            mock.patch.object(github_bus, "branch_has_diff", return_value=True),
            mock.patch.object(github_bus, "build_template_body", return_value="body\n"),
            mock.patch.object(github_bus, "find_existing_pr", return_value=found),
            mock.patch.object(github_bus, "run_gh") as run_gh,
            mock.patch.object(github_bus, "candidate_pr_observation", return_value={"isDraft": False}),
            mock.patch.object(github_bus, "write_activity_log"),
        ):
            changed = github_bus.upsert_review_pr(
                config, bus_state, {"tasks": [task]}, "ajoe734/pantheon", task
            )

        self.assertTrue(changed)
        self.assertTrue(all("1404" not in call.args[0] for call in run_gh.call_args_list))
        self.assertEqual(bus_state["tasks"]["LIN-001"]["review_pr"]["number"], 1419)

    def test_auto_merge_is_requested_once_for_a_same_sha_candidate(self) -> None:
        task = {
            "id": "LIN-001",
            "status": "integrating",
            "candidate_sha": "abc123",
            "candidate_branch": "codex/lin-001",
            "reviewed_sha": "abc123",
            "ci_sha": "abc123",
            "ci_status": "success",
        }
        config = {"github_bus": {"auto_merge": {"enabled": True}}}
        bus_state = {
            "tasks": {
                "LIN-001": {
                    "review_pr": {
                        "number": 12,
                        "branch": "codex/lin-001",
                        "head_sha": "abc123",
                    }
                }
            }
        }
        obs = _full_ci_passed_observation(
            "abc123",
            branch="codex/lin-001",
            pr_number=12,
            base_branch=github_bus.default_branch(config),
        )
        with (
            mock.patch.object(github_bus, "run_gh") as run_gh,
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
            mock.patch.object(github_bus, "write_activity_log"),
        ):
            first = github_bus.request_candidate_auto_merge(
                config, bus_state, {"tasks": [task]}, "ajoe734/pantheon"
            )
            second = github_bus.request_candidate_auto_merge(
                config, bus_state, {"tasks": [task]}, "ajoe734/pantheon"
            )

        self.assertTrue(first)
        self.assertFalse(second)
        run_gh.assert_called_once_with(["pr", "merge", "12", "--repo", "ajoe734/pantheon", "--auto", "--squash", "--match-head-commit", "abc123"])


class GitHubBusProcessTests(unittest.TestCase):
    def test_run_gh_process_kills_process_group_on_timeout(self) -> None:
        class FakePopen:
            def __init__(self) -> None:
                self.pid = 4321
                self.returncode = None
                self.wait_calls: list[float | None] = []

            def wait(self, timeout: float | None = None) -> int:
                self.wait_calls.append(timeout)
                raise subprocess.TimeoutExpired(cmd=["gh", "api"], timeout=timeout)

        fake_process = FakePopen()

        with (
            mock.patch.object(github_bus.subprocess, "Popen", return_value=fake_process),
            mock.patch.object(github_bus.os, "killpg") as killpg,
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                github_bus.run_gh_process(["api", "repos/ajoe734/pantheon/issues/4/comments"], timeout_seconds=1.0)

        killpg.assert_called_once_with(4321, github_bus.signal.SIGKILL)
        self.assertEqual(fake_process.wait_calls, [1.0, 0.2])


class GitHubBusLabelTests(unittest.TestCase):
    REPO = "ajoe734/pantheon"
    CONFIG = {"github_bus": {"auto_request_reviewers": False}}

    def setUp(self) -> None:
        github_bus._LABELS_UNAVAILABLE.clear()

    def test_happy_path_adds_no_extra_gh_call(self) -> None:
        """The label repair must not cost anything when the label exists."""
        with (
            mock.patch.object(github_bus, "run_gh") as run_gh,
            mock.patch.object(github_bus, "write_activity_log") as write_activity_log,
        ):
            github_bus.sync_optional_pr_metadata(
                self.CONFIG, self.REPO, {"id": "LIN-001"}, 12, ["pantheon-bus"]
            )

        run_gh.assert_called_once()
        self.assertIn("--add-label", run_gh.call_args.args[0])
        write_activity_log.assert_not_called()

    def test_missing_label_is_created_then_the_edit_is_retried(self) -> None:
        calls: list[list[str]] = []

        def run_gh(args: list[str]) -> None:
            calls.append(args)
            if args[:2] == ["pr", "edit"] and len(calls) == 1:
                raise github_bus.GitHubBusError("'pantheon-bus' not found")

        with (
            mock.patch.object(github_bus, "run_gh", side_effect=run_gh),
            mock.patch.object(github_bus, "write_activity_log") as write_activity_log,
        ):
            github_bus.sync_optional_pr_metadata(
                self.CONFIG, self.REPO, {"id": "LIN-001"}, 12, ["pantheon-bus"]
            )

        self.assertEqual(
            calls[1], ["label", "create", "pantheon-bus", "--repo", self.REPO]
        )
        self.assertEqual(calls[2][:2], ["pr", "edit"])
        logged = [call.args[1]["type"] for call in write_activity_log.call_args_list]
        self.assertEqual(logged, ["github_bus_label_created"])

    def test_uncreatable_label_is_reported_once_then_dropped(self) -> None:
        """The regression: one bad label, one failure event, every cycle, forever."""

        def run_gh(args: list[str]) -> None:
            if args[:2] == ["label", "create"]:
                raise github_bus.GitHubBusError("permission denied")
            raise github_bus.GitHubBusError("'pantheon-bus' not found")

        with (
            mock.patch.object(github_bus, "run_gh", side_effect=run_gh) as run_gh_mock,
            mock.patch.object(github_bus, "write_activity_log") as write_activity_log,
        ):
            for _ in range(3):
                github_bus.sync_optional_pr_metadata(
                    self.CONFIG, self.REPO, {"id": "LIN-001"}, 12, ["pantheon-bus"]
                )

        logged = [call.args[1]["type"] for call in write_activity_log.call_args_list]
        # First cycle: the edit fails, creation fails, both are recorded. Cycles
        # two and three send no label at all, so `pr edit` has nothing to do and
        # is never called -- no repeat of either event.
        self.assertEqual(
            logged, ["github_bus_label_unavailable", "github_review_pr_metadata_failed"]
        )
        self.assertEqual(
            [args.args[0][:2] for args in run_gh_mock.call_args_list],
            [["pr", "edit"], ["label", "create"]],
        )

    def test_unrelated_failure_is_not_treated_as_a_missing_label(self) -> None:
        with (
            mock.patch.object(
                github_bus,
                "run_gh",
                side_effect=github_bus.GitHubBusError("HTTP 502 upstream"),
            ) as run_gh,
            mock.patch.object(github_bus, "write_activity_log") as write_activity_log,
        ):
            github_bus.sync_optional_pr_metadata(
                self.CONFIG, self.REPO, {"id": "LIN-001"}, 12, ["pantheon-bus"]
            )

        run_gh.assert_called_once()
        logged = [call.args[1]["type"] for call in write_activity_log.call_args_list]
        self.assertEqual(logged, ["github_review_pr_metadata_failed"])
        self.assertEqual(github_bus._LABELS_UNAVAILABLE, {})

    def test_repair_ignores_a_label_the_caller_did_not_send(self) -> None:
        repaired = github_bus.repair_missing_label(
            self.CONFIG,
            self.REPO,
            ["pantheon-bus"],
            github_bus.GitHubBusError("'some-other-label' not found"),
        )
        self.assertFalse(repaired)



class WorkflowRunProvenanceTests(unittest.TestCase):
    HEAD = "a" * 40
    BRANCH = "claude/acceptance"

    def run_record(self, run_id, **updates):
        record = {"id": run_id, "workflow_id": 7, "event": "pull_request",
                  "head_branch": self.BRANCH, "head_sha": self.HEAD,
                  "pull_requests": [{"number": 1916}],
                  "created_at": f"2026-09-10T14:0{run_id}:00Z",
                  "status": "completed", "conclusion": "success",
                  "html_url": f"https://github.com/example/repo/actions/runs/{run_id}"}
        record.update(updates)
        return record

    def check(self, run_id, name, **updates):
        check = {"workflowName": "CI", "name": name, "status": "COMPLETED",
                 "conclusion": "SUCCESS", "startedAt": f"2026-09-10T14:0{run_id}:01Z",
                 "detailsUrl": f"https://github.com/example/repo/actions/runs/{run_id}/job/{run_id * 10}"}
        check.update(updates)
        return check

    def observation(self):
        # The replacement aggregate job has no CheckRun yet. Its earlier jobs
        # have passed, while the canceled run's aggregate reported FAILURE.
        return {"state": "OPEN", "headRefOid": self.HEAD, "headRefName": self.BRANCH,
                "statusCheckRollup": [self.check(1, "Smoke acceptance", conclusion="FAILURE"),
                                      self.check(2, "Change scope")],
                "workflowRuns": [self.run_record(1, conclusion="cancelled"),
                                 self.run_record(2, status="in_progress", conclusion=None)]}

    def test_old_cancelled_aggregate_does_not_outvote_live_replacement(self):
        self.assertEqual(github_bus.candidate_ci_status(self.observation())[0], "running")

    def test_completed_replacement_can_prove_success(self):
        observation = self.observation()
        observation["workflowRuns"][1] = self.run_record(2)
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "success")

    def test_new_workflow_must_finish_even_when_all_visible_jobs_passed(self):
        observation = self.observation()
        observation["statusCheckRollup"] = [self.check(2, "Change scope")]
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "running")

    def test_latest_workflow_failure_is_not_masked(self):
        observation = self.observation()
        observation["workflowRuns"][1] = self.run_record(2, conclusion="failure")
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "failure")

    def test_latest_job_failure_is_not_masked_by_successful_run_metadata(self):
        observation = self.observation()
        observation["workflowRuns"][1] = self.run_record(2)
        observation["statusCheckRollup"].append(self.check(2, "unit", conclusion="FAILURE"))
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "failure")

    def test_old_late_starting_aggregate_does_not_select_old_workflow(self):
        observation = self.observation()
        observation["statusCheckRollup"][0]["startedAt"] = "2026-09-10T14:09:00Z"
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "running")

    def test_other_workflow_or_event_or_pr_cannot_be_superseded(self):
        for updates in ({"workflow_id": 8}, {"event": "workflow_dispatch"},
                        {"pull_requests": [{"number": 1917}]}):
            with self.subTest(updates=updates):
                observation = self.observation()
                observation["workflowRuns"][1] = self.run_record(2, **updates)
                self.assertEqual(github_bus.candidate_ci_status(observation)[0], "failure")

    def test_distinct_context_checks_are_not_collapsed_by_same_job_name(self):
        observation = self.observation()
        observation["workflowRuns"] = [self.run_record(1), self.run_record(2, event="workflow_dispatch")]
        observation["statusCheckRollup"][1] = self.check(2, "Smoke acceptance")
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "failure")

    def test_same_run_rerun_uses_latest_attempt_job(self):
        observation = self.observation()
        observation["workflowRuns"][1] = self.run_record(2, run_attempt=2)
        observation["statusCheckRollup"].extend([
            self.check(2, "unit", conclusion="FAILURE", startedAt="2026-09-10T14:02:02Z"),
            self.check(2, "unit", startedAt="2026-09-10T14:03:02Z"),
        ])
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "success")

    def test_missing_or_foreign_provenance_never_proves_pass(self):
        mutations = [lambda o: o.update(workflowRuns=[]),
                     lambda o: o.update(workflowRunLookupFailed=True),
                     lambda o: o["workflowRuns"][1].update(head_sha="b" * 40),
                     lambda o: o["workflowRuns"][1].update(head_branch="other"),
                     lambda o: o["workflowRuns"][1].update(pull_requests=None),
                     lambda o: o["workflowRuns"][1].update(created_at="bad"),
                     lambda o: o["workflowRuns"][1].update(status="completed", conclusion="unknown")]
        for mutate in mutations:
            observation = self.observation()
            mutate(observation)
            with self.subTest(observation=observation):
                self.assertEqual(github_bus.candidate_ci_status(observation)[0], "running")

    def test_non_actions_failure_is_preserved(self):
        observation = self.observation()
        observation["workflowRuns"][1] = self.run_record(2)
        observation["statusCheckRollup"].append({"name": "external", "status": "COMPLETED",
            "conclusion": "FAILURE", "detailsUrl": "https://ci.example.invalid/check/1"})
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "failure")

    def test_metadata_fetch_once_for_actions_and_uses_exact_head(self):
        observation = self.observation()
        runs = observation.pop("workflowRuns")
        with mock.patch.object(github_bus, "gh_json", side_effect=[observation, [{"workflow_runs": runs}]]) as gh:
            result = github_bus.candidate_pr_observation("example/repo", 1916)
        self.assertEqual(result["workflowRuns"], runs)
        self.assertEqual(gh.call_count, 2)
        self.assertEqual(gh.call_args.args[0], ["api", f"repos/example/repo/actions/runs?head_sha={self.HEAD}&per_page=100", "--paginate", "--slurp"])
        with mock.patch.object(github_bus, "gh_json", return_value={"state": "OPEN", "statusCheckRollup": [{"name": "external", "detailsUrl": "https://ci.example.invalid/1"}]}) as gh:
            github_bus.candidate_pr_observation("example/repo", 1916)
        self.assertEqual(gh.call_count, 1)

    def test_unobserved_new_run_still_blocks_old_success(self):
        observation = self.observation()
        observation["statusCheckRollup"] = [self.check(1, "unit")]
        observation["workflowRuns"][0] = self.run_record(1)
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "running")

    def test_cancelled_run_waits_for_a_replacement_without_jobs(self):
        # Reopening a PR starts a second run for the same head. Until its jobs
        # exist, the rollup shows only the cancelled run's jobs.
        observation = self.observation()
        observation["statusCheckRollup"] = [self.check(1, name, conclusion="CANCELLED") for name in ("validate", "db")]
        for status, conclusion, expected in (("queued", None, "running"), ("completed", "success", "success")):
            with self.subTest(status=status):
                observation["workflowRuns"][1] = self.run_record(2, status=status, conclusion=conclusion)
                self.assertEqual(github_bus.candidate_ci_status(observation)[0], expected)
        # A cancellation nothing replaced is still a failure.
        observation["workflowRuns"].pop()
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "failure")

    def test_unobserved_new_run_failure_is_not_masked(self):
        observation = self.observation()
        observation["statusCheckRollup"] = [self.check(1, "unit")]
        observation["workflowRuns"][0] = self.run_record(1)
        observation["workflowRuns"][1] = self.run_record(2, conclusion="failure")
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "failure")

    def test_conflicting_duplicate_metadata_stays_pending(self):
        observation = self.observation()
        observation["workflowRuns"].append(self.run_record(2))
        self.assertEqual(github_bus.candidate_ci_status(observation)[0], "running")

    def test_metadata_lookup_failure_stays_pending(self):
        observation = self.observation()
        observation.pop("workflowRuns")
        with mock.patch.object(github_bus, "gh_json", side_effect=[observation, github_bus.GitHubBusError("unavailable")]):
            result = github_bus.candidate_pr_observation("example/repo", 1916)
        self.assertEqual(github_bus.candidate_ci_status(result)[0], "running")

if __name__ == "__main__":
    unittest.main()


def _full_ci_passed_observation(
    sha: str,
    *,
    repo: str = "ajoe734/pantheon",
    branch: str = "claude/candidate",
    pr_number: int = 7,
    base_branch: str = "dev",
) -> dict:
    run_id = 9001
    url = f"https://github.com/{repo}/actions/runs/{run_id}"
    return {
        "url": f"https://github.com/{repo}/pull/{pr_number}",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": base_branch,
        "headRefName": branch,
        "headRefOid": sha,
        "mergeStateStatus": "CLEAN",
        "mergeCommit": None,
        "changedFiles": ["tools/development-orchestrator/common.py"],
        "workflowRuns": [
            {
                "id": run_id,
                "workflow_id": 100,
                "name": "Repository validation",
                "path": ".github/workflows/repository-validation.yml",
                "event": "pull_request",
                "head_branch": branch,
                "head_sha": sha,
                "pull_requests": [{"number": pr_number, "base": {"ref": base_branch}}],
                "created_at": "2026-12-27T01:00:00Z",
                "status": "completed",
                "conclusion": "success",
                "html_url": url,
            }
        ],
        "statusCheckRollup": [
            {
                "workflowName": "Repository validation",
                "name": job,
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-12-27T01:00:05Z",
                "detailsUrl": f"{url}/job/{idx}",
            }
            for idx, job in enumerate(
                ("validate", "db-migration-lifecycle", "db-repository-tests"), 1
            )
        ],
    }


class PreMergeIntegrationGateTests(unittest.TestCase):
    """A candidate's green CI describes its own head, not where it will land.

    On 2026-08-17 #1461 and #1462 shared no changed file, each merged green 45
    seconds apart, and together broke dev: one's new test called a function
    whose contract the other had changed. Replayed against this gate, the
    candidate is refused with the exact FileNotFoundError that broke dev, while
    a healthy candidate on current dev still reports `Ran 629 tests ... OK`.
    """

    def _task(self) -> dict:
        return {
            "id": "T-1",
            "status": "integrating",
            "candidate_sha": "abc123",
            "reviewed_sha": "abc123",
            "ci_sha": "abc123",
            "ci_status": "success",
        }

    def _run(self, integrates: tuple[bool, str]):
        config = {"paths": {"activity_log": "/dev/null"}, "github_bus": {"repo": "o/r", "auto_merge": {"enabled": True}}}
        status = {"tasks": [self._task()]}
        bus_state = {"tasks": {}}
        with mock.patch.object(github_bus, "integrates_cleanly_with_dev", return_value=integrates), \
             mock.patch.object(github_bus, "candidate_pr_for_task", return_value=7), \
             mock.patch.object(
                 github_bus,
                 "candidate_pr_observation",
                 return_value=_full_ci_passed_observation(
                     "abc123", repo="o/r", pr_number=7, base_branch=github_bus.default_branch(config)
                 ),
             ), \
             mock.patch.object(github_bus, "write_activity_log") as log, \
             mock.patch.object(github_bus, "run_gh") as run_gh:
            github_bus.request_candidate_auto_merge(config, bus_state, status, "o/r")
        return run_gh, log, bus_state

    def test_a_candidate_that_breaks_dev_is_not_merged(self) -> None:
        run_gh, log, _ = self._run((False, "orchestrator suite fails on top of origin/dev"))

        run_gh.assert_not_called()
        kinds = [c.args[1].get("type") for c in log.call_args_list]
        self.assertIn("candidate_premerge_check_failed", kinds)

    def test_a_healthy_candidate_still_merges(self) -> None:
        run_gh, _, _ = self._run((True, "Ran 629 tests in 13.9s on top of origin/dev"))

        self.assertEqual(run_gh.call_args.args[0][:2], ["pr", "merge"])

    def test_a_blocked_candidate_is_reported_once_not_every_tick(self) -> None:
        config = {"paths": {"activity_log": "/dev/null"}, "github_bus": {"repo": "o/r", "auto_merge": {"enabled": True}}}
        status = {"tasks": [self._task()]}
        bus_state = {"tasks": {}}
        with mock.patch.object(github_bus, "integrates_cleanly_with_dev", return_value=(False, "nope")), \
             mock.patch.object(github_bus, "candidate_pr_for_task", return_value=7), \
             mock.patch.object(
                 github_bus,
                 "candidate_pr_observation",
                 return_value=_full_ci_passed_observation(
                     "abc123", repo="o/r", pr_number=7, base_branch=github_bus.default_branch(config)
                 ),
             ), \
             mock.patch.object(github_bus, "write_activity_log") as log, \
             mock.patch.object(github_bus, "run_gh"):
            for _ in range(4):
                github_bus.request_candidate_auto_merge(config, bus_state, status, "o/r")

        failures = [c for c in log.call_args_list
                    if c.args[1].get("type") == "candidate_premerge_check_failed"]
        self.assertEqual(len(failures), 1, "a stuck candidate logged on every tick")

    def test_auto_merge_refuses_a_pr_head_that_drifted_after_review(self) -> None:
        config = {"github_bus": {"repo": "o/r", "auto_merge": {"enabled": True}}}
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=7),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value={"headRefOid": "later-wip"}),
            mock.patch.object(github_bus, "integrates_cleanly_with_dev") as integrates,
            mock.patch.object(github_bus, "write_activity_log") as log,
            mock.patch.object(github_bus, "run_gh") as run_gh,
        ):
            changed = github_bus.request_candidate_auto_merge(
                config, {"tasks": {}}, {"tasks": [self._task()]}, "o/r"
            )

        self.assertFalse(changed)
        integrates.assert_not_called()
        run_gh.assert_not_called()
        self.assertEqual(log.call_args.args[1]["type"], "candidate_auto_merge_deferred")

    def test_the_gate_abstains_when_it_cannot_run(self) -> None:
        """A gate must never be the reason something else fails."""
        allowed, detail = github_bus.integrates_cleanly_with_dev({}, "abc123")

        self.assertTrue(allowed)
        self.assertIn("skipped", detail)


class RealGitPreMergeGateTests(unittest.TestCase):
    """No-mock regression coverage for `integrates_cleanly_with_dev`.

    On 2026-09-28 the gate's own internal `git merge --no-edit` ran this
    repo's commit-msg hook. The auto-generated merge message ("Merge <sha>
    into HEAD") has no Task-ID trailer, so husky rejected it, and the gate
    read that hook rejection back as "candidate does not merge cleanly" --
    a false conflict on a candidate that never touched a conflicting line.
    These tests build a real repo with a real trailer-enforcing commit-msg
    hook and drive the gate against it, asserting on its actual return
    value rather than a mocked one.
    """

    def _run_git(self, cwd: Path, *args: str) -> None:
        result = subprocess.run(
            ["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=30
        )
        self.assertEqual(result.returncode, 0, f"git {args} failed: {result.stderr}")

    def _init_repo(self, repo_root: Path) -> None:
        self._run_git(repo_root, "init", "-q", "-b", "dev")
        self._run_git(repo_root, "config", "user.email", "test@example.com")
        self._run_git(repo_root, "config", "user.name", "Test")
        # The gate runs `python3 -m unittest discover` inside this path; it
        # needs at least one passing test or discovery itself exits nonzero
        # ("NO TESTS RAN"), which would masquerade as a broken candidate.
        orch_dir = repo_root / "tools" / "development-orchestrator"
        orch_dir.mkdir(parents=True)
        (orch_dir / "test_placeholder.py").write_text(
            "import unittest\n\n"
            "class PlaceholderTest(unittest.TestCase):\n"
            "    def test_true(self) -> None:\n"
            "        self.assertTrue(True)\n"
        )
        self._commit(repo_root, "base")

    def _install_trailer_hook(self, repo_root: Path) -> None:
        # Mirrors this repo's real husky commit-msg gate: any commit message
        # missing a `Task-ID:` trailer is rejected.
        hook = repo_root / ".git" / "hooks" / "commit-msg"
        hook.write_text("#!/bin/sh\ngrep -q '^Task-ID:' \"$1\" || exit 1\n")
        hook.chmod(0o755)

    def _commit(self, repo_root: Path, message: str) -> str:
        self._run_git(repo_root, "add", "-A")
        result = subprocess.run(
            ["git", "commit", "-q", "--no-verify", "-m", message],
            cwd=str(repo_root), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, f"commit failed: {result.stderr}")
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(repo_root), capture_output=True, text=True, timeout=30,
        ).stdout.strip()

    def _write(self, repo_root: Path, relpath: str, content: str) -> None:
        target = repo_root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    def _config(self, repo_root: Path) -> dict:
        return {"paths": {"status_file": str(repo_root / "status.json")}}

    def test_hook_rejected_merge_message_is_not_reported_as_a_conflict(self) -> None:
        """dev has advanced since the candidate branched: a real merge commit
        is required, its auto-generated message has no trailer, and the
        commit-msg hook would reject it -- but this is not a conflict."""
        with tempfile.TemporaryDirectory(prefix="premerge-nohook-") as tmp:
            repo_root = Path(tmp)
            self._init_repo(repo_root)
            self._install_trailer_hook(repo_root)

            self._run_git(repo_root, "checkout", "-q", "-b", "candidate")
            self._write(repo_root, "candidate.txt", "candidate change\n")
            candidate_sha = self._commit(repo_root, "candidate change\n\nTask-ID: X\n")

            self._run_git(repo_root, "checkout", "-q", "dev")
            self._write(repo_root, "dev.txt", "dev advances\n")
            self._commit(repo_root, "dev advances\n\nTask-ID: X\n")

            allowed, detail = github_bus.integrates_cleanly_with_dev(
                self._config(repo_root), candidate_sha, integration_ref="dev"
            )

        self.assertTrue(allowed, detail)

    def test_a_real_conflict_is_still_reported(self) -> None:
        """Same hook, but the candidate and dev now edit the same line: this
        must still be refused, so the fix must not have silenced conflict
        detection along with the hook."""
        with tempfile.TemporaryDirectory(prefix="premerge-conflict-") as tmp:
            repo_root = Path(tmp)
            self._init_repo(repo_root)
            self._write(repo_root, "shared.txt", "base\n")
            self._commit(repo_root, "shared base\n\nTask-ID: X\n")
            self._install_trailer_hook(repo_root)

            self._run_git(repo_root, "checkout", "-q", "-b", "candidate")
            self._write(repo_root, "shared.txt", "candidate change\n")
            candidate_sha = self._commit(repo_root, "candidate change\n\nTask-ID: X\n")

            self._run_git(repo_root, "checkout", "-q", "dev")
            self._write(repo_root, "shared.txt", "dev change\n")
            self._commit(repo_root, "dev change\n\nTask-ID: X\n")

            allowed, detail = github_bus.integrates_cleanly_with_dev(
                self._config(repo_root), candidate_sha, integration_ref="dev"
            )

        self.assertFalse(allowed, detail)
        self.assertIn("does not merge", detail)


class FullCiGateAndTriggerTests(DispatchEnvironmentIsolation, unittest.TestCase):
    """Red-first regression suite for explicit full-CI gating and post-approval trigger."""

    REPO = "ajoe734/travel-ai-platform"
    PR_NUMBER = 543
    BRANCH = "antigravity/ci-full-gate-dispatcher-20261227"
    SHA = "1" * 40
    OLD_SHA = "2" * 40
    RV_PATH = ".github/workflows/repository-validation.yml"
    WB_PATH = ".github/workflows/workbench-browser.yml"
    RV_JOBS = ("validate", "db-migration-lifecycle", "db-repository-tests")
    WB_JOBS = ("workbench-browser", "workbench-api-browser")
    BROWSER_DEPENDENCIES = (
        "docs/architecture/oss-inventory/environment.lock",
        "tests/db/full_v1_execution/_helpers.py",
        "tests/full_v1/application/test_thread_capture.py",
    )

    def _config(self, *, bus_state_path: Path | None = None, activity_log_path: Path | None = None,
                status_file: Path | None = None) -> dict:
        paths: dict[str, str] = {}
        if bus_state_path is not None:
            paths["github_bus_state"] = str(bus_state_path)
        if activity_log_path is not None:
            paths["activity_log"] = str(activity_log_path)
        if status_file is not None:
            paths["status_file"] = str(status_file)
        return {
            "paths": paths,
            "github_bus": {
                "enabled": True,
                "repo": self.REPO,
                "default_branch": "dev",
                "poll_interval_seconds": 0,
                "auto_merge": {"enabled": True},
            },
        }

    def _task(self, **overrides) -> dict:
        task = {
            "id": "FULL-GATE-001",
            "status": "integrating",
            "owner": "Antigravity",
            "reviewer": "Codex",
            "candidate_sha": self.SHA,
            "candidate_branch": self.BRANCH,
            "reviewed_sha": self.SHA,
            "ci_sha": self.SHA,
            "ci_status": "success",
            "pr_url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
            "mutates_canonical": True,
        }
        task.update(overrides)
        return task

    def _run(self, run_id: int, workflow_name: str, path: str, **updates) -> dict:
        row = {
            "id": run_id,
            "workflow_id": 100 if workflow_name == "Repository validation" else 200,
            "name": workflow_name,
            "path": path,
            "event": "pull_request",
            "head_branch": self.BRANCH,
            "head_sha": self.SHA,
            "pull_requests": [{"number": self.PR_NUMBER, "base": {"ref": "dev"}}],
            "created_at": f"2026-12-27T01:0{min(run_id % 10, 9)}:00Z",
            "status": "completed",
            "conclusion": "success",
            "html_url": f"https://github.com/{self.REPO}/actions/runs/{run_id}",
        }
        row.update(updates)
        return row

    def _check(self, run_id: int, workflow_name: str, job_name: str, **updates) -> dict:
        row = {
            "workflowName": workflow_name,
            "name": job_name,
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "startedAt": f"2026-12-27T01:0{min(run_id % 10, 9)}:05Z",
            "detailsUrl": f"https://github.com/{self.REPO}/actions/runs/{run_id}/job/{run_id * 10 + 1}",
        }
        row.update(updates)
        return row

    def _full_obs(
        self,
        *,
        include_wb: bool = False,
        changed_files: list[str] | None = None,
        rv_run_updates: dict | None = None,
        wb_run_updates: dict | None = None,
        rv_jobs: tuple[str, ...] = RV_JOBS,
        wb_jobs: tuple[str, ...] = WB_JOBS,
        job_overrides: dict[str, dict] | None = None,
        extra_checks: list[dict] | None = None,
        extra_runs: list[dict] | None = None,
        **obs_updates,
    ) -> dict:
        job_overrides = job_overrides or {}
        runs = [self._run(101, "Repository validation", self.RV_PATH, **(rv_run_updates or {}))]
        checks = [
            self._check(101, "Repository validation", job, **job_overrides.get(job, {}))
            for job in rv_jobs
        ]
        if include_wb:
            runs.append(self._run(201, "Workbench browser", self.WB_PATH, **(wb_run_updates or {})))
            checks.extend(
                self._check(201, "Workbench browser", job, **job_overrides.get(job, {}))
                for job in wb_jobs
            )
        if extra_runs:
            runs.extend(extra_runs)
        if extra_checks:
            checks.extend(extra_checks)
        obs = {
            "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
            "state": "OPEN",
            "isDraft": False,
            "isCrossRepository": False,
            "baseRefName": "dev",
            "headRefName": self.BRANCH,
            "headRefOid": self.SHA,
            "mergeStateStatus": "CLEAN",
            "mergeCommit": None,
            "statusCheckRollup": checks,
            "workflowRuns": runs,
            "changedFiles": list(changed_files) if changed_files is not None else ["tools/development-orchestrator/github_bus.py"],
        }
        obs.update(obs_updates)
        return obs

    def test_owner_repair_needs_the_latest_completed_same_pr_failure(self):
        failed = self._full_obs(rv_run_updates={"conclusion": "failure"}, job_overrides={"validate": {"conclusion": "FAILURE"}})
        task = self._task(status="blocked", ci_status="failure", ci_run_url=failed["workflowRuns"][0]["html_url"])

        def classify(obs, **edits):
            with mock.patch.object(github_bus, "gh_json", side_effect=[obs, [{"workflow_runs": obs["workflowRuns"]}]]):
                return github_bus.confirmed_candidate_failure(self._config(), {**task, **edits})

        job = failed["statusCheckRollup"][0]["detailsUrl"]
        self.assertEqual(classify(failed), job)
        self.assertEqual(classify(failed, ci_run_url=job), job)
        self.assertIsNone(classify(failed, ci_run_url=job.replace("/101/", "/102/")))
        self.assertIsNone(classify(failed, pr_url=task["pr_url"].replace(self.REPO, "other/repo")))
        for key, value in (("state", "MERGED"), ("state", "CLOSED"), ("isDraft", True), ("isCrossRepository", True),
                           ("mergeCommit", {"oid": self.SHA}), ("mergeStateStatus", "DIRTY"), ("headRefOid", self.OLD_SHA),
                           ("headRefName", "other"), ("url", "https://github.com/other/repo/pull/543"),
                           ("baseRefName", "main"), ("workflowRunLookupFailed", True), ("statusCheckRollup", [])):
            with self.subTest(field=key):
                self.assertIsNone(classify({**failed, key: value}))
        for field, value in (("event", "push"), ("head_sha", self.OLD_SHA), ("head_branch", "wrong"),
                             ("pull_requests", [{"number": 544, "base": {"ref": "dev"}}]),
                             ("status", "in_progress"), ("conclusion", "success"), ("conclusion", "cancelled"),
                             ("conclusion", "timed_out"), ("name", f"pr-fast {self.SHA}")):
            with self.subTest(run=field, value=value):
                obs = copy.deepcopy(failed)
                obs["workflowRuns"][0][field] = value
                self.assertIsNone(classify(obs))
        for updates in ({"status": "IN_PROGRESS"}, {"conclusion": "NEUTRAL"}, {"conclusion": "CANCELLED"},
                        {"detailsUrl": job.replace(self.REPO, "other/repo")}, {"name": "unrelated"}):
            obs = copy.deepcopy(failed)
            obs["statusCheckRollup"][0].update(updates)
            self.assertIsNone(classify(obs))
        newer = self._run(102, "Repository validation", self.RV_PATH, status="in_progress", conclusion=None)
        self.assertIsNone(classify({**failed, "workflowRuns": [*failed["workflowRuns"], newer]}))
        self.assertIsNone(classify(self._full_obs(include_wb=True, changed_files=["services/app.py"],
            rv_run_updates={"conclusion": "failure"}, job_overrides={"validate": {"conclusion": "FAILURE"}},
            wb_run_updates={"status": "queued", "conclusion": None})))

    DEV_TIP = "d" * 40

    def _commit(self, sha: str, *parents: str, task: str | None = "FULL-GATE-001", subject: str = "續修") -> dict:
        trailer = f"\n\nLLM-Agent: claude\n\nTask-ID: {task}\n\nReviewer: Codex" if task else ""
        return {"sha": sha, "parents": [{"sha": parent} for parent in parents], "commit": {"message": subject + trailer}}

    def _successor_world(self, *commits: dict, job_updates: dict | None = None, **run_updates) -> dict:
        """候選 A 的完整 CI 失敗，同一 PR 已推進到 B。測試逐項改動 GitHub 回傳的資料。"""
        commits = commits or (self._commit("b" * 40, self.SHA),)
        head = commits[-1]["sha"]
        run = self._run(101, "Repository validation", self.RV_PATH, name=f"pr-full {self.SHA}",
                        **{"conclusion": "failure", "run_attempt": 1, **run_updates})
        jobs = [{
            "run_id": run["id"], "run_attempt": 1, "head_sha": self.SHA, "workflow_name": run["name"], "name": name,
            "status": "completed", "conclusion": "failure" if name == "validate" else "success",
            "started_at": "2026-12-27T01:01:05Z", "html_url": f"{run['html_url']}/job/{1010 + index}",
        } for index, name in enumerate(self.RV_JOBS)]
        jobs[0].update(job_updates or {})
        # 新 head 的快速檢查正在執行，不能影響舊候選的判定。
        fast = self._run(301, "Repository validation", self.RV_PATH, name=f"pr-fast {head}", head_sha=head,
                         status="in_progress", conclusion=None)
        return {
            "pr": self._full_obs(headRefOid=head, statusCheckRollup=[
                self._check(301, "Repository validation", "validate-fast", status="IN_PROGRESS", conclusion="")],
                workflowRuns=None),
            "compare": [{"status": "ahead", "behind_by": 0, "ahead_by": len(commits), "total_commits": len(commits),
                         "base_commit": {"sha": self.SHA}, "merge_base_commit": {"sha": self.SHA},
                         "commits": list(commits)}],
            "landed": {"status": "ahead", "behind_by": 0, "base_commit": {"sha": self.DEV_TIP},
                       "merge_base_commit": {"sha": self.DEV_TIP}},
            "files": [{"filename": "tools/development-orchestrator/github_bus.py"}],
            "runs": {self.SHA: [run], head: [fast]},
            "jobs": {run["id"]: [{"total_count": len(jobs), "jobs": jobs}]},
        }

    def _successor_reply(self, world: dict, args: list[str]):
        if args[:2] == ["pr", "view"]:
            return copy.deepcopy({key: value for key, value in world["pr"].items() if key != "workflowRuns"})
        url = args[1]
        head = world["pr"]["headRefOid"]
        if "/actions/runs?" in url:
            return copy.deepcopy([{"workflow_runs": world["runs"][url.split("head_sha=")[1].split("&")[0]]}])
        if "/jobs?" in url:
            return copy.deepcopy(world["jobs"][int(url.split("/runs/")[1].split("/")[0])])
        for route, reply in ((f"{self.SHA}...{head}", world["compare"]), (f"dev...{self.SHA}", {"files": world["files"]}),
                             (f"{self.DEV_TIP}...dev", world["landed"])):
            if f"/compare/{route}?" in url:
                return copy.deepcopy(reply)
        self.fail(f"Unexpected gh_json call: {args}")

    def _classify_successor(self, world: dict, **edits) -> str | None:
        """拒絕可以是 None，也可以是查詢錯誤。兩者在 ai_status 都不會寫入。"""
        url = f"https://github.com/{self.REPO}/actions/runs/101"
        identity = {**self._task(ci_run_url=url), "task_id": "FULL-GATE-001", **edits}
        with (mock.patch.object(github_bus, "gh_json", side_effect=lambda args: self._successor_reply(world, args)),
              mock.patch.object(github_bus, "run_gh") as writes):
            try:
                return github_bus.confirmed_candidate_failure(self._config(), identity)
            except github_bus.GitHubBusError:
                return None
            finally:
                writes.assert_not_called()

    def test_owner_repair_after_push_uses_the_reviewed_candidates_own_failure(self):
        job = f"https://github.com/{self.REPO}/actions/runs/101/job/1010"
        self.assertEqual(self._classify_successor(self._successor_world()), job)
        self.assertEqual(self._classify_successor(self._successor_world(), ci_run_url=job), job)
        middle, last = "b" * 40, "c" * 40
        world = self._successor_world(self._commit(middle, self.SHA), self._commit(last, middle))
        self.assertEqual(self._classify_successor(world), job)
        # compare 分頁時要合併全部頁面。
        first = world["compare"][0]
        world["compare"] = [{**first, "commits": first["commits"][:1]}, {**first, "commits": first["commits"][1:]}]
        self.assertEqual(self._classify_successor(world), job)
        # 推送新提交會取消舊候選的快速檢查，它不屬於完整 CI。
        for updates in ({"conclusion": "cancelled"}, {"status": "in_progress", "conclusion": None}):
            with self.subTest(old_fast=updates):
                world = self._successor_world()
                world["runs"][self.SHA].append(self._run(100, "Repository validation", self.RV_PATH,
                                                         name=f"pr-fast {self.SHA}", **updates))
                self.assertEqual(self._classify_successor(world), job)
        # 新 head 的檢查、執行查詢與合併狀態都不是舊候選的證據。
        for key, value in (("statusCheckRollup", []), ("mergeStateStatus", "DIRTY"), ("mergeStateStatus", "BLOCKED"),
                           ("statusCheckRollup", [self._check(301, "Repository validation", "validate-fast",
                                                              conclusion="FAILURE")])):
            with self.subTest(new_head=key):
                world = self._successor_world()
                world["pr"][key] = value
                self.assertEqual(self._classify_successor(world), job)

    def test_owner_repair_after_push_relation_and_old_result_matrix(self):
        head = "b" * 40
        job = f"https://github.com/{self.REPO}/actions/runs/101/job/1010"
        results = {
            "failure": {},
            "cancelled": {"conclusion": "cancelled", "job_updates": {"conclusion": "cancelled"}},
            "timed_out": {"conclusion": "timed_out", "job_updates": {"conclusion": "timed_out"}},
            "running": {"status": "in_progress", "conclusion": None,
                        "job_updates": {"status": "in_progress", "conclusion": None}},
        }
        for relation in ("same_head", "successor", "diverged", "behind", "foreign_commit"):
            for result, updates in results.items():
                with self.subTest(relation=relation, result=result):
                    world = self._successor_world(**updates)
                    if relation == "same_head":
                        world["pr"].update(headRefOid=self.SHA, statusCheckRollup=[
                            self._check(101, "Repository validation", row["name"], status=row["status"].upper(),
                                        conclusion=str(row["conclusion"] or "").upper(), detailsUrl=row["html_url"])
                            for row in world["jobs"][101][0]["jobs"]])
                    elif relation == "diverged":
                        world["compare"][0].update(status="diverged", behind_by=1, merge_base_commit={"sha": "e" * 40})
                    elif relation == "behind":
                        world["compare"][0].update(status="behind", ahead_by=0, behind_by=1, total_commits=0,
                                                   commits=[], merge_base_commit={"sha": head})
                    elif relation == "foreign_commit":
                        world["compare"][0]["commits"] = [self._commit(head, self.SHA, task="OTHER-CARD")]
                    allowed = result == "failure" and relation in ("same_head", "successor")
                    self.assertEqual(self._classify_successor(world), job if allowed else None)

    def test_owner_repair_after_push_needs_one_matching_task_id_on_every_commit(self):
        head, middle = "c" * 40, "b" * 40
        for name, message in (
            ("missing", "續修"), ("repeated", "續修\n\nTask-ID: FULL-GATE-001\nTask-ID: FULL-GATE-001"),
            ("mixed", "續修\n\nTask-ID: FULL-GATE-001\nTask-ID: OTHER"),
            ("mixed_case", "續修\n\nTask-ID: FULL-GATE-001\n  task-id : OTHER"),
            ("list", "續修\n\nTask-ID: FULL-GATE-001, OTHER"), ("suffix", "續修\n\nTask-ID: FULL-GATE-001-UNBLOCK"),
            ("wip_other", "wip(OTHER): anchor\n\nTask-ID: OTHER"),
            ("subject_only", "wip(FULL-GATE-001): anchor"),
        ):
            for position in (0, 1):
                with self.subTest(message=name, position=position):
                    commits = [self._commit(middle, self.SHA), self._commit(head, middle)]
                    commits[position]["commit"]["message"] = message
                    self.assertIsNone(self._classify_successor(self._successor_world(*commits)))
        self.assertIsNone(self._classify_successor(self._successor_world(), task_id=None))

    def test_owner_repair_after_push_accepts_only_verified_dev_syncs(self):
        head, own, landed = "c" * 40, "b" * 40, self._commit(self.DEV_TIP, "e" * 40, task="OTHER-CARD")
        job = f"https://github.com/{self.REPO}/actions/runs/101/job/1010"

        def world(**merge):
            return self._successor_world(self._commit(own, self.SHA), landed, self._commit(head, own, self.DEV_TIP, **merge))

        default = f"Merge remote-tracking branch 'origin/dev' into {self.BRANCH}"
        for merge in ({}, {"task": None, "subject": default},
                      {"task": None, "subject": f"Merge branch 'dev' into {self.BRANCH}"}):
            with self.subTest(accepted=merge):
                self.assertEqual(self._classify_successor(world(**merge)), job)
        for merge in ({"task": "OTHER-CARD"}, {"task": "OTHER-CARD", "subject": default},
                      {"task": None, "subject": "merge(FULL-GATE-001): 同步 dev"},
                      {"task": None, "subject": "Merge remote-tracking branch 'origin/other' into " + self.BRANCH},
                      {"task": None, "subject": f"Merge origin/dev into {self.BRANCH}"},
                      {"task": None, "subject": default + "-other"}):
            with self.subTest(refused=merge):
                self.assertIsNone(self._classify_successor(world(**merge)))
        # 沒有併入 dev 的分支不是同步，即使合併訊息符合。
        for updates in ({"status": "diverged", "behind_by": 1, "merge_base_commit": {"sha": "e" * 40}},
                        {"status": "behind", "behind_by": 1}, {"merge_base_commit": None}, {"base_commit": {"sha": own}}):
            with self.subTest(landed=updates):
                case = world(task=None, subject=default)
                case["landed"].update(updates)
                self.assertIsNone(self._classify_successor(case))
        for name, commits in (
            ("reversed_parents", [landed, self._commit(head, self.DEV_TIP, self.SHA)]),
            ("octopus", [landed, self._commit(head, self.SHA, self.DEV_TIP, "e" * 40)]),
            ("hidden_commit", [self._commit("f" * 40, "e" * 40, task="OTHER"), self._commit(head, self.SHA)]),
        ):
            with self.subTest(graph=name):
                self.assertIsNone(self._classify_successor(self._successor_world(*commits)))

    def test_owner_repair_after_push_refuses_incomplete_or_changed_evidence(self):
        head = "b" * 40
        for updates in ({"total_commits": 2}, {"total_commits": None}, {"base_commit": {"sha": self.OLD_SHA}},
                        {"base_commit": None}, {"merge_base_commit": None}, {"behind_by": None}, {"commits": None},
                        {"commits": []}, {"commits": [{"sha": head}]}, {"status": "identical"},
                        {"commits": [self._commit("f" * 40, self.SHA)]},
                        {"commits": [self._commit(head, self.OLD_SHA)]}):
            with self.subTest(compare=updates):
                world = self._successor_world()
                world["compare"][0].update(updates)
                self.assertIsNone(self._classify_successor(world))
        for compare in (None, [], {}, [None]):
            self.assertIsNone(self._classify_successor({**self._successor_world(), "compare": compare}))
        for key, value in (("state", "CLOSED"), ("isDraft", True), ("isCrossRepository", True), ("headRefName", "other"),
                           ("baseRefName", "main"), ("mergeCommit", {"oid": head}), ("headRefOid", ""),
                           ("url", "https://github.com/other/repo/pull/543")):
            with self.subTest(source=key):
                world = self._successor_world()
                world["pr"][key] = value
                self.assertIsNone(self._classify_successor(world))
        for updates in ({"conclusion": "success"}, {"event": "push"}, {"head_sha": self.OLD_SHA}, {"head_branch": "wrong"},
                        {"name": f"pr-fast {self.SHA}"}, {"path": self.WB_PATH}, {"run_attempt": 2}, {"run_attempt": None},
                        {"pull_requests": [{"number": 544, "base": {"ref": "dev"}}]}):
            with self.subTest(run=updates):
                world = self._successor_world()
                world["runs"][self.SHA][0].update(updates)
                self.assertIsNone(self._classify_successor(world))
        for updates in ({"head_sha": head}, {"run_id": 102}, {"run_attempt": 2}, {"workflow_name": "Other"},
                        {"name": "unrelated"}, {"conclusion": "skipped"}, {"conclusion": "success"},
                        {"html_url": "https://github.com/other/repo/actions/runs/101/job/1010"}):
            with self.subTest(job=updates):
                self.assertIsNone(self._classify_successor(self._successor_world(job_updates=updates)))
        for name, edit in (
            ("job_page_missing", lambda w: w["jobs"][101][0].update(total_count=4)),
            ("no_jobs", lambda w: w["jobs"][101][0].update(total_count=0, jobs=[])),
            ("invalid_jobs", lambda w: w["jobs"].update({101: [{}]})),
            ("no_runs", lambda w: w["runs"].update({self.SHA: []})),
            ("no_files", lambda w: w.update(files=[])),
            ("files_truncated", lambda w: w.update(files=[{"filename": f"docs/{i}.md"} for i in range(300)])),
            ("browser_required_but_missing", lambda w: w.update(files=[{"filename": "services/app.py"}])),
            ("browser_renamed_away", lambda w: w.update(
                files=[{"filename": "docs/app.md", "previous_filename": "services/app.py"}])),
        ):
            with self.subTest(evidence=name):
                world = self._successor_world()
                edit(world)
                self.assertIsNone(self._classify_successor(world))
        url = f"https://github.com/{self.REPO}/actions/runs/102"
        self.assertIsNone(self._classify_successor(self._successor_world(), ci_run_url=url))

    def test_owner_repair_after_push_reads_the_latest_full_run_of_the_candidate(self):
        world = self._successor_world()
        run, page = world["runs"][self.SHA][0], world["jobs"][101][0]
        world["runs"][self.SHA].append({**run, "id": 102, "created_at": "2026-12-27T01:02:00Z",
                                       "html_url": run["html_url"].replace("101", "102")})
        world["jobs"][102] = [{**page, "jobs": [{**job, "run_id": 102, "html_url": job["html_url"].replace("/101/", "/102/")}
                                              for job in page["jobs"]]}]
        newer = f"https://github.com/{self.REPO}/actions/runs/102"
        # 較新一輪也失敗時，看板須指向該輪。舊網址不再成立。
        self.assertEqual(self._classify_successor(world, ci_run_url=newer), newer + "/job/1010")
        self.assertIsNone(self._classify_successor(world))
        # 已被取代且尚未建立工作的取消輪，不影響最新失敗。
        run.update(conclusion="cancelled")
        world["jobs"][101] = [{"total_count": 0, "jobs": []}]
        self.assertEqual(self._classify_successor(world, ci_run_url=newer), newer + "/job/1010")
        world["runs"][self.SHA][1].update(status="in_progress", conclusion=None)
        self.assertIsNone(self._classify_successor(world, ci_run_url=newer))

    def _try_auto_merge(self, obs: dict, *, task: dict | None = None, bus_state: dict | None = None,
                        file_rows: list[dict] | None = None,
                        changed_files_exc: Exception | None = None) -> tuple[bool, mock.Mock, list[dict]]:
        task = task or self._task()
        bus_state = bus_state if bus_state is not None else {"tasks": {}}
        config = self._config()
        logged: list[dict] = []
        if file_rows is not None:
            obs = {**obs, "changedFiles": len(file_rows)}

        def fake_gh_json(args: list[str]):
            if args[:2] == ["pr", "view"] and "changedFiles" in args:
                if changed_files_exc is not None:
                    raise changed_files_exc
                return {"changedFiles": len(file_rows) if file_rows is not None else len(obs.get("changedFiles", []))}
            if args[0] == "api" and f"/pulls/{self.PR_NUMBER}/files" in args[1]:
                if changed_files_exc is not None:
                    raise changed_files_exc
                if file_rows is not None:
                    return [file_rows]
                return [{"filename": name} for name in obs.get("changedFiles", [])]
            if args[0] == "api" and "/actions/runs?" in args[1]:
                return [{"workflow_runs": obs.get("workflowRuns", [])}]
            self.fail(f"Unexpected gh_json call: {args}")

        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
            mock.patch.object(github_bus, "gh_json", side_effect=fake_gh_json),
            mock.patch.object(github_bus, "integrates_cleanly_with_dev", return_value=(True, "ok")),
            mock.patch.object(github_bus, "write_activity_log", side_effect=lambda _cfg, entry: logged.append(entry)),
            mock.patch.object(github_bus, "run_gh") as run_gh,
        ):
            changed = github_bus.request_candidate_auto_merge(
                config, bus_state, {"tasks": [task]}, self.REPO
            )
        return changed, run_gh, logged

    def test_fast_check_only_does_not_merge_or_reconcile_success(self) -> None:
        obs = {
            "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
            "state": "OPEN",
            "baseRefName": "dev",
            "headRefName": self.BRANCH,
            "headRefOid": self.SHA,
            "mergeStateStatus": "CLEAN",
            "mergeCommit": None,
            "statusCheckRollup": [self._check(301, "Fast validation", "fast-validate")],
            "workflowRuns": [self._run(301, "Fast validation", ".github/workflows/fast-validation.yml", workflow_id=300)],
            "changedFiles": ["tools/development-orchestrator/github_bus.py"],
        }
        changed, run_gh, _ = self._try_auto_merge(obs)
        self.assertFalse(changed)
        run_gh.assert_not_called()

        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "run_ai_status") as run_ai_status,
        ):
            github_bus.reconcile_candidate_lifecycle(
                self._config(), {"tasks": {}}, {"tasks": [self._task(ci_status="queued")]}, self.REPO
            )
        if run_ai_status.called:
            self.assertNotEqual(
                run_ai_status.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                "success",
            )
        else:
            self.fail("Expected approved integrating task to reconcile fast-check-only away from success or wait")

    def test_full_check_not_triggered_does_not_merge(self) -> None:
        obs = {
            "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
            "state": "OPEN",
            "baseRefName": "dev",
            "headRefName": self.BRANCH,
            "headRefOid": self.SHA,
            "mergeStateStatus": "CLEAN",
            "mergeCommit": None,
            "statusCheckRollup": [],
            "workflowRuns": [],
            "changedFiles": ["tools/development-orchestrator/github_bus.py"],
        }
        changed, run_gh, _ = self._try_auto_merge(obs)
        self.assertFalse(changed)
        run_gh.assert_not_called()

    def test_skipped_or_neutral_workflow_and_job_do_not_merge(self) -> None:
        cases = (
            ("rv_workflow_skipped", self._full_obs(rv_run_updates={"conclusion": "skipped"})),
            ("rv_workflow_neutral", self._full_obs(rv_run_updates={"conclusion": "neutral"})),
            ("rv_job_skipped", self._full_obs(job_overrides={"db-repository-tests": {"conclusion": "SKIPPED"}})),
            ("rv_job_neutral", self._full_obs(job_overrides={"validate": {"conclusion": "NEUTRAL"}})),
        )
        for label, obs in cases:
            with self.subTest(case=label):
                changed, run_gh, _ = self._try_auto_merge(obs)
                self.assertFalse(changed, label)
                run_gh.assert_not_called()

    def test_cancelled_workflow_or_job_does_not_merge(self) -> None:
        cases = (
            ("rv_workflow_cancelled", self._full_obs(rv_run_updates={"conclusion": "cancelled"})),
            ("rv_job_cancelled", self._full_obs(job_overrides={"db-migration-lifecycle": {"conclusion": "CANCELLED"}})),
            (
                "wb_workflow_cancelled",
                self._full_obs(
                    include_wb=True,
                    changed_files=["services/api/main.py"],
                    wb_run_updates={"conclusion": "cancelled"},
                ),
            ),
        )
        for label, obs in cases:
            with self.subTest(case=label):
                changed, run_gh, _ = self._try_auto_merge(obs)
                self.assertFalse(changed, label)
                run_gh.assert_not_called()

    def test_missing_any_required_job_does_not_merge(self) -> None:
        cases = (
            ("missing_db_repo_tests", self._full_obs(rv_jobs=("validate", "db-migration-lifecycle"))),
            ("missing_validate", self._full_obs(rv_jobs=("db-migration-lifecycle", "db-repository-tests"))),
            (
                "missing_workbench_workflow_for_service_change",
                self._full_obs(include_wb=False, changed_files=["services/api/main.py"]),
            ),
            (
                "missing_workbench_api_browser_job",
                self._full_obs(
                    include_wb=True,
                    changed_files=["services/api/main.py"],
                    wb_jobs=("workbench-browser",),
                ),
            ),
        )
        for label, obs in cases:
            with self.subTest(case=label):
                changed, run_gh, _ = self._try_auto_merge(obs)
                self.assertFalse(changed, label)
                run_gh.assert_not_called()

    def test_version_event_branch_or_pr_mismatch_does_not_merge(self) -> None:
        cases = (
            ("workflow_wrong_head_sha", self._full_obs(rv_run_updates={"head_sha": self.OLD_SHA})),
            ("workflow_push_event", self._full_obs(rv_run_updates={"event": "push"})),
            ("workflow_wrong_pr_number", self._full_obs(rv_run_updates={"pull_requests": [{"number": 999}]})),
            ("workflow_wrong_branch", self._full_obs(rv_run_updates={"head_branch": "other/branch"})),
            ("pr_head_oid_mismatch", self._full_obs(headRefOid=self.OLD_SHA)),
        )
        for label, obs in cases:
            with self.subTest(case=label):
                changed, run_gh, _ = self._try_auto_merge(obs)
                self.assertFalse(changed, label)
                run_gh.assert_not_called()

    def test_lookup_failure_does_not_merge(self) -> None:
        obs = self._full_obs(workflowRunLookupFailed=True)
        changed, run_gh, _ = self._try_auto_merge(obs)
        self.assertFalse(changed)
        run_gh.assert_not_called()

        obs_without_files = self._full_obs()
        obs_without_files.pop("changedFiles")
        changed, run_gh, _ = self._try_auto_merge(
            obs_without_files,
            changed_files_exc=github_bus.GitHubBusError("GitHub API unavailable"),
        )
        self.assertFalse(changed)
        run_gh.assert_not_called()

    def test_workbench_browser_not_required_is_explicitly_recorded(self) -> None:
        bus_state = {"tasks": {}}
        tools = ["tools/development-orchestrator/github_bus.py", "scripts/full_v1_inventory.py"]
        obs = self._full_obs(changed_files=tools)
        changed, run_gh, logged = self._try_auto_merge(obs, bus_state=bus_state)
        self.assertTrue(changed)
        run_gh.assert_called_once()
        gate = bus_state["tasks"]["FULL-GATE-001"]["full_ci_gate"]
        wb = next(item for item in gate["workflows"] if item["workflow"] == "Workbench browser")
        self.assertEqual(wb["required"], False)
        self.assertEqual(wb["reason"], "no_matching_paths")
        self.assertEqual(wb["checked_files_count"], len(tools))
        self.assertEqual(logged[-1]["type"], "candidate_auto_merge_requested")

    def test_browser_api_dependencies_require_both_workbench_jobs(self) -> None:
        for path in self.BROWSER_DEPENDENCIES:
            for name, reason, kwargs in (
                ("missing", "missing_workflow_run", {}),
                ("no_jobs", "missing_required_jobs", {"include_wb": True, "wb_jobs": ()}),
                ("client_only", "missing_required_jobs", {"include_wb": True, "wb_jobs": ("workbench-browser",)}),
                ("api_only", "missing_required_jobs", {"include_wb": True, "wb_jobs": ("workbench-api-browser",)}),
                ("old_sha", "missing_workflow_run", {"include_wb": True, "wb_run_updates": {"head_sha": self.OLD_SHA}}),
            ):
                with self.subTest(path=path, case=name):
                    obs = self._full_obs(changed_files=[path], **kwargs)
                    changed, run_gh, logged = self._try_auto_merge(obs)
                    self.assertFalse(changed)
                    run_gh.assert_not_called()
                    self.assertEqual(logged[-1]["reason"], reason)
            with self.subTest(path=path, case="complete"):
                obs = self._full_obs(changed_files=[path], include_wb=True)
                state = {"tasks": {}}
                changed, run_gh, _ = self._try_auto_merge(obs, bus_state=state)
                self.assertTrue(changed)
                run_gh.assert_called_once_with([
                    "pr", "merge", str(self.PR_NUMBER), "--repo", self.REPO, "--auto", "--squash",
                    "--match-head-commit", self.SHA,
                ])
                changed, run_gh, _ = self._try_auto_merge(obs, bus_state=json.loads(json.dumps(state)))
                self.assertFalse(changed)
                run_gh.assert_not_called()

    def test_browser_dependencies_reject_failed_or_skipped_jobs(self) -> None:
        for path in self.BROWSER_DEPENDENCIES:
            for job in self.WB_JOBS:
                for conclusion, reason in (("FAILURE", "job_failed"), ("SKIPPED", "job_skipped_or_neutral")):
                    with self.subTest(path=path, job=job, conclusion=conclusion):
                        obs = self._full_obs(changed_files=[path], include_wb=True,
                                             job_overrides={job: {"conclusion": conclusion}})
                        changed, run_gh, logged = self._try_auto_merge(obs)
                        self.assertFalse(changed)
                        run_gh.assert_not_called()
                        self.assertEqual(logged[-1]["reason"], reason)

    def test_renamed_file_from_workbench_path_requires_workbench_browser(self) -> None:
        for path in ("services/old.py", *self.BROWSER_DEPENDENCIES):
            for old, new in ((path, "docs/moved.md"), ("docs/moved.md", path)):
                with self.subTest(old=old, new=new):
                    self._assert_browser_required(
                        [{"status": "renamed", "filename": new, "previous_filename": old}], [path]
                    )

    def _assert_browser_required(self, rows: list[dict], matched: list[str]) -> None:
        state = {"tasks": {}}
        changed, run_gh, _ = self._try_auto_merge(self._full_obs(), bus_state=state, file_rows=rows)
        self.assertFalse(changed)
        run_gh.assert_not_called()
        gate = state["tasks"]["FULL-GATE-001"]["full_ci_gate"]
        self.assertFalse(gate["lookup_failed"])
        self.assertEqual(gate["reason"], "missing_workflow_run")
        wb = next(item for item in gate["workflows"] if item["path"] == self.WB_PATH)
        self.assertEqual(wb["matched_files"], matched)

    def test_new_nested_helpers_and_mixed_changes_require_browser(self) -> None:
        tool = {"status": "modified", "filename": "tools/development-orchestrator/github_bus.py"}
        for path in ("tests/db/new/fixtures/helper.py", "tests/full_v1/new/fixtures/helper.py"):
            with self.subTest(added=path):
                self._assert_browser_required([{"status": "added", "filename": path}], [path])
        for path in (*self.BROWSER_DEPENDENCIES, "scripts/full_v1_recovery.py", "scripts/ragflow_holdout.py"):
            with self.subTest(modified=path):
                self._assert_browser_required([tool, {"status": "modified", "filename": path}], [path])

    def test_contracts_read_when_importing_api_fixture_require_browser(self) -> None:
        for path in (
            "specs/domain/case.schema.json",
            "specs/domain/common/money.schema.json",
            "specs/domain/error-codes.json",
            "specs/full_v1/voice/gateway/media-event.schema.json",
            "specs/workbench/service-revision.schema.json",
        ):
            with self.subTest(path=path):
                self._assert_browser_required([{"status": "modified", "filename": path}], [path])

    def test_manifest_matches_repository_workflow_files(self) -> None:
        import re

        repo_root = Path(__file__).resolve().parents[2]
        rv_text = (repo_root / self.RV_PATH).read_text(encoding="utf-8")
        wb_text = (repo_root / self.WB_PATH).read_text(encoding="utf-8")

        def parse_jobs(text: str) -> list[str]:
            in_jobs = False
            jobs: list[str] = []
            for line in text.splitlines():
                if line == "jobs:":
                    in_jobs = True
                    continue
                if in_jobs:
                    if line and not line.startswith(" ") and not line.startswith("#"):
                        break
                    match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
                    if match:
                        jobs.append(match.group(1))
            return jobs

        def parse_paths(text: str) -> list[str]:
            in_paths = False
            paths: list[str] = []
            for line in text.splitlines():
                if re.match(r"^\s+paths:\s*&paths\s*$", line):
                    in_paths = True
                    continue
                if in_paths:
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    if stripped.startswith("- "):
                        paths.append(stripped[2:].strip().strip("'\""))
                    else:
                        break
            return paths

        gate = github_bus.DEFAULT_FULL_CI_GATE
        by_name = {item["workflow"]: item for item in gate["workflows"]}
        self.assertEqual(by_name["Repository validation"]["required_jobs"], parse_jobs(rv_text))
        self.assertEqual(by_name["Workbench browser"]["required_jobs"], parse_jobs(wb_text))
        self.assertEqual(by_name["Workbench browser"]["paths"], parse_paths(wb_text))
        example = Path(__file__).resolve().parent / "config/config.example.json"
        config = json.loads(example.read_text(encoding="utf-8"))
        self.assertNotIn("workflows", config["github_bus"]["full_ci_gate"])
        effective = github_bus.full_ci_gate_settings(config)
        self.assertEqual(effective["workflows"], gate["workflows"])

    def test_nonempty_custom_workflows_replace_defaults(self) -> None:
        config = self._config()
        workflows = github_bus.full_ci_gate_settings(config)["workflows"]
        browser = next(item for item in workflows if item["path"] == self.WB_PATH)
        browser["paths"] = ["custom/**"]
        config["github_bus"]["full_ci_gate"] = {"workflows": workflows}

        def evaluate(path):
            return github_bus.evaluate_full_ci_gate(
                config, self.REPO, self.PR_NUMBER, self.SHA, self._full_obs(changed_files=[path])
            )

        self.assertTrue(evaluate(self.BROWSER_DEPENDENCIES[0])["satisfied"])
        self.assertEqual(evaluate("custom/helper.py")["reason"], "missing_workflow_run")
        config["github_bus"]["full_ci_gate"]["workflows"] = []
        self.assertEqual(evaluate(self.BROWSER_DEPENDENCIES[0])["reason"], "missing_workflow_run")
        self.assertTrue(evaluate("custom/helper.py")["satisfied"])

    def test_fast_run_on_same_workflow_still_triggers_full_once(self) -> None:
        # 已有快速工作且兩個 DB 工作都略過。不能把它算成完整工作已出現。
        obs = self._full_obs(
            rv_run_updates={"display_title": f"pr-fast {self.SHA}"},
            rv_jobs=("validate-fast", *self.RV_JOBS[1:]),
            job_overrides={job: {"conclusion": "SKIPPED"} for job in self.RV_JOBS[1:]},
        )
        self.assertFalse(self._try_auto_merge(obs)[0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "events.jsonl")
            state = github_bus.load_bus_state(config)
            status = {"tasks": [self._task()]}
            with (
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh", return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({"labels": []}), "")) as gh,
            ):
                github_bus.trigger_candidate_full_ci(config, state, status, self.REPO)
                github_bus.trigger_candidate_full_ci(config, github_bus.load_bus_state(config), status, self.REPO)
            sent = [call.args[0] for call in gh.call_args_list if "--add-label" in call.args[0]]
            self.assertEqual(sent, [["pr", "edit", str(self.PR_NUMBER), "--repo", self.REPO, "--add-label", "ci-full"]])

    def test_unrelated_label_does_not_replace_full_review_or_fast_failure(self) -> None:
        # 新增無關標籤可能產生兩個沒有執行任何工作的 run，不能蓋過同版原結果。
        later = [
            self._run(102, "Repository validation", self.RV_PATH, display_title=f"pr-label-only {self.SHA}"),
            self._run(202, "Workbench browser", self.WB_PATH, display_title=f"pr-label-only {self.SHA}"),
        ]
        skipped = [self._check(r["id"], r["name"], job, conclusion="SKIPPED")
                   for r, jobs in zip(later, (self.RV_JOBS, self.WB_JOBS)) for job in jobs]
        obs = self._full_obs(include_wb=True, changed_files=["clients/full_v1/forms.mjs"],
                             extra_runs=later, extra_checks=skipped)
        self.assertTrue(self._try_auto_merge(obs)[0])
        obs["workflowRuns"].append(self._run(100, "Repository validation", self.RV_PATH,
                                            display_title=f"pr-fast {self.SHA}", conclusion="failure"))
        obs["statusCheckRollup"].append(self._check(100, "Repository validation", "validate-fast",
                                                   conclusion="FAILURE"))
        self.assertEqual(github_bus.candidate_ci_status(obs)[0], "failure")
        self.assertFalse(self._try_auto_merge(obs)[0])

    def test_non_full_marker_must_match_version_and_workflow(self) -> None:
        for title in (None, "pr-fast", f"pr-fast {self.OLD_SHA}", f"pr-fast {self.SHA} extra"):
            with self.subTest(title=title):
                obs = self._full_obs(rv_run_updates={"display_title": title})
                self.assertTrue(self._try_auto_merge(obs)[0])
        obs = self._full_obs(rv_run_updates={"display_title": f"pr-fast {self.SHA}"})
        self.assertFalse(self._try_auto_merge(obs)[0])

    def test_same_workflow_fast_sync_reconcile_trigger_replay_restart_and_sha_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_path = root / "ai-status.json"
            log_path = root / "ai-activity-log.jsonl"
            bus_state_path = root / "github-bus-state.json"
            config = self._config(bus_state_path=bus_state_path, activity_log_path=log_path, status_file=board_path)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)

            def commit(msg: str) -> str:
                subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                     "commit", "-q", "--allow-empty", "--no-verify", "-m", msg],
                    cwd=root, check=True,
                )
                return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True).stdout.strip()

            sha_v1 = commit("v1")
            sha_v2 = commit("v2")
            pr_url = f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}"
            board_path.write_text(json.dumps({
                "sprint": "test", "objective": "same workflow fast then full", "handoffs": [], "blockers": [],
                "tasks": [{
                    "id": "SAME-WF-E2E", "title": "Same WF", "phase": "Tooling", "status": "in_progress",
                    "owner": "Antigravity", "reviewer": "Claude", "depends_on": [], "artifacts": [],
                    "next": "working", "last_update": "2026-12-27T01:00:00Z",
                    "mutates_canonical": True, "candidate_lifecycle_version": 1,
                }],
            }))

            def cmd(name: str, *args: str, actor: str, **env: str) -> None:
                res = run_task_board_command(config, name, ["SAME-WF-E2E", *args], environ={"AI_NAME": actor, **env})
                self.assertTrue(res.ok, res.error)

            def task() -> dict:
                return json.loads(board_path.read_text())["tasks"][0]

            cmd("handoff", "Claude", "Fast check green", actor="Antigravity",
                CANDIDATE_SHA=sha_v1, CANDIDATE_BRANCH=self.BRANCH, PR_URL=pr_url)
            cmd("approve", "Reviewed v1", actor="Claude", REVIEWED_SHA=sha_v1)

            current_obs = {
                "url": pr_url, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                "baseRefName": "dev", "headRefName": self.BRANCH, "headRefOid": sha_v1,
                "mergeStateStatus": "CLEAN", "mergeCommit": None, "changedFiles": 1,
                "statusCheckRollup": [
                    self._check(101, "Repository validation", "validate-fast"),
                    self._check(101, "Repository validation", "db-migration-lifecycle", conclusion="SKIPPED"),
                    self._check(101, "Repository validation", "db-repository-tests", conclusion="SKIPPED"),
                ],
            }
            current_runs = [
                self._run(101, "Repository validation", self.RV_PATH, head_sha=sha_v1,
                          display_title=f"pr-fast {sha_v1}", created_at="2026-12-27T01:01:00Z"),
            ]
            labels: list[str] = []
            label_adds: list[str] = []
            label_removes: list[str] = []
            merges: list[str] = []

            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), "")
                if args[:2] == ["pr", "view"]:
                    return subprocess.CompletedProcess(args, 0, json.dumps(current_obs), "")
                if args[0] == "api" and "/actions/runs?" in args[1]:
                    return subprocess.CompletedProcess(args, 0, json.dumps([{"workflow_runs": current_runs}]), "")
                if args[0] == "api" and f"/pulls/{self.PR_NUMBER}/files" in args[1]:
                    return subprocess.CompletedProcess(args, 0, json.dumps([[{"filename": "tools/development-orchestrator/github_bus.py"}]]), "")
                if args[0] == "api" and "/reviews?" in args[1]:
                    return subprocess.CompletedProcess(args, 0, "[]", "")
                if args[0] == "api" and "/compare/" in args[1]:
                    return subprocess.CompletedProcess(args, 0, json.dumps({
                        "status": "ahead", "base_commit": {"sha": sha_v1}, "total_commits": 1,
                        "commits": [{"sha": sha_v2, "commit": {"message": "v2"}}],
                    }), "")
                if args[:2] == ["pr", "edit"] and "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    if lbl in labels:
                        labels.remove(lbl)
                    label_removes.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[:2] == ["pr", "edit"] and "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    labels.append(lbl)
                    label_adds.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[:2] == ["pr", "merge"]:
                    merges.append(args[args.index("--match-head-commit") + 1])
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected gh call: {args}")

            with (
                mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
                mock.patch.object(github_bus, "integrates_cleanly_with_dev", return_value=(True, "ok")),
            ):
                # 1) Fast run only on same workflow -> queued, trigger once, no merge.
                github_bus.sync_github_bus(config, {})
                self.assertEqual((task()["status"], task()["ci_status"]), ("integrating", "queued"))
                self.assertEqual(label_adds, ["ci-full"])
                self.assertEqual(merges, [])

                # 2) Replay / simulated restart -> still queued, no second trigger, no merge.
                github_bus.sync_github_bus(config, {})
                self.assertEqual((task()["status"], task()["ci_status"]), ("integrating", "queued"))
                self.assertEqual(label_adds, ["ci-full"])
                self.assertEqual(merges, [])

                # 3) Full run passes alongside fast run and later unrelated label -> success & merge once.
                current_runs.extend([
                    self._run(102, "Repository validation", self.RV_PATH, head_sha=sha_v1,
                              display_title=f"pr-full {sha_v1}", created_at="2026-12-27T01:02:00Z"),
                    self._run(103, "Repository validation", self.RV_PATH, head_sha=sha_v1,
                              display_title=f"pr-label-only {sha_v1}", conclusion="skipped",
                              created_at="2026-12-27T01:03:00Z"),
                ])
                current_obs["statusCheckRollup"].extend(
                    [self._check(102, "Repository validation", job) for job in self.RV_JOBS]
                    + [self._check(103, "Repository validation", job, conclusion="SKIPPED") for job in self.RV_JOBS]
                )
                github_bus.sync_github_bus(config, {})
                self.assertEqual((task()["ci_status"], task()["ci_sha"]), ("success", sha_v1))
                self.assertEqual(merges, [sha_v1])
                github_bus.sync_github_bus(config, {})
                self.assertEqual(merges, [sha_v1])

                # 4) Rollover to sha_v2 with old sha_v1 full run + new sha_v2 fast run -> removes stale label & triggers once for sha_v2.
                cmd("start", "Rework v2", actor="Antigravity")
                cmd("handoff", "Claude", "v2 ready", actor="Antigravity",
                    CANDIDATE_SHA=sha_v2, CANDIDATE_BRANCH=self.BRANCH, PR_URL=pr_url)
                cmd("approve", "Reviewed v2", actor="Claude", REVIEWED_SHA=sha_v2)
                current_obs["headRefOid"] = sha_v2
                current_runs.append(
                    self._run(201, "Repository validation", self.RV_PATH, head_sha=sha_v2,
                              display_title=f"pr-fast {sha_v2}", created_at="2026-12-27T01:05:00Z"),
                )
                current_obs["statusCheckRollup"] = [
                    self._check(201, "Repository validation", "validate-fast"),
                    self._check(201, "Repository validation", "db-migration-lifecycle", conclusion="SKIPPED"),
                    self._check(201, "Repository validation", "db-repository-tests", conclusion="SKIPPED"),
                ]
                github_bus.sync_github_bus(config, {})
                self.assertEqual((task()["status"], task()["ci_status"]), ("integrating", "queued"))
                self.assertEqual(merges, [sha_v1])
                self.assertEqual(label_removes, ["ci-full"])
                self.assertEqual(label_adds, ["ci-full", "ci-full"])

    def test_manual_pre_run_full_ci_reused_despite_fast_and_unrelated_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus_state_path = root / "github-bus-state.json"
            log_path = root / "ai-activity-log.jsonl"
            config = self._config(bus_state_path=bus_state_path, activity_log_path=log_path)
            fast_run = self._run(100, "Repository validation", self.RV_PATH,
                                 display_title=f"pr-fast {self.SHA}", created_at="2026-12-27T01:00:00Z")
            label_run = self._run(102, "Repository validation", self.RV_PATH,
                                  display_title=f"pr-label-only {self.SHA}", conclusion="skipped",
                                  created_at="2026-12-27T01:03:00Z")
            extra_checks = (
                [self._check(100, "Repository validation", "validate-fast")]
                + [self._check(100, "Repository validation", job, conclusion="SKIPPED") for job in self.RV_JOBS[1:]]
                + [self._check(102, "Repository validation", job, conclusion="SKIPPED") for job in self.RV_JOBS]
            )
            obs_done = self._full_obs(
                rv_run_updates={"display_title": f"pr-full {self.SHA}", "created_at": "2026-12-27T01:01:00Z"},
                extra_runs=[fast_run, label_run],
                extra_checks=extra_checks,
            )
            bus_state = github_bus.load_bus_state(config)
            with (
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_done),
                mock.patch.object(github_bus, "run_gh") as run_gh,
            ):
                self.assertTrue(github_bus.trigger_candidate_full_ci(config, bus_state, {"tasks": [self._task()]}, self.REPO))
                reloaded = github_bus.load_bus_state(config)
                self.assertFalse(github_bus.trigger_candidate_full_ci(config, reloaded, {"tasks": [self._task()]}, self.REPO))
            run_gh.assert_not_called()
            self.assertEqual(reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "reused_existing")
            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertEqual(events.count("candidate_full_ci_reused"), 1)
            self.assertTrue(self._try_auto_merge(obs_done)[0])

            # Manual pre-run still in_progress -> observed without re-triggering, merge blocked.
            obs_running = self._full_obs(
                rv_run_updates={
                    "display_title": f"pr-full {self.SHA}",
                    "created_at": "2026-12-27T01:01:00Z",
                    "status": "in_progress",
                    "conclusion": None,
                },
                extra_runs=[fast_run, label_run],
                extra_checks=extra_checks,
            )
            running_state = {"tasks": {}}
            with (
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_running),
                mock.patch.object(github_bus, "write_activity_log"),
                mock.patch.object(github_bus, "run_gh") as run_gh,
            ):
                self.assertTrue(github_bus.trigger_candidate_full_ci(
                    config, running_state, {"tasks": [self._task(ci_status="running")]}, self.REPO
                ))
            run_gh.assert_not_called()
            trigger = running_state["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
            self.assertEqual(trigger["state"], "run_observed")
            self.assertEqual(trigger["observed_workflows"], {"Repository validation": 101})
            self.assertFalse(self._try_auto_merge(obs_running)[0])

    def test_same_workflow_skipped_missing_incomplete_identity_and_fast_failure_guards(self) -> None:
        config = self._config()

        # 1) pr-label-only alone (skipped) cannot satisfy the gate.
        label_only_obs = self._full_obs(
            rv_run_updates={"display_title": f"pr-label-only {self.SHA}", "conclusion": "skipped"},
            job_overrides={job: {"conclusion": "SKIPPED"} for job in self.RV_JOBS},
        )
        gate_label = github_bus.evaluate_full_ci_gate(
            config, self.REPO, self.PR_NUMBER, self.SHA, label_only_obs, candidate_branch=self.BRANCH
        )
        self.assertFalse(gate_label["satisfied"])
        self.assertEqual(gate_label["reason"], "missing_workflow_run")
        self.assertFalse(self._try_auto_merge(label_only_obs)[0])

        # 2) pr-full grants no exemption for skipped or missing required jobs.
        for label, obs in (
            ("pr_full_skipped_job", self._full_obs(
                rv_run_updates={"display_title": f"pr-full {self.SHA}"},
                job_overrides={"db-repository-tests": {"conclusion": "SKIPPED"}},
            )),
            ("pr_full_missing_job", self._full_obs(
                rv_run_updates={"display_title": f"pr-full {self.SHA}"},
                rv_jobs=("validate", "db-migration-lifecycle"),
            )),
        ):
            with self.subTest(case=label):
                gate = github_bus.evaluate_full_ci_gate(
                    config, self.REPO, self.PR_NUMBER, self.SHA, obs, candidate_branch=self.BRANCH
                )
                self.assertFalse(gate["satisfied"])
                self.assertFalse(self._try_auto_merge(obs)[0])

        # 3) Wrong-version markers with skipped DB jobs must not pass.
        for kind in ("pr-fast", "pr-label-only"):
            with self.subTest(wrong_version_kind=kind):
                obs = self._full_obs(
                    rv_run_updates={"display_title": f"{kind} {self.OLD_SHA}"},
                    job_overrides={job: {"conclusion": "SKIPPED"} for job in self.RV_JOBS[1:]},
                )
                gate = github_bus.evaluate_full_ci_gate(
                    config, self.REPO, self.PR_NUMBER, self.SHA, obs, candidate_branch=self.BRANCH
                )
                self.assertFalse(gate["satisfied"])
                self.assertFalse(self._try_auto_merge(obs)[0])

        # 4) Incomplete/mismatched workflow identity is never misclassified or mis-passed.
        for label, updates in (
            ("missing_path", {"path": ""}),
            ("wrong_path", {"path": ".github/workflows/other.yml"}),
            ("missing_name", {"name": ""}),
            ("wrong_name", {"name": "Other workflow"}),
            ("push_event", {"event": "push"}),
        ):
            run = self._run(101, "Repository validation", self.RV_PATH, display_title=f"pr-fast {self.SHA}")
            run.update(updates)
            with self.subTest(identity=label):
                self.assertEqual(github_bus._non_full_run(run), "")
                obs = self._full_obs(rv_run_updates={"display_title": f"pr-fast {self.SHA}"})
                obs["workflowRuns"][0].update(updates)
                gate = github_bus.evaluate_full_ci_gate(
                    config, self.REPO, self.PR_NUMBER, self.SHA, obs, candidate_branch=self.BRANCH
                )
                self.assertFalse(gate["satisfied"])
                self.assertEqual(gate["reason"], "missing_workflow_run")
                self.assertFalse(self._try_auto_merge(obs)[0])

        # 5) Missing provenance blocks gate and merge.
        lookup_failed_obs = self._full_obs(workflowRunLookupFailed=True)
        gate_lookup = github_bus.evaluate_full_ci_gate(
            config, self.REPO, self.PR_NUMBER, self.SHA, lookup_failed_obs, candidate_branch=self.BRANCH
        )
        self.assertTrue(gate_lookup["lookup_failed"])
        self.assertFalse(gate_lookup["satisfied"])
        self.assertFalse(self._try_auto_merge(lookup_failed_obs)[0])

        missing_fast_run_obs = self._full_obs(
            extra_checks=[self._check(100, "Repository validation", "validate-fast")],
        )
        gate_missing_prov = github_bus.evaluate_full_ci_gate(
            config, self.REPO, self.PR_NUMBER, self.SHA, missing_fast_run_obs, candidate_branch=self.BRANCH
        )
        self.assertTrue(gate_missing_prov["lookup_failed"])
        self.assertFalse(gate_missing_prov["satisfied"])
        self.assertFalse(self._try_auto_merge(missing_fast_run_obs)[0])

        # 6) Fast failure alongside passing pr-full and pr-label-only blocks integration and does not trigger.
        fast_fail_obs = self._full_obs(
            rv_run_updates={"display_title": f"pr-full {self.SHA}", "created_at": "2026-12-27T01:02:00Z"},
            extra_runs=[
                self._run(100, "Repository validation", self.RV_PATH,
                          display_title=f"pr-fast {self.SHA}", conclusion="failure",
                          created_at="2026-12-27T01:00:00Z"),
                self._run(102, "Repository validation", self.RV_PATH,
                          display_title=f"pr-label-only {self.SHA}", conclusion="skipped",
                          created_at="2026-12-27T01:03:00Z"),
            ],
            extra_checks=(
                [self._check(100, "Repository validation", "validate-fast", conclusion="FAILURE")]
                + [self._check(102, "Repository validation", job, conclusion="SKIPPED") for job in self.RV_JOBS]
            ),
        )
        gate_fast_fail = github_bus.evaluate_full_ci_gate(
            config, self.REPO, self.PR_NUMBER, self.SHA, fast_fail_obs, candidate_branch=self.BRANCH
        )
        self.assertTrue(gate_fast_fail["failed"])
        self.assertFalse(gate_fast_fail["satisfied"])
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=fast_fail_obs),
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "run_ai_status") as run_ai_status,
            mock.patch.object(github_bus, "run_gh") as run_gh,
        ):
            github_bus.reconcile_candidate_lifecycle(
                config, {"tasks": {}}, {"tasks": [self._task(ci_status="running")]}, self.REPO
            )
            github_bus.trigger_candidate_full_ci(
                config, {"tasks": {}}, {"tasks": [self._task(ci_status="queued")]}, self.REPO
            )
        self.assertEqual(run_ai_status.call_args.kwargs["extra_env"]["CANDIDATE_CI_STATUS"], "failure")
        run_gh.assert_not_called()

        # 7) Fast run still in_progress alongside passing pr-full keeps status running and blocks merge.
        fast_running_obs = self._full_obs(
            rv_run_updates={"display_title": f"pr-full {self.SHA}", "created_at": "2026-12-27T01:02:00Z"},
            extra_runs=[
                self._run(100, "Repository validation", self.RV_PATH,
                          display_title=f"pr-fast {self.SHA}", status="in_progress", conclusion=None,
                          created_at="2026-12-27T01:00:00Z"),
            ],
            extra_checks=[self._check(100, "Repository validation", "validate-fast", status="IN_PROGRESS", conclusion="")],
        )
        self.assertEqual(github_bus.candidate_ci_status(fast_running_obs)[0], "running")
        gate_fast_running = github_bus.evaluate_full_ci_gate(
            config, self.REPO, self.PR_NUMBER, self.SHA, fast_running_obs, candidate_branch=self.BRANCH
        )
        self.assertFalse(gate_fast_running["satisfied"])
        self.assertFalse(self._try_auto_merge(fast_running_obs)[0])

    def test_post_approval_triggers_once_and_survives_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus_state_path = root / "github-bus-state.json"
            log_path = root / "ai-activity-log.jsonl"
            config = self._config(bus_state_path=bus_state_path, activity_log_path=log_path)
            obs = {
                "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
                "state": "OPEN",
                "baseRefName": "dev",
                "headRefName": self.BRANCH,
                "headRefOid": self.SHA,
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [self._check(301, "Fast validation", "fast-validate")],
                "workflowRuns": [self._run(301, "Fast validation", ".github/workflows/fast-validation.yml", workflow_id=300)],
                "changedFiles": ["tools/development-orchestrator/github_bus.py"],
            }
            calls: list[list[str]] = []

            def fake_run_gh(args: list[str]):
                calls.append(args)
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"labels": []}), "")
                if args[:2] == ["pr", "edit"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            bus_state = github_bus.load_bus_state(config)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
            ):
                self.assertTrue(github_bus.trigger_candidate_full_ci(config, bus_state, {"tasks": [task]}, self.REPO))
                self.assertFalse(github_bus.trigger_candidate_full_ci(config, bus_state, {"tasks": [task]}, self.REPO))
                # Simulate supervisor restart by reloading persisted bus state from disk.
                reloaded = github_bus.load_bus_state(config)
                self.assertFalse(github_bus.trigger_candidate_full_ci(config, reloaded, {"tasks": [task]}, self.REPO))

            add_calls = [c for c in calls if "--add-label" in c]
            self.assertEqual(add_calls, [["pr", "edit", str(self.PR_NUMBER), "--repo", self.REPO, "--add-label", "ci-full"]])
            self.assertEqual(reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "triggered")
            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertEqual(events.count("candidate_full_ci_triggered"), 1)

    def test_reuses_existing_full_ci_pass_without_retriggering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus_state_path = root / "github-bus-state.json"
            log_path = root / "ai-activity-log.jsonl"
            config = self._config(bus_state_path=bus_state_path, activity_log_path=log_path)
            obs = self._full_obs(changed_files=["tools/development-orchestrator/github_bus.py"])
            bus_state = github_bus.load_bus_state(config)
            with (
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh") as run_gh,
            ):
                self.assertTrue(github_bus.trigger_candidate_full_ci(config, bus_state, {"tasks": [self._task()]}, self.REPO))
                self.assertFalse(github_bus.trigger_candidate_full_ci(config, bus_state, {"tasks": [self._task()]}, self.REPO))
            run_gh.assert_not_called()
            self.assertEqual(bus_state["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "reused_existing")
            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertEqual(events.count("candidate_full_ci_reused"), 1)

    def test_does_not_retrigger_while_required_workflow_is_running(self) -> None:
        obs = self._full_obs(rv_run_updates={"status": "in_progress", "conclusion": None})
        bus_state = {"tasks": {}}
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "run_gh") as run_gh,
        ):
            changed = github_bus.trigger_candidate_full_ci(
                self._config(), bus_state, {"tasks": [self._task(ci_status="running")]}, self.REPO
            )
            self.assertTrue(changed)
            run_gh.assert_not_called()
            trigger = bus_state["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
            observed = bus_state["tasks"]["FULL-GATE-001"]["full_ci_observed"]
            self.assertEqual(trigger["state"], "run_observed")
            self.assertEqual(trigger["observed_workflows"], {"Repository validation": 101})
            self.assertEqual(observed["workflows"], {"Repository validation": 101})
            changed_again = github_bus.trigger_candidate_full_ci(
                self._config(), bus_state, {"tasks": [self._task(ci_status="running")]}, self.REPO
            )
        self.assertFalse(changed_again)
        run_gh.assert_not_called()

    def test_trigger_creates_missing_label_and_retries_once(self) -> None:
        obs = {
            "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
            "state": "OPEN",
            "baseRefName": "dev",
            "headRefName": self.BRANCH,
            "headRefOid": self.SHA,
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [],
            "workflowRuns": [],
            "changedFiles": ["tools/development-orchestrator/github_bus.py"],
        }
        calls: list[list[str]] = []

        def fake_run_gh(args: list[str]):
            calls.append(args)
            if args[:2] == ["pr", "view"]:
                return subprocess.CompletedProcess(args, 0, json.dumps({"labels": []}), "")
            if args[:2] == ["pr", "edit"] and len([c for c in calls if c[:2] == ["pr", "edit"]]) == 1:
                raise github_bus.GitHubBusError("'ci-full' not found")
            return subprocess.CompletedProcess(args, 0, "", "")

        bus_state = {"tasks": {}}
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
        ):
            self.assertTrue(github_bus.trigger_candidate_full_ci(
                self._config(), bus_state, {"tasks": [self._task(ci_status="queued")]}, self.REPO
            ))
        self.assertEqual([c[:2] for c in calls], [["pr", "view"], ["pr", "edit"], ["label", "create"], ["pr", "edit"]])
        self.assertEqual(bus_state["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "triggered")

    def test_trigger_removes_stale_label_before_readding_for_new_sha(self) -> None:
        obs = {
            "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
            "state": "OPEN",
            "baseRefName": "dev",
            "headRefName": self.BRANCH,
            "headRefOid": self.SHA,
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [],
            "workflowRuns": [],
            "changedFiles": ["tools/development-orchestrator/github_bus.py"],
        }
        calls: list[list[str]] = []

        def fake_run_gh(args: list[str]):
            calls.append(args)
            if args[:2] == ["pr", "view"]:
                return subprocess.CompletedProcess(args, 0, json.dumps({"labels": [{"name": "ci-full"}]}), "")
            return subprocess.CompletedProcess(args, 0, "", "")

        bus_state = {"tasks": {"FULL-GATE-001": {"full_ci_trigger": {"candidate_sha": self.OLD_SHA, "state": "triggered"}}}}
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
        ):
            self.assertTrue(github_bus.trigger_candidate_full_ci(
                self._config(), bus_state, {"tasks": [self._task(ci_status="queued")]}, self.REPO
            ))
        self.assertEqual(
            calls,
            [
                ["pr", "view", str(self.PR_NUMBER), "--repo", self.REPO, "--json", "labels"],
                ["pr", "edit", str(self.PR_NUMBER), "--repo", self.REPO, "--remove-label", "ci-full"],
                ["pr", "edit", str(self.PR_NUMBER), "--repo", self.REPO, "--add-label", "ci-full"],
            ],
        )

    def test_trigger_failure_backs_off_retries_and_logs(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus_state_path = root / "github-bus-state.json"
            log_path = root / "ai-activity-log.jsonl"
            config = self._config(bus_state_path=bus_state_path, activity_log_path=log_path)
            obs = {
                "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
                "state": "OPEN",
                "baseRefName": "dev",
                "headRefName": self.BRANCH,
                "headRefOid": self.SHA,
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [],
                "workflowRuns": [],
                "changedFiles": ["tools/development-orchestrator/github_bus.py"],
            }
            should_fail = True
            add_attempts = 0
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]

            def fake_run_gh(args: list[str]):
                nonlocal add_attempts
                if args[:2] == ["pr", "view"]:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"labels": []}), "")
                add_attempts += 1
                if should_fail:
                    raise github_bus.GitHubBusError("HTTP 502 bad gateway")
                return subprocess.CompletedProcess(args, 0, "", "")

            bus_state = github_bus.load_bus_state(config)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
            ):
                # Attempt 1 fails after persisting dispatching intent -> unknown
                self.assertTrue(github_bus.trigger_candidate_full_ci(config, bus_state, {"tasks": [task]}, self.REPO))
                self.assertEqual(add_attempts, 1)
                self.assertEqual(bus_state["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "unknown")
                # Within 30s backoff -> skipped
                now_box[0] += timedelta(seconds=10)
                self.assertFalse(github_bus.trigger_candidate_full_ci(config, bus_state, {"tasks": [task]}, self.REPO))
                self.assertEqual(add_attempts, 1)
                # After backoff elapses -> label is absent on GitHub, retries and succeeds
                should_fail = False
                now_box[0] += timedelta(seconds=25)
                reloaded = github_bus.load_bus_state(config)
                self.assertTrue(github_bus.trigger_candidate_full_ci(config, reloaded, {"tasks": [task]}, self.REPO))
                self.assertEqual(add_attempts, 2)
                trigger = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual((trigger["state"], trigger["attempts"]), ("triggered", 2))

            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertEqual(events.count("candidate_full_ci_trigger_failed"), 1)
            self.assertEqual(events.count("candidate_full_ci_triggered"), 1)

    def test_full_lifecycle_repush_invalidates_old_approval_and_full_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_path = root / "ai-status.json"
            log_path = root / "ai-activity-log.jsonl"
            bus_state_path = root / "github-bus-state.json"
            config = self._config(bus_state_path=bus_state_path, activity_log_path=log_path, status_file=board_path)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)

            def commit(msg: str) -> str:
                subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                     "commit", "-q", "--allow-empty", "--no-verify", "-m", msg],
                    cwd=root, check=True,
                )
                return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True).stdout.strip()

            sha_v1 = commit("v1")
            sha_v2 = commit("v2")
            pr_url = f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}"
            board_path.write_text(json.dumps({
                "sprint": "test", "objective": "full ci lifecycle", "handoffs": [], "blockers": [],
                "tasks": [{
                    "id": "FULL-GATE-E2E", "title": "Gate", "phase": "Tooling", "status": "in_progress",
                    "owner": "Antigravity", "reviewer": "Codex", "depends_on": [], "artifacts": [],
                    "next": "working", "last_update": "2026-12-27T01:00:00Z",
                    "mutates_canonical": True, "candidate_lifecycle_version": 1,
                }],
            }))

            def cmd(name: str, *args: str, actor: str, **env: str) -> None:
                res = run_task_board_command(config, name, ["FULL-GATE-E2E", *args], environ={"AI_NAME": actor, **env})
                self.assertTrue(res.ok, res.error)

            def task() -> dict:
                return json.loads(board_path.read_text())["tasks"][0]

            # 1) Fast check only: handoff & approve succeed without waiting for full CI.
            cmd("handoff", "Codex", "Fast check green", actor="Antigravity",
                CANDIDATE_SHA=sha_v1, CANDIDATE_BRANCH=self.BRANCH, PR_URL=pr_url)
            cmd("approve", "Reviewed without waiting for full CI", actor="Codex", REVIEWED_SHA=sha_v1)
            self.assertEqual(task()["status"], "integrating")

            # 2) Post-approval sync sees only fast check -> sets queued, triggers ci-full once, refuses merge.
            current_obs = {
                "url": pr_url, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                "baseRefName": "dev", "headRefName": self.BRANCH, "headRefOid": sha_v1,
                "mergeStateStatus": "CLEAN", "mergeCommit": None,
                "changedFiles": 1,
                "statusCheckRollup": [self._check(301, "Fast validation", "fast-validate")],
            }
            current_runs = [self._run(301, "Fast validation", ".github/workflows/fast-validation.yml", workflow_id=300, head_sha=sha_v1)]
            labels: list[str] = []
            merges: list[str] = []
            label_adds: list[str] = []

            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), "")
                if args[:2] == ["pr", "view"]:
                    return subprocess.CompletedProcess(args, 0, json.dumps(current_obs), "")
                if args[0] == "api" and "/actions/runs?" in args[1]:
                    return subprocess.CompletedProcess(args, 0, json.dumps([{"workflow_runs": current_runs}]), "")
                if args[0] == "api" and f"/pulls/{self.PR_NUMBER}/files" in args[1]:
                    return subprocess.CompletedProcess(args, 0, json.dumps([[{"filename": "tools/development-orchestrator/github_bus.py"}]]), "")
                if args[0] == "api" and "/reviews?" in args[1]:
                    return subprocess.CompletedProcess(args, 0, "[]", "")
                if args[0] == "api" and "/compare/" in args[1]:
                    return subprocess.CompletedProcess(args, 0, json.dumps({
                        "status": "ahead", "base_commit": {"sha": sha_v1}, "total_commits": 1,
                        "commits": [{"sha": sha_v2, "commit": {"message": "v2"}}],
                    }), "")
                if args[:2] == ["pr", "edit"] and "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    if lbl in labels:
                        labels.remove(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[:2] == ["pr", "edit"] and "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    labels.append(lbl)
                    label_adds.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[:2] == ["pr", "merge"]:
                    merges.append(args[args.index("--match-head-commit") + 1])
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected gh call: {args}")

            with (
                mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
                mock.patch.object(github_bus, "integrates_cleanly_with_dev", return_value=(True, "ok")),
            ):
                github_bus.sync_github_bus(config, {})
                self.assertEqual((task()["status"], task()["ci_status"]), ("integrating", "queued"))
                self.assertEqual(label_adds, ["ci-full"])
                self.assertEqual(merges, [])

                # 3) Push new version sha_v2 after approval -> drift blocks merge and trigger.
                current_obs["headRefOid"] = sha_v2
                current_runs = [self._run(401, "Repository validation", self.RV_PATH, head_sha=sha_v1)]
                current_obs["statusCheckRollup"] = []
                github_bus.sync_github_bus(config, {})
                self.assertEqual(merges, [])
                self.assertEqual(len(label_adds), 1)

                # 4) Re-handoff sha_v2 invalidates old approval & old full CI.
                cmd("start", "Addressing review/new changes", actor="Antigravity")
                cmd("handoff", "Codex", "New SHA v2", actor="Antigravity",
                    CANDIDATE_SHA=sha_v2, CANDIDATE_BRANCH=self.BRANCH, PR_URL=pr_url)
                t = task()
                self.assertEqual(t["status"], "review")
                self.assertIsNone(t.get("reviewed_sha"))
                self.assertIsNone(t.get("ci_sha"))
                self.assertIsNone(t.get("ci_status"))

                # Approve v2 while only v1 full CI exists -> still refuses merge, re-triggers ci-full for v2!
                cmd("approve", "Reviewed v2", actor="Codex", REVIEWED_SHA=sha_v2)
                github_bus.sync_github_bus(config, {})
                self.assertEqual(merges, [])
                self.assertEqual(task()["ci_status"], "queued")
                self.assertEqual(len(label_adds), 2)

                # 5) Full CI passes for sha_v2 -> reconcile success & auto-merge requested!
                current_runs = [self._run(501, "Repository validation", self.RV_PATH, head_sha=sha_v2)]
                current_obs["statusCheckRollup"] = [
                    self._check(501, "Repository validation", job) for job in self.RV_JOBS
                ]
                github_bus.sync_github_bus(config, {})
                self.assertEqual((task()["ci_status"], task()["ci_sha"]), ("success", sha_v2))
                self.assertEqual(merges, [sha_v2])

    def test_post_approval_full_ci_failure_returns_task_to_owner_without_retrigger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_path = root / "ai-status.json"
            log_path = root / "ai-activity-log.jsonl"
            bus_state_path = root / "github-bus-state.json"
            config = self._config(bus_state_path=bus_state_path, activity_log_path=log_path, status_file=board_path)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                 "commit", "-q", "--allow-empty", "--no-verify", "-m", "v1"],
                cwd=root, check=True,
            )
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
            pr_url = f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}"
            board_path.write_text(json.dumps({
                "sprint": "test", "objective": "full ci fail", "handoffs": [], "blockers": [],
                "tasks": [{
                    "id": "FULL-GATE-FAIL", "title": "Gate fail", "phase": "Tooling", "status": "in_progress",
                    "owner": "Antigravity", "reviewer": "Codex", "depends_on": [], "artifacts": [],
                    "next": "working", "last_update": "2026-12-27T01:00:00Z",
                    "mutates_canonical": True, "candidate_lifecycle_version": 1,
                }],
            }))
            res = run_task_board_command(config, "handoff", ["FULL-GATE-FAIL", "Codex", "ready"], environ={
                "AI_NAME": "Antigravity", "CANDIDATE_SHA": sha, "CANDIDATE_BRANCH": self.BRANCH, "PR_URL": pr_url,
            })
            self.assertTrue(res.ok, res.error)
            res = run_task_board_command(config, "approve", ["FULL-GATE-FAIL", "ok"], environ={
                "AI_NAME": "Codex", "REVIEWED_SHA": sha,
            })
            self.assertTrue(res.ok, res.error)
            obs = self._full_obs(
                headRefOid=sha,
                rv_run_updates={"head_sha": sha, "conclusion": "failure"},
                job_overrides={"db-repository-tests": {"conclusion": "FAILURE"}},
            )
            obs["url"] = pr_url
            with (
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh") as run_gh,
            ):
                bus_state = github_bus.load_bus_state(config)
                status = github_bus.load_status(config)
                github_bus.reconcile_candidate_lifecycle(config, bus_state, status, self.REPO)
                status = github_bus.load_status(config)
                github_bus.trigger_candidate_full_ci(config, bus_state, status, self.REPO)
                github_bus.request_candidate_auto_merge(config, bus_state, status, self.REPO)
            run_gh.assert_not_called()
            task = json.loads(board_path.read_text())["tasks"][0]
            self.assertEqual((task["status"], task["ci_status"]), ("in_progress", "failure"))

    def test_later_same_sha_full_ci_success_replaces_cancelled_failure_through_board_transaction(self) -> None:
        for scenario in ("cancelled", "running_sibling", "real_failure", "owner_start"):
            with self.subTest(scenario=scenario):
                self._sync_after_cancellation(scenario)

    def _sync_after_cancellation(self, scenario: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_path = root / "ai-status.json"
            bus_path = root / "github-bus-state.json"
            config = self._config(bus_state_path=bus_path, activity_log_path=root / "events.jsonl", status_file=board_path)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                            "commit", "-q", "--allow-empty", "--no-verify", "-m", "candidate"], cwd=root, check=True)
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
            pr_url = f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}"
            board_path.write_text(json.dumps({"sprint": "test", "objective": "cancel then full success", "handoffs": [], "blockers": [], "tasks": [{
                "id": "CANCELLED-E2E", "title": "Cancelled full CI", "phase": "Tooling", "status": "in_progress",
                "owner": "Antigravity", "reviewer": "Codex", "depends_on": [], "artifacts": [], "next": "working",
                "last_update": "2026-12-27T01:00:00Z", "mutates_canonical": True, "candidate_lifecycle_version": 1,
            }]}))

            def command(name: str, *args: str, actor: str, **env: str) -> None:
                result = run_task_board_command(config, name, ["CANCELLED-E2E", *args], environ={"AI_NAME": actor, **env})
                self.assertTrue(result.ok, result.error)

            def board_task() -> dict:
                return json.loads(board_path.read_text())["tasks"][0]

            command("handoff", "Codex", "ready", actor="Antigravity", CANDIDATE_SHA=sha,
                    CANDIDATE_BRANCH=self.BRANCH, PR_URL=pr_url)
            command("approve", "same SHA review", actor="Codex", REVIEWED_SHA=sha)
            # 每次從磁碟重新讀取看板與 bus，只有 GitHub I/O 與另一次 git 整合檢查用替身。
            merges = []

            def run(run_id, workflow, path, jobs, result="success", kind="pr-full"):
                title = f"{kind} {sha}"
                active = result == "running"
                row = self._run(run_id, workflow, path, name=title, display_title=title, head_sha=sha,
                                status="in_progress" if active else "completed",
                                conclusion=None if active else result)
                checks = [self._check(run_id, workflow, job, status=row["status"].upper(),
                                      conclusion=None if active else result.upper()) for job in jobs]
                checks.append(self._check(run_id, workflow, "cancel-stale-full", conclusion="SKIPPED"))
                return row, checks

            def poll(*runs, head=sha, lookup_error=False, green=False):
                def fake_gh(args):
                    if args[:2] == ["pr", "view"]:
                        data = {"url": pr_url, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                                "baseRefName": "dev", "headRefName": self.BRANCH, "headRefOid": head,
                                "mergeStateStatus": "CLEAN", "mergeCommit": None, "changedFiles": 1,
                                "statusCheckRollup": [check for _, checks in runs for check in checks]}
                    elif args[0] == "api" and "/actions/runs?" in args[1]:
                        if lookup_error:
                            raise github_bus.GitHubBusError("workflow run lookup failed")
                        data = [{"workflow_runs": [row for row, _ in runs]}]
                    elif args[0] == "api" and "/files?" in args[1]:
                        data = [[{"filename": self.WB_PATH}]]
                    elif args[0] == "api" and "/reviews?" in args[1]:
                        data = []
                    elif args[:2] == ["pr", "merge"]:
                        merges.append(args[args.index("--match-head-commit") + 1])
                        data = {}
                    else:
                        self.fail(f"Unexpected gh call: {args}")
                    return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

                with (
                    mock.patch.object(github_bus, "run_gh", side_effect=fake_gh),
                    mock.patch.object(github_bus, "integrates_cleanly_with_dev", return_value=(True, "ok")),
                ):
                    github_bus.sync_github_bus(config, {})
                state = github_bus.load_bus_state(config)
                self.assertIsNone(state["last_error"])
                task = board_task()
                self.assertEqual((task["status"], task["ci_status"]),
                                 ("integrating", "success") if green else ("in_progress", "failure"))
                self.assertEqual(merges, [sha] if green else [])
                return state["tasks"]["CANCELLED-E2E"].get("full_ci_gate")

            rv = ("Repository validation", self.RV_PATH, self.RV_JOBS)
            wb = ("Workbench browser", self.WB_PATH, self.WB_JOBS)
            old = [run(100, *rv, "cancelled"), run(200, *wb, "cancelled")]
            running = run(101, *rv, "running")
            latest = [run(102, *rv), run(202, *wb)]
            mixed = [*latest, *old, run(103, rv[0], rv[1], ("validate-fast",), kind="pr-fast"),
                     run(203, *wb, "skipped", "pr-label-only")]

            if scenario == "running_sibling":
                poll(running, *old)
            else:
                snapshot = poll(*old)
                if scenario == "real_failure":
                    poll(run(101, *rv, "failure"), *old)
                    poll(*mixed)
                    return
                if scenario == "owner_start":
                    command("start", "repair", actor="Antigravity")
                    poll(*mixed)
                    return

                # 缺項、不同版本或只有部分替代執行出現時，不得破壞上一輪取消的證據。
                self.assertEqual(poll(running, *old), snapshot)
                self.assertEqual(poll(*latest, head=self.OLD_SHA), snapshot)
                foreign = copy.deepcopy(latest[0])
                foreign[0]["head_sha"] = self.OLD_SHA
                self.assertEqual(poll(foreign, latest[1]), snapshot)
                self.assertEqual(poll(*latest, lookup_error=True), snapshot)
                self.assertEqual(poll(latest[0]), snapshot)
                incomplete = run(102, rv[0], rv[1], self.RV_JOBS[:-1])
                self.assertEqual(poll(incomplete, latest[1]), snapshot)
                # API 若暫時只列出取消前的綠燈，不得把更舊的結果當作替代執行。
                earlier = run(110, *rv)
                earlier[0]["created_at"] = "2026-12-26T23:59:00Z"
                self.assertEqual(poll(earlier, latest[1]), snapshot)
                self.assertEqual(poll(run(90, *rv), latest[1]), snapshot)
                config["github_bus"]["full_ci_gate"] = {"enabled": False}
                self.assertEqual(poll(incomplete, latest[1]), snapshot)
                del config["github_bus"]["full_ci_gate"]

            gate = poll(*mixed, green=True)
            self.assertTrue(gate["satisfied"])
            self.assertEqual([item["run_id"] for item in gate["workflows"]], [102, 202])
            poll(*mixed, green=True)

    def test_cancelled_retry_refuses_real_failure_incomplete_or_changed_candidate(self) -> None:
        handoff = {
            "owner": "Antigravity", "reviewer": "Codex", "candidate_sha": self.SHA,
            "candidate_branch": self.BRANCH, "candidate_generation": "gen-1",
        }
        task = self._task(status="in_progress", ci_status="failure", candidate_generation="gen-1", candidate_review_handoff=handoff)
        base_gate = {"candidate_sha": self.SHA, "workflows": [
            {"required": True, "status": "cancelled"}, {"required": True, "status": "cancelled"},
        ]}
        cases = (
            ("real_failure", {**base_gate, "workflows": [{"required": True, "status": "failure"}, {"required": True, "status": "cancelled"}]}, self._full_obs()),
            ("incomplete", base_gate, self._full_obs(rv_run_updates={"status": "in_progress", "conclusion": None})),
            ("lookup_failed", base_gate, self._full_obs(workflowRunLookupFailed=True)),
            ("different_sha", base_gate, self._full_obs(headRefOid=self.OLD_SHA)),
        )
        for label, gate, observation in cases:
            with self.subTest(case=label), \
                 mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER), \
                 mock.patch.object(github_bus, "candidate_pr_observation", return_value=observation), \
                 mock.patch.object(github_bus, "write_activity_log"), \
                 mock.patch.object(github_bus, "run_ai_status") as reconcile:
                state = {"tasks": {"FULL-GATE-001": {"full_ci_gate": gate}}}
                github_bus.reconcile_candidate_lifecycle(self._config(), state, {"tasks": [dict(task)]}, self.REPO)
                reconcile.assert_not_called()

    def test_unobserved_timeout_with_only_missing_workflows_can_reconcile_same_sha_success(self) -> None:
        handoff = {
            "owner": "Antigravity", "reviewer": "Codex", "candidate_sha": self.SHA,
            "candidate_branch": self.BRANCH, "candidate_generation": "gen-1",
        }
        task = self._task(status="in_progress", ci_status="failure", candidate_generation="gen-1", candidate_review_handoff=handoff)
        state = {"tasks": {"FULL-GATE-001": {
            "full_ci_gate": {"candidate_sha": self.SHA, "workflows": [
                {"required": True, "status": "missing"}, {"required": True, "status": "missing"},
            ]},
            "full_ci_trigger": {"state": "unobserved_timeout", "candidate_sha": self.SHA},
        }}}
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=self._full_obs()),
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "run_ai_status") as reconcile,
        ):
            self.assertTrue(github_bus.reconcile_candidate_lifecycle(self._config(), state, {"tasks": [task]}, self.REPO))
        self.assertEqual(reconcile.call_args.kwargs["extra_env"]["CANDIDATE_CI_STATUS"], "success")

    def test_cancelled_retry_requires_complete_handoff_and_allows_success_plus_cancelled(self) -> None:
        handoff = {
            "owner": "Antigravity", "reviewer": "Codex", "candidate_sha": self.SHA,
            "candidate_branch": self.BRANCH, "candidate_generation": "gen-1",
        }
        task = self._task(
            status="in_progress", ci_status="failure", candidate_generation="gen-1",
            candidate_review_handoff=handoff,
        )
        entry = {"full_ci_gate": {"candidate_sha": self.SHA, "workflows": [
            {"required": True, "status": "success"}, {"required": True, "status": "cancelled"},
        ]}}
        self.assertTrue(github_bus._cancelled_full_ci_retry(task, entry))
        for key, value in (("owner", "Other"), ("candidate_branch", "other"), ("candidate_sha", self.OLD_SHA),
                           ("candidate_generation", "other"), ("reviewer", "Antigravity"), ("reviewer", "Claude")):
            with self.subTest(handoff_field=key):
                invalid = dict(handoff)
                invalid[key] = value
                self.assertFalse(github_bus._cancelled_full_ci_retry(
                    {**task, "candidate_review_handoff": invalid}, entry,
                ))
        timeout_entry = {
            "full_ci_gate": {"candidate_sha": self.SHA, "workflows": [
                {"required": True, "status": "missing"}, {"required": True, "status": "missing"},
            ]},
            "full_ci_trigger": {"state": "unobserved_timeout"},
        }
        self.assertFalse(github_bus._cancelled_full_ci_retry(task, timeout_entry))
        timeout_entry["full_ci_trigger"].update(candidate_sha=self.SHA, pr=self.PR_NUMBER + 1)
        self.assertFalse(github_bus._cancelled_full_ci_retry(task, timeout_entry))
        entry["full_ci_gate"]["pr"] = self.PR_NUMBER + 1
        self.assertFalse(github_bus._cancelled_full_ci_retry(task, entry))

    def test_new_dirty_observation_uses_board_transaction_and_clears_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_path = root / "ai-status.json"
            config = self._config(
                bus_state_path=root / "github-bus-state.json",
                activity_log_path=root / "events.jsonl",
                status_file=board_path,
            )
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run([
                "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                "commit", "-q", "--allow-empty", "--no-verify", "-m", "candidate",
            ], cwd=root, check=True)
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
            pr_url = f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}"
            board_path.write_text(json.dumps({"sprint": "test", "objective": "dirty", "handoffs": [], "blockers": [], "tasks": [{
                "id": "DIRTY-E2E", "title": "Dirty", "phase": "Tooling", "status": "in_progress",
                "owner": "Antigravity", "reviewer": "Codex", "depends_on": [], "artifacts": [], "next": "working",
                "last_update": "2026-12-27T01:00:00Z", "mutates_canonical": True, "candidate_lifecycle_version": 1,
            }]}))
            for command, actor, args, env in (
                ("handoff", "Antigravity", ["DIRTY-E2E", "Codex", "ready"],
                 {"CANDIDATE_SHA": sha, "CANDIDATE_BRANCH": self.BRANCH, "PR_URL": pr_url}),
                ("approve", "Codex", ["DIRTY-E2E", "same SHA"], {"REVIEWED_SHA": sha}),
            ):
                result = run_task_board_command(config, command, args, environ={"AI_NAME": actor, **env})
                self.assertTrue(result.ok, result.error)
            cancelled = self._full_obs(
                include_wb=True, changed_files=["services/api/main.py"], headRefOid=sha,
                rv_run_updates={
                    "head_sha": sha, "name": f"pr-full {sha}", "display_title": f"pr-full {sha}",
                    "conclusion": "cancelled",
                },
                wb_run_updates={
                    "head_sha": sha, "name": f"pr-full {sha}", "display_title": f"pr-full {sha}",
                    "conclusion": "cancelled",
                },
                job_overrides={
                    job: {"conclusion": "CANCELLED"}
                    for job in (*self.RV_JOBS, *self.WB_JOBS)
                },
            )
            cancelled["url"] = pr_url
            dirty = self._full_obs(headRefOid=sha, mergeStateStatus="DIRTY")
            dirty["url"] = pr_url
            with (
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", side_effect=(cancelled, dirty)),
            ):
                state = github_bus.load_bus_state(config)
                self.assertTrue(github_bus.reconcile_candidate_lifecycle(config, state, github_bus.load_status(config), self.REPO))
                cancelled_task = json.loads(board_path.read_text())["tasks"][0]
                self.assertEqual((cancelled_task["status"], cancelled_task["ci_status"]), ("in_progress", "failure"))
                self.assertIsNotNone(cancelled_task["candidate_review_handoff"])
                self.assertTrue(github_bus.reconcile_candidate_lifecycle(config, state, github_bus.load_status(config), self.REPO))
            task = json.loads(board_path.read_text())["tasks"][0]
            self.assertEqual((task["status"], task["ci_status"]), ("in_progress", "merge_conflict"))
            self.assertIsNone(task["candidate_review_handoff"])

    def test_dynamic_run_name_identity_accepts_only_same_pr_head_forms(self) -> None:
        spec = github_bus.DEFAULT_FULL_CI_GATE["workflows"][0]
        for label in ("pr-full", "pr-fast", "pr-label-only"):
            run = self._run(101, f"{label} {self.SHA}", self.RV_PATH, display_title=f"{label} {self.SHA}")
            with self.subTest(label=label):
                self.assertTrue(github_bus._workflow_matches_spec(run, spec))
                self.assertEqual(github_bus._non_full_run(run), "" if label == "pr-full" else label)
                for change in ({"event": "push"}, {"path": ""}, {"path": self.WB_PATH},
                               {"head_sha": self.OLD_SHA}):
                    self.assertFalse(github_bus._workflow_matches_spec({**run, **change}, spec))
        self.assertEqual(
            github_bus._non_full_run(self._run(
                101, f"pr-fast {self.SHA}", ".github/workflows/other.yml",
                display_title=f"pr-fast {self.SHA}",
            )),
            "",
        )
        for name in ("", f"pr-full {self.OLD_SHA}", f"pr-other {self.SHA}"):
            run = self._run(101, name, self.RV_PATH, display_title=name)
            with self.subTest(name=name):
                self.assertFalse(github_bus._workflow_matches_spec(run, spec))

    def test_cancelled_run_never_overrides_merge_conflict(self) -> None:
        task = self._task(ci_status="merge_conflict")
        observation = self._full_obs(rv_run_updates={"conclusion": "cancelled"})
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=observation),
            mock.patch.object(github_bus, "run_ai_status") as reconcile,
        ):
            self.assertFalse(github_bus.reconcile_candidate_lifecycle(self._config(), {"tasks": {}}, {"tasks": [task]}, self.REPO))
        reconcile.assert_not_called()

    def test_approved_candidate_ci_failure_is_not_auto_recovered(self) -> None:
        handoff = {
            "owner": "Antigravity",
            "reviewer": "Codex",
            "candidate_sha": self.SHA,
            "candidate_branch": self.BRANCH,
            "candidate_generation": "gen-1",
        }
        base_task = self._task(
            status="in_progress",
            ci_status="failure",
            reviewed_sha=self.SHA,
            candidate_sha=self.SHA,
            candidate_branch=self.BRANCH,
            candidate_generation="gen-1",
            candidate_review_handoff=handoff,
        )
        self.assertFalse(github_bus.awaiting_ci_recovery(base_task))

        cases = (
            (
                "fast_only",
                {
                    "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
                    "state": "OPEN",
                    "baseRefName": "dev",
                    "headRefName": self.BRANCH,
                    "headRefOid": self.SHA,
                    "mergeStateStatus": "CLEAN",
                    "mergeCommit": None,
                    "statusCheckRollup": [self._check(301, "Fast validation", "fast-validate")],
                    "workflowRuns": [
                        self._run(301, "Fast validation", ".github/workflows/fast-validation.yml", workflow_id=300)
                    ],
                    "changedFiles": ["tools/development-orchestrator/github_bus.py"],
                },
            ),
            (
                "skipped_job",
                self._full_obs(job_overrides={"db-repository-tests": {"conclusion": "SKIPPED"}}),
            ),
            (
                "lookup_failed",
                self._full_obs(workflowRunLookupFailed=True),
            ),
            (
                "full_ci_passed",
                self._full_obs(),
            ),
        )
        for label, obs in cases:
            with self.subTest(case=label):
                with (
                    mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                    mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                    mock.patch.object(github_bus, "write_activity_log"),
                    mock.patch.object(github_bus, "run_ai_status") as run_ai_status,
                ):
                    changed = github_bus.reconcile_candidate_lifecycle(
                        self._config(), {"tasks": {}}, {"tasks": [dict(base_task)]}, self.REPO
                    )
                self.assertFalse(changed, label)
                run_ai_status.assert_not_called()

    def test_target_branch_mismatch_blocks_trigger_reconcile_and_merge(self) -> None:
        bad_cases = (
            ("pr_base_main", self._full_obs(baseRefName="main")),
            ("pr_base_missing", self._full_obs(baseRefName="")),
            (
                "run_pr_base_main",
                self._full_obs(rv_run_updates={"pull_requests": [{"number": self.PR_NUMBER, "base": {"ref": "main"}}]}),
            ),
            (
                "run_pr_base_missing",
                self._full_obs(rv_run_updates={"pull_requests": [{"number": self.PR_NUMBER}]}),
            ),
            (
                "run_pr_empty",
                self._full_obs(rv_run_updates={"pull_requests": []}),
            ),
        )
        for label, obs in bad_cases:
            with self.subTest(case=label):
                gate = github_bus.evaluate_full_ci_gate(
                    self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs, candidate_branch=self.BRANCH
                )
                self.assertFalse(gate["satisfied"], label)
                if label.startswith("pr_base_"):
                    self.assertEqual(gate["reason"], "base_branch_mismatch")
                else:
                    self.assertEqual(gate["reason"], "missing_workflow_run")

                changed, run_gh, _ = self._try_auto_merge(obs)
                self.assertFalse(changed, label)
                run_gh.assert_not_called()

                with (
                    mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                    mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                    mock.patch.object(github_bus, "write_activity_log"),
                    mock.patch.object(github_bus, "run_ai_status") as run_ai_status,
                ):
                    github_bus.reconcile_candidate_lifecycle(
                        self._config(), {"tasks": {}}, {"tasks": [self._task(ci_status="queued")]}, self.REPO
                    )
                if run_ai_status.called:
                    self.assertNotEqual(
                        run_ai_status.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                        "success",
                        label,
                    )

        # Trigger must never label a PR whose target branch is not the configured base branch.
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(
                github_bus,
                "candidate_pr_observation",
                return_value=self._full_obs(baseRefName="main", workflowRuns=[], statusCheckRollup=[]),
            ),
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "run_gh") as run_gh,
        ):
            self.assertFalse(
                github_bus.trigger_candidate_full_ci(
                    self._config(), {"tasks": {}}, {"tasks": [self._task(ci_status="queued")]}, self.REPO
                )
            )
        run_gh.assert_not_called()

        # Even with full_ci_gate disabled, auto-merge must refuse a mismatched base branch.
        cfg_disabled = self._config()
        cfg_disabled["github_bus"]["full_ci_gate"] = {"enabled": False}
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=self._full_obs(baseRefName="main")),
            mock.patch.object(github_bus, "integrates_cleanly_with_dev", return_value=(True, "ok")),
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "run_gh") as run_gh,
        ):
            self.assertFalse(
                github_bus.request_candidate_auto_merge(
                    cfg_disabled, {"tasks": {}}, {"tasks": [self._task()]}, self.REPO
                )
            )
        run_gh.assert_not_called()

        # Positive case: matching configured base branch ("dev" and custom "release") succeeds.
        changed, run_gh, _ = self._try_auto_merge(self._full_obs(baseRefName="dev"))
        self.assertTrue(changed)
        run_gh.assert_called_once()

        cfg_release = self._config()
        cfg_release["github_bus"]["default_branch"] = "release"
        obs_release = self._full_obs(
            baseRefName="release",
            rv_run_updates={"pull_requests": [{"number": self.PR_NUMBER, "base": {"ref": "release"}}]},
        )
        gate_release = github_bus.evaluate_full_ci_gate(
            cfg_release, self.REPO, self.PR_NUMBER, self.SHA, obs_release, candidate_branch=self.BRANCH
        )
        self.assertTrue(gate_release["satisfied"])
        gate_wrong_release = github_bus.evaluate_full_ci_gate(
            cfg_release, self.REPO, self.PR_NUMBER, self.SHA, self._full_obs(baseRefName="dev"), candidate_branch=self.BRANCH
        )
        self.assertFalse(gate_wrong_release["satisfied"])
        self.assertEqual(gate_wrong_release["reason"], "base_branch_mismatch")

    def test_running_or_incomplete_rollup_blocks_merge_and_never_reconciles_success(self) -> None:
        obs_missing_run = self._full_obs(
            extra_checks=[self._check(301, "Fast validation", "fast", status="IN_PROGRESS", conclusion=None)]
        )
        obs_in_progress_run = self._full_obs(
            extra_checks=[self._check(301, "Fast validation", "fast", status="IN_PROGRESS", conclusion=None)],
            extra_runs=[
                self._run(
                    301,
                    "Fast validation",
                    ".github/workflows/fast.yml",
                    workflow_id=300,
                    status="in_progress",
                    conclusion=None,
                )
            ],
        )
        obs_external_pending = self._full_obs(
            extra_checks=[{"name": "external-policy", "status": "IN_PROGRESS", "conclusion": None}]
        )
        cases = (
            ("missing_run_301_metadata", obs_missing_run, True, "check_rollup_provenance_incomplete"),
            ("in_progress_run_301", obs_in_progress_run, False, "check_rollup_running"),
            ("external_check_in_progress", obs_external_pending, False, "check_rollup_running"),
        )
        for label, obs, expect_lookup_failed, expect_reason in cases:
            with self.subTest(case=label):
                self.assertEqual(github_bus.candidate_ci_status(obs)[0], "running", label)
                gate = github_bus.evaluate_full_ci_gate(
                    self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs, candidate_branch=self.BRANCH
                )
                self.assertFalse(gate["satisfied"], label)
                self.assertEqual(gate["lookup_failed"], expect_lookup_failed, label)
                self.assertEqual(gate["reason"], expect_reason, label)
                self.assertTrue(gate["required_workflows_satisfied"], label)

                changed, run_gh, _ = self._try_auto_merge(obs)
                self.assertFalse(changed, label)
                run_gh.assert_not_called()

                with (
                    mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                    mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                    mock.patch.object(github_bus, "write_activity_log"),
                    mock.patch.object(github_bus, "run_ai_status") as run_ai_status,
                ):
                    github_bus.reconcile_candidate_lifecycle(
                        self._config(), {"tasks": {}}, {"tasks": [self._task(ci_status="queued")]}, self.REPO
                    )
                run_ai_status.assert_called_once()
                self.assertEqual(
                    run_ai_status.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                    "running",
                    label,
                )

                bus_state = {"tasks": {}}
                with (
                    mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                    mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                    mock.patch.object(github_bus, "write_activity_log"),
                    mock.patch.object(github_bus, "run_gh") as run_gh,
                ):
                    github_bus.trigger_candidate_full_ci(
                        self._config(), bus_state, {"tasks": [self._task(ci_status="running")]}, self.REPO
                    )
                run_gh.assert_not_called()
                self.assertNotEqual((bus_state["tasks"]["FULL-GATE-001"].get("full_ci_trigger") or {}).get("state"), "reused_existing")

        # Once the extra workflow and check complete with SUCCESS, reconcile writes success and merge proceeds.
        obs_all_green = self._full_obs(
            extra_checks=[self._check(301, "Fast validation", "fast", status="COMPLETED", conclusion="SUCCESS")],
            extra_runs=[
                self._run(
                    301,
                    "Fast validation",
                    ".github/workflows/fast.yml",
                    workflow_id=300,
                    status="completed",
                    conclusion="success",
                )
            ],
        )
        with (
            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
            mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_all_green),
            mock.patch.object(github_bus, "write_activity_log"),
            mock.patch.object(github_bus, "run_ai_status") as run_ai_status,
        ):
            github_bus.reconcile_candidate_lifecycle(
                self._config(), {"tasks": {}}, {"tasks": [self._task(ci_status="running")]}, self.REPO
            )
        run_ai_status.assert_called_once()
        self.assertEqual(
            run_ai_status.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
            "success",
        )
        changed, run_gh, _ = self._try_auto_merge(obs_all_green)
        self.assertTrue(changed)
        run_gh.assert_called_once()

    def test_trigger_persists_intent_before_label_and_crash_restart_never_duplicates(self) -> None:
        from datetime import datetime, timezone

        def make_fake_gh(labels: list[str], ops: list[str]):
            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), "")
                if "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    ops.append(f"remove:{lbl}")
                    if lbl in labels:
                        labels.remove(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    ops.append(f"add:{lbl}")
                    if lbl not in labels:
                        labels.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            return fake_run_gh

        obs = self._full_obs(workflowRuns=[], statusCheckRollup=[])
        orig_persist = github_bus._persist_bus_state_if_configured
        t0 = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)

        # Subcase 1: Crash on 1st persist (dispatching intent) before --add-label runs.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            labels: list[str] = []
            ops: list[str] = []
            persist_calls = [0]

            def crash_first(c, s):
                persist_calls[0] += 1
                if persist_calls[0] == 1:
                    raise RuntimeError("crash before dispatching persist")
                return orig_persist(c, s)

            bs = github_bus.load_bus_state(cfg)
            with (
                mock.patch.object(github_bus, "_iso_now_dt", return_value=t0),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "_persist_bus_state_if_configured", side_effect=crash_first),
            ):
                with self.assertRaisesRegex(RuntimeError, "crash before dispatching"):
                    github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO)
                self.assertEqual(ops, [])
                reloaded = github_bus.load_bus_state(cfg)
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [self._task(ci_status="queued")]}, self.REPO))
            self.assertEqual(ops, ["add:ci-full"])

        # Subcase 2: Crash on 2nd persist (after dispatching persisted and GitHub applied label, before triggered persisted).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "log.jsonl"
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=log_path)
            labels = []
            ops = []
            persist_calls = [0]

            def crash_second(c, s):
                persist_calls[0] += 1
                if persist_calls[0] == 2:
                    raise RuntimeError("crash before triggered persist")
                return orig_persist(c, s)

            bs = github_bus.load_bus_state(cfg)
            with (
                mock.patch.object(github_bus, "_iso_now_dt", return_value=t0),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "_persist_bus_state_if_configured", side_effect=crash_second),
            ):
                with self.assertRaisesRegex(RuntimeError, "crash before triggered"):
                    github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO)
                self.assertEqual(ops, ["add:ci-full"])
                reloaded = github_bus.load_bus_state(cfg)
                self.assertEqual(reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "dispatching")
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [self._task(ci_status="queued")]}, self.REPO))
            self.assertEqual(ops, ["add:ci-full"])
            trigger = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
            self.assertEqual((trigger["state"], trigger["reconciled_from"]), ("triggered", "dispatching"))
            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertIn("candidate_full_ci_trigger_reconciled", events)

        # Subcase 3: Stale label from old SHA; crash after removing_stale_label persisted and --remove-label ran.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            labels = ["ci-full"]
            ops = []
            persist_calls = [0]

            def crash_after_remove(c, s):
                persist_calls[0] += 1
                if persist_calls[0] == 2:
                    raise RuntimeError("crash after stale remove")
                return orig_persist(c, s)

            bs = github_bus.load_bus_state(cfg)
            bs["tasks"]["FULL-GATE-001"] = {
                "full_ci_trigger": {"candidate_sha": self.OLD_SHA, "state": "triggered"}
            }
            orig_persist(cfg, bs)
            with (
                mock.patch.object(github_bus, "_iso_now_dt", return_value=t0),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "_persist_bus_state_if_configured", side_effect=crash_after_remove),
            ):
                with self.assertRaisesRegex(RuntimeError, "crash after stale remove"):
                    github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO)
                self.assertEqual(ops, ["remove:ci-full"])
                reloaded = github_bus.load_bus_state(cfg)
                self.assertEqual(reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "removing_stale_label")
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [self._task(ci_status="queued")]}, self.REPO))
            self.assertEqual(ops, ["remove:ci-full", "add:ci-full"])
            self.assertEqual(reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "triggered")

    def test_trigger_lost_response_reconciles_label_without_duplicate_resend(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "log.jsonl"
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=log_path)
            obs = self._full_obs(workflowRuns=[], statusCheckRollup=[])
            labels: list[str] = []
            ops: list[str] = []
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]

            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), "")
                if "--add-label" in args:
                    ops.append("add:ci-full")
                    labels.append("ci-full")
                    raise github_bus.GitHubBusError("timed out waiting for response")
                self.fail(f"Unexpected run_gh call: {args}")

            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
            ):
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "unknown")
                # Backoff still active -> no poll.
                now_box[0] += timedelta(seconds=10)
                self.assertFalse(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                # After backoff -> sees label on PR and reconciles without remove/add.
                now_box[0] += timedelta(seconds=25)
                reloaded = github_bus.load_bus_state(cfg)
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))

            self.assertEqual(ops, ["add:ci-full"])
            trigger = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
            self.assertEqual((trigger["state"], trigger["reconciled_from"]), ("triggered", "unknown"))
            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertIn("candidate_full_ci_trigger_failed", events)
            self.assertIn("candidate_full_ci_trigger_reconciled", events)

    def test_trigger_delayed_run_waits_then_marks_run_observed(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "log.jsonl"
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=log_path)
            obs_empty = self._full_obs(workflowRuns=[], statusCheckRollup=[])
            obs_running = self._full_obs(rv_run_updates={"status": "in_progress", "conclusion": None})
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            ops: list[str] = []

            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"labels": []}), "")
                if "--add-label" in args:
                    ops.append("add:ci-full")
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                    now_box[0] += timedelta(seconds=60)
                    self.assertFalse(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_running):
                    now_box[0] += timedelta(seconds=20)
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                    now_box[0] += timedelta(seconds=120)
                    self.assertFalse(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))

            self.assertEqual(ops, ["add:ci-full"])
            self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "run_observed")
            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertIn("candidate_full_ci_run_observed", events)

    def test_trigger_unobserved_run_recovers_bounded_and_records_timeout(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "log.jsonl"
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=log_path)
            obs_empty = self._full_obs(workflowRuns=[], statusCheckRollup=[])
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels: list[str] = []
            ops: list[str] = []

            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), "")
                if "--remove-label" in args:
                    ops.append("remove:ci-full")
                    if "ci-full" in labels:
                        labels.remove("ci-full")
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--add-label" in args:
                    ops.append("add:ci-full")
                    if "ci-full" not in labels:
                        labels.append("ci-full")
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty),
                mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
            ):
                # T0: initial trigger
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ["add:ci-full"])
                # T0 + 125s: timeout with no run -> bounded recovery remove+add
                now_box[0] += timedelta(seconds=125)
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ["add:ci-full", "remove:ci-full", "add:ci-full"])
                trigger = bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual((trigger["state"], trigger["attempts"], trigger["unobserved_recovery_attempts"]), ("triggered", 2, 1))
                # T0 + 250s: still no run -> terminal unobserved_timeout (no infinite loop)
                now_box[0] += timedelta(seconds=125)
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                trigger = bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trigger["state"], "unobserved_timeout")
                self.assertTrue(trigger.get("last_error"))
                # Subsequent poll -> no-op
                now_box[0] += timedelta(seconds=300)
                ops_before = list(ops)
                self.assertFalse(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ops_before)

            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertEqual(events.count("candidate_full_ci_run_missing"), 2)
            self.assertEqual(events.count("candidate_full_ci_trigger_unobserved"), 1)

    def test_partial_workflow_observation_tracks_late_second_workflow_across_restart(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "log.jsonl"
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=log_path)
            obs_empty = self._full_obs(
                changed_files=["services/x.py"], workflowRuns=[], statusCheckRollup=[]
            )
            obs_rv_only = self._full_obs(
                changed_files=["services/x.py"],
                rv_run_updates={"status": "in_progress", "conclusion": None},
            )
            obs_both_running = self._full_obs(
                include_wb=True,
                changed_files=["services/x.py"],
                rv_run_updates={"status": "in_progress", "conclusion": None},
                wb_run_updates={"status": "in_progress", "conclusion": None},
            )
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            ops: list[str] = []

            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(args, 0, json.dumps({"labels": []}), "")
                if "--add-label" in args:
                    ops.append("add:ci-full")
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--remove-label" in args:
                    ops.append("remove:ci-full")
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
            ):
                # T0: nothing running yet -> trigger once
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "triggered")
                # T+10s: RV started, WB still missing -> must NOT mark run_observed
                now_box[0] += timedelta(seconds=10)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_rv_only):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                trigger = bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trigger["state"], "triggered")
                self.assertEqual(trigger["observed_workflows"], {"Repository validation": 101})
                self.assertEqual(trigger["missing_workflows"], ["Workbench browser"])
                # Reload from disk (cross-restart); T+60s WB appears late -> run_observed, no duplicate trigger
                reloaded = github_bus.load_bus_state(cfg)
                now_box[0] += timedelta(seconds=50)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_both_running):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                trigger = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trigger["state"], "run_observed")
                self.assertEqual(
                    trigger["observed_workflows"],
                    {"Repository validation": 101, "Workbench browser": 201},
                )
                self.assertEqual(trigger["missing_workflows"], [])

            self.assertEqual(ops, ["add:ci-full"])
            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertIn("candidate_full_ci_partial_run_observed", events)
            self.assertIn("candidate_full_ci_run_observed", events)

    def test_partial_workflow_permanent_absence_times_out_without_rerunning_started_and_fails_reconcile(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "log.jsonl"
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=log_path)
            obs_empty = self._full_obs(
                changed_files=["services/x.py"], workflowRuns=[], statusCheckRollup=[]
            )
            obs_rv_in_progress = self._full_obs(
                changed_files=["services/x.py"],
                rv_run_updates={"status": "in_progress", "conclusion": None},
            )
            obs_rv_success_wb_missing = self._full_obs(changed_files=["services/x.py"])
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels: list[str] = []
            ops: list[str] = []
            obs_calls = [0]
            current_obs = [obs_empty]

            def obs_fn(_repo: str, _num: int) -> dict:
                obs_calls[0] += 1
                return current_obs[0]

            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), ""
                    )
                if "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    ops.append(f"add:{lbl}")
                    if lbl not in labels:
                        labels.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    ops.append(f"remove:{lbl}")
                    if lbl in labels:
                        labels.remove(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", side_effect=obs_fn),
                mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
            ):
                # T0: empty -> add:ci-full once
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "triggered")
                # T+10s: RV active, WB missing -> stays triggered (NOT run_observed)
                now_box[0] += timedelta(seconds=10)
                current_obs[0] = obs_rv_in_progress
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "triggered")
                # Cross-restart reload; T+610s: RV succeeded, WB still missing -> polls & times out without re-triggering
                reloaded = github_bus.load_bus_state(cfg)
                before_timeout_calls = obs_calls[0]
                now_box[0] += timedelta(seconds=600)
                current_obs[0] = obs_rv_success_wb_missing
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                self.assertEqual(obs_calls[0], before_timeout_calls + 1)
                trigger = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trigger["state"], "unobserved_timeout")
                self.assertTrue(trigger["partial_timeout"])
                self.assertEqual(trigger["recovery_skipped_reason"], "already_started_workflows_present")
                self.assertEqual(trigger["missing_workflows"], ["Workbench browser"])
                self.assertEqual(trigger["observed_workflows"], {"Repository validation": 101})
                self.assertIn("Workbench browser", trigger["last_error"])
                # T+1210s: terminal unobserved_timeout -> no-op, never re-adds label
                now_box[0] += timedelta(seconds=600)
                self.assertFalse(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))

                # Reconcile surfaces failure instead of leaving task queued forever.
                with mock.patch.object(github_bus, "run_ai_status") as run_ai_status:
                    self.assertTrue(
                        github_bus.reconcile_candidate_lifecycle(cfg, reloaded, {"tasks": [task]}, self.REPO)
                    )
                run_ai_status.assert_called_once()
                self.assertEqual(
                    run_ai_status.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                    "failure",
                )
                self.assertIn("Workbench browser", run_ai_status.call_args.args[3])

            self.assertEqual(ops, ["add:ci-full"])
            events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
            self.assertIn("candidate_full_ci_run_missing", events)
            self.assertIn("candidate_full_ci_trigger_unobserved", events)

    def test_pr_changed_files_count_validation_rejects_empty_truncated_invalid_and_allows_zero_or_rename(self) -> None:
        # 1) Missing changedFiles count with empty page or blank filename fails closed (never no_matching_paths).
        for label, payload in (
            ("empty_page_no_count", [[]]),
            ("blank_filename_no_count", [[{"filename": " "}]]),
        ):
            with self.subTest(case=label):
                obs = self._full_obs()
                del obs["changedFiles"]

                def fake_gh(args: list[str], payload=payload):
                    if args[:2] == ["pr", "view"] and "changedFiles" in args:
                        return {}
                    return payload

                with mock.patch.object(github_bus, "gh_json", side_effect=fake_gh):
                    gate = github_bus.evaluate_full_ci_gate(
                        self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs, candidate_branch=self.BRANCH
                    )
                self.assertFalse(gate["satisfied"], label)
                self.assertTrue(gate["lookup_failed"], label)
                self.assertEqual(gate["reason"], "pr_files_lookup_failed", label)

        # 2) Authoritative count > returned rows (truncated), blank filename, invalid previous_filename -> fail closed.
        mismatch_cases = (
            ("truncated_count_2_got_1", 2, [[{"filename": "docs/a.md"}]]),
            ("blank_filename_with_count_1", 1, [[{"filename": " "}]]),
            ("blank_previous_filename", 1, [[{"filename": "docs/new.md", "previous_filename": " "}]]),
            ("empty_page_with_count_1", 1, [[]]),
        )
        for label, count, payload in mismatch_cases:
            with self.subTest(case=label):
                obs = self._full_obs(changedFiles=count)
                with mock.patch.object(github_bus, "gh_json", return_value=payload):
                    gate = github_bus.evaluate_full_ci_gate(
                        self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs, candidate_branch=self.BRANCH
                    )
                self.assertFalse(gate["satisfied"], label)
                self.assertTrue(gate["lookup_failed"], label)
                self.assertEqual(gate["reason"], "pr_files_lookup_failed", label)

        # 3) Synthetic empty list without authoritative changedFilesCount=0 or blank entry -> invalid.
        for label, obs in (
            ("empty_list_without_count", self._full_obs(changedFiles=[])),
            ("blank_str_in_list", self._full_obs(changedFiles=[" "])),
            ("list_count_mismatch", self._full_obs(changedFiles=["docs/a.md"], changedFilesCount=2)),
            ("bool_changed_files", self._full_obs(changedFiles=True)),
        ):
            with self.subTest(case=label):
                gate = github_bus.evaluate_full_ci_gate(
                    self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs, candidate_branch=self.BRANCH
                )
                self.assertFalse(gate["satisfied"], label)
                self.assertTrue(gate["lookup_failed"], label)
                self.assertEqual(gate["reason"], "pr_files_lookup_invalid", label)

        # 4) Valid zero-change PR (authoritative changedFiles=0 and empty page) -> allowed, WB not required.
        obs_zero = self._full_obs(changedFiles=0)
        with mock.patch.object(github_bus, "gh_json", return_value=[[]]):
            gate_zero = github_bus.evaluate_full_ci_gate(
                self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs_zero, candidate_branch=self.BRANCH
            )
        self.assertTrue(gate_zero["satisfied"])
        self.assertFalse(gate_zero["lookup_failed"])
        wb_zero = next(item for item in gate_zero["workflows"] if item["workflow"] == "Workbench browser")
        self.assertFalse(wb_zero["required"])
        self.assertEqual(wb_zero["reason"], "no_matching_paths")
        self.assertEqual(wb_zero["checked_files_count"], 0)

        # 5) Normal non-Workbench rename counts as 1 row -> allowed, WB not required.
        obs_rename = self._full_obs(changedFiles=1)
        with mock.patch.object(
            github_bus,
            "gh_json",
            return_value=[[{"filename": "docs/new.md", "previous_filename": "docs/old.md"}]],
        ):
            gate_rename = github_bus.evaluate_full_ci_gate(
                self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs_rename, candidate_branch=self.BRANCH
            )
        self.assertTrue(gate_rename["satisfied"])
        self.assertFalse(gate_rename["lookup_failed"])
        wb_rename = next(item for item in gate_rename["workflows"] if item["workflow"] == "Workbench browser")
        self.assertFalse(wb_rename["required"])
        self.assertEqual(wb_rename["reason"], "no_matching_paths")

        # 6) Workbench rename counts as 1 row and requires Workbench browser.
        obs_wb_rename = self._full_obs(include_wb=False, changedFiles=1)
        with mock.patch.object(
            github_bus,
            "gh_json",
            return_value=[[{"filename": "docs/moved.md", "previous_filename": "services/old.py"}]],
        ):
            gate_wb_rename = github_bus.evaluate_full_ci_gate(
                self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs_wb_rename, candidate_branch=self.BRANCH
            )
        self.assertFalse(gate_wb_rename["satisfied"])
        self.assertFalse(gate_wb_rename["lookup_failed"])
        self.assertEqual(gate_wb_rename["reason"], "missing_workflow_run")

        # 7) candidate_pr_observation requests and preserves authoritative integer changedFiles.
        captured_args: list[list[str]] = []

        def fake_pr_view(args: list[str]):
            captured_args.append(args)
            return {
                "url": f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}",
                "state": "OPEN",
                "baseRefName": "dev",
                "headRefName": self.BRANCH,
                "headRefOid": self.SHA,
                "changedFiles": 3,
                "statusCheckRollup": [],
            }

        with mock.patch.object(github_bus, "gh_json", side_effect=fake_pr_view):
            observed = github_bus.candidate_pr_observation(self.REPO, self.PR_NUMBER)
        self.assertEqual(observed["changedFiles"], 3)
        self.assertIn("changedFiles", captured_args[0][-1].split(","))

    def test_workflow_identity_requires_declared_path_and_name(self) -> None:
        bad_variants = (
            ("missing_path", lambda run: run.pop("path", None)),
            ("blank_path", lambda run: run.update(path="   ")),
            ("none_path", lambda run: run.update(path=None)),
            ("wrong_path_same_name", lambda run: run.update(path=".github/workflows/spoof.yml")),
            ("missing_name", lambda run: run.pop("name", None)),
            ("wrong_name_same_path", lambda run: run.update(name="Other workflow")),
        )
        for label, mutate in bad_variants:
            with self.subTest(case=label):
                obs = self._full_obs()
                mutate(obs["workflowRuns"][0])
                gate = github_bus.evaluate_full_ci_gate(
                    self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs, candidate_branch=self.BRANCH
                )
                self.assertFalse(gate["satisfied"], label)
                self.assertEqual(gate["reason"], "missing_workflow_run", label)
                changed, run_gh, _ = self._try_auto_merge(obs)
                self.assertFalse(changed, label)
                run_gh.assert_not_called()

        # Positive case: complete matching path + name succeeds.
        obs_ok = self._full_obs()
        gate_ok = github_bus.evaluate_full_ci_gate(
            self._config(), self.REPO, self.PR_NUMBER, self.SHA, obs_ok, candidate_branch=self.BRANCH
        )
        self.assertTrue(gate_ok["satisfied"])
        changed, run_gh, _ = self._try_auto_merge(obs_ok)
        self.assertTrue(changed)
        run_gh.assert_called_once()

    def test_partial_workflow_transient_empty_preserves_history_and_times_out_without_retrigger(self) -> None:
        from datetime import datetime, timedelta, timezone

        def make_fake_gh(labels: list[str], ops: list[str]):
            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), ""
                    )
                if "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    ops.append(f"add:{lbl}")
                    if lbl not in labels:
                        labels.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    ops.append(f"remove:{lbl}")
                    if lbl in labels:
                        labels.remove(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            return fake_run_gh

        obs_empty = self._full_obs(
            changed_files=["services/x.py"], workflowRuns=[], statusCheckRollup=[]
        )
        obs_rv_in_progress = self._full_obs(
            changed_files=["services/x.py"],
            rv_run_updates={"status": "in_progress", "conclusion": None},
        )
        obs_both_running = self._full_obs(
            include_wb=True,
            changed_files=["services/x.py"],
            rv_run_updates={"status": "in_progress", "conclusion": None},
            wb_run_updates={"status": "in_progress", "conclusion": None},
        )
        obs_both_success = self._full_obs(include_wb=True, changed_files=["services/x.py"])

        # Subcase 1: T+10 sees RV, reload, T+30 transient empty keeps history, T+610 empty times out without re-adding.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "log.jsonl"
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=log_path)
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels: list[str] = []
            ops: list[str] = []
            current_obs = [obs_empty]
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", side_effect=lambda *_: current_obs[0]),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
            ):
                # T0: empty -> add:ci-full once
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ["add:ci-full"])
                # T+10s: RV active -> observed_workflows has RV:101
                now_box[0] += timedelta(seconds=10)
                current_obs[0] = obs_rv_in_progress
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(
                    bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["observed_workflows"],
                    {"Repository validation": 101},
                )
                # Cross-restart reload; T+30s transient empty -> preserves history, no remove/add
                reloaded = github_bus.load_bus_state(cfg)
                now_box[0] += timedelta(seconds=20)
                current_obs[0] = obs_empty
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                trigger = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trigger["state"], "triggered")
                self.assertEqual(trigger["observed_workflows"], {"Repository validation": 101})
                self.assertEqual(trigger["missing_workflows"], ["Repository validation", "Workbench browser"])
                # Repeated transient empty poll -> no further change or re-trigger
                self.assertFalse(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ["add:ci-full"])
                # T+610s still empty (label still present) -> partial unobserved_timeout without remove/add
                now_box[0] += timedelta(seconds=580)
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                trigger = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trigger["state"], "unobserved_timeout")
                self.assertTrue(trigger["partial_timeout"])
                self.assertEqual(trigger["recovery_skipped_reason"], "already_started_workflows_present")
                self.assertEqual(trigger["observed_workflows"], {"Repository validation": 101})
                self.assertEqual(trigger["currently_observed_workflows"], {})
                self.assertEqual(ops, ["add:ci-full"])
                # Reconcile surfaces failure instead of leaving task queued forever.
                with mock.patch.object(github_bus, "run_ai_status") as run_ai_status:
                    self.assertTrue(
                        github_bus.reconcile_candidate_lifecycle(cfg, reloaded, {"tasks": [task]}, self.REPO)
                    )
                run_ai_status.assert_called_once()
                self.assertEqual(
                    run_ai_status.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                    "failure",
                )

            # Current-round merge gate must still refuse merge on empty observation.
            changed, merge_gh, _ = self._try_auto_merge(obs_empty, bus_state=reloaded)
            self.assertFalse(changed)
            merge_gh.assert_not_called()

        # Subcase 2: transient empty before deadline followed by both runs appearing -> run_observed and mergeable.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels = []
            ops = []
            current_obs = [obs_empty]
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", side_effect=lambda *_: current_obs[0]),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
            ):
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                now_box[0] += timedelta(seconds=10)
                current_obs[0] = obs_rv_in_progress
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                reloaded = github_bus.load_bus_state(cfg)
                now_box[0] += timedelta(seconds=20)
                current_obs[0] = obs_empty
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                self.assertEqual(
                    reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["observed_workflows"],
                    {"Repository validation": 101},
                )
                now_box[0] += timedelta(seconds=30)
                current_obs[0] = obs_both_running
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                trigger = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trigger["state"], "run_observed")
                self.assertEqual(
                    trigger["observed_workflows"],
                    {"Repository validation": 101, "Workbench browser": 201},
                )
            self.assertEqual(ops, ["add:ci-full"])
            changed, merge_gh, _ = self._try_auto_merge(obs_both_success, bus_state=reloaded)
            self.assertTrue(changed)
            merge_gh.assert_called_once()

    def test_unpassable_completed_workflow_or_jobs_converge_to_failure_with_reason(self) -> None:
        from datetime import datetime, timedelta, timezone

        variants = (
            ("missing_jobs", self._full_obs(rv_jobs=("validate",)), ("db-migration-lifecycle", "db-repository-tests")),
            (
                "skipped_job",
                self._full_obs(job_overrides={"db-repository-tests": {"conclusion": "SKIPPED"}}),
                ("db-repository-tests", "non-SUCCESS"),
            ),
            ("neutral_workflow", self._full_obs(rv_run_updates={"conclusion": "neutral"}), ("NEUTRAL",)),
            ("empty_conclusion_workflow", self._full_obs(rv_run_updates={"conclusion": ""}), ("empty",)),
        )
        for mode in ("initial", "post_trigger"):
            for label, obs, expected_tokens in variants:
                with self.subTest(mode=mode, case=label):
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        log_path = root / "log.jsonl"
                        cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=log_path)
                        bs = github_bus.load_bus_state(cfg)
                        if mode == "post_trigger":
                            bs["tasks"]["FULL-GATE-001"] = {
                                "full_ci_trigger": {"candidate_sha": self.SHA, "state": "triggered"}
                            }
                            github_bus.save_bus_state(cfg, bs)
                        task = self._task(ci_status="running")
                        now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
                        with (
                            mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                            mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                            mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                            mock.patch.object(github_bus, "run_gh") as run_gh,
                        ):
                            # T0: enters settling window (queued), does not re-add label.
                            with mock.patch.object(github_bus, "run_ai_status") as ras:
                                self.assertTrue(
                                    github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [task]}, self.REPO)
                                )
                            self.assertEqual(
                                ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                                "queued",
                            )
                            self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_unpassable"]["state"], "settling")
                            github_bus.trigger_candidate_full_ci(
                                cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO
                            )
                            run_gh.assert_not_called()

                            # T+20s (still within 60s window): stays queued after reload.
                            reloaded = github_bus.load_bus_state(cfg)
                            now_box[0] += timedelta(seconds=20)
                            task_queued = self._task(
                                ci_status="queued",
                                ci_run_url=f"https://github.com/{self.REPO}/actions/runs/101",
                            )
                            with mock.patch.object(github_bus, "run_ai_status") as ras:
                                github_bus.reconcile_candidate_lifecycle(
                                    cfg, reloaded, {"tasks": [task_queued]}, self.REPO
                                )
                            ras.assert_not_called()
                            self.assertEqual(
                                reloaded["tasks"]["FULL-GATE-001"]["full_ci_unpassable"]["state"], "settling"
                            )

                            # T+65s (past 60s window): converges to failure with explicit cause.
                            now_box[0] += timedelta(seconds=45)
                            with mock.patch.object(github_bus, "run_ai_status") as ras:
                                self.assertTrue(
                                    github_bus.reconcile_candidate_lifecycle(
                                        cfg, reloaded, {"tasks": [task_queued]}, self.REPO
                                    )
                                )
                            ras.assert_called_once()
                            self.assertEqual(
                                ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                                "failure",
                            )
                            msg = ras.call_args.args[3]
                            self.assertIn("Repository validation", msg)
                            self.assertIn("101", msg)
                            for token in expected_tokens:
                                self.assertIn(token, msg)
                            self.assertEqual(
                                reloaded["tasks"]["FULL-GATE-001"]["full_ci_unpassable"]["state"], "failed"
                            )
                            run_gh.assert_not_called()
                        events = [json.loads(line)["type"] for line in log_path.read_text().splitlines()]
                        self.assertIn("candidate_full_ci_unpassable_observed", events)
                        self.assertIn("candidate_full_ci_unpassable_failed", events)

        # End-to-end board transition: converged failure returns approved task to owner (in_progress), not auto-recovered.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_path = root / "ai-status.json"
            log_path = root / "ai-activity-log.jsonl"
            bus_state_path = root / "github-bus-state.json"
            cfg = self._config(bus_state_path=bus_state_path, activity_log_path=log_path, status_file=board_path)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                 "commit", "-q", "--allow-empty", "--no-verify", "-m", "v1"],
                cwd=root, check=True,
            )
            sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
            ).stdout.strip()
            pr_url = f"https://github.com/{self.REPO}/pull/{self.PR_NUMBER}"
            board_path.write_text(json.dumps({
                "sprint": "test", "objective": "unpassable convergence", "handoffs": [], "blockers": [],
                "tasks": [{
                    "id": "FULL-GATE-UNPASS", "title": "Unpassable", "phase": "Tooling", "status": "in_progress",
                    "owner": "Antigravity", "reviewer": "Codex", "depends_on": [], "artifacts": [],
                    "next": "working", "last_update": "2026-12-27T01:00:00Z",
                    "mutates_canonical": True, "candidate_lifecycle_version": 1,
                }],
            }))
            self.assertTrue(run_task_board_command(cfg, "handoff", ["FULL-GATE-UNPASS", "Codex", "ready"], environ={
                "AI_NAME": "Antigravity", "CANDIDATE_SHA": sha, "CANDIDATE_BRANCH": self.BRANCH, "PR_URL": pr_url,
            }).ok)
            self.assertTrue(run_task_board_command(cfg, "approve", ["FULL-GATE-UNPASS", "ok"], environ={
                "AI_NAME": "Codex", "REVIEWED_SHA": sha,
            }).ok)
            obs = self._full_obs(
                headRefOid=sha,
                rv_run_updates={"head_sha": sha},
                job_overrides={"db-repository-tests": {"conclusion": "SKIPPED"}},
            )
            obs["url"] = pr_url
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            bs = github_bus.load_bus_state(cfg)
            bs["tasks"]["FULL-GATE-UNPASS"] = {"full_ci_trigger": {"candidate_sha": sha, "state": "triggered"}}
            github_bus.save_bus_state(cfg, bs)
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs),
                mock.patch.object(github_bus, "run_gh") as run_gh,
            ):
                github_bus.reconcile_candidate_lifecycle(cfg, bs, github_bus.load_status(cfg), self.REPO)
                now_box[0] += timedelta(seconds=65)
                github_bus.reconcile_candidate_lifecycle(cfg, bs, github_bus.load_status(cfg), self.REPO)
            run_gh.assert_not_called()
            task_after = json.loads(board_path.read_text())["tasks"][0]
            self.assertEqual((task_after["status"], task_after["ci_status"]), ("in_progress", "failure"))
            self.assertFalse(github_bus.awaiting_ci_recovery(task_after))

    def test_unpassable_settle_window_preserves_delayed_backfill_running_and_success(self) -> None:
        from datetime import datetime, timedelta, timezone

        obs_missing_jobs = self._full_obs(rv_jobs=("validate",))
        obs_all_success = self._full_obs()
        obs_job_running = self._full_obs(
            job_overrides={"db-repository-tests": {"status": "IN_PROGRESS", "conclusion": None}}
        )
        obs_wb_running = self._full_obs(
            include_wb=True,
            changed_files=["services/x.py"],
            rv_jobs=("validate",),
            wb_run_updates={"status": "in_progress", "conclusion": None},
        )
        obs_wb_done_rv_missing = self._full_obs(
            include_wb=True,
            changed_files=["services/x.py"],
            rv_jobs=("validate",),
        )
        obs_lookup_failed = self._full_obs(workflowRunLookupFailed=True)

        # Subcase A: delayed check backfill -> success clears full_ci_unpassable and allows merge.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            bs = github_bus.load_bus_state(cfg)
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_ai_status") as ras,
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_missing_jobs):
                    self.assertTrue(
                        github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="running")]}, self.REPO)
                    )
                self.assertIn("full_ci_unpassable", bs["tasks"]["FULL-GATE-001"])
                now_box[0] += timedelta(seconds=20)
                ras.reset_mock()
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_all_success):
                    self.assertTrue(
                        github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO)
                    )
                self.assertEqual(ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"), "success")
                self.assertNotIn("full_ci_unpassable", bs["tasks"]["FULL-GATE-001"])
            changed, merge_gh, _ = self._try_auto_merge(obs_all_success, bus_state=bs)
            self.assertTrue(changed)
            merge_gh.assert_called_once()

        # Subcase B: delayed job enters IN_PROGRESS -> clears full_ci_unpassable and reconciles running.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            bs = github_bus.load_bus_state(cfg)
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_ai_status") as ras,
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_missing_jobs):
                    github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="running")]}, self.REPO)
                self.assertIn("full_ci_unpassable", bs["tasks"]["FULL-GATE-001"])
                now_box[0] += timedelta(seconds=20)
                ras.reset_mock()
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_job_running):
                    self.assertTrue(
                        github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO)
                    )
                self.assertEqual(ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"), "running")
                self.assertNotIn("full_ci_unpassable", bs["tasks"]["FULL-GATE-001"])

        # Subcase C: second required workflow still running -> stays running; after it finishes, settles then fails.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            bs = github_bus.load_bus_state(cfg)
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_ai_status") as ras,
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_wb_running):
                    self.assertTrue(
                        github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO)
                    )
                self.assertEqual(ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"), "running")
                self.assertNotIn("full_ci_unpassable", bs["tasks"]["FULL-GATE-001"])
                now_box[0] += timedelta(seconds=10)
                ras.reset_mock()
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_wb_done_rv_missing):
                    self.assertTrue(
                        github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="running")]}, self.REPO)
                    )
                self.assertEqual(ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"), "queued")
                self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_unpassable"]["state"], "settling")
                now_box[0] += timedelta(seconds=65)
                ras.reset_mock()
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_wb_done_rv_missing):
                    self.assertTrue(
                        github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO)
                    )
                self.assertEqual(ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"), "failure")
                self.assertIn("Repository validation", ras.call_args.args[3])

        # Subcase D: transient lookup failure during settle window does not reset deadline.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            bs = github_bus.load_bus_state(cfg)
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_ai_status") as ras,
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_missing_jobs):
                    github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="running")]}, self.REPO)
                orig_deadline = bs["tasks"]["FULL-GATE-001"]["full_ci_unpassable"]["deadline"]
                now_box[0] += timedelta(seconds=20)
                ras.reset_mock()
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_lookup_failed):
                    github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO)
                self.assertEqual(ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"), "running")
                self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_unpassable"]["deadline"], orig_deadline)
                now_box[0] += timedelta(seconds=45)
                ras.reset_mock()
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_missing_jobs):
                    github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO)
                self.assertEqual(ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"), "failure")

    def test_reconcile_observed_partial_run_survives_trigger_empty_and_restart_without_retrigger(self) -> None:
        from datetime import datetime, timedelta, timezone

        def make_fake_gh(labels: list[str], ops: list[str]):
            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), ""
                    )
                if "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    ops.append(f"add:{lbl}")
                    if lbl not in labels:
                        labels.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    ops.append(f"remove:{lbl}")
                    if lbl in labels:
                        labels.remove(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            return fake_run_gh

        obs_empty = self._full_obs(
            changed_files=["services/x.py"], workflowRuns=[], statusCheckRollup=[]
        )
        obs_rv_running_no_jobs = self._full_obs(
            changed_files=["services/x.py"],
            rv_run_updates={"status": "in_progress", "conclusion": None},
            rv_jobs=(),
        )

        # Subcase 1 (Path A): trigger(empty) -> reconcile(RV running, WB missing) -> trigger(empty) -> restart -> T+610 trigger(empty).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels: list[str] = []
            ops: list[str] = []
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "run_ai_status") as ras,
            ):
                # T0: trigger sees empty -> add:ci-full once and keep label
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ["add:ci-full"])
                # T+10: reconcile sees RV 101 running (no jobs) and WB missing
                now_box[0] += timedelta(seconds=10)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_rv_running_no_jobs):
                    self.assertTrue(github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [task]}, self.REPO))
                entry = bs["tasks"]["FULL-GATE-001"]
                self.assertEqual(entry["full_ci_observed"]["workflows"], {"Repository validation": 101})
                self.assertEqual(entry["full_ci_trigger"]["observed_workflows"], {"Repository validation": 101})
                # Same tick trigger sees empty -> must preserve history and not remove/add
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ["add:ci-full"])
                self.assertEqual(
                    bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["observed_workflows"],
                    {"Repository validation": 101},
                )
                # Restart reload
                reloaded = github_bus.load_bus_state(cfg)
                # T+610: still empty -> partial unobserved_timeout without remove/add
                now_box[0] += timedelta(seconds=600)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                trig = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trig["state"], "unobserved_timeout")
                self.assertTrue(trig["partial_timeout"])
                self.assertEqual(trig["recovery_skipped_reason"], "already_started_workflows_present")
                self.assertEqual(trig["observed_workflows"], {"Repository validation": 101})
                self.assertEqual(trig["currently_observed_workflows"], {})
                self.assertEqual(ops, ["add:ci-full"])
                # Reconcile on empty surfaces failure
                ras.reset_mock()
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    self.assertTrue(github_bus.reconcile_candidate_lifecycle(cfg, reloaded, {"tasks": [task]}, self.REPO))
                ras.assert_called_once()
                self.assertEqual(ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"), "failure")
            # Merge gate still strictly refuses empty current-round observation.
            changed, merge_gh, _ = self._try_auto_merge(obs_empty, bus_state=reloaded)
            self.assertFalse(changed)
            merge_gh.assert_not_called()

        # Subcase 2: reconcile runs BEFORE any full_ci_trigger exists.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels = ["ci-full"]
            ops = []
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "run_ai_status"),
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_rv_running_no_jobs):
                    self.assertTrue(github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertNotIn("full_ci_trigger", bs["tasks"]["FULL-GATE-001"])
                self.assertEqual(
                    bs["tasks"]["FULL-GATE-001"]["full_ci_observed"]["workflows"],
                    {"Repository validation": 101},
                )
                reloaded = github_bus.load_bus_state(cfg)
                now_box[0] += timedelta(seconds=10)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                trig = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trig["state"], "triggered")
                self.assertEqual(trig["reconciled_from"], "existing_partial")
                self.assertEqual(trig["observed_workflows"], {"Repository validation": 101})
                self.assertEqual(ops, [])
                now_box[0] += timedelta(seconds=600)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                trig = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trig["state"], "unobserved_timeout")
                self.assertTrue(trig["partial_timeout"])
                self.assertEqual(ops, [])

    def test_initial_trigger_all_running_persists_across_restart_and_blocks_empty_retrigger(self) -> None:
        from datetime import datetime, timedelta, timezone

        def make_fake_gh(labels: list[str], ops: list[str]):
            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), ""
                    )
                if "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    ops.append(f"add:{lbl}")
                    if lbl not in labels:
                        labels.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    ops.append(f"remove:{lbl}")
                    if lbl in labels:
                        labels.remove(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            return fake_run_gh

        obs_rv_running_only = self._full_obs(
            changed_files=["tools/development-orchestrator/github_bus.py"],
            rv_run_updates={"status": "in_progress", "conclusion": None},
            rv_jobs=(),
        )
        obs_empty_only = self._full_obs(
            changed_files=["tools/development-orchestrator/github_bus.py"],
            workflowRuns=[],
            statusCheckRollup=[],
        )
        obs_rv_success = self._full_obs(changed_files=["tools/development-orchestrator/github_bus.py"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels = ["ci-full"]
            ops: list[str] = []
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_rv_running_only):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, [])
                entry = bs["tasks"]["FULL-GATE-001"]
                self.assertEqual(entry["full_ci_trigger"]["state"], "run_observed")
                self.assertEqual(
                    entry["full_ci_trigger"]["observed_workflows"],
                    {"Repository validation": 101},
                )
                self.assertEqual(
                    entry["full_ci_observed"]["workflows"],
                    {"Repository validation": 101},
                )
                reloaded = github_bus.load_bus_state(cfg)
                now_box[0] += timedelta(seconds=10)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty_only):
                    self.assertFalse(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, [])

            changed, merge_gh, _ = self._try_auto_merge(obs_empty_only, bus_state=reloaded)
            self.assertFalse(changed)
            merge_gh.assert_not_called()
            changed, merge_gh, _ = self._try_auto_merge(obs_rv_success, bus_state=reloaded)
            self.assertTrue(changed)
            merge_gh.assert_called_once()

    def test_observed_history_isolation_across_sha_pr_and_never_seen_bounded_retry(self) -> None:
        from datetime import datetime, timedelta, timezone

        def make_fake_gh(labels: list[str], ops: list[str]):
            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), ""
                    )
                if "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    ops.append(f"add:{lbl}")
                    if lbl not in labels:
                        labels.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    ops.append(f"remove:{lbl}")
                    if lbl in labels:
                        labels.remove(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            return fake_run_gh

        # Subcase 1: never seen any run -> bounded recovery retry still executes once, then times out.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels: list[str] = []
            ops: list[str] = []
            obs_empty = self._full_obs(workflowRuns=[], statusCheckRollup=[])
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "run_ai_status"),
            ):
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [task]}, self.REPO)
                self.assertFalse(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                reloaded = github_bus.load_bus_state(cfg)
                now_box[0] += timedelta(seconds=125)
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ["add:ci-full", "remove:ci-full", "add:ci-full"])
                self.assertEqual(
                    reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["unobserved_recovery_attempts"], 1
                )
                now_box[0] += timedelta(seconds=125)
                self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                trig = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trig["state"], "unobserved_timeout")
                self.assertFalse(trig["partial_timeout"])

        # Subcase 2: different SHA isolation (OLD_SHA history must not suppress new SHA trigger or retry).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels = ["ci-full"]
            ops = []
            obs_old_running = self._full_obs(
                headRefOid=self.OLD_SHA,
                rv_run_updates={"head_sha": self.OLD_SHA, "status": "in_progress", "conclusion": None},
                rv_jobs=(),
            )
            obs_new_empty = self._full_obs(headRefOid=self.SHA, workflowRuns=[], statusCheckRollup=[])
            bs = github_bus.load_bus_state(cfg)
            old_task = self._task(candidate_sha=self.OLD_SHA, reviewed_sha=self.OLD_SHA, ci_sha=self.OLD_SHA, ci_status="queued")
            new_task = self._task(candidate_sha=self.SHA, reviewed_sha=self.SHA, ci_sha=self.SHA, ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "run_ai_status"),
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_old_running):
                    self.assertTrue(github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [old_task]}, self.REPO))
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [old_task]}, self.REPO))
                self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "run_observed")
                reloaded = github_bus.load_bus_state(cfg)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_new_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [new_task]}, self.REPO))
                    self.assertEqual(ops, ["remove:ci-full", "add:ci-full"])
                    now_box[0] += timedelta(seconds=125)
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [new_task]}, self.REPO))
                    self.assertEqual(ops, ["remove:ci-full", "add:ci-full", "remove:ci-full", "add:ci-full"])

        # Subcase 3: different PR isolation (PR #543 history for same SHA must not suppress PR #544 trigger).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels = []
            ops = []
            obs_pr543_running = self._full_obs(
                rv_run_updates={"status": "in_progress", "conclusion": None},
                rv_jobs=(),
            )
            obs_pr544_empty = self._full_obs(workflowRuns=[], statusCheckRollup=[])
            obs_pr544_empty["url"] = f"https://github.com/{self.REPO}/pull/544"
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
            ):
                with (
                    mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                    mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_pr543_running),
                ):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "run_observed")
                reloaded = github_bus.load_bus_state(cfg)
                with (
                    mock.patch.object(github_bus, "candidate_pr_for_task", return_value=544),
                    mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_pr544_empty),
                ):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                    self.assertEqual(ops, ["add:ci-full"])
                    now_box[0] += timedelta(seconds=125)
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                    self.assertEqual(ops, ["add:ci-full", "remove:ci-full", "add:ci-full"])

    def test_unrelated_check_missing_metadata_preserves_verified_required_run_without_retrigger(self) -> None:
        from datetime import datetime, timedelta, timezone

        def make_fake_gh(labels: list[str], ops: list[str]):
            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), ""
                    )
                if "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    ops.append(f"add:{lbl}")
                    if lbl not in labels:
                        labels.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    ops.append(f"remove:{lbl}")
                    if lbl in labels:
                        labels.remove(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            return fake_run_gh

        missing_check = self._check(
            301, "Fast validation", "fast", status="IN_PROGRESS", conclusion=None
        )
        obs_empty = self._full_obs(workflowRuns=[], statusCheckRollup=[])
        obs_t10 = self._full_obs(
            rv_run_updates={"status": "in_progress", "conclusion": None},
            rv_jobs=(),
            extra_checks=[missing_check],
        )

        # Subcase 1: Exact Codex F1 probe (reconcile -> trigger per tick with JSON roundtrip + restart + merge block).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels: list[str] = []
            ops: list[str] = []
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "run_ai_status") as ras,
            ):
                # T0: empty observation -> add ci-full once
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [task]}, self.REPO)
                    github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO)
                self.assertEqual(ops, ["add:ci-full"])
                bs = json.loads(json.dumps(bs))

                # T+10: RV 101 running (verified), unrelated check 301 missing metadata -> lookup_failed=True
                now_box[0] += timedelta(seconds=10)
                ras.reset_mock()
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_t10):
                    github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [task]}, self.REPO)
                    entry = bs["tasks"]["FULL-GATE-001"]
                    self.assertTrue(entry["full_ci_gate"]["lookup_failed"])
                    self.assertTrue(entry["full_ci_gate"]["workflow_runs_verified"])
                    self.assertTrue(entry["full_ci_gate"]["rollup_provenance_failed"])
                    self.assertEqual(
                        entry["full_ci_observed"]["workflows"], {"Repository validation": 101}
                    )
                    self.assertEqual(
                        entry["full_ci_trigger"]["observed_workflows"],
                        {"Repository validation": 101},
                    )
                    ras.assert_called_once()
                    self.assertEqual(
                        ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                        "running",
                    )
                    github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO)
                entry = bs["tasks"]["FULL-GATE-001"]
                self.assertEqual(entry["full_ci_trigger"]["state"], "run_observed")
                self.assertEqual(
                    entry["full_ci_trigger"]["observed_workflows"],
                    {"Repository validation": 101},
                )
                self.assertEqual(ops, ["add:ci-full"])

                # Merge gate must remain blocked while rollup provenance is incomplete.
                changed, merge_gh, _ = self._try_auto_merge(obs_t10, bus_state=bs)
                self.assertFalse(changed)
                merge_gh.assert_not_called()

                # JSON roundtrip + disk reload
                bs = json.loads(json.dumps(bs))
                reloaded = github_bus.load_bus_state(cfg)

                # T+610: empty observation, label still present -> must NOT remove/add
                now_box[0] += timedelta(seconds=600)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [task]}, self.REPO)
                    github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO)
                    github_bus.reconcile_candidate_lifecycle(cfg, reloaded, {"tasks": [task]}, self.REPO)
                    github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO)
                self.assertEqual(bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "run_observed")
                self.assertEqual(reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]["state"], "run_observed")
                self.assertEqual(ops, ["add:ci-full"])

        # Subcase 2: Reconcile-only partial observation (RV running + WB missing + check 301 missing metadata).
        obs_partial_empty = self._full_obs(
            changed_files=["services/x.py"], workflowRuns=[], statusCheckRollup=[]
        )
        obs_partial_missing_meta = self._full_obs(
            changed_files=["services/x.py"],
            rv_run_updates={"status": "in_progress", "conclusion": None},
            rv_jobs=(),
            extra_checks=[missing_check],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels = []
            ops = []
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "run_ai_status") as ras,
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_partial_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ["add:ci-full"])
                now_box[0] += timedelta(seconds=10)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_partial_missing_meta):
                    self.assertTrue(github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [task]}, self.REPO))
                entry = bs["tasks"]["FULL-GATE-001"]
                self.assertEqual(entry["full_ci_observed"]["workflows"], {"Repository validation": 101})
                self.assertEqual(entry["full_ci_trigger"]["observed_workflows"], {"Repository validation": 101})
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_partial_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, ["add:ci-full"])
                reloaded = github_bus.load_bus_state(cfg)
                now_box[0] += timedelta(seconds=600)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_partial_empty):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                trig = reloaded["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trig["state"], "unobserved_timeout")
                self.assertTrue(trig["partial_timeout"])
                self.assertEqual(trig["observed_workflows"], {"Repository validation": 101})
                self.assertEqual(ops, ["add:ci-full"])
                ras.reset_mock()
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_partial_empty):
                    self.assertTrue(github_bus.reconcile_candidate_lifecycle(cfg, reloaded, {"tasks": [task]}, self.REPO))
                ras.assert_called_once()
                self.assertEqual(
                    ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                    "failure",
                )

        # Subcase 3: Initial trigger sees RV 101 running + check 301 missing metadata -> persists run_observed across restart.
        obs_rv_success_missing_meta = self._full_obs(extra_checks=[missing_check])
        obs_all_green = self._full_obs(
            extra_checks=[self._check(301, "Fast validation", "fast", status="COMPLETED", conclusion="SUCCESS")],
            extra_runs=[
                self._run(
                    301,
                    "Fast validation",
                    ".github/workflows/fast.yml",
                    workflow_id=300,
                    status="completed",
                    conclusion="success",
                )
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
            labels = ["ci-full"]
            ops = []
            bs = github_bus.load_bus_state(cfg)
            task = self._task(ci_status="queued")
            with (
                mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
            ):
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_t10):
                    self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, [])
                entry = bs["tasks"]["FULL-GATE-001"]
                self.assertEqual(entry["full_ci_trigger"]["state"], "run_observed")
                self.assertEqual(entry["full_ci_observed"]["workflows"], {"Repository validation": 101})
                reloaded = github_bus.load_bus_state(cfg)
                now_box[0] += timedelta(seconds=10)
                with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                    self.assertFalse(github_bus.trigger_candidate_full_ci(cfg, reloaded, {"tasks": [task]}, self.REPO))
                self.assertEqual(ops, [])
            changed, merge_gh, _ = self._try_auto_merge(obs_rv_success_missing_meta, bus_state=reloaded)
            self.assertFalse(changed)
            merge_gh.assert_not_called()
            changed, merge_gh, _ = self._try_auto_merge(obs_all_green, bus_state=reloaded)
            self.assertTrue(changed)
            merge_gh.assert_called_once()

        # Subcase 4: Identity-mismatched run under missing-metadata check 301 is NOT accepted;
        # never-seen bounded retry still runs once then times out.
        mismatch_cases = (
            ("wrong_head_sha", self._full_obs(rv_run_updates={"head_sha": self.OLD_SHA, "status": "in_progress", "conclusion": None}, rv_jobs=(), extra_checks=[missing_check])),
            ("missing_path", self._full_obs(workflowRuns=[self._run(101, "Repository validation", "", status="in_progress", conclusion=None)], statusCheckRollup=[missing_check])),
            ("wrong_base_ref", self._full_obs(rv_run_updates={"pull_requests": [{"number": self.PR_NUMBER, "base": {"ref": "main"}}], "status": "in_progress", "conclusion": None}, rv_jobs=(), extra_checks=[missing_check])),
        )
        for label, bad_obs in mismatch_cases:
            with self.subTest(mismatch=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
                now_box = [datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)]
                labels = []
                ops = []
                bs = github_bus.load_bus_state(cfg)
                task = self._task(ci_status="queued")
                with (
                    mock.patch.object(github_bus, "_iso_now_dt", side_effect=lambda: now_box[0]),
                    mock.patch.object(github_bus, "candidate_pr_for_task", return_value=self.PR_NUMBER),
                    mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                    mock.patch.object(github_bus, "run_ai_status"),
                ):
                    with mock.patch.object(github_bus, "candidate_pr_observation", return_value=bad_obs):
                        github_bus.reconcile_candidate_lifecycle(cfg, bs, {"tasks": [task]}, self.REPO)
                        github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO)
                    entry = bs["tasks"]["FULL-GATE-001"]
                    self.assertNotIn("full_ci_observed", entry, label)
                    self.assertEqual((entry.get("full_ci_trigger") or {}).get("state"), "retry_pending", label)
                    self.assertEqual(ops, [], label)
                    # Once lookup clears to empty, normal bounded retry executes once then times out.
                    now_box[0] += timedelta(seconds=35)
                    with mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty):
                        self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                        self.assertEqual(ops, ["add:ci-full"], label)
                        now_box[0] += timedelta(seconds=125)
                        self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                        self.assertEqual(ops, ["add:ci-full", "remove:ci-full", "add:ci-full"], label)
                        now_box[0] += timedelta(seconds=125)
                        self.assertTrue(github_bus.trigger_candidate_full_ci(cfg, bs, {"tasks": [task]}, self.REPO))
                        trig = bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                        self.assertEqual(trig["state"], "unobserved_timeout", label)
                        self.assertFalse(trig["partial_timeout"], label)

    def test_old_pr_unobserved_timeout_does_not_fail_new_pr_with_same_sha(self) -> None:
        def make_fake_gh(labels: list[str], ops: list[str]):
            def fake_run_gh(args: list[str]):
                if args[:2] == ["pr", "view"] and "labels" in args:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps({"labels": [{"name": n} for n in labels]}), ""
                    )
                if "--add-label" in args:
                    lbl = args[args.index("--add-label") + 1]
                    ops.append(f"add:{lbl}")
                    if lbl not in labels:
                        labels.append(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if "--remove-label" in args:
                    lbl = args[args.index("--remove-label") + 1]
                    ops.append(f"remove:{lbl}")
                    if lbl in labels:
                        labels.remove(lbl)
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.fail(f"Unexpected run_gh call: {args}")

            return fake_run_gh

        obs_empty = self._full_obs(workflowRuns=[], statusCheckRollup=[])

        # Subcase 1: Exact Codex F2 probe (PR 542 timeout must not fail PR 543 with same SHA).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            bs = {
                "tasks": {
                    "FULL-GATE-001": {
                        "full_ci_trigger": {
                            "candidate_sha": self.SHA,
                            "pr": 542,
                            "operation_key": github_bus._full_ci_operation_key(cfg, self.REPO, 542, self.SHA),
                            "state": "unobserved_timeout",
                            "last_error": "old PR 542",
                        }
                    }
                }
            }
            labels: list[str] = []
            ops: list[str] = []
            with (
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=543),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty),
                mock.patch.object(github_bus, "run_gh", side_effect=make_fake_gh(labels, ops)),
                mock.patch.object(github_bus, "run_ai_status") as ras,
            ):
                github_bus.reconcile_candidate_lifecycle(
                    cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO
                )
                ras.assert_not_called()

                github_bus.reconcile_candidate_lifecycle(
                    cfg, bs, {"tasks": [self._task(ci_status="running")]}, self.REPO
                )
                ras.assert_called_once()
                self.assertEqual(
                    ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                    "queued",
                )

                self.assertTrue(
                    github_bus.trigger_candidate_full_ci(
                        cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO
                    )
                )
                self.assertEqual(ops, ["add:ci-full"])
                trig = bs["tasks"]["FULL-GATE-001"]["full_ci_trigger"]
                self.assertEqual(trig["pr"], 543)
                self.assertEqual(trig["state"], "triggered")
                self.assertEqual(
                    trig["operation_key"],
                    github_bus._full_ci_operation_key(cfg, self.REPO, 543, self.SHA),
                )

        # Subcase 2: Same PR 543 genuine unobserved_timeout still fails reconcile.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(bus_state_path=root / "bus.json", activity_log_path=root / "log.jsonl")
            bs = {
                "tasks": {
                    "FULL-GATE-001": {
                        "full_ci_trigger": {
                            "candidate_sha": self.SHA,
                            "pr": 543,
                            "operation_key": github_bus._full_ci_operation_key(cfg, self.REPO, 543, self.SHA),
                            "state": "unobserved_timeout",
                            "last_error": "PR 543 timed out",
                        }
                    }
                }
            }
            with (
                mock.patch.object(github_bus, "candidate_pr_for_task", return_value=543),
                mock.patch.object(github_bus, "candidate_pr_observation", return_value=obs_empty),
                mock.patch.object(github_bus, "run_ai_status") as ras,
            ):
                github_bus.reconcile_candidate_lifecycle(
                    cfg, bs, {"tasks": [self._task(ci_status="queued")]}, self.REPO
                )
                ras.assert_called_once()
                self.assertEqual(
                    ras.call_args.kwargs.get("extra_env", {}).get("CANDIDATE_CI_STATUS"),
                    "failure",
                )
                msg = ras.call_args.args[3]
                self.assertIn("PR #543", msg)
                self.assertIn("PR 543 timed out", msg)


# 案例會替換目標版本查詢。需要真實 git 行為時改回這個正式函式。
INTEGRATION_TIP = getattr(github_bus, "_integration_tip", None)


class _MergeReadinessFixture(unittest.TestCase):
    """以 #607 / #605 的實際回應形狀重現。只替換 gh 回應與看板寫入，觀測、門檻和送出都走正式函式。"""

    REPO = "ajoe734/travel-ai-platform"
    NUMBER = 607
    SHA = "c067f9ebb096038b38a0ca46a0253aa25ba8bb9f"
    MERGE_SHA = "7ed8f59787f581d7e59db62c0b10b9cfbe251c85"
    BRANCH = "claude2/fv1-ui-traveler-dev-4"
    RAW_NAME = "github.event_name == 'pull_request' && github.event.action != 'labeled' && 'validate-fast' || 'validate'"
    FULL, LABEL_ONLY = 52474537110, 52478807220
    FULL_JOBS = tuple((job, "SUCCESS") for job in ("validate", "db-migration-lifecycle", "db-repository-tests"))
    NOT_ALLOWED = "GraphQL: Auto merge is not allowed for this repository (enablePullRequestAutoMerge)"

    def setUp(self) -> None:
        self.runs: list[dict] = []
        self.checks: list[dict] = []
        self.pr = {
            "url": f"https://github.com/{self.REPO}/pull/{self.NUMBER}", "state": "OPEN", "isDraft": False,
            "isCrossRepository": False, "baseRefName": "dev", "headRefName": self.BRANCH, "headRefOid": self.SHA,
            "mergeStateStatus": "CLEAN", "reviewDecision": "", "autoMergeRequest": None, "mergeCommit": None,
            "changedFiles": 1,
        }
        self.allowed, self.squash_allowed = False, True
        self.protection: dict | None = self.protected()
        self.rules: list[dict] = []
        self.facts: dict = {}
        self.facts_error: Exception | None = None
        self.runs_error: Exception | None = None
        self.merge = self.accept
        self.merges: list[list[str]] = []
        self.logged: list[dict] = []
        self.bus_state: dict = {"tasks": {}}
        self.task = {
            "id": "T-607", "status": "integrating", "owner": "Claude2", "reviewer": "Antigravity2",
            "candidate_sha": self.SHA, "candidate_branch": self.BRANCH, "reviewed_sha": self.SHA,
            "ci_sha": self.SHA, "ci_status": "success", "pr_url": self.pr["url"], "mutates_canonical": True,
        }
        self.config = {"github_bus": {
            "enabled": True, "repo": self.REPO, "default_branch": "dev", "poll_interval_seconds": 0,
            "auto_merge": {"enabled": True},
        }}
        self.integrates = mock.Mock(return_value=(True, "ok"))
        self.tip = mock.Mock(return_value="95578385")
        for name, value in (
            ("run_gh", self.github), ("integrates_cleanly_with_dev", self.integrates),
            # create=True 讓同一組案例可對修正前的版本重跑。
            ("_integration_tip", self.tip),
            ("utc_now", lambda: "2026-12-29T08:30:00Z"),
            ("write_activity_log", lambda _config, row: self.logged.append(row)),
        ):
            patcher = mock.patch.object(github_bus, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.add_run(52474131688, "pr-fast", "07:35:56", "success", ("validate-fast", "SUCCESS"))
        self.add_run(self.FULL, "pr-full", "07:38:48", "success", *self.FULL_JOBS)

    def protected(self, **changes) -> dict:
        """#607 目標分支實際回應的完整欄位。"""
        return {
            "requiresStatusChecks": True, "requiredStatusCheckContexts": ["validate"],
            "requiresApprovingReviews": False, "requiredApprovingReviewCount": None,
            **dict.fromkeys((
                "requiresConversationResolution", "requiresCommitSignatures", "requiresDeployments", "lockBranch",
                "requiresStrictStatusChecks", "requiresCodeOwnerReviews", "requiresLinearHistory", "restrictsPushes",
            ), False), **changes,
        }

    def add_run(self, run_id: int, kind: str, at: str, conclusion: str | None, *jobs: tuple[str, str],
                browser: bool = False) -> None:
        url = f"https://github.com/{self.REPO}/actions/runs/{run_id}"
        title = f"{kind} {self.SHA}"
        self.runs.append({
            "id": run_id, "workflow_id": 200 if browser else 100, "name": title, "display_title": title,
            "event": "pull_request", "head_branch": self.BRANCH, "head_sha": self.SHA,
            "path": ".github/workflows/workbench-browser.yml" if browser else ".github/workflows/repository-validation.yml",
            "pull_requests": [{"number": self.NUMBER, "base": {"ref": "dev"}}],
            "created_at": f"2026-12-29T{at}Z", "status": "completed" if conclusion else "in_progress",
            "conclusion": conclusion, "html_url": url,
        })
        self.checks.extend({
            "__typename": "CheckRun", "workflowName": "Workbench browser" if browser else "Repository validation",
            "name": name,
            "status": "COMPLETED", "conclusion": result, "startedAt": f"2026-12-29T{at}Z",
            "completedAt": f"2026-12-29T{at}Z", "detailsUrl": f"{url}/job/{run_id * 10 + index}",
        } for index, (name, result) in enumerate(jobs))

    def block_like_607(self) -> None:
        """完整檢查成功後才加分類標籤，較新的略過執行沒有 validate。"""
        for offset in (0, 959):
            self.add_run(self.LABEL_ONLY + offset, "pr-label-only", "08:08:34", "skipped", (self.RAW_NAME, "SKIPPED"),
                         ("db-migration-lifecycle", "SKIPPED"), ("db-repository-tests", "SKIPPED"))
        self.pr["mergeStateStatus"] = "BLOCKED"

    def accept(self) -> None:
        self.pr.update(state="MERGED", mergeStateStatus="UNKNOWN", mergeCommit={"oid": self.MERGE_SHA})

    def refuse(self, message: str, error: type[Exception] = github_bus.GitHubBusError):
        def merge() -> None:
            raise error(message)
        return merge

    def github(self, args: list[str], **_kwargs):
        if args[:2] == ["pr", "merge"]:
            self.merges.append(args)
            self.merge()
            return subprocess.CompletedProcess(["gh", *args], 0, "", "")
        if args[:2] == ["pr", "view"]:
            data = {**self.pr, "statusCheckRollup": self.checks}
        elif args[:2] == ["api", "graphql"]:
            if self.facts_error:
                raise self.facts_error
            data = {"data": {"repository": {"autoMergeAllowed": self.allowed, "squashMergeAllowed": self.squash_allowed,
                                            "pullRequest": {
                **{key: self.pr[key] for key in ("headRefOid", "baseRefName", "mergeStateStatus")},
                "reviewDecision": self.pr["reviewDecision"] or None,
                "baseRef": {"branchProtectionRule": self.protection,
                            "rules": {"nodes": self.rules, "pageInfo": {"hasNextPage": False}}}, **self.facts,
            }}}}
        elif args[0] == "api" and "/actions/runs?" in args[1]:
            if self.runs_error:
                raise self.runs_error
            data = [{"workflow_runs": self.runs}]
        elif args[0] == "api" and "/files" in args[1]:
            data = [[{"filename": "docs/readme.md"}]]
        else:
            self.fail(f"Unexpected gh call: {args}")
        return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(data), "")

    def entry(self) -> dict:
        return self.bus_state["tasks"][self.task["id"]]


class MergeReadinessTests(_MergeReadinessFixture):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(github_bus, "run_ai_status")
        self.board = patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self, rounds: int = 1) -> None:
        for _ in range(rounds):
            # 每輪經過存檔格式，確認記錄重啟後仍可比對。
            self.bus_state = json.loads(json.dumps(self.bus_state))
            github_bus.request_candidate_auto_merge(self.config, self.bus_state, {"tasks": [self.task]}, self.REPO)

    def deferred(self) -> list[str]:
        return [row.get("reason") for row in self.logged if row["type"] == "candidate_auto_merge_deferred"]

    def readiness(self) -> tuple[bool, str]:
        observation = github_bus.candidate_pr_observation(self.REPO, self.NUMBER)
        result = github_bus.evaluate_merge_readiness(self.REPO, self.NUMBER, observation)
        return result["ready"], result["reason"]

    def assert_waits_for(self, reason: str) -> None:
        self.tick(3)
        self.assertEqual(self.merges, [])
        self.assertEqual(self.deferred(), [reason])
        self.integrates.assert_not_called()
        self.assertNotIn("auto_merge_candidate_sha", self.entry())

    def test_607_blocked_after_full_ci_is_diagnosed_without_any_submission(self) -> None:
        self.block_like_607()
        self.merge = self.refuse(self.NOT_ALLOWED)
        self.assert_waits_for("required_check_superseded")
        self.assertTrue(self.entry()["full_ci_gate"]["satisfied"])
        readiness = self.entry()["merge_readiness"]
        self.assertIs(readiness["auto_merge_allowed"], False)
        self.assertIn(str(self.FULL), readiness["detail"])
        self.assertIn(str(self.LABEL_ONLY + 959), readiness["detail"])

    def test_fresh_full_run_unblocks_607_and_merges_once(self) -> None:
        self.block_like_607()
        self.tick(2)
        self.add_run(52490000000, "pr-full", "09:00:00", "success", *self.FULL_JOBS)
        self.pr["mergeStateStatus"] = "CLEAN"
        self.tick(3)
        self.assertEqual(self.merges, [[
            "pr", "merge", "607", "--repo", self.REPO, "--auto", "--squash", "--match-head-commit", self.SHA,
        ]])

    def test_unrelated_label_before_full_ci_still_merges(self) -> None:
        # #606 的順序：分類標籤先、完整檢查後，GitHub 回報 CLEAN。
        self.add_run(self.LABEL_ONLY, "pr-label-only", "07:36:30", "skipped", (self.RAW_NAME, "SKIPPED"))
        self.tick(2)
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.deferred(), [])

    def test_each_blocking_condition_has_its_own_reason(self) -> None:
        def lint(state: str | None) -> None:
            self.protection["requiredStatusCheckContexts"].append("lint")
            if state:
                self.checks.append({"__typename": "StatusContext", "context": "lint", "state": state,
                                    "startedAt": "2026-12-29T08:00:00Z"})

        cases = {
            "required_check_missing": lambda: lint(None),
            "required_check_pending": lambda: lint("PENDING"),
            "required_check_failed": lambda: lint("ERROR"),
            "review_required": lambda: self.pr.update(reviewDecision="REVIEW_REQUIRED"),
            "branch_protection": lambda: self.protection.update(requiresConversationResolution=True),
            "blocked_unknown": lambda: None,
            "branch_behind": lambda: self.pr.update(mergeStateStatus="BEHIND"),
            "merge_requirements_lookup_failed": lambda: setattr(
                self, "facts_error", github_bus.GitHubBusOffline("dial tcp")),
            "observation_changed": lambda: self.facts.update(headRefOid="f" * 40),
        }
        checks = list(self.checks)
        for reason, arrange in cases.items():
            with self.subTest(reason=reason):
                self.checks, self.facts, self.facts_error = list(checks), {}, None
                self.protection = self.protected()
                self.pr.update(mergeStateStatus="BLOCKED", reviewDecision="")
                arrange()
                self.assertEqual(self.readiness(), (False, reason))
        for state, draft, reason in (("DIRTY", False, "merge_conflict"), ("UNKNOWN", False, "mergeability_unknown"),
                                     ("", False, "mergeability_unknown"), ("BLOCKED", True, "draft")):
            with self.subTest(reason=reason, state=state):
                self.pr.update(mergeStateStatus=state, isDraft=draft)
                self.assertEqual(self.readiness(), (False, reason))

    def test_ruleset_required_check_and_other_rules_are_read(self) -> None:
        self.pr["mergeStateStatus"], self.protection = "BLOCKED", None
        self.rules = [{"type": "REQUIRED_STATUS_CHECKS", "parameters": {"requiredStatusChecks": [{"context": "lint"}]}}]
        self.assert_waits_for("required_check_missing")
        self.rules = [{"type": "MERGE_QUEUE", "parameters": {}}]
        self.tick(2)
        self.assertEqual(self.deferred(), ["required_check_missing", "branch_protection"])
        self.assertIn("MERGE_QUEUE", self.entry()["merge_readiness"]["detail"])

    def test_missing_review_waits_then_merges_after_it_arrives(self) -> None:
        self.pr.update(mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED")
        self.assert_waits_for("review_required")
        self.pr.update(mergeStateStatus="CLEAN", reviewDecision="APPROVED")
        self.tick()
        self.assertEqual(len(self.merges), 1)

    def test_candidate_without_an_independent_same_sha_approval_is_not_observed(self) -> None:
        self.task["reviewed_sha"] = "f" * 40
        self.tick(3)
        self.assertEqual((self.merges, self.logged, self.bus_state), ([], [], {"tasks": {}}))

    def test_running_newer_check_waits_and_is_reported_once(self) -> None:
        self.add_run(52480000000, "pr-full", "08:10:00", None)
        self.pr["mergeStateStatus"] = "BLOCKED"
        self.assert_waits_for("workflow_running")

    def test_drifted_head_is_never_submitted_and_reported_once(self) -> None:
        self.pr["headRefOid"] = "f" * 40
        with mock.patch.object(github_bus, "observe_candidate_drift", return_value=False):
            self.assert_waits_for("head_sha_mismatch")

    def test_native_queue_receives_one_request_when_auto_merge_is_allowed(self) -> None:
        self.allowed = True
        self.pr.update(mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED")
        self.merge = lambda: self.pr.update(autoMergeRequest={"enabledAt": "2026-12-29T09:00:00Z"})
        self.tick(4)
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.deferred(), ["auto_merge_queued"])

    def test_same_refusal_is_sent_once_until_the_base_or_state_changes(self) -> None:
        self.merge = self.refuse(self.NOT_ALLOWED)
        self.tick(3)
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.deferred(), ["auto_merge_unsupported"])
        self.assertEqual(self.entry()["auto_merge_attempt"]["outcome"], "refused")

        self.tip.return_value = "7ed8f597"
        self.tick(3)
        self.assertEqual((len(self.merges), self.integrates.call_count), (2, 2))

        self.pr["mergeStateStatus"] = "UNKNOWN"
        self.tick(2)
        self.pr["mergeStateStatus"] = "CLEAN"
        self.tick(2)
        self.assertEqual((len(self.merges), self.integrates.call_count), (2, 2))

        self.pr["mergeStateStatus"] = "BLOCKED"
        self.tick(2)
        self.pr["mergeStateStatus"] = "CLEAN"
        self.merge = self.accept
        self.tick(3)
        self.assertEqual((len(self.merges), self.integrates.call_count), (3, 3))
        self.assertEqual(self.entry()["auto_merge_attempt"]["outcome"], "accepted")

    def test_unknown_observations_neither_erase_a_refusal_nor_reset_the_receipt_limit(self) -> None:
        def flap(field: str, value) -> None:
            known = self.pr[field]
            for _ in range(5):
                self.tick()
                self.pr[field] = value
                self.tick()
                self.pr[field] = known
            self.tick()

        for message, sent in ((self.NOT_ALLOWED, 1), ("timeout", 3)):
            for field, value in (("mergeStateStatus", "UNKNOWN"), ("mergeStateStatus", None), ("mergeStateStatus", "")):
                with self.subTest(message=message, field=field, value=value):
                    self.merges.clear()
                    self.bus_state, self.merge = {"tasks": {}}, self.refuse(message)
                    flap(field, value)
                    self.assertEqual(len(self.merges), sent)
            with self.subTest(message=message, lookup="base tip and requirements"):
                self.merges.clear()
                self.bus_state, self.merge = {"tasks": {}}, self.refuse(message)
                for _ in range(5):
                    self.tick()
                    self.tip.return_value, self.facts_error = "", github_bus.GitHubBusOffline("dial tcp")
                    self.tick()
                    self.tip.return_value, self.facts_error = "95578385", None
                self.assertEqual(len(self.merges), sent)

    def test_missing_check_evidence_keeps_the_record_until_a_real_change(self) -> None:
        checks, runs = list(self.checks), list(self.runs)
        no_result = [{**check, "conclusion": None} for check in checks]
        for message, sent in ((self.NOT_ALLOWED, 1), ("timeout", 3)):
            for name, partial, reason in (
                ("empty", [], "missing_required_jobs"), ("null", None, "missing_required_jobs"),
                ("some jobs missing", checks[:2], "missing_required_jobs"), ("conclusions missing", no_result, None),
            ):
                with self.subTest(message=message, evidence=name):
                    self.merges.clear()
                    self.checks, self.runs = list(checks), list(runs)
                    self.bus_state, self.merge = {"tasks": {}}, self.refuse(message)
                    for _ in range(5):
                        self.tick()
                        before = len(self.merges)
                        self.checks = partial
                        self.tick()
                        self.assertEqual(len(self.merges), before)
                        self.assertFalse(self.entry()["full_ci_gate"]["satisfied"])
                        if reason:
                            self.assertEqual(self.entry()["full_ci_gate"]["reason"], reason)
                        self.checks = list(checks)
                    self.tick()
                    self.assertEqual(len(self.merges), sent)

                    # 證據暫缺之後出現的新執行，仍是確認的改變。
                    self.checks = []
                    self.tick()
                    self.checks = list(checks)
                    self.add_run(52490000000, "pr-full", "09:00:00", "success", *self.FULL_JOBS)
                    self.tick()
                    self.assertEqual(len(self.merges), sent + 1)

    def test_changed_result_of_a_recorded_check_is_rechecked(self) -> None:
        self.merge = self.refuse(self.NOT_ALLOWED)
        self.tick(2)
        self.assertEqual(len(self.merges), 1)
        self.checks[-1]["conclusion"] = "FAILURE"
        self.tick(2)
        self.assertEqual(len(self.merges), 1)
        self.checks[-1]["conclusion"] = "SUCCESS"
        self.tick(2)
        self.assertEqual((len(self.merges), self.integrates.call_count), (2, 2))

    def test_retry_with_partial_evidence_keeps_the_earlier_known_conditions(self) -> None:
        checks = list(self.checks)
        self.merge = self.refuse("timeout")
        self.tick()
        # 快速檢查的結果與目標版本暫時查不到時仍會重試，但不能拿殘缺的觀測覆蓋原條件。
        self.checks, self.tip.return_value = checks[1:], ""
        self.tick()
        self.checks, self.tip.return_value = checks, "95578385"
        self.tick(3)
        self.assertEqual(len(self.merges), 3)

        self.bus_state = {"tasks": {}}
        self.merges.clear()
        self.tick()
        self.tip.return_value = ""
        self.tick(3)
        self.assertEqual(len(self.merges), 3)
        self.tip.return_value = "7ed8f597"
        self.tick()
        self.assertEqual(len(self.merges), 4)

    def test_unresolvable_base_ref_does_not_erase_a_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args: str) -> None:
                subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                               cwd=tmp, check=True, capture_output=True)

            self.config["paths"] = {"status_file": str(Path(tmp) / "ai-status.json")}
            self.tip.side_effect = INTEGRATION_TIP
            git("init", "-q")
            git("commit", "--allow-empty", "--no-verify", "-qm", "first")
            for message, sent in ((self.NOT_ALLOWED, 1), ("timeout", 3)):
                with self.subTest(message=message):
                    self.merges.clear()
                    self.bus_state, self.merge = {"tasks": {}}, self.refuse(message)
                    for _ in range(5):
                        git("update-ref", "refs/remotes/origin/dev", "HEAD")
                        self.tick()
                        git("update-ref", "-d", "refs/remotes/origin/dev")
                        self.tick()
                    self.assertEqual(len(self.merges), sent)
                    git("commit", "--allow-empty", "--no-verify", "-qm", "advance")
                    git("update-ref", "refs/remotes/origin/dev", "HEAD")
                    self.tick()
                    self.assertEqual(len(self.merges), sent + 1)

    def test_incomplete_rule_response_is_not_a_rule_change(self) -> None:
        self.merge = self.refuse(self.NOT_ALLOWED)
        self.tick(2)
        for base_ref in (None, {}, {"branchProtectionRule": self.protection, "rules": None},
                         {"branchProtectionRule": self.protection, "rules": {"nodes": [None]}},
                         {"rules": {"nodes": []}}):
            with self.subTest(base_ref=base_ref):
                self.facts = {"baseRef": base_ref}
                self.tick()
                self.facts = {}
                self.tick()
                self.assertEqual(len(self.merges), 1)
        # 查得完整回應且確實沒有保護規則，才算改變。
        self.protection = None
        self.tick(2)
        self.assertEqual(len(self.merges), 2)

    def assert_flapping_response_is_not_a_change(self, arrange, first: str, message: str, sent: int) -> None:
        """殘缺與完整的回應交替五次。arrange 就地改動假資料。"""
        fields = ("pr", "checks", "protection", "rules", "squash_allowed")
        known = copy.deepcopy({field: getattr(self, field) for field in fields})
        self.merges.clear()
        self.bus_state, self.merge = {"tasks": {}}, self.refuse(message)
        try:
            for partial in ([False, True] if first == "complete" else [True, False]) * 5 + [False] * 3:
                if partial:
                    arrange()
                self.tick()
                for field, value in copy.deepcopy(known).items():
                    setattr(self, field, value)
        finally:
            for field, value in known.items():
                setattr(self, field, value)
        self.assertEqual(len(self.merges), sent)

    def test_partial_pull_request_fields_are_not_a_change(self) -> None:
        self.pr["reviewDecision"] = "APPROVED"
        for field in ("state", "isDraft", "baseRefName", "headRefName", "headRefOid", "mergeStateStatus",
                      "reviewDecision", "autoMergeRequest", "changedFiles"):
            for first in ("complete", "partial"):
                for message, sent in ((self.NOT_ALLOWED, 1), ("timeout", 3)):
                    with self.subTest(field=field, first=first, message=message):
                        self.assert_flapping_response_is_not_a_change(
                            lambda: self.pr.update({field: None}), first, message, sent)

    def test_partial_rule_fields_are_not_a_rule_change(self) -> None:
        # 這一組只測規則變動。先讓兩個必要檢查都成功，才可送出原生合併。
        self.checks.append({"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"})
        def rule(**changes):
            return lambda: self.rules[0].update(changes)

        self.protection = self.protected(
            requiredStatusCheckContexts=["validate", "lint"], requiresApprovingReviews=True,
            requiredApprovingReviewCount=1,
        )
        self.rules = [
            {"type": "REQUIRED_STATUS_CHECKS", "repositoryRuleset": {"updatedAt": "1"},
             "parameters": {"requiredStatusChecks": [{"context": "validate"}, {"context": "lint"}]}},
            {"type": "PULL_REQUEST", "repositoryRuleset": {"updatedAt": "1"}, "parameters": {}},
        ]
        cases = {
            "squash setting": lambda: setattr(self, "squash_allowed", None),
            "empty protection": lambda: self.protection.clear(),
            "protection contexts reordered": lambda: self.protection["requiredStatusCheckContexts"].reverse(),
            "rules reordered": lambda: self.rules.reverse(),
            "rule contexts reordered": lambda: self.rules[0]["parameters"]["requiredStatusChecks"].reverse(),
            "rule type": rule(type=None), "rule parameters": rule(parameters=None),
            "rule checks": rule(parameters={}), "rule check context": rule(parameters={"requiredStatusChecks": [{}]}),
            "ruleset": rule(repositoryRuleset=None), "ruleset version": rule(repositoryRuleset={}),
            **{f"{field} null": lambda field=field: self.protection.update({field: None}) for field in self.protection},
            **{f"{field} missing": lambda field=field: self.protection.pop(field) for field in self.protection},
        }
        for state in ("CLEAN", "BLOCKED"):
            self.pr["mergeStateStatus"], self.allowed = state, state == "BLOCKED"
            for name, arrange in cases.items():
                for first in ("complete", "partial"):
                    for message, sent in ((self.NOT_ALLOWED, 1), ("timeout", 3)):
                        with self.subTest(state=state, case=name, first=first, message=message):
                            self.assert_flapping_response_is_not_a_change(arrange, first, message, sent)

    def test_setting_change_is_confirmed_while_the_ruleset_version_is_unreadable(self) -> None:
        self.rules = [{"type": "PULL_REQUEST", "repositoryRuleset": None, "parameters": {}}]
        self.merge = self.refuse(self.NOT_ALLOWED)
        self.tick(3)
        self.assertEqual(len(self.merges), 1)
        for count, field in enumerate(("allowed", "squash_allowed"), 2):
            setattr(self, field, not getattr(self, field))
            self.tick(3)
            self.assertEqual((len(self.merges), self.integrates.call_count), (count, count))

    def test_check_evidence_completed_after_a_refusal_is_not_a_change(self) -> None:
        cases = {"check not listed": lambda: self.checks.pop(0)}
        for field in ("workflowName", "name", "status", "conclusion", "startedAt", "completedAt", "detailsUrl"):
            cases[field] = lambda field=field: self.checks[0].update({field: None})
        cases["zero time"] = lambda: self.checks[0].update(completedAt="0001-01-01T00:00:00Z")
        cases["all times"] = lambda: [check.update(startedAt=None, completedAt=None) for check in self.checks]
        cases["all workflow names"] = lambda: [check.update(workflowName=None) for check in self.checks]
        for name, arrange in cases.items():
            for first in ("complete", "partial"):
                for message, sent in ((self.NOT_ALLOWED, 1), ("timeout", 3)):
                    with self.subTest(case=name, first=first, message=message):
                        self.assert_flapping_response_is_not_a_change(arrange, first, message, sent)

    def test_check_that_finishes_after_a_refusal_is_rechecked(self) -> None:
        pending = {"__typename": "CheckRun", "name": "lint", "status": "IN_PROGRESS",
                   "startedAt": "2026-12-29T08:20:00Z", "completedAt": "0001-01-01T00:00:00Z"}
        done = {**pending, "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-12-29T08:45:00Z"}
        known = list(self.checks)
        for name, seen_running in (("seen running first", True), ("only the result is seen", False)):
            with self.subTest(name):
                self.merges.clear()
                self.checks = list(known)
                self.bus_state, self.merge = {"tasks": {}}, self.refuse(self.NOT_ALLOWED)
                self.tick(2)
                if seen_running:
                    self.checks = [*known, pending]
                    self.tick(2)
                self.assertEqual(len(self.merges), 1)
                self.checks = [*known, done]
                self.tick(3)
                self.assertEqual((len(self.merges), self.entry()["auto_merge_attempt"]["attempts"]), (2, 1))

    def test_merge_state_that_is_not_known_waits_until_it_is_clean(self) -> None:
        def unset() -> None:
            del self.pr["mergeStateStatus"]

        for name, arrange in (
            ("missing", unset),
            ("null", lambda: self.pr.update(mergeStateStatus=None)),
            ("empty", lambda: self.pr.update(mergeStateStatus="")),
        ):
            with self.subTest(name):
                self.pr["state"], self.bus_state = "OPEN", {"tasks": {}}
                self.merges.clear()
                self.logged.clear()
                self.integrates.reset_mock()
                arrange()
                self.assert_waits_for("mergeability_unknown")
                self.pr["mergeStateStatus"] = "CLEAN"
                self.tick(2)
                self.assertEqual((len(self.merges), self.integrates.call_count), (1, 1))

    def test_confirmed_eligibility_change_is_rechecked_even_when_it_returns(self) -> None:
        self.pr["mergeStateStatus"], self.allowed = "BLOCKED", True
        self.merge = self.refuse(self.NOT_ALLOWED)
        self.tick(2)
        self.assertEqual((len(self.merges), self.integrates.call_count), (1, 1))

        # 暫時查不到資格不算改變。
        for error in (github_bus.GitHubBusOffline("dial tcp"), ValueError("bad json")):
            self.facts_error = error
            self.tick()
            self.assertEqual(self.entry()["merge_readiness"]["reason"], "merge_requirements_lookup_failed")
        self.facts_error = None
        self.facts = {"mergeStateStatus": "UNKNOWN"}
        self.tick()
        self.facts = {}
        self.tick(2)
        self.assertEqual((len(self.merges), self.integrates.call_count), (1, 1))

        self.allowed = False
        self.tick()
        self.assertFalse(self.entry()["merge_readiness"]["ready"])
        self.allowed = True
        self.integrates.return_value = (False, "breaks dev")
        self.tick(2)
        self.assertEqual((len(self.merges), self.integrates.call_count), (1, 3))
        self.integrates.return_value = (True, "ok")
        self.tick(3)
        self.assertEqual((len(self.merges), self.integrates.call_count), (2, 4))

    def test_native_rule_change_is_rechecked_once_per_change(self) -> None:
        for state in ("BLOCKED", "CLEAN"):
            with self.subTest(state=state):
                self.allowed, self.rules, self.bus_state = True, [], {"tasks": {}}
                self.protection = self.protected(requiresApprovingReviews=True, requiredApprovingReviewCount=1)
                self.pr["mergeStateStatus"] = state
                self.merge = self.refuse("GraphQL: At least 1 approving review is required by reviewers")
                self.merges.clear()
                self.integrates.reset_mock()
                self.tick(3)
                self.assertEqual((len(self.merges), self.integrates.call_count), (1, 1))
                changes = (
                    lambda: self.protection.update(requiredApprovingReviewCount=2),
                    lambda: self.rules.append({"type": "PULL_REQUEST", "repositoryRuleset": {"updatedAt": "1"}}),
                    lambda: self.rules[0].update(repositoryRuleset={"updatedAt": "2"}),
                    lambda: setattr(self, "allowed", False),
                )
                for count, change in enumerate(changes[:3] if state == "BLOCKED" else changes, 2):
                    change()
                    self.tick(3)
                    self.assertEqual((len(self.merges), self.integrates.call_count), (count, count))

    def test_change_seen_while_another_gate_holds_is_not_forgotten(self) -> None:
        self.merge = self.refuse(self.NOT_ALLOWED)
        for count, (field, value) in enumerate((("mergeStateStatus", "DIRTY"), ("baseRefName", "main"),
                                                ("state", "CLOSED"), ("isDraft", True)), 1):
            with self.subTest(field=field):
                known = self.pr[field]
                self.tick(2)
                self.assertEqual(len(self.merges), count)
                self.pr[field] = value
                self.tick()
                self.assertEqual(len(self.merges), count)
                self.pr[field] = known
        self.tick(2)
        self.assertEqual(len(self.merges), 5)

    def test_refusals_are_classified_and_unrecognised_text_stays_unknown(self) -> None:
        for text, reason in (
            (self.NOT_ALLOWED, "auto_merge_unsupported"),
            ('GraphQL: Required status check "validate" is expected. (mergePullRequest)', "required_check_unsatisfied"),
            ("GraphQL: At least 1 approving review is required by reviewers with write access. (mergePullRequest)",
             "review_required"),
            ("X Pull request #7 is not mergeable: the merge commit cannot be cleanly created.", "merge_conflict"),
            ("X Pull request #7 is not mergeable: the base branch policy prohibits the merge.", "branch_protection"),
            ("GraphQL: Head branch was modified. Review and try the merge again. (mergePullRequest)",
             "candidate_or_base_changed"),
            ("GraphQL: Pull Request is still a draft (mergePullRequest)", "draft"),
            ("GitHub CLI timed out after 8s while running: gh pr merge 607 --auto --match-head-commit abc", ""),
            ("HTTP 502: Bad Gateway", ""),
        ):
            with self.subTest(text=text):
                self.assertEqual(github_bus._merge_refusal_reason(text), reason)

    def test_unknown_receipt_is_rechecked_and_bounded_and_never_recorded_as_merged(self) -> None:
        self.merge = self.refuse("GitHub CLI timed out after 8s", github_bus.GitHubBusOffline)
        self.tick(6)
        self.assertEqual(len(self.merges), 3)
        self.assertEqual(self.deferred(), ["merge_receipt_unknown"] * 3)
        self.assertEqual(self.entry()["auto_merge_attempt"]["outcome"], "unknown")
        self.assertNotIn("auto_merge_candidate_sha", self.entry())
        self.board.assert_not_called()

    def test_unknown_receipt_that_did_merge_is_read_back_without_resubmission(self) -> None:
        def merged_but_timed_out() -> None:
            self.accept()
            raise github_bus.GitHubBusOffline("GitHub CLI timed out after 8s")
        self.merge = merged_but_timed_out
        self.tick(2)
        github_bus.reconcile_candidate_lifecycle(self.config, self.bus_state, {"tasks": [self.task]}, self.REPO)
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.board.call_args.kwargs["extra_env"]["MERGE_SHA"], self.MERGE_SHA)

    def test_normal_candidate_is_submitted_once_and_its_merge_is_read_back(self) -> None:
        with (
            mock.patch.object(github_bus, "load_bus_state", side_effect=lambda _config: self.bus_state),
            mock.patch.object(github_bus, "save_bus_state"),
            mock.patch.object(github_bus, "load_status", return_value={"tasks": [self.task]}),
            mock.patch.object(github_bus, "poll_pr_reviews", return_value=False),
            mock.patch.object(github_bus, "poll_issue_comments", return_value=False),
        ):
            reported = []
            for _ in range(2):
                self.bus_state.pop("last_sync_at", None)
                self.board.reset_mock()
                github_bus.sync_github_bus(self.config, {})
                self.assertIsNone(self.bus_state["last_error"])
                reported.append({call.kwargs["extra_env"]["MERGE_SHA"] for call in self.board.call_args_list})
        self.assertEqual(len(self.merges), 1)
        # 送出當輪不得宣稱已合併，下一輪由 GitHub 觀測查回合併版本。
        self.assertNotIn(self.MERGE_SHA, reported[0])
        self.assertEqual(reported[1], {self.MERGE_SHA})

    def test_accepted_request_without_a_merge_is_held_as_unconfirmed(self) -> None:
        self.merge = lambda: None
        self.tick(4)
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.deferred(), ["merge_unconfirmed"])

    def test_review_labels_are_not_added_after_full_ci_already_ran(self) -> None:
        config = {"github_bus": {**self.config["github_bus"], "labels": {"review": ["travel-review"]}}}
        task = {**self.task, "title": "t", "status": "review", "pr_url": ""}
        found = {"number": self.NUMBER, "url": self.pr["url"], "headRefOid": self.SHA}
        runs, checks = self.runs, self.checks
        without_full = [run for run in runs if run["id"] != self.FULL]
        status_only = [{"__typename": "StatusContext", "context": "lint", "state": "SUCCESS"}]
        offline = github_bus.GitHubBusOffline("dial tcp")
        for name, runs, checks, head, error, labelled in (
            ("full run", runs, checks, self.SHA, None, False),
            ("no full run", without_full, checks, self.SHA, None, True),
            ("full run, empty rollup", runs, [], self.SHA, None, False),
            ("full run, no Actions URL", runs, status_only, self.SHA, None, False),
            ("no run yet", [], [], self.SHA, None, True),
            ("no full run, empty rollup", without_full, [], self.SHA, None, True),
            ("lookup failed", without_full, checks, self.SHA, offline, False),
            ("lookup failed, empty rollup", without_full, [], self.SHA, offline, False),
            ("invalid response, empty rollup", without_full, [], self.SHA, ValueError("bad json"), False),
            ("head missing, empty rollup", without_full, [], None, None, False),
        ):
            with self.subTest(name):
                self.runs, self.checks, self.runs_error, self.pr["headRefOid"] = runs, checks, error, head
                with (
                    mock.patch.object(github_bus, "branch_has_diff", return_value=True),
                    mock.patch.object(github_bus, "review_branch_for_task", return_value=self.BRANCH),
                    mock.patch.object(github_bus, "build_template_body", return_value="body"),
                    mock.patch.object(github_bus, "find_existing_pr", return_value=found),
                    mock.patch.object(github_bus, "sync_optional_pr_metadata") as metadata,
                    mock.patch.object(github_bus, "run_gh", side_effect=lambda args: (
                        None if args[:2] == ["pr", "edit"] else self.github(args))),
                ):
                    self.assertTrue(github_bus.upsert_review_pr(config, {"tasks": {}}, {}, self.REPO, task))
                self.assertEqual(metadata.call_args.args[4], ["travel-review"] if labelled else [])


class RequiredCheckRecoveryTests(DispatchEnvironmentIsolation, _MergeReadinessFixture):
    """離線重播 #607。每輪由正式同步入口讀寫隔離看板及 bus 檔案。"""

    BROWSER_JOBS = (("workbench-browser", "SUCCESS"), ("workbench-api-browser", "SUCCESS"))

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.config["paths"] = {
            "github_bus_state": str(root / "github-bus-state.json"),
            "status_file": str(root / "ai-status.json"), "activity_log": str(root / "events.jsonl"),
        }
        self.task.update(candidate_generation="g1", title="Recovery", phase="Tooling", depends_on=[],
                         artifacts=[], next="integrating", last_update="2026-12-29T08:20:00Z",
                         candidate_lifecycle_version=1)
        self.task["candidate_review_handoff"] = {key: self.task[key] for key in (
            "owner", "reviewer", "candidate_branch", "candidate_sha", "candidate_generation"
        )}
        self.save_task()
        self.protection["requiredStatusChecks"] = [{"context": "validate", "app": {"slug": "github-actions"}}]
        self.labels = {"ci-full"}
        self.changed_path = "clients/full_v1/view.js"
        self.edits = []
        self.intents = []
        self.after_edit = lambda action: None
        self.add_run(52474537074, "pr-full", "07:38:48", "success", *self.BROWSER_JOBS, browser=True)
        self.block_like_607()
        self.add_run(52478808162, "pr-label-only", "08:08:34", "skipped",
                     *((name, "SKIPPED") for name, _ in self.BROWSER_JOBS), browser=True)
        clock = mock.patch.object(github_bus, "_iso_now_dt", return_value=github_bus._parse_iso("2026-12-29T08:30:00Z"))
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def save_task(self) -> None:
        github_bus.write_json(Path(self.config["paths"]["status_file"]), {
            "sprint": "test", "objective": "required checks", "handoffs": [], "blockers": [], "tasks": [self.task],
        })

    def github(self, args, **kwargs):
        if args[:2] == ["pr", "edit"]:
            self.assertEqual(args[:5], ["pr", "edit", "607", "--repo", self.REPO])
            action, label = args[5:]
            self.assertEqual(label, "ci-full")
            self.edits.append(action)
            persisted = github_bus.load_bus_state(self.config)["tasks"][self.task["id"]]
            self.intents.append(persisted["full_ci_trigger"])
            if action == "--remove-label":
                self.labels.remove(label)
            else:
                self.assertEqual(action, "--add-label")
                self.labels.add(label)
            self.after_edit(action)
            data = {}
        elif args[:2] == ["pr", "view"] and args[-1] == "labels":
            data = {"labels": [{"name": name} for name in self.labels]}
        elif args[0] == "api" and "/reviews?" in args[1]:
            data = []
        elif args[0] == "api" and "/compare/" in args[1]:
            data = {"status": "diverged"}
        elif args[0] == "api" and "/files?" in args[1]:
            data = [[{"filename": self.changed_path}]]
        else:
            return super().github(args, **kwargs)
        return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

    def sync(self, rounds=1):
        for _ in range(rounds):
            github_bus.sync_github_bus(self.config, {})
            self.bus_state = github_bus.load_bus_state(self.config)
            self.assertIsNone(self.bus_state["last_error"])
            self.task = github_bus.load_status(self.config)["tasks"][0]

    def replacement(self):
        self.add_run(52490000000, "pr-full", "09:00:00", "success", *self.FULL_JOBS)
        self.add_run(52490000001, "pr-full", "09:00:00", "success", *self.BROWSER_JOBS, browser=True)

    def test_shadow_after_success_recovers_once_through_sync(self):
        self.sync(4)
        self.assertEqual(self.entry()["merge_readiness"]["reason"], "required_check_superseded")
        self.assertEqual(self.merges, [])
        self.assertEqual(self.edits, ["--remove-label", "--add-label"])
        self.assertEqual([intent["state"] for intent in self.intents], ["removing_stale_label", "dispatching"])
        trigger = self.entry()["full_ci_trigger"]
        self.assertEqual({intent["operation_key"] for intent in self.intents}, {trigger["operation_key"]})
        self.assertEqual(trigger["recovery"]["checks"], [
            {"context": "validate", "source_run_id": 52474537110, "newer_run_id": 52478808179},
        ])
        self.assertEqual(trigger["recovery"]["handoff"], self.task["candidate_review_handoff"])
        self.assertEqual(trigger["observed_workflows"], {})
        self.replacement()
        self.allowed = True
        self.sync(2)
        self.assertEqual(self.entry()["merge_readiness"]["reason"], "blocked_unknown")
        self.assertEqual(self.merges, [])
        self.assertEqual(self.entry()["full_ci_trigger"]["observed_workflows"],
                         {"Repository validation": 52490000000, "Workbench browser": 52490000001})
        self.pr["mergeStateStatus"] = "CLEAN"
        self.sync(3)
        self.assertEqual([args[-1] for args in self.merges], [self.SHA])
        self.assertEqual(self.task["merge_sha"], self.MERGE_SHA)
        self.assertEqual(self.edits, ["--remove-label", "--add-label"])

    def test_clean_without_both_replacements_never_reuses_old_success(self):
        self.labels.clear()
        self.sync(3)
        self.pr["mergeStateStatus"] = "CLEAN"
        self.clock.return_value = github_bus._parse_iso("2026-12-30T10:00:00Z")
        self.sync(3)
        self.assertEqual(self.entry()["full_ci_gate"]["reason"], "required_check_recovery_pending")
        self.assertEqual(self.entry()["full_ci_trigger"]["state"], "unobserved_timeout")
        self.assertEqual(sum(row["type"] == "candidate_full_ci_trigger_unobserved" for row in self.logged), 1)
        self.add_run(52490000000, "pr-full", "09:00:00", "success", *self.FULL_JOBS)
        self.sync(3)
        self.assertEqual(self.entry()["full_ci_trigger"]["missing_workflows"], ["Workbench browser"])
        self.assertEqual(self.task["ci_status"], "queued")
        self.assertEqual(self.merges, [])
        self.add_run(52490000001, "pr-full", "09:00:00", "success", *self.BROWSER_JOBS, browser=True)
        self.sync(2)
        self.assertEqual(self.edits, ["--add-label"])
        self.assertEqual(len(self.merges), 1)

    def test_existing_new_full_is_followed_and_not_retriggered(self):
        self.sync()
        self.add_run(52480000000, "pr-full", "08:20:00", None)
        self.sync(2)
        self.assertEqual(self.task["ci_status"], "running")
        self.assertEqual(self.entry()["full_ci_observed"]["workflows"]["Repository validation"], 52480000000)
        self.runs[-1].update(status="completed", conclusion="cancelled")
        self.replacement()
        self.sync(2)
        self.assertEqual((self.edits, self.merges), ([], []))
        self.pr["mergeStateStatus"] = "CLEAN"
        self.sync(2)
        self.assertEqual((self.edits, len(self.merges)), ([], 1))

    def test_already_clean_and_label_before_success_need_no_refresh(self):
        self.sync()
        self.pr["mergeStateStatus"] = "CLEAN"
        self.sync(2)
        self.assertEqual((self.edits, len(self.merges)), ([], 1))
        self.assertEqual(self.entry()["full_ci_trigger"]["state"], "reused_existing")

    def test_pre_run_after_label_stays_reusable_even_if_still_blocked(self):
        self.replacement()
        self.sync(4)
        self.assertEqual(self.entry()["merge_readiness"]["reason"], "blocked_unknown")
        self.assertEqual((self.edits, self.merges), ([], []))
        self.pr["mergeStateStatus"] = "CLEAN"
        self.sync(2)
        self.assertEqual((self.edits, len(self.merges)), ([], 1))

    def test_repository_only_ruleset_recovers_from_an_observed_run(self):
        self.changed_path = "docs/readme.md"
        self.runs = [run for run in self.runs if run["workflow_id"] == 100]
        self.checks = [check for check in self.checks if check["workflowName"] == "Repository validation"]
        for run in self.runs:
            run["name"] = "Repository validation"
        self.protection = None
        self.rules = [{"type": "REQUIRED_STATUS_CHECKS", "parameters": {
            "strictRequiredStatusChecksPolicy": False, "requiredStatusChecks": [{"context": "validate", "integrationId": None}],
        }}]
        self.runs[1].update(status="in_progress", conclusion=None)
        self.sync()
        self.assertEqual(self.entry()["full_ci_trigger"]["state"], "run_observed")
        self.runs[1].update(status="completed", conclusion="success")
        self.sync(3)
        self.assertEqual(self.entry()["full_ci_trigger"]["required_workflows"], ["Repository validation"])
        self.assertEqual(self.edits, ["--remove-label", "--add-label"])
        self.add_run(52490000000, "pr-full", "09:00:00", "success", *self.FULL_JOBS)
        self.pr["mergeStateStatus"] = "CLEAN"
        self.sync(2)
        self.assertEqual(len(self.merges), 1)

    def test_lost_add_receipt_never_retries_even_if_label_disappears(self):
        def timeout(action):
            if action == "--add-label":
                self.labels.clear()
                raise github_bus.GitHubBusOffline("lost receipt")

        self.after_edit = timeout
        self.sync(2)
        receipt = self.entry()["full_ci_trigger"]
        self.assertEqual(receipt["state"], "unknown")
        self.clock.return_value = github_bus._parse_iso("2026-12-30T10:00:00Z")
        self.sync(4)
        self.assertEqual(self.entry()["full_ci_trigger"]["state"], "unknown")
        self.assertEqual(self.merges, [])
        self.replacement()
        self.sync(2)
        self.assertEqual(self.entry()["full_ci_trigger"]["state"], "run_observed")
        self.assertEqual(self.entry()["full_ci_trigger"]["operation_key"], receipt["operation_key"])
        self.add_run(52500000000, "pr-label-only", "09:30:00", "skipped", (self.RAW_NAME, "SKIPPED"))
        self.sync(4)
        self.assertEqual(self.entry()["merge_readiness"]["reason"], "required_check_superseded")
        self.assertEqual(self.edits, ["--remove-label", "--add-label"])
        self.assertEqual(self.merges, [])

    def test_process_exit_between_add_and_receipt_reads_durable_intent(self):
        def crash(action):
            if action == "--add-label":
                raise SystemExit("lost process")

        self.after_edit = crash
        with self.assertRaisesRegex(SystemExit, "lost process"):
            self.sync(2)
        self.sync(4)
        self.assertEqual(self.entry()["full_ci_trigger"]["reconciled_from"], "dispatching")
        self.assertEqual(self.edits, ["--remove-label", "--add-label"])
        self.assertEqual(self.merges, [])

    def test_remove_timeout_is_reconciled_before_any_add(self):
        def timeout(action):
            if action == "--remove-label":
                raise github_bus.GitHubBusOffline("lost receipt")

        self.after_edit = timeout
        self.sync(2)
        self.assertEqual(self.entry()["full_ci_trigger"]["state"], "removing_stale_label")
        self.labels.add("ci-full")
        self.sync(3)
        self.assertEqual(self.edits, ["--remove-label"])
        self.labels.clear()
        self.clock.return_value = github_bus._parse_iso("2026-12-30T10:00:00Z")
        self.sync(4)
        self.assertEqual(self.edits, ["--remove-label", "--add-label"])
        self.assertEqual(len({row["operation_key"] for row in self.intents}), 1)

    def test_head_drift_between_remove_and_add_stops_the_trigger(self):
        self.after_edit = lambda action: self.pr.update(headRefOid="f" * 40)
        self.sync(4)
        self.assertEqual(self.edits, ["--remove-label"])
        self.assertEqual(self.merges, [])
        self.assertEqual(self.task["candidate_sha"], self.SHA)

    def test_approval_withdrawn_between_remove_and_add_stops_the_trigger(self):
        def withdraw(action):
            self.task.update(reviewed_sha=None, candidate_review_handoff=None, status="in_progress")
            self.save_task()

        self.after_edit = withdraw
        self.sync(4)
        self.assertEqual(self.edits, ["--remove-label"])
        self.assertEqual(self.merges, [])

    def test_newer_failure_returns_to_owner_without_another_label(self):
        self.sync(2)
        self.add_run(52490000000, "pr-full", "09:00:00", "failure", ("validate", "FAILURE"))
        self.sync(4)
        self.assertEqual((self.task["status"], self.task["ci_status"]), ("in_progress", "failure"))
        self.assertEqual(self.edits, ["--remove-label", "--add-label"])
        self.assertEqual(self.merges, [])

    def test_missing_required_check_cannot_be_queued_even_if_auto_merge_allowed(self):
        self.allowed = True
        self.replacement()
        self.protection["requiredStatusCheckContexts"].append("lint")
        self.sync(3)
        self.assertEqual((self.edits, self.merges), ([], []))
        self.assertEqual(self.entry()["merge_readiness"]["reason"], "required_check_missing")

    def test_cancelled_replacement_can_still_reconcile_manual_same_head_success(self):
        self.sync(2)
        self.add_run(52480000000, "pr-full", "08:40:00", "cancelled", ("validate", "CANCELLED"))
        self.sync()
        self.assertEqual((self.task["status"], self.task["ci_status"]), ("in_progress", "failure"))
        self.replacement()
        self.pr["mergeStateStatus"] = "CLEAN"
        self.sync(3)
        self.assertEqual(self.edits, ["--remove-label", "--add-label"])
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.task["merge_sha"], self.MERGE_SHA)

    def test_known_newer_run_temporarily_missing_cannot_restore_old_result(self):
        self.sync()
        self.add_run(52480000000, "pr-full", "08:20:00", None)
        self.sync()
        self.runs.pop()
        self.sync(3)
        self.assertEqual(self.edits, [])
        self.pr["mergeStateStatus"] = "CLEAN"
        self.sync(2)
        self.assertEqual(self.merges, [])
        self.replacement()
        self.sync(2)
        self.assertEqual(len(self.merges), 1)

    def test_foreign_pr_with_same_number_is_never_rebound(self):
        self.task["pr_url"] = "https://github.com/other/project/pull/607"
        self.save_task()
        self.sync(3)
        self.assertEqual(self.task["pr_url"], "https://github.com/other/project/pull/607")
        self.assertEqual((self.edits, self.merges), ([], []))

    def test_warm_diagnosis_cannot_authorize_a_changed_snapshot(self):
        # 保留上輪已判定的缺口，逐項改變送出時能查到的證據。
        self.runs = [run for run in self.runs if run["id"] != self.LABEL_ONLY]
        self.checks = [check for check in self.checks if github_bus.action_run_id(check) != self.LABEL_ONLY]
        self.sync()
        self.assertIn("shadowed_checks", self.entry()["merge_readiness"])
        fields = ("task", "pr", "runs", "checks", "protection", "rules", "facts", "bus_state")
        original = copy.deepcopy({key: getattr(self, key) for key in fields})
        cases = {
            "unapproved": lambda: self.task.update(reviewed_sha=None),
            "stale approval": lambda: self.task.update(reviewed_sha="f" * 40),
            "new generation": lambda: self.task.update(candidate_generation="g2"),
            "handoff void": lambda: self.task.update(candidate_review_handoff=None),
            "reviewer changed": lambda: self.task.update(reviewer="Codex"),
            "self review": lambda: (self.task.update(reviewer=self.task["owner"]),
                                    self.task["candidate_review_handoff"].update(reviewer=self.task["owner"])),
            "fork": lambda: self.pr.update(isCrossRepository=True),
            "different URL": lambda: self.pr.update(url=f"https://github.com/{self.REPO}/pull/608"),
            "wrong base": lambda: self.pr.update(baseRefName="main"),
            "head changed": lambda: self.pr.update(headRefOid="f" * 40),
            "queued": lambda: self.pr.update(autoMergeRequest={"enabledAt": "2026-12-29T08:25:00Z"}),
            "review": lambda: self.pr.update(reviewDecision="CHANGES_REQUESTED"),
            "unknown": lambda: self.pr.update(mergeStateStatus="UNKNOWN"),
            "behind": lambda: self.pr.update(mergeStateStatus="BEHIND"),
            "changed between reads": lambda: self.facts.update(headRefOid="b" * 40),
            "protection absent": lambda: setattr(self, "protection", None),
            "additional rule": lambda: self.rules.append({"type": "MERGE_QUEUE"}),
            "additional check": lambda: self.protection.update(
                requiredStatusCheckContexts=["validate", "zzz"],
                requiredStatusChecks=[{"context": name, "app": None} for name in ("validate", "zzz")]),
            "incomplete protection": lambda: self.protection.pop("requiresDeployments"),
            "unrelated failure": lambda: self.checks[0].update(conclusion="FAILURE"),
            "required job missing": lambda: self.checks.pop(1),
            "not completed first": lambda: self.checks[1].update(completedAt="2026-12-29T08:08:34Z"),
            "other repo check": lambda: self.checks[1].update(
                detailsUrl=f"https://github.com/other/project/actions/runs/{self.FULL}/job/1"),
            "newer label missing PR": lambda: self.runs[-2].update(pull_requests=[]),
            "other PR": lambda: self.runs[-2]["pull_requests"][0].update(number=608),
            "other PR head": lambda: self.runs[-2]["pull_requests"][0].update(head={"sha": "c" * 40}),
            "other base": lambda: self.runs[-2]["pull_requests"][0]["base"].update(ref="main"),
            "other branch": lambda: self.runs[-2].update(head_branch="other"),
            "other repo": lambda: self.runs[-2].update(repository={"full_name": "other/project"}),
            "other workflow": lambda: self.runs[-2].update(path=".github/workflows/other.yml"),
            "other workflow id": lambda: self.runs[-2].update(workflow_id=999),
            "other event": lambda: self.runs[-2].update(event="push"),
            "missing source time": lambda: self.checks[1].pop("completedAt"),
            "label not skipped": lambda: self.runs[-2].update(conclusion="success"),
            "label missing timestamp": lambda: self.runs[-2].pop("created_at"),
            "label title mismatch": lambda: self.runs[-2].update(display_title="pr-label-only " + "f" * 40),
            "newer fast": lambda: self.add_run(52480000000, "pr-fast", "08:25:00", "success",
                                                ("validate-fast", "SUCCESS")),
            "no checks yet": lambda: self.add_run(52480000000, "pr-full", "08:25:00", None),
            "in flight without rollup": lambda: self.add_run(52480000000, "pr-label-only", "08:25:00", None),
            "late failure without check": lambda: (self.add_run(52480000000, "pr-full", "08:25:00", "failure"),
                                                    self.runs[-1].update(workflow_id=999, path="other.yml")),
        }
        for name, arrange in cases.items():
            with self.subTest(case=name):
                for key, value in copy.deepcopy(original).items():
                    setattr(self, key, value)
                self.edits.clear()
                self.merges.clear()
                arrange()
                self.save_task()
                github_bus.save_bus_state(self.config, self.bus_state)
                self.sync(2)
                self.assertEqual((self.edits, self.merges), ([], []))

    def test_readiness_keeps_diagnosis_but_excludes_other_requirements(self):
        self.allowed = True
        observation = github_bus.candidate_pr_observation(self.REPO, self.NUMBER)
        readiness = github_bus.evaluate_merge_readiness(self.REPO, self.NUMBER, observation)
        self.assertFalse(readiness["ready"])
        self.assertEqual(readiness["shadowed_checks"], [
            {"context": "validate", "source_run_id": 52474537110, "newer_run_id": 52478808179},
        ])
        for extra in ({"requiresConversationResolution": True}, {"requiresStrictStatusChecks": True},
                      {"requiredStatusChecks": [{"context": "validate", "app": {"slug": "other"}}]},
                      {"requiredStatusCheckContexts": ["validate", "zzz"]}, {"requiredStatusChecks": None}):
            with self.subTest(extra=extra), mock.patch.dict(self.protection, extra):
                readiness = github_bus.evaluate_merge_readiness(self.REPO, self.NUMBER, observation)
                self.assertEqual(readiness["reason"], "required_check_superseded")
                self.assertNotIn("shadowed_checks", readiness)
                self.assertFalse(readiness["ready"])


class IntegrationTipTests(unittest.TestCase):
    def test_tip_follows_the_integration_ref_and_is_empty_without_a_repository(self) -> None:
        self.assertEqual(github_bus._integration_tip({}), "")
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                    cwd=tmp, check=True, capture_output=True, text=True,
                ).stdout.strip()

            config = {"paths": {"status_file": str(Path(tmp) / "ai-status.json")}}
            git("init", "-q")
            for message in ("first", "second"):
                git("commit", "--allow-empty", "--no-verify", "-qm", message)
                git("update-ref", "refs/remotes/origin/dev", "HEAD")
                self.assertEqual(github_bus._integration_tip(config), git("rev-parse", "HEAD"))
            git("update-ref", "-d", "refs/remotes/origin/dev")
            self.assertEqual(github_bus._integration_tip(config), "")
            tree = git("rev-parse", "HEAD^{tree}")
            git("update-ref", "refs/remotes/origin/dev", tree)
            self.assertEqual(github_bus._integration_tip(config), "")


class GitHubSyncResultTests(unittest.TestCase):
    def _config(self, root: Path, *, enabled: bool = True) -> dict:
        status_path = root / "ai-status.json"
        status_path.write_text('{"tasks": []}\n', encoding="utf-8")
        return {
            "github_bus": {
                "enabled": enabled,
                "repo": "example/repo",
                "poll_interval_seconds": 30,
                "offline_backoff_seconds": 300,
            },
            "paths": {
                "status_file": str(status_path),
                "github_bus_state": str(root / "github-bus-state.json"),
                "activity_log": str(root / "activity.jsonl"),
            },
        }

    def test_distinguishes_disabled_offline_skipped_and_succeeded(self) -> None:
        from datetime import datetime, timezone

        now = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            disabled_cfg = self._config(root, enabled=False)
            self.assertEqual(github_bus.github_sync_skip_reason(disabled_cfg), "disabled")
            disabled = github_bus.sync_github_bus_result(disabled_cfg, {})
            self.assertEqual(disabled.status, "disabled")
            self.assertFalse(disabled.changed)

            cfg = self._config(root, enabled=True)
            Path(cfg["paths"]["status_file"]).write_text(
                json.dumps({"tasks": [{"id": "T-1", "status": "in_progress"}]}),
                encoding="utf-8",
            )
            Path(cfg["paths"]["github_bus_state"]).write_text(
                json.dumps(
                    {
                        **github_bus.default_bus_state(),
                        "repo": "example/repo",
                        "tasks": {"T-1": {"ops_issue": {"number": 42}}},
                    }
                ),
                encoding="utf-8",
            )
            self.assertIsNone(github_bus.github_sync_skip_reason(cfg))

            def timeout_gh(args: list[str], **_kwargs) -> subprocess.CompletedProcess:
                raise subprocess.TimeoutExpired(["gh", *args], 30)

            with (
                mock.patch.object(github_bus, "run_gh_process", side_effect=timeout_gh),
                mock.patch.object(github_bus, "sync_outbound", return_value=False),
                mock.patch.object(github_bus, "reconcile_candidate_lifecycle", return_value=False),
                mock.patch.object(github_bus, "poll_pr_reviews", return_value=False),
                mock.patch.object(github_bus, "trigger_candidate_full_ci", return_value=False),
                mock.patch.object(github_bus, "request_candidate_auto_merge", return_value=False),
                mock.patch.object(github_bus, "utc_now", return_value="2027-01-01T00:00:00Z"),
                mock.patch.object(github_bus, "_iso_now_dt", return_value=now),
            ):
                offline = github_bus.sync_github_bus_result(cfg, {})
            self.assertEqual(offline.status, "offline")
            self.assertFalse(offline.changed)

            with mock.patch.object(github_bus, "_iso_now_dt", return_value=now):
                self.assertEqual(github_bus.github_sync_skip_reason(cfg), "offline_backoff")
                skipped_offline = github_bus.sync_github_bus_result(cfg, {})
            self.assertEqual(skipped_offline.status, "skipped")
            self.assertEqual(skipped_offline.reason, "offline_backoff")

            later = datetime(2027, 1, 1, 0, 10, 0, tzinfo=timezone.utc)
            with (
                mock.patch.object(github_bus, "sync_outbound", return_value=True),
                mock.patch.object(github_bus, "reconcile_candidate_lifecycle", return_value=False),
                mock.patch.object(github_bus, "poll_pr_reviews", return_value=False),
                mock.patch.object(github_bus, "trigger_candidate_full_ci", return_value=False),
                mock.patch.object(github_bus, "request_candidate_auto_merge", return_value=False),
                mock.patch.object(github_bus, "poll_issue_comments", return_value=False),
                mock.patch.object(github_bus, "utc_now", return_value="2027-01-01T00:10:00Z"),
                mock.patch.object(github_bus, "_iso_now_dt", return_value=later),
            ):
                succeeded = github_bus.sync_github_bus_result(cfg, {})
            self.assertEqual(succeeded.status, "succeeded")
            self.assertTrue(succeeded.changed)

            with mock.patch.object(github_bus, "_iso_now_dt", return_value=later):
                self.assertEqual(github_bus.github_sync_skip_reason(cfg), "poll_interval")
                skipped_interval = github_bus.sync_github_bus_result(cfg, {})
                self.assertFalse(github_bus.sync_github_bus(cfg, {}))
            self.assertEqual(skipped_interval.status, "skipped")
            self.assertEqual(skipped_interval.reason, "poll_interval")

    def test_sync_github_bus_result_aggregates_inner_outbound_offline_and_error(self) -> None:
        from datetime import datetime, timezone

        now = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        for mode, expected_status in (("timeout", "offline"), ("error", "failed")):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmpdir:
                    cfg = self._config(Path(tmpdir), enabled=True)
                    cfg["github_bus"]["templates"] = {
                        "ops_issue": "tools/development-orchestrator/templates/github_ops_issue.md"
                    }
                    Path(cfg["paths"]["status_file"]).write_text(
                        json.dumps({"tasks": [{"id": "T-BLK", "status": "blocked"}]}),
                        encoding="utf-8",
                    )
                    Path(cfg["paths"]["github_bus_state"]).write_text(
                        json.dumps({**github_bus.default_bus_state(), "repo": "example/repo"}),
                        encoding="utf-8",
                    )

                    def fake_gh(args: list[str], **_kwargs) -> subprocess.CompletedProcess:
                        if "issue" in args and "list" in args:
                            if mode == "timeout":
                                raise subprocess.TimeoutExpired(["gh", *args], 30)
                            return subprocess.CompletedProcess(["gh", *args], 1, "", "HTTP 500")
                        return subprocess.CompletedProcess(["gh", *args], 0, "[]", "")

                    with (
                        mock.patch.object(github_bus, "run_gh_process", side_effect=fake_gh),
                        mock.patch.object(github_bus, "utc_now", return_value="2027-01-01T00:00:00Z"),
                        mock.patch.object(github_bus, "_iso_now_dt", return_value=now),
                    ):
                        result = github_bus.sync_github_bus_result(cfg, {})

                    self.assertEqual(result.status, expected_status)
                    activity = Path(cfg["paths"]["activity_log"]).read_text(encoding="utf-8")
                    self.assertIn("github_ops_issue_failed", activity)
                    bus_state = json.loads(
                        Path(cfg["paths"]["github_bus_state"]).read_text(encoding="utf-8")
                    )
                    if expected_status == "offline":
                        self.assertIsNotNone(bus_state.get("offline_until"))
                    else:
                        self.assertIsNone(bus_state.get("offline_until"))
                        self.assertIn("HTTP 500", result.error or "")
