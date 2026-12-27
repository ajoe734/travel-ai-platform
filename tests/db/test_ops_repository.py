"""ENG-09 hosted-PostgreSQL verification for RLS operational projections."""
from __future__ import annotations

from datetime import timedelta
import hashlib
import json
from types import SimpleNamespace
import uuid

import pytest

from db.repository import approval_repository, db as repo_db, execution_repository, ops_repository, outbox_inbox_repository, publication_repository, work_repository
from services.application import journey
from services.authorization import canonical_json
from services.ops.canary import ChannelFlag, UnresolvedOperations, assess_rollback_readiness, measure_unresolved
from services.ops.recovery import incident_report
from services.ops.telemetry import RuntimeTelemetryCounters, collect_tenant_telemetry
from tests.db.full_v1_aftercare.test_application import approve, balance, setup as refund_setup
from tests.db.full_v1_aftercare.test_remedy_notification_concurrency import _remedy_action

__all__ = ["refund_setup"]

_BACKLOG_COLUMNS = {
    "tenant_id", "work_id", "task_id", "operation", "status", "deadline",
    "next_run_at", "lease_until", "schedule", "due_at", "refund", "notification",
}
_DELIVERY_EVIDENCE_CASES = [
    (None, "UNKNOWN"),
    ("null", "UNKNOWN"),
    ("{}", "UNKNOWN"),
    ("true", "UNKNOWN"),
    ("1", "UNKNOWN"),
    ('"receipt"', "UNKNOWN"),
    ('["receipt"]', "UNKNOWN"),
    ('{"receipt":"verified"}', "DELIVERED"),
]


def _stopped_flag(tenant_id: str) -> ChannelFlag:
    return ChannelFlag(tenant_id, "LINE", "MOCK", mode="STOPPED", single_owner=True, policy_version="v2")


def _assess_rollback(tenant_id: str, unresolved: UnresolvedOperations):
    return assess_rollback_readiness(
        _stopped_flag(tenant_id),
        unresolved=unresolved,
        schema_compatible=True,
        external_committed=False,
    )


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _task(conn, tenant_id, work_id, *, status="WAITING", deadline="2020-01-01T00:00:00Z"):
    task_id = str(uuid.uuid4())
    with repo_db.tenant_transaction(conn, tenant_id):
        execution_repository.create_execution_task(conn, tenant_id=tenant_id, task_id=task_id, work_id=work_id,
            kind="ACTION", operation="supplier.booking.create", business_key=f"booking:{task_id}", request_hash=_hash(task_id),
            request_snapshot={}, postcondition_version="v1", postcondition={}, deadline=deadline)
        execution_repository.update_task_status(conn, tenant_id=tenant_id, task_id=task_id, expected_revision=1,
            new_status=status, next_run_at="2020-01-01T00:00:00Z")
    return task_id


def test_trace_joins_attempt_to_observation_and_hides_other_tenant(conn, tenant_a, tenant_b, case_factory, work_factory, payment_chain_factory):
    case_a, case_b = case_factory(tenant_a), case_factory(tenant_b)
    work_a, work_b = work_factory(tenant_a, case_a), work_factory(tenant_b, case_b)
    task_a, task_b = _task(conn, tenant_a, work_a), _task(conn, tenant_b, work_b)
    attempt_id = str(uuid.uuid4())
    with repo_db.tenant_transaction(conn, tenant_a):
        execution_repository.record_attempt(conn, tenant_id=tenant_a, attempt_id=attempt_id, task_id=task_a, attempt_no=1,
            attempt_kind="DISPATCH", fence_token=1, request_hash=_hash("attempt"), started_at="2026-01-01T00:00:00Z")
        execution_repository.append_observation(conn, tenant_id=tenant_a, attempt_id=attempt_id, sequence=1,
            observed_at="2026-01-01T00:00:01Z", transport_result="TIMEOUT", outcome="UNKNOWN", external_ref="provider-1")
        work_repository.create_completion_evidence(conn, tenant_id=tenant_a, evidence_id=str(uuid.uuid4()), work_id=work_a,
            task_id=task_a, evidence_type="READBACK", environment="MOCK", external_ref="provider-1",
            observed_at="2026-01-01T00:01:00Z", verifier_version="test")
    chain = payment_chain_factory(tenant_a, case_a, 100)
    with repo_db.tenant_transaction(conn, tenant_a):
        conn.execute("UPDATE order_record SET supplier_booking_external_ref='booking-1', payment_external_transaction_id='order-payment-1' WHERE tenant_id=%s AND id=%s", (tenant_a, chain["order_id"]))
        conn.execute("UPDATE payment SET external_transaction_id='payment-1' WHERE tenant_id=%s AND id=%s", (tenant_a, chain["payment_id"]))
        conn.execute("""INSERT INTO refund (tenant_id,id,payment_id,business_key,amount_minor_units,currency,currency_scale_ref,state,provider_refund_id)
                        VALUES (%s,%s,%s,%s,1,'TWD','iso4217-minor-unit-2','SUCCEEDED','refund-1')""", (tenant_a, str(uuid.uuid4()), chain["payment_id"], f"refund:{task_a}"))
        decision_id, approval_id, version_id, service_id = (str(uuid.uuid4()) for _ in range(4))
        content = {"title": "trace publication"}
        approved_payload = {"purpose": "publish", "service_id": service_id, "version": 1, "content": content}
        approval_repository.create_decision_request(conn, tenant_id=tenant_a, decision_id=decision_id, revision=1, work_id=work_a,
            decision_type="SERVICE_VERSION_APPROVAL", options=[{"id": "approve"}], payload_hash="0" * 64, target_revision=1,
            expires_at="2030-01-01T00:00:00Z", requested_role="MERCHANT_ADMIN")
        approval_repository.approve_decision(conn, tenant_id=tenant_a, decision_id=decision_id, reviewed_revision=1, selected_option_id="approve",
            approval_id=approval_id, approved_by={"actor_kind": "HUMAN_MERCHANT", "actor_id": "merchant"}, verified_actor_ref="test",
            approved_payload=approved_payload, payload_hash=canonical_json.payload_hash(approved_payload), scope_manifest=[], approved_at="2020-01-01T00:00:00Z")
        publication_repository.create_service_version(conn, tenant_id=tenant_a, version_id=version_id, service_id=service_id, version=1,
            base_version=None, content=content, change_diff={}, content_hash=canonical_json.payload_hash(content), approval_id=approval_id, approved_at="2020-01-01T00:00:00Z")
        publication = publication_repository.create_publication(conn, tenant_id=tenant_a, publication_id=str(uuid.uuid4()), service_version_id=version_id,
            channel="ota", connector_account_id="trace-account", environment="MOCK", business_key=f"booking:{task_a}", desired_version=1)
        publication_repository.observe_publication(conn, tenant_id=tenant_a, publication_id=publication["id"], expected_revision=publication["revision"],
            status="PENDING", submitted_version=1, external_reference="publication-1", reconciliation_token="trace-token")
        trace = ops_repository.assemble_trace(conn, tenant_id=tenant_a, task_id=task_a)
        foreign = ops_repository.assemble_trace(conn, tenant_id=tenant_a, task_id=task_b)
    assert trace["case_id"] == case_a
    assert trace["attempt_observations"][0]["attempt_id"] == attempt_id
    assert trace["attempt_observations"][0]["external_ref"] == "provider-1"
    assert trace["completion_evidence"][0]["external_ref"] == "provider-1"
    assert trace["order_payment_refund"] == [{"order_id": chain["order_id"], "supplier_booking_external_ref": "booking-1", "payment_external_transaction_id": "order-payment-1", "payment_external_transaction": "payment-1", "refund_external_ref": "refund-1"}]
    assert trace["publications"][0]["external_reference"] == "publication-1"
    assert foreign is None


def test_alerts_detect_actionable_rows_without_false_positive_or_cross_tenant(conn, tenant_a, tenant_b, case_factory, work_factory):
    task_a = _task(conn, tenant_a, work_factory(tenant_a, case_factory(tenant_a)))
    task_b = _task(conn, tenant_b, work_factory(tenant_b, case_factory(tenant_b)))
    with repo_db.tenant_transaction(conn, tenant_a):
        outbox_inbox_repository.append_outbox_event(conn, tenant_id=tenant_a, event_id=str(uuid.uuid4()), aggregate_type="WORK",
            aggregate_id=uuid.UUID(task_a), sequence=1, event_type="test", schema_version="v1", payload={}, occurred_at="2020-01-01T00:00:00Z")
        event_id = str(uuid.uuid4())
        outbox_inbox_repository.append_outbox_event(conn, tenant_id=tenant_a, event_id=event_id, aggregate_type="WORK",
            aggregate_id=uuid.UUID(task_a), sequence=2, event_type="recovery", schema_version="v1", payload={}, occurred_at="2020-01-01T00:00:00Z")
        outbox_inbox_repository.mark_outbox_published(conn, tenant_id=tenant_a, event_id=event_id)
        redelivered = conn.execute("SELECT id, dispatch_attempts FROM outbox_event WHERE tenant_id=%s AND id=%s", (tenant_a, event_id)).fetchone()
        alerts = ops_repository.operational_alerts(conn, tenant_id=tenant_a, now="2026-01-01T00:00:00Z", stale_before="2020-01-01T00:00:00Z")
    assert [row["task_id"] for row in alerts["overdue_reconciliation"]] == [task_a]
    assert alerts["outbox_backlog"] == [{"count": 1, "oldest_created_at": alerts["outbox_backlog"][0]["oldest_created_at"]}]
    assert not alerts["expired_execution_lease"]
    assert task_b not in str(alerts)
    assert str(redelivered[0]) == event_id and redelivered[1] == 1


def test_alerts_cover_each_class_and_use_tenant_scoped_ref_json(conn, tenant_a, tenant_b, case_factory, work_factory):
    """Exercise every ENG-09 alert SQL path against the migrated schema/RLS role."""
    case_id, work_id = case_factory(tenant_a), None
    work_id = work_factory(tenant_a, case_id)
    ready_task = _task(conn, tenant_a, work_id, status="READY", deadline="2030-01-01T00:00:00Z")
    lease_task = _task(conn, tenant_a, work_id, status="EXECUTING", deadline="2030-01-01T00:00:00Z")
    decision_id, approval_id, authorization_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    with repo_db.tenant_transaction(conn, tenant_a):
        conn.execute("UPDATE execution_task SET lease_until='2020-01-01T00:00:00Z' WHERE tenant_id=%s AND id=%s", (tenant_a, lease_task))
        approval_repository.create_decision_request(conn, tenant_id=tenant_a, decision_id=decision_id, revision=1, work_id=work_id,
            decision_type="BOOKING_CONFIRMATION", options=[{"id": "accept"}], payload_hash="0" * 64, target_revision=1,
            # A resolved decision whose original expiry is in the past is not
            # an authorization blocker.  Only a still-PENDING decision is.
            expires_at="2020-01-01T00:00:00Z", requested_role="CUSTOMER")
        approval_repository.approve_decision(conn, tenant_id=tenant_a, decision_id=decision_id, reviewed_revision=1, selected_option_id="accept",
            approval_id=approval_id, approved_by={"actor_kind": "CUSTOMER", "actor_id": "merchant"}, verified_actor_ref="test",
            approved_payload={}, payload_hash=canonical_json.payload_hash({}), scope_manifest=[], approved_at="2020-01-01T00:00:00Z")
        resolved_only = ops_repository.operational_alerts(
            conn, tenant_id=tenant_a, now="2026-01-01T00:00:00Z", stale_before="2020-01-01T00:00:00Z"
        )
        assert not resolved_only["authorization_blockers"]
        conn.execute("""INSERT INTO execution_authorization
            (tenant_id,id,work_id,root_business_key,capabilities,approval_refs,manifest_hash,expiry,issued_at)
            VALUES (%s,%s,%s,'booking:ops',%s,%s,%s,'2020-01-01T00:00:00Z','2020-01-01T00:00:00Z')""",
            (tenant_a, authorization_id, work_id, json.dumps(["booking.create"]), json.dumps([{"tenant_id": tenant_a, "id": approval_id}]), "0" * 64))
        approval_repository.create_decision_request(conn, tenant_id=tenant_a, decision_id=str(uuid.uuid4()), revision=1,
            work_id=work_id, decision_type="BOOKING_CONFIRMATION", options=[{"id": "accept"}], payload_hash="1" * 64,
            target_revision=1, expires_at="2020-01-01T00:00:00Z", requested_role="CUSTOMER")
        approval_repository.revoke_approval(conn, tenant_id=tenant_a, revocation_id=str(uuid.uuid4()), approval_id=approval_id,
            revoked_by={"actor_kind": "EMPLOYEE", "actor_id": "merchant"}, reason="withdrawn", effective_at="2020-01-01T00:00:00Z")
        service_id, version_id = str(uuid.uuid4()), str(uuid.uuid4())
        publication_repository.create_service_version(conn, tenant_id=tenant_a, version_id=version_id, service_id=service_id,
            version=1, base_version=None, content={"title": "ops alerts"}, change_diff={},
            content_hash=canonical_json.payload_hash({"title": "ops alerts"}), approval_id=approval_id,
            approved_at="2020-01-01T00:00:00Z")
        dispatching = publication_repository.create_publication(conn, tenant_id=tenant_a, publication_id=str(uuid.uuid4()),
            service_version_id=version_id, channel="dispatching", connector_account_id="ops", environment="MOCK",
            business_key="publication:dispatching", desired_version=1)
        dispatching = publication_repository.claim_publication_dispatch(conn, tenant_id=tenant_a,
            publication_id=dispatching["id"], expected_revision=dispatching["revision"])
        pending = publication_repository.create_publication(conn, tenant_id=tenant_a, publication_id=str(uuid.uuid4()),
            service_version_id=version_id, channel="pending", connector_account_id="ops", environment="MOCK",
            business_key="publication:pending", desired_version=1)
        pending = publication_repository.observe_publication(conn, tenant_id=tenant_a, publication_id=pending["id"],
            expected_revision=pending["revision"], status="PENDING", submitted_version=1,
            external_reference="pending-external", reconciliation_token="pending-token")
        first = outbox_inbox_repository.record_inbound_event(conn, tenant_id=tenant_a, event_id=str(uuid.uuid4()), connector_account_id=None,
            environment=None, producer="ops-test", source_event_id="event-1", raw_hash=_hash("first"), raw_payload={})
        outbox_inbox_repository.record_inbound_event(conn, tenant_id=tenant_a, event_id=str(uuid.uuid4()), connector_account_id=None,
            environment=None, producer="ops-test", source_event_id="event-1", raw_hash=_hash("second"), raw_payload={})
        assert first.outcome == outbox_inbox_repository.InboxOutcome.CREATED
        fresh_alerts = ops_repository.operational_alerts(conn, tenant_id=tenant_a, now="2026-01-01T00:00:00Z", stale_before="2020-01-01T00:00:00Z")
        alerts = ops_repository.operational_alerts(conn, tenant_id=tenant_a, now="2026-01-01T00:00:00Z", stale_before="2099-01-01T00:00:00Z")
    assert lease_task in [row["task_id"] for row in alerts["expired_execution_lease"]]
    assert {row["reason"] for row in alerts["authorization_blockers"]} == {
        "REVOCATION", "EXPIRED_DECISION", "EXPIRED_AUTHORIZATION"
    }
    assert alerts["inbox_exceptions"]
    assert not fresh_alerts["stuck_publications"], "fresh publications must not alert at an explicit old staleness cutoff"
    assert {(row["publication_id"], row["status"]) for row in alerts["stuck_publications"]} == {
        (dispatching["id"], "DISPATCHING"), (pending["id"], "PENDING")
    }
    with repo_db.tenant_transaction(conn, tenant_b):
        isolated = ops_repository.operational_alerts(conn, tenant_id=tenant_b, now="2026-01-01T00:00:00Z", stale_before="2099-01-01T00:00:00Z")
    assert not isolated["overdue_reconciliation"] and not isolated["expired_execution_lease"]
    assert not isolated["authorization_blockers"] and not isolated["inbox_exceptions"] and not isolated["stuck_publications"]
    assert isolated["outbox_backlog"][0]["count"] == 0


def _create_remedy_task(conn, tenant_id, case_factory, work_factory, payment_chain_factory,
                        *, operation, task_status, remedy_state, mismatch=None):
    """Create a real remedy_action + execution_task pair under the formal schema."""
    action = _remedy_action(conn, tenant_id, case_factory, work_factory, payment_chain_factory)
    other_work = work_factory(tenant_id, case_factory(tenant_id)) if mismatch == "work_id" else None
    with repo_db.tenant_transaction(conn, tenant_id):
        work_id, action_key = conn.execute(
            "SELECT work_id::text, business_key FROM remedy_action WHERE tenant_id=%s AND id=%s",
            (tenant_id, action),
        ).fetchone()
        task_key = f"other:{action_key}" if mismatch == "business_key" else action_key
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_id, work_id=work_id, task_id=action, operation=operation,
            kind="ACTION", business_key=task_key, request_hash=_hash(action), request_snapshot={},
            postcondition_version="1", postcondition={"verified": True},
        )
        execution_repository.update_task_status(
            conn, tenant_id=tenant_id, task_id=action, expected_revision=1, new_status=task_status,
        )
        if mismatch == "root_task_id":
            assert conn.execute(
                "UPDATE remedy_action SET state=%s, root_task_id=NULL WHERE tenant_id=%s AND id=%s",
                (remedy_state, tenant_id, action),
            ).rowcount == 1
        elif mismatch == "work_id":
            assert conn.execute(
                "UPDATE remedy_action SET state=%s, root_task_id=%s, work_id=%s WHERE tenant_id=%s AND id=%s",
                (remedy_state, action, other_work, tenant_id, action),
            ).rowcount == 1
        else:
            assert conn.execute(
                "UPDATE remedy_action SET state=%s, root_task_id=%s WHERE tenant_id=%s AND id=%s",
                (remedy_state, action, tenant_id, action),
            ).rowcount == 1
    return action, work_id


@pytest.mark.parametrize("refund, task_status", [("SUCCEEDED", "DONE"), ("FAILED", "FAILED")])
def test_aftercare_refund_result_notification_evidence_and_rollback_readiness(
    conn, tenant_a, tenant_b, refund_setup, refund, task_status,
):
    """Formal PG verification for missing/invalid/wrong-key aftercare result notifications."""
    source, service, args, _ = refund_setup
    source.replies = [refund]
    action = service.execute(conn, **approve(conn, tenant_a, refund_setup))["id"]
    key = "result:" + action
    with repo_db.tenant_transaction(conn, tenant_a):
        def check(notice: str):
            rows = ops_repository.recovery_backlog(conn, tenant_id=tenant_a)
            found = measure_unresolved(conn, tenant_id=tenant_a)
            assessment = _assess_rollback(tenant_a, found)
            if notice == "DELIVERED":
                assert rows == []
                assert found == UnresolvedOperations(pending=0, unknown=0, in_flight=0)
                assert assessment.action == "ROLLBACK_READY" and assessment.blockers == ()
                return
            item, = rows
            assert set(item) == _BACKLOG_COLUMNS
            assert "evidence" not in item and "business_key" not in item
            assert (
                item["tenant_id"], item["work_id"], item["task_id"], item["operation"],
                item["status"], item["refund"], item["notification"],
            ) == (tenant_a, args["work_id"], action, "aftercare.refund", task_status, refund, notice)
            if notice == "PENDING":
                assert found == UnresolvedOperations(pending=1, unknown=0, in_flight=0)
                assert assessment.action == "BLOCKED" and assessment.blockers == ("PENDING",)
            elif notice == "FAILED":
                assert found == UnresolvedOperations(pending=0, unknown=0, in_flight=1)
                assert assessment.action == "BLOCKED" and assessment.blockers == ("IN_FLIGHT",)
            else:
                assert notice == "UNKNOWN"
                assert found == UnresolvedOperations(pending=0, unknown=1, in_flight=0)
                assert assessment.action == "BLOCKED" and assessment.blockers == ("UNKNOWN",)

        check("PENDING")
        assert ops_repository.recovery_backlog(conn, tenant_id=tenant_b) == []

        assert conn.execute(
            """UPDATE remedy_notification SET state='FAILED', evidence='{"error":"delivery_failed"}'::jsonb
               WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
            (tenant_a, action, key),
        ).rowcount == 1
        check("FAILED")

        # Fixed contract expectations covering SQL NULL, JSON null, empty object, scalars, array, and non-empty object.
        for encoded, expected in _DELIVERY_EVIDENCE_CASES:
            assert conn.execute(
                """UPDATE remedy_notification SET state='DELIVERED', evidence=%s::jsonb
                   WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
                (encoded, tenant_a, action, key),
            ).rowcount == 1
            check(expected)

        # Mutate to wrong key while keeping the valid non-empty object evidence from the last iteration.
        assert conn.execute(
            """UPDATE remedy_notification SET business_key=%s
               WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
            ("other:" + action, tenant_a, action, key),
        ).rowcount == 1
        check("UNKNOWN")
        check("UNKNOWN")

        # Read compatibility checks: telemetry, recovery, journey.
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0] + timedelta(seconds=1)
        snap = collect_tenant_telemetry(
            conn, tenant_id=tenant_a, now=now, task_ids=(), runtime=RuntimeTelemetryCounters(),
        )
        assert snap.operations.initial_dispatches == 1
        assert snap.operations.additional_dispatches == 0
        assert all(r.unreadable_reason is None for r in snap.reconciliations)

        ctx = SimpleNamespace(conn=conn, tenant=tenant_a, require=lambda *roles: None)
        r_item, = incident_report(
            ctx, source_account=source.connector, environment="MOCK", source_kind="refund",
        )
        assert (
            r_item["task_id"], r_item["status"], r_item["refund"],
            r_item["notification"], r_item["matched_source"],
        ) == (action, task_status, refund, "UNKNOWN", False)
        assert "evidence" not in r_item and "business_key" not in r_item

        j_item, = journey.trace(conn, tenant_a, args["work_id"])["recovery"]
        assert (j_item["task_id"], j_item["status"], j_item["refund"], j_item["notification"]) == (
            action, task_status, refund, "UNKNOWN",
        )
        assert "evidence" not in j_item and "business_key" not in j_item

        assert conn.execute(
            "SELECT count(*) FROM execution_attempt WHERE tenant_id=%s AND task_id=%s",
            (tenant_a, action),
        ).fetchone() == (1,)

    # Verify cross-tenant RLS isolation while tenant_a's wrong-key UNKNOWN state is committed.
    with repo_db.tenant_transaction(conn, tenant_b):
        assert ops_repository.recovery_backlog(conn, tenant_id=tenant_b) == []
        assert ops_repository.recovery_backlog(conn, tenant_id=tenant_a) == []
        other_found = measure_unresolved(conn, tenant_id=tenant_b)
        assert other_found == UnresolvedOperations(pending=0, unknown=0, in_flight=0)
        assert _assess_rollback(tenant_b, other_found).action == "ROLLBACK_READY"

    # Repair the business_key back to result:<action> with valid DELIVERED evidence and confirm blocker clears.
    with repo_db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            """UPDATE remedy_notification SET business_key=%s
               WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
            (key, tenant_a, action, "other:" + action),
        ).rowcount == 1
        assert ops_repository.recovery_backlog(conn, tenant_id=tenant_a) == []
        repaired = measure_unresolved(conn, tenant_id=tenant_a)
        assert repaired == UnresolvedOperations(pending=0, unknown=0, in_flight=0)
        assert _assess_rollback(tenant_a, repaired).action == "ROLLBACK_READY"
        assert journey.trace(conn, tenant_a, args["work_id"])["recovery"] == []

    assert balance(conn, tenant_a, args) == (0, 60 if refund == "SUCCEEDED" else 0)
    assert [method for method, _ in source.calls] == ["submit"]


@pytest.mark.parametrize("operation, task_status, remedy_state, mismatch, expected_notification", [
    ("aftercare.credit_grant", "DONE", "SUCCEEDED", None, "UNKNOWN"),
    ("aftercare.credit_grant", "FAILED", "FAILED", None, "UNKNOWN"),
    ("aftercare.credit_grant", "WAITING", "PENDING", None, None),
    ("aftercare.credit_grant", "CANCELLED", "CANCELLED", None, "ABSENT"),
    ("credit.grant", "DONE", "SUCCEEDED", None, "ABSENT"),
    ("aftercare.credit_grant", "DONE", "SUCCEEDED", "root_task_id", "ABSENT"),
    ("aftercare.credit_grant", "DONE", "SUCCEEDED", "work_id", "ABSENT"),
    ("aftercare.credit_grant", "DONE", "SUCCEEDED", "business_key", "ABSENT"),
])
def test_absent_notice_scope_controls_and_binding_keys(
    conn, tenant_a, case_factory, work_factory, payment_chain_factory,
    operation, task_status, remedy_state, mismatch, expected_notification,
):
    action, work_id = _create_remedy_task(
        conn, tenant_a, case_factory, work_factory, payment_chain_factory,
        operation=operation, task_status=task_status, remedy_state=remedy_state, mismatch=mismatch,
    )
    with repo_db.tenant_transaction(conn, tenant_a):
        rows = ops_repository.recovery_backlog(conn, tenant_id=tenant_a)
        found = measure_unresolved(conn, tenant_id=tenant_a)
        assessment = _assess_rollback(tenant_a, found)
        if expected_notification == "ABSENT":
            assert rows == []
            assert found == UnresolvedOperations(pending=0, unknown=0, in_flight=0)
            assert assessment.action == "ROLLBACK_READY"
            return

        item, = rows
        assert set(item) == _BACKLOG_COLUMNS
        assert (item["tenant_id"], item["work_id"], item["task_id"], item["operation"],
                item["status"], item["notification"]) == (
            tenant_a, work_id, action, operation, task_status, expected_notification,
        )
        if expected_notification == "UNKNOWN":
            assert found == UnresolvedOperations(pending=0, unknown=1, in_flight=0)
            assert assessment.action == "BLOCKED" and assessment.blockers == ("UNKNOWN",)
            conn.execute(
                """INSERT INTO remedy_notification
                       (tenant_id, id, remedy_action_id, business_key, state, evidence)
                   VALUES (%s, %s, %s, %s, 'DELIVERED', '{"receipt":"verified"}'::jsonb)""",
                (tenant_a, str(uuid.uuid4()), action, "result:" + action),
            )
            assert ops_repository.recovery_backlog(conn, tenant_id=tenant_a) == []
            repaired = measure_unresolved(conn, tenant_id=tenant_a)
            assert repaired == UnresolvedOperations(pending=0, unknown=0, in_flight=0)
            assert _assess_rollback(tenant_a, repaired).action == "ROLLBACK_READY"
        else:
            assert expected_notification is None
            assert found == UnresolvedOperations(pending=1, unknown=0, in_flight=0)
            assert assessment.action == "BLOCKED" and assessment.blockers == ("PENDING",)


def test_recovery_backlog_mixed_states_and_repair_delta(
    conn, tenant_a, case_factory, work_factory, payment_chain_factory, refund_setup,
):
    source, service, args, _ = refund_setup
    source.replies = ["SUCCEEDED"]
    refund_action = service.execute(conn, **approve(conn, tenant_a, refund_setup))["id"]
    with repo_db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            """UPDATE remedy_notification SET state='DELIVERED', evidence='{}'::jsonb
               WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
            (tenant_a, refund_action, "result:" + refund_action),
        ).rowcount == 1

    missing_failed, _ = _create_remedy_task(
        conn, tenant_a, case_factory, work_factory, payment_chain_factory,
        operation="aftercare.credit_grant", task_status="FAILED", remedy_state="FAILED",
    )
    pending_notice, _ = _create_remedy_task(
        conn, tenant_a, case_factory, work_factory, payment_chain_factory,
        operation="aftercare.credit_grant", task_status="DONE", remedy_state="SUCCEEDED",
    )
    failed_notice, _ = _create_remedy_task(
        conn, tenant_a, case_factory, work_factory, payment_chain_factory,
        operation="aftercare.cancel", task_status="DONE", remedy_state="SUCCEEDED",
    )
    in_flight_aftercare, _ = _create_remedy_task(
        conn, tenant_a, case_factory, work_factory, payment_chain_factory,
        operation="aftercare.credit_grant", task_status="WAITING", remedy_state="PENDING",
    )
    in_flight_other = _task(conn, tenant_a, work_factory(tenant_a, case_factory(tenant_a)), status="EXECUTING")

    with repo_db.tenant_transaction(conn, tenant_a):
        conn.execute(
            """INSERT INTO remedy_notification
                   (tenant_id, id, remedy_action_id, business_key, state, evidence)
               VALUES (%s, %s, %s, %s, 'PENDING', '{}'::jsonb)""",
            (tenant_a, str(uuid.uuid4()), pending_notice, "result:" + pending_notice),
        )
        conn.execute(
            """INSERT INTO remedy_notification
                   (tenant_id, id, remedy_action_id, business_key, state, evidence)
               VALUES (%s, %s, %s, %s, 'FAILED', '{"error":"delivery_failed"}'::jsonb)""",
            (tenant_a, str(uuid.uuid4()), failed_notice, "result:" + failed_notice),
        )

        rows = ops_repository.recovery_backlog(conn, tenant_id=tenant_a)
        assert all(set(item) == _BACKLOG_COLUMNS and "evidence" not in item and "business_key" not in item for item in rows)
        by_task = {item["task_id"]: (item["status"], item["refund"], item["notification"]) for item in rows}
        assert by_task == {
            refund_action: ("DONE", "SUCCEEDED", "UNKNOWN"),
            missing_failed: ("FAILED", None, "UNKNOWN"),
            pending_notice: ("DONE", None, "PENDING"),
            failed_notice: ("DONE", None, "FAILED"),
            in_flight_aftercare: ("WAITING", None, None),
            in_flight_other: ("EXECUTING", None, None),
        }
        found = measure_unresolved(conn, tenant_id=tenant_a)
        assert found == UnresolvedOperations(pending=2, unknown=2, in_flight=2)
        assessment = _assess_rollback(tenant_a, found)
        assert assessment.action == "BLOCKED" and assessment.blockers == ("PENDING", "UNKNOWN", "IN_FLIGHT")

        # Repair row #1: unknown drops 2 -> 1, row #2 remains UNKNOWN.
        assert conn.execute(
            """UPDATE remedy_notification SET evidence='{"receipt":"verified"}'::jsonb
               WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
            (tenant_a, refund_action, "result:" + refund_action),
        ).rowcount == 1
        after_first = ops_repository.recovery_backlog(conn, tenant_id=tenant_a)
        assert refund_action not in {item["task_id"] for item in after_first}
        assert {item["task_id"]: item["notification"] for item in after_first}[missing_failed] == "UNKNOWN"
        found_first = measure_unresolved(conn, tenant_id=tenant_a)
        assert found_first == UnresolvedOperations(pending=2, unknown=1, in_flight=2)
        assert "UNKNOWN" in _assess_rollback(tenant_a, found_first).blockers

        # Repair row #2: unknown drops 1 -> 0, UNKNOWN blocker clears while PENDING/IN_FLIGHT remain.
        conn.execute(
            """INSERT INTO remedy_notification
                   (tenant_id, id, remedy_action_id, business_key, state, evidence)
               VALUES (%s, %s, %s, %s, 'DELIVERED', '{"receipt":"verified"}'::jsonb)""",
            (tenant_a, str(uuid.uuid4()), missing_failed, "result:" + missing_failed),
        )
        after_second = ops_repository.recovery_backlog(conn, tenant_id=tenant_a)
        assert missing_failed not in {item["task_id"] for item in after_second}
        found_second = measure_unresolved(conn, tenant_id=tenant_a)
        assert found_second == UnresolvedOperations(pending=2, unknown=0, in_flight=2)
        assessment_second = _assess_rollback(tenant_a, found_second)
        assert assessment_second.action == "BLOCKED"
        assert "UNKNOWN" not in assessment_second.blockers
        assert assessment_second.blockers == ("PENDING", "IN_FLIGHT")

    assert balance(conn, tenant_a, args) == (0, 60)
    assert [method for method, _ in source.calls] == ["submit"]
