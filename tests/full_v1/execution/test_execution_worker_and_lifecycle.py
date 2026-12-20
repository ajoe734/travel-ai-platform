"""FV1-EXECUTION 統一執行生命週期單元測試（無 DB，使用 tests/full_v1/execution/memory.py）。

同時相容 python3 -m unittest 與 pytest。
"""
from __future__ import annotations

import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import Pending, Succeeded, Unknown
from services.execution import policy
from services.execution.worker import ExecutionWorker
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository

TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
CASE_ID = {"tenant_id": TENANT, "id": "00000000-0000-4000-8000-000000000001"}
MERCHANT = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-0000000000e1"}
HUMAN_OWNER = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-0000000000e2"}
AI_OWNER = {"actor_kind": "AI_AGENT", "actor_id": "00000000-0000-4000-8000-0000000000a1"}
MERCHANT_TEXT = "新增平日下午 60 分鐘茶席體驗，每人 680 元，最多 6 人，中文導覽。"
NOW = "2026-12-17T01:00:00Z"
EXPIRY = "2026-12-18T01:00:00Z"


def _fields(channels=("WEB", "PARTNER")):
    return {
        "name": "60 分鐘茶席",
        "content": MERCHANT_TEXT,
        "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
        "duration_minutes": 60,
        "capacity": 6,
        "available_times": "平日 14:00",
        "onsite_note": "中文導覽",
        "channels": list(channels),
    }


def _setup_approved_work(channels=("WEB", "PARTNER")):
    repo = InMemoryWorkbenchRepository()
    repo.seed_case(TENANT, CASE_ID["id"], owner_revision=0, owner=AI_OWNER)
    connector = OtaDelayedPublicationMock()
    svc = WorkbenchService(repository=repo, connector=connector)
    work = svc.propose_service_revision(
        TENANT, CASE_ID, MERCHANT, now=NOW, due_at=EXPIRY, merchant_text=MERCHANT_TEXT, fields=_fields(channels)
    )
    svc.submit_missing_input(TENANT, work["id"], now=NOW, asset_ref="asset-1", rights_confirmed=True)
    _, decision = svc.request_decision(TENANT, work["id"], now=NOW, expires_at=EXPIRY)
    work = svc.submit_decision(
        TENANT, decision["id"], now=NOW, selected_option_id="approve",
        if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
    )
    return repo, connector, svc, work


class ExecutionWorkerAndLifecycleTests(unittest.TestCase):
    def test_concurrent_dispatch_executes_external_write_once(self) -> None:
        repo, connector, _svc, work = _setup_approved_work(channels=("WEB",))
        action = next(t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION")
        calls = []
        entered_external = threading.Event()
        release_external = threading.Event()
        orig_submit = connector.submit_publication

        def spy_submit(*args, **kwargs):
            calls.append((repo.active_tx_count, args[1]))
            entered_external.set()
            release_external.wait(timeout=5)
            return orig_submit(*args, **kwargs)

        connector.submit_publication = spy_submit  # type: ignore[method-assign]
        worker = ExecutionWorker(repo.as_execution_storage(), connector)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(worker.dispatch_task, TENANT, action["id"], holder="worker-1", now=NOW)
            self.assertTrue(entered_external.wait(timeout=5))
            # 第二個執行者在第一個執行者進行外部 I/O 期間嘗試派送 -> 必須被 lease 擋下
            res2 = worker.dispatch_task(TENANT, action["id"], holder="worker-2", now=NOW)
            release_external.set()
            res1 = f1.result(timeout=5)

        self.assertEqual(res1["outcome"], "PENDING")
        self.assertEqual(res2["outcome"], "LEASE_CONTENDED")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 0)  # 外部 I/O 不得佔用交易

    def test_crash_after_external_write_reconciles_without_redispatch_and_stale_fence_blocked(self) -> None:
        repo, connector, svc, work = _setup_approved_work(channels=("WEB",))
        action = next(t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION")
        submit_calls = 0
        orig_submit = connector.submit_publication

        def count_submit(*args, **kwargs):
            nonlocal submit_calls
            submit_calls += 1
            return orig_submit(*args, **kwargs)

        connector.submit_publication = count_submit  # type: ignore[method-assign]
        worker = ExecutionWorker(repo.as_execution_storage(), connector, lease_seconds=10)
        with self.assertRaises(RuntimeError):
            worker.dispatch_task(TENANT, action["id"], holder="crashed", now="2026-12-17T01:00:00Z", simulate_crash_after_external=True)

        # 過期前另一個 worker 無法搶 lease；過期後重啟只做唯讀查核，不重送
        contended = worker.reconcile_task(TENANT, action["id"], holder="early", now="2026-12-17T01:00:05Z")
        self.assertEqual(contended["outcome"], "LEASE_CONTENDED")

        connector.advance_review(TENANT, action["business_key"], "LIVE_VERIFIED")
        res = worker.dispatch_task(TENANT, action["id"], holder="recovered", now="2026-12-17T01:00:15Z")
        self.assertEqual(res["outcome"], "SUCCEEDED")
        self.assertEqual(submit_calls, 1)
        self.assertEqual(svc.get_work_status(TENANT, work["id"])["status"], "COMPLETED")

        # 過期 fence 不得覆寫已完成狀態
        stale = worker._commit_observation(
            tenant_id=TENANT, task_id=action["id"], work_id=work["id"],
            attempt_id="att-stale", fence=1,
            result=Pending("x", "t", "PENDING", (), NOW), now="2026-12-17T01:00:20Z", aggregate=True,
        )
        self.assertEqual(stale["outcome"], "STALE_FENCE")
        self.assertEqual(repo.get_task(TENANT, action["id"])["status"], "DONE")

    def test_unknown_only_reconciles_and_deadline_creates_escalation_without_failing(self) -> None:
        repo, connector, svc, work = _setup_approved_work(channels=("WEB",))
        action = next(t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION")
        repo._tasks[(TENANT, action["id"])]["deadline"] = "2026-12-17T02:00:00Z"

        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        res = worker.dispatch_task(
            TENANT, action["id"], holder="w1", now="2026-12-17T01:00:00Z", simulate_response_lost=True
        )
        self.assertEqual(res["outcome"], "UNKNOWN")
        self.assertEqual(res["work"]["status"], "WAITING_EXTERNAL")
        self.assertEqual(res["work"]["waiting_external"]["waiting_reason"], "RESULT_UNKNOWN")
        self.assertEqual(policy.next_step("UNKNOWN"), "RECONCILE")
        attempts = repo.list_attempts_for_work(TENANT, work["id"])[action["id"]]
        self.assertEqual(attempts[-1]["observations"][-1]["transport_result"], "CONNECTION_RESET")
        self.assertEqual(attempts[-1]["observations"][-1]["outcome"], "UNKNOWN")

        escs1 = svc.check_overdue_deadlines(TENANT, now="2026-12-17T03:00:00Z", owner=HUMAN_OWNER)
        escs2 = svc.check_overdue_deadlines(TENANT, now="2026-12-17T03:05:00Z", owner=HUMAN_OWNER)
        self.assertEqual(len(escs1), 1)
        self.assertEqual(escs2, [])  # 冪等不重複建立
        self.assertEqual(repo.get_task(TENANT, action["id"])["status"], "UNKNOWN")
        self.assertEqual(repo.get_work(TENANT, work["id"])["status"], "WAITING_EXTERNAL")

    def test_inbox_dedupe_conflict_stale_and_contradiction(self) -> None:
        repo, connector, svc, work = _setup_approved_work(channels=("WEB",))
        action = next(t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION")
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        worker.dispatch_task(TENANT, action["id"], holder="w1", now="2026-12-17T01:00:00Z")

        # 序列 2 到達，狀態變 DONE 並寫入不可變證據
        r1 = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-1", producer="ota", outcome="CONFIRMED",
            external_ref="ota-ext-1", source_sequence=2, now="2026-12-17T01:05:00Z",
        )
        self.assertTrue(r1["applied"])
        self.assertEqual(r1["work"]["status"], "COMPLETED")
        self.assertEqual(len(repo.list_evidence_for_work(TENANT, work["id"])), 1)

        # 同一 source_event_id + 同 payload 重播 -> DUPLICATE no-op
        r_dup = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-1", producer="ota", outcome="CONFIRMED",
            external_ref="ota-ext-1", source_sequence=2, now="2026-12-17T01:06:00Z",
        )
        self.assertEqual(r_dup["inbox_outcome"], "duplicate")
        self.assertFalse(r_dup["applied"])

        # 同一 source_event_id + 不同 payload -> CONFLICT quarantined
        r_conf = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-1", producer="ota", outcome="REJECTED",
            external_ref="ota-ext-1", source_sequence=2, now="2026-12-17T01:07:00Z",
        )
        self.assertEqual(r_conf["inbox_outcome"], "conflict")
        self.assertEqual(len(repo.list_inbox_conflicts(TENANT)), 1)

        # 亂序舊序列（sequence=1 <= 2）-> STALE
        r_stale = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-old", producer="ota", outcome="PENDING",
            external_ref="ota-ext-1", source_sequence=1, now="2026-12-17T01:08:00Z",
        )
        self.assertEqual(r_stale["classification"], "STALE")

        # 終態後矛盾終態事件 -> CONTRADICTION（不回退 DONE，建立 Escalation）
        r_contra = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-contra", producer="ota", outcome="FAILED",
            external_ref="ota-ext-1", source_sequence=3, now="2026-12-17T01:09:00Z",
            escalation_owner=HUMAN_OWNER,
        )
        self.assertEqual(r_contra["classification"], "CONTRADICTION")
        self.assertTrue(r_contra["escalation_created"])
        self.assertEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")
        self.assertEqual(len(repo.list_evidence_for_work(TENANT, work["id"])), 1)

    def test_stop_cancels_only_unsent_and_keeps_dispatched_for_reconcile(self) -> None:
        repo, connector, svc, work = _setup_approved_work(channels=("WEB", "PARTNER"))
        tasks = [t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION"]
        web = next(t for t in tasks if t["request_snapshot"]["channel"] == "WEB")
        partner = next(t for t in tasks if t["request_snapshot"]["channel"] == "PARTNER")

        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        worker.dispatch_task(TENANT, web["id"], holder="w1", now=NOW)
        stopped = svc.stop_work(TENANT, work["id"], reason="商家取消", now="2026-12-17T01:02:00Z")
        self.assertEqual(stopped["cancelled"], [partner["id"]])
        self.assertEqual(stopped["reconcile"], [web["id"]])
        self.assertEqual(stopped["work"]["status"], "WAITING_EXTERNAL")

        # 已送出的 WEB 仍可查核完成 -> PARTIAL（因 PARTNER 已 CANCELLED）
        connector.advance_review(TENANT, web["business_key"], "LIVE_VERIFIED")
        final = svc.run_worker_tick(TENANT, work["id"], now="2026-12-17T01:05:00Z")
        self.assertEqual(final["status"], "PARTIAL")

    def test_atomic_takeover_and_return_to_ai_reread_outside_tx(self) -> None:
        repo, connector, svc, work = _setup_approved_work(channels=("WEB", "PARTNER"))
        tasks = [t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION"]
        web = next(t for t in tasks if t["request_snapshot"]["channel"] == "WEB")
        partner = next(t for t in tasks if t["request_snapshot"]["channel"] == "PARTNER")
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        worker.dispatch_task(TENANT, web["id"], holder="w1", now=NOW)

        self.assertTrue(svc.assert_ai_reply_allowed(TENANT, case_id=CASE_ID["id"], request_owner_revision=0))
        taken = svc.take_over(
            TENANT, case_id=CASE_ID["id"], work_id=work["id"], new_owner=HUMAN_OWNER,
            reason="商家親自處理 PARTNER", now="2026-12-17T01:02:00Z",
            at_takeover_snapshot={"price": "68000", "note": "orig"},
        )
        self.assertEqual(taken["owner_revision"], 1)
        self.assertEqual(taken["scopes"], ("REPLY", "EXECUTION"))
        self.assertEqual(taken["cancelled"], [partner["id"]])
        self.assertEqual(taken["reconcile"], [web["id"]])
        self.assertEqual(taken["work"]["waiting_external"]["responsible"], HUMAN_OWNER)
        # 舊 AI 回合被拒絕
        self.assertFalse(svc.assert_ai_reply_allowed(TENANT, case_id=CASE_ID["id"], request_owner_revision=0))

        # 交還時在交易外重讀來源，保留人工改過的 price，AI 只補未改的 note
        tx_during_read: list[int] = []

        def reread_source():
            tx_during_read.append(repo.active_tx_count)
            return {"price": "72000", "note": "orig"}

        returned = svc.return_to_ai(
            TENANT, case_id=CASE_ID["id"], work_id=work["id"], ai_owner=AI_OWNER,
            source_reader=reread_source, ai_proposal={"price": "68000", "note": "updated"},
            now="2026-12-17T01:10:00Z",
        )
        self.assertEqual(tx_during_read, [0])
        self.assertEqual(returned["owner_revision"], 2)
        self.assertTrue(returned["reread_required"])
        self.assertEqual(returned["conflicts"], ("price",))
        self.assertEqual(returned["merged"], {"price": "72000", "note": "updated"})
        self.assertTrue(svc.assert_ai_reply_allowed(TENANT, case_id=CASE_ID["id"], request_owner_revision=2))

    def test_schedule_revalidation_and_missing_evidence_or_notification_blocks_completion(self) -> None:
        repo, connector, svc, work = _setup_approved_work(channels=("WEB",))
        action = next(t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION")
        repo.seed_schedule(TENANT, work_id=work["id"], task_id=action["id"], due_at="2026-12-17T02:00:00Z")

        # 授權失效 -> BLOCK（不可派送）
        repo.set_schedule_auth(TENANT, work["id"], authorization_valid=False)
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        blocked = worker.run_due_schedules(TENANT, as_of="2026-12-17T02:01:00Z", holder="sched", now="2026-12-17T02:01:00Z")
        self.assertEqual(blocked[0]["action"], "BLOCK")
        self.assertEqual(repo.get_task(TENANT, action["id"])["status"], "NEW")

        # 恢復授權並加掛必要通知責任 -> 派送並讀回後，通知未送達不得結案
        repo.set_schedule_auth(TENANT, work["id"], authorization_valid=True)
        repo.seed_obligation(TENANT, work["id"], {
            "id": "notif-1", "status": "ACCEPTED", "label": "notification:voucher", "required": True
        })
        ran = worker.run_due_schedules(TENANT, as_of="2026-12-17T02:02:00Z", holder="sched", now="2026-12-17T02:02:00Z")
        self.assertEqual(ran[0]["action"], "DISPATCH")

        connector.advance_review(TENANT, action["business_key"], "LIVE_VERIFIED")
        waiting_notif = svc.run_worker_tick(TENANT, work["id"], now="2026-12-17T02:03:00Z")
        self.assertEqual(waiting_notif["status"], "WAITING_EXTERNAL")

        # 通知送達後，重新彙整才 COMPLETED
        repo.fulfill_obligation(TENANT, work["id"], "notif-1")
        with repo.as_execution_storage().short_tx(TENANT) as conn:
            completed = repo.as_execution_storage().aggregate_work(conn, tenant_id=TENANT, work_id=work["id"], now="2026-12-17T02:04:00Z")
        self.assertEqual(completed["status"], "COMPLETED")

    def test_missing_completion_evidence_prevents_completed(self) -> None:
        repo, _connector, _svc, work = _setup_approved_work(channels=("WEB",))
        action = next(t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION")
        # 模擬任務狀態標 DONE 但沒有 CompletionEvidence（SD-W-10）
        repo._tasks[(TENANT, action["id"])]["status"] = "DONE"
        with repo.as_execution_storage().short_tx(TENANT) as conn:
            agg_work = repo.as_execution_storage().aggregate_work(conn, tenant_id=TENANT, work_id=work["id"], now=NOW)
        self.assertEqual(agg_work["status"], "VERIFYING")
        self.assertNotEqual(agg_work["status"], "COMPLETED")

    def test_undue_next_run_at_not_dispatched_until_due(self) -> None:
        """Finding 1 回歸：未到期 ACTION 不得由 run_worker_tick 或 dispatch_task 送出，到期後才送出一次。"""
        repo, connector, svc, work = _setup_approved_work(channels=("WEB",))
        action = next(t for t in repo._tasks.values() if t["kind"] == "ACTION")
        future_due = "2099-01-01T00:00:00+00:00"
        action["next_run_at"] = future_due

        calls: list[str] = []
        orig_submit = connector.submit_publication

        def spy_submit(*args, **kwargs):
            calls.append(args[1])
            return orig_submit(*args, **kwargs)

        connector.submit_publication = spy_submit  # type: ignore[method-assign]

        # 一般 tick 未到期不送出，Work 與 Task 維持原狀態
        work_before = svc.run_worker_tick(TENANT, work["id"], NOW)
        self.assertEqual(calls, [])
        self.assertEqual(repo.get_task(TENANT, action["id"])["status"], "NEW")
        self.assertEqual(work_before["status"], "RUNNING")

        # 直接 dispatch_task 未到期亦攔截為 NOT_DUE
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        direct = worker.dispatch_task(TENANT, action["id"], holder="w1", now=NOW)
        self.assertEqual(direct["outcome"], "NOT_DUE")
        self.assertEqual(calls, [])
        self.assertEqual(repo.get_task(TENANT, action["id"])["status"], "NEW")

        # 到期後才合法送出一次
        work_after = svc.run_worker_tick(TENANT, work["id"], future_due)
        self.assertEqual(calls, [action["business_key"]])
        self.assertEqual(repo.get_task(TENANT, action["id"])["status"], "WAITING")
        self.assertEqual(work_after["status"], "WAITING_EXTERNAL")

    def test_undue_schedule_and_stale_source_blocked_on_regular_tick_while_sent_reconciles(self) -> None:
        """Finding 1 回歸：一般 tick 與 dispatch_task 也必須尊重 operation_schedule 到期與來源版本；已送出只查核。"""
        repo, connector, svc, work = _setup_approved_work(channels=("WEB", "PARTNER"))
        tasks = repo.list_tasks_for_work(TENANT, work["id"])
        web = next(t for t in tasks if t["kind"] == "ACTION" and t["request_snapshot"]["channel"] == "WEB")
        partner = next(t for t in tasks if t["kind"] == "ACTION" and t["request_snapshot"]["channel"] == "PARTNER")

        submit_calls: list[str] = []
        reconcile_calls: list[str] = []
        orig_submit = connector.submit_publication
        orig_reconcile = connector.reconcile

        def spy_submit(*args, **kwargs):
            submit_calls.append(args[1])
            return orig_submit(*args, **kwargs)

        def spy_reconcile(*args, **kwargs):
            reconcile_calls.append(args[1])
            return orig_reconcile(*args, **kwargs)

        connector.submit_publication = spy_submit  # type: ignore[method-assign]
        connector.reconcile = spy_reconcile  # type: ignore[method-assign]

        # WEB 先正常送出，PARTNER 排程在未來
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        worker.dispatch_task(TENANT, web["id"], holder="w1", now=NOW, aggregate=False)
        repo.seed_schedule(TENANT, work_id=work["id"], task_id=partner["id"], due_at="2099-01-01T00:00:00+00:00")

        svc.run_worker_tick(TENANT, work["id"], now="2026-12-17T01:02:00Z")
        self.assertEqual(submit_calls, [web["business_key"]])
        self.assertEqual(reconcile_calls, [web["business_key"]])
        self.assertEqual(repo.get_task(TENANT, partner["id"])["status"], "NEW")

        # 排程到期但來源已改版 -> 仍不得送出（REASSESS）
        repo.seed_schedule(
            TENANT,
            work_id=work["id"],
            task_id=partner["id"],
            due_at="2026-12-17T01:03:00Z",
            source_revision_current=False,
        )
        res = worker.dispatch_task(TENANT, partner["id"], holder="w1", now="2026-12-17T01:04:00Z")
        self.assertEqual(res["action"], "REASSESS")
        self.assertEqual(submit_calls, [web["business_key"]])
        self.assertEqual(repo.get_task(TENANT, partner["id"])["status"], "NEW")

    def test_missing_auth_or_capability_and_cross_account_evidence_block_dispatch(self) -> None:
        """Finding 2 回歸：缺授權、缺能力證據、雙帳號撤回皆阻擋派送。"""
        from services.authorization.errors import AuthorizationError

        repo, connector, _svc, work = _setup_approved_work(channels=("WEB",))
        action = next(t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION")
        calls: list[str] = []
        orig_submit = connector.submit_publication
        connector.submit_publication = lambda *a, **kw: (calls.append(a[1]), orig_submit(*a, **kw))[1]  # type: ignore[method-assign]
        worker = ExecutionWorker(repo.as_execution_storage(), connector)

        # 1) 缺 execution_authorization_id -> 拒絕
        saved_auth = repo._works[(TENANT, work["id"])].pop("authority_context")
        with self.assertRaises(AuthorizationError):
            worker.dispatch_task(TENANT, action["id"], holder="w1", now=NOW)
        self.assertEqual(calls, [])
        repo._works[(TENANT, work["id"])]["authority_context"] = saved_auth

        # 2) 缺 capability_evidence -> 拒絕
        repo.clear_capabilities(TENANT)
        blocked_missing = worker.dispatch_task(TENANT, action["id"], holder="w1", now=NOW)
        self.assertEqual(blocked_missing["outcome"], "BLOCKED_CAPABILITY")
        self.assertEqual(calls, [])

        # 3) 帳號 A 已撤回同意，帳號 B 較新 GRANTED -> 不可放行 A
        acc_a = action["request_snapshot"]["account"]
        acc_b = "00000000-0000-4000-8000-0000000000bb"
        repo.seed_capability(TENANT, account_id=acc_a, operation="publication.update", checked_at="2026-12-17T00:00:00Z", merchant_consent="GRANTED")
        repo.seed_capability(TENANT, account_id=acc_a, operation="publication.update", checked_at="2026-12-17T00:30:00Z", merchant_consent="WITHDRAWN")
        repo.seed_capability(TENANT, account_id=acc_b, operation="publication.update", checked_at="2026-12-17T00:45:00Z", merchant_consent="GRANTED")
        blocked_a = worker.dispatch_task(TENANT, action["id"], holder="w1", now=NOW)
        self.assertEqual(blocked_a["outcome"], "BLOCKED_CAPABILITY")
        self.assertEqual(calls, [])

        # 4) 帳號 A 恢復較新 GRANTED 後才可送出
        repo.seed_capability(TENANT, account_id=acc_a, operation="publication.update", checked_at="2026-12-17T00:50:00Z", merchant_consent="GRANTED")
        ok = worker.dispatch_task(TENANT, action["id"], holder="w1", now=NOW)
        self.assertEqual(ok["outcome"], "PENDING")
        self.assertEqual(calls, [action["business_key"]])


if __name__ == "__main__":
    unittest.main()
