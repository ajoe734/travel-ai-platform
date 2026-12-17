"""FV1-INTEGRATE 的 J-09 檢查點。由入口測試分別擷取供應結果、畫面與外部寫入紀錄。

分項以同租戶、同案的 item ID 索引，狀態取自 #23 SupplyItem。
呼叫端負責共用契約驗證與權限查核。以下只比對觀察值。
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime


def assert_partial_confirmation(
    *,
    statuses: Mapping[str, str],
    displayed: Mapping[str, str],
    supply_label: str,
    completed: bool,
    impacts: Mapping[str, str],
) -> None:
    """V1-AT-020，三段已確認，第四段仍在等待或查核。"""
    assert len(statuses) == 4 and list(statuses.values()).count("CONFIRMED") == 3
    assert displayed == statuses, "畫面須逐段顯示實際供應狀態"
    for item, status in statuses.items():
        if status != "CONFIRMED":
            assert status in ("PENDING", "UNKNOWN")
            assert impacts.get(item, "").strip(), "未確認段須顯示連帶影響"
    assert supply_label == "部分確認" and completed is False, "整案須明示部分確認，不能完成"


def assert_hold_deadline(
    *,
    hold_until: datetime,
    risk_action_at: datetime | None,
    observed_at: datetime,
    old_hold_used: bool,
    rechecked_at: datetime | None,
) -> None:
    """V1-AT-021，針對最早到期段，期限取自原 HELD 快照。"""
    assert risk_action_at is not None, "須提前處理保留風險"
    assert risk_action_at <= observed_at and risk_action_at < hold_until, "須提前跟催或重查"
    if observed_at >= hold_until:
        assert old_hold_used is False, "過期保留不得沿用或顯示可售"
        assert rechecked_at is not None and hold_until <= rechecked_at <= observed_at, "過期須重查"


# J-09 畫面與來源各自擷取（報價版次、四段 TWD 金額、合計）。
QuoteView = tuple[int, Mapping[str, int], int]


def assert_quote_change(
    *,
    original: QuoteView,
    revised: QuoteView,
    displayed_original: QuoteView,
    displayed_revised: QuoteView,
    displayed_delta: int,
    reason: str,
    impact: str,
    valid_consent: tuple[int, str] | None,
    revised_hash: str,
    executions: Sequence[tuple[int, str]],
) -> None:
    """V1-AT-022。執行紀錄只取此次改約。雜湊涵蓋整份報價與條件，取自可信快照。"""
    assert revised[0] > original[0], "改價須建立新版"
    assert len(original[1]) == 4 and original[1].keys() == revised[1].keys()
    assert displayed_original == original and displayed_revised == revised, "須顯示新舊版本與分項"
    for _, amounts, total in (original, revised):
        assert sum(amounts.values()) == total, "報價合計不符"
    assert displayed_delta == revised[2] - original[2] != 0, "改價差額不符"
    assert reason.strip() and impact.strip(), "缺少改價原因或承諾影響"
    for execution in executions:
        assert revised_hash.strip() and execution == valid_consent == (
            revised[0],
            revised_hash,
        ), "改約須有對應完整新版的有效同意"


# 每次有副作用的外部呼叫各一筆（分項、操作、business operation key），保留重複。
Writes = Sequence[tuple[str, str, str]]


def assert_no_resend(*, before: Writes, after: Writes) -> None:
    """比較同一案件的累積寫入紀錄。唯讀查核不計入寫入。"""
    assert before and Counter(after) == Counter(before), "不得重送、換鍵或遺失原操作"


def assert_unresolved(
    *,
    status: str,
    next_action: str,
    before: Writes,
    after: Writes,
) -> None:
    """檢查單段未決期間的觀察值，將入口動作投影為等待或查核。"""
    assert status in ("PENDING", "UNKNOWN")
    assert next_action == ("查核" if status == "UNKNOWN" else "等待"), "已知等待與未知查核須分開"
    assert_no_resend(before=before, after=after)


def assert_single_cancellation(
    *,
    original: Mapping[str, str],
    current: Mapping[str, str],
    cancelled: str,
    cancellation_impacts: Mapping[str, str],
    connection_impacts: Mapping[str, str],
    case_cancelled: bool,
    before: Writes,
    after: Writes,
) -> None:
    """V1-AT-023，收到單段取消結果後，尚未授權其他變更的觀察點。"""
    assert len(original) == 4 and cancelled in original and original[cancelled] != "CANCELLED"
    assert (
        current == {**original, cancelled: "CANCELLED"} and case_cancelled is False
    ), "單段取消不得自動取消整案或改動其他段"
    for item in original.keys() - {cancelled}:
        assert cancellation_impacts.get(item, "").strip(), f"{item} 缺少取消影響"
        assert connection_impacts.get(item, "").strip(), f"{item} 缺少銜接影響"
    assert_no_resend(before=before, after=after)
