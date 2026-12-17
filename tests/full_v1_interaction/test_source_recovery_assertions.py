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
