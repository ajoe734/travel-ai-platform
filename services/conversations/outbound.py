"""從當下可見的成交條件產生純文字。拒絕時不回傳草稿或內部資料。"""
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from services.conversations.handoff import AiOutput, HandoffState, decide_output
from services.conversations.identity_resolution import IdentityResolver, Subject


@dataclass(frozen=True)
class OrderTerms:
    """由服務端依指定來源轉接。total 沿用 Money，限制代碼須完整。"""
    tenant_id: str
    case_id: str
    traveler_id: str
    order_id: str
    service_date: date
    time_zone: str
    total: Mapping[str, str]
    meeting_point: str
    restrictions: tuple[str, ...]


_COMPLAINT = {
    "zh-TW": "謝謝您反映問題。沒有訂單號也可以先說明發生的情況，請勿提供付款密碼。",
    "en": "Thank you for letting us know. You can describe what happened without an order number. Please omit payment passwords.",
}
_POINTS = {
    "MAIN_ENTRANCE": {"zh-TW": "正門", "en": "Main entrance"},
    "LOBBY": {"zh-TW": "大廳", "en": "Lobby"},
}
_LIMITS = {
    "NON_REFUNDABLE": {"zh-TW": "不可退款", "en": "Non-refundable"},
    "AGE_18_PLUS": {"zh-TW": "須年滿 18 歲", "en": "Ages 18 and over"},
    "NO_MEALS": {"zh-TW": "不含餐食", "en": "Meals excluded"},
}

ScaleLookup = Callable[[str, str], int | None]


def _price(total: Mapping[str, str], scale_for: ScaleLookup) -> str | None:
    if not isinstance(total, Mapping) or set(total) != {"amount_minor_units", "currency", "currency_scale_ref"}:
        return None
    units = total["amount_minor_units"]
    currency = total["currency"]
    ref = total["currency_scale_ref"]
    if (type(units) is not str or not re.fullmatch(r"0|[1-9][0-9]*", units)
            or type(currency) is not str or not re.fullmatch("[A-Z]{3}", currency)
            or type(ref) is not str or not ref.strip() or len(ref) > 100):
        return None
    scale = scale_for(currency, ref)
    if type(scale) is not int or scale < 0:
        return None
    if scale:
        digits = units.zfill(scale + 1)
        units = digits[:-scale] + "." + digits[-scale:]
    return f"{currency} {units}"


def _render(terms: OrderTerms, locale: str, scale_for: ScaleLookup) -> str | None:
    zone = terms.time_zone
    # 主機的本地時間與預設規則也可能是可載入的 TZif 檔。
    if (type(terms.service_date) is not date or type(zone) is not str
            or not re.fullmatch(r"[A-Za-z0-9_+/-]+", zone)
            or zone.rsplit("/", 1)[-1].lower() in ("localtime", "posixrules")
            or type(terms.meeting_point) is not str or terms.meeting_point not in _POINTS
            or type(terms.restrictions) is not tuple or not terms.restrictions
            or any(type(code) is not str or code not in _LIMITS for code in terms.restrictions)):
        return None
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    price = _price(terms.total, scale_for)
    if price is None:
        return None
    when = f"{terms.service_date.isoformat()} ({zone})"
    point = _POINTS[terms.meeting_point][locale]
    limits = [_LIMITS[code][locale] for code in terms.restrictions]
    if locale == "zh-TW":
        return f"日期：{when}。訂單總額：{price}。集合點：{point}。限制：{'、'.join(limits)}。"
    return f"Date: {when}. Order total: {price}. Meeting point: {point}. Restrictions: {', '.join(limits)}."


@dataclass(frozen=True)
class ReplyAccess:
    resolver: IdentityResolver
    read_state: Callable[[str, str], HandoffState | None]

    def allows(self, output: AiOutput) -> bool:
        if not output.is_plain_reply:
            return False
        state = self.read_state(output.tenant_id, output.case_id)
        return state is not None and decide_output(state, output).allowed

    def confirm(self, subject: Subject, output: AiOutput, order: tuple[str, str] | None) -> bool:
        # 接手版本單調遞增。兩側皆符合原版，才可採用中間的身分快照。
        if not self.allows(output):
            return False
        if order is None:
            return True
        traveler_id, order_id = order
        view = self.resolver.confirmed_view(subject, output.case_id, lambda: self.allows(output))
        return view is not None and view.traveler_id == traveler_id and view.allows_order(order_id)


def prepare_reply(
    *, subject: Subject, output: AiOutput, access: ReplyAccess,
    locale: str, purpose: Literal["ORDER_TERMS", "COMPLAINT"],
    read_terms: Callable[[str, str, str, str], OrderTerms | None],
    scale_for: ScaleLookup, order_id: str | None = None, draft: str | None = None,
) -> str | None:
    """送出前重判。可比對不可信擬稿，僅回傳重新產生的文字，無送達副作用。"""
    if (not output.is_plain_reply
            or subject.tenant_id != output.tenant_id
            or type(locale) is not str or locale not in _COMPLAINT or not access.allows(output)):
        return None
    if purpose == "COMPLAINT" and order_id is None:
        order = None
        text = _COMPLAINT[locale]
    elif purpose == "ORDER_TERMS" and type(order_id) is str and order_id.strip():
        view = access.resolver.current_view(subject, output.case_id)
        if view is None or not view.allows_order(order_id):
            return None
        scope = (subject.tenant_id, output.case_id, view.traveler_id, order_id)
        terms = read_terms(*scope)
        if terms is None or (terms.tenant_id, terms.case_id, terms.traveler_id, terms.order_id) != scope:
            return None
        text = _render(terms, locale, scale_for)
        if text is None:
            return None
        order = (view.traveler_id, order_id)
    else:
        return None
    if draft is not None and (type(draft) is not str or draft != text):
        return None
    return text if access.confirm(subject, output, order) else None
