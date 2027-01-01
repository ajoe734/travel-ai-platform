#!/usr/bin/env python3
from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
import pathlib
import tempfile
import unittest
from unittest import mock
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "ai_status", ROOT / "tools" / "development-orchestrator" / "bin" / "ai_status.py"
)
assert SPEC is not None and SPEC.loader is not None
ai_status = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ai_status)


# Complete sealed C073 task, not a reduced invented lifecycle fixture.
# Authority SHA256: 6d3dc0f114c637c44f38fcbe20d3f6e45ec6a0b19e8d115ba24f1c448aa8806b
FROZEN_C073_TASK = json.loads(r'''
{
  "id": "C073-OFFBOARDING-FINAL-EXIT-FLOW-20261015",
  "title": "原C073正式退場閉環綁定canonical資格並禁止已配對退場車回候選",
  "summary_zh": "完成原終止委託／下架／debranding最終退場的真canonical ACK與讀回、候選／派送拒絕；保留暫時除標識恢復與既有terminated guards，不把所有completed永久retired。",
  "phase": "remaining-original-functional-fixes-20261015",
  "owner": "Claude",
  "reviewer": "Claude2",
  "status": "in_progress",
  "depends_on": [
    "SR-QA-SUPPLY-001"
  ],
  "artifacts": [],
  "acceptance": [
    "Complete the original final commission termination/offboarding/debranding flow through the actual existing handlers and canonical registry state. A final-exit success must await its required canonical write, propagate pending/rejected storage honestly, and return a record/envelope only after success. Retain work-order reference/completion evidence and authoritative readback; a log-only catch, optimistic cache or local receipt is insufficient. Bind final exit to existing lifecycle/contract eligibility without silently inventing new financial, identity or re-entry policy. Scope a throwing/awaited persistence path to the actual affected C073 mutations; do not alter unrelated shared writers.",
    "Use an existing healthy vehicle with a real driver/vehicle supply pair, valid current commission/insurance/approved exclusivity and legitimate service/driver conditions. Demonstrate original-before failure and fixed-after that final exit remains excluded after pending→complete debranding and in the no-debranding final-exit branch. Exercise getVehicleDispatchability, actual getEligibleCandidates and real service-product/owned assignment/candidate consumers or their actual production guard entry points. A newly provisioned unpaired vehicle being absent proves nothing about retired candidate re-entry. Preserve final-exit state/evidence through existing persistence/readback, and test rejected/pending write behavior without starting a VM database/server.",
    "Preserve legitimate temporary/nonretired debranding/compliance recovery and independently valid commission semantics; do not make every completed work-order permanently retired. Preserve actual contract_terminated rejection, manual hold, insurance/exclusivity, vehicle/driver/product/tenant/auth guards, duplicate/no-pending completion refusal, original noDB/controlled mode and report monthly-removal evidence. The old Source QA restoration assertion must be qualified explicitly against final-exit versus nonretired behavior using original C073/SA/PRD authority, not silently deleted, skipped or weakened. No USER technical-method decision or new standalone authority report is required merely to bind this original final-exit rule.",
    "After normal shared-file serialization with the original Demo holder, adapt only the verified direct async callers in authorized hunks, add meaningful task-owned regressions using actual production methods/controllers and retain all original business/SQL/negative assertions. Run impacted repository unit/typecheck/lint and mandatory exact-candidate CI; record actual commands/exits, original-before/fixed-after, base/candidate, original assigned independent reviewer verdict and normal protected merge in task UAT and the four own Source keys. No VM product/dev/preview/HTTP/browser/E2E/PG/Docker server. Source DONE is scoped; original full C073 real-role/hosted and whole-goal/Final evidence is not inferred."
  ],
  "next": "CI unit job timed out at 20min amid heavy concurrent CI load, not a code failure. Reran failed job via gh run rerun --failed; monitoring for green.",
  "last_update": "2026-10-16T01:23:36Z",
  "candidate_lifecycle_version": 1,
  "task_class": "implementation",
  "mutates_canonical": true,
  "external_gate": false,
  "write_scopes": [
    "apps/api/src/modules/regulatory-registry/regulatory-registry.service.ts",
    "apps/api/src/modules/regulatory-registry/regulatory-registry.controller.ts",
    "apps/api/tests/unit/regulatory-registry.service.test.ts",
    "tests/unit/system-remediation/sr-qa-supply-001/sr-qa-supply-001-registry-eligibility.test.ts",
    "tests/unit/reporting-filing.test.ts",
    "tests/unit/c073-final-offboarding-eligibility-20261015/",
    "docs/04-uat/system-remediation-20260906/C073-OFFBOARDING-FINAL-EXIT-FLOW-20261015.md"
  ],
  "required_acceptance": [
    "c073-final-exit_canonical-ack-and-readback",
    "c073-final-exit_paired-candidate-and-assignment-refusal",
    "c073-final-exit_temporary-recovery-and-existing-guards-preserved",
    "c073-final-exit_exact-candidate-validation"
  ],
  "priority": "P1",
  "eligible_agents": {
    "owner": [
      "Claude"
    ],
    "reviewer": [
      "Claude2"
    ]
  },
  "registered_by": "Supervisor original C073/C097/C109 accepted Source gaps; no new product capability",
  "read_dependencies": [
    "/home/lupin/workspace/travel-ai-platform/.local/goal-continuation-20261015T1114-internal-functional-root/C073-current-accepted-offboarding-debranding-dataflow-readonly-audit.json",
    "/home/lupin/workspace/travel-ai-platform/.local/goal-continuation-20261015T1114-internal-functional-root/C073-OFFBOARDING-FINAL-EXIT-FLOW-20261015.task-spec.json",
    "/home/lupin/workspace/travel-ai-platform/docs/02-architecture/phase1-operational-complete-remediation-plan-20260430.md",
    "/home/lupin/workspace/travel-ai-platform/docs/01-product/platform-admin-ops-tenant-console-product-spec-20260508.md",
    "/home/lupin/workspace/travel-ai-platform/docs/04-uat/system-remediation-20260906/SR-QA-SUPPLY-001.md",
    "/home/lupin/workspace/travel-ai-platform/.local/goal-continuation-20261015T2159-original-remaining-work-and-safe-execution-root/ONE-current-original-remaining-frontier-and-writer-preflight.json",
    "/home/lupin/workspace/travel-ai-platform/.local/goal-continuation-20261015T2159-original-remaining-work-and-safe-execution-root/Demo-original-acceptance-worker-and-two-Source-hunk-holder-metadata-readonly-evidence.json",
    "/home/lupin/workspace/travel-ai-platform/.local/goal-continuation-20261015T2159-original-remaining-work-and-safe-execution-root/C073-OFFBOARDING-FINAL-EXIT-FLOW-20261015-R2.task-spec.json",
    "/home/lupin/workspace/travel-ai-platform/.local/goal-continuation-20261015T2159-original-remaining-work-and-safe-execution-root/TENANT-PRIVILEGED-GRANT-SESSION-CONSUMER-FLOW-20261015-R2.task-spec.json",
    "/home/lupin/workspace/travel-ai-platform/.local/passenger-transport-bureau-review-20261015/actual-E04-unstarted-R2-normal-source-capacity-assignment.json",
    "/home/lupin/workspace/travel-ai-platform/.local/passenger-transport-bureau-review-20261015/E04-unstarted-source-capacity-routing-readonly-audit-20261016.json"
  ],
  "task_spec_ref": "/home/lupin/workspace/travel-ai-platform/.local/goal-continuation-20261015T2159-original-remaining-work-and-safe-execution-root/C073-OFFBOARDING-FINAL-EXIT-FLOW-20261015-R2.task-spec.json",
  "task_spec_sha256": "d359621e4f3734f1fb02a1a95e0ffa3d1208ddbb2b7fac4674381ee1d8970190",
  "source_commit": "8e56ea2db5435d57834899fca8018634b0a9fac0",
  "branch": "claude/c073-offboarding-final-exit-flow-20261015",
  "integration_notes": "Original requirement continuation only. Preserve accepted narrow Source/QA/live credit and original task objects, no reopened DONE or added product denominator. Shared-file dependencies serialize the existing Demo/adapter and the new placard/notice writers; they do not redefine full capability or create global Source gates. No VM product/runtime, cloud/Operator, Root WIP or other-worker control.",
  "candidate_generation": "15e8a4dee19c4edba69678858407e8b4",
  "candidate_sha": "f86d772bf7e4c4fcc1c1cf7ea813ad29c1be22e1",
  "candidate_branch": "claude/c073-offboarding-final-exit-flow-20261015",
  "worker_outcomes": {
    "claude-20261015T233540Z-4e110351": {
      "outcome": "advanced",
      "command": "handoff",
      "agent": "Claude",
      "role": "owner",
      "candidate_sha": "f86d772bf7e4c4fcc1c1cf7ea813ad29c1be22e1",
      "candidate_generation": "15e8a4dee19c4edba69678858407e8b4",
      "summary": "Fixed C073 final-exit eligibility bug (completed offboarding, both debranding-required and no-debranding branches, never blocked dispatch/candidates/real assignment guard once offboarding closed out; now permanent). Added throwing/awaited canonical persistence for initiate/completeVehicleDebranding. Flipped and annotated pre-existing tests that encoded the bug; added tests/unit/c073-final-offboarding-eligibility-20261015/ with real RegulatoryRegistryService+VehicleEligibilityService wiring against a paired seed vehicle, incl. a reversible manual-hold control case. UAT doc at docs/04-uat/system-remediation-20260906/C073-OFFBOARDING-FINAL-EXIT-FLOW-20261015.md, including explicit supersession note over SR-QA-SUPPLY-001's stale C073 claim. All targeted vitest suites green; tsc/eslint show only pre-existing unrelated repo drift, verified zero new errors in touched files. Pushed to origin.",
      "at": "2026-10-16T00:02:16Z"
    },
    "claude-20261016T011916Z-9c7634f6": {
      "outcome": "progress",
      "command": "progress",
      "agent": "Claude",
      "role": "owner",
      "candidate_sha": "f86d772bf7e4c4fcc1c1cf7ea813ad29c1be22e1",
      "candidate_generation": "15e8a4dee19c4edba69678858407e8b4",
      "summary": "CI unit job timed out at 20min amid heavy concurrent CI load, not a code failure. Reran failed job via gh run rerun --failed; monitoring for green.",
      "at": "2026-10-16T01:23:36Z"
    }
  },
  "pr_url": "https://github.com/ajoe734/travel-ai-platform/pull/2713",
  "ci_status": "failure",
  "ci_sha": "f86d772bf7e4c4fcc1c1cf7ea813ad29c1be22e1",
  "ci_run_url": "https://github.com/ajoe734/travel-ai-platform/actions/runs/38827374690/job/116737961705"
}
''')


class CiRecoveryIndependentReviewTest(unittest.TestCase):
    def setUp(self) -> None:
        from control_plane.domain.dispatch_policy import ReadyDispatchPolicy, resolve_dispatch_target

        self.policy = ReadyDispatchPolicy()
        self.resolve = resolve_dispatch_target
        self.log = mock.patch.object(ai_status, "append_log").start()
        self.addCleanup(mock.patch.stopall)

    def state(self) -> dict:
        return {"tasks": [copy.deepcopy(FROZEN_C073_TASK)], "handoffs": [], "blockers": []}

    def reconcile(self, state: dict, ci: str, **observation: str) -> None:
        task = state["tasks"][0]
        env = {"AI_NAME": "Supervisor", "CANDIDATE_HEAD_SHA": task["candidate_sha"],
               "CANDIDATE_CI_STATUS": ci,
               "CI_RUN_URL": "https://github.com/ajoe734/travel-ai-platform/actions/runs/38827374483",
               **observation}
        with mock.patch.dict(os.environ, env, clear=True):
            ai_status.command_reconcile_candidate(state, [task["id"]])

    def decision(self, state: dict):
        task = state["tasks"][0]
        return self.resolve(task, {t["id"]: t for t in state["tasks"]}, self.policy)

    def assert_review(self, state: dict) -> None:
        task = state["tasks"][0]
        self.assertEqual(task["status"], "review")
        decision = self.decision(state)
        self.assertIsNotNone(decision)
        self.assertEqual((decision.target_agent, decision.reason.value), ("Claude2", "review_ready_dispatch"))
        self.assertNotIn("reviewed_sha", task)
        self.assertNotIn("merge_sha", task)
        self.assertNotIn("acceptance_evidence", task)

    def test_full_sealed_c073_each_ci_only_recovery_restores_original_reviewer(self) -> None:
        for ci in ("queued", "running", "success"):
            with self.subTest(ci=ci):
                state = self.state()
                before = copy.deepcopy(state["tasks"][0])
                # Include already-completed handoff routing and unrelated failure
                # evidence: recovery must neither clear nor fabricate them.
                state["handoffs"] = [{"task_id": before["id"], "from": "Claude", "to": "Claude2", "status": "done"}]
                state["blockers"] = [{"task_id": "OTHER", "status": "open"}]
                routing = copy.deepcopy((state["handoffs"], state["blockers"]))
                self.reconcile(state, ci)
                self.assert_review(state)
                task = state["tasks"][0]
                allowed = {"status", "ci_status", "ci_sha", "ci_run_url", "last_update", "next"}
                self.assertEqual({k: v for k, v in task.items() if k not in allowed},
                                 {k: v for k, v in before.items() if k not in allowed})
                self.assertEqual(task["ci_status"], ci)
                self.assertEqual(task["ci_sha"], before["candidate_sha"])
                self.assertEqual((state["handoffs"], state["blockers"]), routing)
                self.assertFalse(any(c.args[0]["type"] == "candidate_approved" for c in self.log.call_args_list))

    def handoff(self, state: dict) -> None:
        task = state["tasks"][0]
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude", "CANDIDATE_SHA": FROZEN_C073_TASK["candidate_sha"],
                                         "CANDIDATE_BRANCH": FROZEN_C073_TASK["candidate_branch"]}, clear=True), \
                mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda value: value):
            ai_status.command_handoff(state, [task["id"], "Claude2", "Original owner handoff"])

    def test_new_handoff_failure_then_ci_recovery_survives_receipt_pruning(self) -> None:
        for ci in ("queued", "running", "success"):
            state = self.state()
            self.handoff(state)
            task = state["tasks"][0]
            identity = {k: task[k] for k in ("owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation")}
            self.assertEqual(task["candidate_review_handoff"], identity)
            task["worker_outcomes"] = {}
            self.reconcile(state, "failure")
            self.assertEqual(task["status"], "in_progress")
            self.reconcile(state, ci)
            self.assert_review(state)
            self.assertEqual(task["candidate_review_handoff"], identity)

    def test_review_phase_ci_updates_still_dispatch_reviewer(self) -> None:
        for ci in ("queued", "running", "success"):
            state = self.state()
            state["tasks"][0]["status"] = "review"
            state["tasks"][0].pop("worker_outcomes")
            self.reconcile(state, ci)
            self.assert_review(state)

    def test_legacy_integrating_without_approval_regains_review(self) -> None:
        state = self.state()
        state["tasks"][0]["status"] = "integrating"
        self.reconcile(state, "success")
        self.assert_review(state)

    def test_stale_or_foreign_handoff_requires_owner_continuation(self) -> None:
        for change in ({"candidate_sha": "b" * 40}, {"candidate_generation": "old"},
                       {"agent": "Codex"}, {"role": "reviewer"}, {"command": "progress"}, {"outcome": "progress"}):
            for ci in ("queued", "running", "success"):
                with self.subTest(change=change, ci=ci):
                    state = self.state()
                    receipt = next(iter(state["tasks"][0]["worker_outcomes"].values()))
                    receipt.update(change)
                    self.reconcile(state, ci)
                    self.assertEqual(state["tasks"][0]["status"], "in_progress")
                    self.assertEqual(self.decision(state).target_agent, "Claude")

    def test_new_snapshot_identity_drift_never_falls_back_to_legacy_receipt(self) -> None:
        for key in ("owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation"):
            state = self.state()
            self.handoff(state)
            task = state["tasks"][0]
            task["status"] = "in_progress"
            task["candidate_review_handoff"][key] = "stale"
            self.reconcile(state, "success")
            self.assertEqual(task["status"], "in_progress", key)

    def test_explicit_owner_start_requires_rehandoff_even_with_old_receipt(self) -> None:
        state = self.state()
        task = state["tasks"][0]
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=True):
            ai_status.command_start(state, [task["id"], "Repair source"])
        self.reconcile(state, "success")
        self.assertEqual(task["status"], "in_progress")
        self.assertEqual(self.decision(state).target_agent, "Claude")
        self.handoff(state)
        self.reconcile(state, "success")
        self.assert_review(state)

    def test_real_reopen_and_changed_source_cannot_revive_review(self) -> None:
        for action in ("reopen", "changed_head", "owner_progress"):
            state = self.state()
            self.handoff(state)
            task = state["tasks"][0]
            if action == "reopen":
                with mock.patch.dict(os.environ, {"AI_NAME": "Claude2"}, clear=True):
                    ai_status.command_reopen(state, [task["id"], "Actual repair required"])
            elif action == "changed_head":
                self.reconcile(state, "success", CANDIDATE_HEAD_SHA="b" * 40)
            else:
                task["status"] = "integrating"
                with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=True):
                    ai_status.command_progress(state, [task["id"], "Owner repair"])
            self.assertNotIn("candidate_review_handoff", task)
            self.assertNotIn("candidate_sha", task)
            with mock.patch.dict(os.environ, {"AI_NAME": "Supervisor", "CANDIDATE_CI_STATUS": "success",
                                             "CANDIDATE_HEAD_SHA": FROZEN_C073_TASK["candidate_sha"]}, clear=True):
                ai_status.command_reconcile_candidate(state, [task["id"]])
            self.assertEqual(task["status"], "in_progress")
            self.assertEqual(self.decision(state).target_agent, "Claude")

    def test_reviewed_same_sha_ci_paths_remain_integrating(self) -> None:
        for status in ("in_progress", "integrating"):
            for ci in ("queued", "running", "success"):
                state = self.state()
                task = state["tasks"][0]
                task.update(status=status, reviewed_sha=task["candidate_sha"], review_file="original-review.md")
                self.reconcile(state, ci)
                self.assertEqual(task["status"], "integrating")
                self.assertEqual(task["reviewed_sha"], task["candidate_sha"])
                self.assertEqual(task["review_file"], "original-review.md")
                self.assertIsNone(self.decision(state))

    def test_mismatched_approval_is_never_treated_as_same_sha(self) -> None:
        state = self.state()
        task = state["tasks"][0]
        task["reviewed_sha"] = "b" * 40
        self.reconcile(state, "success")
        self.assertEqual(task["status"], "in_progress")
        self.assertEqual(task["reviewed_sha"], "b" * 40)

    def test_failure_closed_and_conflict_keep_owner_guard(self) -> None:
        for status in ("review", "integrating", "in_progress"):
            for ci in ("failure", "closed", "merge_conflict"):
                state = self.state()
                task = state["tasks"][0]
                task["status"] = status
                self.reconcile(state, ci)
                self.assertEqual(task["status"], "in_progress")
                self.assertEqual(task["ci_status"], ci)
                self.assertEqual(self.decision(state).target_agent, "Claude")

    def test_reviewed_failures_preserve_original_approval_and_failure_guards(self) -> None:
        for ci in ("failure", "closed", "merge_conflict"):
            state = self.state()
            task = state["tasks"][0]
            task.update(status="integrating", reviewed_sha=task["candidate_sha"])
            self.reconcile(state, ci)
            self.assertEqual(task["status"], "in_progress")
            self.assertEqual(task["reviewed_sha"], task["candidate_sha"])
            self.assertEqual(task["ci_status"], ci)

    def test_empty_observation_cannot_resurrect_failed_ci_review(self) -> None:
        state = self.state()
        self.reconcile(state, "")
        task = state["tasks"][0]
        self.assertEqual(task["status"], "in_progress")
        self.assertEqual(task["ci_status"], "failure")

    def test_reviewed_merge_still_rejects_pending_or_stale_ci(self) -> None:
        for ci, previous_sha in (("queued", FROZEN_C073_TASK["candidate_sha"]),
                                 ("running", FROZEN_C073_TASK["candidate_sha"]), ("", "b" * 40)):
            state = self.state()
            task = state["tasks"][0]
            task.update(status="integrating", reviewed_sha=task["candidate_sha"], ci_status="success", ci_sha=previous_sha)
            with self.assertRaisesRegex(SystemExit, "successful CI for the same candidate SHA"):
                self.reconcile(state, ci, MERGE_SHA="c" * 40)
            self.assertEqual(task["status"], "integrating")
            self.assertNotIn("merge_sha", task)

    def test_done_is_unchanged_and_blocked_is_not_resumed_by_positive_ci(self) -> None:
        for status in ("done", "blocked"):
            state = self.state()
            task = state["tasks"][0]
            task.update(status=status, waiting_for="Supervisor")
            before = copy.deepcopy(task)
            self.reconcile(state, "success", MERGE_SHA="c" * 40)
            self.assertEqual(task["status"], status)
            self.assertEqual(task["waiting_for"], "Supervisor")
            self.assertIsNone(self.decision(state))
            if status == "done":
                self.assertEqual(task, before)

    def test_closed_conflict_and_owner_repair_still_need_rehandoff_after_ci_or_merge(self) -> None:
        for invalidation in ("closed", "merge_conflict", "start"):
            for merge in ("", "c" * 40):
                state = self.state()
                task = state["tasks"][0]
                if invalidation == "start":
                    with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=True):
                        ai_status.command_start(state, [task["id"], "Owner repair"])
                else:
                    self.reconcile(state, invalidation)
                self.reconcile(state, "success", MERGE_SHA=merge)
                self.assertEqual(task["status"], "in_progress")
                self.assertEqual(self.decision(state).target_agent, "Claude")
                self.assertNotIn("reviewed_sha", task)
                self.assertNotIn("merge_sha", task)

    def test_branch_observation_cannot_overwrite_frozen_identity(self) -> None:
        state = self.state()
        with self.assertRaisesRegex(SystemExit, "frozen handoff branch"):
            self.reconcile(state, "success", CANDIDATE_BRANCH="foreign/branch")
        self.assertEqual(state["tasks"][0]["candidate_branch"], FROZEN_C073_TASK["candidate_branch"])

    def test_actual_transaction_recovery_retains_original_reviewer_candidate_fence(self) -> None:
        from control_plane.usecases.task_board_commands import TaskBoardCommandExecutor, TaskBoardCommandRuntime

        state = self.state()
        task = state["tasks"][0]
        with tempfile.TemporaryDirectory() as temp:
            executor = TaskBoardCommandExecutor(TaskBoardCommandRuntime(
                status_file=Path(temp) / "ai-status.json", load_state=lambda: state,
                save_state=lambda _: None, sync_all=lambda _: None, read_only_commands={},
                mutation_commands={"handoff": ai_status.command_handoff, "approve": ai_status.command_approve,
                                   "reconcile-candidate": ai_status.command_reconcile_candidate},
            ))
            owner_env = {"AI_NAME": "Claude", "ORCH_DISPATCH_AGENT": "Claude", "ORCH_DISPATCH_ROLE": "owner",
                         "ORCH_DISPATCH_TASK_ID": task["id"], "ORCH_RUN_ID": "new-owner-handoff",
                         "CANDIDATE_SHA": task["candidate_sha"], "CANDIDATE_BRANCH": task["candidate_branch"]}
            with mock.patch.dict(os.environ, owner_env, clear=True), \
                    mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda value: value):
                executor.execute("handoff", [task["id"], "Claude2", "Owner exact handoff"])
            generation = task["candidate_generation"]
            for ci in ("failure", "queued", "running", "success"):
                with mock.patch.dict(os.environ, {"AI_NAME": "Supervisor", "CANDIDATE_HEAD_SHA": task["candidate_sha"],
                                                 "CANDIDATE_CI_STATUS": ci}, clear=True):
                    executor.execute("reconcile-candidate", [task["id"]])
            self.assert_review(state)
            reviewer_env = {"AI_NAME": "Claude2", "ORCH_DISPATCH_AGENT": "Claude2", "ORCH_DISPATCH_ROLE": "reviewer",
                            "ORCH_DISPATCH_TASK_ID": task["id"], "ORCH_RUN_ID": "independent-review",
                            "ORCH_DISPATCH_CANDIDATE_SHA": task["candidate_sha"],
                            "ORCH_DISPATCH_CANDIDATE_GENERATION": generation, "REVIEWED_SHA": task["candidate_sha"]}
            for key in ("ORCH_DISPATCH_CANDIDATE_SHA", "ORCH_DISPATCH_CANDIDATE_GENERATION"):
                before = copy.deepcopy(state)
                with mock.patch.dict(os.environ, {**reviewer_env, key: "stale"}, clear=True):
                    with self.assertRaisesRegex(SystemExit, "Review candidate changed"):
                        executor.execute("approve", [task["id"], "Stale request rejected"])
                self.assertEqual(state, before)
            with mock.patch.dict(os.environ, owner_env, clear=True):
                with self.assertRaisesRegex(SystemExit, "Only the reviewer"):
                    executor.execute("approve", [task["id"], "Owner cannot approve"])
            with mock.patch.dict(os.environ, reviewer_env, clear=True), \
                    mock.patch.object(ai_status, "git_commit_exists", return_value=True):
                executor.execute("approve", [task["id"], "Original independent reviewer decision"])
            self.assertEqual(task["status"], "integrating")
            self.assertEqual(task["reviewed_sha"], task["candidate_sha"])
            self.assertEqual(task["candidate_generation"], generation)
            self.assertEqual(task["worker_outcomes"]["independent-review"]["command"], "approve")

    def test_unapproved_merge_never_completes_but_review_ci_merge_acceptance_still_works(self) -> None:
        state = self.state()
        task = state["tasks"][0]
        self.reconcile(state, "success", MERGE_SHA="c" * 40)
        self.assert_review(state)
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude2", "REVIEWED_SHA": task["candidate_sha"]}, clear=True), \
                mock.patch.object(ai_status, "git_commit_exists", return_value=True):
            ai_status.command_approve(state, [task["id"], "Actual independent review test control"])
        self.reconcile(state, "success", MERGE_SHA="c" * 40)
        self.assertEqual(task["status"], "acceptance")
        self.assertNotIn("acceptance_evidence", task)
        evidence = {key: "isolated-test-evidence" for key in task["required_acceptance"]}
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude", "ACCEPTANCE_EVIDENCE_JSON": json.dumps(evidence)}, clear=True), \
                mock.patch.object(ai_status, "merge_reachability", return_value="unknown"):
            ai_status.command_record_acceptance(state, [task["id"], "All isolated acceptance controls"])
        self.assertEqual(task["status"], "done")

    def test_handoff_and_approve_do_not_wait_for_full_ci(self) -> None:
        for ci_status in (None, "queued", "running"):
            with self.subTest(ci_status=ci_status):
                state = self.state()
                task = state["tasks"][0]
                task.pop("reviewed_sha", None)
                task.pop("ci_status", None)
                task.pop("ci_sha", None)
                task["status"] = "in_progress"
                with mock.patch.dict(os.environ, {
                    "AI_NAME": "Claude",
                    "CANDIDATE_SHA": task["candidate_sha"],
                    "CANDIDATE_BRANCH": task["candidate_branch"],
                }, clear=True), mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda v: v):
                    ai_status.command_handoff(state, [task["id"], "Claude2", "Fast check passed"])
                self.assertEqual(task["status"], "review")
                if ci_status is not None:
                    task["ci_status"] = ci_status
                    task["ci_sha"] = task["candidate_sha"]
                with mock.patch.dict(os.environ, {
                    "AI_NAME": "Claude2",
                    "REVIEWED_SHA": task["candidate_sha"],
                }, clear=True), mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda v: v):
                    ai_status.command_approve(state, [task["id"], "Approved without waiting for full CI"])
                self.assertEqual(task["status"], "integrating")
                self.assertEqual(task["reviewed_sha"], task["candidate_sha"])

    def test_new_handoff_or_head_drift_after_approval_invalidates_review_and_full_ci(self) -> None:
        state = self.state()
        task = state["tasks"][0]
        old_sha = task["candidate_sha"]
        new_sha = "d" * 40
        task.update(status="integrating", reviewed_sha=old_sha, ci_sha=old_sha, ci_status="success", ci_run_url="https://example.invalid/run/1")
        with mock.patch.dict(os.environ, {
            "AI_NAME": "Claude",
            "CANDIDATE_SHA": new_sha,
            "CANDIDATE_BRANCH": task["candidate_branch"],
        }, clear=True), mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda v: v):
            ai_status.command_handoff(state, [task["id"], "Claude2", "Updated after approval"])
        self.assertEqual(task["status"], "review")
        self.assertEqual(task["candidate_sha"], new_sha)
        for key in ("reviewed_sha", "ci_sha", "ci_status", "ci_run_url"):
            self.assertNotIn(key, task)
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude2", "REVIEWED_SHA": old_sha}, clear=True), \
                mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda v: v):
            with self.assertRaisesRegex(SystemExit, "REVIEWED_SHA"):
                ai_status.command_approve(state, [task["id"], "Stale approval"])

        # Head drift reported by GitHub also invalidates approval and old CI.
        drift_state = self.state()
        drift_task = drift_state["tasks"][0]
        drift_task.update(status="integrating", reviewed_sha=old_sha, ci_sha=old_sha, ci_status="success")
        self.reconcile(drift_state, "success", CANDIDATE_HEAD_SHA=new_sha)
        self.assertEqual(drift_task["status"], "in_progress")
        for key in ("reviewed_sha", "ci_sha", "ci_status", "candidate_sha"):
            self.assertNotIn(key, drift_task)


class StatusCliBoundaryTest(unittest.TestCase):
    def test_release_wrapper_does_not_delegate_to_status_root_code(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            status_root = Path(temp)
            status_root.joinpath("ai-status.json").write_text(
                '{"tasks": [], "blockers": [], "handoffs": []}', encoding="utf-8"
            )
            stale_script = (
                status_root
                / "tools"
                / "development-orchestrator"
                / "bin"
                / "ai_status.py"
            )
            stale_script.parent.mkdir(parents=True)
            stale_script.write_text("raise SystemExit(47)\n", encoding="utf-8")
            env = os.environ.copy()
            env.pop("ORCH_STATUS_ROOT", None)
            env["AI_STATUS_ROOT"] = str(status_root)

            result = subprocess.run(
                [
                    "bash",
                    str(
                        ROOT
                        / "tools"
                        / "development-orchestrator"
                        / "bin"
                        / "ai-status.sh"
                    ),
                    "list",
                ],
                cwd=status_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("(no matches)", result.stdout)

    def test_dashboard_projection_targets_status_root(self) -> None:
        self.assertEqual(
            ai_status.DASHBOARD_DIR,
            ai_status.ROOT / "tools" / "development-orchestrator" / "dashboard",
        )


class CandidateLifecycleTest(unittest.TestCase):
    def state(self, *, required_acceptance: list[str] | None = None, task_class: str | None = None) -> dict:
        task = {
            "id": "TASK-001",
            "owner": "Codex",
            "reviewer": "Claude",
            "status": "in_progress",
            "next": "Implementing",
        }
        if required_acceptance:
            task["required_acceptance"] = required_acceptance
        if task_class:
            task["task_class"] = task_class
        return {"tasks": [task], "blockers": [], "handoffs": []}

    def task(self, state: dict) -> dict:
        return state["tasks"][0]

    @mock.patch.object(ai_status, "append_log")
    @mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda value: value)
    def test_canonical_handoff_locks_sha_and_branch(self, _exists: mock.Mock, _log: mock.Mock) -> None:
        state = self.state()
        env = {
            "AI_NAME": "Codex",
            "CANDIDATE_SHA": "abc123",
            "CANDIDATE_BRANCH": "codex/task-001",
            "PR_URL": "https://github.com/example/repo/pull/42",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            ai_status.command_handoff(state, ["TASK-001", "Claude", "Ready for review"])

        task = self.task(state)
        self.assertEqual(task["status"], "review")
        self.assertEqual(task["candidate_sha"], "abc123")
        self.assertEqual(task["candidate_branch"], "codex/task-001")
        self.assertEqual(task["pr_url"], "https://github.com/example/repo/pull/42")
        self.assertEqual(state["handoffs"][0]["to"], "Claude")

    @mock.patch.object(ai_status, "append_log")
    def test_assign_refreshes_explicit_materialized_fields(self, _log: mock.Mock) -> None:
        state = self.state()
        state["agents"] = []
        task = self.task(state)
        task.update(
            {
                "depends_on": ["LEGACY-PREDEPLOY"],
                "artifacts": ["scripts/"],
                "acceptance": ["Legacy ancestry requirement"],
            }
        )
        env = {
            "AI_NAME": "Supervisor",
            "TASK_DEPENDS_ON": "UIX-001,DRV-001",
            "TASK_ARTIFACTS": "operations/verification/,tests/e2e/",
            "TASK_ACCEPTANCE": "Reviewed content is traceable through PR and CI",
        }

        with mock.patch.dict(os.environ, env, clear=True):
            ai_status.command_assign(state, ["TASK-001", "Codex", "Claude", "Refreshed task"])

        self.assertEqual(task["depends_on"], ["UIX-001", "DRV-001"])
        self.assertEqual(task["artifacts"], ["operations/verification/", "tests/e2e/"])
        self.assertEqual(task["acceptance"], ["Reviewed content is traceable through PR and CI"])
        self.assertEqual(task["status"], "in_progress")

    FULL_SHA = "e343eb5824f657352fd51c2b4983032141f0a8ce"

    @mock.patch.object(ai_status, "append_log")
    def test_handoff_expands_an_abbreviated_candidate_sha(self, _log: mock.Mock) -> None:
        """The 2026-09-16 defect, at the point the short SHA entered the board.

        `git rev-parse --verify` accepts abbreviations, so a 9-character SHA
        passed validation and was stored verbatim. GitHub reports the full 40
        characters and every gate downstream compares exactly, so the task's
        own pull request stopped matching its candidate: reconciliation and
        auto-merge both skipped it and it sat in `integrating` with a blank
        `ci_status` while its CI had already run.
        """
        state = self.state()
        env = {
            "AI_NAME": "Codex",
            "CANDIDATE_SHA": self.FULL_SHA[:9],
            "CANDIDATE_BRANCH": "codex/task-001",
        }
        with (
            mock.patch.object(ai_status, "resolve_full_commit_sha", return_value=self.FULL_SHA),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            ai_status.command_handoff(state, ["TASK-001", "Claude", "Ready for review"])

        self.assertEqual(self.task(state)["candidate_sha"], self.FULL_SHA)

    @mock.patch.object(ai_status, "append_log")
    def test_approve_accepts_an_abbreviation_of_the_same_commit(self, _log: mock.Mock) -> None:
        """A reviewer naming the candidate in short form is naming the same
        commit. What gets recorded stays byte-identical to candidate_sha,
        because the later gates compare the two with exact equality."""
        state = self.state()
        task = self.task(state)
        task.update({
            "status": "review",
            "candidate_sha": self.FULL_SHA,
            "candidate_branch": "codex/task-001",
        })
        env = {"AI_NAME": "Claude", "REVIEWED_SHA": self.FULL_SHA[:9]}
        with (
            mock.patch.object(ai_status, "resolve_full_commit_sha", return_value=self.FULL_SHA),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            ai_status.command_approve(state, ["TASK-001", "Looks right"])

        self.assertEqual(task["reviewed_sha"], self.FULL_SHA)

    @mock.patch.object(ai_status, "append_log")
    def test_approve_still_rejects_a_different_commit(self, _log: mock.Mock) -> None:
        state = self.state()
        task = self.task(state)
        task.update({
            "status": "review",
            "candidate_sha": self.FULL_SHA,
            "candidate_branch": "codex/task-001",
        })
        env = {"AI_NAME": "Claude", "REVIEWED_SHA": "0" * 40}
        with (
            mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda value: value),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            with self.assertRaisesRegex(SystemExit, "REVIEWED_SHA"):
                ai_status.command_approve(state, ["TASK-001", "Looks right"])

    def test_commit_sha_differs_refuses_to_decide_on_an_abbreviation(self) -> None:
        """A True here invalidates a completed review and clears its evidence.
        An abbreviation, or a commit this clone has not fetched, must never be
        what destroys an approval."""
        short = self.FULL_SHA[:9]
        with mock.patch.object(ai_status, "resolve_full_commit_sha", return_value=None):
            self.assertFalse(ai_status.commit_sha_differs(short, self.FULL_SHA))
            self.assertFalse(ai_status.commit_sha_differs(self.FULL_SHA, short))
            self.assertTrue(ai_status.commit_sha_differs(self.FULL_SHA, "b" * 40))
        self.assertFalse(ai_status.commit_sha_differs("", self.FULL_SHA))
        self.assertFalse(ai_status.commit_sha_differs(self.FULL_SHA, self.FULL_SHA))

    @mock.patch.object(ai_status, "append_log")
    def test_normalize_candidate_shas_expands_only_what_resolves(self, _log: mock.Mock) -> None:
        state = {
            "tasks": [
                {"id": "SHORT-1", "candidate_sha": self.FULL_SHA[:9], "reviewed_sha": self.FULL_SHA[:9]},
                {"id": "FULL-1", "candidate_sha": self.FULL_SHA},
                {"id": "NA-1", "candidate_sha": "not_applicable"},
                {"id": "GONE-1", "candidate_sha": "deadbee"},
            ],
            "blockers": [],
            "handoffs": [],
        }

        def resolve(value: str):
            return self.FULL_SHA if self.FULL_SHA.startswith(str(value)) else None

        with (
            mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=resolve),
            mock.patch.dict(os.environ, {"AI_NAME": "Supervisor"}, clear=True),
        ):
            ai_status.command_normalize_candidate_shas(state, [])

        by_id = {t["id"]: t for t in state["tasks"]}
        # The abbreviation expands, and two fields that were equal stay equal.
        self.assertEqual(by_id["SHORT-1"]["candidate_sha"], self.FULL_SHA)
        self.assertEqual(by_id["SHORT-1"]["reviewed_sha"], self.FULL_SHA)
        self.assertEqual(by_id["FULL-1"]["candidate_sha"], self.FULL_SHA)
        self.assertEqual(by_id["NA-1"]["candidate_sha"], "not_applicable")
        # Unresolvable in this clone: left exactly as found rather than guessed.
        self.assertEqual(by_id["GONE-1"]["candidate_sha"], "deadbee")

    @mock.patch.object(ai_status, "append_log")
    @mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda value: value)
    def test_handoff_rejects_canonical_work_without_candidate_evidence(self, _exists: mock.Mock, _log: mock.Mock) -> None:
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=True):
            with self.assertRaisesRegex(SystemExit, "CANDIDATE_SHA"):
                ai_status.command_handoff(self.state(), ["TASK-001", "Claude", "Ready"])

    @mock.patch.object(ai_status, "append_log")
    @mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda value: value)
    def test_reviewer_approval_requires_same_sha(self, _exists: mock.Mock, _log: mock.Mock) -> None:
        state = self.state()
        task = self.task(state)
        task.update({"status": "review", "candidate_sha": "abc123", "candidate_branch": "codex/task-001"})
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude", "REVIEWED_SHA": "different"}, clear=True):
            with self.assertRaisesRegex(SystemExit, "exactly match"):
                ai_status.command_approve(state, ["TASK-001", "No"])

        with mock.patch.dict(os.environ, {"AI_NAME": "Claude", "REVIEWED_SHA": "abc123"}, clear=True):
            ai_status.command_approve(state, ["TASK-001", "Approved"])
        self.assertEqual(task["status"], "integrating")
        self.assertEqual(task["reviewed_sha"], "abc123")

    @mock.patch.object(ai_status, "append_log")
    @mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda value: value)
    def test_merged_candidate_without_review_returns_to_existing_review_flow(self, _exists: mock.Mock, _log: mock.Mock) -> None:
        state = self.state()
        task = self.task(state)
        task.update(status="integrating", candidate_sha="abc123", candidate_branch="codex/task-001")
        observation = {"AI_NAME": "Supervisor", "CANDIDATE_HEAD_SHA": "abc123",
                       "CANDIDATE_CI_STATUS": "success", "MERGE_SHA": "merge456"}
        with mock.patch.dict(os.environ, observation, clear=True):
            ai_status.command_reconcile_candidate(state, ["TASK-001"])
        self.assertEqual(task["status"], "review")
        self.assertEqual(task["candidate_sha"], "abc123")
        self.assertNotIn("reviewed_sha", task)
        self.assertNotIn("merge_sha", task)
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude", "REVIEWED_SHA": "abc123"}, clear=True):
            ai_status.command_approve(state, ["TASK-001", "Independent review completed"])
        with mock.patch.dict(os.environ, observation, clear=True):
            ai_status.command_reconcile_candidate(state, ["TASK-001"])
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["reviewed_sha"], "abc123")
        self.assertEqual(task["merge_sha"], "merge456")

    @mock.patch.object(ai_status, "append_log")
    def test_changed_head_invalidates_review_and_ci_evidence(self, _log: mock.Mock) -> None:
        state = self.state()
        task = self.task(state)
        task.update(
            {
                "status": "integrating",
                "candidate_sha": "abc123",
                "candidate_branch": "codex/task-001",
                "reviewed_sha": "abc123",
                "ci_sha": "abc123",
                "ci_status": "success",
                "pr_url": "https://example.test/pr/1",
            }
        )
        with mock.patch.dict(os.environ, {"AI_NAME": "Supervisor", "CANDIDATE_HEAD_SHA": "def456"}, clear=True):
            ai_status.command_reconcile_candidate(state, ["TASK-001"])

        self.assertEqual(task["status"], "in_progress")
        self.assertNotIn("candidate_sha", task)
        self.assertNotIn("reviewed_sha", task)
        self.assertNotIn("ci_sha", task)

    @mock.patch.object(ai_status, "append_log")
    def test_merge_waits_for_required_acceptance_before_done(self, _log: mock.Mock) -> None:
        state = self.state(required_acceptance=["staging_signoff"])
        task = self.task(state)
        task.update(
            {
                "status": "integrating",
                "candidate_sha": "abc123",
                "candidate_branch": "codex/task-001",
                "reviewed_sha": "abc123",
            }
        )
        env = {
            "AI_NAME": "Supervisor",
            "CANDIDATE_HEAD_SHA": "abc123",
            "CANDIDATE_CI_STATUS": "success",
            "MERGE_SHA": "fedcba",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            ai_status.command_reconcile_candidate(state, ["TASK-001", "Merged"])
        self.assertEqual(task["status"], "acceptance")

        with mock.patch.dict(
            os.environ,
            {"AI_NAME": "Codex", "ACCEPTANCE_EVIDENCE_JSON": '{"staging_signoff":"run-42"}'},
            clear=True,
        ):
            ai_status.command_record_acceptance(state, ["TASK-001", "Staging accepted"])
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["acceptance_evidence"]["staging_signoff"], "run-42")

    def test_release_task_requires_same_sha_acceptance_contract(self) -> None:
        with self.assertRaisesRegex(SystemExit, "same-SHA acceptance evidence"):
            ai_status.validate_task_spec(
                {
                    "id": "REL-001",
                    "task_class": "release",
                    "required_acceptance": ["dev_deploy_run_url"],
                }
            )

    def test_acceptance_sha_must_match_merge_sha(self) -> None:
        task = self.task(self.state())
        task["merge_sha"] = "merge-123"
        with self.assertRaisesRegex(SystemExit, "exactly match merge SHA"):
            ai_status.validate_acceptance_evidence(task, {"dev_deploy_sha": "candidate-123"})
        ai_status.validate_acceptance_evidence(
            task,
            {"dev_deploy_sha": "merge-123", "operational_acceptance_sha": "merge-123"},
        )
        task["acceptance_evidence"] = {"dev_deploy_sha": "candidate-123"}
        with self.assertRaisesRegex(SystemExit, "exactly match merge SHA"):
            ai_status.validate_acceptance_evidence(
                task,
                {"operational_acceptance_sha": "merge-123"},
            )

    def test_documentation_task_cannot_bypass_candidate_lifecycle(self) -> None:
        with self.assertRaisesRegex(SystemExit, "cannot set mutates_canonical=false"):
            ai_status.validate_task_spec(
                {
                    "id": "DOC-001",
                    "task_class": "documentation",
                    "mutates_canonical": False,
                }
            )

    @mock.patch.object(ai_status, "append_log")
    def test_unblock_merge_resumes_parent_without_supervisor_handoff(self, _log: mock.Mock) -> None:
        state = self.state(task_class="unblock")
        helper = self.task(state)
        helper.update(
            {
                "helper_parent": "PARENT-001",
                "status": "integrating",
                "candidate_sha": "abc123",
                "candidate_branch": "codex/task-001",
                "reviewed_sha": "abc123",
            }
        )
        state["tasks"].append(
            {
                "id": "PARENT-001",
                "owner": "Gemini",
                "reviewer": "Claude",
                "status": "blocked",
                "waiting_for": "Codex",
                "next": "Waiting for repair",
            }
        )
        state["blockers"].append(
            {
                "task_id": "PARENT-001",
                "owner": "Gemini",
                "waiting_for": "Codex",
                "status": "open",
            }
        )
        env = {
            "AI_NAME": "Supervisor",
            "CANDIDATE_HEAD_SHA": "abc123",
            "CANDIDATE_CI_STATUS": "success",
            "MERGE_SHA": "fedcba",
        }

        with mock.patch.dict(os.environ, env, clear=True):
            ai_status.command_reconcile_candidate(state, ["TASK-001", "Repair merged"])
        ai_status.validate_state(state)

        parent = state["tasks"][1]
        self.assertEqual(helper["status"], "done")
        self.assertEqual(parent["status"], "todo")
        self.assertEqual(state["handoffs"][0]["from"], "Codex")
        self.assertEqual(state["handoffs"][0]["to"], "Gemini")

    @mock.patch.object(ai_status, "append_log")
    def test_late_unblock_merge_preserves_progressed_or_externally_gated_parent(self, _log: mock.Mock) -> None:
        parent_states = ["backlog", "todo", "in_progress", "review", "integrating", "acceptance", "done"]
        cases = [(value, False) for value in parent_states] + [("blocked", True)]
        for parent_status, external_gate in cases:
            with self.subTest(parent_status=parent_status, external_gate=external_gate):
                state = self.state(task_class="unblock")
                helper = self.task(state)
                helper.update(helper_parent="PARENT-001", status="integrating", candidate_sha="abc123",
                              candidate_branch="codex/task-001", reviewed_sha="abc123")
                parent = {"id": "PARENT-001", "owner": "Gemini", "reviewer": "Claude", "status": parent_status,
                          "external_gate": external_gate, "next": "Current parent disposition", "last_update": "2026-09-11T03:58:00Z",
                          "acceptance_evidence": {"operational": "existing independently reviewed evidence"}}
                state["tasks"].append(parent)
                before = copy.deepcopy(parent)
                env = {"AI_NAME": "Supervisor", "CANDIDATE_HEAD_SHA": "abc123", "CANDIDATE_CI_STATUS": "success", "MERGE_SHA": "fedcba"}
                with mock.patch.dict(os.environ, env, clear=True):
                    ai_status.command_reconcile_candidate(state, ["TASK-001", "Historical helper merged"])
                self.assertEqual(helper["status"], "done")
                self.assertEqual(parent, before)
                self.assertEqual(state["handoffs"], [])
                self.assertEqual(state["blockers"], [])

    @mock.patch.object(ai_status, "append_log")
    def test_supervisor_reassigns_through_candidate_writer(self, _log: mock.Mock) -> None:
        state = self.state()
        task = self.task(state)
        task.update(
            {
                "candidate_sha": "abc123",
                "candidate_branch": "codex/task-001",
                "reviewed_sha": "abc123",
            }
        )
        state["handoffs"] = [{"task_id": "TASK-001", "to": "Codex", "status": "pending"}]
        env = {
            "AI_NAME": "Supervisor",
            "TASK_EXPECTED_OWNER": "Codex",
            "TASK_EXPECTED_REVIEWER": "Claude",
            "TASK_REASSIGN_REOPEN": "1",
            "TASK_HANDOFF_FROM": "Codex",
            "TASK_HANDOFF_TO": "Gemini",
            "TASK_EVIDENCE_REF": "support/reassign/TASK-001.json",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            ai_status.command_reassign(
                state,
                ["TASK-001", "Gemini", "Claude", "Move to the healthy lane"],
            )

        self.assertEqual(task["owner"], "Gemini")
        self.assertEqual(task["status"], "todo")
        self.assertNotIn("candidate_sha", task)
        self.assertEqual(task["evidence_refs"], ["support/reassign/TASK-001.json"])
        self.assertEqual(state["handoffs"][0]["status"], "done")
        self.assertEqual(state["handoffs"][1]["to"], "Gemini")

        with mock.patch.dict(
            os.environ,
            {
                "AI_NAME": "Supervisor",
                "TASK_EXPECTED_OWNER": "Gemini",
                "TASK_EXPECTED_REVIEWER": "Claude",
            },
            clear=True,
        ):
            ai_status.command_reassign(
                state,
                ["TASK-001", "Gemini", "Claude2", "Switch reviewer after owner move"],
            )
        self.assertEqual(task["owner"], "Gemini")
        self.assertEqual(task["reviewer"], "Claude2")

    @mock.patch.object(ai_status, "append_log")
    def test_supervisor_can_reassign_backlog_owner_and_reviewer_together(self, _log: mock.Mock) -> None:
        state = self.state()
        task = self.task(state)
        task["status"] = "backlog"
        env = {"AI_NAME": "Supervisor", "TASK_EXPECTED_OWNER": "Codex", "TASK_EXPECTED_REVIEWER": "Claude"}
        with mock.patch.dict(os.environ, env, clear=True):
            ai_status.command_reassign(state, ["TASK-001", "Gemini", "Gemini2", "Claim from paused lanes"])
        self.assertEqual((task["owner"], task["reviewer"], task["status"]), ("Gemini", "Gemini2", "backlog"))
        self.assertNotIn("reviewed_sha", task)

    @mock.patch.object(ai_status, "append_log")
    def test_supervisor_resume_resolves_blocker_in_same_transaction(self, _log: mock.Mock) -> None:
        state = self.state()
        task = self.task(state)
        task.update({"status": "blocked", "waiting_for": "Claude"})
        state["blockers"] = [{"task_id": "TASK-001", "status": "open"}]
        with mock.patch.dict(os.environ, {"AI_NAME": "Supervisor"}, clear=True):
            ai_status.command_resume_blocked(state, ["TASK-001", "todo", "Unblock evidence is complete"])

        self.assertEqual(task["status"], "todo")
        self.assertNotIn("waiting_for", task)
        self.assertEqual(state["blockers"][0]["status"], "resolved")

    @mock.patch.object(ai_status, "append_log")
    def test_acceptance_progress_preserves_candidate_and_pending_gates(self, _log: mock.Mock) -> None:
        for status in ("acceptance", "done"):
            with self.subTest(status=status):
                state = self.state()
                task = self.task(state)
                task.update(status=status, candidate_sha="abc123", candidate_branch="codex/task-001",
                            reviewed_sha="abc123", ci_sha="abc123", ci_status="success",
                            ci_run_url="https://ci.example/1", pr_url="https://pr.example/1", merge_sha="def456",
                            required_acceptance=["live_probe", "another_gate"], acceptance_evidence={"another_gate": "verified"})
                if status == "done":
                    task["acceptance_evidence"]["live_probe"] = "verified"
                state["handoffs"] = [{"task_id": task["id"], "to": "Codex", "status": "pending"}]
                state["blockers"] = [{"task_id": task["id"], "status": "open", "message": "Live probe pending"}]
                before = copy.deepcopy(state)
                with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=True):
                    ai_status.command_progress(state, [task["id"], "Read-only verification in progress"])
                self.assertEqual(task["next"], "Read-only verification in progress")
                for key in before["tasks"][0]:
                    if key not in {"next", "last_update"}:
                        self.assertEqual(task[key], before["tasks"][0][key], key)
                self.assertEqual(state["handoffs"], before["handoffs"])
                self.assertEqual(state["blockers"], before["blockers"])

    @mock.patch.object(ai_status, "append_log")
    def test_start_cannot_reopen_acceptance_or_completed_tasks(self, log: mock.Mock) -> None:
        for status in ("acceptance", "done"):
            with self.subTest(status=status):
                state = self.state()
                task = self.task(state)
                task.update(status=status, candidate_sha="abc123", reviewed_sha="abc123", merge_sha="def456")
                before = copy.deepcopy(state)
                with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=True):
                    with self.assertRaisesRegex(SystemExit, "explicit reviewer reopen"):
                        ai_status.command_start(state, [task["id"], "Start stale owner dispatch"])
                self.assertEqual(state, before)
        log.assert_not_called()

    @mock.patch.object(ai_status, "append_log")
    def test_owner_cannot_reopen_acceptance_or_done_without_reviewer(self, log: mock.Mock) -> None:
        for status in ("acceptance", "done"):
            with self.subTest(status=status):
                state = self.state(required_acceptance=["live_probe"])
                task = self.task(state)
                task.update(status=status, candidate_sha="abc123", reviewed_sha="abc123",
                            ci_sha="abc123", ci_status="success", merge_sha="def456",
                            acceptance_evidence={"live_probe": "verified"}, waiting_for="Claude")
                state["blockers"] = [{"task_id": task["id"], "status": "open"}]
                state["handoffs"] = [{"task_id": task["id"], "status": "pending"}]
                before = copy.deepcopy(state)
                with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=True):
                    with self.assertRaisesRegex(SystemExit, "Only the reviewer"):
                        ai_status.command_reopen(state, [task["id"], "Restart implementation"])
                self.assertEqual(state, before)
        log.assert_not_called()

    @mock.patch.object(ai_status, "append_log")
    def test_reviewer_can_reopen_acceptance_and_done(self, log: mock.Mock) -> None:
        for status in ("acceptance", "done"):
            with self.subTest(status=status):
                state = self.state()
                task = self.task(state)
                task.update(
                    status=status,
                    candidate_sha="abc123",
                    reviewed_sha="abc123",
                    ci_sha="abc123",
                    ci_status="success",
                    merge_sha="def456",
                    acceptance_evidence={"live_probe": "verified"},
                )
                with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=True):
                    ai_status.command_reopen(state, [task["id"], "Code correction required"])
                self.assertEqual(task["status"], "in_progress")
                for key in (
                    "candidate_sha",
                    "reviewed_sha",
                    "ci_sha",
                    "ci_status",
                    "merge_sha",
                    "acceptance_evidence",
                ):
                    self.assertNotIn(key, task)
                self.assertEqual(state["handoffs"][-1]["to"], "Codex")
                self.assertEqual(state["handoffs"][-1]["status"], "pending")
                self.assertEqual(log.call_args.args[0]["type"], "reopen")

    @mock.patch.object(ai_status, "append_log")
    @mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda value: value)
    def test_reopen_clears_acceptance_evidence_and_new_candidate_waits_for_fresh_evidence(
        self, _exists: mock.Mock, _log: mock.Mock
    ) -> None:
        next_sha = "2" * 40
        for initial_status in ("acceptance", "done"):
            with self.subTest(initial_status=initial_status):
                state = self.state(required_acceptance=["staging_signoff"])
                task = self.task(state)
                task.update(
                    {
                        "status": initial_status,
                        "candidate_sha": "cand-111",
                        "candidate_branch": "codex/task-001",
                        "reviewed_sha": "cand-111",
                        "ci_sha": "cand-111",
                        "ci_status": "success",
                        "ci_run_url": "https://ci.example/1",
                        "pr_url": "https://github.com/example/repo/pull/1",
                        "merge_sha": "merge-111",
                        "acceptance_evidence": {"staging_signoff": "run-42"},
                    }
                )

                with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=True):
                    ai_status.command_reopen(state, [task["id"], "Code correction required"])
                self.assertEqual(task["status"], "in_progress")
                self.assertNotIn("acceptance_evidence", task)
                self.assertNotIn("candidate_sha", task)
                self.assertNotIn("merge_sha", task)

                with mock.patch.dict(
                    os.environ,
                    {
                        "AI_NAME": "Codex",
                        "CANDIDATE_SHA": next_sha,
                        "CANDIDATE_BRANCH": "codex/task-001",
                        "PR_URL": "https://github.com/example/repo/pull/2",
                    },
                    clear=True,
                ):
                    ai_status.command_handoff(state, [task["id"], "Claude", "New candidate"])
                self.assertEqual(task["status"], "review")
                self.assertEqual(task["candidate_sha"], next_sha)

                with mock.patch.dict(
                    os.environ,
                    {"AI_NAME": "Claude", "REVIEWED_SHA": next_sha},
                    clear=True,
                ):
                    ai_status.command_approve(state, [task["id"], "LGTM"])
                self.assertEqual(task["status"], "integrating")
                self.assertEqual(task["reviewed_sha"], next_sha)

                env_reconcile = {
                    "AI_NAME": "Supervisor",
                    "CANDIDATE_HEAD_SHA": next_sha,
                    "CANDIDATE_CI_STATUS": "success",
                    "MERGE_SHA": "merge-222",
                }
                with mock.patch.dict(os.environ, env_reconcile, clear=True):
                    ai_status.command_reconcile_candidate(state, [task["id"], "Merged new candidate"])

                self.assertEqual(task["status"], "acceptance")
                self.assertNotIn("acceptance_evidence", task)

                with mock.patch.dict(
                    os.environ,
                    {"AI_NAME": "Codex", "ACCEPTANCE_EVIDENCE_JSON": '{"staging_signoff":"run-43"}'},
                    clear=True,
                ):
                    ai_status.command_record_acceptance(state, [task["id"], "Fresh staging accepted"])
                self.assertEqual(task["status"], "done")
                self.assertEqual(task["acceptance_evidence"]["staging_signoff"], "run-43")

    @mock.patch.object(ai_status, "append_log")
    def test_owner_reopen_other_states_is_unchanged(self, _log: mock.Mock) -> None:
        for status in ("backlog", "todo", "in_progress", "review", "integrating", "blocked"):
            with self.subTest(status=status):
                state = self.state()
                task = self.task(state)
                task.update(status=status, candidate_sha="abc123", reviewed_sha="abc123")
                with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=True):
                    ai_status.command_reopen(state, [task["id"], "Revise implementation"])
                self.assertEqual(task["status"], "in_progress")
                self.assertNotIn("candidate_sha", task)
                self.assertNotIn("reviewed_sha", task)

    @mock.patch.object(ai_status, "append_log")
    def test_helper_backed_resume_rejects_new_blocker_without_mutation(self, _log: mock.Mock) -> None:
        state = self.state()
        parent = self.task(state)
        parent.update(status="blocked", waiting_for="Claude", next="Routing still missing")
        state["tasks"].append({
            "id": "HELPER-001", "task_class": "unblock", "status": "done",
            "helper_parent": parent["id"], "resolved_parent_status": "todo",
            "resolved_parent_at": "2026-09-09T01:00:00Z",
            "last_update": "2026-09-09T03:00:00Z",
        })
        state["blockers"] = [{"task_id": parent["id"], "status": "open", "created_at": "2026-09-09T02:00:00Z"}]
        with mock.patch.dict(os.environ, {"AI_NAME": "Supervisor", "TASK_RESUME_HELPER_ID": "HELPER-001"}, clear=True):
            with self.assertRaisesRegex(SystemExit, "open blocker newer"):
                ai_status.command_resume_blocked(state, [parent["id"], "todo", "Retry old helper"])
        self.assertEqual(parent["status"], "blocked")
        self.assertEqual(parent["next"], "Routing still missing")
        self.assertEqual(parent["waiting_for"], "Claude")
        self.assertEqual(state["blockers"][0]["status"], "open")
        _log.assert_not_called()

    @mock.patch.object(ai_status, "append_log")
    def test_legacy_helper_note_or_progress_cannot_renew_resolution(self, _log: mock.Mock) -> None:
        for command in (ai_status.command_note, ai_status.command_progress):
            for resolution in (None, "invalid"):
                with self.subTest(command=command.__name__, resolution=resolution):
                    state = self.state()
                    parent = self.task(state)
                    parent.update(status="blocked", waiting_for="Claude", next="New blocker")
                    helper = {
                        "id": "HELPER-001", "owner": "Codex", "task_class": "unblock",
                        "status": "done", "helper_parent": parent["id"],
                        "resolved_parent_status": "todo", "last_update": "2026-09-09T01:00:00Z",
                    }
                    if resolution is not None:
                        helper["resolved_parent_at"] = resolution
                    state["tasks"].append(helper)
                    state["blockers"] = [{"task_id": parent["id"], "status": "open", "created_at": "2026-09-09T02:00:00Z"}]
                    with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=True), mock.patch.object(
                        ai_status, "iso_now", return_value="2026-09-09T03:00:00Z"
                    ):
                        command(state, [helper["id"], "Administrative update"])
                    self.assertEqual(helper["status"], "done")
                    self.assertEqual(helper["last_update"], "2026-09-09T03:00:00Z")
                    before = copy.deepcopy(state)
                    with mock.patch.dict(os.environ, {"AI_NAME": "Supervisor", "TASK_RESUME_HELPER_ID": helper["id"]}, clear=True):
                        with self.assertRaisesRegex(SystemExit, "no verifiable parent resolution time"):
                            ai_status.command_resume_blocked(state, [parent["id"], "todo", "Retry legacy helper"])
                    self.assertEqual(state, before)

    @mock.patch.object(ai_status, "append_log")
    def test_helper_backed_resume_accepts_fresh_resolution(self, _log: mock.Mock) -> None:
        state = self.state()
        parent = self.task(state)
        parent["status"] = "blocked"
        state["tasks"].append({
            "id": "HELPER-001", "task_class": "unblock", "status": "done",
            "helper_parent": parent["id"], "resolved_parent_status": "todo",
            "resolved_parent_at": "2026-09-09T03:00:00Z",
            "last_update": "2026-09-09T03:00:00Z",
        })
        state["blockers"] = [{"task_id": parent["id"], "status": "open", "created_at": "2026-09-09T02:00:00Z"}]
        with mock.patch.dict(os.environ, {"AI_NAME": "Supervisor", "TASK_RESUME_HELPER_ID": "HELPER-001"}, clear=True):
            ai_status.command_resume_blocked(state, [parent["id"], "todo", "Repair verified"])
        self.assertEqual(parent["status"], "todo")
        self.assertEqual(state["blockers"][0]["status"], "resolved")

    @mock.patch.object(ai_status, "append_log")
    def test_helper_backed_resume_requires_matching_completed_resolved_helper(self, _log: mock.Mock) -> None:
        for overrides in ({"status": "review"}, {"helper_parent": "OTHER-001"}, {"resolved_parent_status": "blocked"}):
            with self.subTest(overrides=overrides):
                state = self.state()
                parent = self.task(state)
                parent["status"] = "blocked"
                helper = {"id": "HELPER-001", "task_class": "unblock", "status": "done", "helper_parent": parent["id"], "last_update": "2026-09-09T03:00:00Z"}
                helper.update(overrides)
                state["tasks"].append(helper)
                with mock.patch.dict(os.environ, {"AI_NAME": "Supervisor", "TASK_RESUME_HELPER_ID": helper["id"]}, clear=True):
                    with self.assertRaisesRegex(SystemExit, "Cannot resume"):
                        ai_status.command_resume_blocked(state, [parent["id"], "todo", "Retry"])
                self.assertEqual(parent["status"], "blocked")
        _log.assert_not_called()

    @mock.patch.object(ai_status, "append_log")
    def test_merge_preserves_recorded_blocked_parent_disposition(self, _log: mock.Mock) -> None:
        state = self.state(task_class="unblock")
        helper = self.task(state)
        helper.update(helper_parent="PARENT-001", resolved_parent_status="blocked",
                      resolved_parent_next="Implement scoped routing first", resolved_parent_waiting_for="Claude")
        parent = {"id": "PARENT-001", "owner": "Gemini", "reviewer": "Claude", "status": "blocked"}
        state["tasks"].append(parent)
        with mock.patch.dict(os.environ, {"AI_NAME": "Supervisor"}, clear=True):
            ai_status.transition_after_merge(state, helper, message="Planning merged", timestamp="2026-09-09T03:00:00Z")
        self.assertEqual(helper["status"], "done")
        self.assertEqual(helper["resolved_parent_at"], "2026-09-09T03:00:00Z")
        self.assertEqual(parent["status"], "blocked")
        self.assertEqual(parent["next"], "Implement scoped routing first")
        self.assertEqual(parent["waiting_for"], "Claude")
        self.assertFalse(any(h.get("status") == "pending" for h in state["handoffs"]))

    @mock.patch.object(ai_status, "archive_task_bodies", return_value={"B"})
    @mock.patch.object(ai_status, "_retention_keeps", return_value={"handoffs": 1, "tasks": 1, "blockers": 1})
    def test_canonical_writer_prunes_closed_history(
        self, _keeps: mock.Mock, archive: mock.Mock
    ) -> None:
        state = {
            "handoffs": [
                {"task_id": "A", "status": "pending"},
                {"task_id": "B", "status": "done"},
                {"task_id": "C", "status": "done"},
            ],
            "tasks": [
                {"id": "A", "status": "todo"},
                {"id": "B", "status": "done"},
                {"id": "C", "status": "done"},
            ],
            "blockers": [
                {"task_id": "A", "status": "open"},
                {"task_id": "B", "status": "resolved"},
                {"task_id": "C", "status": "resolved"},
            ],
        }

        ai_status.prune_state_for_size(state)

        self.assertEqual([item["task_id"] for item in state["handoffs"]], ["A", "C"])
        self.assertEqual([item["id"] for item in state["tasks"]], ["A", "C"])
        self.assertEqual(state["archived_task_ids"], ["B"])
        archive.assert_called_once()
        self.assertEqual([item["task_id"] for item in state["blockers"]], ["A", "C"])

    @mock.patch.object(ai_status, "append_log")
    def test_migration_reopens_unbound_legacy_approval(self, _log: mock.Mock) -> None:
        state = self.state()
        task = self.task(state)
        task.update(
            {
                "status": "review_approved",
                "required_integration_status": "dev_deployed",
                "dev_deploy_run_url": "https://example.test/deploy/42",
                "dev_deploy_sha": "abc123",
                "dev_deploy_source_ref": "origin/dev",
            }
        )
        ai_status.command_migrate_candidate_lifecycle(state, [])
        self.assertEqual(task["status"], "in_progress")
        self.assertEqual(task["required_acceptance"], ["dev_deployed"])
        self.assertNotIn("required_integration_status", task)
        migrated_at = task["candidate_lifecycle_migrated_at"]
        ai_status.command_migrate_candidate_lifecycle(state, [])
        self.assertEqual(task["candidate_lifecycle_migrated_at"], migrated_at)


def reviewed_failure_board(number=581):
    """#581 保留送審，#584 在失敗後 start。只保留原生交易的結構化證據。"""
    task_id, owner, reviewer, sha, generation, run = {
        581: ("FV1-UI-WORKSPACE-UNBLOCK-MANUAL-UNBLOCK", "Antigravity", "Claude",
              "af9fc0b8217cfcff7918805a85ace78af7ccd87f", "2a1ed26b9d194222babfad20e3e9cae3", 52130545908),
        584: ("FV1-RAG-ANSWER-QUALITY-UNBLOCK-MANUAL-UNBLOCK", "Codex2", "Antigravity2",
              "ec3c5d25429099876285065b9c697fdd141c3619", "b2ccdbdcbc9742c1bf392c17548bf5da", 52146103492),
    }[number]
    identity = dict(owner=owner, reviewer=reviewer, candidate_sha=sha, candidate_generation=generation,
                    candidate_branch=f"{owner.lower()}/{task_id.lower()}")
    repo = "https://github.com/ajoe734/travel-ai-platform"
    receipts = {}
    for minute, (cmd, outcome, role) in enumerate((
        ("handoff", "advanced", "owner"), ("approve", "advanced", "reviewer"), ("blocker", "blocked", "owner")
    )):
        receipts[cmd] = dict(command=cmd, role=role, agent=identity[role], outcome=outcome,
                             candidate_sha=sha, candidate_generation=generation,
                             at=f"2026-12-27T17:0{minute}:00Z", summary="Codex2" if cmd == "blocker" else cmd)
    task = dict(identity, id=task_id, title="Unblock", task_class="unblock", phase="test",
                mutates_canonical=True, candidate_lifecycle_version=1, status="blocked", waiting_for="Codex2",
                depends_on=[], artifacts=[], acceptance=[], next="待處理", last_update=receipts["blocker"]["at"],
                reviewed_sha=sha, ci_sha=sha, ci_status="failure", pr_url=f"{repo}/pull/{number}",
                ci_run_url=f"{repo}/actions/runs/{run}" + ("/job/161245988984" if number == 584 else ""),
                candidate_review_handoff=identity if number == 581 else None, worker_outcomes=receipts)
    blocker = dict(task_id=task_id, owner=owner, waiting_for="Codex2", status="open",
                   message=task["next"], created_at=task["last_update"])
    return dict(ai_status.default_state(), tasks=[task], blockers=[blocker], handoffs=[], agents=[])


class ReviewedFailureResumeTests(unittest.TestCase):
    def setUp(self):
        import common
        import github_bus
        from test_github_bus import FullCiGateAndTriggerTests

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "ai-status.json"
        self.log = self.root / "ai-activity-log.jsonl"
        self.enterContext(mock.patch.dict(os.environ, {"AI_NAME": "Supervisor", "ORCH_STATUS_ROOT": str(self.root),
                                                      "AI_STATUS_ROOT": str(self.root)}, clear=True))
        for key, value in dict(ROOT=self.root, STATUS_FILE=self.path, LOG_FILE=self.log,
                               CURRENT_WORK_FILE=self.root / "current-work.md", DASHBOARD_DIR=self.root / "dashboard",
                               TASK_ARCHIVE_FILE=self.root / "archive.jsonl").items():
            self.enterContext(mock.patch.object(ai_status, key, value))
        self.fixture = FullCiGateAndTriggerTests()
        self.config = self.fixture._config(status_file=self.path, activity_log_path=self.log)
        self.config["paths"].update(state_file=str(self.root / "state.json"), event_queue=str(self.root / "queue.jsonl"),
                                    approval_queue=str(self.root / "approval.json"))
        (self.root / "state.json").write_text('{"workers": {}}')
        self.enterContext(mock.patch.object(common, "load_config", return_value=self.config))
        self.reads = self.enterContext(mock.patch.object(github_bus, "gh_json", side_effect=self.github))
        self.seed()

    def seed(self, number=581):
        self.board = reviewed_failure_board(number)
        self.task = self.board["tasks"][0]
        self.fixture.SHA = self.task["candidate_sha"]
        self.fixture.BRANCH = self.task["candidate_branch"]
        self.fixture.PR_NUMBER = number
        self.pr = self.fixture._full_obs(rv_run_updates={"conclusion": "failure"},
                                        job_overrides={"validate": {"conclusion": "FAILURE"}})
        self.runs = self.pr.pop("workflowRuns")
        run_id = int(self.task["ci_run_url"].split("/runs/")[1].split("/")[0])
        self.runs[0]["id"] = run_id
        self.runs[0]["html_url"] = self.task["ci_run_url"].split("/job/")[0]
        for index, job in enumerate(self.pr["statusCheckRollup"]):
            job["detailsUrl"] = self.runs[0]["html_url"] + f"/job/{161245988984 + index}"
        self.path.write_text(json.dumps(self.board))

    def github(self, argv):
        return copy.deepcopy(self.pr if argv[0] == "pr" else [{"workflow_runs": self.runs}])

    def resume(self, edit=None):
        # 與管理器相同的 Supervisor transaction，在原生鎖內呼叫既有 handler。
        runtime = ai_status._command_runtime()
        def apply(state, _args):
            if edit:
                edit(state)
            ai_status.command_resume_blocked(state, [self.task["id"], "in_progress", "原分支續修"])
        runtime.mutation_commands["supervisor-plan"] = apply
        ai_status.TaskBoardCommandExecutor(runtime).execute("supervisor-plan", [])

    def test_reviewed_failure_resumes_only_for_original_owner_and_keeps_history(self):
        for number in (581, 584):
            with self.subTest(pr=number):
                self.seed(number)
                self.resume()
                result = json.loads(self.path.read_text())
                task = result["tasks"][0]
                self.assertEqual(task["status"], "in_progress")
                self.assertEqual(task.get("execution_branch"), self.task["candidate_branch"])
                for key in ("owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation",
                            "reviewed_sha", "ci_status", "ci_run_url", "ci_sha", "pr_url", "worker_outcomes"):
                    self.assertEqual(task[key], self.task[key])
                self.assertEqual(result["blockers"][0]["status"], "resolved")
                self.assertNotIn("waiting_for", task)
                self.assertFalse(result["handoffs"])
                before = self.path.read_bytes(), self.log.read_bytes()
                with self.assertRaises(SystemExit):
                    self.resume()
                self.assertEqual((self.path.read_bytes(), self.log.read_bytes()), before)

    def test_missing_proof_cannot_be_replaced_by_reviewed_sha_or_prose(self):
        self.seed(584)
        self.task["worker_outcomes"].pop("handoff")
        self.path.write_text(json.dumps(self.board))
        before = self.path.read_bytes()
        with self.assertRaises(SystemExit):
            self.resume()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.log.exists())

    def assert_refused(self, operation):
        def snapshot():
            return tuple(f.read_bytes() if f.exists() else None for f in (
                self.path, self.log, self.root / "current-work.md"))

        before = snapshot()
        with self.assertRaises(SystemExit):
            operation()
        self.assertEqual(snapshot(), before)

    def test_stale_or_held_management_transaction_is_read_only(self):
        for number in (581, 584):
            for field, value in (("owner", "Claude2"), ("reviewer", "Codex"),
                                 ("candidate_generation", "replaced"), ("candidate_branch", "other"),
                                 ("candidate_sha", "e"*40), ("reviewed_sha", None), ("ci_sha", "e"*40),
                                 ("ci_status", "queued"), ("pr_url", self.task["pr_url"] + "7"),
                                 ("eligible_agents", {"owner": [], "reviewer": ["Codex"]}),
                                 ("operator_pause", True), ("external_gate", True), ("depends_on", ["OPEN"])):
                with self.subTest(pr=number, field=field):
                    self.seed(number)
                    self.task[field] = value
                    self.path.write_text(json.dumps(self.board))
                    self.assert_refused(self.resume)
        for mode in ("no_approve", "second_blocker", "pending_handoff", "wrong_wait", "orphan_blocker",
                     "stale_run", "latest_pending", "merged", "wrong_head"):
            with self.subTest(mode=mode):
                self.seed()
                if mode == "no_approve":
                    self.task["worker_outcomes"].pop("approve")
                elif mode == "second_blocker":
                    self.board["blockers"].append(dict(self.board["blockers"][0], message="外部驗收"))
                elif mode == "pending_handoff":
                    self.board["handoffs"].append(dict(task_id=self.task["id"], status="pending"))
                elif mode == "wrong_wait":
                    self.board["blockers"][0]["waiting_for"] = "Host"
                elif mode == "orphan_blocker":
                    self.board["blockers"][0]["created_at"] = "2026-12-28T11:00:00Z"
                elif mode == "stale_run":
                    self.task["ci_run_url"] += "7"
                elif mode == "latest_pending":
                    self.runs[0]["status"] = "in_progress"
                elif mode == "merged":
                    self.pr.update(state="MERGED", mergeCommit={"oid": "a"*40})
                elif mode == "wrong_head":
                    self.pr.update(headRefOid="c"*40)
                self.path.write_text(json.dumps(self.board))
                self.assert_refused(self.resume)
        self.seed()
        self.assert_refused(lambda: self.resume(lambda s: s["blockers"][0].update(message="管理交易內已換阻塞")))

    def seed_successor(self, *commits, **run_updates):
        """#647 的情境。候選完整 CI 失敗，負責人已推送續修提交後才登錄阻塞。"""
        self.seed()
        run_id = int(self.task["ci_run_url"].rsplit("/", 1)[1])
        self.world = self.fixture._successor_world(
            *(commits or [self.fixture._commit("b" * 40, self.task["candidate_sha"], task=self.task["id"])]), **run_updates)
        run = self.world["runs"][self.task["candidate_sha"]][0]
        run.update(id=run_id, html_url=self.task["ci_run_url"])
        for job in self.world["jobs"][101][0]["jobs"]:
            job.update(run_id=run_id, html_url=job["html_url"].replace("/101/", f"/{run_id}/"))
        self.world["jobs"] = {run_id: self.world["jobs"][101]}
        self.reads.side_effect = lambda args: self.fixture._successor_reply(self.world, args)

    def test_owner_push_after_reviewed_failure_resumes_on_the_original_branch(self):
        self.seed_successor()
        self.resume()
        result = json.loads(self.path.read_text())
        task = result["tasks"][0]
        self.assertEqual((task["status"], task["execution_branch"]), ("in_progress", self.task["candidate_branch"]))
        for key in ("owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation", "reviewed_sha",
                    "ci_status", "ci_run_url", "ci_sha", "pr_url", "worker_outcomes"):
            self.assertEqual(task[key], self.task[key])
        self.assertEqual(task["candidate_ci_repair"]["failed_job"], self.task["ci_run_url"] + "/job/1010")
        self.assertEqual(result["blockers"], [{**self.board["blockers"][0], "status": "resolved",
                                               "resolved_at": result["blockers"][0]["resolved_at"]}])
        self.assertFalse(result["handoffs"])
        # 後繼提交沒有取得核准。原候選不能重送，新版要沿原 PR 與分支重新交審。
        executor = ai_status.TaskBoardCommandExecutor(ai_status._command_runtime())
        for sha, accepted in ((self.task["candidate_sha"], False), ("b" * 40, True)):
            with (mock.patch.dict(os.environ, AI_NAME=self.task["owner"], CANDIDATE_SHA=sha,
                                  CANDIDATE_BRANCH=self.task["candidate_branch"], PR_URL=self.task["pr_url"]),
                  mock.patch.object(ai_status, "resolve_full_commit_sha", return_value=sha)):
                handoff = lambda: executor.execute("handoff", [self.task["id"], self.task["reviewer"], "新版交審"])
                handoff() if accepted else self.assert_refused(handoff)
        task = json.loads(self.path.read_text())["tasks"][0]
        self.assertEqual((task["status"], task["candidate_sha"]), ("review", "b" * 40))
        for key in ("reviewed_sha", "ci_sha", "ci_status", "ci_run_url", "candidate_ci_repair"):
            self.assertFalse(task.get(key), key)

    def test_owner_push_without_proof_leaves_board_and_log_unchanged(self):
        commit, sha = self.fixture._commit, self.task["candidate_sha"]
        own, other = dict(task=self.task["id"]), dict(task="OTHER-CARD")
        cases = {
            "foreign_head": ([commit("b" * 40, sha, **other)], {}),
            "foreign_middle": ([commit("b" * 40, sha, **other), commit("c" * 40, "b" * 40, **own)], {}),
            "no_task_id": ([commit("b" * 40, sha, task=None)], {}),
            "cancelled": ([], dict(conclusion="cancelled")),
            "timed_out": ([], dict(conclusion="timed_out")),
            "running": ([], dict(status="in_progress", conclusion=None)),
            "job_cancelled": ([], dict(job_updates=dict(conclusion="cancelled"))),
            "diverged": ([], {}), "behind": ([], {}), "truncated": ([], {}), "job_page_missing": ([], {}),
        }
        for mode, (commits, updates) in cases.items():
            with self.subTest(mode=mode):
                self.seed_successor(*commits, **updates)
                compare = self.world["compare"][0]
                if mode == "diverged":
                    compare.update(status="diverged", behind_by=1)
                elif mode == "behind":
                    compare.update(status="behind", behind_by=1, total_commits=0, commits=[])
                elif mode == "truncated":
                    compare.update(total_commits=251)
                elif mode == "job_page_missing":
                    next(iter(self.world["jobs"].values()))[0].update(total_count=9)
                self.assert_refused(self.resume)
                self.assertTrue(self.reads.called)
        self.assertFalse(self.log.exists())

    def test_runtime_lease_pause_queue_and_new_lease_during_ci_check(self):
        runtime = self.root / "state.json"
        task_id = self.task["id"]
        lease = dict(workers={"other": dict(task_id=task_id, status="running")})
        for held in (lease, dict(workers={}, dispatch_pauses=[dict(task_id=task_id)])):
            runtime.write_text(json.dumps(held))
            self.assert_refused(self.resume)
        runtime.write_text('{"workers": {}}')
        queue = self.root / "queue.jsonl"
        queue.write_text(json.dumps(dict(event_id="pending", task_id=task_id, target_agent="codex")))
        self.assert_refused(self.resume)
        queue.unlink()
        self.reads.assert_not_called()

        def acquire_lease(args):
            runtime.write_text(json.dumps(lease))
            return self.github(args)

        self.reads.side_effect = acquire_lease
        self.assert_refused(self.resume)
        self.assertTrue(self.reads.called)

    def test_cli_worker_and_helper_cannot_substitute_for_management(self):
        run = ai_status.TaskBoardCommandExecutor(ai_status._command_runtime()).execute
        key = self.task["id"]
        self.assert_refused(lambda: run("resume-blocked", [key, "in_progress", "跳過管理"]))
        self.assert_refused(lambda: ai_status.command_resume_blocked(self.board, [key, "in_progress", "直接呼叫"]))
        with mock.patch.dict(os.environ, TASK_RESUME_HELPER_ID="helper"):
            self.assert_refused(self.resume)
        with mock.patch.dict(os.environ, AI_NAME=self.task["owner"]):
            for command in ("start", "reopen", "handoff"):
                self.assert_refused(lambda: run(command, [key, self.task["reviewer"], "跳過阻塞"]))
        self.reads.assert_not_called()

    def test_managed_merged_observation_enters_acceptance_without_engineering_repair(self):
        key = self.task["id"]
        self.task["required_acceptance"] = ["runtime"]
        self.path.write_text(json.dumps(self.board))
        runtime = ai_status._command_runtime()

        def apply(state, _args):
            ai_status.command_resume_blocked(state, [key, "in_progress", "已查證合併"])
            ai_status.command_reconcile_candidate(state, [key, "保留驗收"])

        runtime.mutation_commands["supervisor-plan"] = apply
        with mock.patch.dict(os.environ, MERGE_SHA="d"*40, CANDIDATE_HEAD_SHA=self.task["candidate_sha"],
                             OBSERVED_CANDIDATE_GENERATION=self.task["candidate_generation"],
                             CANDIDATE_BRANCH=self.task["candidate_branch"], CANDIDATE_CI_STATUS="success",
                             PR_URL=self.task["pr_url"], CI_RUN_URL=self.task["ci_run_url"]):
            ai_status.TaskBoardCommandExecutor(runtime).execute("supervisor-plan", [])
        current = json.loads(self.path.read_text())["tasks"][0]
        self.assertEqual((current["status"], current["merge_sha"]), ("acceptance", "d"*40))
        self.assertNotIn("candidate_ci_repair", current)
        self.assertNotIn("acceptance_evidence", current)
        self.reads.assert_not_called()

    def test_new_head_requires_new_review_and_ci_without_replaying_old_observation(self):
        self.resume()
        run = ai_status.TaskBoardCommandExecutor(ai_status._command_runtime()).execute
        task = self.task
        key, old, new = task["id"], task["candidate_sha"], "b"*40
        with mock.patch.dict(os.environ, OBSERVED_CANDIDATE_GENERATION=task["candidate_generation"],
                             CANDIDATE_HEAD_SHA=old, CANDIDATE_CI_STATUS="success"):
            self.assert_refused(lambda: run("reconcile-candidate", [key]))
            with mock.patch.dict(os.environ, AI_NAME=task["owner"], CANDIDATE_SHA=new,
                                 CANDIDATE_BRANCH=task["candidate_branch"], PR_URL=task["pr_url"]), \
                    mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda sha: sha):
                run("start", [key, "續修"])
                for edit in ({"CANDIDATE_SHA": old}, {"CANDIDATE_BRANCH": "other"}, {"PR_URL": task["pr_url"] + "0"}):
                    with mock.patch.dict(os.environ, edit):
                        self.assert_refused(lambda: run("handoff", [key, task["reviewer"], "不符原退修"]))
                run("handoff", [key, task["reviewer"], "新版重新獨審"])
            self.assert_refused(lambda: run("reconcile-candidate", [key]))
        current = json.loads(self.path.read_text())["tasks"][0]
        self.assertEqual((current["status"], current["candidate_sha"]), ("review", new))
        self.assertNotEqual(current["candidate_generation"], task["candidate_generation"])
        self.assertEqual(current["worker_outcomes"], task["worker_outcomes"])
        for field in ("reviewed_sha", "ci_sha", "ci_status", "ci_run_url", "merge_sha", "candidate_ci_repair"):
            self.assertNotIn(field, current)
        with mock.patch.object(ai_status, "git_commit_exists", return_value=True), \
                mock.patch.object(ai_status, "resolve_full_commit_sha", side_effect=lambda sha: sha), \
                mock.patch.dict(os.environ, AI_NAME=task["reviewer"], REVIEWED_SHA=old):
            self.assert_refused(lambda: run("approve", [key, "舊版核准"]))
            with mock.patch.dict(os.environ, REVIEWED_SHA=new):
                run("approve", [key, "獨審新版"])
        with mock.patch.dict(os.environ, CANDIDATE_HEAD_SHA=new, MERGE_SHA="e"*40):
            self.assert_refused(lambda: run("reconcile-candidate", [key]))
        self.assertEqual(json.loads(self.path.read_text())["tasks"][0]["status"], "integrating")


class CandidateCiResumeTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        from control_plane.domain.chair_policy import open_blocker_fingerprint

        self.fingerprint_of = open_blocker_fingerprint
        self.tmp = tempfile.TemporaryDirectory(prefix="chair-ci-board-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.task = {
            "id": "CI-RECOVERY-EXAMPLE", "title": "Existing candidate", "phase": "test",
            "summary_zh": "CI recovery", "owner": "Pi", "reviewer": "Codex",
            "status": "blocked", "waiting_for": "Gemini", "depends_on": [],
            "artifacts": [], "acceptance": [], "next": "CI transport failed; root cause unknown",
            "candidate_sha": "a" * 40, "candidate_generation": "generation-one",
            "candidate_branch": "pi/existing-candidate", "pr_url": "https://github.com/acme/fleet/pull/31",
            "ci_sha": "a" * 40, "ci_status": "failure", "last_update": "2026-10-27T00:00:00Z",
        }
        self.task["candidate_review_handoff"] = {k: self.task[k] for k in (
            "owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation"
        )}
        self.state = ai_status.default_state()
        self.state.update({"tasks": [self.task], "agents": [], "handoffs": [], "blockers": [{
            "task_id": self.task["id"], "owner": "Pi", "waiting_for": "Gemini",
            "message": "Original failure", "status": "open", "created_at": "2026-10-27T00:00:00Z",
        }]})
        self.path = self.root / "ai-status.json"
        self.log = self.root / "ai-activity-log.jsonl"
        self.path.write_text(json.dumps(self.state))
        for key, value in {
            "ROOT": self.root, "STATUS_FILE": self.path, "LOG_FILE": self.log,
            "TASK_ARCHIVE_FILE": self.root / "ai-task-archive.jsonl",
            "CURRENT_WORK_FILE": self.root / "current-work.md", "DASHBOARD_DIR": self.root / "dashboard",
        }.items():
            mock.patch.object(ai_status, key, value).start()
        self.addCleanup(mock.patch.stopall)
        self.env = {
            "ORCH_STATUS_ROOT": str(self.root), "AI_STATUS_ROOT": str(self.root), "AI_NAME": "Supervisor",
            "TASK_RESUME_BASIS": "candidate_ci_recovered",
            "TASK_RESUME_CANDIDATE_IDENTITY_JSON": json.dumps({k: self.task[k] for k in (
                "owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation", "pr_url"
            )}),
            "TASK_RESUME_BLOCKER_FINGERPRINT": open_blocker_fingerprint(self.state["blockers"], self.task["id"])[0],
            "TASK_RESUME_CHAIR_PR_URL": self.task["pr_url"],
            "TASK_RESUME_DEPENDS_ON_JSON": "[]", "TASK_RESUME_DEPENDENCY_DONE_STATUSES": '["done"]',
            "CANDIDATE_HEAD_SHA": self.task["candidate_sha"], "CANDIDATE_BRANCH": self.task["candidate_branch"],
            "PR_URL": self.task["pr_url"], "CANDIDATE_CI_STATUS": "success",
        }

    def execute(self, command: str, *args: str, env: dict | None = None) -> None:
        with mock.patch.dict(os.environ, self.env if env is None else env, clear=True):
            ai_status.execute_command(command, [self.task["id"], *args])

    def test_real_transaction_restores_review_without_changing_original_handoff(self) -> None:
        before = copy.deepcopy(self.task)
        self.execute("resume-blocked", "in_progress", "Actual Chair confirmed recovered CI")
        state = json.loads(self.path.read_text()); task = state["tasks"][0]
        self.assertEqual((task["status"], task["ci_status"], task["ci_sha"]), ("review", "success", before["candidate_sha"]))
        for key in ("owner", "reviewer", "candidate_sha", "candidate_generation", "candidate_branch", "candidate_review_handoff"):
            self.assertEqual(task[key], before[key])
        self.assertNotIn("waiting_for", task)
        self.assertEqual(state["blockers"][0]["status"], "resolved")
        self.assertEqual(state["blockers"][0]["message"], "Original failure")
        self.assertEqual(len(state["tasks"]), 1)
        self.assertEqual(state["handoffs"], [])
        for key in ("reviewed_sha", "merge_sha", "acceptance_evidence"):
            self.assertNotIn(key, task)
        logs = [json.loads(line) for line in self.log.read_text().splitlines()]
        resumed = [row for row in logs if row["type"] == "blocked_task_resumed"]
        self.assertEqual([row.get("resume_basis") for row in resumed], ["candidate_ci_recovered"])
        self.assertFalse(any(row["type"] in {"candidate_approved", "handoff"} for row in logs))

    def test_stale_generation_invalid_handoff_failure_and_wrong_actor_do_not_write(self) -> None:
        for kind in ("generation", "handoff", "failure", "branch", "head", "pr", "owner", "external_gate",
                     "release", "reviewed", "helper", "merge", "todo"):
            with self.subTest(kind=kind):
                state = copy.deepcopy(self.state); env = dict(self.env); status = "in_progress"
                if kind == "generation": state["tasks"][0]["candidate_generation"] = "new-generation-same-H"
                if kind == "handoff": state["tasks"][0]["candidate_review_handoff"] = None
                if kind == "failure": env["CANDIDATE_CI_STATUS"] = "failure"
                if kind == "branch": env["CANDIDATE_BRANCH"] = "pi/other"
                if kind == "head": env["CANDIDATE_HEAD_SHA"] = "b" * 40
                if kind == "pr": env["PR_URL"] = "https://github.com/acme/fleet/pull/32"
                if kind == "owner": env["AI_NAME"] = "Pi"
                if kind == "external_gate": state["tasks"][0]["external_gate"] = True
                if kind == "release": state["tasks"][0].update(task_class="release", mutates_canonical=False)
                if kind == "reviewed": state["tasks"][0]["reviewed_sha"] = "a" * 40
                if kind == "helper": env["TASK_RESUME_HELPER_ID"] = "DONE-HELPER"
                if kind == "merge": env["MERGE_SHA"] = "c" * 40
                if kind == "todo": status = "todo"
                self.path.write_text(json.dumps(state)); before = self.path.read_bytes()
                with self.assertRaises(SystemExit):
                    self.execute("resume-blocked", status, "Stale or invalid recovery", env=env)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse(self.log.exists(), "rejected recovery appended an activity log entry")

    def test_open_blocker_set_must_match_chair_snapshot_inside_lock(self) -> None:
        extra = {"task_id": self.task["id"], "owner": "Pi", "waiting_for": "Codex", "status": "open",
                 "message": "New product blocker", "created_at": "2026-10-27T02:00:00Z"}
        other_task = {**extra, "task_id": "OTHER-TASK"}
        for kind in ("added", "edited", "removed", "missing_env", "no_open_blockers"):
            with self.subTest(kind=kind):
                state = copy.deepcopy(self.state); env = dict(self.env)
                if kind == "added": state["blockers"].append(extra)
                if kind == "edited": state["blockers"][0]["message"] = "Different original failure"
                if kind == "removed": state["blockers"][0]["status"] = "resolved"
                if kind == "missing_env": env.pop("TASK_RESUME_BLOCKER_FINGERPRINT")
                if kind == "no_open_blockers":
                    state["blockers"][0]["status"] = "resolved"
                    env["TASK_RESUME_BLOCKER_FINGERPRINT"] = self.fingerprint_of(state["blockers"], self.task["id"])[0]
                self.path.write_text(json.dumps(state)); before = self.path.read_bytes()
                with self.assertRaises(SystemExit):
                    self.execute("resume-blocked", "in_progress", "Chair snapshot drifted", env=env)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse(self.log.exists())
        # Other tasks' blockers and blocker order do not affect this task's fingerprint.
        state = copy.deepcopy(self.state)
        state["blockers"] = [other_task, *state["blockers"]]
        self.path.write_text(json.dumps(state))
        self.execute("resume-blocked", "in_progress", "Unrelated blocker elsewhere")
        state = json.loads(self.path.read_text())
        self.assertEqual(state["tasks"][0]["status"], "review")
        self.assertEqual([row["status"] for row in state["blockers"]], ["open", "resolved"])

    def test_R1_dependencies_rechecked_under_lock(self) -> None:
        dependency = {"id": "DEP-A", "title": "Dependency", "phase": "test", "owner": "Codex", "reviewer": "Pi",
                      "status": "done", "depends_on": [], "artifacts": [], "acceptance": [], "next": "Done"}
        for kind in ("regressed", "added_unfinished", "added_done_after_snapshot", "missing_snapshot", "positive"):
            with self.subTest(kind=kind):
                state = copy.deepcopy(self.state); env = dict(self.env)
                state["tasks"][0]["depends_on"] = ["DEP-A"]
                state["tasks"].append(dict(dependency))
                env["TASK_RESUME_DEPENDS_ON_JSON"] = '["DEP-A"]'
                if kind == "regressed":
                    state["tasks"][1]["status"] = "in_progress"
                if kind == "added_unfinished":
                    state["tasks"][0]["depends_on"].append("DEP-B")
                    state["tasks"].append({**dependency, "id": "DEP-B", "status": "todo"})
                if kind == "added_done_after_snapshot":
                    state["tasks"][0]["depends_on"].append("DEP-B")
                    state["tasks"].append({**dependency, "id": "DEP-B"})
                if kind == "missing_snapshot":
                    env.pop("TASK_RESUME_DEPENDS_ON_JSON")
                self.path.write_text(json.dumps(state)); before = self.path.read_bytes()
                self.log.unlink(missing_ok=True)
                if kind == "positive":
                    self.execute("resume-blocked", "in_progress", "Dependencies intact", env=env)
                    self.assertEqual(json.loads(self.path.read_text())["tasks"][0]["status"], "review")
                    continue
                with self.assertRaises(SystemExit):
                    self.execute("resume-blocked", "in_progress", "Dependency drifted", env=env)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse(self.log.exists())

    def test_R4_exactly_one_open_blocker_required_under_lock(self) -> None:
        second = {"task_id": self.task["id"], "owner": "Pi", "waiting_for": "Codex", "status": "open",
                  "message": "Unrelated product blocker", "created_at": "2026-10-27T00:10:00Z"}
        state = copy.deepcopy(self.state)
        state["blockers"].append(second)
        env = dict(self.env)
        # Stable since the Chair snapshot: the fingerprint matches both blockers.
        env["TASK_RESUME_BLOCKER_FINGERPRINT"] = self.fingerprint_of(state["blockers"], self.task["id"])[0]
        self.path.write_text(json.dumps(state)); before = self.path.read_bytes()
        with self.assertRaises(SystemExit) as raised:
            self.execute("resume-blocked", "in_progress", "Two stable blockers", env=env)
        self.assertIn("exactly one open blocker", str(raised.exception.code))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.log.exists())
        # The b93 single-blocker shape still resumes.
        self.path.write_text(json.dumps(self.state))
        self.execute("resume-blocked", "in_progress", "Single original blocker")
        state = json.loads(self.path.read_text())
        self.assertEqual((state["tasks"][0]["status"], state["blockers"][0]["status"]), ("review", "resolved"))

    def test_R3_bound_PR_must_equal_chair_observed_PR_under_lock(self) -> None:
        pr32 = "https://github.com/acme/fleet/pull/32"
        for kind in ("task_rebound", "chair_observed_other", "missing"):
            with self.subTest(kind=kind):
                state = copy.deepcopy(self.state); env = dict(self.env)
                if kind == "task_rebound":
                    # Same H/generation; identity and observation describe PR32, Chair saw PR31.
                    state["tasks"][0]["pr_url"] = pr32
                    identity = json.loads(env["TASK_RESUME_CANDIDATE_IDENTITY_JSON"]); identity["pr_url"] = pr32
                    env.update(TASK_RESUME_CANDIDATE_IDENTITY_JSON=json.dumps(identity), PR_URL=pr32)
                if kind == "chair_observed_other":
                    env["TASK_RESUME_CHAIR_PR_URL"] = pr32
                if kind == "missing":
                    env.pop("TASK_RESUME_CHAIR_PR_URL")
                self.path.write_text(json.dumps(state)); before = self.path.read_bytes()
                with self.assertRaises(SystemExit):
                    self.execute("resume-blocked", "in_progress", "PR identity drifted", env=env)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse(self.log.exists())

    def test_owner_progress_and_start_and_normal_helper_resume_keep_original_semantics(self) -> None:
        owner = {"AI_NAME": "Pi", "ORCH_STATUS_ROOT": str(self.root), "AI_STATUS_ROOT": str(self.root)}
        self.execute("progress", "Waiting for real CI decision", env=owner)
        task = json.loads(self.path.read_text())["tasks"][0]
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["candidate_review_handoff"], self.task["candidate_review_handoff"])
        self.execute("start", "Explicit authoring", env=owner)
        task = json.loads(self.path.read_text())["tasks"][0]
        self.assertEqual(task["status"], "in_progress")
        self.assertIsNone(task["candidate_review_handoff"])
        state = copy.deepcopy(self.state)
        state["blockers"].append({"task_id": self.task["id"], "owner": "Pi", "waiting_for": "Codex",
                                  "message": "Second blocker", "status": "open", "created_at": "2026-10-27T00:30:00Z"})
        helper = {"id": "DONE-HELPER", "owner": "Codex", "reviewer": "Pi", "title": "Helper", "phase": "test",
                  "status": "done", "depends_on": [], "artifacts": [], "acceptance": [], "next": "Resolved",
                  "task_class": "unblock", "helper_parent": self.task["id"], "resolved_parent_status": "todo",
                  "resolved_parent_at": "2026-10-27T01:00:00Z"}
        state["tasks"].append(helper); self.path.write_text(json.dumps(state))
        self.execute("resume-blocked", "todo", "Completed helper route", env={
            "AI_NAME": "Supervisor", "TASK_RESUME_HELPER_ID": "DONE-HELPER",
            "ORCH_STATUS_ROOT": str(self.root), "AI_STATUS_ROOT": str(self.root),
        })
        state = json.loads(self.path.read_text()); task = state["tasks"][0]
        self.assertEqual((task["status"], task["ci_status"]), ("todo", "failure"))
        self.assertEqual(task["candidate_review_handoff"], self.task["candidate_review_handoff"])
        # Helper-backed resume still resolves every open blocker, as before.
        self.assertEqual([row["status"] for row in state["blockers"]], ["resolved", "resolved"])
        resumed = [json.loads(line) for line in self.log.read_text().splitlines() if '"blocked_task_resumed"' in line]
        self.assertNotIn("resume_basis", resumed[-1])


# Frozen C125-shaped identity: already reviewed, same-SHA green and merged,
# then blocked before transition_after_merge could enter acceptance.
MERGED_BLOCKED_ACCEPTANCE_TASK = {
    "id": "C125-REAL-UPLOAD-STORAGE-20261005", "title": "Upload storage", "phase": "test",
    "owner": "Claude", "reviewer": "Claude2", "status": "blocked", "waiting_for": "Codex",
    "depends_on": [], "artifacts": [], "acceptance": [], "next": "Runtime evidence pending",
    "mutates_canonical": True, "candidate_lifecycle_version": 1,
    "candidate_sha": "dcd5cdebc291ff5e247fc156f467e059da513d1f",
    "candidate_generation": "20fc7579718d42e784d948dc09c7859b",
    "candidate_branch": "claude/c125-real-upload-storage",
    "reviewed_sha": "dcd5cdebc291ff5e247fc156f467e059da513d1f",
    "ci_sha": "dcd5cdebc291ff5e247fc156f467e059da513d1f", "ci_status": "success",
    "merge_sha": "2f16b4f12ddd0732e0eab2d48874136054b18854",
    "required_acceptance": ["車隊供給文件與案件附件上傳實際存入儲存", "上傳後掃描與讀回", "跨角色存取拒絕",
                            "同候選SHA CI通過且獨立reviewer審查"],
    "last_update": "2026-10-27T00:00:00Z",
}
# open_blocker_fingerprint of zero open records: sha256 of the empty JSON list.
EMPTY_OPEN_BLOCKER_FINGERPRINT = "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"


class MergedBlockedAcceptanceResumeTests(unittest.TestCase):
    """Supervisor resume-blocked ... acceptance with basis merged_runtime_acceptance_ready."""

    def setUp(self) -> None:
        from control_plane.domain.chair_policy import open_blocker_fingerprint

        self.fingerprint_of = open_blocker_fingerprint
        self.tmp = tempfile.TemporaryDirectory(prefix="merged-acceptance-board-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.task = copy.deepcopy(MERGED_BLOCKED_ACCEPTANCE_TASK)
        helper = {"owner": "Codex", "reviewer": "Claude", "title": "Helper", "phase": "test", "status": "done",
                  "depends_on": [], "artifacts": [], "acceptance": [], "next": "Resolved", "task_class": "unblock",
                  "helper_parent": self.task["id"], "resolved_parent_status": "todo"}
        self.helpers = [
            {**helper, "id": f"{self.task['id']}-UNBLOCK-HISTORY-REPAIR", "resolved_parent_status": "blocked",
             "resolved_parent_at": "2026-10-21T13:08:09Z"},
            {**helper, "id": f"{self.task['id']}-UNBLOCK-PLANNING-DECISION", "resolved_parent_at": "2026-10-25T04:55:46Z"},
            {**helper, "id": f"{self.task['id']}-UNBLOCK-MANUAL-UNBLOCK", "resolved_parent_at": "2026-10-26T13:23:50Z"},
        ]
        self.state = ai_status.default_state()
        self.state.update({"tasks": [self.task, *self.helpers], "agents": [], "handoffs": [], "blockers": [{
            "task_id": self.task["id"], "owner": "Claude", "waiting_for": "Codex", "status": "open",
            "message": "Runtime evidence blocker", "created_at": "2026-10-27T00:00:00Z",
        }]})
        self.path = self.root / "ai-status.json"
        self.log = self.root / "ai-activity-log.jsonl"
        self.path.write_text(json.dumps(self.state))
        for key, value in {
            "ROOT": self.root, "STATUS_FILE": self.path, "LOG_FILE": self.log,
            "TASK_ARCHIVE_FILE": self.root / "ai-task-archive.jsonl",
            "CURRENT_WORK_FILE": self.root / "current-work.md", "DASHBOARD_DIR": self.root / "dashboard",
        }.items():
            mock.patch.object(ai_status, key, value).start()
        self.addCleanup(mock.patch.stopall)
        self.base_env = {"ORCH_STATUS_ROOT": str(self.root), "AI_STATUS_ROOT": str(self.root)}
        self.identity = {
            "task_id": self.task["id"], "candidate_sha": self.task["candidate_sha"],
            "candidate_generation": self.task["candidate_generation"], "reviewed_sha": self.task["reviewed_sha"],
            "merge_sha": self.task["merge_sha"], "reviewer": "Claude2", "owner": "Claude",
            "candidate_branch": self.task["candidate_branch"], "ci_sha": self.task["ci_sha"], "ci_status": "success",
            "required_acceptance": list(self.task["required_acceptance"]), "recorded_acceptance": [],
        }
        self.env = {
            **self.base_env, "AI_NAME": "Supervisor", "TASK_RESUME_BASIS": "merged_runtime_acceptance_ready",
            "TASK_RESUME_ACCEPTANCE_IDENTITY_JSON": json.dumps(self.identity),
            "TASK_RESUME_BLOCKER_FINGERPRINT": open_blocker_fingerprint(self.state["blockers"], self.task["id"])[0],
            "TASK_RESUME_DEPENDS_ON_JSON": "[]", "TASK_RESUME_DEPENDENCY_DONE_STATUSES": '["done"]',
        }

    def execute(self, command: str, *args: str, env: dict | None = None) -> None:
        with mock.patch.dict(os.environ, self.env if env is None else env, clear=True):
            ai_status.execute_command(command, [self.task["id"], *args])

    def assert_rejected(self, command: str, *args: str, env: dict, state: dict | None = None) -> str:
        self.path.write_text(json.dumps(self.state if state is None else state))
        before = self.path.read_bytes()
        with self.assertRaises(SystemExit) as raised:
            self.execute(command, *args, env=env)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.log.exists(), "rejected command appended an activity log entry")
        return str(raised.exception.code)

    def test_existing_routes_cannot_reach_acceptance_for_merged_blocked_task(self) -> None:
        supervisor = {**self.base_env, "AI_NAME": "Supervisor"}
        self.assertIn("Unsupported resume status: acceptance",
                      self.assert_rejected("resume-blocked", "acceptance", "Evidence exists", env=supervisor))
        evidence = {**self.base_env, "AI_NAME": "Claude",
                    "ACCEPTANCE_EVIDENCE_JSON": json.dumps({"跨角色存取拒絕": "audit.json#sha256"})}
        self.assertIn("is not awaiting acceptance evidence",
                      self.assert_rejected("record-acceptance", "Evidence exists", env=evidence))
        self.assertIn("Only Supervisor can resume",
                      self.assert_rejected("resume-blocked", "acceptance", "Evidence exists",
                                           env={**self.base_env, "AI_NAME": "Codex"}))
        self.assertIn("Only the owner, reviewer, or Supervisor",
                      self.assert_rejected("record-acceptance", "Evidence exists", env={**evidence, "AI_NAME": "Codex"}))
        # Completed helpers predate (or keep) the current blocker; none covers it.
        for helper in self.helpers:
            with self.subTest(helper=helper["id"]):
                reason = self.assert_rejected("resume-blocked", "todo", "Helper resume",
                                              env={**supervisor, "TASK_RESUME_HELPER_ID": helper["id"]})
                self.assertRegex(reason, "helper keeps parent blocked|open blocker newer than the completed helper")
        # The CI-recovery basis is not a merged-acceptance route.
        ci_env = {**self.env, "TASK_RESUME_BASIS": "candidate_ci_recovered"}
        for status in ("acceptance", "in_progress"):
            with self.subTest(ci_basis=status):
                self.assert_rejected("resume-blocked", status, "Mismatched basis", env=ci_env)

    def test_supervisor_resume_enters_acceptance_and_original_roles_record_evidence(self) -> None:
        before = copy.deepcopy(self.task)
        self.execute("resume-blocked", "acceptance", "Runtime evidence available for original keys")
        state = json.loads(self.path.read_text()); task = state["tasks"][0]
        self.assertEqual(task["status"], "acceptance")
        for key in ("owner", "reviewer", "candidate_sha", "candidate_generation", "candidate_branch", "reviewed_sha",
                    "ci_sha", "ci_status", "merge_sha", "required_acceptance", "mutates_canonical"):
            self.assertEqual(task[key], before[key])
        self.assertNotIn("acceptance_evidence", task)
        self.assertNotIn("waiting_for", task)
        self.assertEqual([row["status"] for row in state["blockers"]], ["resolved"])
        self.assertEqual(state["blockers"][0]["message"], "Runtime evidence blocker")
        self.assertEqual(state["tasks"][1:], self.helpers)
        self.assertEqual(state["handoffs"], [])
        logs = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([row["type"] for row in logs], ["blocked_task_resumed"])
        self.assertEqual((logs[0]["resume_basis"], logs[0]["resume_status"], logs[0]["merge_sha"], logs[0]["helper_task_id"]),
                         ("merged_runtime_acceptance_ready", "acceptance", before["merge_sha"], None))
        keys = before["required_acceptance"]
        # Unauthorized actors and keys outside the original list stay rejected.
        evidence = {**self.base_env, "AI_NAME": "Codex", "ACCEPTANCE_EVIDENCE_JSON": json.dumps({keys[0]: "ref"})}
        snapshot = self.path.read_bytes(); log_snapshot = self.log.read_bytes()
        for env in (evidence, {**evidence, "AI_NAME": "Claude",
                               "ACCEPTANCE_EVIDENCE_JSON": json.dumps({"fifth_gate": "ref"})}):
            with self.assertRaises(SystemExit):
                self.execute("record-acceptance", "Not authorized", env=env)
            self.assertEqual((self.path.read_bytes(), self.log.read_bytes()), (snapshot, log_snapshot))
        self.execute("record-acceptance", "Owner records evidence", env={
            **self.base_env, "AI_NAME": "Claude",
            "ACCEPTANCE_EVIDENCE_JSON": json.dumps({key: f"audit.json#{index}" for index, key in enumerate(keys[:3])})})
        self.assertEqual(json.loads(self.path.read_text())["tasks"][0]["status"], "acceptance")
        self.execute("record-acceptance", "Reviewer records evidence", env={
            **self.base_env, "AI_NAME": "Claude2", "ACCEPTANCE_EVIDENCE_JSON": json.dumps({keys[3]: "audit.json#3"})})
        task = json.loads(self.path.read_text())["tasks"][0]
        self.assertEqual(task["status"], "done")
        self.assertEqual(sorted(task["acceptance_evidence"]), sorted(keys))
        for key in ("candidate_sha", "candidate_generation", "reviewed_sha", "ci_sha", "merge_sha"):
            self.assertEqual(task[key], before[key])

    def zero_open_state(self) -> dict:
        """The original blocker kept as resolved history plus an unrelated sibling's open blocker."""
        state = copy.deepcopy(self.state)
        state["blockers"][0].update(status="resolved", resolved_at="2026-10-28T00:00:00Z")
        state["blockers"].append({"task_id": "SIBLING-TASK", "owner": "Codex", "waiting_for": "Claude",
                                  "status": "open", "message": "Unrelated sibling blocker",
                                  "created_at": "2026-10-27T02:00:00Z"})
        return state

    def test_zero_open_merged_resume_enters_acceptance_without_rewriting_blocker_history(self) -> None:
        state = self.zero_open_state()
        self.assertEqual(self.fingerprint_of(state["blockers"], self.task["id"]), (EMPTY_OPEN_BLOCKER_FINGERPRINT, 0))
        env = {**self.env, "TASK_RESUME_BLOCKER_FINGERPRINT": EMPTY_OPEN_BLOCKER_FINGERPRINT}
        for kind, board in (("resolved_history", state), ("no_blocker_records", {**copy.deepcopy(self.state), "blockers": []})):
            with self.subTest(kind=kind):
                self.log.unlink(missing_ok=True)
                self.path.write_text(json.dumps(board))
                before = copy.deepcopy(board)
                self.execute("resume-blocked", "acceptance", "Runtime evidence available for original keys", env=env)
                after = json.loads(self.path.read_text()); task = after["tasks"][0]
                self.assertEqual(task["status"], "acceptance")
                for key in ("owner", "reviewer", "candidate_sha", "candidate_generation", "candidate_branch",
                            "reviewed_sha", "ci_sha", "ci_status", "merge_sha", "required_acceptance",
                            "mutates_canonical", "depends_on"):
                    self.assertEqual(task[key], before["tasks"][0][key])
                self.assertNotIn("acceptance_evidence", task)
                self.assertNotIn("waiting_for", task)
                # Nothing to resolve: historical and sibling blockers stay byte-for-byte; no helper, no handoff.
                self.assertEqual(after["blockers"], before["blockers"])
                self.assertEqual(after["tasks"][1:], self.helpers)
                self.assertEqual(after["handoffs"], [])
                logs = [json.loads(line) for line in self.log.read_text().splitlines()]
                self.assertEqual([row["type"] for row in logs], ["blocked_task_resumed"])
                self.assertEqual((logs[0]["resume_basis"], logs[0]["resume_status"], logs[0]["helper_task_id"]),
                                 ("merged_runtime_acceptance_ready", "acceptance", None))
        # The original roles then record the outstanding keys through the ordinary route.
        keys = self.task["required_acceptance"]
        self.execute("record-acceptance", "Owner records evidence", env={
            **self.base_env, "AI_NAME": "Claude",
            "ACCEPTANCE_EVIDENCE_JSON": json.dumps({key: f"audit.json#{index}" for index, key in enumerate(keys[:3])})})
        self.execute("record-acceptance", "Reviewer records evidence", env={
            **self.base_env, "AI_NAME": "Claude2", "ACCEPTANCE_EVIDENCE_JSON": json.dumps({keys[3]: "audit.json#3"})})
        self.assertEqual(json.loads(self.path.read_text())["tasks"][0]["status"], "done")

    def test_zero_open_merged_resume_keeps_every_other_locked_guard(self) -> None:
        env = {**self.env, "TASK_RESUME_BLOCKER_FINGERPRINT": EMPTY_OPEN_BLOCKER_FINGERPRINT}
        dependency = {"id": "DEP-A", "title": "Dependency", "phase": "test", "owner": "Codex", "reviewer": "Claude",
                      "status": "in_progress", "depends_on": [], "artifacts": [], "acceptance": [], "next": "Open"}
        cases = {
            "codex_actor": ({"AI_NAME": "Codex"}, {}), "helper": ({"TASK_RESUME_HELPER_ID": self.helpers[2]["id"]}, {}),
            "missing_identity": ({"TASK_RESUME_ACCEPTANCE_IDENTITY_JSON": None}, {}),
            "unmerged": ({}, {"merge_sha": None}), "review_missing": ({}, {"reviewed_sha": None}),
            "self_review": ({}, {"reviewer": "Claude"}), "ci_red": ({}, {"ci_status": "failure"}),
            "ci_pending": ({}, {"ci_status": "running"}), "ci_other_sha": ({}, {"ci_sha": "e" * 40}),
            "generation_drift": ({}, {"candidate_generation": "new-generation"}),
            "evidence_complete": ({}, {"acceptance_evidence": {key: "ref" for key in self.task["required_acceptance"]}}),
            "external_gate": ({}, {"external_gate": True}),
            "release_gate": ({}, {"task_class": "release", "mutates_canonical": False}),
            "noncanonical": ({}, {"mutates_canonical": False}),
            "pending_review_request": ({}, {"acceptance_review_request": {"state": "pending"}}),
            "source_phase": ({}, {"status": "in_progress"}),
        }
        for kind, (env_changes, task_changes) in [*cases.items(), ("dependency", ({}, {})), ("open_helper", ({}, {}))]:
            with self.subTest(kind=kind):
                case_env = {k: v for k, v in {**env, **env_changes}.items() if v is not None}
                state = self.zero_open_state()
                state["tasks"][0].update(task_changes)
                state["tasks"][0] = {k: v for k, v in state["tasks"][0].items() if v is not None}
                if kind == "dependency":
                    state["tasks"][0]["depends_on"] = ["DEP-A"]; state["tasks"].append(dependency)
                    case_env["TASK_RESUME_DEPENDS_ON_JSON"] = '["DEP-A"]'
                if kind == "open_helper":
                    state["tasks"].append({**self.helpers[2], "id": "OPEN-HELPER", "status": "in_progress"})
                self.assert_rejected("resume-blocked", "acceptance", "Invalid zero-open resume", env=case_env, state=state)
        # The unmerged CI-recovery basis keeps its exactly-one contract for zero open blockers.
        ci_task = {k: v for k, v in self.task.items() if k not in ("reviewed_sha", "merge_sha")}
        ci_task.update(ci_status="success", pr_url="https://github.com/acme/fleet/pull/31",
                       candidate_review_handoff={k: self.task[k] for k in (
                           "owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation")})
        state = self.zero_open_state(); state["tasks"][0] = ci_task
        from control_plane.domain.chair_policy import CANDIDATE_CI_RECOVERY_IDENTITY_KEYS
        reason = self.assert_rejected("resume-blocked", "in_progress", "Zero-open CI recovery", state=state, env={
            **self.base_env, "AI_NAME": "Supervisor", "TASK_RESUME_BASIS": "candidate_ci_recovered",
            "TASK_RESUME_CANDIDATE_IDENTITY_JSON": json.dumps({k: ci_task[k] for k in CANDIDATE_CI_RECOVERY_IDENTITY_KEYS}),
            "TASK_RESUME_CHAIR_PR_URL": ci_task["pr_url"], "TASK_RESUME_DEPENDS_ON_JSON": "[]",
            "TASK_RESUME_DEPENDENCY_DONE_STATUSES": '["done"]',
            "TASK_RESUME_BLOCKER_FINGERPRINT": EMPTY_OPEN_BLOCKER_FINGERPRINT, "CANDIDATE_HEAD_SHA": ci_task["candidate_sha"],
            "CANDIDATE_BRANCH": ci_task["candidate_branch"], "PR_URL": ci_task["pr_url"], "CANDIDATE_CI_STATUS": "success"})
        self.assertIn("Candidate CI recovery requires exactly one open blocker", reason)

    def test_stale_unmerged_red_gated_or_unauthorized_resume_has_no_side_effects(self) -> None:
        second = {"task_id": self.task["id"], "owner": "Claude", "waiting_for": "Codex", "status": "open",
                  "message": "Second protected blocker", "created_at": "2026-10-27T01:00:00Z"}
        dependency = {"id": "DEP-A", "title": "Dependency", "phase": "test", "owner": "Codex", "reviewer": "Claude",
                      "status": "in_progress", "depends_on": [], "artifacts": [], "acceptance": [], "next": "Open"}
        open_helper = {**self.helpers[2], "id": "OPEN-HELPER", "status": "in_progress"}
        cases = {
            "codex_actor": ({"AI_NAME": "Codex"}, {}),
            "owner_actor": ({"AI_NAME": "Claude"}, {}),
            "no_basis": ({"TASK_RESUME_BASIS": None}, {}),
            "other_basis": ({"TASK_RESUME_BASIS": "runtime_evidence"}, {}),
            "helper": ({"TASK_RESUME_HELPER_ID": self.helpers[2]["id"]}, {}),
            "merge_observation": ({"MERGE_SHA": "c" * 40}, {}),
            "head_observation": ({"CANDIDATE_HEAD_SHA": self.task["candidate_sha"]}, {}),
            "ci_observation": ({"CANDIDATE_CI_STATUS": "success"}, {}),
            "missing_identity": ({"TASK_RESUME_ACCEPTANCE_IDENTITY_JSON": None}, {}),
            "missing_fingerprint": ({"TASK_RESUME_BLOCKER_FINGERPRINT": None}, {}),
            "missing_dependencies": ({"TASK_RESUME_DEPENDS_ON_JSON": None}, {}),
            "generation_drift": ({}, {"candidate_generation": "new-generation"}),
            "candidate_drift": ({}, {"candidate_sha": "e" * 40}),
            "branch_drift": ({}, {"candidate_branch": "claude/other"}),
            "owner_drift": ({}, {"owner": "Gemini"}),
            "unmerged": ({}, {"merge_sha": None}),
            "merge_not_full_sha": ({}, {"merge_sha": "2f16b4f12ddd"}),
            "review_missing": ({}, {"reviewed_sha": None}),
            "review_other_sha": ({}, {"reviewed_sha": "e" * 40}),
            "self_review": ({}, {"reviewer": "Claude"}),
            "ci_pending": ({}, {"ci_status": "running"}),
            "ci_red": ({}, {"ci_status": "failure"}),
            "ci_other_sha": ({}, {"ci_sha": "e" * 40}),
            "evidence_complete": ({}, {"acceptance_evidence": {key: "ref" for key in self.task["required_acceptance"]}}),
            "evidence_added_after_snapshot": ({}, {"acceptance_evidence": {self.task["required_acceptance"][0]: "ref"}}),
            "no_required_acceptance": ({}, {"required_acceptance": []}),
            "external_gate": ({}, {"external_gate": True}),
            "release_gate": ({}, {"task_class": "release", "mutates_canonical": False}),
            "noncanonical": ({}, {"mutates_canonical": False}),
            "reopened_review": ({}, {"acceptance_review_request": {"state": "reopened"}}),
            "already_done": ({}, {"status": "done"}),
            "already_acceptance": ({}, {"status": "acceptance"}),
            "source_phase": ({}, {"status": "in_progress"}),
        }
        for kind, (env_changes, task_changes) in cases.items():
            with self.subTest(kind=kind):
                env = {**self.env, **env_changes}
                env = {key: value for key, value in env.items() if value is not None}
                state = copy.deepcopy(self.state)
                state["tasks"][0].update(task_changes)
                state["tasks"][0] = {key: value for key, value in state["tasks"][0].items() if value is not None}
                self.assert_rejected("resume-blocked", "acceptance", "Invalid merged resume", env=env, state=state)
        # A fresh, stable zero-open snapshot is now admitted (see the zero-open test
        # below); a zero/one count that changed after the observation is not.
        cases = ("second_blocker", "edited_blocker", "one_to_zero_after_observation", "zero_to_one_after_observation",
                 "zero_missing_fingerprint", "zero_blank_fingerprint", "zero_wrong_fingerprint",
                 "dependency_regressed", "open_helper")
        for kind in cases:
            with self.subTest(kind=kind):
                state = copy.deepcopy(self.state); env = dict(self.env)
                if kind == "second_blocker":
                    state["blockers"].append(second)
                    # Stable since observation: the fingerprint covers both.
                    env["TASK_RESUME_BLOCKER_FINGERPRINT"] = self.fingerprint_of(state["blockers"], self.task["id"])[0]
                if kind == "edited_blocker":
                    state["blockers"][0]["message"] = "Different blocker"
                if kind == "one_to_zero_after_observation":
                    # Observed with one open blocker; it was resolved before the locked reread.
                    state["blockers"][0]["status"] = "resolved"
                if kind.startswith("zero_"):
                    # Observed with zero open blockers; the board stays at zero below unless it drifts.
                    state["blockers"][0]["status"] = "resolved"
                    env["TASK_RESUME_BLOCKER_FINGERPRINT"] = EMPTY_OPEN_BLOCKER_FINGERPRINT
                if kind == "zero_to_one_after_observation":
                    state["blockers"].append(second)
                if kind == "zero_missing_fingerprint":
                    env.pop("TASK_RESUME_BLOCKER_FINGERPRINT")
                if kind == "zero_blank_fingerprint":
                    env["TASK_RESUME_BLOCKER_FINGERPRINT"] = ""
                if kind == "zero_wrong_fingerprint":
                    env["TASK_RESUME_BLOCKER_FINGERPRINT"] = self.fingerprint_of(self.state["blockers"], self.task["id"])[0]
                if kind == "dependency_regressed":
                    state["tasks"][0]["depends_on"] = ["DEP-A"]; state["tasks"].append(dependency)
                    env["TASK_RESUME_DEPENDS_ON_JSON"] = '["DEP-A"]'
                if kind == "open_helper":
                    state["tasks"].append(open_helper)
                self.assert_rejected("resume-blocked", "acceptance", "Invalid merged resume", env=env, state=state)
        # The new basis cannot target a non-acceptance status either.
        for status in ("in_progress", "todo", "backlog"):
            with self.subTest(status=status):
                self.assert_rejected("resume-blocked", status, "Mismatched status", env=self.env)


class ArchiveRetentionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "archive.jsonl"
        self.enterContext(mock.patch.object(ai_status, "TASK_ARCHIVE_FILE", self.path))
        self.enterContext(mock.patch.object(ai_status, "_retention_keeps",
                                            return_value={"tasks": 0, "handoffs": 0, "blockers": 0}))
        self.tasks = [{"id": key, "status": "done", "title": "完成"} for key in ("A", "B")]
        self.state = {"tasks": self.tasks.copy()}

    def test_open_failure_preserves_bodies_and_index(self):
        self.path.mkdir()
        ai_status.prune_state_for_size(self.state)
        self.assertEqual(self.state, {"tasks": self.tasks})
        self.path.rmdir()
        ai_status.prune_state_for_size(self.state)
        self.assertEqual(self.state["archived_task_ids"], ["A", "B"])

    def test_partial_batch_and_torn_utf8_retry(self):
        self.path.write_bytes(json.dumps(self.tasks[0]).encode() + b'\n{"title":"\xe5')
        with mock.patch.object(os, "fsync", side_effect=OSError("disk full")):
            ai_status.prune_state_for_size(self.state)
        self.assertEqual(self.state, {"tasks": self.tasks})
        ai_status.prune_state_for_size(self.state)
        self.assertEqual(self.state["tasks"], [])
        self.assertEqual(self.state["archived_task_ids"], ["A", "B"])
        lines = self.path.read_bytes().splitlines()
        self.assertEqual([json.loads(line)["id"] for line in (lines[0], *lines[2:])], ["A", "B"])
        self.assertEqual(ai_status.command_show(self.state, ["B"])["title"], "完成")

    def test_second_write_fails_then_board_save_replays_without_duplicates(self):
        real_open = Path.open

        def failing_open(path, *args, **kwargs):
            stream = real_open(path, *args, **kwargs)
            if path != self.path:
                return stream
            write = stream.write

            def interrupted(data):
                if stream.tell():
                    write(data[:8])
                    raise OSError("interrupted second record")
                return write(data)

            stream.write = interrupted
            return stream

        with mock.patch.object(Path, "open", failing_open):
            ai_status.prune_state_for_size(self.state)
        self.assertEqual(self.state, {"tasks": self.tasks})
        self.assertEqual(json.loads(self.path.read_bytes().splitlines()[0])["id"], "A")
        retry = copy.deepcopy(self.state)
        ai_status.prune_state_for_size(self.state)
        saved = self.path.read_bytes()
        ai_status.prune_state_for_size(retry)
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(retry, {"tasks": [], "archived_task_ids": ["A", "B"]})
        self.assertEqual([ai_status.command_show(retry, [key]) for key in ("A", "B")], self.tasks)

    def test_conflicting_body_never_replaces_live_task(self):
        self.path.write_text(json.dumps(dict(self.tasks[0], title="舊版")) + "\n")
        ai_status.prune_state_for_size(self.state)
        self.assertEqual(self.state["tasks"], self.tasks[:1])
        self.assertEqual(self.state["archived_task_ids"], ["B"])


if __name__ == "__main__":
    unittest.main()


class DashboardMirrorRemovalTests(unittest.TestCase):
    """sync_dashboard must stop writing copies nobody serves."""

    def test_sync_does_not_copy_the_activity_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            dashboard = root / "dashboard"
            dashboard.mkdir()
            log = root / "ai-activity-log.jsonl"
            log.write_text('{"ts":"x"}\n', encoding="utf-8")

            with mock.patch.object(ai_status, "ROOT", root), \
                    mock.patch.object(ai_status, "DASHBOARD_DIR", dashboard), \
                    mock.patch.object(ai_status, "LOG_FILE", log):
                ai_status.sync_dashboard()

            self.assertFalse(
                (dashboard / "ai-activity-log.jsonl").exists(),
                "the activity log was mirrored again; the server reads the live file",
            )

    def test_sync_clears_a_mirror_left_by_an_older_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            dashboard = root / "dashboard"
            dashboard.mkdir()
            stale = dashboard / "ai-activity-log.jsonl"
            stale.write_text("stale snapshot\n", encoding="utf-8")

            with mock.patch.object(ai_status, "ROOT", root), \
                    mock.patch.object(ai_status, "DASHBOARD_DIR", dashboard):
                ai_status.sync_dashboard()

            self.assertFalse(
                stale.exists(),
                "a stale mirror survived; a static server here would serve a frozen snapshot",
            )

    def test_sync_leaves_the_dashboard_assets_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            dashboard = root / "dashboard"
            dashboard.mkdir()
            asset = dashboard / "index.html"
            asset.write_text("<html></html>", encoding="utf-8")

            with mock.patch.object(ai_status, "ROOT", root), \
                    mock.patch.object(ai_status, "DASHBOARD_DIR", dashboard):
                ai_status.sync_dashboard()

            self.assertTrue(asset.exists(), "sync removed a dashboard asset")


class BoundedContinuationSpecValidationTests(unittest.TestCase):
    def _assign_state(self, task_id: str, metadata: dict) -> dict:
        state = {"tasks": [], "handoffs": [], "blockers": [], "agents": [], "archived_task_ids": []}
        env = {
            "AI_NAME": "Supervisor",
            "TASK_TITLE": f"Task {task_id}",
            "TASK_METADATA_JSON": json.dumps(metadata),
        }
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(ai_status, "append_log"):
            ai_status.command_assign(state, [task_id, "Codex", "Claude"])
        return state

    def test_accepts_valid_structured_continuation_gaps(self) -> None:
        gaps = [
            {"id": "gap-1", "title": "Add unit regression", "status": "open", "requires_external": False},
            {"id": "gap-ext", "title": "Real carrier sign-off", "status": "open", "requires_external": True},
        ]
        state = self._assign_state("PARENT-01", {"continuation_gaps": gaps})
        self.assertEqual(state["tasks"][0]["continuation_gaps"], gaps)

    def test_rejects_malformed_continuation_gaps(self) -> None:
        bad_payloads = [
            "free text gap",
            [{"title": "Missing id", "status": "open", "requires_external": False}],
            [{"id": "gap-1", "title": "Duplicate", "status": "open", "requires_external": False},
             {"id": "gap-1", "title": "Duplicate 2", "status": "done", "requires_external": False}],
            [{"id": "gap-1", "title": "Bad status", "status": "pending", "requires_external": False}],
            [{"id": "gap-1", "title": "Missing bool", "status": "open"}],
            [{"id": "gap-1", "title": "String bool", "status": "open", "requires_external": "false"}],
            [{"id": "gap-1", "title": "Int bool", "status": "open", "requires_external": 0}],
        ]
        for index, payload in enumerate(bad_payloads):
            with self.subTest(index=index, payload=payload):
                with self.assertRaises(SystemExit):
                    self._assign_state(f"BAD-{index}", {"continuation_gaps": payload})

    def test_validates_continuation_metadata_pair_and_self_parent(self) -> None:
        state = self._assign_state(
            "PARENT-01-CONT-GAP-1-ABCDEF",
            {
                "auto_generated": True,
                "continuation_parent": "PARENT-01",
                "continuation_gap_id": "gap-1",
            },
        )
        task = state["tasks"][0]
        self.assertTrue(task["auto_generated"])
        self.assertEqual(task["continuation_parent"], "PARENT-01")
        self.assertEqual(task["continuation_gap_id"], "gap-1")

        for label, bad_meta in (
            ("missing_gap_id", {"auto_generated": True, "continuation_parent": "PARENT-01"}),
            ("missing_parent", {"auto_generated": True, "continuation_gap_id": "gap-1"}),
            ("self_parent", {"auto_generated": True, "continuation_parent": "SELF-01", "continuation_gap_id": "gap-1"}),
        ):
            with self.subTest(label=label):
                with self.assertRaises(SystemExit):
                    self._assign_state("SELF-01", bad_meta)

    def test_assign_preserves_commas_via_json_list_env_vars(self) -> None:
        state = {"tasks": [], "handoffs": [], "blockers": [], "agents": [], "archived_task_ids": []}
        env = {
            "AI_NAME": "Supervisor",
            "TASK_TITLE": "Comma task",
            "TASK_ACCEPTANCE_JSON": json.dumps(["Check a,b"]),
            "TASK_ARTIFACTS_JSON": json.dumps(["docs/a,b.md"]),
            "TASK_DEPENDS_ON_JSON": json.dumps([]),
        }
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(ai_status, "append_log"):
            ai_status.command_assign(state, ["COMMA-01", "Codex", "Claude"])
        task = state["tasks"][0]
        self.assertEqual(task["acceptance"], ["Check a,b"])
        self.assertEqual(task["artifacts"], ["docs/a,b.md"])
        self.assertEqual(task["depends_on"], [])

        for bad_json in ('"not-a-list"', "[1, 2]", "{}"):
            with self.subTest(bad_json=bad_json):
                bad_state = {"tasks": [], "handoffs": [], "blockers": [], "agents": [], "archived_task_ids": []}
                bad_env = {
                    "AI_NAME": "Supervisor",
                    "TASK_TITLE": "Bad comma task",
                    "TASK_ACCEPTANCE_JSON": bad_json,
                }
                with (
                    mock.patch.dict(os.environ, bad_env, clear=False),
                    mock.patch.object(ai_status, "append_log"),
                    self.assertRaises(SystemExit),
                ):
                    ai_status.command_assign(bad_state, ["BAD-COMMA-01", "Codex", "Claude"])

    def test_create_bounded_continuation_is_create_only_and_revalidates_latest_board(self) -> None:
        from control_plane.domain.bounded_continuation import continuation_task_id

        child_id = continuation_task_id("PARENT-01", "gap-A")

        def make_state(gaps: list[dict], *, extra_tasks: list[dict] | None = None, archived: list[str] | None = None) -> dict:
            parent = {
                "id": "PARENT-01",
                "title": "Parent task",
                "phase": "Integration",
                "status": "acceptance",
                "owner": "Codex",
                "reviewer": "Antigravity",
                "external_gate": True,
                "depends_on": [],
                "continuation_gaps": gaps,
            }
            return {
                "tasks": [parent, *(extra_tasks or [])],
                "handoffs": [],
                "blockers": [],
                "agents": [],
                "archived_task_ids": list(archived or []),
            }

        def call_create(state: dict, *, actor: str = "Supervisor", max_consecutive: int = 3, history: dict | None = None):
            env = {
                "AI_NAME": actor,
                "TASK_CONTINUATION_CONTEXT_JSON": json.dumps(
                    {
                        "parent_id": "PARENT-01",
                        "gap_id": "gap-A",
                        "max_consecutive_tasks": max_consecutive,
                        "persisted_history": history or {},
                    }
                ),
            }
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(ai_status, "append_log"):
                return ai_status.command_create_bounded_continuation(state, [child_id, "Antigravity", "Codex"])

        eligible_gaps = [
            {
                "id": "gap-A",
                "title": "Comma gap",
                "status": "open",
                "requires_external": False,
                "acceptance": ["Check a,b"],
                "artifacts": ["docs/a,b.md"],
            }
        ]

        # Requires Supervisor actor.
        with self.assertRaises(SystemExit):
            call_create(make_state(eligible_gaps), actor="Codex")

        # Creates losslessly when latest board is eligible.
        ok_state = make_state(eligible_gaps)
        payload = call_create(ok_state)
        self.assertEqual(payload["task_id"], child_id)
        created = {t["id"]: t for t in ok_state["tasks"]}[child_id]
        self.assertEqual(created["acceptance"], ["Check a,b"])
        self.assertEqual(created["artifacts"], ["docs/a,b.md"])
        self.assertEqual(created["continuation_parent"], "PARENT-01")
        self.assertEqual(created["continuation_gap_id"], "gap-A")

        # Refuses to overwrite existing task.
        existing_task = {"id": child_id, "status": "backlog", "title": "Original", "owner": "Codex", "reviewer": "Claude"}
        dup_state = make_state(eligible_gaps, extra_tasks=[existing_task])
        with self.assertRaisesRegex(SystemExit, "Stale bounded continuation snapshot"):
            call_create(dup_state)
        self.assertEqual({t["id"]: t for t in dup_state["tasks"]}[child_id]["title"], "Original")

        # Refuses archived task ID.
        with self.assertRaisesRegex(SystemExit, "Stale bounded continuation snapshot"):
            call_create(make_state(eligible_gaps, archived=[child_id]))

        # Refuses when latest board marks gap requires_external=True.
        ext_gaps = [{**eligible_gaps[0], "requires_external": True}]
        with self.assertRaisesRegex(SystemExit, "Stale bounded continuation snapshot"):
            call_create(make_state(ext_gaps))

        # Refuses when another open child exists.
        other_child = {
            "id": continuation_task_id("PARENT-01", "gap-B"),
            "status": "backlog",
            "owner": "Antigravity",
            "reviewer": "Codex",
            "auto_generated": True,
            "continuation_parent": "PARENT-01",
            "continuation_gap_id": "gap-B",
        }
        with self.assertRaisesRegex(SystemExit, "Stale bounded continuation snapshot"):
            call_create(make_state(eligible_gaps, extra_tasks=[other_child]))

        # Refuses when max_consecutive_tasks is reached.
        history = {"PARENT-01": {"created_task_ids": ["PARENT-01-CONT-OLD-000000"]}}
        with self.assertRaisesRegex(SystemExit, "Stale bounded continuation snapshot"):
            call_create(make_state(eligible_gaps), max_consecutive=1, history=history)

    def test_create_bounded_continuation_rejects_duplicate_conflicting_gap_ids_on_latest_board(self) -> None:
        from control_plane.domain.bounded_continuation import continuation_task_id

        child_id = continuation_task_id("PARENT-01", "A")

        def make_state(gaps: list[dict]) -> dict:
            parent = {
                "id": "PARENT-01",
                "title": "Parent task",
                "phase": "Integration",
                "status": "acceptance",
                "owner": "Codex",
                "reviewer": "Antigravity",
                "external_gate": True,
                "depends_on": [],
                "continuation_gaps": gaps,
            }
            return {
                "tasks": [parent],
                "handoffs": [],
                "blockers": [],
                "agents": [],
                "archived_task_ids": [],
            }

        def call_create(state: dict):
            env = {
                "AI_NAME": "Supervisor",
                "TASK_CONTINUATION_CONTEXT_JSON": json.dumps(
                    {
                        "parent_id": "PARENT-01",
                        "gap_id": "A",
                        "max_consecutive_tasks": 3,
                        "persisted_history": {},
                    }
                ),
            }
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(ai_status, "append_log"):
                return ai_status.command_create_bounded_continuation(state, [child_id, "Antigravity", "Codex"])

        for order in ((False, True), (True, False)):
            with self.subTest(order=order):
                state = make_state(
                    [{"id": "A", "title": "A", "status": "open", "requires_external": v} for v in order]
                )
                with self.assertRaisesRegex(SystemExit, "Stale bounded continuation snapshot"):
                    call_create(state)
                self.assertEqual([t["id"] for t in state["tasks"]], ["PARENT-01"])

        ok_state = make_state([{"id": "A", "title": "A", "status": "open", "requires_external": False}])
        payload = call_create(ok_state)
        self.assertEqual(payload["task_id"], child_id)
        self.assertEqual({t["id"] for t in ok_state["tasks"]}, {"PARENT-01", child_id})
