"""PostgreSQL regressions for scheduled reusable-authorization dispatches."""
from __future__ import annotations

from copy import deepcopy
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.types.json import Jsonb

from db.repository import db, execution_repository, full_v1, work_repository
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.execution.worker import ExecutionWorker, PostgresExecutionStorage
from tests.db.full_v1_execution._helpers import create_store_case, make_mock_connector, record_publication_capability, setup_store
from tests.db.full_v1_execution.test_inbox_schedule_and_obligations import _record_source_version


class _ScheduleAuthority:
    def __init__(self, employee): self.employee, self.payloads = employee, {}
    def permits(self, _tenant, actor, action, _verified_ref, _resource_id):
        return actor.get("actor_kind") == "AI_AGENT" if action == "execute" else actor == self.employee
    def current(self, _tenant, work_id, root_key):
        value = self.payloads.get((str(work_id), root_key))
        return deepcopy(value) if value is not None else None
    def confirmation(self, _tenant, _evidence_ref): return None


def _payload(*, tenant_id, work_id, root_key, account_id, target, expiry, policy_version):
    item = {"item_id": "publication", "operation": "publication.update", "purpose": "CONTENT_UPDATE",
            "channel": "OTA", "account": account_id, "resource_ref": target, "resource_revision": 1, "expires_at": expiry}
    return {"schema_version": "1.0", "canonicalization_version": "travel-canonical-json-v1", "tenant_id": tenant_id,
            "purpose": "CONTENT_UPDATE", "target_type": "SERVICE", "target_id": target, "target_revision": 1,
            "work_id": ref(tenant_id, work_id), "work_revision": 1, "owner_revision": 0, "root_business_key": root_key,
            "operation": "publication.update", "service_or_policy_version": policy_version, "expires_at": expiry,
            "data_purpose": "channel_update", "manifest_items": [item], "customer_impact": "publish approved service",
            "required_consent_refs": [], "approval_option_id": "grant", "subject": {"actor_kind": "MERCHANT", "actor_id": tenant_id}}


def _work(conn, tenant, case, work_id):
    return work_repository.create_work(conn, tenant_id=tenant, work_id=work_id, case_id=case, work_type="SERVICE_REVISION",
        objective="scheduled publication", completion_contract_version="v1", completion_conditions=[{"condition_id": "published", "description": "readback", "satisfied": False}], principal={"actor_kind": "AI_AGENT", "actor_id": str(uuid.uuid4())})


def _due(*, conn, url, tenant, actor, account, source, authority, service, now, expiry, observed, employee, label, schedule_at=None):
    """One independent rule plus a production GROUP/ACTION schedule."""
    version, target = f"publication-v1-{label}", ref(tenant, str(uuid.uuid4()))
    policy_work = str(uuid.uuid4())
    _work(conn, tenant, create_store_case(url, tenant_id=tenant, actor_id=actor), policy_work)
    policy = _payload(tenant_id=tenant, work_id=policy_work, root_key=f"policy:{label}:{uuid.uuid4()}", account_id=account, target=target, expiry=expiry, policy_version=version)
    policy.update(max_uses=3, principal_kind="AI_AGENT")
    decision, nonce = service.create_decision(tenant_id=tenant, work_id=ref(tenant, policy_work), decision_type="AUTHORITY_GRANT", options=[{"option_id": "grant", "description": "routine publication"}], display_payload=policy, target_revision=1, expires_at=expiry, requested_role="EMPLOYEE", created_at=now)
    grant = service.approve_decision(tenant_id=tenant, decision_id=decision["id"], expected_revision=1, selected_option_id="grant", nonce_id=nonce, approved_by=employee, verified_actor_ref=f"emp:{actor}", scope_manifest=policy["manifest_items"], approved_at=now, idempotency_key=f"grant:{label}:{decision['id']}", policy_version=version, expires_at=expiry)
    case, work_id, root_id, child_id = create_store_case(url, tenant_id=tenant, actor_id=actor), str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    root_key = f"publication:{label}:{uuid.uuid4()}"
    payload = _payload(tenant_id=tenant, work_id=work_id, root_key=root_key, account_id=account, target=target, expiry=expiry, policy_version=version)
    authority.payloads[(work_id, root_key)] = payload
    _work(conn, tenant, case, work_id)
    root = execution_repository.create_execution_task(conn, tenant_id=tenant, task_id=root_id, work_id=work_id, kind="GROUP", operation="publication.update", business_key=root_key, request_hash=payload_hash(payload), request_snapshot=payload, postcondition_version="service-revision-publication-v1", postcondition={})
    item = payload["manifest_items"][0]
    task = execution_repository.create_execution_task(conn, tenant_id=tenant, task_id=child_id, work_id=work_id, kind="ACTION", parent_task_id=root_id, operation="publication.update", business_key=f"{root_key}:publication", request_hash=payload_hash(item), request_snapshot=item, postcondition_version="service-revision-publication-v1", postcondition={})
    auth = service.try_issue_policy_covered_authorization(tenant_id=tenant, work_id=ref(tenant, work_id), root_business_key=root_key, capabilities=["publication.update"], manifest=payload["manifest_items"], issued_at=now, now=now)
    assert auth is not None and auth["grant_refs"] == [ref(tenant, grant["id"])]
    service.consume_authorization_use(tenant_id=tenant, authorization_id=auth["id"], root_task_id=ref(tenant, root_id), root_business_key=root_key, request_hash=payload_hash(payload), used_at=now, now=now)
    conn.execute("UPDATE work SET authority_context=%s WHERE tenant_id=%s AND id=%s", (Jsonb({"execution_authorization_id": ref(tenant, auth["id"])}), tenant, work_id))
    source_version = str(uuid.uuid4())
    _record_source_version(conn, tenant_id=tenant, account_id=account, source_id=source, version_id=source_version, revision=1, observed_at=observed, external_ref=f"room-{label}")
    conn.execute("INSERT INTO operation_schedule VALUES (%s,%s,%s,%s,1,%s,'SCHEDULED')", (tenant, work_id, child_id, source_version, schedule_at or now))
    return {"work": work_id, "root": root, "task": task, "grant": grant, "auth": auth}


def _factory(authority):
    return lambda conn, tenant: AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority))


def _unclaimed(conn, tenant, row):
    task = execution_repository.get_execution_task(conn, tenant_id=tenant, task_id=row["task"]["id"])
    assert task["status"] == "NEW" and task["lease_holder"] is None and task["lease_until"] is None
    assert execution_repository.list_attempts_for_task(conn, tenant_id=tenant, task_id=row["task"]["id"]) == []
    assert conn.execute("SELECT state FROM operation_schedule WHERE tenant_id=%s AND task_id=%s", (tenant, row["task"]["id"])).fetchone()[0] == "SCHEDULED"
    assert conn.execute("SELECT count(*) FROM authorization_use WHERE tenant_id=%s AND authorization_id=%s", (tenant, row["auth"]["id"])).fetchone()[0] == 1


def test_prepaused_middle_grant_schedule_blocks_only_that_due_schedule_and_resumes_in_pg(admin_database_url, app_database_url):
    ctx = setup_store(admin_database_url, app_database_url)
    tenant, actor, account, source = ctx["tenant_id"], ctx["actor"], ctx["account_id"], ctx["source_id"]
    base = datetime.now(timezone.utc); now, dispatch = base.isoformat(), (base + timedelta(seconds=10)).isoformat()
    expiry, observed = (base + timedelta(hours=2)).isoformat(), (base - timedelta(minutes=5)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor}; authority = _ScheduleAuthority(employee)
    connector = make_mock_connector(tenant, account, observed); calls, send = [], connector.submit_publication
    connector.submit_publication = lambda *a, **kw: (calls.append(a[1]), send(*a, **kw))[1]  # type: ignore[method-assign]
    with db.connect(app_database_url) as conn:
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            record_publication_capability(conn, tenant_id=tenant, account_id=account, checked_at=observed)
            service = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority))
            rows = [
                _due(conn=conn, url=app_database_url, tenant=tenant, actor=actor, account=account, source=source, authority=authority, service=service, now=now, expiry=expiry, observed=observed, employee=employee, label=str(i), schedule_at=(base + timedelta(seconds=i)).isoformat())
                for i in range(3)
            ]
            service.pause_standing_rule(tenant_id=tenant, approval_id=rows[1]["grant"]["id"], paused_by=employee, reason="merchant paused routine publication", expected_sequence=0, idempotency_key=f"pause:{rows[1]['grant']['id']}", now=(base + timedelta(seconds=4)).isoformat())
    storage = PostgresExecutionStorage(lambda: db.connect(app_database_url), actor_id=actor, authorization_factory=_factory(authority))
    result = ExecutionWorker(storage, connector).run_due_schedules(
        tenant, as_of=dispatch, holder="schedule", now=dispatch, escalation_owner=employee)
    by_task = {item["task_id"]: item for item in result}
    assert [by_task[row["task"]["id"]]["action"] for row in rows] == ["DISPATCH", "BLOCK", "DISPATCH"]
    assert set(calls) == {rows[0]["task"]["business_key"], rows[2]["task"]["business_key"]}
    with db.connect(app_database_url) as conn:
        # The production repository reads under both tenant and actor context;
        # tenant_transaction alone deliberately cannot see RLS-protected tasks.
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            _unclaimed(conn, tenant, rows[1])
            assert any(e["event_type"] == "execution.schedule_blocked" for e in work_repository.list_work_events(conn, tenant_id=tenant, work_id=rows[1]["work"]))
            assert conn.execute("SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s AND event_type='execution.schedule_blocked'", (tenant, rows[1]["work"])).fetchone()[0] == 1
            assert len(work_repository.list_escalations_for_work(conn, tenant_id=tenant, work_id=rows[1]["work"])) == 1
            AuthorizationService(
                PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority)
            ).resume_standing_rule(
                tenant_id=tenant,
                approval_id=rows[1]["grant"]["id"],
                resumed_by=employee,
                reason="resumed",
                expected_sequence=1,
                expected_policy_version="publication-v1-1",
                idempotency_key="resume",
                now=(base + timedelta(seconds=11)).isoformat(),
            )
    resume_at = (base + timedelta(seconds=12)).isoformat()
    result = ExecutionWorker(PostgresExecutionStorage(lambda: db.connect(app_database_url), actor_id=actor, authorization_factory=_factory(authority)), connector).run_due_schedules(tenant, as_of=resume_at, holder="resume", now=resume_at)
    assert any(item["task_id"] == rows[1]["task"]["id"] and item["action"] == "DISPATCH" for item in result)
    assert {item["task_id"] for item in result if item["action"] == "RECONCILE"} == {rows[0]["task"]["id"], rows[2]["task"]["id"]}
    assert calls.count(rows[0]["task"]["business_key"]) == calls.count(rows[2]["task"]["business_key"]) == 1
    assert calls.count(rows[1]["task"]["business_key"]) == 1


def test_due_grant_schedules_fail_closed_for_paused_revoke_expiry_scope_and_cross_tenant_ref(admin_database_url, app_database_url):
    ctx = setup_store(admin_database_url, app_database_url)
    tenant, actor, account, source = ctx["tenant_id"], ctx["actor"], ctx["account_id"], ctx["source_id"]
    base = datetime.now(timezone.utc); now, dispatch = base.isoformat(), (base + timedelta(seconds=15)).isoformat()
    expiry, observed = (base + timedelta(hours=2)).isoformat(), (base - timedelta(minutes=5)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor}; authority = _ScheduleAuthority(employee)
    connector = make_mock_connector(tenant, account, observed); calls, send = [], connector.submit_publication
    connector.submit_publication = lambda *a, **kw: (calls.append(a[1]), send(*a, **kw))[1]  # type: ignore[method-assign]
    with db.connect(app_database_url) as conn:
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            record_publication_capability(conn, tenant_id=tenant, account_id=account, checked_at=observed)
            service = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority))
            expiries = {"paused": expiry, "revoked": expiry, "expired": (base + timedelta(seconds=2)).isoformat(), "scope": expiry, "cross": expiry}
            rows = {label: _due(conn=conn, url=app_database_url, tenant=tenant, actor=actor, account=account, source=source, authority=authority, service=service, now=now, expiry=value, observed=observed, employee=employee, label=label) for label, value in expiries.items()}
            service.pause_standing_rule(tenant_id=tenant, approval_id=rows["paused"]["grant"]["id"], paused_by=employee, reason="paused", expected_sequence=0, idempotency_key="pause-before", now=now)
            service.revoke_approval(tenant_id=tenant, approval_id=rows["revoked"]["grant"]["id"], revoked_by=employee, reason="revoked", effective_at=now, created_at=now)
            authority.payloads[(rows["scope"]["work"], rows["scope"]["root"]["business_key"])]["manifest_items"][0]["account"] = str(uuid.uuid4())
            conn.execute("UPDATE work SET authority_context=%s WHERE tenant_id=%s AND id=%s", (Jsonb({"execution_authorization_id": ref(ctx["south_tenant_id"], rows["cross"]["auth"]["id"])}), tenant, rows["cross"]["work"]))
    storage = PostgresExecutionStorage(lambda: db.connect(app_database_url), actor_id=actor, authorization_factory=_factory(authority))
    with storage.short_tx(tenant) as conn:
        preview = storage.evaluate_due_schedules(conn, tenant_id=tenant, as_of=dispatch)
    expected = {row["task"]["id"] for row in rows.values()}
    assert {item["task_id"] for item in preview if item["action"] == "BLOCK"} == expected
    preview_by_task = {item["task_id"]: item for item in preview}
    for label, row in rows.items():
        expected_reasons = (
            ("AUTHORIZATION_INVALID", "APPROVAL_CONTENT_CHANGED")
            if label == "cross" else ("AUTHORIZATION_INVALID",)
        )
        assert preview_by_task[row["task"]["id"]]["reasons"] == expected_reasons
    result = ExecutionWorker(storage, connector).run_due_schedules(tenant, as_of=dispatch, holder="stale", now=dispatch)
    assert {item["task_id"] for item in result if item["action"] == "BLOCK"} == expected and calls == []
    result_by_task = {item["task_id"]: item for item in result}
    for label, row in rows.items():
        expected_reasons = (
            ("AUTHORIZATION_INVALID", "APPROVAL_CONTENT_CHANGED")
            if label == "cross" else ("AUTHORIZATION_INVALID",)
        )
        assert result_by_task[row["task"]["id"]]["reasons"] == expected_reasons
    with db.connect(app_database_url) as conn:
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            for row in rows.values():
                _unclaimed(conn, tenant, row)
                assert any(e["event_type"] == "execution.schedule_blocked" for e in work_repository.list_work_events(conn, tenant_id=tenant, work_id=row["work"]))


def _late_setup(admin_database_url, app_database_url):
    """三筆已到期排程，各有自己的 Work、持續規則與授權。as_of 取自資料庫時鐘，落在授權仍有效時。"""
    ctx = setup_store(admin_database_url, app_database_url)
    tenant, actor, account = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    base = datetime.now(timezone.utc)
    now, expiry, observed = base.isoformat(), (base + timedelta(hours=2)).isoformat(), (base - timedelta(minutes=5)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor}; authority = _ScheduleAuthority(employee)
    connector = make_mock_connector(tenant, account, observed); calls, send = [], connector.submit_publication
    connector.submit_publication = lambda *a, **kw: (calls.append(a[1]), send(*a, **kw))[1]  # type: ignore[method-assign]
    with db.connect(app_database_url) as conn:
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            record_publication_capability(conn, tenant_id=tenant, account_id=account, checked_at=observed)
            service = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority))
            rows = [
                _due(conn=conn, url=app_database_url, tenant=tenant, actor=actor, account=account, source=ctx["source_id"], authority=authority, service=service, now=now, expiry=expiry, observed=observed, employee=employee, label=f"late-{i}", schedule_at=(base - timedelta(seconds=3 - i)).isoformat())
                for i in range(3)
            ]
            as_of = conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc).isoformat()
    return tenant, actor, employee, authority, connector, calls, rows, as_of


def _assert_late_block(url, tenant, actor, row):
    """拒絕後只留下事件與升級。claim、授權綁定與派送紀錄都已隨 savepoint 回滾。"""
    with db.connect(url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _unclaimed(conn, tenant, row)
        assert conn.execute(
            """SELECT lease_fence_token,authorization_use_id,manifest_item_id FROM execution_task
               WHERE tenant_id=%s AND id=%s""", (tenant, row["task"]["id"])).fetchone() == (None, None, None)
        assert conn.execute(
            """SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND (
                 (operation='authorization.dispatch' AND actor_id=%s) OR (operation='authorization.item' AND actor_id=(
                   SELECT id FROM authorization_use WHERE tenant_id=%s AND authorization_id=%s)))""",
            (tenant, row["auth"]["id"], tenant, row["auth"]["id"])).fetchone()[0] == 0
        events = [e["event_type"] for e in work_repository.list_work_events(conn, tenant_id=tenant, work_id=row["work"])]
        assert events.count("execution.schedule_blocked") == 1 and "execution.dispatch_started" not in events
        assert conn.execute("SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s AND event_type='execution.schedule_blocked'", (tenant, row["work"])).fetchone()[0] == 1
        assert len(work_repository.list_escalations_for_work(conn, tenant_id=tenant, work_id=row["work"])) == 1


@pytest.mark.parametrize("change", ["paused", "revoked"])
def test_grant_invalidated_after_gate_blocks_only_that_schedule(admin_database_url, app_database_url, change):
    """閘道依 as_of 判定仍有效，mark_dispatched 依資料庫時鐘發現已暫停或撤回。全程走正式儲存與授權服務。"""
    tenant, actor, employee, authority, connector, calls, rows, as_of = _late_setup(admin_database_url, app_database_url)
    middle, grant = rows[1], rows[1]["grant"]["id"]
    with db.connect(app_database_url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        service = _factory(authority)(conn, tenant)
        if change == "paused":
            service.pause_standing_rule(tenant_id=tenant, approval_id=grant, paused_by=employee, reason="paused after gate", expected_sequence=0, idempotency_key="late-pause")
        else:
            changed_at = conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc).isoformat()
            service.revoke_approval(tenant_id=tenant, approval_id=grant, revoked_by=employee, reason="revoked after gate", effective_at=changed_at, created_at=changed_at)
    storage = PostgresExecutionStorage(lambda: db.connect(app_database_url), actor_id=actor, authorization_factory=_factory(authority))
    with storage.short_tx(tenant) as conn:
        gate = storage.evaluate_due_schedules(conn, tenant_id=tenant, as_of=as_of)
        assert [(item["task_id"], item["action"]) for item in gate] == [(row["task"]["id"], "DISPATCH") for row in rows]
    worker = ExecutionWorker(storage, connector)
    # 直接派送維持拋出授權錯誤，不留下任何寫入。
    with pytest.raises(AuthorizationError, match="AUTHORIZATION_REVOKED"):
        worker.dispatch_task(tenant, middle["task"]["id"], holder="direct", now=as_of)
    assert calls == []

    result = worker.run_due_schedules(tenant, as_of=as_of, holder="late", now=as_of, escalation_owner=employee)
    assert [(item["task_id"], item["action"]) for item in result] == [
        (row["task"]["id"], action) for row, action in zip(rows, ("DISPATCH", "BLOCK", "DISPATCH"))]
    assert result[1]["reasons"] == ("AUTHORIZATION_INVALID",)
    assert calls == [rows[0]["task"]["business_key"], rows[2]["task"]["business_key"]]
    _assert_late_block(app_database_url, tenant, actor, middle)


class _InvalidatedAfterClaimStorage(PostgresExecutionStorage):
    """在 claim 寫入租約後注入失效：同一 savepoint 內以正式命令暫停規則並重查。"""

    target = authority = employee = grant = None

    def claim_unsent_task_for_dispatch(self, conn, **kwargs):
        claimed = super().claim_unsent_task_for_dispatch(conn, **kwargs)
        if kwargs["task_id"] == self.target:
            assert claimed["status"] == "EXECUTING" and claimed["lease_holder"] == kwargs["holder"]
            tenant = kwargs["tenant_id"]
            _factory(self.authority)(conn, tenant).pause_standing_rule(tenant_id=tenant, approval_id=self.grant, paused_by=self.employee, reason="paused after claim", expected_sequence=0, idempotency_key="claim-pause")
            work = self.get_work(conn, tenant_id=tenant, work_id=str(claimed["work_id"]))
            self.mark_dispatched_authorization(conn, tenant_id=tenant, work=work, task=claimed, now=kwargs["now"])
        return claimed


def test_authorization_failure_after_claim_rolls_back_savepoint_and_keeps_original_key(admin_database_url, app_database_url):
    tenant, actor, employee, authority, connector, calls, rows, as_of = _late_setup(admin_database_url, app_database_url)
    connect, factory = (lambda: db.connect(app_database_url)), _factory(authority)
    storage = _InvalidatedAfterClaimStorage(connect, actor_id=actor, authorization_factory=factory)
    storage.target, storage.grant = rows[1]["task"]["id"], rows[1]["grant"]["id"]
    storage.authority, storage.employee = authority, employee

    result = ExecutionWorker(storage, connector).run_due_schedules(tenant, as_of=as_of, holder="late", now=as_of, escalation_owner=employee)
    assert [item["action"] for item in result] == ["DISPATCH", "BLOCK", "DISPATCH"]
    assert calls == [rows[0]["task"]["business_key"], rows[2]["task"]["business_key"]]
    _assert_late_block(app_database_url, tenant, actor, rows[1])

    # 暫停也在 savepoint 內回滾，規則仍有效：下一輪以原操作鍵派送一次，已送出的兩筆不重送。
    again = ExecutionWorker(PostgresExecutionStorage(connect, actor_id=actor, authorization_factory=factory), connector).run_due_schedules(tenant, as_of=as_of, holder="again", now=as_of)
    assert (rows[1]["task"]["id"], "DISPATCH") in [(item["task_id"], item["action"]) for item in again]
    assert sorted(calls) == sorted(row["task"]["business_key"] for row in rows)
