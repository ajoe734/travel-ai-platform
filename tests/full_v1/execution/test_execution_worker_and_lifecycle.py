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

        # 0) 缺值／錯帳號／錯環境／錯版／非上架狀態的 CONFIRMED 不可結案（保留查核、0 證據）
        r_missing = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-missing", producer="ota", outcome="CONFIRMED",
            external_ref=None, source_sequence=1, now="2026-12-17T01:02:00Z",
        )
        self.assertFalse(r_missing["applied"])
        self.assertEqual(r_missing["classification"], "NEEDS_VERIFICATION")
        self.assertIn("MISSING_EXTERNAL_REF", r_missing["verification_reasons"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])
        self.assertNotEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")

        # 缺值事件重播 -> DUPLICATE，仍不得結案
        r_missing_dup = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-missing", producer="ota", outcome="CONFIRMED",
            external_ref=None, source_sequence=1, now="2026-12-17T01:02:30Z",
        )
        self.assertEqual(r_missing_dup["inbox_outcome"], "duplicate")
        self.assertFalse(r_missing_dup["applied"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])

        # 錯帳號 / 錯版 / 非上架狀態 -> NEEDS_VERIFICATION，0 證據，且不污染 source_sequence
        r_bad_acc = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-bad-acc", producer="ota", outcome="CONFIRMED",
            connector_account_id="wrong-account", environment="SANDBOX",
            external_ref="ota-ext-1", source_revision="1", observed_sales_state="LIVE_VERIFIED",
            channel="WEB", source_sequence=99, now="2026-12-17T01:03:00Z",
        )
        self.assertEqual(r_bad_acc["classification"], "NEEDS_VERIFICATION")
        self.assertIn("SOURCE_ACCOUNT_MISMATCH", r_bad_acc["verification_reasons"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])

        r_bad_ver = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-bad-ver", producer="ota", outcome="CONFIRMED",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref="ota-ext-1", source_revision="999", observed_sales_state="LIVE_VERIFIED",
            channel="WEB", source_sequence=2, now="2026-12-17T01:03:30Z",
        )
        self.assertEqual(r_bad_ver["classification"], "NEEDS_VERIFICATION")
        self.assertIn("SOURCE_REVISION_MISMATCH", r_bad_ver["verification_reasons"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])

        r_not_live = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-not-live", producer="ota", outcome="CONFIRMED",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref="ota-ext-1", source_revision="1", observed_sales_state="SUBMITTED",
            channel="WEB", source_sequence=2, now="2026-12-17T01:04:00Z",
        )
        self.assertEqual(r_not_live["classification"], "NEEDS_VERIFICATION")
        self.assertIn("MISSING_OR_INVALID_SALES_STATE", r_not_live["verification_reasons"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])

        # 無效 listing_id 型別（空物件、陣列、布林，含高序號 99）-> NEEDS_VERIFICATION、0 證據、不推進序號
        for idx, bad_id in enumerate(({}, [], True, False)):
            r_bad_id = svc.process_inbound_event(
                tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
                source_event_id=f"evt-bad-id-{idx}", producer="ota", outcome="CONFIRMED",
                connector_account_id="mock-ota-account", environment="SANDBOX",
                external_ref=None, source_revision="1", observed_sales_state="LIVE_VERIFIED",
                observed_payload={"listing_id": bad_id},
                channel="WEB", source_sequence=99, now=f"2026-12-17T01:04:{10 + idx:02d}Z",
            )
            self.assertFalse(r_bad_id["applied"])
            self.assertEqual(r_bad_id["classification"], "NEEDS_VERIFICATION")
            self.assertIn("INVALID_LISTING_ID", r_bad_id["verification_reasons"])
            self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])
            self.assertNotEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")

        # 無關 external_ref -> NEEDS_VERIFICATION，0 證據，不推進序號
        dispatched_ref = connector._backend[(TENANT, action["business_key"])].external_reference
        r_unrel = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-unrelated-ref", producer="ota", outcome="CONFIRMED",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref="ota-ext-unrelated", source_revision="1",
            observed_sales_state="LIVE_VERIFIED", channel="WEB",
            source_sequence=99, now="2026-12-17T01:04:50Z",
        )
        self.assertFalse(r_unrel["applied"])
        self.assertEqual(r_unrel["classification"], "NEEDS_VERIFICATION")
        self.assertIn("OPERATION_CORRELATION_MISMATCH", r_unrel["verification_reasons"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])

        # 序列 2 合法讀回到達 -> DONE 並寫入不可變證據（未被錯帳號/無關 ref sequence=99 阻塞）
        valid_kwargs = dict(
            tenant_id=TENANT, task_id=action["id"], source_event_id="evt-1",
            producer="ota", outcome="CONFIRMED", connector_account_id="mock-ota-account",
            environment="SANDBOX", external_ref=dispatched_ref, source_revision="1",
            observed_sales_state="LIVE_VERIFIED", channel="WEB", source_sequence=2,
        )
        r1 = svc.process_inbound_event(event_id=str(uuid.uuid4()), now="2026-12-17T01:05:00Z", **valid_kwargs)
        self.assertTrue(r1["applied"])
        self.assertEqual(r1["work"]["status"], "COMPLETED")
        evs = repo.list_evidence_for_work(TENANT, work["id"])
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["source_account"], "mock-ota-account")
        self.assertEqual(evs[0]["external_ref"], dispatched_ref)
        self.assertEqual(evs[0]["source_revision"], "1")

        # 同一 source_event_id + 同 payload 重播 -> DUPLICATE no-op
        r_dup = svc.process_inbound_event(event_id=str(uuid.uuid4()), now="2026-12-17T01:06:00Z", **valid_kwargs)
        self.assertEqual(r_dup["inbox_outcome"], "duplicate")
        self.assertFalse(r_dup["applied"])

        # 同一 source_event_id + 不同 payload -> CONFLICT quarantined
        r_conf = svc.process_inbound_event(
            event_id=str(uuid.uuid4()), now="2026-12-17T01:07:00Z",
            **{**valid_kwargs, "outcome": "REJECTED"},
        )
        self.assertEqual(r_conf["inbox_outcome"], "conflict")
        self.assertEqual(len(repo.list_inbox_conflicts(TENANT)), 1)

        # 亂序舊序列（sequence=1 <= 2）-> STALE
        r_stale = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-old", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=dispatched_ref, source_sequence=1, now="2026-12-17T01:08:00Z",
        )
        self.assertEqual(r_stale["classification"], "STALE")

        # 終態後矛盾終態事件 -> CONTRADICTION（不回退 DONE，建立 Escalation）
        r_contra = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-contra", producer="ota", outcome="FAILED",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=dispatched_ref, source_sequence=3, now="2026-12-17T01:09:00Z",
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

    def test_connector_binding_rejects_mismatched_account_env_version_and_routes_correctly(self) -> None:
        """Finding 1 回歸（77264aee 獨審）：實際 connector 錯帳號、錯環境、錯版本在消耗授權與 claim 前拒絕，重啟查核同綁。"""
        from connectors.mocks.account import MockAccount

        # 1) Codex 最小重現：批准 mock-ota-account，實際 account-B -> 0 寫入、action=BLOCK、任務維持 NEW
        repo, correct_connector, _svc, work = _setup_approved_work(("WEB",))
        t = next(x for x in repo.list_tasks_for_work(TENANT, work["id"]) if x["kind"] == "ACTION")
        wrong_b = OtaDelayedPublicationMock(account=MockAccount(TENANT, "account-B", NOW))

        # 1a) 移除 dispatcher=/reconciler= 替代 I/O 入口（011997a 獨審 Finding 1）
        with self.assertRaises(TypeError):
            ExecutionWorker(
                repo.as_execution_storage(),
                correct_connector,
                dispatcher=lambda task, now: wrong_b.submit_publication(TENANT, task["business_key"], "WEB", "1", now),
            )
        with self.assertRaises(TypeError):
            ExecutionWorker(
                repo.as_execution_storage(),
                correct_connector,
                reconciler=lambda task, token, now: wrong_b.reconcile(TENANT, task["business_key"], token, now),
            )
        self.assertEqual(len(correct_connector._backend), 0)
        self.assertEqual(len(wrong_b._backend), 0)
        self.assertEqual(repo.list_attempts_for_work(TENANT, work["id"])[t["id"]], [])

        blocked = ExecutionWorker(repo.as_execution_storage(), wrong_b).dispatch_task(
            TENANT, t["id"], holder="wrong-worker", now=NOW
        )
        self.assertEqual(blocked["action"], "BLOCK")
        self.assertEqual(blocked["outcome"], "CONNECTOR_MISMATCH")
        self.assertIn("CONNECTOR_ACCOUNT_MISMATCH", blocked["reasons"])
        self.assertEqual(len(wrong_b._backend), 0)
        self.assertEqual(repo.get_task(TENANT, t["id"])["status"], "NEW")
        self.assertEqual(repo.list_attempts_for_work(TENANT, work["id"])[t["id"]], [])

        # 1b) connector_resolver 錯路由至 B 亦在消耗授權與 claim 前拒絕（B 零 I/O）
        bad_routed = ExecutionWorker(
            repo.as_execution_storage(),
            correct_connector,
            connector_resolver=lambda _ten, _task: wrong_b,
        )
        blocked_res = bad_routed.dispatch_task(TENANT, t["id"], holder="bad-router", now=NOW)
        self.assertEqual(blocked_res["action"], "BLOCK")
        self.assertEqual(blocked_res["outcome"], "CONNECTOR_MISMATCH")
        self.assertIn("CONNECTOR_ACCOUNT_MISMATCH", blocked_res["reasons"])
        self.assertEqual(len(wrong_b._backend), 0)
        self.assertEqual(repo.get_task(TENANT, t["id"])["status"], "NEW")
        self.assertEqual(repo.list_attempts_for_work(TENANT, work["id"])[t["id"]], [])
        self.assertIsNone(repo.get_task(TENANT, t["id"]).get("authorization_use_id"))

        # 2) 使用 connector_resolver 動態路由至正確帳號；未知帳號仍被拒
        routed = ExecutionWorker(
            repo.as_execution_storage(),
            wrong_b,
            connector_resolver=lambda _ten, task: (
                correct_connector if task["request_snapshot"].get("account") == "mock-ota-account" else None
            ),
        )
        res = routed.dispatch_task(TENANT, t["id"], holder="router", now=NOW)
        self.assertEqual(res["outcome"], "PENDING")
        self.assertEqual(len(wrong_b._backend), 0)
        self.assertEqual(len(correct_connector._backend), 1)

        # 3) 重啟查核綁定錯帳號、錯環境、錯契約版、錯 API 版皆拒絕且不增加 attempt
        attempts_before = len(repo.list_attempts_for_work(TENANT, work["id"])[t["id"]])
        repo2 = InMemoryWorkbenchRepository()
        repo2.seed_case(TENANT, CASE_ID["id"], owner_revision=0, owner=AI_OWNER)
        repo2.seed_tenant_environment(TENANT, "TEST")
        acct_ok = MockAccount(
            TENANT, "acct-ok", NOW,
            contract_version="service-revision-publication-v1", environment="test", api_product_version="mock-v1",
        )
        conn_ok = OtaDelayedPublicationMock(account=acct_ok)
        svc2 = WorkbenchService(repository=repo2, connector=conn_ok)
        w2 = svc2.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now=NOW, due_at=EXPIRY, merchant_text=MERCHANT_TEXT, fields=_fields(("WEB",))
        )
        svc2.submit_missing_input(TENANT, w2["id"], now=NOW, asset_ref="asset-1", rights_confirmed=True)
        _, d2 = svc2.request_decision(TENANT, w2["id"], now=NOW, expires_at=EXPIRY)
        w2 = svc2.submit_decision(
            TENANT, d2["id"], now=NOW, selected_option_id="approve",
            if_match_revision=d2["revision"], if_match_payload_hash=d2["payload_hash"],
        )
        t2 = next(x for x in repo2.list_tasks_for_work(TENANT, w2["id"]) if x["kind"] == "ACTION")
        worker_ok = ExecutionWorker(repo2.as_execution_storage(), conn_ok)
        self.assertEqual(worker_ok.dispatch_task(TENANT, t2["id"], holder="w-ok", now=NOW)["outcome"], "PENDING")
        att_after_dispatch = len(repo2.list_attempts_for_work(TENANT, w2["id"])[t2["id"]])

        mismatches = [
            ("CONNECTOR_ACCOUNT_MISMATCH", MockAccount(TENANT, "acct-other", NOW, contract_version="service-revision-publication-v1", environment="test", api_product_version="mock-v1")),
            ("CONNECTOR_ENVIRONMENT_MISMATCH", MockAccount(TENANT, "acct-ok", NOW, contract_version="service-revision-publication-v1", environment="sandbox", api_product_version="mock-v1")),
            ("CONNECTOR_CONTRACT_VERSION_MISMATCH", MockAccount(TENANT, "acct-ok", NOW, contract_version="wrong-v99", environment="test", api_product_version="mock-v1")),
            ("CONNECTOR_API_VERSION_MISMATCH", MockAccount(TENANT, "acct-ok", NOW, contract_version="service-revision-publication-v1", environment="test", api_product_version="mock-v2")),
        ]
        for expected_reason, bad_acct in mismatches:
            bad_conn = OtaDelayedPublicationMock(account=bad_acct)
            bad_worker = ExecutionWorker(repo2.as_execution_storage(), bad_conn)
            r_rec = bad_worker.reconcile_task(TENANT, t2["id"], holder="bad", now="2026-12-17T01:02:00Z")
            self.assertEqual(r_rec["action"], "BLOCK")
            self.assertIn(expected_reason, r_rec["reasons"])
            r_disp = bad_worker.dispatch_task(TENANT, t2["id"], holder="bad", now="2026-12-17T01:02:00Z")
            self.assertEqual(r_disp["action"], "BLOCK")
            self.assertIn(expected_reason, r_disp["reasons"])
            # 經 connector_resolver 錯路由亦在查核前拒絕
            bad_router = ExecutionWorker(
                repo2.as_execution_storage(), conn_ok, connector_resolver=lambda _t, _tk, bc=bad_conn: bc
            )
            r_rr = bad_router.reconcile_task(TENANT, t2["id"], holder="bad-router", now="2026-12-17T01:02:30Z")
            self.assertEqual(r_rr["action"], "BLOCK")
            self.assertIn(expected_reason, r_rr["reasons"])
            self.assertEqual(len(bad_conn._backend), 0)
        self.assertEqual(len(repo2.list_attempts_for_work(TENANT, w2["id"])[t2["id"]]), att_after_dispatch)
        self.assertEqual(attempts_before, 1)

        # 合法同帳號、同環境、同版本重啟查核一次完成
        conn_ok.advance_review(TENANT, t2["business_key"], "LIVE_VERIFIED")
        restarted_ok = ExecutionWorker(repo2.as_execution_storage(), conn_ok)
        done = restarted_ok.reconcile_task(TENANT, t2["id"], holder="w-ok-2", now="2026-12-17T01:05:00Z")
        self.assertEqual(done["outcome"], "SUCCEEDED")
        self.assertEqual(done["work"]["status"], "COMPLETED")

    def test_invalid_completion_evidence_keeps_work_verifying(self) -> None:
        """Finding 2 回歸：即使 task 標 DONE，若證據缺值、錯帳號、錯版或偽造 inbox ref 皆不得 COMPLETED。"""
        repo, _connector, _svc, work = _setup_approved_work(("WEB",))
        action = next(t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION")
        repo._tasks[(TENANT, action["id"])]["status"] = "DONE"
        bad_ev = {
            "tenant_id": TENANT,
            "id": str(uuid.uuid4()),
            "work_id": {"tenant_id": TENANT, "id": work["id"]},
            "task_id": {"tenant_id": TENANT, "id": action["id"]},
            "evidence_type": "CHANNEL_PUBLICATION_READBACK",
            "source_account": "wrong-account",
            "environment": "SANDBOX",
            "external_ref": "inbox:fake",
            "source_revision": "999",
            "observed_at": NOW,
            "verified_at": NOW,
            "payload_hash": "a" * 64,
            "verifier_version": "v1",
        }
        repo._evidence[(TENANT, work["id"])] = [bad_ev]
        with repo.as_execution_storage().short_tx(TENANT) as conn:
            still_verifying = repo.as_execution_storage().aggregate_work(conn, tenant_id=TENANT, work_id=work["id"], now=NOW)
        self.assertEqual(still_verifying["status"], "VERIFYING")

        repo._evidence[(TENANT, work["id"])] = [{
            **bad_ev,
            "id": str(uuid.uuid4()),
            "source_account": "mock-ota-account",
            "external_ref": "ota-real-listing-1",
            "source_revision": "1",
        }]
        with repo.as_execution_storage().short_tx(TENANT) as conn:
            done = repo.as_execution_storage().aggregate_work(conn, tenant_id=TENANT, work_id=work["id"], now=NOW)
        self.assertEqual(done["status"], "COMPLETED")

    def test_worker_commit_rejects_invalid_external_id_and_inbound_notification_requires_positive_status(self) -> None:
        """Findings 2 & 3 回歸：worker 回執無效 ID 維持 VERIFYING；通知入站正向驗證 DELIVERED / ACCEPTED。"""
        from connectors.types import Succeeded

        repo, connector, svc, work = _setup_approved_work(("WEB",))
        action = next(t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION")
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        orig_submit = connector.submit_publication

        # Worker receives Succeeded with "{}" external_reference -> VERIFYING, 0 evidence
        connector.submit_publication = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
            external_reference="{}",
            data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
            evidence_refs=("ev-1",),
            observed_at=NOW,
            source_revision="1",
        )
        r_bad_ext = worker.dispatch_task(TENANT, action["id"], holder="w1", now=NOW)
        self.assertEqual(r_bad_ext["outcome"], "PENDING")
        self.assertEqual(r_bad_ext["task"]["status"], "VERIFYING")
        self.assertIsNone(r_bad_ext["evidence"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])
        self.assertNotEqual(r_bad_ext["work"]["status"], "COMPLETED")

        # Worker reconcile receives invalid payload listing_id={} -> still VERIFYING, 0 evidence
        connector.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
            external_reference="ota-real-1",
            data={"listing_id": {}, "observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
            evidence_refs=("ev-2",),
            observed_at=NOW,
            source_revision="1",
        )
        r_bad_lst = worker.reconcile_task(TENANT, action["id"], holder="w2", now="2026-12-17T01:02:00Z")
        self.assertEqual(r_bad_lst["task"]["status"], "VERIFYING")
        self.assertIsNone(r_bad_lst["evidence"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])

        # Valid inbound listing_id in observed_payload (external_ref=None) with bound reconciliation_token completes cleanly
        r_ok = svc.process_inbound_event(
            tenant_id=TENANT, task_id=action["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-valid-payload-id", producer="ota", outcome="CONFIRMED",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=None, reconciliation_token=connector._token(TENANT, action["business_key"]),
            source_revision="1", observed_sales_state="LIVE_VERIFIED",
            observed_payload={"listing_id": "ota-real-1"}, channel="WEB",
            source_sequence=2, now="2026-12-17T01:03:00Z",
        )
        self.assertTrue(r_ok["applied"])
        self.assertEqual(r_ok["work"]["status"], "COMPLETED")
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"])[0]["external_ref"], "ota-real-1")
        connector.submit_publication = orig_submit  # type: ignore[method-assign]

        # Notification tasks: DELIVERED vs ACCEPTED positive verification via inbound event path
        for req_mode, rejected_payloads, accepted_status, exp_ev_type in (
            (
                "DELIVERED",
                [{}, {"delivery_status": "UNDELIVERED"}, {"delivery_status": "ACCEPTED"}, {"delivery_status": "BOGUS"}],
                "DELIVERED",
                "NOTIFICATION_DELIVERED",
            ),
            (
                "ACCEPTED",
                [{}, {"delivery_status": "UNDELIVERED"}, {"delivery_status": "QUEUED"}, {"delivery_status": "BOGUS"}],
                "ACCEPTED",
                "NOTIFICATION_ACCEPTED",
            ),
        ):
            n_repo, _n_conn, n_svc, n_work = _setup_approved_work(("WEB",))
            n_task = next(t for t in n_repo.list_tasks_for_work(TENANT, n_work["id"]) if t["kind"] == "ACTION")
            with n_repo._lock:
                nt = n_repo._tasks[(TENANT, n_task["id"])]
                nt["operation"] = "notification.send"
                nt["postcondition"] = {"delivery_requirement": req_mode}
                nt["status"] = "WAITING"
            for idx, payload in enumerate(rejected_payloads):
                rr = n_svc.process_inbound_event(
                    tenant_id=TENANT, task_id=n_task["id"], event_id=str(uuid.uuid4()),
                    source_event_id=f"n-{req_mode}-bad-{idx}", producer="notifier", outcome="SUCCEEDED",
                    connector_account_id="mock-ota-account", environment="SANDBOX",
                    external_ref="msg-1", source_revision="1", observed_payload=payload,
                    source_sequence=50, now=f"2026-12-17T01:0{idx}:00Z",
                )
                self.assertFalse(rr["applied"])
                self.assertEqual(rr["classification"], "NEEDS_VERIFICATION")
                self.assertEqual(n_repo.list_evidence_for_work(TENANT, n_work["id"]), [])
                self.assertNotEqual(n_repo.get_work(TENANT, n_work["id"])["status"], "COMPLETED")

            r_acc = n_svc.process_inbound_event(
                tenant_id=TENANT, task_id=n_task["id"], event_id=str(uuid.uuid4()),
                source_event_id=f"n-{req_mode}-ok", producer="notifier", outcome="SUCCEEDED",
                connector_account_id="mock-ota-account", environment="SANDBOX",
                external_ref="msg-1", source_revision="1",
                observed_payload={"delivery_status": accepted_status},
                source_sequence=2, now="2026-12-17T01:09:00Z",
            )
            self.assertTrue(r_acc["applied"])
            self.assertEqual(r_acc["work"]["status"], "COMPLETED")
            evs = n_repo.list_evidence_for_work(TENANT, n_work["id"])
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0]["evidence_type"], exp_ev_type)

    def test_cross_channel_and_missing_channel_receipts_rejected_while_mapping_passes(self) -> None:
        """ed6b5866 Finding 1 回歸：跨渠道回執、外層遮蔽內層、缺渠道皆拒；合法 submission->listing 映射通過。"""
        repo, connector, svc, work = _setup_approved_work(("WEB", "PARTNER"))
        actions = [t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION"]
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        for t in actions:
            res = worker.dispatch_task(TENANT, t["id"], holder="w", now=NOW)
            self.assertEqual(res["outcome"], "PENDING")
        refs = {v.channel: v.external_reference for v in connector._backend.values()}
        by_ch = {t["request_snapshot"]["channel"]: t for t in actions}
        web_t, partner_t = by_ch["WEB"], by_ch["PARTNER"]

        # 1) PARTNER receives WEB ref + outer channel=PARTNER masking inner payload.channel=WEB (high seq 50)
        r_cross = svc.process_inbound_event(
            tenant_id=TENANT, task_id=partner_t["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-cross-partner", producer="ota", environment="SANDBOX",
            connector_account_id="mock-ota-account", source_sequence=50,
            now="2026-12-17T01:05:00Z", outcome="CONFIRMED", source_revision="1",
            observed_sales_state="LIVE_VERIFIED", channel="PARTNER",
            observed_payload={"channel": "WEB", "observed_sales_state": "LIVE_VERIFIED"},
            external_ref=refs["WEB"],
        )
        self.assertFalse(r_cross["applied"])
        self.assertEqual(r_cross["classification"], "NEEDS_VERIFICATION")
        self.assertIn("EXTERNAL_REF_MISMATCH", r_cross["verification_reasons"])
        self.assertIn("OPERATION_CORRELATION_MISMATCH", r_cross["verification_reasons"])
        self.assertIn("CHANNEL_MISMATCH", r_cross["verification_reasons"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])
        self.assertNotEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")

        # 2) Omitting channel & payload on both tasks with WEB ref -> both NEEDS_VERIFICATION, 0 evidence
        for ch, t in by_ch.items():
            r_omitted = svc.process_inbound_event(
                tenant_id=TENANT, task_id=t["id"], event_id=str(uuid.uuid4()),
                source_event_id=f"evt-omit-{ch}", producer="ota", environment="SANDBOX",
                connector_account_id="mock-ota-account", source_sequence=51,
                now="2026-12-17T01:05:10Z", outcome="CONFIRMED", source_revision="1",
                observed_sales_state="LIVE_VERIFIED", external_ref=refs["WEB"],
            )
            self.assertFalse(r_omitted["applied"])
            self.assertEqual(r_omitted["classification"], "NEEDS_VERIFICATION")
            self.assertIn("MISSING_CHANNEL", r_omitted["verification_reasons"])
        self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])
        self.assertNotEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")

        # 3) Valid receipts at low sequence 2 (WEB direct ref, PARTNER submission -> listing mapping)
        r_web = svc.process_inbound_event(
            tenant_id=TENANT, task_id=web_t["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-web-ok", producer="ota", environment="SANDBOX",
            connector_account_id="mock-ota-account", source_sequence=2,
            now="2026-12-17T01:06:00Z", outcome="CONFIRMED", source_revision="1",
            observed_sales_state="LIVE_VERIFIED", channel="WEB",
            observed_payload={"channel": "WEB", "observed_sales_state": "LIVE_VERIFIED"},
            external_ref=refs["WEB"],
        )
        self.assertTrue(r_web["applied"])
        self.assertNotEqual(r_web["work"]["status"], "COMPLETED")

        r_partner = svc.process_inbound_event(
            tenant_id=TENANT, task_id=partner_t["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-partner-ok", producer="ota", environment="SANDBOX",
            connector_account_id="mock-ota-account", source_sequence=2,
            now="2026-12-17T01:06:10Z", outcome="CONFIRMED", source_revision="1",
            observed_sales_state="LIVE_VERIFIED", channel="PARTNER",
            observed_payload={
                "channel": "PARTNER",
                "observed_sales_state": "LIVE_VERIFIED",
                "listing_id": "ota-partner-listing-1",
            },
            external_ref=refs["PARTNER"],
        )
        self.assertTrue(r_partner["applied"])
        self.assertEqual(r_partner["work"]["status"], "COMPLETED")
        ev_refs = sorted(e["external_ref"] for e in repo.list_evidence_for_work(TENANT, work["id"]))
        self.assertEqual(ev_refs, sorted([refs["WEB"], "ota-partner-listing-1"]))

    def test_non_succeeded_inbound_requires_source_and_correlation(self) -> None:
        """ed6b5866 Finding 2 回歸：缺帳號/缺關聯/錯 ref 之 FAILED/CANCELLED 拒收且不推進序號，合法低序號可收尾。"""
        for term_outcome in ("FAILED", "CANCELLED"):
            repo, connector, svc, work = _setup_approved_work(("WEB", "PARTNER"))
            actions = [t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION"]
            worker = ExecutionWorker(repo.as_execution_storage(), connector)
            for t in actions:
                worker.dispatch_task(TENANT, t["id"], holder="w", now=NOW)
            refs = {v.channel: v.external_reference for v in connector._backend.values()}
            by_ch = {t["request_snapshot"]["channel"]: t for t in actions}

            # Missing connector_account_id & correlation at high sequence 50
            for ch, t in by_ch.items():
                r_no_acc = svc.process_inbound_event(
                    tenant_id=TENANT, task_id=t["id"], event_id=str(uuid.uuid4()),
                    source_event_id=f"evt-no-acc-{term_outcome}-{ch}", producer="ota",
                    environment="SANDBOX", source_sequence=50,
                    now="2026-12-17T01:05:00Z", outcome=term_outcome,
                )
                self.assertFalse(r_no_acc["applied"])
                self.assertEqual(r_no_acc["classification"], "NEEDS_VERIFICATION")
                self.assertIn("MISSING_SOURCE_ACCOUNT", r_no_acc["verification_reasons"])
                self.assertIn("MISSING_OPERATION_CORRELATION", r_no_acc["verification_reasons"])

            # Valid account but missing correlation at seq 51
            r_no_corr = svc.process_inbound_event(
                tenant_id=TENANT, task_id=by_ch["PARTNER"]["id"], event_id=str(uuid.uuid4()),
                source_event_id=f"evt-no-corr-{term_outcome}", producer="ota",
                environment="SANDBOX", connector_account_id="mock-ota-account",
                source_sequence=51, now="2026-12-17T01:05:10Z", outcome=term_outcome,
            )
            self.assertFalse(r_no_corr["applied"])
            self.assertIn("MISSING_OPERATION_CORRELATION", r_no_corr["verification_reasons"])

            # Wrong channel ref (WEB ref sent to PARTNER) at seq 52
            r_wrong_ref = svc.process_inbound_event(
                tenant_id=TENANT, task_id=by_ch["PARTNER"]["id"], event_id=str(uuid.uuid4()),
                source_event_id=f"evt-wrong-ref-{term_outcome}", producer="ota",
                environment="SANDBOX", connector_account_id="mock-ota-account",
                external_ref=refs["WEB"], source_sequence=52,
                now="2026-12-17T01:05:20Z", outcome=term_outcome,
            )
            self.assertFalse(r_wrong_ref["applied"])
            self.assertIn("OPERATION_CORRELATION_MISMATCH", r_wrong_ref["verification_reasons"])
            self.assertEqual(repo.get_work(TENANT, work["id"])["status"], "WAITING_EXTERNAL")

            # Legitimate low sequence 2 events close out Work cleanly
            for ch, t in by_ch.items():
                r_ok = svc.process_inbound_event(
                    tenant_id=TENANT, task_id=t["id"], event_id=str(uuid.uuid4()),
                    source_event_id=f"evt-ok-{term_outcome}-{ch}", producer="ota",
                    environment="SANDBOX", connector_account_id="mock-ota-account",
                    external_ref=refs[ch], source_sequence=2,
                    now="2026-12-17T01:06:00Z", outcome=term_outcome,
                )
                self.assertTrue(r_ok["applied"])
            self.assertEqual(repo.get_work(TENANT, work["id"])["status"], "FAILED")

    def test_postcondition_evidence_type_cannot_downgrade_notification_delivery(self) -> None:
        """ed6b5866 Finding 3 回歸：postcondition.evidence_type 不可降級或跳過必要通知送達驗證。"""
        for override_type in ("NOTIFICATION_ACCEPTED", "CHANNEL_PUBLICATION_READBACK"):
            n_repo, _n_conn, n_svc, n_work = _setup_approved_work(("WEB",))
            n_task = next(t for t in n_repo.list_tasks_for_work(TENANT, n_work["id"]) if t["kind"] == "ACTION")
            with n_repo._lock:
                nt = n_repo._tasks[(TENANT, n_task["id"])]
                nt["operation"] = "notification.send"
                nt["postcondition"] = {"delivery_requirement": "DELIVERED", "evidence_type": override_type}
                nt["status"] = "WAITING"
            rr = n_svc.process_inbound_event(
                tenant_id=TENANT, task_id=n_task["id"], event_id=str(uuid.uuid4()),
                source_event_id=f"n-conflict-{override_type}", producer="notifier", outcome="SUCCEEDED",
                connector_account_id="mock-ota-account", environment="SANDBOX",
                external_ref="msg-1", source_revision="1",
                observed_payload={"delivery_status": "ACCEPTED"},
                source_sequence=50, now="2026-12-17T01:05:00Z",
            )
            self.assertFalse(rr["applied"])
            self.assertEqual(rr["classification"], "NEEDS_VERIFICATION")
            self.assertIn("POSTCONDITION_EVIDENCE_TYPE_CONFLICT", rr["verification_reasons"])
            self.assertIn("NOTIFICATION_NOT_DELIVERED", rr["verification_reasons"])
            self.assertEqual(rr["work"]["status"], "VERIFYING")
            self.assertEqual(n_repo.list_evidence_for_work(TENANT, n_work["id"]), [])

            # Even if a conflicting evidence row is persisted, aggregate_work refuses COMPLETED
            with n_repo._lock:
                n_repo._tasks[(TENANT, n_task["id"])]["status"] = "DONE"
                n_repo._evidence[(TENANT, n_work["id"])] = [{
                    "tenant_id": TENANT,
                    "id": str(uuid.uuid4()),
                    "work_id": {"tenant_id": TENANT, "id": n_work["id"]},
                    "task_id": {"tenant_id": TENANT, "id": n_task["id"]},
                    "evidence_type": override_type,
                    "source_account": "mock-ota-account",
                    "environment": "SANDBOX",
                    "external_ref": "msg-1",
                    "source_revision": "1",
                    "observed_at": NOW,
                    "verified_at": NOW,
                    "payload_hash": "a" * 64,
                    "verifier_version": "v1",
                }]
            with n_repo.as_execution_storage().short_tx(TENANT) as conn:
                agg = n_repo.as_execution_storage().aggregate_work(
                    conn, tenant_id=TENANT, work_id=n_work["id"], now="2026-12-17T01:06:00Z"
                )
            self.assertEqual(agg["status"], "VERIFYING")

    def test_repeated_rejected_reconcile_refs_never_poison_correlation_and_preserve_recovery(self) -> None:
        """d0fac7a5 回歸：連續 RECONCILE 拒收 ref（跨任務或 unrelated-999）不得污染可信關聯。"""
        # 1) Dual-channel: WEB reconcile returns PARTNER ref twice without mapping
        repo, connector, svc, work = _setup_approved_work(("WEB", "PARTNER"))
        actions = [t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION"]
        by_ch = {t["request_snapshot"]["channel"]: t for t in actions}
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        self.assertEqual(
            worker.dispatch_task(TENANT, by_ch["WEB"]["id"], holder="w", now="2026-12-17T01:00:00Z")["outcome"],
            "PENDING",
        )
        self.assertEqual(
            worker.dispatch_task(TENANT, by_ch["PARTNER"]["id"], holder="w", now="2026-12-17T01:00:10Z")["outcome"],
            "PENDING",
        )
        refs = {v.channel: v.external_reference for v in connector._backend.values()}
        orig_reconcile = connector.reconcile

        connector.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
            external_reference=refs["PARTNER"],
            data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
            evidence_refs=("ev-1",),
            observed_at=a[3],
            source_revision="1",
        )
        for ts in ("2026-12-17T01:02:00Z", "2026-12-17T01:04:00Z"):
            rr = worker.reconcile_task(TENANT, by_ch["WEB"]["id"], holder="w", now=ts)
            self.assertEqual(rr["task"]["status"], "VERIFYING")
            self.assertIsNone(rr["evidence"])
            self.assertEqual(repo.list_evidence_for_work(TENANT, work["id"]), [])

        # PARTNER completes normally -> Work must still NOT be COMPLETED
        connector.reconcile = orig_reconcile  # type: ignore[method-assign]
        connector.advance_review(TENANT, by_ch["PARTNER"]["business_key"], "LIVE_VERIFIED")
        rp = worker.reconcile_task(TENANT, by_ch["PARTNER"]["id"], holder="w", now="2026-12-17T01:06:00Z")
        self.assertEqual(rp["task"]["status"], "DONE")
        self.assertNotEqual(rp["work"]["status"], "COMPLETED")
        self.assertEqual([e["external_ref"] for e in repo.list_evidence_for_work(TENANT, work["id"])], [refs["PARTNER"]])

        # Rejected work_events isolate clue in rejected_external_ref (never external_reference), observations have None
        inc_events = [
            e for e in repo.list_work_events(TENANT, work["id"])
            if e["event_type"] == "execution.verification_incomplete"
        ]
        self.assertEqual(len(inc_events), 2)
        for ev in inc_events:
            self.assertNotIn("external_reference", ev["payload"])
            self.assertEqual(ev["payload"]["rejected_external_ref"], refs["PARTNER"])
        web_reconcile_atts = [
            a for a in repo._attempts[(TENANT, by_ch["WEB"]["id"])] if a["attempt_kind"] == "RECONCILE"
        ]
        self.assertEqual(len(web_reconcile_atts), 2)
        for att in web_reconcile_atts:
            for obs in att["observations"]:
                self.assertIsNone(obs["external_ref"])

        # Simulate worker/service restart: original WEB ref is still preserved
        restarted_worker = ExecutionWorker(repo.as_execution_storage(), connector)
        with repo.as_execution_storage().short_tx(TENANT) as conn:
            rctx = repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=work["id"], task_id=by_ch["WEB"]["id"]
            )
        self.assertEqual(rctx["external_reference"], refs["WEB"])
        self.assertIn(refs["PARTNER"], rctx["other_task_external_refs"])

        # Legal submission -> listing mapping on WEB completes cleanly
        connector.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
            external_reference=refs["WEB"],
            data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB", "listing_id": "web-listing-mapped-1"},
            evidence_refs=("ev-web-ok",),
            observed_at=a[3],
            source_revision="1",
        )
        rw_ok = restarted_worker.reconcile_task(TENANT, by_ch["WEB"]["id"], holder="w-restarted", now="2026-12-17T01:08:00Z")
        self.assertEqual(rw_ok["task"]["status"], "DONE")
        self.assertEqual(rw_ok["work"]["status"], "COMPLETED")
        self.assertEqual(
            sorted(e["external_ref"] for e in repo.list_evidence_for_work(TENANT, work["id"])),
            sorted([refs["PARTNER"], "web-listing-mapped-1"]),
        )

        # 2) Single WEB: unrelated-999 twice (Succeeded) + Pending(unrelated-999) all rejected; original ref completes
        s_repo, s_conn, _s_svc, s_work = _setup_approved_work(("WEB",))
        s_action = next(t for t in s_repo.list_tasks_for_work(TENANT, s_work["id"]) if t["kind"] == "ACTION")
        s_worker = ExecutionWorker(s_repo.as_execution_storage(), s_conn)
        s_worker.dispatch_task(TENANT, s_action["id"], holder="w", now="2026-12-17T01:00:00Z")
        web_ref = next(iter(s_conn._backend.values())).external_reference

        s_conn.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
            external_reference="unrelated-999",
            data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
            evidence_refs=("ev-u",),
            observed_at=a[3],
            source_revision="1",
        )
        for ts in ("2026-12-17T01:02:00Z", "2026-12-17T01:04:00Z"):
            ru = s_worker.reconcile_task(TENANT, s_action["id"], holder="w", now=ts)
            self.assertEqual(ru["task"]["status"], "VERIFYING")
            self.assertIsNone(ru["evidence"])
        # Pending with conflicting unrelated-999 also rejected and does not overwrite anchor
        s_conn.reconcile = lambda *a, **kw: Pending(  # type: ignore[method-assign]
            external_reference="unrelated-999",
            reconciliation_token=a[2],
            pending_reason="WAITING_CHANNEL_REVIEW",
            evidence_refs=("ev-p",),
            observed_at=a[3],
        )
        rup = s_worker.reconcile_task(TENANT, s_action["id"], holder="w", now="2026-12-17T01:05:00Z")
        self.assertEqual(rup["task"]["status"], "VERIFYING")
        # Returning original web_ref succeeds cleanly
        s_conn.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
            external_reference=web_ref,
            data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
            evidence_refs=("ev-ok",),
            observed_at=a[3],
            source_revision="1",
        )
        rok = s_worker.reconcile_task(TENANT, s_action["id"], holder="w", now="2026-12-17T01:06:00Z")
        self.assertEqual(rok["task"]["status"], "DONE")
        self.assertEqual(rok["work"]["status"], "COMPLETED")
        self.assertEqual([e["external_ref"] for e in s_repo.list_evidence_for_work(TENANT, s_work["id"])], [web_ref])

        # 3) UNKNOWN recovery: cross-task Succeeded/Pending rejected keeping UNKNOWN; valid recovery completes
        u_repo, u_conn, _u_svc, u_work = _setup_approved_work(("WEB", "PARTNER"))
        u_actions = [t for t in u_repo.list_tasks_for_work(TENANT, u_work["id"]) if t["kind"] == "ACTION"]
        u_by_ch = {t["request_snapshot"]["channel"]: t for t in u_actions}
        u_worker = ExecutionWorker(u_repo.as_execution_storage(), u_conn)
        r_unk = u_worker.dispatch_task(
            TENANT, u_by_ch["WEB"]["id"], holder="w", now="2026-12-17T01:00:00Z", simulate_response_lost=True
        )
        self.assertEqual(r_unk["task"]["status"], "UNKNOWN")
        u_worker.dispatch_task(TENANT, u_by_ch["PARTNER"]["id"], holder="w", now="2026-12-17T01:00:10Z")
        u_refs = {v.channel: v.external_reference for v in u_conn._backend.values()}
        u_orig_rec = u_conn.reconcile

        u_conn.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
            external_reference=u_refs["PARTNER"],
            data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
            evidence_refs=("ev-u-bad",),
            observed_at=a[3],
            source_revision="1",
        )
        ru1 = u_worker.reconcile_task(TENANT, u_by_ch["WEB"]["id"], holder="w", now="2026-12-17T01:02:00Z")
        self.assertEqual(ru1["task"]["status"], "UNKNOWN")
        self.assertIsNone(ru1["evidence"])

        u_conn.reconcile = lambda *a, **kw: Pending(  # type: ignore[method-assign]
            external_reference=u_refs["PARTNER"],
            reconciliation_token=a[2],
            pending_reason="WAITING_CHANNEL_REVIEW",
            evidence_refs=("ev-u-bad-p",),
            observed_at=a[3],
        )
        ru2 = u_worker.reconcile_task(TENANT, u_by_ch["WEB"]["id"], holder="w", now="2026-12-17T01:03:00Z")
        self.assertEqual(ru2["task"]["status"], "UNKNOWN")

        u_conn.reconcile = u_orig_rec  # type: ignore[method-assign]
        u_conn.advance_review(TENANT, u_by_ch["WEB"]["business_key"], "LIVE_VERIFIED")
        u_conn.advance_review(TENANT, u_by_ch["PARTNER"]["business_key"], "LIVE_VERIFIED")
        self.assertEqual(
            u_worker.reconcile_task(TENANT, u_by_ch["WEB"]["id"], holder="w", now="2026-12-17T01:04:00Z")["task"]["status"],
            "DONE",
        )
        ru_done = u_worker.reconcile_task(TENANT, u_by_ch["PARTNER"]["id"], holder="w", now="2026-12-17T01:05:00Z")
        self.assertEqual(ru_done["work"]["status"], "COMPLETED")
        self.assertEqual(
            sorted(e["external_ref"] for e in u_repo.list_evidence_for_work(TENANT, u_work["id"])),
            sorted([u_refs["WEB"], u_refs["PARTNER"]]),
        )

    def test_mismatched_reconciliation_token_isolated_and_restart_recovers(self) -> None:
        """e67bd591 回歸：Pending/Unknown 跨任務 reconciliation_token 不得覆蓋上下文；重啟可完成且不重送。"""
        # 1) Pending(web_ref, partner_token) on WEB
        repo, connector, _svc, work = _setup_approved_work(("WEB", "PARTNER"))
        actions = [t for t in repo.list_tasks_for_work(TENANT, work["id"]) if t["kind"] == "ACTION"]
        by_ch = {t["request_snapshot"]["channel"]: t for t in actions}
        web, partner = by_ch["WEB"], by_ch["PARTNER"]
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        worker.dispatch_task(TENANT, web["id"], holder="w", now=NOW)
        worker.dispatch_task(TENANT, partner["id"], holder="w", now=NOW)
        with repo.as_execution_storage().short_tx(TENANT) as conn:
            wctx = repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=work["id"], task_id=web["id"]
            )
            pctx = repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=work["id"], task_id=partner["id"]
            )
        web_ref, web_token = wctx["external_reference"], wctx["reconciliation_token"]
        partner_ref, partner_token = pctx["external_reference"], pctx["reconciliation_token"]

        orig_reconcile = connector.reconcile
        connector.reconcile = lambda t, b, tok, now: Pending(  # type: ignore[method-assign]
            web_ref, partner_token, "WAITING_CHANNEL_REVIEW", ("ev-bad-tok",), now
        )
        r_bad_p = worker.reconcile_task(TENANT, web["id"], holder="w", now="2026-12-17T01:02:00Z")
        self.assertEqual(r_bad_p["task"]["status"], "VERIFYING")
        inc_p = [
            e for e in repo.list_work_events(TENANT, work["id"])
            if e["event_type"] == "execution.verification_incomplete"
        ]
        self.assertEqual(len(inc_p), 1)
        self.assertNotIn("reconciliation_token", inc_p[0]["payload"])
        self.assertNotIn("external_reference", inc_p[0]["payload"])
        self.assertEqual(inc_p[0]["payload"]["rejected_reconciliation_token"], partner_token)
        self.assertIn("RECONCILIATION_TOKEN_MISMATCH", inc_p[0]["payload"]["verification_reasons"])
        web_rec_atts = [a for a in repo._attempts[(TENANT, web["id"])] if a["attempt_kind"] == "RECONCILE"]
        self.assertEqual(len(web_rec_atts), 1)
        self.assertIsNone(web_rec_atts[0]["observations"][0]["external_ref"])
        with repo.as_execution_storage().short_tx(TENANT) as conn:
            wctx_after = repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=work["id"], task_id=web["id"]
            )
        self.assertEqual(wctx_after["reconciliation_token"], web_token)
        self.assertEqual(wctx_after["external_reference"], web_ref)

        # Positive restore + restart completes without re-dispatching
        connector.reconcile = orig_reconcile  # type: ignore[method-assign]
        connector.advance_review(TENANT, web["business_key"], "LIVE_VERIFIED")
        connector.advance_review(TENANT, partner["business_key"], "LIVE_VERIFIED")
        restarted = ExecutionWorker(repo.as_execution_storage(), connector)
        r_web_done = restarted.reconcile_task(TENANT, web["id"], holder="w", now="2026-12-17T01:04:00Z")
        r_partner_done = restarted.reconcile_task(TENANT, partner["id"], holder="w", now="2026-12-17T01:05:00Z")
        self.assertEqual(r_web_done["task"]["status"], "DONE")
        self.assertEqual(r_partner_done["task"]["status"], "DONE")
        self.assertEqual(r_partner_done["work"]["status"], "COMPLETED")
        self.assertEqual(
            len([a for a in repo._attempts[(TENANT, web["id"])] if a["attempt_kind"] == "DISPATCH"]),
            1,
        )

        # 2) Unknown(partner_token, "TIMEOUT", "ev", now, partner_ref) on WEB
        u_repo, u_conn, _u_svc, u_work = _setup_approved_work(("WEB", "PARTNER"))
        u_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in u_repo.list_tasks_for_work(TENANT, u_work["id"])
            if t["kind"] == "ACTION"
        }
        u_web, u_partner = u_by_ch["WEB"], u_by_ch["PARTNER"]
        u_worker = ExecutionWorker(u_repo.as_execution_storage(), u_conn)
        u_worker.dispatch_task(TENANT, u_web["id"], holder="w", now=NOW)
        u_worker.dispatch_task(TENANT, u_partner["id"], holder="w", now=NOW)
        with u_repo.as_execution_storage().short_tx(TENANT) as conn:
            uw_ctx = u_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=u_work["id"], task_id=u_web["id"]
            )
            up_ctx = u_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=u_work["id"], task_id=u_partner["id"]
            )
        uw_ref, uw_tok = uw_ctx["external_reference"], uw_ctx["reconciliation_token"]
        up_ref, up_tok = up_ctx["external_reference"], up_ctx["reconciliation_token"]

        u_orig = u_conn.reconcile
        u_conn.reconcile = lambda t, b, tok, now: Unknown(  # type: ignore[method-assign]
            up_tok, "TIMEOUT", "ev-bad-unk", now, up_ref
        )
        ru = u_worker.reconcile_task(TENANT, u_web["id"], holder="w", now="2026-12-17T01:02:00Z")
        self.assertEqual(ru["task"]["status"], "UNKNOWN")
        u_inc = [
            e for e in u_repo.list_work_events(TENANT, u_work["id"])
            if e["event_type"] == "execution.verification_incomplete"
        ]
        self.assertEqual(len(u_inc), 1)
        self.assertNotIn("reconciliation_token", u_inc[0]["payload"])
        self.assertNotIn("external_reference", u_inc[0]["payload"])
        self.assertEqual(u_inc[0]["payload"]["rejected_reconciliation_token"], up_tok)
        self.assertEqual(u_inc[0]["payload"]["rejected_external_ref"], up_ref)
        uw_rec_atts = [a for a in u_repo._attempts[(TENANT, u_web["id"])] if a["attempt_kind"] == "RECONCILE"]
        self.assertEqual(uw_rec_atts[0]["observations"][0]["transport_result"], "TIMEOUT")
        self.assertIsNone(uw_rec_atts[0]["observations"][0]["external_ref"])
        with u_repo.as_execution_storage().short_tx(TENANT) as conn:
            uw_ctx_after = u_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=u_work["id"], task_id=u_web["id"]
            )
        self.assertEqual(uw_ctx_after["reconciliation_token"], uw_tok)
        self.assertEqual(uw_ctx_after["external_reference"], uw_ref)

        u_conn.reconcile = u_orig  # type: ignore[method-assign]
        u_conn.advance_review(TENANT, u_web["business_key"], "LIVE_VERIFIED")
        u_restarted = ExecutionWorker(u_repo.as_execution_storage(), u_conn)
        self.assertEqual(
            u_restarted.reconcile_task(TENANT, u_web["id"], holder="w", now="2026-12-17T01:06:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(
            len([a for a in u_repo._attempts[(TENANT, u_web["id"])] if a["attempt_kind"] == "DISPATCH"]),
            1,
        )

        # 3) Positive controls: Pending(web_ref, web_token) and Unknown(web_token, "TIMEOUT")
        c_repo, c_conn, _c_svc, c_work = _setup_approved_work(("WEB",))
        c_web = [t for t in c_repo.list_tasks_for_work(TENANT, c_work["id"]) if t["kind"] == "ACTION"][0]
        c_worker = ExecutionWorker(c_repo.as_execution_storage(), c_conn)
        c_worker.dispatch_task(TENANT, c_web["id"], holder="w", now=NOW)
        with c_repo.as_execution_storage().short_tx(TENANT) as conn:
            cw_ctx = c_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=c_work["id"], task_id=c_web["id"]
            )
        cw_ref, cw_tok = cw_ctx["external_reference"], cw_ctx["reconciliation_token"]
        c_orig = c_conn.reconcile
        c_conn.reconcile = lambda t, b, tok, now: Pending(  # type: ignore[method-assign]
            cw_ref, cw_tok, "WAITING_CHANNEL_REVIEW", ("ev-ok-p",), now
        )
        self.assertEqual(
            c_worker.reconcile_task(TENANT, c_web["id"], holder="w", now="2026-12-17T01:02:00Z")["task"]["status"],
            "WAITING",
        )
        c_conn.reconcile = lambda t, b, tok, now: Unknown(  # type: ignore[method-assign]
            cw_tok, "TIMEOUT", "ev-ok-u", now
        )
        self.assertEqual(
            c_worker.reconcile_task(TENANT, c_web["id"], holder="w", now="2026-12-17T01:03:00Z")["task"]["status"],
            "UNKNOWN",
        )
        self.assertEqual(
            len([e for e in c_repo.list_work_events(TENANT, c_work["id"]) if e["event_type"] == "execution.result_unknown"]),
            1,
        )
        c_conn.reconcile = c_orig  # type: ignore[method-assign]
        c_conn.advance_review(TENANT, c_web["business_key"], "LIVE_VERIFIED")
        c_restarted = ExecutionWorker(c_repo.as_execution_storage(), c_conn)
        self.assertEqual(
            c_restarted.reconcile_task(TENANT, c_web["id"], holder="w", now="2026-12-17T01:04:00Z")["task"]["status"],
            "DONE",
        )

        # 4) Initial UNKNOWN (simulate_response_lost=True) rejects Pending(web_ref, partner_token) without binding
        l_repo, l_conn, _l_svc, l_work = _setup_approved_work(("WEB", "PARTNER"))
        l_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in l_repo.list_tasks_for_work(TENANT, l_work["id"])
            if t["kind"] == "ACTION"
        }
        l_web, l_partner = l_by_ch["WEB"], l_by_ch["PARTNER"]
        l_worker = ExecutionWorker(l_repo.as_execution_storage(), l_conn)
        self.assertEqual(
            l_worker.dispatch_task(TENANT, l_web["id"], holder="w", now=NOW, simulate_response_lost=True)["task"]["status"],
            "UNKNOWN",
        )
        l_worker.dispatch_task(TENANT, l_partner["id"], holder="w", now=NOW)
        lw_ref = l_conn._backend[(TENANT, l_web["business_key"])].external_reference
        with l_repo.as_execution_storage().short_tx(TENANT) as conn:
            lw_ctx = l_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=l_work["id"], task_id=l_web["id"]
            )
            lp_ctx = l_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=l_work["id"], task_id=l_partner["id"]
            )
        lw_tok, lp_tok = lw_ctx["reconciliation_token"], lp_ctx["reconciliation_token"]
        l_orig = l_conn.reconcile
        l_conn.reconcile = lambda t, b, tok, now: Pending(  # type: ignore[method-assign]
            lw_ref, lp_tok, "WAITING_CHANNEL_REVIEW", ("ev-unk-bad",), now
        )
        rl_bad = l_worker.reconcile_task(TENANT, l_web["id"], holder="w", now="2026-12-17T01:02:00Z")
        self.assertEqual(rl_bad["task"]["status"], "UNKNOWN")
        with l_repo.as_execution_storage().short_tx(TENANT) as conn:
            lw_ctx_after = l_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=l_work["id"], task_id=l_web["id"]
            )
        self.assertIsNone(lw_ctx_after.get("external_reference"))
        self.assertEqual(lw_ctx_after["reconciliation_token"], lw_tok)
        l_conn.reconcile = l_orig  # type: ignore[method-assign]
        l_conn.advance_review(TENANT, l_web["business_key"], "LIVE_VERIFIED")
        l_restarted = ExecutionWorker(l_repo.as_execution_storage(), l_conn)
        self.assertEqual(
            l_restarted.reconcile_task(TENANT, l_web["id"], holder="w", now="2026-12-17T01:04:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(
            len([a for a in l_repo._attempts[(TENANT, l_web["id"])] if a["attempt_kind"] == "DISPATCH"]),
            1,
        )

        # 5) Legacy polluted events re-read & inbound event consistency
        p_repo, p_conn, p_svc, p_work = _setup_approved_work(("WEB", "PARTNER"))
        p_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in p_repo.list_tasks_for_work(TENANT, p_work["id"])
            if t["kind"] == "ACTION"
        }
        p_web, p_partner = p_by_ch["WEB"], p_by_ch["PARTNER"]
        p_worker = ExecutionWorker(p_repo.as_execution_storage(), p_conn)
        p_worker.dispatch_task(TENANT, p_web["id"], holder="w", now=NOW)
        p_worker.dispatch_task(TENANT, p_partner["id"], holder="w", now=NOW)
        with p_repo.as_execution_storage().short_tx(TENANT) as conn:
            pw_ctx = p_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=p_work["id"], task_id=p_web["id"]
            )
            pp_ctx = p_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=p_work["id"], task_id=p_partner["id"]
            )
        pw_ref, pw_tok = pw_ctx["external_reference"], pw_ctx["reconciliation_token"]
        pp_ref, pp_tok = pp_ctx["external_reference"], pp_ctx["reconciliation_token"]
        with p_repo.as_execution_storage().short_tx(TENANT) as conn:
            p_repo.as_execution_storage().append_work_event(
                conn,
                tenant_id=TENANT,
                work_id=p_work["id"],
                event_type="execution.waiting_external",
                payload={"task_id": p_web["id"], "external_reference": pw_ref, "reconciliation_token": pp_tok},
                occurred_at="2026-12-17T01:01:00Z",
            )
            p_repo.as_execution_storage().append_work_event(
                conn,
                tenant_id=TENANT,
                work_id=p_work["id"],
                event_type="execution.result_unknown",
                payload={"task_id": p_web["id"], "external_reference": pp_ref, "reconciliation_token": pp_tok},
                occurred_at="2026-12-17T01:01:30Z",
            )
        with p_repo.as_execution_storage().short_tx(TENANT) as conn:
            pw_reread = p_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=p_work["id"], task_id=p_web["id"]
            )
            pp_reread = p_repo.as_execution_storage().get_reconciliation_context(
                conn, tenant_id=TENANT, work_id=p_work["id"], task_id=p_partner["id"]
            )
        self.assertEqual(pw_reread["reconciliation_token"], pw_tok)
        self.assertEqual(pw_reread["external_reference"], pw_ref)
        self.assertEqual(pp_reread["reconciliation_token"], pp_tok)
        self.assertNotIn(pp_tok, pp_reread["other_task_reconciliation_tokens"])

        in_bad = p_svc.process_inbound_event(
            tenant_id=TENANT, task_id=p_web["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-bad-tok", producer="ota", outcome="CONFIRMED",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=pw_ref, reconciliation_token=pp_tok,
            source_revision="1", observed_sales_state="LIVE_VERIFIED", channel="WEB",
            source_sequence=1, now="2026-12-17T01:02:00Z",
        )
        self.assertFalse(in_bad["applied"])
        self.assertEqual(in_bad["classification"], "NEEDS_VERIFICATION")
        self.assertIn("RECONCILIATION_TOKEN_MISMATCH", in_bad["verification_reasons"])

        in_ok = p_svc.process_inbound_event(
            tenant_id=TENANT, task_id=p_web["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-ok-tok", producer="ota", outcome="CONFIRMED",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=pw_ref, reconciliation_token=pw_tok,
            source_revision="1", observed_sales_state="LIVE_VERIFIED", channel="WEB",
            source_sequence=2, now="2026-12-17T01:03:00Z",
        )
        self.assertTrue(in_ok["applied"])
        self.assertEqual(in_ok["task"]["status"], "DONE")

    def test_initial_dispatch_mismatched_reconciliation_token_isolated_both_orders_and_restart_recovers(self) -> None:
        """c3601e6e 回歸：首次 dispatch 回傳錯配 token 不得成為錨點或占用兄弟 token，重啟後可唯讀恢復。"""
        import dataclasses

        def _wrap_replace_token(connector: Any, bad_token: str):
            original = connector.submit_publication

            def wrapped(*args, **kwargs):
                return dataclasses.replace(original(*args, **kwargs), reconciliation_token=bad_token)

            return original, wrapped

        def _attempt_counts(repo: Any, task_id: str) -> tuple[int, int]:
            attempts = repo._attempts[(TENANT, task_id)]
            return (
                len([a for a in attempts if a["attempt_kind"] == "DISPATCH"]),
                len([a for a in attempts if a["attempt_kind"] == "RECONCILE"]),
            )

        # 1) & 2) WEB first with Pending (simulate_response_lost=False) and Unknown (True) mismatch, then PARTNER normal
        for simulate_lost, expected_web_status in ((False, "VERIFYING"), (True, "UNKNOWN")):
            with self.subTest(order="WEB_FIRST", simulate_response_lost=simulate_lost):
                repo, connector, _svc, work = _setup_approved_work(("WEB", "PARTNER"))
                by_ch = {
                    t["request_snapshot"]["channel"]: t
                    for t in repo.list_tasks_for_work(TENANT, work["id"])
                    if t["kind"] == "ACTION"
                }
                web, partner = by_ch["WEB"], by_ch["PARTNER"]
                web_tok = connector._token(TENANT, web["business_key"])
                partner_tok = connector._token(TENANT, partner["business_key"])
                worker = ExecutionWorker(repo.as_execution_storage(), connector)

                orig_submit, wrapped_submit = _wrap_replace_token(connector, partner_tok)
                connector.submit_publication = wrapped_submit  # type: ignore[method-assign]
                r_web = worker.dispatch_task(
                    TENANT, web["id"], holder="w", now=NOW, simulate_response_lost=simulate_lost
                )
                connector.submit_publication = orig_submit  # type: ignore[method-assign]

                self.assertEqual(r_web["task"]["status"], expected_web_status)
                events = repo.list_work_events(TENANT, work["id"])
                ds = [e for e in events if e["event_type"] == "execution.dispatch_started" and e["payload"]["task_id"] == web["id"]]
                self.assertEqual(len(ds), 1)
                self.assertEqual(ds[0]["payload"]["reconciliation_token"], web_tok)
                inc = [e for e in events if e["event_type"] == "execution.verification_incomplete" and e["payload"]["task_id"] == web["id"]]
                self.assertEqual(len(inc), 1)
                self.assertNotIn("reconciliation_token", inc[0]["payload"])
                self.assertNotIn("external_reference", inc[0]["payload"])
                self.assertEqual(inc[0]["payload"]["rejected_reconciliation_token"], partner_tok)
                self.assertIn("RECONCILIATION_TOKEN_MISMATCH", inc[0]["payload"]["verification_reasons"])
                if simulate_lost:
                    self.assertEqual(inc[0]["payload"]["reason_code"], "RESPONSE_LOST")
                w_obs = repo._attempts[(TENANT, web["id"])][0]["observations"]
                self.assertEqual(len(w_obs), 1)
                self.assertIsNone(w_obs[0]["external_ref"])
                if simulate_lost:
                    self.assertEqual(w_obs[0]["transport_result"], "CONNECTION_RESET")

                with repo.as_execution_storage().short_tx(TENANT) as conn:
                    w_ctx = repo.as_execution_storage().get_reconciliation_context(
                        conn, tenant_id=TENANT, work_id=work["id"], task_id=web["id"]
                    )
                self.assertEqual(w_ctx["reconciliation_token"], web_tok)
                self.assertIsNone(w_ctx.get("external_reference"))

                # Normal sibling PARTNER dispatch must NOT be poisoned or mis-isolated
                r_partner = worker.dispatch_task(TENANT, partner["id"], holder="w", now=NOW)
                self.assertEqual(r_partner["task"]["status"], "WAITING")
                with repo.as_execution_storage().short_tx(TENANT) as conn:
                    p_ctx = repo.as_execution_storage().get_reconciliation_context(
                        conn, tenant_id=TENANT, work_id=work["id"], task_id=partner["id"]
                    )
                self.assertEqual(p_ctx["reconciliation_token"], partner_tok)
                self.assertEqual(
                    p_ctx["external_reference"],
                    connector._backend[(TENANT, partner["business_key"])].external_reference,
                )
                self.assertNotIn(partner_tok, p_ctx["other_task_reconciliation_tokens"])

                connector.advance_review(TENANT, web["business_key"], "LIVE_VERIFIED")
                connector.advance_review(TENANT, partner["business_key"], "LIVE_VERIFIED")
                restarted = ExecutionWorker(repo.as_execution_storage(), connector)
                rw_done = restarted.reconcile_task(TENANT, web["id"], holder="w-r", now="2026-12-17T01:05:00Z")
                rp_done = restarted.reconcile_task(TENANT, partner["id"], holder="w-r", now="2026-12-17T01:05:00Z")
                self.assertEqual(rw_done["task"]["status"], "DONE")
                self.assertEqual(rp_done["task"]["status"], "DONE")
                self.assertEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")
                self.assertEqual(_attempt_counts(repo, web["id"])[0], 1)
                self.assertEqual(_attempt_counts(repo, partner["id"])[0], 1)

        # 3) PARTNER first normal -> WAITING, then WEB second with Pending/Unknown mismatch
        for simulate_lost, expected_web_status in ((False, "VERIFYING"), (True, "UNKNOWN")):
            with self.subTest(order="PARTNER_FIRST", simulate_response_lost=simulate_lost):
                repo, connector, _svc, work = _setup_approved_work(("WEB", "PARTNER"))
                by_ch = {
                    t["request_snapshot"]["channel"]: t
                    for t in repo.list_tasks_for_work(TENANT, work["id"])
                    if t["kind"] == "ACTION"
                }
                web, partner = by_ch["WEB"], by_ch["PARTNER"]
                partner_tok = connector._token(TENANT, partner["business_key"])
                worker = ExecutionWorker(repo.as_execution_storage(), connector)

                r_partner = worker.dispatch_task(TENANT, partner["id"], holder="w", now=NOW)
                self.assertEqual(r_partner["task"]["status"], "WAITING")
                orig_submit, wrapped_submit = _wrap_replace_token(connector, partner_tok)
                connector.submit_publication = wrapped_submit  # type: ignore[method-assign]
                r_web = worker.dispatch_task(
                    TENANT, web["id"], holder="w", now=NOW, simulate_response_lost=simulate_lost
                )
                connector.submit_publication = orig_submit  # type: ignore[method-assign]
                self.assertEqual(r_web["task"]["status"], expected_web_status)
                self.assertEqual(repo.get_task(TENANT, partner["id"])["status"], "WAITING")

                connector.advance_review(TENANT, web["business_key"], "LIVE_VERIFIED")
                connector.advance_review(TENANT, partner["business_key"], "LIVE_VERIFIED")
                restarted = ExecutionWorker(repo.as_execution_storage(), connector)
                rw_done = restarted.reconcile_task(TENANT, web["id"], holder="w-r", now="2026-12-17T01:05:00Z")
                rp_done = restarted.reconcile_task(TENANT, partner["id"], holder="w-r", now="2026-12-17T01:05:00Z")
                self.assertEqual(rw_done["task"]["status"], "DONE")
                self.assertEqual(rp_done["task"]["status"], "DONE")
                self.assertEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")
                self.assertEqual(_attempt_counts(repo, web["id"])[0], 1)
                self.assertEqual(_attempt_counts(repo, partner["id"])[0], 1)

        # 4) Positive controls: unmodified Pending and Unknown
        for simulate_lost, expected_web_status in ((False, "WAITING"), (True, "UNKNOWN")):
            with self.subTest(control=True, simulate_response_lost=simulate_lost):
                repo, connector, _svc, work = _setup_approved_work(("WEB", "PARTNER"))
                by_ch = {
                    t["request_snapshot"]["channel"]: t
                    for t in repo.list_tasks_for_work(TENANT, work["id"])
                    if t["kind"] == "ACTION"
                }
                web, partner = by_ch["WEB"], by_ch["PARTNER"]
                worker = ExecutionWorker(repo.as_execution_storage(), connector)
                self.assertEqual(
                    worker.dispatch_task(TENANT, web["id"], holder="w", now=NOW, simulate_response_lost=simulate_lost)["task"]["status"],
                    expected_web_status,
                )
                self.assertEqual(
                    worker.dispatch_task(TENANT, partner["id"], holder="w", now=NOW)["task"]["status"],
                    "WAITING",
                )
                connector.advance_review(TENANT, web["business_key"], "LIVE_VERIFIED")
                connector.advance_review(TENANT, partner["business_key"], "LIVE_VERIFIED")
                restarted = ExecutionWorker(repo.as_execution_storage(), connector)
                self.assertEqual(
                    restarted.reconcile_task(TENANT, web["id"], holder="w-r", now="2026-12-17T01:05:00Z")["task"]["status"],
                    "DONE",
                )
                self.assertEqual(
                    restarted.reconcile_task(TENANT, partner["id"], holder="w-r", now="2026-12-17T01:05:00Z")["task"]["status"],
                    "DONE",
                )
                self.assertEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")
                self.assertEqual(_attempt_counts(repo, web["id"])[0], 1)
                self.assertEqual(_attempt_counts(repo, partner["id"])[0], 1)

        # 5) P1-A: Legacy pre-fix polluted event without dispatch_started.reconciliation_token
        def _mutate_legacy_web_token(repo: Any, work_id: str, web_id: str, bad_tok: str) -> None:
            with repo._lock:
                for ev in repo._work_events[(TENANT, work_id)]:
                    if ev["event_type"] == "execution.dispatch_started" and ev["payload"]["task_id"] == web_id:
                        ev["payload"].pop("reconciliation_token", None)
                    if ev["event_type"] == "execution.waiting_external" and ev["payload"]["task_id"] == web_id:
                        ev["payload"]["reconciliation_token"] = bad_tok

        # 5a) Exact Codex repro: WEB 01:05 DONE -> 01:06 PARTNER normal dispatch -> 01:10 PARTNER DONE, COMPLETED + inbox
        l_repo, l_conn, l_svc, l_work = _setup_approved_work(("WEB", "PARTNER"))
        l_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in l_repo.list_tasks_for_work(TENANT, l_work["id"])
            if t["kind"] == "ACTION"
        }
        l_web, l_partner = l_by_ch["WEB"], l_by_ch["PARTNER"]
        l_web_tok = l_conn._token(TENANT, l_web["business_key"])
        l_partner_tok = l_conn._token(TENANT, l_partner["business_key"])
        l_worker = ExecutionWorker(l_repo.as_execution_storage(), l_conn)
        l_worker.dispatch_task(TENANT, l_web["id"], holder="w", now=NOW)
        _mutate_legacy_web_token(l_repo, l_work["id"], l_web["id"], l_partner_tok)
        l_conn.advance_review(TENANT, l_web["business_key"], "LIVE_VERIFIED")
        l_restarted = ExecutionWorker(l_repo.as_execution_storage(), l_conn)
        l_done = l_restarted.reconcile_task(TENANT, l_web["id"], holder="w-r", now="2026-12-17T01:05:00Z")
        self.assertEqual(l_done["task"]["status"], "DONE")
        l_p_disp = l_restarted.dispatch_task(TENANT, l_partner["id"], holder="w-r", now="2026-12-17T01:06:00Z")
        self.assertEqual(l_p_disp["task"]["status"], "WAITING")
        l_partner_ref = l_conn._backend[(TENANT, l_partner["business_key"])].external_reference
        l_web_ref = l_conn._backend[(TENANT, l_web["business_key"])].external_reference
        # Inbox agrees with repaired durable attribution (check on non-terminal sibling PARTNER)
        l_in_bad = l_svc.process_inbound_event(
            tenant_id=TENANT, task_id=l_partner["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-p1a-bad-tok", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=l_partner_ref, reconciliation_token=l_web_tok,
            channel="PARTNER", source_sequence=1, now="2026-12-17T01:07:00Z",
        )
        self.assertFalse(l_in_bad["applied"])
        self.assertIn("RECONCILIATION_TOKEN_MISMATCH", l_in_bad["verification_reasons"])
        l_in_ok = l_svc.process_inbound_event(
            tenant_id=TENANT, task_id=l_partner["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-p1a-ok-tok", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=l_partner_ref, reconciliation_token=l_partner_tok,
            channel="PARTNER", source_sequence=2, now="2026-12-17T01:07:30Z",
        )
        self.assertTrue(l_in_ok["applied"])
        l_conn.advance_review(TENANT, l_partner["business_key"], "LIVE_VERIFIED")
        l_restarted2 = ExecutionWorker(l_repo.as_execution_storage(), l_conn)
        l_p_done = l_restarted2.reconcile_task(TENANT, l_partner["id"], holder="w-r2", now="2026-12-17T01:10:00Z")
        self.assertEqual(l_p_done["task"]["status"], "DONE")
        self.assertEqual(l_repo.get_work(TENANT, l_work["id"])["status"], "COMPLETED")
        self.assertEqual(_attempt_counts(l_repo, l_web["id"])[0], 1)
        self.assertEqual(_attempt_counts(l_repo, l_partner["id"])[0], 1)
        l_cv = [e for e in l_repo.list_work_events(TENANT, l_work["id"]) if e["event_type"] == "execution.correlation_verified"]
        self.assertTrue(l_cv)
        self.assertEqual(l_cv[0]["payload"]["reconciliation_token"], l_web_tok)
        self.assertEqual(l_cv[0]["payload"]["superseded_reconciliation_token"], l_partner_tok)

        # 5b) Pending repair while SUBMITTED releases partner token immediately and fixes inbox
        lp_repo, lp_conn, lp_svc, lp_work = _setup_approved_work(("WEB", "PARTNER"))
        lp_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in lp_repo.list_tasks_for_work(TENANT, lp_work["id"])
            if t["kind"] == "ACTION"
        }
        lp_web, lp_partner = lp_by_ch["WEB"], lp_by_ch["PARTNER"]
        lp_web_tok = lp_conn._token(TENANT, lp_web["business_key"])
        lp_partner_tok = lp_conn._token(TENANT, lp_partner["business_key"])
        ExecutionWorker(lp_repo.as_execution_storage(), lp_conn).dispatch_task(TENANT, lp_web["id"], holder="w", now=NOW)
        _mutate_legacy_web_token(lp_repo, lp_work["id"], lp_web["id"], lp_partner_tok)
        lp_restarted = ExecutionWorker(lp_repo.as_execution_storage(), lp_conn)
        self.assertEqual(
            lp_restarted.reconcile_task(TENANT, lp_web["id"], holder="w-r", now="2026-12-17T01:02:00Z")["task"]["status"],
            "WAITING",
        )
        lp_web_ref = lp_conn._backend[(TENANT, lp_web["business_key"])].external_reference
        lp_bad_in = lp_svc.process_inbound_event(
            tenant_id=TENANT, task_id=lp_web["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-p1a-pending-bad", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=lp_web_ref, reconciliation_token=lp_partner_tok,
            channel="WEB", source_sequence=1, now="2026-12-17T01:03:00Z",
        )
        self.assertFalse(lp_bad_in["applied"])
        self.assertIn("RECONCILIATION_TOKEN_MISMATCH", lp_bad_in["verification_reasons"])
        lp_ok_in = lp_svc.process_inbound_event(
            tenant_id=TENANT, task_id=lp_web["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-p1a-pending-ok", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=lp_web_ref, reconciliation_token=lp_web_tok,
            channel="WEB", source_sequence=2, now="2026-12-17T01:03:30Z",
        )
        self.assertTrue(lp_ok_in["applied"])
        self.assertEqual(
            lp_restarted.dispatch_task(TENANT, lp_partner["id"], holder="w-r", now="2026-12-17T01:04:00Z")["task"]["status"],
            "WAITING",
        )
        lp_conn.advance_review(TENANT, lp_web["business_key"], "LIVE_VERIFIED")
        lp_conn.advance_review(TENANT, lp_partner["business_key"], "LIVE_VERIFIED")
        lp_restarted2 = ExecutionWorker(lp_repo.as_execution_storage(), lp_conn)
        self.assertEqual(
            lp_restarted2.reconcile_task(TENANT, lp_web["id"], holder="w-r2", now="2026-12-17T01:05:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(
            lp_restarted2.reconcile_task(TENANT, lp_partner["id"], holder="w-r2", now="2026-12-17T01:06:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(lp_repo.get_work(TENANT, lp_work["id"])["status"], "COMPLETED")
        self.assertEqual(_attempt_counts(lp_repo, lp_web["id"])[0], 1)
        self.assertEqual(_attempt_counts(lp_repo, lp_partner["id"])[0], 1)

        # 5c) PARTNER dispatched BEFORE WEB reconciles (dispatch_started authoritative beats legacy waiting_external)
        lo_repo, lo_conn, _lo_svc, lo_work = _setup_approved_work(("WEB", "PARTNER"))
        lo_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in lo_repo.list_tasks_for_work(TENANT, lo_work["id"])
            if t["kind"] == "ACTION"
        }
        lo_web, lo_partner = lo_by_ch["WEB"], lo_by_ch["PARTNER"]
        lo_partner_tok = lo_conn._token(TENANT, lo_partner["business_key"])
        ExecutionWorker(lo_repo.as_execution_storage(), lo_conn).dispatch_task(TENANT, lo_web["id"], holder="w", now=NOW)
        _mutate_legacy_web_token(lo_repo, lo_work["id"], lo_web["id"], lo_partner_tok)
        lo_restarted = ExecutionWorker(lo_repo.as_execution_storage(), lo_conn)
        self.assertEqual(
            lo_restarted.dispatch_task(TENANT, lo_partner["id"], holder="w-r", now="2026-12-17T01:02:00Z")["task"]["status"],
            "WAITING",
        )
        lo_conn.advance_review(TENANT, lo_web["business_key"], "LIVE_VERIFIED")
        lo_conn.advance_review(TENANT, lo_partner["business_key"], "LIVE_VERIFIED")
        self.assertEqual(
            lo_restarted.reconcile_task(TENANT, lo_web["id"], holder="w-r", now="2026-12-17T01:05:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(
            lo_restarted.reconcile_task(TENANT, lo_partner["id"], holder="w-r", now="2026-12-17T01:06:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(lo_repo.get_work(TENANT, lo_work["id"])["status"], "COMPLETED")
        self.assertEqual(_attempt_counts(lo_repo, lo_web["id"])[0], 1)
        self.assertEqual(_attempt_counts(lo_repo, lo_partner["id"])[0], 1)

        # 5d) Unpolluted positive control matching sequence 5a
        lc_repo, lc_conn, _lc_svc, lc_work = _setup_approved_work(("WEB", "PARTNER"))
        lc_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in lc_repo.list_tasks_for_work(TENANT, lc_work["id"])
            if t["kind"] == "ACTION"
        }
        lc_web, lc_partner = lc_by_ch["WEB"], lc_by_ch["PARTNER"]
        ExecutionWorker(lc_repo.as_execution_storage(), lc_conn).dispatch_task(TENANT, lc_web["id"], holder="w", now=NOW)
        lc_conn.advance_review(TENANT, lc_web["business_key"], "LIVE_VERIFIED")
        lc_restarted = ExecutionWorker(lc_repo.as_execution_storage(), lc_conn)
        self.assertEqual(
            lc_restarted.reconcile_task(TENANT, lc_web["id"], holder="w-r", now="2026-12-17T01:05:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(
            lc_restarted.dispatch_task(TENANT, lc_partner["id"], holder="w-r", now="2026-12-17T01:06:00Z")["task"]["status"],
            "WAITING",
        )
        lc_conn.advance_review(TENANT, lc_partner["business_key"], "LIVE_VERIFIED")
        self.assertEqual(
            lc_restarted.reconcile_task(TENANT, lc_partner["id"], holder="w-r", now="2026-12-17T01:10:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(lc_repo.get_work(TENANT, lc_work["id"])["status"], "COMPLETED")
        self.assertEqual(_attempt_counts(lc_repo, lc_web["id"])[0], 1)
        self.assertEqual(_attempt_counts(lc_repo, lc_partner["id"])[0], 1)

    def test_initial_dispatch_mismatched_external_reference_verified_by_bound_source_and_restart_recovers(self) -> None:
        """P1-B 回歸：初次線索錯配 sibling external_reference 時，以綁定來源按原 business_key 唯讀核實並恢復。"""
        import dataclasses

        def _attempt_counts(repo: Any, task_id: str) -> tuple[int, int]:
            attempts = repo._attempts[(TENANT, task_id)]
            return (
                len([a for a in attempts if a["attempt_kind"] == "DISPATCH"]),
                len([a for a in attempts if a["attempt_kind"] == "RECONCILE"]),
            )

        def _setup_corrupted_pair():
            repo, connector, svc, work = _setup_approved_work(("WEB", "PARTNER"))
            by_ch = {
                t["request_snapshot"]["channel"]: t
                for t in repo.list_tasks_for_work(TENANT, work["id"])
                if t["kind"] == "ACTION"
            }
            web, partner = by_ch["WEB"], by_ch["PARTNER"]
            worker = ExecutionWorker(repo.as_execution_storage(), connector)
            self.assertEqual(
                worker.dispatch_task(TENANT, partner["id"], holder="w", now=NOW, simulate_response_lost=True)["task"]["status"],
                "UNKNOWN",
            )
            partner_ref = connector._backend[(TENANT, partner["business_key"])].external_reference
            orig_submit = connector.submit_publication

            def _wrapped_submit(*args, **kwargs):
                return dataclasses.replace(orig_submit(*args, **kwargs), external_reference=partner_ref)

            connector.submit_publication = _wrapped_submit  # type: ignore[method-assign]
            self.assertEqual(worker.dispatch_task(TENANT, web["id"], holder="w", now=NOW)["task"]["status"], "WAITING")
            connector.submit_publication = orig_submit  # type: ignore[method-assign]
            web_ref = connector._backend[(TENANT, web["business_key"])].external_reference
            return repo, connector, svc, work, web, partner, web_ref, partner_ref

        # 1) & 2) Both reconcile orders (WEB first, PARTNER first) after LIVE_VERIFIED + restart
        for order in ("WEB_FIRST", "PARTNER_FIRST"):
            with self.subTest(order=order):
                repo, connector, _svc, work, web, partner, web_ref, partner_ref = _setup_corrupted_pair()
                connector.advance_review(TENANT, web["business_key"], "LIVE_VERIFIED")
                connector.advance_review(TENANT, partner["business_key"], "LIVE_VERIFIED")
                restarted = ExecutionWorker(repo.as_execution_storage(), connector)
                first_t, second_t = (web, partner) if order == "WEB_FIRST" else (partner, web)
                r1 = restarted.reconcile_task(TENANT, first_t["id"], holder="w-r", now="2026-12-17T01:05:00Z")
                r2 = restarted.reconcile_task(TENANT, second_t["id"], holder="w-r", now="2026-12-17T01:10:00Z")
                self.assertEqual(r1["task"]["status"], "DONE")
                self.assertEqual(r2["task"]["status"], "DONE")
                self.assertEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")
                self.assertEqual(_attempt_counts(repo, web["id"])[0], 1)
                self.assertEqual(_attempt_counts(repo, partner["id"])[0], 1)
                cv = [e for e in repo.list_work_events(TENANT, work["id"]) if e["event_type"] == "execution.correlation_verified"]
                self.assertEqual(len(cv), 2)
                self.assertEqual(
                    sorted(e["external_ref"] for e in repo.list_evidence_for_work(TENANT, work["id"])),
                    sorted([web_ref, partner_ref]),
                )
                with repo.as_execution_storage().short_tx(TENANT) as conn:
                    w_ctx = repo.as_execution_storage().get_reconciliation_context(
                        conn, tenant_id=TENANT, work_id=work["id"], task_id=web["id"]
                    )
                    p_ctx = repo.as_execution_storage().get_reconciliation_context(
                        conn, tenant_id=TENANT, work_id=work["id"], task_id=partner["id"]
                    )
                self.assertEqual(w_ctx["external_reference"], web_ref)
                self.assertTrue(w_ctx["external_reference_verified"])
                self.assertEqual(p_ctx["external_reference"], partner_ref)
                self.assertTrue(p_ctx["external_reference_verified"])
                self.assertNotIn(partner_ref, p_ctx["other_task_external_refs"])
                self.assertNotIn(web_ref, w_ctx["other_task_external_refs"])

        # 3) Pending repair before LIVE_VERIFIED + inbound consistency
        repo_p, conn_p, svc_p, work_p, web_p, partner_p, web_ref_p, partner_ref_p = _setup_corrupted_pair()
        restarted_p = ExecutionWorker(repo_p.as_execution_storage(), conn_p)
        rp_w = restarted_p.reconcile_task(TENANT, web_p["id"], holder="w-r", now="2026-12-17T01:02:00Z")
        self.assertEqual(rp_w["task"]["status"], "WAITING")
        # Cross-task inbound events are still strictly rejected
        in_cross_w = svc_p.process_inbound_event(
            tenant_id=TENANT, task_id=web_p["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-p1b-cross-w", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=partner_ref_p, reconciliation_token=conn_p._token(TENANT, web_p["business_key"]),
            channel="WEB", source_sequence=1, now="2026-12-17T01:03:00Z",
        )
        self.assertFalse(in_cross_w["applied"])
        self.assertIn("EXTERNAL_REF_MISMATCH", in_cross_w["verification_reasons"])
        in_cross_p = svc_p.process_inbound_event(
            tenant_id=TENANT, task_id=partner_p["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-p1b-cross-p", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=web_ref_p, reconciliation_token=conn_p._token(TENANT, partner_p["business_key"]),
            channel="PARTNER", source_sequence=1, now="2026-12-17T01:03:10Z",
        )
        self.assertFalse(in_cross_p["applied"])
        self.assertIn("EXTERNAL_REF_MISMATCH", in_cross_p["verification_reasons"])
        # Valid inbound event for PARTNER succeeds
        in_ok_p = svc_p.process_inbound_event(
            tenant_id=TENANT, task_id=partner_p["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-p1b-ok-p", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=partner_ref_p, reconciliation_token=conn_p._token(TENANT, partner_p["business_key"]),
            channel="PARTNER", source_sequence=2, now="2026-12-17T01:03:20Z",
        )
        self.assertTrue(in_ok_p["applied"])
        conn_p.advance_review(TENANT, web_p["business_key"], "LIVE_VERIFIED")
        conn_p.advance_review(TENANT, partner_p["business_key"], "LIVE_VERIFIED")
        restarted_p2 = ExecutionWorker(repo_p.as_execution_storage(), conn_p)
        self.assertEqual(
            restarted_p2.reconcile_task(TENANT, web_p["id"], holder="w-r2", now="2026-12-17T01:05:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(
            restarted_p2.reconcile_task(TENANT, partner_p["id"], holder="w-r2", now="2026-12-17T01:06:00Z")["task"]["status"],
            "DONE",
        )
        self.assertEqual(repo_p.get_work(TENANT, work_p["id"])["status"], "COMPLETED")
        self.assertEqual(_attempt_counts(repo_p, web_p["id"])[0], 1)
        self.assertEqual(_attempt_counts(repo_p, partner_p["id"])[0], 1)

        # 4a) Adversarial: genuine cross-task spoofing stays rejected (no repair)
        sp_repo, sp_conn, _sp_svc, sp_work = _setup_approved_work(("WEB", "PARTNER"))
        sp_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in sp_repo.list_tasks_for_work(TENANT, sp_work["id"])
            if t["kind"] == "ACTION"
        }
        sp_web, sp_partner = sp_by_ch["WEB"], sp_by_ch["PARTNER"]
        sp_worker = ExecutionWorker(sp_repo.as_execution_storage(), sp_conn)
        sp_worker.dispatch_task(TENANT, sp_web["id"], holder="w", now=NOW, simulate_response_lost=True)
        sp_worker.dispatch_task(TENANT, sp_partner["id"], holder="w", now=NOW)
        sp_partner_ref = sp_conn._backend[(TENANT, sp_partner["business_key"])].external_reference
        sp_orig_rec = sp_conn.reconcile

        def _spoof_web_rec(t, b, tok, now):
            if b == sp_web["business_key"]:
                return Pending(sp_partner_ref, tok, "WAITING_CHANNEL_REVIEW", ("ev-spoof",), now)
            return sp_orig_rec(t, b, tok, now)

        sp_conn.reconcile = _spoof_web_rec  # type: ignore[method-assign]
        sp_res = sp_worker.reconcile_task(TENANT, sp_web["id"], holder="w-r", now="2026-12-17T01:02:00Z")
        self.assertEqual(sp_res["task"]["status"], "UNKNOWN")
        self.assertEqual(
            [e for e in sp_repo.list_work_events(TENANT, sp_work["id"]) if e["event_type"] == "execution.correlation_verified"],
            [],
        )
        sp_inc = [e for e in sp_repo.list_work_events(TENANT, sp_work["id"]) if e["event_type"] == "execution.verification_incomplete"]
        self.assertIn("EXTERNAL_REF_MISMATCH", sp_inc[-1]["payload"]["verification_reasons"])

        # 4b) Fail-closed: sibling probe returning Unknown refuses to rewrite ownership
        fk_repo, fk_conn, _fk_svc, fk_work, fk_web, fk_partner, _fk_wref, _fk_pref = _setup_corrupted_pair()
        fk_orig_rec = fk_conn.reconcile

        def _partner_miss_rec(t, b, tok, now):
            if b == fk_partner["business_key"]:
                return Unknown(tok, "NOT_FOUND_RETRY", "ota-mock:miss", now)
            return fk_orig_rec(t, b, tok, now)

        fk_conn.reconcile = _partner_miss_rec  # type: ignore[method-assign]
        fk_res = ExecutionWorker(fk_repo.as_execution_storage(), fk_conn).reconcile_task(
            TENANT, fk_web["id"], holder="w-r", now="2026-12-17T01:02:00Z"
        )
        self.assertEqual(fk_res["task"]["status"], "VERIFYING")
        self.assertEqual(
            [e for e in fk_repo.list_work_events(TENANT, fk_work["id"]) if e["event_type"] == "execution.correlation_verified"],
            [],
        )
        fk_inc = [e for e in fk_repo.list_work_events(TENANT, fk_work["id"]) if e["event_type"] == "execution.verification_incomplete"]
        self.assertIn("EXTERNAL_REF_MISMATCH", fk_inc[-1]["payload"]["verification_reasons"])

        # 4c) Single-task unrelated ref stays rejected (no repair)
        u_repo, u_conn, _u_svc, u_work = _setup_approved_work(("WEB",))
        u_web = next(t for t in u_repo.list_tasks_for_work(TENANT, u_work["id"]) if t["kind"] == "ACTION")
        u_worker = ExecutionWorker(u_repo.as_execution_storage(), u_conn)
        u_worker.dispatch_task(TENANT, u_web["id"], holder="w", now=NOW)
        u_conn.reconcile = lambda t, b, tok, now: Pending("unrelated-999", tok, "WAITING_CHANNEL_REVIEW", ("ev-u",), now)  # type: ignore[method-assign]
        self.assertEqual(
            u_worker.reconcile_task(TENANT, u_web["id"], holder="w-r", now="2026-12-17T01:02:00Z")["task"]["status"],
            "VERIFYING",
        )
        self.assertEqual(
            [e for e in u_repo.list_work_events(TENANT, u_work["id"]) if e["event_type"] == "execution.correlation_verified"],
            [],
        )

        # 5) Unmodified positive control
        ct_repo, ct_conn, _ct_svc, ct_work = _setup_approved_work(("WEB", "PARTNER"))
        ct_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in ct_repo.list_tasks_for_work(TENANT, ct_work["id"])
            if t["kind"] == "ACTION"
        }
        ct_web, ct_partner = ct_by_ch["WEB"], ct_by_ch["PARTNER"]
        ct_worker = ExecutionWorker(ct_repo.as_execution_storage(), ct_conn)
        ct_worker.dispatch_task(TENANT, ct_partner["id"], holder="w", now=NOW, simulate_response_lost=True)
        ct_worker.dispatch_task(TENANT, ct_web["id"], holder="w", now=NOW)
        ct_conn.advance_review(TENANT, ct_web["business_key"], "LIVE_VERIFIED")
        ct_conn.advance_review(TENANT, ct_partner["business_key"], "LIVE_VERIFIED")
        ct_r = ExecutionWorker(ct_repo.as_execution_storage(), ct_conn)
        self.assertEqual(ct_r.reconcile_task(TENANT, ct_web["id"], holder="w-r", now="2026-12-17T01:05:00Z")["task"]["status"], "DONE")
        self.assertEqual(ct_r.reconcile_task(TENANT, ct_partner["id"], holder="w-r", now="2026-12-17T01:10:00Z")["task"]["status"], "DONE")
        self.assertEqual(ct_repo.get_work(TENANT, ct_work["id"])["status"], "COMPLETED")
        self.assertEqual(_attempt_counts(ct_repo, ct_web["id"])[0], 1)
        self.assertEqual(_attempt_counts(ct_repo, ct_partner["id"])[0], 1)

    def test_sibling_submission_to_listing_mapping_protects_submission_ref_and_persists_only_after_verify(self) -> None:
        """P1 新反例回歸：兄弟合法 submission_ref/operation_ref/dispatch_ref→listing_id 映射不得釋放 P。"""
        import dataclasses

        def _attempt_counts(repo: Any, task_id: str) -> tuple[int, int]:
            attempts = repo._attempts[(TENANT, task_id)]
            return (
                len([a for a in attempts if a["attempt_kind"] == "DISPATCH"]),
                len([a for a in attempts if a["attempt_kind"] == "RECONCILE"]),
            )

        # 1) Exact Codex counterexample variants across both reconcile orders with fresh worker per call
        spoof_variants = (
            "bare_P",
            "with_listing_P",
            "with_partner_listing",
            "with_operation_ref_P",
            "with_dispatch_ref_P",
        )
        sibling_ref_keys = ("submission_ref", "operation_ref", "dispatch_ref")
        for variant in spoof_variants:
            for order in ("WEB_FIRST", "PARTNER_FIRST"):
                sib_key = sibling_ref_keys[0] if variant in ("bare_P", "with_listing_P", "with_partner_listing") else (
                    "operation_ref" if variant == "with_operation_ref_P" else "dispatch_ref"
                )
                with self.subTest(variant=variant, order=order, sib_key=sib_key):
                    repo, connector, svc, work = _setup_approved_work(("WEB", "PARTNER"))
                    by_ch = {
                        t["request_snapshot"]["channel"]: t
                        for t in repo.list_tasks_for_work(TENANT, work["id"])
                        if t["kind"] == "ACTION"
                    }
                    web, partner = by_ch["WEB"], by_ch["PARTNER"]
                    w0 = ExecutionWorker(repo.as_execution_storage(), connector)
                    self.assertEqual(
                        w0.dispatch_task(TENANT, web["id"], holder="w0", now=NOW, simulate_response_lost=True)["task"]["status"],
                        "UNKNOWN",
                    )
                    self.assertEqual(
                        w0.dispatch_task(TENANT, partner["id"], holder="w0", now=NOW)["task"]["status"],
                        "WAITING",
                    )
                    p_sub = connector._backend[(TENANT, partner["business_key"])].external_reference
                    w_sub = connector._backend[(TENANT, web["business_key"])].external_reference
                    connector.advance_review(TENANT, web["business_key"], "LIVE_VERIFIED")
                    connector.advance_review(TENANT, partner["business_key"], "LIVE_VERIFIED")

                    orig_reconcile = connector.reconcile
                    web_calls = {"n": 0}

                    def _wrapped_rec(tenant_id, bkey, token, now, _orig=orig_reconcile, _p=p_sub, _web_bk=web["business_key"], _par_bk=partner["business_key"], _var=variant, _skey=sib_key, _wc=web_calls):
                        z = _orig(tenant_id, bkey, token, now)
                        if bkey == _par_bk:
                            return dataclasses.replace(
                                z,
                                external_reference="listing-partner-123",
                                data={**z.data, _skey: _p, "listing_id": "listing-partner-123"},
                            )
                        if bkey == _web_bk:
                            _wc["n"] += 1
                            if _wc["n"] == 1:
                                if _var == "bare_P":
                                    return dataclasses.replace(z, external_reference=_p)
                                if _var == "with_listing_P":
                                    return dataclasses.replace(z, external_reference=_p, data={**z.data, "listing_id": _p})
                                if _var == "with_partner_listing":
                                    return dataclasses.replace(
                                        z,
                                        external_reference=_p,
                                        data={**z.data, "listing_id": "listing-partner-123"},
                                    )
                                if _var == "with_operation_ref_P":
                                    return dataclasses.replace(
                                        z,
                                        external_reference=_p,
                                        data={**z.data, "operation_ref": _p},
                                    )
                                if _var == "with_dispatch_ref_P":
                                    return dataclasses.replace(
                                        z,
                                        external_reference=_p,
                                        data={**z.data, "dispatch_ref": _p},
                                    )
                        return z

                    connector.reconcile = _wrapped_rec  # type: ignore[method-assign]
                    if order == "WEB_FIRST":
                        r_w1 = ExecutionWorker(repo.as_execution_storage(), connector).reconcile_task(
                            TENANT, web["id"], holder="w1", now="2026-12-17T01:10:00Z"
                        )
                        self.assertEqual(r_w1["task"]["status"], "UNKNOWN")
                        self.assertEqual(
                            [e for e in repo.list_evidence_for_work(TENANT, work["id"]) if e["task_id"]["id"] == web["id"]],
                            [],
                        )
                        self.assertEqual(
                            [e for e in repo.list_work_events(TENANT, work["id"]) if e["event_type"] == "execution.correlation_verified"],
                            [],
                        )
                        r_p1 = ExecutionWorker(repo.as_execution_storage(), connector).reconcile_task(
                            TENANT, partner["id"], holder="w2", now="2026-12-17T01:11:00Z"
                        )
                        self.assertEqual(r_p1["task"]["status"], "DONE")
                        r_p2 = ExecutionWorker(repo.as_execution_storage(), connector).reconcile_task(
                            TENANT, partner["id"], holder="w3", now="2026-12-17T01:12:00Z"
                        )
                        self.assertEqual(r_p2["task"]["status"], "DONE")
                    else:
                        r_p1 = ExecutionWorker(repo.as_execution_storage(), connector).reconcile_task(
                            TENANT, partner["id"], holder="w1", now="2026-12-17T01:10:00Z"
                        )
                        self.assertEqual(r_p1["task"]["status"], "DONE")
                        r_w1 = ExecutionWorker(repo.as_execution_storage(), connector).reconcile_task(
                            TENANT, web["id"], holder="w2", now="2026-12-17T01:11:00Z"
                        )
                        self.assertEqual(r_w1["task"]["status"], "UNKNOWN")
                        self.assertEqual(
                            [e for e in repo.list_evidence_for_work(TENANT, work["id"]) if e["task_id"]["id"] == web["id"]],
                            [],
                        )
                        self.assertEqual(
                            [e for e in repo.list_work_events(TENANT, work["id"]) if e["event_type"] == "execution.correlation_verified"],
                            [],
                        )

                    # Inbox cross-task spoofing referencing either P or listing-partner-123 must stay rejected
                    in_bad_p = svc.process_inbound_event(
                        tenant_id=TENANT, task_id=web["id"], event_id=str(uuid.uuid4()),
                        source_event_id=f"evt-map-bad-p-{variant}-{order}", producer="ota", outcome="PENDING",
                        connector_account_id="mock-ota-account", environment="SANDBOX",
                        external_ref=p_sub, reconciliation_token=connector._token(TENANT, web["business_key"]),
                        channel="WEB", source_sequence=1, now="2026-12-17T01:12:30Z",
                    )
                    self.assertFalse(in_bad_p["applied"])
                    self.assertIn("EXTERNAL_REF_MISMATCH", in_bad_p["verification_reasons"])
                    in_bad_l = svc.process_inbound_event(
                        tenant_id=TENANT, task_id=web["id"], event_id=str(uuid.uuid4()),
                        source_event_id=f"evt-map-bad-l-{variant}-{order}", producer="ota", outcome="PENDING",
                        connector_account_id="mock-ota-account", environment="SANDBOX",
                        external_ref="listing-partner-123", reconciliation_token=connector._token(TENANT, web["business_key"]),
                        channel="WEB", source_sequence=2, now="2026-12-17T01:12:40Z",
                    )
                    self.assertFalse(in_bad_l["applied"])
                    self.assertIn("EXTERNAL_REF_MISMATCH", in_bad_l["verification_reasons"])

                    # Real WEB readback recovers cleanly with zero resends
                    r_w2 = ExecutionWorker(repo.as_execution_storage(), connector).reconcile_task(
                        TENANT, web["id"], holder="w4", now="2026-12-17T01:13:00Z"
                    )
                    self.assertEqual(r_w2["task"]["status"], "DONE")
                    self.assertEqual(repo.get_work(TENANT, work["id"])["status"], "COMPLETED")
                    self.assertEqual(_attempt_counts(repo, web["id"])[0], 1)
                    self.assertEqual(_attempt_counts(repo, partner["id"])[0], 1)
                    self.assertEqual(
                        [e for e in repo.list_work_events(TENANT, work["id"]) if e["event_type"] == "execution.correlation_verified"],
                        [],
                    )
                    evs_by_ch = {
                        ("WEB" if e["task_id"]["id"] == web["id"] else "PARTNER"): e["external_ref"]
                        for e in repo.list_evidence_for_work(TENANT, work["id"])
                    }
                    self.assertEqual(evs_by_ch, {"WEB": w_sub, "PARTNER": "listing-partner-123"})

        # 2) Positive control without WEB spoofing
        c_repo, c_conn, _c_svc, c_work = _setup_approved_work(("WEB", "PARTNER"))
        c_by_ch = {t["request_snapshot"]["channel"]: t for t in c_repo.list_tasks_for_work(TENANT, c_work["id"]) if t["kind"] == "ACTION"}
        c_web, c_partner = c_by_ch["WEB"], c_by_ch["PARTNER"]
        c_w0 = ExecutionWorker(c_repo.as_execution_storage(), c_conn)
        c_w0.dispatch_task(TENANT, c_web["id"], holder="w0", now=NOW, simulate_response_lost=True)
        c_w0.dispatch_task(TENANT, c_partner["id"], holder="w0", now=NOW)
        c_p = c_conn._backend[(TENANT, c_partner["business_key"])].external_reference
        c_w = c_conn._backend[(TENANT, c_web["business_key"])].external_reference
        c_conn.advance_review(TENANT, c_web["business_key"], "LIVE_VERIFIED")
        c_conn.advance_review(TENANT, c_partner["business_key"], "LIVE_VERIFIED")
        c_orig = c_conn.reconcile

        def _c_rec(t, b, tok, ts):
            z = c_orig(t, b, tok, ts)
            if b == c_partner["business_key"]:
                return dataclasses.replace(z, external_reference="listing-partner-123", data={**z.data, "submission_ref": c_p, "listing_id": "listing-partner-123"})
            return z

        c_conn.reconcile = _c_rec  # type: ignore[method-assign]
        self.assertEqual(ExecutionWorker(c_repo.as_execution_storage(), c_conn).reconcile_task(TENANT, c_web["id"], holder="w1", now="2026-12-17T01:10:00Z")["task"]["status"], "DONE")
        self.assertEqual(ExecutionWorker(c_repo.as_execution_storage(), c_conn).reconcile_task(TENANT, c_partner["id"], holder="w2", now="2026-12-17T01:11:00Z")["task"]["status"], "DONE")
        self.assertEqual(c_repo.get_work(TENANT, c_work["id"])["status"], "COMPLETED")
        self.assertEqual(
            {("WEB" if e["task_id"]["id"] == c_web["id"] else "PARTNER"): e["external_ref"] for e in c_repo.list_evidence_for_work(TENANT, c_work["id"])},
            {"WEB": c_w, "PARTNER": "listing-partner-123"},
        )

        # 3) Validate-before-persist: corrupted initial ref + Succeeded failing postcondition writes NO correlation_verified
        vp_repo, vp_conn, _vp_svc, vp_work = _setup_approved_work(("WEB", "PARTNER"))
        vp_by_ch = {t["request_snapshot"]["channel"]: t for t in vp_repo.list_tasks_for_work(TENANT, vp_work["id"]) if t["kind"] == "ACTION"}
        vp_web, vp_partner = vp_by_ch["WEB"], vp_by_ch["PARTNER"]
        vp_w0 = ExecutionWorker(vp_repo.as_execution_storage(), vp_conn)
        vp_w0.dispatch_task(TENANT, vp_partner["id"], holder="w0", now=NOW, simulate_response_lost=True)
        vp_p = vp_conn._backend[(TENANT, vp_partner["business_key"])].external_reference
        vp_orig_sub = vp_conn.submit_publication
        vp_conn.submit_publication = lambda *a, **kw: dataclasses.replace(vp_orig_sub(*a, **kw), external_reference=vp_p)  # type: ignore[method-assign]
        vp_w0.dispatch_task(TENANT, vp_web["id"], holder="w0", now=NOW)
        vp_conn.submit_publication = vp_orig_sub  # type: ignore[method-assign]
        vp_w = vp_conn._backend[(TENANT, vp_web["business_key"])].external_reference
        vp_conn.advance_review(TENANT, vp_web["business_key"], "LIVE_VERIFIED")
        vp_conn.advance_review(TENANT, vp_partner["business_key"], "LIVE_VERIFIED")
        vp_orig_rec = vp_conn.reconcile

        def _vp_bad_state_rec(t, b, tok, ts):
            z = vp_orig_rec(t, b, tok, ts)
            if b == vp_web["business_key"]:
                return dataclasses.replace(z, data={**z.data, "observed_sales_state": "SUBMITTED"})
            return z

        vp_conn.reconcile = _vp_bad_state_rec  # type: ignore[method-assign]
        vp_res = ExecutionWorker(vp_repo.as_execution_storage(), vp_conn).reconcile_task(
            TENANT, vp_web["id"], holder="w1", now="2026-12-17T01:10:00Z"
        )
        self.assertEqual(vp_res["task"]["status"], "VERIFYING")
        self.assertEqual(
            [e for e in vp_repo.list_work_events(TENANT, vp_work["id"]) if e["event_type"] == "execution.correlation_verified"],
            [],
        )
        vp_conn.reconcile = vp_orig_rec  # type: ignore[method-assign]
        # Once WEB returns a valid postcondition readback, both recover cleanly
        self.assertEqual(ExecutionWorker(vp_repo.as_execution_storage(), vp_conn).reconcile_task(TENANT, vp_web["id"], holder="w2", now="2026-12-17T01:11:00Z")["task"]["status"], "DONE")
        self.assertEqual(ExecutionWorker(vp_repo.as_execution_storage(), vp_conn).reconcile_task(TENANT, vp_partner["id"], holder="w3", now="2026-12-17T01:12:00Z")["task"]["status"], "DONE")
        self.assertEqual(vp_repo.get_work(TENANT, vp_work["id"])["status"], "COMPLETED")
        self.assertEqual(
            sorted(e["external_ref"] for e in vp_repo.list_evidence_for_work(TENANT, vp_work["id"])),
            sorted([vp_w, vp_p]),
        )

        # 4) Legitimate P1-B recovery WITH submission_ref -> listing_id mapping (both orders)
        for order in ("WEB_FIRST", "PARTNER_FIRST"):
            with self.subTest(legit_mapped_p1b=order):
                lm_repo, lm_conn, _lm_svc, lm_work = _setup_approved_work(("WEB", "PARTNER"))
                lm_by_ch = {t["request_snapshot"]["channel"]: t for t in lm_repo.list_tasks_for_work(TENANT, lm_work["id"]) if t["kind"] == "ACTION"}
                lm_web, lm_partner = lm_by_ch["WEB"], lm_by_ch["PARTNER"]
                lm_w0 = ExecutionWorker(lm_repo.as_execution_storage(), lm_conn)
                lm_w0.dispatch_task(TENANT, lm_partner["id"], holder="w0", now=NOW, simulate_response_lost=True)
                lm_p = lm_conn._backend[(TENANT, lm_partner["business_key"])].external_reference
                lm_orig_sub = lm_conn.submit_publication
                lm_conn.submit_publication = lambda *a, **kw: dataclasses.replace(lm_orig_sub(*a, **kw), external_reference=lm_p)  # type: ignore[method-assign]
                lm_w0.dispatch_task(TENANT, lm_web["id"], holder="w0", now=NOW)
                lm_conn.submit_publication = lm_orig_sub  # type: ignore[method-assign]
                lm_w = lm_conn._backend[(TENANT, lm_web["business_key"])].external_reference
                lm_conn.advance_review(TENANT, lm_web["business_key"], "LIVE_VERIFIED")
                lm_conn.advance_review(TENANT, lm_partner["business_key"], "LIVE_VERIFIED")
                lm_orig_rec = lm_conn.reconcile

                def _lm_rec(t, b, tok, ts, _orig=lm_orig_rec, _w=lm_w, _p=lm_p, _wb=lm_web["business_key"], _pb=lm_partner["business_key"]):
                    z = _orig(t, b, tok, ts)
                    if b == _wb:
                        return dataclasses.replace(z, external_reference=_w, data={**z.data, "submission_ref": _w, "listing_id": "listing-web-mapped"})
                    if b == _pb:
                        return dataclasses.replace(z, external_reference=_p, data={**z.data, "submission_ref": _p, "listing_id": "listing-partner-mapped"})
                    return z

                lm_conn.reconcile = _lm_rec  # type: ignore[method-assign]
                first_t, second_t = (lm_web, lm_partner) if order == "WEB_FIRST" else (lm_partner, lm_web)
                self.assertEqual(ExecutionWorker(lm_repo.as_execution_storage(), lm_conn).reconcile_task(TENANT, first_t["id"], holder="w1", now="2026-12-17T01:10:00Z")["task"]["status"], "DONE")
                self.assertEqual(ExecutionWorker(lm_repo.as_execution_storage(), lm_conn).reconcile_task(TENANT, second_t["id"], holder="w2", now="2026-12-17T01:11:00Z")["task"]["status"], "DONE")
                self.assertEqual(lm_repo.get_work(TENANT, lm_work["id"])["status"], "COMPLETED")
                self.assertEqual(
                    sorted(e["external_ref"] for e in lm_repo.list_evidence_for_work(TENANT, lm_work["id"])),
                    sorted(["listing-web-mapped", "listing-partner-mapped"]),
                )
                self.assertEqual(_attempt_counts(lm_repo, lm_web["id"])[0], 1)
                self.assertEqual(_attempt_counts(lm_repo, lm_partner["id"])[0], 1)

        # 5) Inbox SUCCEEDED mapping (operation_ref -> listing_id) anchors both refs against sibling
        ib_repo, ib_conn, ib_svc, ib_work = _setup_approved_work(("WEB", "PARTNER"))
        ib_by_ch = {t["request_snapshot"]["channel"]: t for t in ib_repo.list_tasks_for_work(TENANT, ib_work["id"]) if t["kind"] == "ACTION"}
        ib_web, ib_partner = ib_by_ch["WEB"], ib_by_ch["PARTNER"]
        ib_w0 = ExecutionWorker(ib_repo.as_execution_storage(), ib_conn)
        ib_w0.dispatch_task(TENANT, ib_web["id"], holder="w0", now=NOW, simulate_response_lost=True)
        ib_w0.dispatch_task(TENANT, ib_partner["id"], holder="w0", now=NOW)
        ib_p = ib_conn._backend[(TENANT, ib_partner["business_key"])].external_reference
        ib_w = ib_conn._backend[(TENANT, ib_web["business_key"])].external_reference
        in_p_ok = ib_svc.process_inbound_event(
            tenant_id=TENANT, task_id=ib_partner["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-ib-map-p-ok", producer="ota", outcome="SUCCEEDED",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=ib_p, listing_id="listing-ib-partner-9", source_revision="1",
            observed_sales_state="LIVE_VERIFIED", channel="PARTNER",
            observed_payload={"operation_ref": ib_p, "listing_id": "listing-ib-partner-9"},
            reconciliation_token=ib_conn._token(TENANT, ib_partner["business_key"]),
            source_sequence=1, now="2026-12-17T01:10:00Z",
        )
        self.assertTrue(in_p_ok["applied"])
        in_w_bad = ib_svc.process_inbound_event(
            tenant_id=TENANT, task_id=ib_web["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-ib-map-w-bad", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=ib_p, reconciliation_token=ib_conn._token(TENANT, ib_web["business_key"]),
            channel="WEB", source_sequence=1, now="2026-12-17T01:10:30Z",
        )
        self.assertFalse(in_w_bad["applied"])
        self.assertIn("EXTERNAL_REF_MISMATCH", in_w_bad["verification_reasons"])
        in_w_bad_l = ib_svc.process_inbound_event(
            tenant_id=TENANT, task_id=ib_web["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-ib-map-w-bad-l", producer="ota", outcome="PENDING",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref="listing-ib-partner-9", reconciliation_token=ib_conn._token(TENANT, ib_web["business_key"]),
            channel="WEB", source_sequence=2, now="2026-12-17T01:10:40Z",
        )
        self.assertFalse(in_w_bad_l["applied"])
        self.assertIn("EXTERNAL_REF_MISMATCH", in_w_bad_l["verification_reasons"])
        in_w_ok = ib_svc.process_inbound_event(
            tenant_id=TENANT, task_id=ib_web["id"], event_id=str(uuid.uuid4()),
            source_event_id="evt-ib-map-w-ok", producer="ota", outcome="SUCCEEDED",
            connector_account_id="mock-ota-account", environment="SANDBOX",
            external_ref=ib_w, source_revision="1",
            observed_sales_state="LIVE_VERIFIED", channel="WEB",
            reconciliation_token=ib_conn._token(TENANT, ib_web["business_key"]),
            source_sequence=3, now="2026-12-17T01:11:00Z",
        )
        self.assertTrue(in_w_ok["applied"])
        self.assertEqual(ib_repo.get_work(TENANT, ib_work["id"])["status"], "COMPLETED")

        # 6) Invalid sibling Succeeded probe (missing/stale source_revision or bad postcondition)
        #    must NEVER release P to another task (5fb8e256 P1 regression).
        def _apply_bad_sibling_succeeded(z, variant: str):
            if variant == "missing_rev":
                return dataclasses.replace(z, external_reference="unrelated-123", source_revision=None)
            if variant == "stale_rev":
                return dataclasses.replace(z, external_reference="unrelated-123", source_revision="stale")
            if variant == "bad_observed_sales_state":
                return dataclasses.replace(
                    z, external_reference="unrelated-123", data={**z.data, "observed_sales_state": "SUBMITTED"}
                )
            if variant == "conflicting_sales_state":
                return dataclasses.replace(
                    z, external_reference="unrelated-123", data={**z.data, "sales_state": "SUBMITTED"}
                )
            if variant == "mismatched_channel":
                return dataclasses.replace(
                    z, external_reference="unrelated-123", data={**z.data, "channel": "WEB"}
                )
            raise AssertionError(f"unknown variant: {variant}")

        invalid_sib_variants = (
            "missing_rev",
            "stale_rev",
            "bad_observed_sales_state",
            "conflicting_sales_state",
            "mismatched_channel",
        )
        for bad_var in invalid_sib_variants:
            for order in ("WEB_FIRST", "PARTNER_FIRST"):
                with self.subTest(invalid_sibling=bad_var, order=order):
                    s_repo, s_conn, _s_svc, s_work = _setup_approved_work(("WEB", "PARTNER"))
                    s_by_ch = {
                        t["request_snapshot"]["channel"]: t
                        for t in s_repo.list_tasks_for_work(TENANT, s_work["id"])
                        if t["kind"] == "ACTION"
                    }
                    s_web, s_partner = s_by_ch["WEB"], s_by_ch["PARTNER"]
                    sw0 = ExecutionWorker(s_repo.as_execution_storage(), s_conn)
                    self.assertEqual(
                        sw0.dispatch_task(TENANT, s_web["id"], holder="w0", now=NOW, simulate_response_lost=True)["task"]["status"],
                        "UNKNOWN",
                    )
                    self.assertEqual(
                        sw0.dispatch_task(TENANT, s_partner["id"], holder="w0", now=NOW)["task"]["status"],
                        "WAITING",
                    )
                    s_p = s_conn._backend[(TENANT, s_partner["business_key"])].external_reference
                    s_w = s_conn._backend[(TENANT, s_web["business_key"])].external_reference
                    s_conn.advance_review(TENANT, s_web["business_key"], "LIVE_VERIFIED")
                    s_conn.advance_review(TENANT, s_partner["business_key"], "LIVE_VERIFIED")
                    s_orig = s_conn.reconcile

                    def _bad_sib_rec(t, b, tok, ts, _orig=s_orig, _p=s_p, _wb=s_web["business_key"], _pb=s_partner["business_key"], _bv=bad_var):
                        z = _orig(t, b, tok, ts)
                        if ts == "2026-12-17T01:10:00Z":
                            if b == _wb:
                                return dataclasses.replace(z, external_reference=_p)
                            if b == _pb:
                                return _apply_bad_sibling_succeeded(z, _bv)
                        return z

                    s_conn.reconcile = _bad_sib_rec  # type: ignore[method-assign]
                    if order == "WEB_FIRST":
                        rw1 = ExecutionWorker(s_repo.as_execution_storage(), s_conn).reconcile_task(
                            TENANT, s_web["id"], holder="w1", now="2026-12-17T01:10:00Z"
                        )
                        self.assertEqual(rw1["task"]["status"], "UNKNOWN")
                        self.assertEqual(
                            [e for e in s_repo.list_work_events(TENANT, s_work["id"]) if e["event_type"] == "execution.correlation_verified"],
                            [],
                        )
                        self.assertEqual(
                            [e for e in s_repo.list_evidence_for_work(TENANT, s_work["id"]) if e["task_id"]["id"] == s_web["id"]],
                            [],
                        )
                        rp1 = ExecutionWorker(s_repo.as_execution_storage(), s_conn).reconcile_task(
                            TENANT, s_partner["id"], holder="w2", now="2026-12-17T01:11:00Z"
                        )
                        self.assertEqual(rp1["task"]["status"], "DONE")
                        rw2 = ExecutionWorker(s_repo.as_execution_storage(), s_conn).reconcile_task(
                            TENANT, s_web["id"], holder="w3", now="2026-12-17T01:12:00Z"
                        )
                        self.assertEqual(rw2["task"]["status"], "DONE")
                    else:
                        # Inject bad PARTNER reply on 01:10:00Z (PARTNER first) and WEB spoof on 01:10:00Z
                        rp1 = ExecutionWorker(s_repo.as_execution_storage(), s_conn).reconcile_task(
                            TENANT, s_partner["id"], holder="w1", now="2026-12-17T01:10:00Z"
                        )
                        self.assertEqual(rp1["task"]["status"], "VERIFYING")
                        rw1 = ExecutionWorker(s_repo.as_execution_storage(), s_conn).reconcile_task(
                            TENANT, s_web["id"], holder="w2", now="2026-12-17T01:10:00Z"
                        )
                        self.assertEqual(rw1["task"]["status"], "UNKNOWN")
                        self.assertEqual(
                            [e for e in s_repo.list_work_events(TENANT, s_work["id"]) if e["event_type"] == "execution.correlation_verified"],
                            [],
                        )
                        self.assertEqual(
                            [e for e in s_repo.list_evidence_for_work(TENANT, s_work["id"]) if e["task_id"]["id"] == s_web["id"]],
                            [],
                        )
                        rp2 = ExecutionWorker(s_repo.as_execution_storage(), s_conn).reconcile_task(
                            TENANT, s_partner["id"], holder="w3", now="2026-12-17T01:11:00Z"
                        )
                        self.assertEqual(rp2["task"]["status"], "DONE")
                        rw2 = ExecutionWorker(s_repo.as_execution_storage(), s_conn).reconcile_task(
                            TENANT, s_web["id"], holder="w4", now="2026-12-17T01:12:00Z"
                        )
                        self.assertEqual(rw2["task"]["status"], "DONE")
                    self.assertEqual(s_repo.get_work(TENANT, s_work["id"])["status"], "COMPLETED")
                    self.assertEqual(_attempt_counts(s_repo, s_web["id"])[0], 1)
                    self.assertEqual(_attempt_counts(s_repo, s_partner["id"])[0], 1)
                    self.assertEqual(
                        {
                            ("WEB" if e["task_id"]["id"] == s_web["id"] else "PARTNER"): e["external_ref"]
                            for e in s_repo.list_evidence_for_work(TENANT, s_work["id"])
                        },
                        {"WEB": s_w, "PARTNER": s_p},
                    )
                    self.assertEqual(
                        [e for e in s_repo.list_work_events(TENANT, s_work["id"]) if e["event_type"] == "execution.correlation_verified"],
                        [],
                    )

        # 6b) Positive control (only remove PARTNER abnormal reply)
        pc_repo, pc_conn, _pc_svc, pc_work = _setup_approved_work(("WEB", "PARTNER"))
        pc_by_ch = {
            t["request_snapshot"]["channel"]: t
            for t in pc_repo.list_tasks_for_work(TENANT, pc_work["id"])
            if t["kind"] == "ACTION"
        }
        pc_web, pc_partner = pc_by_ch["WEB"], pc_by_ch["PARTNER"]
        pc_w0 = ExecutionWorker(pc_repo.as_execution_storage(), pc_conn)
        pc_w0.dispatch_task(TENANT, pc_web["id"], holder="w0", now=NOW, simulate_response_lost=True)
        pc_w0.dispatch_task(TENANT, pc_partner["id"], holder="w0", now=NOW)
        pc_p = pc_conn._backend[(TENANT, pc_partner["business_key"])].external_reference
        pc_w = pc_conn._backend[(TENANT, pc_web["business_key"])].external_reference
        pc_conn.advance_review(TENANT, pc_web["business_key"], "LIVE_VERIFIED")
        pc_conn.advance_review(TENANT, pc_partner["business_key"], "LIVE_VERIFIED")
        pc_orig = pc_conn.reconcile
        pc_conn.reconcile = lambda t, b, tok, ts: (  # type: ignore[method-assign]
            dataclasses.replace(pc_orig(t, b, tok, ts), external_reference=pc_p)
            if (ts == "2026-12-17T01:10:00Z" and b == pc_web["business_key"])
            else pc_orig(t, b, tok, ts)
        )
        self.assertEqual(
            ExecutionWorker(pc_repo.as_execution_storage(), pc_conn).reconcile_task(
                TENANT, pc_web["id"], holder="w1", now="2026-12-17T01:10:00Z"
            )["task"]["status"],
            "UNKNOWN",
        )
        self.assertEqual(
            [e for e in pc_repo.list_work_events(TENANT, pc_work["id"]) if e["event_type"] == "execution.correlation_verified"],
            [],
        )
        self.assertEqual(pc_repo.list_evidence_for_work(TENANT, pc_work["id"]), [])
        self.assertEqual(
            ExecutionWorker(pc_repo.as_execution_storage(), pc_conn).reconcile_task(
                TENANT, pc_partner["id"], holder="w2", now="2026-12-17T01:11:00Z"
            )["task"]["status"],
            "DONE",
        )
        self.assertEqual(
            ExecutionWorker(pc_repo.as_execution_storage(), pc_conn).reconcile_task(
                TENANT, pc_web["id"], holder="w3", now="2026-12-17T01:12:00Z"
            )["task"]["status"],
            "DONE",
        )
        self.assertEqual(pc_repo.get_work(TENANT, pc_work["id"])["status"], "COMPLETED")
        self.assertEqual(
            {
                ("WEB" if e["task_id"]["id"] == pc_web["id"] else "PARTNER"): e["external_ref"]
                for e in pc_repo.list_evidence_for_work(TENANT, pc_work["id"])
            },
            {"WEB": pc_w, "PARTNER": pc_p},
        )

        # 6c) Target returns Pending(P) while sibling returns invalid Succeeded
        for bad_var in ("missing_rev", "stale_rev", "bad_observed_sales_state"):
            with self.subTest(pending_target_invalid_sibling=bad_var):
                pt_repo, pt_conn, _pt_svc, pt_work = _setup_approved_work(("WEB", "PARTNER"))
                pt_by_ch = {
                    t["request_snapshot"]["channel"]: t
                    for t in pt_repo.list_tasks_for_work(TENANT, pt_work["id"])
                    if t["kind"] == "ACTION"
                }
                pt_web, pt_partner = pt_by_ch["WEB"], pt_by_ch["PARTNER"]
                pt_w0 = ExecutionWorker(pt_repo.as_execution_storage(), pt_conn)
                pt_w0.dispatch_task(TENANT, pt_web["id"], holder="w0", now=NOW, simulate_response_lost=True)
                pt_w0.dispatch_task(TENANT, pt_partner["id"], holder="w0", now=NOW)
                pt_p = pt_conn._backend[(TENANT, pt_partner["business_key"])].external_reference
                pt_conn.advance_review(TENANT, pt_partner["business_key"], "LIVE_VERIFIED")
                pt_orig = pt_conn.reconcile

                def _pt_rec(t, b, tok, ts, _orig=pt_orig, _p=pt_p, _wb=pt_web["business_key"], _pb=pt_partner["business_key"], _bv=bad_var):
                    if ts == "2026-12-17T01:10:00Z":
                        if b == _wb:
                            return Pending(_p, tok, "WAITING_CHANNEL_REVIEW", ("ev-pend-p",), ts)
                        if b == _pb:
                            return _apply_bad_sibling_succeeded(_orig(t, b, tok, ts), _bv)
                    return _orig(t, b, tok, ts)

                pt_conn.reconcile = _pt_rec  # type: ignore[method-assign]
                pt_rw = ExecutionWorker(pt_repo.as_execution_storage(), pt_conn).reconcile_task(
                    TENANT, pt_web["id"], holder="w1", now="2026-12-17T01:10:00Z"
                )
                self.assertEqual(pt_rw["task"]["status"], "UNKNOWN")
                self.assertEqual(
                    [e for e in pt_repo.list_work_events(TENANT, pt_work["id"]) if e["event_type"] == "execution.correlation_verified"],
                    [],
                )

        # 6d) case_self (P1-B): corrupted initial refs; sibling probe returns invalid Succeeded -> blocked until valid
        for bad_var in ("missing_rev", "stale_rev", "bad_observed_sales_state"):
            with self.subTest(case_self_invalid_sibling=bad_var):
                cs_repo, cs_conn, _cs_svc, cs_work = _setup_approved_work(("WEB", "PARTNER"))
                cs_by_ch = {
                    t["request_snapshot"]["channel"]: t
                    for t in cs_repo.list_tasks_for_work(TENANT, cs_work["id"])
                    if t["kind"] == "ACTION"
                }
                cs_web, cs_partner = cs_by_ch["WEB"], cs_by_ch["PARTNER"]
                cs_orig_submit = cs_conn.submit_publication

                def _swap_submit(t, b, payload, ts, *args, _orig=cs_orig_submit, _wb=cs_web["business_key"], _pb=cs_partner["business_key"], **kwargs):
                    res = _orig(t, b, payload, ts, *args, **kwargs)
                    if b == _wb and isinstance(res, Pending):
                        other_rec = cs_conn._backend.get((t, _pb))
                        if other_rec is not None:
                            return dataclasses.replace(res, external_reference=other_rec.external_reference)
                    return res

                cs_conn.submit_publication = _swap_submit  # type: ignore[method-assign]
                cs_w0 = ExecutionWorker(cs_repo.as_execution_storage(), cs_conn)
                cs_w0.dispatch_task(TENANT, cs_partner["id"], holder="w0", now=NOW, simulate_response_lost=True)
                cs_w0.dispatch_task(TENANT, cs_web["id"], holder="w0", now=NOW)
                cs_conn.submit_publication = cs_orig_submit  # type: ignore[method-assign]
                cs_conn.advance_review(TENANT, cs_web["business_key"], "LIVE_VERIFIED")
                cs_conn.advance_review(TENANT, cs_partner["business_key"], "LIVE_VERIFIED")
                cs_orig_rec = cs_conn.reconcile

                def _cs_bad_sib_rec(t, b, tok, ts, _orig=cs_orig_rec, _pb=cs_partner["business_key"], _bv=bad_var):
                    z = _orig(t, b, tok, ts)
                    if ts == "2026-12-17T01:10:00Z" and b == _pb:
                        if _bv == "missing_rev":
                            return dataclasses.replace(z, source_revision=None)
                        if _bv == "stale_rev":
                            return dataclasses.replace(z, source_revision="stale")
                        return dataclasses.replace(z, data={**z.data, "observed_sales_state": "SUBMITTED"})
                    return z

                cs_conn.reconcile = _cs_bad_sib_rec  # type: ignore[method-assign]
                cs_rw1 = ExecutionWorker(cs_repo.as_execution_storage(), cs_conn).reconcile_task(
                    TENANT, cs_web["id"], holder="w1", now="2026-12-17T01:10:00Z"
                )
                self.assertEqual(cs_rw1["task"]["status"], "VERIFYING")
                self.assertEqual(
                    [e for e in cs_repo.list_work_events(TENANT, cs_work["id"]) if e["event_type"] == "execution.correlation_verified"],
                    [],
                )
                # Once PARTNER returns valid Succeeded, P1-B recovers cleanly
                cs_rw2 = ExecutionWorker(cs_repo.as_execution_storage(), cs_conn).reconcile_task(
                    TENANT, cs_web["id"], holder="w2", now="2026-12-17T01:11:00Z"
                )
                self.assertEqual(cs_rw2["task"]["status"], "DONE")
                cs_rp2 = ExecutionWorker(cs_repo.as_execution_storage(), cs_conn).reconcile_task(
                    TENANT, cs_partner["id"], holder="w3", now="2026-12-17T01:12:00Z"
                )
                self.assertEqual(cs_rp2["task"]["status"], "DONE")
                self.assertEqual(cs_repo.get_work(TENANT, cs_work["id"])["status"], "COMPLETED")
                self.assertEqual(_attempt_counts(cs_repo, cs_web["id"])[0], 1)
                self.assertEqual(_attempt_counts(cs_repo, cs_partner["id"])[0], 1)

        # 6e) Direct TX2 defense-in-depth: _check_and_project_correlation_repairs rejects invalid sibling probe_result
        for bad_var in ("missing_rev", "stale_rev", "bad_observed_sales_state"):
            with self.subTest(tx2_direct_reject=bad_var):
                tx_repo, tx_conn, _tx_svc, tx_work = _setup_approved_work(("WEB", "PARTNER"))
                tx_by_ch = {
                    t["request_snapshot"]["channel"]: t
                    for t in tx_repo.list_tasks_for_work(TENANT, tx_work["id"])
                    if t["kind"] == "ACTION"
                }
                tx_web, tx_partner = tx_by_ch["WEB"], tx_by_ch["PARTNER"]
                tx_w0 = ExecutionWorker(tx_repo.as_execution_storage(), tx_conn)
                tx_w0.dispatch_task(TENANT, tx_web["id"], holder="w0", now=NOW, simulate_response_lost=True)
                tx_w0.dispatch_task(TENANT, tx_partner["id"], holder="w0", now=NOW)
                tx_p = tx_conn._backend[(TENANT, tx_partner["business_key"])].external_reference
                tx_conn.advance_review(TENANT, tx_web["business_key"], "LIVE_VERIFIED")
                tx_conn.advance_review(TENANT, tx_partner["business_key"], "LIVE_VERIFIED")
                tx_worker = ExecutionWorker(tx_repo.as_execution_storage(), tx_conn)
                p_tok = tx_conn._token(TENANT, tx_partner["business_key"])
                w_tok = tx_conn._token(TENANT, tx_web["business_key"])
                bad_p_res = _apply_bad_sibling_succeeded(
                    tx_conn.reconcile(TENANT, tx_partner["business_key"], p_tok, "2026-12-17T01:10:00Z"),
                    bad_var,
                )
                synth_repairs = [
                    {
                        "task_id": tx_partner["id"],
                        "external_reference": "unrelated-123",
                        "all_refs": ("unrelated-123",),
                        "reconciliation_token": p_tok,
                        "superseded_external_reference": tx_p,
                        "probe_result": bad_p_res,
                        "connector": tx_conn,
                    },
                    {
                        "task_id": tx_web["id"],
                        "external_reference": tx_p,
                        "all_refs": (tx_p,),
                        "reconciliation_token": w_tok,
                        "superseded_external_reference": None,
                        "connector": tx_conn,
                    },
                ]
                with tx_repo.as_execution_storage().short_tx(TENANT) as conn:
                    w_ctx = tx_repo.as_execution_storage().get_reconciliation_context(
                        conn, tenant_id=TENANT, work_id=tx_work["id"], task_id=tx_web["id"]
                    )
                    self.assertIsNone(
                        tx_worker._check_and_project_correlation_repairs(
                            conn,
                            tenant_id=TENANT,
                            work_id=tx_work["id"],
                            task_id=tx_web["id"],
                            recon_ctx=w_ctx,
                            repairs=synth_repairs,
                        )
                    )
                self.assertEqual(
                    [e for e in tx_repo.list_work_events(TENANT, tx_work["id"]) if e["event_type"] == "execution.correlation_verified"],
                    [],
                )


if __name__ == "__main__":
    unittest.main()
