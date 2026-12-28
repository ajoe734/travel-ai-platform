"""排程授權拒絕的批次隔離回歸（不使用資料庫替身之外的外部 I/O）。"""
from __future__ import annotations

import unittest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.authorization.errors import AuthorizationError, unverified_approval_rejected
from services.execution.worker import ExecutionWorker
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryExecutionStorage, InMemoryWorkbenchRepository
from tests.full_v1.execution.test_execution_worker_and_lifecycle import (
    AI_OWNER,
    CASE_ID,
    EXPIRY,
    MERCHANT,
    MERCHANT_TEXT,
    NOW,
    TENANT,
    _fields,
)


class _LateAuthorizationFailureStorage(InMemoryExecutionStorage):
    """模擬閘道放行後、實際 mark_dispatched 前授權剛失效。"""

    def __init__(self, repo: InMemoryWorkbenchRepository, blocked_task_id: str) -> None:
        super().__init__(repo)
        self._blocked_task_id = blocked_task_id

    def mark_dispatched_authorization(self, conn, *, tenant_id, work, task, now):
        if task["id"] == self._blocked_task_id:
            raise unverified_approval_rejected("standing rule paused after schedule gate")
        return super().mark_dispatched_authorization(
            conn, tenant_id=tenant_id, work=work, task=task, now=now
        )

    def record_schedule_blocked(
        self, conn, *, tenant_id, work_id, task_id, business_key, reasons, occurred_at, escalation_owner=None
    ):
        self.append_work_event(
            conn, tenant_id=tenant_id, work_id=work_id, event_type="execution.schedule_blocked",
            payload={"task_id": task_id, "business_key": business_key, "action": "BLOCK", "reasons": list(reasons)},
            occurred_at=occurred_at,
        )


class _UnexpectedMarkFailureStorage(_LateAuthorizationFailureStorage):
    def mark_dispatched_authorization(self, conn, *, tenant_id, work, task, now):
        if task["id"] == self._blocked_task_id:
            raise RuntimeError("database programming failure must not be swallowed")
        return super().mark_dispatched_authorization(
            conn, tenant_id=tenant_id, work=work, task=task, now=now
        )


def _approved_work(repo: InMemoryWorkbenchRepository, connector, *, case_id: str):
    repo.seed_case(TENANT, case_id, owner_revision=0, owner=AI_OWNER)
    service = WorkbenchService(repository=repo, connector=connector)
    work = service.propose_service_revision(
        TENANT,
        {"tenant_id": TENANT, "id": case_id},
        MERCHANT,
        now=NOW,
        due_at=EXPIRY,
        merchant_text=MERCHANT_TEXT,
        fields=_fields(("WEB",)),
    )
    service.submit_missing_input(TENANT, work["id"], now=NOW, asset_ref=f"asset-{case_id}", rights_confirmed=True)
    _work, decision = service.request_decision(TENANT, work["id"], now=NOW, expires_at=EXPIRY)
    work = service.submit_decision(
        TENANT,
        decision["id"],
        now=NOW,
        selected_option_id="approve",
        if_match_revision=decision["revision"],
        if_match_payload_hash=decision["payload_hash"],
    )
    task = next(item for item in repo.list_tasks_for_work(TENANT, work["id"]) if item["kind"] == "ACTION")
    return work, task


class ScheduleAuthorizationIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemoryWorkbenchRepository()
        self.connector = OtaDelayedPublicationMock()
        case_ids = [
            CASE_ID["id"],
            "00000000-0000-4000-8000-000000000002",
            "00000000-0000-4000-8000-000000000003",
        ]
        self.rows = [_approved_work(self.repo, self.connector, case_id=case_id) for case_id in case_ids]
        for index, (work, task) in enumerate(self.rows):
            self.repo.seed_schedule(
                TENANT, work_id=work["id"], task_id=task["id"], due_at=f"2026-12-17T02:00:0{index}Z"
            )

    def test_late_authorization_error_blocks_only_that_due_schedule(self) -> None:
        blocked_task = self.rows[1][1]
        submit_calls: list[str] = []
        original_submit = self.connector.submit_publication

        def spy_submit(*args, **kwargs):
            submit_calls.append(args[1])
            return original_submit(*args, **kwargs)

        self.connector.submit_publication = spy_submit  # type: ignore[method-assign]
        worker = ExecutionWorker(
            _LateAuthorizationFailureStorage(self.repo, blocked_task["id"]), self.connector
        )

        results = worker.run_due_schedules(
            TENANT, as_of="2026-12-17T02:01:00Z", holder="scheduler", now="2026-12-17T02:01:00Z"
        )
        self.assertEqual(
            [(row["task_id"], row["action"]) for row in results],
            [(task["id"], action) for (_work, task), action in zip(self.rows, ("DISPATCH", "BLOCK", "DISPATCH"))],
        )
        self.assertEqual(results[1]["reasons"], ("AUTHORIZATION_INVALID",))
        self.assertEqual(submit_calls, [self.rows[0][1]["business_key"], self.rows[2][1]["business_key"]])

        blocked_current = self.repo.get_task(TENANT, blocked_task["id"])
        self.assertEqual(blocked_current["status"], "NEW")
        self.assertNotIn("lease", blocked_current)
        self.assertEqual(self.repo._attempts.get((TENANT, blocked_task["id"]), []), [])
        self.assertEqual(self.repo._schedules[(TENANT, blocked_task["id"])]["state"], "SCHEDULED")
        events = self.repo.list_work_events(TENANT, self.rows[1][0]["id"])
        self.assertEqual([e["event_type"] for e in events].count("execution.schedule_blocked"), 1)

        # 授權恢復後以原操作鍵派送一次；已送出的兩筆只查原鍵，不重送。
        resumed = ExecutionWorker(InMemoryExecutionStorage(self.repo), self.connector).run_due_schedules(
            TENANT, as_of="2026-12-17T02:02:00Z", holder="resumed", now="2026-12-17T02:02:00Z"
        )
        self.assertIn((blocked_task["id"], "DISPATCH"), [(row["task_id"], row["action"]) for row in resumed])
        self.assertEqual(sorted(submit_calls), sorted(task["business_key"] for _work, task in self.rows))

    def test_direct_dispatch_and_non_authorization_error_still_raise(self) -> None:
        blocked_task = self.rows[1][1]
        direct = ExecutionWorker(_LateAuthorizationFailureStorage(self.repo, blocked_task["id"]), self.connector)
        with self.assertRaises(AuthorizationError):
            direct.dispatch_task(TENANT, blocked_task["id"], holder="direct", now="2026-12-17T02:01:00Z")

        scheduled = ExecutionWorker(_UnexpectedMarkFailureStorage(self.repo, blocked_task["id"]), self.connector)
        with self.assertRaisesRegex(RuntimeError, "must not be swallowed"):
            scheduled.run_due_schedules(
                TENANT, as_of="2026-12-17T02:01:00Z", holder="scheduler", now="2026-12-17T02:01:00Z"
            )
