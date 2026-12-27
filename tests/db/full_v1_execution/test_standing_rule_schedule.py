"""PostgreSQL regression for scheduled reusable-authorization dispatches."""
from __future__ import annotations

from copy import deepcopy
import uuid
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

from db.repository import db, execution_repository, full_v1, work_repository
from services.authorization.canonical_json import payload_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.execution.worker import ExecutionWorker, PostgresExecutionStorage
from tests.db.full_v1_execution._helpers import (
    create_store_case, make_mock_connector, record_publication_capability, setup_store,
)
from tests.db.full_v1_execution.test_inbox_schedule_and_obligations import _record_source_version


class _ScheduleAuthority:
    """Trusted adapter; all authorization persistence uses the production repository."""

    def __init__(self, employee: dict[str, str]) -> None:
        self.employee = employee
        self.payloads: dict[tuple[str, str], dict] = {}

    def permits(self, _tenant, actor, action, _verified_ref, _resource_id):
        if action == "execute":
            return actor.get("actor_kind") == "AI_AGENT"
        return actor == self.employee

    def current(self, _tenant, work_id, root_key):
        value = self.payloads.get((str(work_id), root_key))
        return deepcopy(value) if value is not None else None

    def confirmation(self, _tenant, _evidence_ref):
        return None


class _LateStandingRulePauseStorage(PostgresExecutionStorage):
    """Use the formal PAUSE command after the readonly gate, before mark."""

    def __init__(self, *args, blocked_task_id: str, app_database_url: str,
                 authority: _ScheduleAuthority, rule_id: str, employee: dict[str, str], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._blocked_task_id, self._app_database_url = blocked_task_id, app_database_url
        self._authority, self._rule_id, self._employee, self._paused = authority, rule_id, employee, False

    def mark_dispatched_authorization(self, conn, *, tenant_id, work, task, now):
        if str(task["id"]) == self._blocked_task_id and not self._paused:
            # Separate committed connection: the worker savepoint rolls back only its claim.
            with db.connect(self._app_database_url) as other:
                with db.tenant_transaction(other, tenant_id):
                    AuthorizationService(PostgresAuthorizationRepository(
                        other, tenant_id=tenant_id, authority=self._authority
                    )).pause_standing_rule(
                        tenant_id=tenant_id, approval_id=self._rule_id, paused_by=self._employee,
                        reason="merchant paused routine publication", expected_sequence=0,
                        idempotency_key=f"pause:{self._rule_id}", now=now,
                    )
            self._paused = True
        return super().mark_dispatched_authorization(conn, tenant_id=tenant_id, work=work, task=task, now=now)


def _payload(*, tenant_id: str, work_id: str, root_key: str, account_id: str,
             target: dict[str, str], expiry: str) -> dict:
    item = {
        "item_id": "publication", "operation": "publication.update", "purpose": "CONTENT_UPDATE",
        "channel": "OTA", "account": account_id, "resource_ref": target, "resource_revision": 1,
        "expires_at": expiry,
    }
    return {
        "schema_version": "1.0", "canonicalization_version": "travel-canonical-json-v1",
        "tenant_id": tenant_id, "purpose": "CONTENT_UPDATE", "target_type": "SERVICE",
        "target_id": target, "target_revision": 1, "work_id": ref(tenant_id, work_id),
        "work_revision": 1, "owner_revision": 0, "root_business_key": root_key,
        "operation": "publication.update", "service_or_policy_version": "publication-v1",
        "expires_at": expiry, "data_purpose": "channel_update", "manifest_items": [item],
        "customer_impact": "publish approved service", "required_consent_refs": [],
        "approval_option_id": "grant", "subject": {"actor_kind": "MERCHANT", "actor_id": tenant_id},
    }


def _create_work(conn, *, tenant_id: str, case_id: str, work_id: str):
    return work_repository.create_work(
        conn, tenant_id=tenant_id, work_id=work_id, case_id=case_id, work_type="SERVICE_REVISION",
        objective="scheduled publication", completion_contract_version="v1",
        completion_conditions=[{"condition_id": "published", "description": "readback", "satisfied": False}],
        principal={"actor_kind": "AI_AGENT", "actor_id": str(uuid.uuid4())},
    )


def test_real_pause_after_gate_blocks_only_one_due_grant_schedule_in_pg(admin_database_url, app_database_url):
    """Three grant-backed Works; late PAUSE creates no claim/attempt and batch continues."""
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id, source_id = (
        ctx["tenant_id"], ctx["actor"], ctx["account_id"], ctx["source_id"]
    )
    now_dt = datetime.now(timezone.utc)
    now, dispatch_at = now_dt.isoformat(), (now_dt + timedelta(seconds=5)).isoformat()
    expiry, observed_at = (now_dt + timedelta(hours=2)).isoformat(), (now_dt - timedelta(minutes=5)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
    authority, target = _ScheduleAuthority(employee), ref(tenant_id, str(uuid.uuid4()))
    connector = make_mock_connector(tenant_id, account_id, observed_at)
    submit_calls: list[str] = []
    original_submit = connector.submit_publication
    connector.submit_publication = lambda *a, **kw: (submit_calls.append(a[1]), original_submit(*a, **kw))[1]  # type: ignore[method-assign]

    with db.connect(app_database_url) as conn:
        with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
            record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=observed_at)
            policy_case, policy_work = create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id), str(uuid.uuid4())
            _create_work(conn, tenant_id=tenant_id, case_id=policy_case, work_id=policy_work)
            policy_payload = _payload(tenant_id=tenant_id, work_id=policy_work, root_key=f"policy:{uuid.uuid4()}", account_id=account_id, target=target, expiry=expiry)
            policy_payload.update(max_uses=3, principal_kind="AI_AGENT")
            svc = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant_id, authority=authority))
            decision, nonce = svc.create_decision(
                tenant_id=tenant_id, work_id=ref(tenant_id, policy_work), decision_type="AUTHORITY_GRANT",
                options=[{"option_id": "grant", "description": "routine publication"}], display_payload=policy_payload,
                target_revision=1, expires_at=expiry, requested_role="EMPLOYEE", created_at=now,
            )
            grant = svc.approve_decision(
                tenant_id=tenant_id, decision_id=decision["id"], expected_revision=1, selected_option_id="grant",
                nonce_id=nonce, approved_by=employee, verified_actor_ref=f"emp:{actor_id}",
                scope_manifest=policy_payload["manifest_items"], approved_at=now,
                idempotency_key=f"grant:{decision['id']}", policy_version="publication-v1", expires_at=expiry,
            )
            rows = []
            for index in range(3):
                case_id, work_id, task_id = create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id), str(uuid.uuid4()), str(uuid.uuid4())
                root = f"publication:{index}:{uuid.uuid4()}"
                payload = _payload(tenant_id=tenant_id, work_id=work_id, root_key=root, account_id=account_id, target=target, expiry=expiry)
                authority.payloads[(work_id, root)] = payload
                _create_work(conn, tenant_id=tenant_id, case_id=case_id, work_id=work_id)
                task = execution_repository.create_execution_task(
                    conn, tenant_id=tenant_id, task_id=task_id, work_id=work_id, kind="ACTION",
                    operation="publication.update", business_key=root, request_hash=payload_hash(payload),
                    request_snapshot=payload, postcondition_version="v1", postcondition={},
                )
                auth = svc.try_issue_policy_covered_authorization(
                    tenant_id=tenant_id, work_id=ref(tenant_id, work_id), root_business_key=root,
                    capabilities=["publication.update"], manifest=payload["manifest_items"], issued_at=now, now=now,
                )
                assert auth is not None and auth["grant_refs"] == [ref(tenant_id, grant["id"])]
                svc.consume_authorization_use(
                    tenant_id=tenant_id, authorization_id=auth["id"], root_task_id=ref(tenant_id, task_id),
                    root_business_key=root, request_hash=payload_hash(payload), used_at=now, now=now,
                )
                conn.execute("UPDATE work SET authority_context=%s WHERE tenant_id=%s AND id=%s", (
                    Jsonb({"execution_authorization_id": ref(tenant_id, auth["id"])}), tenant_id, work_id,
                ))
                version_id = str(uuid.uuid4())
                _record_source_version(conn, tenant_id=tenant_id, account_id=account_id, source_id=source_id,
                                       version_id=version_id, revision=1, observed_at=observed_at)
                conn.execute("INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
                             (tenant_id, work_id, task_id, version_id, now))
                rows.append((work_id, task))

    def auth_factory(conn, tenant):
        return AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority))

    blocked_work, blocked_task = rows[1]
    storage = _LateStandingRulePauseStorage(
        lambda: db.connect(app_database_url), actor_id=actor_id, authorization_factory=auth_factory,
        blocked_task_id=blocked_task["id"], app_database_url=app_database_url, authority=authority,
        rule_id=grant["id"], employee=employee,
    )
    results = ExecutionWorker(storage, connector).run_due_schedules(
        tenant_id, as_of=dispatch_at, holder="schedule-pg", now=dispatch_at,
    )
    by_task = {item["task_id"]: item for item in results}
    assert [by_task[row[1]["id"]]["action"] for row in rows] == ["DISPATCH", "BLOCK", "DISPATCH"]
    assert set(submit_calls) == {rows[0][1]["business_key"], rows[2][1]["business_key"]}

    with db.connect(app_database_url) as conn:
        with db.tenant_transaction(conn, tenant_id):
            current = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=blocked_task["id"])
            assert current["status"] == "NEW" and current["lease_holder"] is None and current["lease_until"] is None
            assert execution_repository.list_attempts_for_task(conn, tenant_id=tenant_id, task_id=blocked_task["id"]) == []
            assert conn.execute("SELECT state FROM operation_schedule WHERE tenant_id=%s AND task_id=%s", (tenant_id, blocked_task["id"])).fetchone()[0] == "SCHEDULED"
            assert any(e["event_type"] == "execution.schedule_blocked" for e in work_repository.list_work_events(conn, tenant_id=tenant_id, work_id=blocked_work))
            assert conn.execute("SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s AND event_type='execution.schedule_blocked'", (tenant_id, blocked_work)).fetchone()[0] == 1
            AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant_id, authority=authority)).resume_standing_rule(
                tenant_id=tenant_id, approval_id=grant["id"], resumed_by=employee,
                reason="merchant resumed routine publication", expected_sequence=1,
                idempotency_key=f"resume:{grant['id']}", now=(now_dt + timedelta(seconds=6)).isoformat(),
            )
    resumed_at = (now_dt + timedelta(seconds=7)).isoformat()
    resumed = ExecutionWorker(PostgresExecutionStorage(lambda: db.connect(app_database_url), actor_id=actor_id, authorization_factory=auth_factory), connector).run_due_schedules(
        tenant_id, as_of=resumed_at, holder="schedule-pg-resume", now=resumed_at,
    )
    assert any(row["task_id"] == blocked_task["id"] and row["action"] == "DISPATCH" for row in resumed)
    assert submit_calls.count(blocked_task["business_key"]) == 1


def test_due_grant_schedules_fail_closed_for_revoke_expiry_scope_and_cross_tenant_ref(
    admin_database_url, app_database_url,
):
    """The readonly schedule gate rejects every stale grant variant before a claim.

    This deliberately uses the same production AuthorizationService commands and
    PostgreSQL repositories as dispatch.  The scope case changes the authority's
    current payload after issue (the condition recheck is designed to catch), and
    the cross-tenant case is a malformed TenantScopedRef at the schedule boundary.
    """
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id, source_id = (
        ctx["tenant_id"], ctx["actor"], ctx["account_id"], ctx["source_id"]
    )
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    dispatch_at = (now_dt + timedelta(seconds=10)).isoformat()
    observed_at = (now_dt - timedelta(minutes=5)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
    authority = _ScheduleAuthority(employee)
    connector = make_mock_connector(tenant_id, account_id, observed_at)
    submit_calls: list[str] = []
    original_submit = connector.submit_publication
    connector.submit_publication = lambda *a, **kw: (submit_calls.append(a[1]), original_submit(*a, **kw))[1]  # type: ignore[method-assign]

    rows: dict[str, tuple[str, dict, str, dict]] = {}
    with db.connect(app_database_url) as conn:
        with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
            record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=observed_at)
            svc = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant_id, authority=authority))

            def create_due_grant(label: str, *, expiry: str) -> None:
                policy_case, policy_work = create_store_case(
                    app_database_url, tenant_id=tenant_id, actor_id=actor_id
                ), str(uuid.uuid4())
                _create_work(conn, tenant_id=tenant_id, case_id=policy_case, work_id=policy_work)
                target = ref(tenant_id, str(uuid.uuid4()))
                policy_payload = _payload(
                    tenant_id=tenant_id, work_id=policy_work, root_key=f"policy:{label}:{uuid.uuid4()}",
                    account_id=account_id, target=target, expiry=expiry,
                )
                policy_payload.update(max_uses=3, principal_kind="AI_AGENT")
                decision, nonce = svc.create_decision(
                    tenant_id=tenant_id, work_id=ref(tenant_id, policy_work), decision_type="AUTHORITY_GRANT",
                    options=[{"option_id": "grant", "description": "routine publication"}],
                    display_payload=policy_payload, target_revision=1, expires_at=expiry,
                    requested_role="EMPLOYEE", created_at=now,
                )
                grant = svc.approve_decision(
                    tenant_id=tenant_id, decision_id=decision["id"], expected_revision=1,
                    selected_option_id="grant", nonce_id=nonce, approved_by=employee,
                    verified_actor_ref=f"emp:{actor_id}", scope_manifest=policy_payload["manifest_items"],
                    approved_at=now, idempotency_key=f"grant:{label}:{decision['id']}",
                    policy_version="publication-v1", expires_at=expiry,
                )
                case_id, work_id, task_id = (
                    create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
                    str(uuid.uuid4()), str(uuid.uuid4()),
                )
                root = f"publication:{label}:{uuid.uuid4()}"
                payload = _payload(
                    tenant_id=tenant_id, work_id=work_id, root_key=root, account_id=account_id,
                    target=target, expiry=(now_dt + timedelta(hours=2)).isoformat(),
                )
                authority.payloads[(work_id, root)] = payload
                _create_work(conn, tenant_id=tenant_id, case_id=case_id, work_id=work_id)
                task = execution_repository.create_execution_task(
                    conn, tenant_id=tenant_id, task_id=task_id, work_id=work_id, kind="ACTION",
                    operation="publication.update", business_key=root, request_hash=payload_hash(payload),
                    request_snapshot=payload, postcondition_version="v1", postcondition={},
                )
                auth = svc.try_issue_policy_covered_authorization(
                    tenant_id=tenant_id, work_id=ref(tenant_id, work_id), root_business_key=root,
                    capabilities=["publication.update"], manifest=payload["manifest_items"], issued_at=now, now=now,
                )
                assert auth is not None and auth["grant_refs"] == [ref(tenant_id, grant["id"])]
                svc.consume_authorization_use(
                    tenant_id=tenant_id, authorization_id=auth["id"], root_task_id=ref(tenant_id, task_id),
                    root_business_key=root, request_hash=payload_hash(payload), used_at=now, now=now,
                )
                conn.execute("UPDATE work SET authority_context=%s WHERE tenant_id=%s AND id=%s", (
                    Jsonb({"execution_authorization_id": ref(tenant_id, auth["id"])}), tenant_id, work_id,
                ))
                version_id = str(uuid.uuid4())
                _record_source_version(conn, tenant_id=tenant_id, account_id=account_id, source_id=source_id,
                                       version_id=version_id, revision=1, observed_at=observed_at)
                conn.execute("INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
                             (tenant_id, work_id, task_id, version_id, now))
                rows[label] = (work_id, task, grant["id"], auth)

            live_expiry = (now_dt + timedelta(hours=2)).isoformat()
            create_due_grant("revoked", expiry=live_expiry)
            create_due_grant("expired", expiry=(now_dt + timedelta(seconds=1)).isoformat())
            create_due_grant("scope", expiry=live_expiry)
            create_due_grant("cross-tenant", expiry=live_expiry)

            svc.revoke_approval(
                tenant_id=tenant_id, approval_id=rows["revoked"][2], revoked_by=employee,
                reason="merchant withdrew routine publication", effective_at=now, created_at=now,
            )
            scope_work, scope_task, _scope_grant, _scope_auth = rows["scope"]
            changed = authority.payloads[(scope_work, scope_task["business_key"])]
            changed["manifest_items"][0]["account"] = str(uuid.uuid4())
            cross_work, _cross_task, _cross_grant, cross_auth = rows["cross-tenant"]
            conn.execute("UPDATE work SET authority_context=%s WHERE tenant_id=%s AND id=%s", (
                Jsonb({"execution_authorization_id": ref(ctx["south_tenant_id"], cross_auth["id"])}),
                tenant_id, cross_work,
            ))

    def auth_factory(conn, tenant):
        return AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority))

    results = ExecutionWorker(
        PostgresExecutionStorage(lambda: db.connect(app_database_url), actor_id=actor_id, authorization_factory=auth_factory),
        connector,
    ).run_due_schedules(tenant_id, as_of=dispatch_at, holder="schedule-stale-grant", now=dispatch_at)
    by_task = {item["task_id"]: item for item in results}
    assert all(by_task[task["id"]]["action"] == "BLOCK" for _work, task, _grant, _auth in rows.values())
    assert submit_calls == []

    with db.connect(app_database_url) as conn:
        with db.tenant_transaction(conn, tenant_id):
            for work_id, task, _grant_id, auth in rows.values():
                current = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task["id"])
                assert current["status"] == "NEW" and current["lease_holder"] is None and current["lease_until"] is None
                assert execution_repository.list_attempts_for_task(conn, tenant_id=tenant_id, task_id=task["id"]) == []
                assert conn.execute("SELECT state FROM operation_schedule WHERE tenant_id=%s AND task_id=%s", (tenant_id, task["id"])).fetchone()[0] == "SCHEDULED"
                assert conn.execute("SELECT count(*) FROM authorization_use WHERE tenant_id=%s AND authorization_id=%s", (tenant_id, auth["id"])).fetchone()[0] == 1
                assert any(event["event_type"] == "execution.schedule_blocked" for event in work_repository.list_work_events(conn, tenant_id=tenant_id, work_id=work_id))
