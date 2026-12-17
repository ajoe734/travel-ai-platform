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
