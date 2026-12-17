"""FV1-RECOVERY 的唯讀影響查詢。沿用 ENG-02 正式遷移與受 RLS 約束的登入角色。"""
from datetime import datetime
from uuid import uuid4

import pytest
from psycopg import sql

from db.repository import db, execution_repository as execution, ops_repository as ops
from db.repository import publication_repository, work_repository
from services.publication.service import PublicationService
from tests.db.test_publication_workflow import _approval

DEADLINE = "2026-01-02T00:00:00+00:00"
NEXT = "2026-01-01T00:00:00+00:00"


def _task(conn, tenant, work, key, operation="booking.create", status="WAITING"):
    task = str(uuid4())
    execution.create_execution_task(
        conn, tenant_id=tenant, task_id=task, work_id=work, kind="ACTION",
        operation=operation, business_key=key, request_hash="a" * 64,
        request_snapshot={"source_account": "shared", "traveller": "private"},
        postcondition_version="v1", postcondition={}, deadline=DEADLINE,
    )
    execution.update_task_status(
        conn, tenant_id=tenant, task_id=task, expected_revision=1,
        new_status=status, next_run_at=NEXT,
    )
    return task


def _evidence(conn, tenant, work, task, account="shared", revision="r1", env="MOCK"):
    work_repository.create_completion_evidence(
        conn, tenant_id=tenant, evidence_id=str(uuid4()), work_id=work, task_id=task,
        evidence_type="READBACK", source_account=account, environment=env,
        source_revision=revision, external_ref="private", payload_ref="private",
        observed_at=NEXT, verifier_version="v1",
    )


def _snapshot(conn):
    return {
        table: conn.execute(sql.SQL("SELECT * FROM {} ORDER BY 1,2,3").format(
            sql.Identifier(table))).fetchall()
        for table in ("work", "execution_task", "execution_attempt", "execution_attempt_observation",
                      "completion_evidence", "outbox_event", "inbox_event", "refund", "channel_publication")
    }


def test_outage_throttle_and_incompatible_revision(conn, tenant_a, tenant_b, case_factory, work_factory):
    for tenant in (tenant_a, tenant_b):
        work = work_factory(tenant, case_factory(tenant))
        with db.tenant_transaction(conn, tenant):
            task = _task(conn, tenant, work, "same-key", status="UNKNOWN")
            _evidence(conn, tenant, work, task)
            if tenant == tenant_a:
                unknown, work_a = task, work
            else:
                foreign = task

    other_work = work_factory(tenant_a, case_factory(tenant_a))
    with db.tenant_transaction(conn, tenant_a):
        _evidence(conn, tenant_a, work_a, unknown)  # 重複讀回不得重複計入
        pending = _task(conn, tenant_a, other_work, "same-key", "booking.cancel")
        _evidence(conn, tenant_a, other_work, pending, revision="r2")
        attempt = str(uuid4())
        execution.record_attempt(
            conn, tenant_id=tenant_a, task_id=pending, attempt_id=attempt, attempt_no=1,
            attempt_kind="DISPATCH", fence_token=1, request_hash="b" * 64,
            started_at=NEXT, request_ref="private",
        )
        for sequence, outcome in enumerate(("UNKNOWN", "PENDING"), 1):
            execution.append_observation(
                conn, tenant_id=tenant_a, attempt_id=attempt, sequence=sequence,
                observed_at=NEXT, transport_result="RESPONSE_RECEIVED",
                outcome=outcome, external_ref="private",
            )
        for key, account, env, status in (
            ("other", "other", "MOCK", "READY"), ("sandbox", "shared", "SANDBOX", "READY"),
            ("closed", "shared", "MOCK", "DONE"), ("missing", None, "MOCK", "WAITING"),
        ):
            task = _task(conn, tenant_a, work_a, key, status=status)
            _evidence(conn, tenant_a, work_a, task, account, env=env)
        orphan = _task(conn, tenant_a, work_a, "shared")
        _evidence(conn, tenant_a, work_a, None)
        _evidence(conn, tenant_a, other_work, orphan)  # task 與 work 各自有 FK，仍須互相對應

    scope = dict(source_account="shared", environment="MOCK")
    conn.read_only = True
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("SELECT current_user").fetchone() == ("app_role",)
        before = _snapshot(conn)
        rows = ops.affected_operations(conn, tenant_id=tenant_a, **scope)
        assert len(rows) == 2
        by_id = {row["task_id"]: row for row in rows}
        assert by_id[unknown] == {
            "work_id": work_a, "task_id": unknown, "operation": "booking.create",
            "business_key": "same-key", "task_status": "UNKNOWN", "last_outcome": None,
            "source_status": None, "deadline": datetime.fromisoformat(DEADLINE),
            "next_run_at": datetime.fromisoformat(NEXT),
        }
        assert by_id[pending]["task_status"] == "WAITING"
        assert by_id[pending]["last_outcome"] == "PENDING"
        assert "private" not in repr(rows)
        assert ops.affected_operations(conn, tenant_id=tenant_a, operation="booking.cancel",
                                       **scope) == [by_id[pending]]
        assert ops.affected_operations(conn, tenant_id=tenant_a, source_revision="r1",
                                       **scope) == [by_id[unknown]]
        assert not ops.affected_operations(conn, tenant_id=tenant_b, **scope)
        assert _snapshot(conn) == before
    with db.tenant_transaction(conn, tenant_b):
        assert [r["task_id"] for r in ops.affected_operations(conn, tenant_id=tenant_b, **scope)] == [foreign]
        assert not ops.affected_operations(conn, tenant_id=tenant_a, **scope)


def test_refund_requires_full_operation_key(conn, tenant_a, case_factory, work_factory, payment_chain_factory):
    case = case_factory(tenant_a)
    work = work_factory(tenant_a, case)
    payment = payment_chain_factory(tenant_a, case, 100)
    account = str(uuid4())
    with db.tenant_transaction(conn, tenant_a):
        task = _task(conn, tenant_a, work, "same", "refund")
        _task(conn, tenant_a, work, "same", "booking.create")
        conn.execute("""
            INSERT INTO refund (tenant_id,id,payment_id,business_key,amount_minor_units,currency,
                                currency_scale_ref,state,connector_account_id,environment,source_revision)
            VALUES (%s,%s,%s,'same',1,'TWD','iso4217-minor-unit-2','PENDING',%s,'MOCK','r1')
        """, (tenant_a, uuid4(), payment["payment_id"], account))
        scope = dict(tenant_id=tenant_a, source_kind="refund", source_account=account, environment="MOCK")
        row, = ops.affected_operations(conn, **scope)
        assert (row["task_id"], row["source_status"]) == (task, "PENDING")
        assert not ops.affected_operations(conn, source_revision="r2", **scope)


def test_publication_channel_and_ambiguous_key(conn, tenant_a, case_factory, work_factory):
    work = work_factory(tenant_a, case_factory(tenant_a))
    service, version = str(uuid4()), str(uuid4())
    content = {"title": "v1"}
    approval, now = _approval(conn, tenant_a, work, service, 1, content)
    with db.tenant_transaction(conn, tenant_a):
        PublicationService().create_approved_version(
            conn, tenant_id=tenant_a, service_id=service, version=1, content=content,
            approval_id=approval, now=now, version_id=version,
        )
        task = _task(conn, tenant_a, work, "publish", "publication.update")
        publication = publication_repository.create_publication(
            conn, tenant_id=tenant_a, publication_id=str(uuid4()), service_version_id=version,
            channel="ota", connector_account_id="ota-a", environment="MOCK",
            business_key="publish", desired_version=1,
        )
        publication_repository.observe_publication(
            conn, tenant_id=tenant_a, publication_id=publication["id"], expected_revision=1,
            status="PENDING", submitted_version=1, external_reference="private", reconciliation_token="private",
        )
        scope = dict(tenant_id=tenant_a, source_kind="channel_publication", source_account="ota-a",
                     environment="MOCK", operation="publication.update")
        row, = ops.affected_operations(conn, channel="ota", **scope)
        assert (row["task_id"], row["source_status"]) == (task, "PENDING")
        assert "private" not in repr(row)
        assert not ops.affected_operations(conn, channel="web", **scope)
        with pytest.raises(ValueError):
            ops.affected_operations(conn, channel="ota", source_revision="1", **scope)
        _task(conn, tenant_a, work, "publish", "booking.create")
        assert not ops.affected_operations(conn, channel="ota", **scope)
