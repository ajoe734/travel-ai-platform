"""客訴跟催與明確結案的輸入邊界。"""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from db.repository import remedy_repository
from services.aftercare import complaint_lifecycle as lifecycle
from services.aftercare import service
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
    insert_results = iter([("notice",), None, None, None])

    def execute(sql, params=None):
        cursor = Mock()
        if "INSERT INTO remedy_notification" in sql:
            cursor.fetchone.return_value = next(insert_results)
        elif "SELECT remedy_action_id, state, evidence" in sql:
            cursor.fetchone.return_value = (action, "DELIVERED", {"receipt": "verified"})
        elif "SELECT remedy_action_id, state" in sql:
            cursor.fetchone.return_value = (action, "DELIVERED")
        else:
            pytest.fail(f"未預期的查詢: {sql}")
        return cursor

    conn.execute.side_effect = execute
    remedy_repository.record_remedy_notification(conn, **args, notification_id="notice",
        state="DELIVERED", evidence={"receipt": "verified"})
    remedy_repository.record_remedy_notification(conn, **args, notification_id="late-failed",
        state="FAILED", evidence=None)
    remedy_repository.record_remedy_notification(conn, **args, notification_id="late-pending",
        state="PENDING", evidence=None)
    remedy_repository.record_remedy_notification(conn, **args, notification_id="second-delivered",
        state="DELIVERED", evidence={"receipt": "second"})
    assert len(conn.execute.call_args_list) == 7
    assert not any("UPDATE remedy_notification" in query.args[0] for query in conn.execute.call_args_list)


@pytest.mark.parametrize("legacy_evidence", [None, {}, True, "receipt", ["receipt"]])
def test_legacy_delivered_without_valid_evidence_only_repairs_on_verified_delivery(legacy_evidence):
    conn = Mock()
    tenant_id, action = str(uuid4()), str(uuid4())
    key = "result:" + action
    current = [legacy_evidence]

    def execute(sql, params=None):
        cursor = Mock()
        if "current_setting" in sql:
            cursor.fetchone.return_value = (tenant_id, "read committed")
        elif "SELECT 1 FROM remedy_notification" in sql:
            cursor.fetchone.return_value = (1,)
        elif "INSERT INTO remedy_notification" in sql:
            cursor.fetchone.return_value = None
        elif "SELECT remedy_action_id, state, evidence" in sql:
            cursor.fetchone.return_value = (action, "DELIVERED", current[0])
        elif "SELECT remedy_action_id, state" in sql:
            cursor.fetchone.return_value = (action, "DELIVERED")
        elif "UPDATE remedy_notification" in sql:
            current[0] = json.loads(params[1])
            cursor.fetchone.return_value = None
        else:
            pytest.fail(f"未預期的查詢: {sql}")
        return cursor

    conn.execute.side_effect = execute
    for late_state in ("FAILED", "PENDING"):
        service.delivery_receipt(conn, action, dict(
            key=key, tenant_id=tenant_id, evidence="late", verified=True, state=late_state,
        ))
    assert not any("UPDATE remedy_notification" in query.args[0] for query in conn.execute.call_args_list)

    service.delivery_receipt(conn, action, dict(
        key=key, tenant_id=tenant_id, evidence="channel-repair", verified=True, state="DELIVERED",
    ))
    updates = [query for query in conn.execute.call_args_list if "UPDATE remedy_notification" in query.args[0]]
    assert len(updates) == 1
    assert updates[0].args[1][0] == "DELIVERED" and updates[0].args[1][-2:] == (tenant_id, key)
    stored = json.loads(updates[0].args[1][1])
    assert stored == dict(key=key, tenant_id=tenant_id, evidence="channel-repair", verified=True, state="DELIVERED")

    # 首次有效證據寫入後，後續送達或遲到非送達回執不得覆寫。
    for subsequent_state, proof in (
        ("DELIVERED", "channel-second"),
        ("FAILED", "late-after"),
        ("PENDING", "late-after"),
    ):
        service.delivery_receipt(conn, action, dict(
            key=key, tenant_id=tenant_id, evidence=proof, verified=True, state=subsequent_state,
        ))
    assert [query for query in conn.execute.call_args_list if "UPDATE remedy_notification" in query.args[0]] == updates
    assert current[0] == stored


@pytest.mark.parametrize("verified, evidence", [(False, "channel"), (True, "")])
def test_delivery_receipt_rejects_unverified_or_empty_evidence(verified, evidence):
    conn = Mock()
    tenant_id, action = str(uuid4()), str(uuid4())
    conn.execute.return_value.fetchone.return_value = (tenant_id, "read committed")
    with pytest.raises(ValueError, match="通知回執不符"):
        service.delivery_receipt(conn, action, dict(
            key="result:" + action, tenant_id=tenant_id, evidence=evidence,
            verified=verified, state="DELIVERED",
        ))
    assert not any("remedy_notification" in query.args[0] for query in conn.execute.call_args_list)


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

    def execute(sql, params=None):
        cursor = Mock()
        if "current_setting" in sql:
            cursor.fetchone.return_value = (str(uuid4()), "read committed")
        elif "n.evidence" in sql:
            cursor.fetchone.return_value = ("SUCCEEDED", None, notice, "SUCCEEDED", plan, True, evidence)
        else:
            cursor.fetchone.return_value = ("SUCCEEDED", None, notice, "SUCCEEDED", plan, True)
        return cursor

    conn.execute.side_effect = execute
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
