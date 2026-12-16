"""FV1-INTEGRATE 的 J-09 檢查點。由入口測試分別擷取供應結果、畫面與外部寫入紀錄。

分項以同租戶、同案的 item ID 索引，狀態取自 #23 SupplyItem。
呼叫端負責共用契約驗證與權限查核。以下只比對觀察值。
"""

from collections.abc import Mapping, Sequence
from datetime import datetime


def assert_partial_confirmation(
    *, statuses: Mapping[str, str], displayed: Mapping[str, str],
    supply_label: str, completed: bool, impacts: Mapping[str, str],
) -> None:
    """V1-AT-020，三段已確認，第四段仍在等待或查核。"""
    assert len(statuses) == 4 and list(statuses.values()).count("CONFIRMED") == 3
    assert displayed == statuses, "畫面須逐段顯示實際供應狀態"
    for item, status in statuses.items():
        if status != "CONFIRMED":
            assert status in ("PENDING", "UNKNOWN")
            assert impacts.get(item, "").strip(), "未確認段須顯示連帶影響"
