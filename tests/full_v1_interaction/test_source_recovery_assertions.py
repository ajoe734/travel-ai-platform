"""J-14、J-16 合成觀測，僅驗證斷言。"""

import pytest

from source_recovery_assertions import assert_j14, assert_j16


def event(kind, **fields):
    return dict(kind=kind, **fields)


def memory_start():
    return [
        event("source", shop="海行", source="條款", order="O1", terms="成交當日可約", version=1),
        event("save", shop="海行", source="條款", memory="M", plan="含接送", channel="官網",
              audience="新預約", start="2027-06-01", until="2027-07-01", advance_days=1, case_only=False),
        event("saved_view", shop="海行", source="條款", memory="M", plan="含接送", channel="官網",
              audience="新預約", start="2027-06-01", until="2027-07-01", advance_days=1,
              case_only=False, ota_updated=False),
        event("switch", shop="山海"),
        event("memory_view", shop="山海", memory=None),
    ]


def reconnect():
    return [
        event("interrupted", shop="海行", account="A", update="U", refund="R", notice="N",
              read_proof="r1", policy="P1"),
        event("outage_view", shop="海行", update="U", refund="R", notice="N",
              read=True, write=False, lookup=False, message=False),
        event("connected", shop="海行", account="A"),
        event("connected_view", shop="海行", update="U", refund="R", notice="N",
              connected=True, read=True, write=False, lookup=False, message=False, phone=False),
    ]


def test_switch_leaks_memory():
    events = memory_start()
    events[-1]["memory"] = "M"
    with pytest.raises(AssertionError, match=r"J-14 #5 memory_view\.memory"):
        assert_j14(events)


def test_reconnect_resends():
    events = reconnect()
    events.insert(3, event("send", shop="海行", key="U"))
    with pytest.raises(AssertionError, match="J-16 #4 預期 connected_view，收到 send"):
        assert_j16(events)


def memory():
    return memory_start() + [
        event("return", shop="海行"),
        event("preview", shop="海行", booked="2027-05-31", channel="官網", plan="含接送", applied=None),
        event("preview", shop="海行", booked="2027-06-01", channel="官網", plan="含接送", applied="M"),
        event("preview", shop="海行", booked="2027-06-01", channel="OTA", plan="含接送", applied=None),
        event("preview", shop="海行", booked="2027-06-01", channel="官網", plan="純住宿", applied=None),
        event("preview", shop="海行", booked="2027-07-01", channel="官網", plan="含接送", applied=None),
        event("queued", shop="海行", source="條款", memory="M", key="Q"),
        event("send", shop="海行", source="條款", memory="M", key="S"),
        event("revision", shop="海行", source="條款", version=2, requests_access=True),
        event("impact_view", shop="海行", source="條款", memory="M", queued="Q", sent="S",
              version=2, access_expanded=False, complaint_public=False),
        event("reassess", shop="海行", source="條款", memory="M", key="Q", version=2, result="CONFLICT"),
        event("lookup", shop="海行", key="S"),
        event("completed", shop="海行", key="S", proof="receipt"),
        event("order_view", shop="海行", order="O1", terms="成交當日可約", version=1),
        event("withdraw", shop="海行", source="條款", memory="M", day="2027-06-10"),
        event("withdrawal_view", shop="海行", source="條款", memory="M", new_use=False,
              retained_for="訂單履約", queued="Q", gap="接送預約期限", sent="S", proof="receipt"),
        event("decision", shop="海行", booked="2027-06-11", channel="官網", plan="含接送",
              applied=None, source=None),
        event("order_view", shop="海行", order="O1", terms="成交當日可約", version=1),
    ]


def test_memory():
    assert_j14(iter(memory()))


@pytest.mark.parametrize("step,field,value", [
    (2, "shop", "山海"), (2, "case_only", True), (2, "audience", "舊單"),
    (3, "ota_updated", True), (3, "until", "2027-08-01"),
    (7, "applied", "M"), (8, "applied", None), (9, "applied", "M"),
    (10, "applied", "M"), (11, "applied", "M"), (13, "key", "Q"),
    (14, "source", "附件"), (15, "complaint_public", True), (15, "access_expanded", True),
    (16, "key", "S"), (16, "version", 1), (17, "key", "Q"), (18, "proof", ""),
    (19, "terms", "提前一天"), (20, "shop", "山海"), (21, "new_use", True),
    (21, "proof", "別筆"), (22, "applied", "M"), (22, "source", "條款"), (23, "version", 2),
])
def test_memory_mutation(step, field, value):
    events = memory()
    events[step - 1][field] = value
    with pytest.raises(AssertionError, match=f"J-14 #{step} "):
        assert_j14(events)


def recovery():
    return reconnect() + [
        event("support", shop="海行", account="A", grant="G", audit="log", purpose="能力查核",
              expires_at=60, scope="read_only"),
        event("scope_check", shop="海行", account="A", grant="G", at=10, policy="P1",
              policy_valid=False, read_proof="r1", read_valid=True),
        event("reevaluate", shop="海行", account="A", policy="P2", valid=True),
        event("probe", shop="海行", account="A", capability="lookup", mode="read_only",
              grant="G", at=20, policy="P2", proof="l1"),
        event("test_approval", shop="海行", account="A", capability="write", policy="P2", approval="T"),
        event("probe", shop="海行", account="A", capability="write", mode="authorized_test",
              approval="T", policy="P2", proof="w1"),
        event("source_result", shop="海行", account="A", capability="message",
              mode="read_only", grant="G", at=30, policy="P2", status="VERIFIED"),
        event("capability_view", shop="海行", account="A", read="r1", lookup="l1",
              write="w1", message=True, message_source="VERIFIED", phone=False),
        event("grant_end", shop="海行", account="A", grant="G", reason="EXPIRED"),
        event("denied", shop="海行", account="A", grant="G", at=60, reason="EXPIRED"),
        event("lookup", shop="海行", account="A", key="U", policy="P2", attempt=1),
        event("verified", shop="海行", account="A", key="U", receipt="doc2"),
        event("lookup", shop="海行", account="A", key="R", policy="P2", attempt=1),
        event("unknown", shop="海行", account="A", key="R"),
        event("charge", shop="海行", account="A", key="R", entry="F", amount=10),
        event("restart", shop="海行"),
        event("work_view", shop="海行", update="U", refund="R", notice="N", receipt="doc2",
              refund_state="UNKNOWN", refund_owner="財務", notice_state="QUEUED",
              notice_owner="客服", gap=None, complete=False),
        event("lookup", shop="海行", account="A", key="R", policy="P2", attempt=2),
        event("refunded", shop="海行", account="A", key="R", proof="bank"),
        event("reversal", shop="海行", account="A", key="R", original="F", entry="F2",
              proof="bank", amount=-10),
        event("send", shop="海行", account="A", key="N", policy="P2", attempt=1),
        event("accepted", shop="海行", account="A", key="N"),
        event("work_view", shop="海行", update="U", refund="R", notice="N", receipt="doc2",
              refund_state="REFUNDED", refund_proof="bank", notice_state="AWAITING_DELIVERY",
              notice_owner="客服", gap=None, complete=False),
        event("fees_view", shop="海行", key="R", entry="F", reversal="F2", charges=1, retry_fee=0,
              turnover=1200, platform_income=0, notice_rate=None),
    ]


def partial():
    events = recovery()
    events[10].update(status="PARTIAL")
    events[11].update(message=False, message_source="PARTIAL")
    events[12].update(reason="REVOKED")
    events[13].update(reason="REVOKED", at=31)
    events[20].update(notice_state="BLOCKED", gap="PARTIAL")
    events[26].update(notice_state="BLOCKED", gap="PARTIAL")
    del events[24:26]
    return events


def failed_source():
    events = partial()
    events[10].update(status="ERROR")
    events[11].update(message_source="ERROR")
    events[20].update(gap="ERROR")
    events[24].update(gap="ERROR")
    return events


@pytest.mark.parametrize("sample", [recovery, partial, failed_source])
def test_recovery(sample):
    assert_j16(iter(sample()))


@pytest.mark.parametrize("step,field,value", [
    (1, "refund", "U"), (2, "read", False), (3, "account", "B"),
    (4, "write", True), (4, "lookup", True), (4, "message", True),
    (5, "scope", "admin"), (5, "audit", ""), (6, "read_valid", False),
    (6, "shop", "山海"), (7, "policy", "P1"), (8, "mode", "transaction"),
    (9, "capability", "message"), (10, "approval", "old"), (10, "proof", "l1"),
    (11, "status", "UNKNOWN"), (12, "phone", True), (12, "write", "r1"),
    (14, "at", 59), (14, "grant", "G2"), (15, "key", "R"), (16, "receipt", ""),
    (17, "policy", "P1"), (18, "key", "U"), (19, "amount", 20),
    (21, "refund_owner", ""), (21, "refund_state", "FAILED"), (21, "receipt", "stale"),
    (22, "key", "R2"), (22, "attempt", 1), (23, "account", "B"),
    (24, "entry", "F"), (24, "original", "other"), (24, "proof", "other"),
    (25, "key", "R"), (26, "shop", "山海"), (27, "notice_state", "DELIVERED"),
    (27, "notice_owner", ""), (27, "complete", True), (28, "charges", 2),
    (28, "retry_fee", 10), (28, "platform_income", 1200), (28, "notice_rate", 0),
])
def test_recovery_mutation(step, field, value):
    events = recovery()
    events[step - 1][field] = value
    with pytest.raises(AssertionError, match=f"J-16 #{step} "):
        assert_j16(events)


@pytest.mark.parametrize("step,field,value", [
    (12, "message", True), (12, "message_source", "VERIFIED"),
    (14, "reason", "EXPIRED"), (21, "gap", None), (25, "notice_owner", ""),
    (25, "notice_state", "QUEUED"),
])
def test_partial_mutation(step, field, value):
    events = partial()
    events[step - 1][field] = value
    with pytest.raises(AssertionError, match=f"J-16 #{step} "):
        assert_j16(events)


@pytest.mark.parametrize("sample,check", [
    (memory, assert_j14), (recovery, assert_j16), (partial, assert_j16),
    (failed_source, assert_j16),
])
def test_missing_or_out_of_order(sample, check):
    events = sample()
    for i in range(len(events)):
        with pytest.raises(AssertionError, match=f" #{i + 1} "):
            check(events[:i] + events[i + 1:])
        if i + 1 < len(events):
            swapped = events.copy()
            swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
            with pytest.raises(AssertionError, match=f" #{i + 1} "):
                check(swapped)


@pytest.mark.parametrize("sample,check,index,extra", [
    (memory, assert_j14, 15, event("send", shop="海行", key="Q")),
    (memory, assert_j14, 16, event("send", shop="海行", key="S")),
    (memory, assert_j14, 23, event("send", shop="海行", key="S2")),
    (recovery, assert_j16, 14, event("send", shop="海行", key="U")),
    (recovery, assert_j16, 21, event("refund", shop="海行", key="R2")),
    (recovery, assert_j16, 22, event("charge", shop="海行", account="A", key="R", entry="F3", amount=10)),
    (recovery, assert_j16, 25, event("send", shop="海行", account="A", key="N", policy="P2", attempt=2)),
    (recovery, assert_j16, 28, event("charge", shop="海行", key="R")),
    (partial, assert_j16, 24, event("send", shop="海行", key="N")),
])
def test_extra_call(sample, check, index, extra):
    events = sample()
    events.insert(index, extra)
    with pytest.raises(AssertionError, match=f" #{index + 1} "):
        check(events)
