"""HTTP 執行結果 webhook 經工作台與 PostgreSQL 的重連去重（FV1-INTEGRATE-THREAD）。

沿 services/application/__main__.py 的 inbound_event、http.py 的
POST /v1/conversations/inbound、WorkbenchRepository.process_inbound_event
與 engine.process_inbound_event 建立最小合成測試：同來源事件重送、重建應用
後補查、未授權主體、跨租戶與格式錯誤請求皆不得新增業務操作或改動原任務及收據。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from psycopg.rows import dict_row

from db.repository import db
from services.application.__main__ import create_dev_application
from services.application.http import (
    AuthenticatedContext,
    StaticSessionResolver,
)
from services.execution.worker import ExecutionWorker
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_execution._helpers import create_store_case, make_mock_connector, record_publication_capability, setup_store
from tests.db.full_v1_execution.test_inbox_schedule_and_obligations import _create_approved_publication_work


def test_http_inbound_result_replay_rebuild_cross_tenant_and_malformed_are_rejected(
    admin_database_url, app_database_url,
):
    # 沿用正式組裝的 actor 與 inbound_event，只替換合成登入的據點。
    app = create_dev_application(app_database_url)
    employee = app._sessions.resolve("Bearer dev-merchant").actor
    ctx = setup_store(admin_database_url, app_database_url, actor_id=uuid.UUID(employee["actor_id"]))
    tenant_id, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    south_tenant_id = ctx["south_tenant_id"]

    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_t = (now_dt - timedelta(minutes=10)).isoformat()
    exec_now = (now_dt + timedelta(seconds=5)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t)

    case_id = create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id)
    repo, _, work, task = _create_approved_publication_work(
        app_database_url=app_database_url, tenant_id=tenant_id, case_id=case_id,
        actor_id=actor_id, connector=connector, now=now, due=due, channel="WEB",
    )
    work_id, task_id = work["id"], task["id"]

    # 透過正式 ExecutionWorker 派送（非 mock callback），才有外部可核對的 submission ref。
    worker = ExecutionWorker(repo.as_execution_storage(), connector)
    dispatched = worker.dispatch_task(tenant_id, task_id, holder="disp-1", now=exec_now)
    assert dispatched["outcome"] == "PENDING"
    assert repo.get_task(tenant_id, task_id)["status"] == "WAITING"
    external_ref = connector._backend[(tenant_id, task["business_key"])].external_reference

    owner = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
    merchant = AuthenticatedContext(tenant_id, owner, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    partner = AuthenticatedContext(tenant_id, {"actor_kind": "PARTNER", "actor_id": str(uuid.uuid4())}, "PARTNER",
                                   frozenset({"workbench:read", "partner:workbench:read"}))
    south_merchant = AuthenticatedContext(south_tenant_id, owner, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    resolver = StaticSessionResolver({"north": merchant, "partner": partner, "south": south_merchant})

    app._sessions = resolver

    def snapshot():
        with repo.short_tx(tenant_id) as conn, conn.cursor(row_factory=dict_row) as cur:
            work_row = cur.execute(
                "SELECT * FROM work WHERE tenant_id=%s AND id=%s", (tenant_id, work_id)
            ).fetchone()
            task_row = cur.execute(
                "SELECT * FROM execution_task WHERE tenant_id=%s AND id=%s", (tenant_id, task_id)
            ).fetchone()
            inbox_rows = cur.execute(
                "SELECT * FROM inbox_event WHERE tenant_id=%s ORDER BY id", (tenant_id,)
            ).fetchall()
            evidence_rows = cur.execute(
                "SELECT * FROM completion_evidence WHERE tenant_id=%s AND work_id=%s ORDER BY id",
                (tenant_id, work_id),
            ).fetchall()
            attempt_rows = cur.execute(
                "SELECT * FROM execution_attempt WHERE tenant_id=%s AND task_id=%s ORDER BY attempt_no",
                (tenant_id, task_id),
            ).fetchall()
            task_ids = cur.execute(
                "SELECT id FROM execution_task WHERE tenant_id=%s AND work_id=%s ORDER BY id",
                (tenant_id, work_id),
            ).fetchall()
        return work_row, task_row, inbox_rows, evidence_rows, attempt_rows, task_ids

    good_payload = {
        "task_id": task_id, "event_id": str(uuid.uuid4()), "source_event_id": "ota-evt-1",
        "producer": "ota", "outcome": "CONFIRMED", "now": (now_dt + timedelta(seconds=10)).isoformat(),
        "connector_account_id": account_id, "environment": "MOCK", "external_ref": external_ref,
        "source_revision": "1", "observed_sales_state": "LIVE_VERIFIED", "channel": "WEB",
    }

    status, applied = _call(app, "/v1/conversations/inbound", "north", method="POST", body=good_payload)
    assert status == 202 and applied["applied"] and applied["classification"] == "APPLY"
    assert applied["work"]["status"] == "COMPLETED"

    baseline = snapshot()
    assert baseline[0]["status"] == "COMPLETED"
    assert baseline[1]["status"] == "DONE"
    assert len(baseline[2]) == 1  # 單一 inbox_event
    assert len(baseline[3]) == 1  # 單一 completion_evidence
    assert applied["work"]["id"] == work_id and applied["task"]["id"] == task_id
    assert str(baseline[2][0]["id"]) == good_payload["event_id"]
    assert baseline[2][0]["processing_status"] == "PROCESSED"
    assert baseline[3][0]["payload_ref"] == f"inbox:{good_payload['event_id']}"
    assert str(baseline[3][0]["task_id"]) == task_id
    assert [row["attempt_kind"] for row in baseline[4]] == ["DISPATCH", "VERIFY"]

    # 1) 相同來源事件重送（新 event_id、同業務欄位）-> DUPLICATE，不得新增業務操作或重複改寫完成結果
    replay_payload = {**good_payload, "event_id": str(uuid.uuid4()), "now": (now_dt + timedelta(seconds=20)).isoformat()}
    status, replayed = _call(app, "/v1/conversations/inbound", "north", method="POST", body=replay_payload)
    assert status == 202 and not replayed["applied"] and replayed["inbox_outcome"] == "duplicate"
    assert snapshot() == baseline

    # 2) 重建應用（新連線、新 PostgresWorkbenchRepository、新 Application 實例）後再補查重送 -> 仍 DUPLICATE
    rebuilt_app = create_dev_application(app_database_url)
    rebuilt_app._sessions = resolver
    status, rebuilt_replay = _call(
        rebuilt_app, "/v1/conversations/inbound", "north", method="POST",
        body={**good_payload, "event_id": str(uuid.uuid4()), "now": (now_dt + timedelta(seconds=30)).isoformat()},
    )
    assert status == 202 and not rebuilt_replay["applied"] and rebuilt_replay["inbox_outcome"] == "duplicate"
    assert snapshot() == baseline

    # 3) 未授權主體（PARTNER 無 workbench:write）-> 403 SCOPE_DENIED，不得改動原任務及收據
    status, denied = _call(
        rebuilt_app, "/v1/conversations/inbound", "partner", method="POST",
        body={**good_payload, "event_id": str(uuid.uuid4())},
    )
    assert status == 403 and denied["code"] == "SCOPE_DENIED"
    assert snapshot() == baseline

    # 4) 跨租戶（south 商家對 north 的 task_id）-> TASK_NOT_FOUND，不得改動原任務及收據
    status, cross = _call(
        rebuilt_app, "/v1/conversations/inbound", "south", method="POST",
        body={**good_payload, "event_id": str(uuid.uuid4())},
    )
    assert status == 202 and not cross["applied"] and cross["classification"] == "TASK_NOT_FOUND"
    assert snapshot() == baseline

    # 5) 格式錯誤（缺 producer 必要欄位）-> 400 INVALID_REQUEST，不得改動原任務及收據
    missing_producer = {key: value for key, value in good_payload.items() if key != "producer"}
    status, bad_missing = _call(
        rebuilt_app, "/v1/conversations/inbound", "north", method="POST",
        body={**missing_producer, "event_id": str(uuid.uuid4())},
    )
    assert status == 400 and bad_missing["code"] == "INVALID_REQUEST"
    assert snapshot() == baseline

    # 6) 格式錯誤（帶入未核准欄位）-> 400 INVALID_REQUEST，不得改動原任務及收據
    status, bad_extra = _call(
        rebuilt_app, "/v1/conversations/inbound", "north", method="POST",
        body={**good_payload, "event_id": str(uuid.uuid4()), "unapproved_field": "x"},
    )
    assert status == 400 and bad_extra["code"] == "INVALID_REQUEST"
    assert snapshot() == baseline

    # 同來源鍵但回報內容不同，隔離衝突，保留首次收據。
    status, conflict = _call(
        rebuilt_app, "/v1/conversations/inbound", "north", method="POST",
        body={**good_payload, "event_id": str(uuid.uuid4()), "source_revision": "2"},
    )
    assert status == 202 and not conflict["applied"] and conflict["classification"] == "CONFLICT"
    work_row, task_row, inbox, evidence, attempts, task_ids = baseline
    quarantined = [{**inbox[0], "processing_status": "QUARANTINED"}]
    baseline = work_row, task_row, quarantined, evidence, attempts, task_ids
    assert snapshot() == baseline
    with repo.short_tx(tenant_id) as conn:
        assert conn.execute(
            "SELECT count(*) FROM inbox_event_conflict WHERE tenant_id=%s AND inbox_event_id=%s",
            (tenant_id, good_payload["event_id"]),
        ).fetchone() == (1,)

    # 7) 登入已撤銷後重連重送 -> 401 SESSION_INVALID，不得改動原任務及收據
    resolver.revoke("north")
    status, invalid_session = _call(rebuilt_app, "/v1/conversations/inbound", "north", method="POST", body=good_payload)
    assert status == 401 and invalid_session["code"] == "SESSION_INVALID"
    assert snapshot() == baseline
