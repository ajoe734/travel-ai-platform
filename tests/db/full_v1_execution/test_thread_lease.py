"""正式 schema／app_role。僅合成渠道證據與外部來源。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import psycopg
import pytest

from db.repository import db, execution_repository, full_v1, work_repository
from db.repository.full_v1.thread_scope import append_lease
from services.conversations.handoff import AiOutput
from services.conversations.ownership import LeaseEvent, apply_thread_event, commit_ai_reply, locked_lease
from services.execution import engine
from services.execution.worker import ExecutionWorker
from tests.db.full_v1_execution._helpers import make_mock_connector, record_publication_capability
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.db.full_v1_execution.test_workbench_persistence_and_auth import MERCHANT_TEXT, _fields
from tests.db.full_v1_schema.test_thread import END, ref, room, stores, uid


def start(conn, x):
    thread = uid()
    room(conn, x, "WEB", thread, [x["case"]])
    owner = conn.execute("SELECT current_owner FROM case_record WHERE tenant_id=%s AND id=%s",
                         (x["store"], x["case"])).fetchone()[0]["actor_id"]
    lease = dict(schema_version="1.1", tenant_id=x["store"], thread=ref(x, thread), owner=ref(x, owner),
                 owner_epoch=1, state="AI_ACTIVE", handoff_attempt=None, accepted_evidence=None,
                 connected_evidence=None, expires_at=END)
    append_lease(conn, lease, expected_epoch=0)
    return lease, LeaseEvent(event_id=uid(), kind="REQUEST", expected_epoch=1,
                             thread=lease["thread"], attempt=ref(x, uid()))


def test_claim_race_and_return(conn, stores, app_database_url):
    actor, x, _ = stores
    tenant, case, work = x["store"], x["case"], x["work"]
    scope = dict(tenant_id=tenant, actor_id=actor)
    sent = []
    with full_v1.store_transaction(conn, **scope):
        lease, request = start(conn, x)
        reply = dict(output=AiOutput(tenant, case, "REPLY", uid(), 0), thread=request.thread,
                     owner=lease["owner"], expected_epoch=1, enqueue=lambda c, output: sent.append(output))
        commit_ai_reply(conn, **reply)
        task, attempt = uid(), uid()
        now = datetime.now(timezone.utc).isoformat()
        execution_repository.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=work, kind="ACTION", operation="publication.update",
            business_key="original:1", request_hash="a"*64, request_snapshot={"channel": "WEB"},
            postcondition_version="v1", postcondition={}, owner_revision=0)
        claimed = execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant, task_id=task, holder="first", now=now, lease_until=END)
        execution_repository.record_attempt(
            conn, tenant_id=tenant, attempt_id=attempt, task_id=task, attempt_no=1, attempt_kind="DISPATCH",
            fence_token=claimed["lease_fence_token"], request_hash="a"*64, started_at=now)
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        missed = replace(request, kind="NO_ANSWER", expected_epoch=3, event_id=uid())
        assert apply_thread_event(conn, missed)["state"] == "HUMAN_QUEUED"
        with pytest.raises(ValueError, match="replayed"):
            apply_thread_event(conn, missed)
        with pytest.raises(ValueError):
            commit_ai_reply(conn, **reply)
    barrier = Barrier(2)

    def claim(source):
        event = replace(request, kind="CLAIM", event_id=uid(), expected_epoch=3, actor=ref(x, actor),
                        source=source, accepted_evidence=ref(x, uid()), connected_evidence=ref(x, uid()))
        proof = dict(thread=request.thread, attempt=request.attempt, actor=event.actor, expected_epoch=3,
                     accepted=event.accepted_evidence, connected=event.connected_evidence,
                     outcome="CLAIMED" if source == "INBOX" else "BRIDGED")
        with db.connect(app_database_url) as other:
            with full_v1.store_transaction(other, **scope):
                barrier.wait(timeout=10)
                try:
                    return apply_thread_event(other, event, read_evidence=lambda *_: proof)["state"]
                except ValueError as exc:
                    assert "epoch" in str(exc)
                    return "STALE"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(claim, ["INBOX", "PBX"])) == ["HUMAN_ACTIVE", "STALE"]
    now = datetime.now(timezone.utc).isoformat()
    with full_v1.store_transaction(conn, **scope):
        event = replace(request, kind="DISCONNECT", expected_epoch=4, event_id=uid(), actor=ref(x, actor))
        assert apply_thread_event(conn, event)["state"] == "HUMAN_ACTIVE"
        taken = engine.take_over_work(conn, tenant_id=tenant, case_id=case, work_id=work,
                              new_owner=dict(actor_kind="EMPLOYEE", actor_id=actor),
                              reason="inbox", now=now, at_takeover_snapshot={"price": 100})
        assert taken["reconcile"] == [task]
        execution_repository.append_observation(
            conn, tenant_id=tenant, attempt_id=attempt, sequence=1, observed_at=now,
            transport_result="TIMEOUT", outcome="UNKNOWN")
        assert apply_thread_event(conn, replace(event, kind="RETURN", event_id=uid()))["state"] == "AI_RESUME_PENDING"
    result = engine.return_work_to_ai(lambda: db.connect(app_database_url), **scope, case_id=case,
                                     work_id=work, ai_owner=dict(actor_kind="AI_AGENT", actor_id=lease["owner"]["id"]),
                                     source_reader=lambda: {"price": 120}, ai_proposal={"price": 110}, now=now)
    assert result["merged"]["price"] == 120
    assert result["owner_epoch"] == 6 and result["owner_revision"] == 2
    assert result["snapshot"]["tasks"][0]["business_key"] == "original:1"
    assert result["snapshot"]["receipts"] == [[task, attempt, 1, "UNKNOWN", None]]
    assert result["snapshot"]["authorization"] and result["snapshot"]["work"]
    with full_v1.store_transaction(conn, **scope):
        assert locked_lease(conn, request.thread["id"])["state"] == "AI_ACTIVE"
        with pytest.raises(PermissionError):
            commit_ai_reply(conn, **reply)
        commit_ai_reply(conn, **dict(reply, output=replace(reply["output"], state_version=2), expected_epoch=6))
    assert len(sent) == 2


@pytest.mark.parametrize("stage", ["confirmation", "dispatch"])
def test_workbench_confirmation_cannot_rebind(conn, stores, admin_database_url, app_database_url, stage):
    actor, x, _ = stores
    tenant = x["store"]
    scope = dict(tenant_id=tenant, actor_id=actor)
    with full_v1.store_transaction(conn, **scope):
        lease, request = start(conn, x)
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("SELECT pg_advisory_lock(61)")
        try:
            if admin.execute("SELECT to_regclass('public.scope_event')").fetchone()[0] is None:
                admin.execute((Path(__file__).resolve().parents[3] / "services/organization/install.sql").read_text())
            assert admin.execute(
                "UPDATE store_membership SET store_role='OPERATOR' "
                "WHERE tenant_id=%s AND actor_id=%s AND revoked_at IS NULL",
                (tenant, actor),
            ).rowcount == 1
        finally:
            admin.execute("SELECT pg_advisory_unlock(61)")
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    dt = datetime.now(timezone.utc)
    account = uid()
    checked = (dt - timedelta(minutes=1)).isoformat()
    with repo.short_tx(tenant) as setup:
        setup.execute("INSERT INTO source_account VALUES (%s,%s,%s,'OTA')", (tenant, account, uid()))
        record_publication_capability(setup, tenant_id=tenant, account_id=account, checked_at=checked)
    connector = make_mock_connector(tenant, account, checked)
    service = WorkbenchService(repo, connector)
    now, due = dt.isoformat(), (dt + timedelta(hours=1)).isoformat()
    case = ref(x, x["case"])
    args = dict(tenant_id=tenant, case_id=case, actor=dict(actor_kind="EMPLOYEE", actor_id=actor),
                now=now, due_at=due, merchant_text=MERCHANT_TEXT, fields=_fields())
    with pytest.raises(PermissionError, match="missing or ambiguous proposal lease"):
        service.propose_service_revision(**args)
    binding = dict(case=case, thread=lease["thread"], owner_epoch=1, owner_revision=0)
    work = service.propose_service_revision(**args, reply_binding=binding)
    service.submit_missing_input(tenant, work["id"], now=now, asset_ref="card", rights_confirmed=True)
    _, decision, nonce = service.request_decision_with_nonce(tenant, work["id"], now=now, expires_at=due)

    def approve():
        return service.submit_decision(tenant, decision["id"], now, "approve", decision["revision"],
                                       decision["payload_hash"], approved_by=args["actor"], nonce_id=nonce,
                                       verified_actor_ref="employee:verified-1", idempotency_key=uid())

    if stage == "dispatch":
        approve()
    with full_v1.store_transaction(conn, **scope):
        apply_thread_event(conn, request)
        with pytest.raises(PermissionError, match="proposal lease"):
            work_repository.check_work_fence(conn, tenant, work["id"])
    if stage == "confirmation":
        with pytest.raises(PermissionError, match="proposal lease"):
            approve()
        assert repo.list_tasks_for_work(tenant, work["id"]) == []
    else:
        task = next(t for t in repo.list_tasks_for_work(tenant, work["id"]) if t["kind"] == "ACTION")
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        result = worker.dispatch_task(tenant, task["id"], holder="late", now=(dt + timedelta(seconds=5)).isoformat())
        assert result["action"] == "BLOCK" and result["reasons"] == ("REPLY_LEASE",)
        assert repo.get_task(tenant, task["id"])["status"] == task["status"]
