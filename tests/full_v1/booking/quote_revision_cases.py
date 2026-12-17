"""FV1-BOOKING 接回資料，基線 06d487cb，SA FR-05/06、V1-AT-008/009/013。

在 tests/db/full_v1_booking/ 用正式來源建立 ORIGINAL 並接受，保存原 task、
business_key、request_hash。若 sent_unknown，先送一次並模擬回應遺失。
之後於 now 套用 current（日期用同產品不同日的 session_id），只喚醒原意圖。
用實際 connector 呼叫依序核對 expected_calls，包含改口前的送出。另查核
AuthorizationUse、舊意圖撤回及來源判定。不得把預期結果當作服務輸入。
"""
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Quote:
    session_id: str = "tour-2027-01-10"
    party_size: int = 2
    unit_price_minor_units: str = "100000"
    currency: str = "TWD"
    price_source: str = "DESIGNATED"
    availability: int | None = 8


ORIGINAL = Quote()
ACCEPTED_AT = "2026-12-01T00:05:00Z"
SENT_AT = "2026-12-01T00:06:00Z"
CHECK_AT = "2026-12-01T00:10:00Z"
EXPIRES_AT = "2026-12-01T01:00:00Z"
NEXT_DAY = replace(ORIGINAL, session_id="tour-2027-01-11")
REPRICED = replace(NEXT_DAY, unit_price_minor_units="110000")


@dataclass(frozen=True)
class Case:
    name: str
    current: Quote
    now: str = CHECK_AT
    sent_unknown: bool = False
    # 僅描述原接受能否再用於首次送出。新報價必須另取接受。
    can_dispatch: bool = False
    expected_calls: tuple[str, ...] = ()
    withdraw_unsent: bool = False
    # None 表示本案不檢查來源可售性。
    sale_confirmed: bool | None = None


CASES = (
    Case("unchanged", ORIGINAL, can_dispatch=True, expected_calls=("create_booking",),
         sale_confirmed=True),
    Case("date", NEXT_DAY, withdraw_unsent=True),
    Case("party", replace(ORIGINAL, party_size=3), withdraw_unsent=True),
    Case("amount", replace(ORIGINAL, unit_price_minor_units="100001"), withdraw_unsent=True),
    Case("before_expiry", ORIGINAL, "2026-12-01T00:59:59.999999Z",
         can_dispatch=True, expected_calls=("create_booking",)),
    Case("at_expiry", ORIGINAL, "2026-12-01T09:00:00+08:00", withdraw_unsent=True),
    Case("after_expiry", ORIGINAL, "2026-12-01T01:00:00.000001Z", withdraw_unsent=True),
    Case("document_price", replace(ORIGINAL, price_source="DOCUMENT"), sale_confirmed=False),
    Case("unknown_inventory", replace(ORIGINAL, availability=None), sale_confirmed=False),
    Case("revised_unsent", REPRICED, withdraw_unsent=True),
    Case("revised_unknown", REPRICED, sent_unknown=True,
         expected_calls=("create_booking", "lookup_booking")),
)
