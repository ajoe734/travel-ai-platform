"""以正式交易及合成通知驗證新增派送的政策邊界。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db
from services.delivery.notification_events import append_notification_dispatch
from services.delivery.reminder_events import append_reminder_event
from test_notification_events import attempt, result, rows
from test_policy_events import write
from test_receipt_replay import _receipt, _replay, setup
from test_reminder_events import ROUTE_V1, command
from test_resend_policy import ROUTE


@pytest.mark.parametrize("changes", [("INVALID", "WITHDRAWN"), ("INVALID",), ("WITHDRAWN",)])
def test_historical_binding(setup, changes):
    conn, tenant, work = setup
    note = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        first = result(conn, tenant, note)
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")
        for kind in changes:
            write(conn, tenant, kind, 2)
    with pytest.raises(ValueError, match="NOT_CURRENT"):
        with db.tenant_transaction(conn, tenant):
            append_notification_dispatch(conn, **attempt(conn, tenant, work, note))
    assert rows(conn, tenant, note) == [(1, "RESULT", first)]
    assert _replay(conn, tenant, note).state.status == "PENDING"
