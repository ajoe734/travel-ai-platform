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
