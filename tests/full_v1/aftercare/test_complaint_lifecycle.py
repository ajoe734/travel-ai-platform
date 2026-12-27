"""客訴跟催與明確結案的輸入邊界。"""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from db.repository import remedy_repository
from services.aftercare import complaint_lifecycle as lifecycle
from services.aftercare.service import Aftercare

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone(timedelta(hours=8)))


@pytest.mark.parametrize("items", [[], [""], ["匯差", " 匯差 "], "匯差", [None]])
def test_follow_up_requires_distinct_items(items):
    with pytest.raises(ValueError):
        lifecycle.follow_up(items, NOW)


def test_deadline_is_unambiguous():
    with pytest.raises(ValueError):
        lifecycle.follow_up(["對帳"], NOW.replace(tzinfo=None))
    assert lifecycle.follow_up(["對帳"], NOW)["due_at"] == "2026-12-17T04:00:00+00:00"


@pytest.mark.parametrize("responded", [False, None, True])
def test_no_close_with_dispute_or_active_remedy(responded):
    for items, actions in [(["匯差爭議"], []), ([], ["pending"])]:
        with pytest.raises(ValueError):
            lifecycle.resolution("已收回執", items, responded, actions, NOW)


def test_silence_is_never_recorded_as_satisfaction():
    with pytest.raises(ValueError):
        lifecycle.resolution(" ", [], False, [], NOW)
    with pytest.raises(ValueError):
        lifecycle.resolution("確認", [], "false", [], NOW)
    assert lifecycle.resolution("人工覆核", [], False, [], NOW)["customer_responded"] is False
    assert "customer_responded" not in lifecycle.resolution("人工覆核", [], None, [], NOW)


@pytest.mark.parametrize("evidence", [None, {}])
def test_delivery_needs_evidence_before_persisting(evidence):
    conn = Mock()
    args = dict(tenant_id="store", notification_id="notice", remedy_action_id="remedy",
                business_key="result:remedy")
    with pytest.raises(ValueError, match="evidence"):
        remedy_repository.record_remedy_notification(conn, **args, state="DELIVERED", evidence=evidence)
    conn.execute.assert_not_called()
    remedy_repository.record_remedy_notification(conn, **args, state="PENDING", evidence=evidence)
    conn.execute.assert_called_once()


@pytest.mark.parametrize("evidence", [True, "receipt", ["receipt"], 123])
def test_delivery_rejects_non_object_evidence(evidence):
    conn = Mock()
    with pytest.raises(ValueError, match="evidence"):
        remedy_repository.record_remedy_notification(conn, tenant_id="store", notification_id="notice",
            remedy_action_id="remedy", business_key="result:remedy", state="DELIVERED", evidence=evidence)
    conn.execute.assert_not_called()


def test_confirmed_delivery_survives_a_late_failure():
    conn = Mock()
    action = str(uuid4())
    args = dict(tenant_id="store", remedy_action_id=action, business_key="result:" + action)
    conn.execute.return_value.fetchone.side_effect = [("notice",), None, (action, "DELIVERED")]
    remedy_repository.record_remedy_notification(conn, **args, notification_id="notice",
        state="DELIVERED", evidence={"receipt": "verified"})
    remedy_repository.record_remedy_notification(conn, **args, notification_id="late",
        state="FAILED", evidence=None)
    assert len(conn.execute.call_args_list) == 3
    assert not any("UPDATE remedy_notification" in query.args[0] for query in conn.execute.call_args_list)


@pytest.mark.parametrize("notice, evidence, projected", [
    ("PENDING", None, "PENDING"),
    ("FAILED", None, "FAILED"),
    (None, None, None),
    ("DELIVERED", None, None),
    ("DELIVERED", {}, None),
    ("DELIVERED", True, None),
    ("DELIVERED", "receipt", None),
    ("DELIVERED", ["receipt"], None),
    ("DELIVERED", {"receipt": "verified"}, "DELIVERED"),
])
def test_refund_progress_requires_delivery_evidence_even_after_reversal(notice, evidence, projected):
    conn, authority, provider = Mock(), Mock(), Mock()
    authority.permits.return_value = True
    plan = dict(operation="REFUND", source=dict(owner="support"))
    conn.execute.return_value.fetchone.side_effect = [
        (str(uuid4()), "read committed"), ("SUCCEEDED", None, notice, "SUCCEEDED", plan, True, evidence),
    ]
    result = Aftercare(authority, provider).progress(conn, actor="customer", action=str(uuid4()))
    assert result["refund"] == "SUCCEEDED" and result["settlement_reversed"] is True
    assert result["delivery"] == projected and result["complete"] is (projected == "DELIVERED")
    assert "evidence" not in result and not provider.mock_calls


def test_resolution_blockers_count_one_remedy_once():
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (3, "RESOLVING", None, "VERIFIED")
    conn.execute.return_value.fetchall.side_effect = [
        [("action", "SUCCEEDED"), ("other", "SUCCEEDED")], [("action", "UNKNOWN")],
        [("action", "SUCCEEDED", "aftercare.refund", "PENDING", None),
         ("other", "SUCCEEDED", "aftercare.credit_grant", "DELIVERED", {})],
    ]
    assert remedy_repository.resolution_blockers(
        conn, tenant_id="store", complaint_id="claim", expected_revision=3,
    ) == ["action", "other"]


@pytest.mark.parametrize("state, operation, delivery, evidence, blocked", [
    ("SUCCEEDED", "aftercare.credit_grant", None, None, True),
    ("FAILED", "aftercare.refund", None, None, True),
    ("SUCCEEDED", "aftercare.refund", "DELIVERED", None, True),
    ("SUCCEEDED", "aftercare.refund", "DELIVERED", {}, True),
    ("SUCCEEDED", "aftercare.refund", "DELIVERED", True, True),
    ("SUCCEEDED", "aftercare.refund", "DELIVERED", "receipt", True),
    ("SUCCEEDED", "aftercare.refund", "DELIVERED", ["receipt"], True),
    ("SUCCEEDED", "aftercare.refund", "DELIVERED", {"receipt": "verified"}, False),
    ("SUCCEEDED", None, None, None, False),
    ("SUCCEEDED", "credit.grant", None, None, False),
    ("SUCCEEDED", None, "FAILED", {"receipt": "failed"}, True),
    ("SUCCEEDED", None, "DELIVERED", {}, True),
    ("CANCELLED", "aftercare.refund", None, None, False),
])
def test_resolution_checks_required_results_without_inventing_legacy_notices(state, operation, delivery, evidence, blocked):
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (3, "RESOLVING", None, "VERIFIED")
    conn.execute.return_value.fetchall.side_effect = [
        [("action", state)], [], [("action", state, operation, delivery, evidence)],
    ]
    result = remedy_repository.resolution_blockers(conn, tenant_id="store", complaint_id="claim", expected_revision=3)
    assert result == (["action"] if blocked else [])


@pytest.mark.parametrize("clock_row", [None, (NOW.replace(tzinfo=None),)])
def test_missing_database_time_does_not_resolve_complaint(clock_row):
    conn = Mock()
    conn.execute.return_value.fetchone.side_effect = [(3, "RESOLVING", None, "VERIFIED"), clock_row]
    conn.execute.return_value.fetchall.return_value = []
    with pytest.raises(RuntimeError, match="clock"):
        remedy_repository.resolve_complaint(conn, tenant_id="store", complaint_id="claim", expected_revision=3,
            resolution_reason="核對完成", unresolved_items=[], customer_responded=None)
    assert not any("UPDATE complaint" in query.args[0] for query in conn.execute.call_args_list)
