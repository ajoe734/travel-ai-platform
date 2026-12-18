"""呼叫正式 RESULT 入口，驗證非法快照在觸碰資料庫前即遭拒絕。"""
from uuid import uuid4

import pytest

from services.delivery.notification_events import append_notification_result

ROUTE = dict(subject_id="guest", channel_id="contact", purpose="SERVICE", kind="NOTICE")


@pytest.mark.parametrize("change", [
    dict(notification_id="bad"), dict(transaction_id=" "), dict(voucher_ref=None),
    dict(required=1), dict(required="false"), dict(route=None),
    dict(route=dict(ROUTE, subject_id="")), dict(route=dict(ROUTE, channel_id=None)),
    dict(route=dict(ROUTE, purpose="OTHER")), dict(route=dict(ROUTE, kind="OTHER")),
    dict(route=dict(ROUTE, tenant_id=str(uuid4()))), dict(route=dict(ROUTE, producer="self")),
    dict(route=dict(ROUTE, revision=1)), dict(route=dict(ROUTE, kind="REMINDER")),
    dict(route=dict(ROUTE, kind="REMINDER", slot="arrival", revision=True)),
])
def test_reject_invalid_result(change):
    args = dict(tenant_id=str(uuid4()), notification_id=str(uuid4()), transaction_id="booking",
                voucher_ref="voucher@1", required=True, route=ROUTE)
    with pytest.raises(ValueError):
        append_notification_result(None, **dict(args, **change))
