"""同通知、同來源、相符請求雜湊的合成派送，經正式入口重播。"""
import hashlib
import json
from uuid import uuid4

import pytest

from db.repository import db, execution_repository as execution, outbox_inbox_repository as box
from test_policy_events import write
from test_receipt_replay import NOW, SOURCE, _counts, _notification, _receipt, _replay, setup
from test_resend_policy import ROUTE

REMINDER = dict(ROUTE, kind="REMINDER", slot="pre-trip", revision=1)


def _reject_after_reconnect(conn, url, tenant, note):
    before = _counts(conn, tenant)
    with db.connect(url) as fresh:
        fresh.read_only = True
        for _ in range(2):
            with pytest.raises(ValueError):
                replay = _replay(fresh, tenant, note)
                pytest.fail(f"{replay.state.status=} {replay.state.requirement_met=} {replay.resend=}")
            assert _counts(fresh, tenant) == before


@pytest.mark.parametrize("kind", ["DELIVERED", "FAILED"])
@pytest.mark.parametrize("change", [
    dict(voucher_ref="voucher-B@v1"), dict(transaction_id="booking-B"), dict(required=False),
    dict(route=dict(ROUTE, subject_id="other")), dict(route=dict(ROUTE, channel_id="other")),
    dict(route=dict(ROUTE, purpose="MARKETING")), dict(route=REMINDER),
], ids=["voucher", "transaction", "required", "subject", "channel", "purpose", "kind"])
def test_conflicting_result(setup, app_database_url, change, kind):
    conn, tenant, work = setup
    with db.tenant_transaction(conn, tenant):
        for policy in ("ACTIVE", "GRANTED"):
            write(conn, tenant, policy, **SOURCE)
    note, (attempt,) = _notification(conn, tenant, work, route=ROUTE,
                                    snapshot_source=dict(SOURCE, **change))
    _receipt(conn, tenant, note, attempt, kind)
    _reject_after_reconnect(conn, app_database_url, tenant, note)


@pytest.mark.parametrize("field", ["transaction_id", "voucher_ref", "required", "route", "all"])
def test_missing_result_fields_are_not_legacy(setup, app_database_url, field):
    conn, tenant, work = setup
    note, task, attempt = (str(uuid4()) for _ in range(3))
    result = dict(transaction_id="booking-1", voucher_ref="voucher-1@v1", required=True, route=ROUTE)
    snapshot = dict(SOURCE, notification_id=note)
    snapshot.update({k: v for k, v in result.items() if field != "all" and k != field})
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    with db.tenant_transaction(conn, tenant):
        execution.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=work, kind="ACTION",
            operation="notification.send", business_key=f"notification.send:{note}",
            request_hash=digest, request_snapshot=snapshot,
            postcondition_version="notification-v1", postcondition={},
        )
        execution.record_attempt(
            conn, tenant_id=tenant, attempt_id=attempt, task_id=task, attempt_no=1,
            attempt_kind="DISPATCH", fence_token=1, request_hash=digest, started_at=NOW,
        )
        dispatch = dict(SOURCE, task_id=task, attempt_id=attempt)
        for seq, (event, payload) in enumerate([("RESULT", result), ("DISPATCH", dispatch)], 1):
            box.append_outbox_event(
                conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="notification",
                aggregate_id=note, sequence=seq, event_type=event, schema_version="v1",
                payload=payload, occurred_at=NOW,
            )
    _receipt(conn, tenant, note, attempt, "DELIVERED")
    _reject_after_reconnect(conn, app_database_url, tenant, note)


@pytest.mark.parametrize("change", [
    dict(required=1), dict(transaction_id=[]), dict(voucher_ref=None), dict(route=[]),
    dict(route=dict(REMINDER, revision=True)), dict(route=dict(REMINDER, revision=1.0)),
    dict(route=dict(REMINDER, revision=2)), dict(route=dict(REMINDER, slot="other")),
    dict(route=dict(REMINDER, extra=True)),
])
def test_invalid_or_different_reminder_snapshot(setup, app_database_url, change):
    conn, tenant, work = setup
    note, (attempt,) = _notification(conn, tenant, work, route=REMINDER,
                                    snapshot_source=dict(SOURCE, **change))
    _receipt(conn, tenant, note, attempt, "DELIVERED")
    _reject_after_reconnect(conn, app_database_url, tenant, note)


@pytest.mark.parametrize("snapshot", [None, SOURCE], ids=["legacy", "complete"])
@pytest.mark.parametrize("route", [ROUTE, REMINDER], ids=["notice", "reminder"])
def test_matching_result(setup, app_database_url, snapshot, route):
    conn, tenant, work = setup
    note, (attempt,) = _notification(conn, tenant, work, route=route, snapshot_source=snapshot)
    for kind in ("DELIVERED", "UNKNOWN", "ACCEPTED"):
        _receipt(conn, tenant, note, attempt, kind)
    before = _counts(conn, tenant)
    expected = _replay(conn, tenant, note)
    assert expected.state.status == "DELIVERED" and expected.state.requirement_met
    assert expected.resend.target is None
    with db.connect(app_database_url) as fresh:
        fresh.read_only = True
        for _ in range(2):
            assert _replay(fresh, tenant, note) == expected
            assert _counts(fresh, tenant) == before


@pytest.mark.parametrize("revision", [True, 1.0])
def test_invalid_result_revision_cannot_equal_integer(setup, app_database_url, revision):
    conn, tenant, work = setup
    note, (attempt,) = _notification(conn, tenant, work, route=dict(REMINDER, revision=revision),
                                    snapshot_source=dict(SOURCE, route=REMINDER))
    _receipt(conn, tenant, note, attempt, "DELIVERED")
    _reject_after_reconnect(conn, app_database_url, tenant, note)


def test_matching_failure_keeps_original_target(setup, app_database_url):
    conn, tenant, work = setup
    with db.tenant_transaction(conn, tenant):
        for policy in ("ACTIVE", "GRANTED"):
            write(conn, tenant, policy)
    note, (attempt,) = _notification(conn, tenant, work, route=ROUTE, snapshot_source=SOURCE)
    _receipt(conn, tenant, note, attempt, "FAILED")
    before = _counts(conn, tenant)
    with db.connect(app_database_url) as fresh:
        fresh.read_only = True
        for _ in range(2):
            replay = _replay(fresh, tenant, note)
            assert replay.state.status == "FAILED" and not replay.state.requirement_met
            assert replay.resend.action == "RESEND_NOTIFICATION"
            target = replay.resend.target
            assert (target.transaction_id, target.voucher_ref, target.failed_attempt_id) == (
                "booking-1", "voucher-1@v1", attempt)
            assert _counts(fresh, tenant) == before
