"""以正式 repository 寫入合成資料，經 RLS 重連判定補送。"""
from uuid import uuid4

import pytest

from db.repository import db, outbox_inbox_repository as box
from services.delivery.reminder_events import append_reminder_event
from services.delivery.resend_policy import _stream_id
from test_receipt_replay import NOW, SOURCE, _counts, _notification, _receipt, _replay, setup

ROUTE = dict(subject_id="guest", channel_id="contact", purpose="SERVICE", kind="NOTICE")
BINDING = dict(**SOURCE, subject_id="guest", channel_id="contact", expires_at="2099-01-01T00:00:00+00:00")


def append(conn, tenant, stream, key, kind, body, sequence=1, revision=1):
    identity = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        box.append_outbox_event(
            conn, tenant_id=tenant, event_id=identity, aggregate_type="notification." + stream,
            aggregate_id=_stream_id(*key), sequence=sequence, event_type=kind, schema_version="v1",
            payload=body, occurred_at=NOW, resource_revision=revision,
        )
    return identity


def grant(conn, tenant, purpose="SERVICE", kind="GRANTED", sequence=1):
    return append(conn, tenant, "consent", ("guest", "contact", purpose), kind,
                  dict(BINDING, purpose=purpose), sequence, sequence)


def test_reconnect_and_tenant_isolation(setup, tenant_b, app_database_url):
    conn, tenant, work = setup
    n, (attempt,) = _notification(conn, tenant, work, route=ROUTE)
    _receipt(conn, tenant, n, attempt, "FAILED", route=ROUTE, authorized=True)
    grant(conn, tenant_b)
    grant(conn, tenant, "MARKETING")
    append(conn, tenant, "channel", ("contact",), "ACTIVE", BINDING)
    first = _replay(conn, tenant, n)
    assert first.state.status == "FAILED" and not first.state.requirement_met
    assert first.resend.target is None and first.resend.reason == "CONSENT_NOT_CURRENT"
    with pytest.raises(ValueError, match="missing original result"):
        _replay(conn, tenant_b, n)
    grant(conn, tenant)
    before = _counts(conn, tenant)
    allowed = _replay(conn, tenant, n)
    target = allowed.resend.target
    assert (target.transaction_id, target.voucher_ref, target.failed_attempt_id) == (
        "booking-1", "voucher-1@v1", attempt)
    assert not allowed.state.requirement_met
    with db.connect(app_database_url) as fresh:
        assert _replay(fresh, tenant, n) == allowed
        assert _counts(fresh, tenant) == before
        withdrawal = grant(conn, tenant, kind="WITHDRAWN", sequence=2)
        denied = _replay(fresh, tenant, n)
        assert denied.resend.target is None and withdrawal in denied.resend.evidence
        assert denied.state == allowed.state
        _receipt(conn, tenant, n, attempt, "DELIVERED")
        final = _replay(fresh, tenant, n)
        assert final.state.requirement_met and final.resend.action == "NONE"


@pytest.mark.parametrize("change", ["INVALID", "CANCELLED", "RESCHEDULED"])
def test_obsolete_reminder(setup, change, app_database_url):
    conn, tenant, work = setup
    route = dict(ROUTE, kind="REMINDER", slot="pre-trip", revision=1)
    n, (attempt,) = _notification(conn, tenant, work, route=route)
    grant(conn, tenant)
    append(conn, tenant, "channel", ("contact",), "ACTIVE", BINDING)
    scope = dict(tenant_id=tenant, transaction_id="booking-1", purpose="pre-trip")
    old = dict(**scope, notification_id=n, due_at=NOW, resource_revision=1, event_type="SCHEDULED")
    with db.tenant_transaction(conn, tenant):
        first = append_reminder_event(conn, **old)
    assert _replay(conn, tenant, n).resend.action == "RECONCILE"
    _receipt(conn, tenant, n, attempt, "FAILED")
    assert _replay(conn, tenant, n).resend.target.notification_id == n
    if change == "INVALID":
        changed = append(conn, tenant, "channel", ("contact",), change, BINDING, 2, 2)
    else:
        target, due = n, None
        if change == "RESCHEDULED":
            target, _ = _notification(conn, tenant, work, route=dict(route, revision=2), attempts=0)
            due = "2026-01-02T00:00:00Z"
        with db.tenant_transaction(conn, tenant):
            changed = append_reminder_event(conn, **scope, event_type=change, resource_revision=2,
                                            notification_id=target, due_at=due)
    with db.connect(app_database_url) as fresh:
        with db.tenant_transaction(fresh, tenant):
            assert append_reminder_event(fresh, **old) == first
        result = _replay(fresh, tenant, n)
        assert changed in result.resend.evidence
        assert result.resend.target is None and result.resend.action == "REVIEW_ALTERNATIVE"
        assert not result.state.requirement_met and result == _replay(fresh, tenant, n)
