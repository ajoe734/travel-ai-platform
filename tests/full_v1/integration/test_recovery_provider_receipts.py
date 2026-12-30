"""直接驗證復原演練的合成通道，無需資料庫或外部供應商。"""
from concurrent.futures import ProcessPoolExecutor
import multiprocessing

import pytest

from scripts.full_v1_recovery import (
    ProviderCallRecorder,
    SyntheticNotificationMock,
    SyntheticRefundCollectorMock,
    T_DISPATCH,
)


SETTLED = dict(amount_minor_units=300, currency="TWD", final_state="SETTLED",
               provider_refund_id="mock-refund-1", source_revision="refund-v1", now=T_DISPATCH)
PENDING = dict(amount_minor_units=200, currency="TWD", final_state="PENDING_REVIEW",
               provider_refund_id=None, source_revision=None, now=T_DISPATCH)
NOTICE = dict(order_id="order-a", channel="SMS", now=T_DISPATCH)


@pytest.mark.parametrize("domain", ["refund", "notification"])
def test_receipts_are_tenant_scoped_and_attempts_include_rejections(domain):
    recorder = ProviderCallRecorder()
    if domain == "refund":
        provider = SyntheticRefundCollectorMock(recorder)
        write, lookup = provider.submit_refund, provider.lookup_refund
        original, changed = SETTLED, PENDING
        capability = "refund.submit"
        duplicate = "重複送出退款至合成管道: shared"
    else:
        provider = SyntheticNotificationMock(recorder)
        write, lookup = provider.send, provider.lookup_delivery
        original, changed = NOTICE, dict(NOTICE, order_id="order-b")
        capability = "notification.send"
        duplicate = "重複送出通知至合成通道: shared"

    receipt = write("tenant-a", "shared", **original)
    expected = receipt.copy()
    receipt.clear()
    for payload in (original, changed):
        with pytest.raises(AssertionError) as rejected:
            write("tenant-a", "shared", **payload)
        assert str(rejected.value) == duplicate
        assert provider.write_count == 1

    with pytest.raises(KeyError) as missing:
        lookup("tenant-b", "shared")
    assert missing.value.args == ("shared",)
    with pytest.raises(KeyError) as unknown:
        lookup("tenant-a", "missing")
    assert unknown.value.args == ("missing",)
    assert provider.write_count == 1
    other = write("tenant-b", "shared", **changed)
    assert other != expected
    readback = lookup("tenant-a", "shared")
    assert readback == expected
    readback.clear()

    recorder.phase = "restart_first_check"
    assert lookup("tenant-b", "shared") == other
    assert lookup("tenant-a", "shared") == expected
    assert provider.write_count == 2
    assert {c["domain"] for c in recorder.calls} == {domain}
    assert [
        (c["seq"], c["phase"], c["kind"], c["capability"], c["tenant_id"], c["business_key"])
        for c in recorder.calls
    ] == [
        (1, "pre_backup", "WRITE", capability, "tenant-a", "shared"),
        (2, "pre_backup", "WRITE", capability, "tenant-a", "shared"),
        (3, "pre_backup", "WRITE", capability, "tenant-a", "shared"),
        (4, "pre_backup", "READ", f"{domain}.lookup", "tenant-b", "shared"),
        (5, "pre_backup", "READ", f"{domain}.lookup", "tenant-a", "missing"),
        (6, "pre_backup", "WRITE", capability, "tenant-b", "shared"),
        (7, "pre_backup", "READ", f"{domain}.lookup", "tenant-a", "shared"),
        (8, "restart_first_check", "READ", f"{domain}.lookup", "tenant-b", "shared"),
        (9, "restart_first_check", "READ", f"{domain}.lookup", "tenant-a", "shared"),
    ]


def _seed_receipts():
    recorder = ProviderCallRecorder()
    refunds = SyntheticRefundCollectorMock(recorder)
    notifications = SyntheticNotificationMock(recorder)
    refunds.submit_refund("tenant-a", "shared", **SETTLED)
    refunds.submit_refund("tenant-a", "pending", **PENDING)
    notifications.send("tenant-a", "shared", **NOTICE)
    return recorder, refunds, notifications


def test_same_key_across_channels_survives_source_process_exit_without_resending():
    # 比照 run_rehearsal 將兩個通道及共同紀錄一起從來源程序帶回。
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        recorder, refunds, notifications = pool.submit(_seed_receipts).result(timeout=15)

    assert (refunds.write_count, notifications.write_count) == (2, 1)
    recorder.phase = "restart_first_check"
    assert refunds.lookup_refund("tenant-a", "shared") == {
        "status": "SETTLED", "amount_minor_units": 300, "currency": "TWD",
        "provider_refund_id": "mock-refund-1", "source_revision": "refund-v1", "observed_at": T_DISPATCH,
    }
    pending = refunds.lookup_refund("tenant-a", "pending")
    assert pending == {
        "status": "PENDING_REVIEW", "amount_minor_units": 200, "currency": "TWD",
        "provider_refund_id": None, "source_revision": None, "observed_at": T_DISPATCH,
    }
    assert notifications.lookup_delivery("tenant-a", "shared") == {
        "status": "DELIVERED", "order_id": "order-a", "channel": "SMS",
        "external_ref": "mock-notif-cb384368074b528f",
        "evidence_ref": "mock-sms:delivery:mock-notif-cb384368074b528f", "observed_at": T_DISPATCH,
    }
    for phase in ("replay_1", "replay_2"):
        recorder.phase = phase
        assert refunds.lookup_refund("tenant-a", "pending") == pending
    assert (refunds.write_count, notifications.write_count) == (2, 1)
    assert [(c["phase"], c["kind"], c["capability"], c["business_key"]) for c in recorder.calls] == [
        ("pre_backup", "WRITE", "refund.submit", "shared"),
        ("pre_backup", "WRITE", "refund.submit", "pending"),
        ("pre_backup", "WRITE", "notification.send", "shared"),
        ("restart_first_check", "READ", "refund.lookup", "shared"),
        ("restart_first_check", "READ", "refund.lookup", "pending"),
        ("restart_first_check", "READ", "notification.lookup", "shared"),
        ("replay_1", "READ", "refund.lookup", "pending"),
        ("replay_2", "READ", "refund.lookup", "pending"),
    ]
