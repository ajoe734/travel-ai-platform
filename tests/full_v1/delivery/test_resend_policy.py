"""合成已讀取的 outbox 資料，驗證補送規則。SQL 與 RLS 另由 PostgreSQL 測試覆蓋。"""
from datetime import datetime, timezone

import pytest

from services.delivery.notification_state import project_notification
from services.delivery.resend_policy import _decide_resend

SOURCE = ("account", "MOCK", "provider")
BINDING = dict(subject_id="subject", channel_id="channel", connector_account_id="account",
               environment="MOCK", producer="provider", expires_at="2030-01-01T00:00:00+00:00")
ROUTE = dict(subject_id="subject", channel_id="channel", purpose="SERVICE", kind="NOTICE")
REMINDER = dict(ROUTE, kind="REMINDER", slot="pre-trip", revision=1)


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return (datetime(2026, 1, 1, tzinfo=timezone.utc),)


class Evidence:
    def __init__(self):
        self.streams = {
            "notification.consent": [("GRANTED", 1, dict(BINDING, purpose="SERVICE"))],
            "notification.channel": [("ACTIVE", 1, BINDING)],
            "notification.reminder": [],
        }

    def execute(self, query, params=None):
        if params is None:
            return Rows([])
        tenant, stream, _ = params
        assert tenant == "tenant"
        return Rows([(f"{stream}-{i}", i, "v1", kind, rev, body)
                     for i, (kind, rev, body) in enumerate(self.streams[stream], 1)])


def decide(db, route=ROUTE, status="FAILED", unresolved=False):
    scope = dict(tenant_id="tenant", notification_id="n")
    result = dict(scope, event_type="RESULT", transaction_id="tx", voucher_ref="v1",
                  required=True, route=route)
    events = [result, dict(scope, event_type="DISPATCH", attempt_id="a"),
              dict(scope, event_type=status, attempt_id="a", receipt_id="r")]
    state = project_notification(events, **scope)
    assert state.requirement_met == (status == "DELIVERED")
    assert state.next_action != "RESEND_NOTIFICATION"
    return _decide_resend(db, state, [result], {"a": SOURCE}, unresolved)


@pytest.mark.parametrize("status,action", [("UNKNOWN", "RECONCILE"), ("ACCEPTED", "WAIT"),
                                          ("DELIVERED", "NONE")])
def test_no_retry(status, action):
    result = decide(Evidence(), status=status)
    assert result.action == action and result.target is None


def test_failed_only_original_and_separate_consent():
    db = Evidence()
    result = decide(db)
    assert result.action == "RESEND_NOTIFICATION"
    assert (result.target.transaction_id, result.target.voucher_ref) == ("tx", "v1")
    assert result.target.failed_attempt_id == "a"
    assert decide(db, unresolved=True).action == "RECONCILE"
    assert decide(db, None).target is None
    marketing = dict(ROUTE, purpose="MARKETING")
    assert decide(db, marketing).target is None
    db.streams["notification.consent"] = [("GRANTED", 1, dict(BINDING, purpose="MARKETING"))]
    assert decide(db, marketing).target.purpose == "MARKETING"
    assert decide(db).target is None


@pytest.mark.parametrize("stream,kind", [("consent", "WITHDRAWN"), ("channel", "INVALID")])
def test_newer_denial_survives_late_grant(stream, kind):
    db = Evidence()
    rows = db.streams["notification." + stream]
    rows.extend([(kind, 2, rows[0][2]), rows[0]])
    decision = decide(db)
    assert decision.action == "REVIEW_ALTERNATIVE" and decision.target is None
    assert f"notification.{stream}-2" in decision.evidence
    rows.clear()
    assert decide(db).target is None


@pytest.mark.parametrize("change", [dict(tenant_id="other"), dict(subject_id="other"),
    dict(channel_id="other"), dict(environment="PRODUCTION"), dict(producer="other"),
    dict(connector_account_id="other"), dict(expires_at="2026-01-01T00:00:00+00:00"),
    dict(expires_at=None), dict(expires_at="bad")])
def test_invalid_channel(change):
    db = Evidence()
    db.streams["notification.channel"] = [("ACTIVE", 1, dict(BINDING, **change))]
    assert decide(db).target is None


def test_reminder_requires_current_identity_and_revision():
    db = Evidence()
    rows = db.streams["notification.reminder"]
    assert decide(db, REMINDER).target is None
    old = dict(transaction_id="tx", purpose="pre-trip", notification_id="n", due_at="2025-12-01")
    rows.extend([("SCHEDULED", 1, old)] * 2)
    assert decide(db, REMINDER).target == decide(db, REMINDER).target
    assert decide(db, REMINDER).target.notification_id == "n"
    assert decide(db, dict(REMINDER, revision=2)).target is None
    rows.extend([("RESCHEDULED", 2, dict(old, notification_id="new")), rows[0]])
    assert decide(db, REMINDER).target is None
    rows[:] = [("CANCELLED", 3, dict(transaction_id="tx", purpose="pre-trip")), rows[0]]
    assert decide(db, REMINDER).target is None
