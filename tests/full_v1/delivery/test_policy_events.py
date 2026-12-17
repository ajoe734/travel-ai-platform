"""合成持久資料與資料庫時鐘，經完整通知重播入口驗證期限。"""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from services.delivery.receipt_replay import RECEIPT_SCHEMA, replay_notification

TENANT, NOTICE, ATTEMPT, TASK, ACCOUNT = (str(uuid4()) for _ in range(5))
SOURCE = dict(connector_account_id=ACCOUNT, environment="MOCK", producer="notify")
ROUTE = dict(subject_id="guest", channel_id="contact", purpose="SERVICE", kind="NOTICE")
EXPIRY = datetime(2030, 1, 1, tzinfo=timezone.utc)


def replay(now, grants=(), channels=()):
    result = dict(transaction_id="booking", voucher_ref="voucher", required=True, route=ROUTE)
    dispatch = dict(SOURCE, task_id=TASK, attempt_id=ATTEMPT)
    receipt = dict(schema=RECEIPT_SCHEMA, notification_id=NOTICE, attempt_id=ATTEMPT,
                   receipt_kind="FAILED", authorized=True, consent="GRANTED")
    conn = Mock()
    conn.execute.side_effect = [
        Mock(fetchall=lambda: [(1, "RESULT", "v1", result), (2, "DISPATCH", "v1", dispatch)]),
        Mock(fetchone=lambda: (NOTICE,)),
        Mock(fetchall=lambda: [(ATTEMPT, NOTICE)]),
        Mock(fetchall=lambda: [("receipt", "RECEIVED", receipt, ACCOUNT, "MOCK", "notify")]),
        Mock(fetchall=lambda: grants), Mock(fetchall=lambda: channels),
        Mock(fetchone=lambda: (now,)),
    ]
    return replay_notification(conn, tenant_id=TENANT, notification_id=NOTICE)


def test_failed_without_policy():
    result = replay(EXPIRY)
    assert result.state.status == "FAILED"
    assert result.resend.target is None and result.resend.reason == "CONSENT_NOT_CURRENT"


@pytest.mark.parametrize("first", ["GRANTED", "ACTIVE"])
def test_exclusive_deadline(first):
    from psycopg.pq import TransactionStatus
    from services.delivery.policy_events import append_policy_event

    rows = []
    for kind in ("GRANTED", "ACTIVE"):
        conn = Mock()
        conn.info.transaction_status = TransactionStatus.INTRANS
        conn.execute.return_value.fetchone.side_effect = [(TENANT, "read committed"), None]
        conn.execute.return_value.fetchall.return_value = []
        expiry = EXPIRY if kind == first else EXPIRY + timedelta(days=1)
        identity = append_policy_event(
            conn, tenant_id=TENANT, subject_id="guest", channel_id="contact", **SOURCE,
            resource_revision=1, event_type=kind, purpose="SERVICE" if kind == "GRANTED" else None,
            expires_at=expiry.isoformat(),
        )
        # 使用正式 repository 送到 SQL 邊界的值。
        import json
        params = conn.execute.call_args.args[1]
        assert params[1] == identity
        rows.append([(identity, params[4], params[6], params[5], params[9], json.loads(params[10]))])
    assert replay(EXPIRY - timedelta(microseconds=1), *rows).resend.target.purpose == "SERVICE"
    denied = replay(EXPIRY, *rows).resend
    assert denied.target is None
    assert denied.reason == ("CONSENT_NOT_CURRENT" if first == "GRANTED" else "CHANNEL_NOT_CURRENT")
