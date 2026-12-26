"""旅行社組合。只使用本次 QuoteCatalog 的指定來源，不建立商品或推算匯率。"""
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import timedelta
from zoneinfo import ZoneInfo

from connectors.idempotency import request_hash
from services.authorization.temporal import parse_timestamp
from services.fulfillment.quote_availability import QuoteCatalog, Unavailable
from services.agency.itinerary_state import Line, Observation, Quote, Scope, aggregate_itinerary
from services.agency.hold_followup import next_wakeup, reconcile_work


@dataclass(frozen=True)
class Requirement:
    product_id: str
    seller: str
    fulfiller: str
    collector: str
    notifier: str
    owner: str
    due_at: str
    service_at: str
    timezone: str
    includes: str
    excludes: str
    cancellation: str
    connection_impact: str
    cancellation_impact: str
    depends_on: tuple[str, ...] = ()


def inquire(catalog: QuoteCatalog, tenant, requirement, party, now, deadline):
    """單項詢價與替代比較共用。查不到正式結果就保留 Unavailable 原因。"""
    info = asdict(requirement)
    deps = info.pop("depends_on")
    if not all(isinstance(v, str) and v.strip() for v in info.values()):
        raise ValueError("分項資訊不完整")
    parse_timestamp(requirement.due_at)
    local = parse_timestamp(requirement.service_at).astimezone(ZoneInfo(requirement.timezone))
    if local <= parse_timestamp(now):
        raise ValueError("服務時間已過")
    info["depends_on"] = sorted(set(deps))
    info["service_at"] = local.isoformat()
    offer = catalog.quote(tenant, requirement.product_id, party, now, min(
        (deadline, local.isoformat()), key=parse_timestamp))
    if offer["kind"] == "lodging" and offer["terms"]["check_in"] != local.date().isoformat():
        raise ValueError("入住日期與指定來源不符")
    return {"detail": info, "offer": offer}


def inquiry_board(catalog, tenant, requirements, party, now, deadline):
    """未成報價前也能逐段查價，缺價或無位不影響其他來源的回讀。"""
    board = {}
    for item, requirement in requirements.items():
        try:
            line = inquire(catalog, tenant, requirement, party, now, deadline)
        except Unavailable as exc:
            status = {"insufficient inventory": "SOLD_OUT", "unconfirmed item": "PENDING",
                      "expired quote": "EXPIRED"}.get(str(exc), "UNAVAILABLE")
            board[item] = dict(status=status, reason=str(exc), owner=requirement.owner,
                               due_at=requirement.due_at)
        else:
            board[item] = dict(status="QUOTED", line=line)
    return board


def alternatives(catalog, tenant, candidates, party, now, deadline, kind):
    """candidates 來自既有政策篩選後的供應方案。只讀，無自動替換。"""
    for requirement in candidates:
        try:
            option = inquire(catalog, tenant, requirement, party, now, deadline)
        except Unavailable:
            continue
        if option["offer"]["kind"] == kind:
            yield option


def _check_currency_scales(lines, previous):
    # 分項換幣後，同一幣別的加減項可能分屬兩版不同分項。
    scales = {}
    for version in (lines, previous["lines"] if previous else {}):
        for row in version.values():
            offer = row["offer"]
            currency, scale = offer["currency"], offer.get("currency_scale_ref")
            if (
                not isinstance(scale, str)
                or not scale.strip()
                or scales.setdefault(currency, scale) != scale
            ):
                raise ValueError("同幣別量尺不一致")


def compose(catalog, scope: Scope, case_id, requirements, party, now, deadline,
            *, demand_revision, policy_ref, reason, previous=None):
    if type(demand_revision) is not int:
        raise ValueError("需求版本必須是整數")
    if not requirements or not all(v.strip() for v in (case_id, policy_ref, reason)):
        raise ValueError("缺少案件、行程、變更原因或成交政策")
    binding = dict(asdict(scope), case_id=case_id)
    if previous and (previous["binding"] != binding or previous["lines"].keys() != requirements.keys()):
        raise ValueError("不同報價鏈")
    lines = {}
    board = inquiry_board(catalog, scope.tenant_id, requirements, party, now, deadline)
    for item, requirement in sorted(requirements.items()):
        if not item.strip() or set(requirement.depends_on) - (requirements.keys() - {item}):
            raise ValueError("無效銜接")
        if board[item]["status"] != "QUOTED":
            raise Unavailable(f"{item} {board[item]['status']}")
        row = board[item]["line"]
        if previous and previous["lines"][item]["offer"]["kind"] != row["offer"]["kind"]:
            raise ValueError("不可跨類別比較")
        lines[item] = row
    _check_currency_scales(lines, previous)
    totals = defaultdict(int)
    for row in lines.values():
        offer = row["offer"]
        totals[offer["currency"]] += int(offer["total_amount_minor_units"])
    expiry = min((r["offer"]["expires_at"] for r in lines.values()), key=parse_timestamp)
    return dict(binding=binding, demand_revision=demand_revision,
                revision=previous["revision"] + 1 if previous else 1,
                previous_hash=request_hash(previous) if previous else None,
                lines=lines, totals_minor=dict(totals), policy_ref=policy_ref,
                reason=reason, expires_at=expiry)


def _line_terms(row):
    # 只刷新相同版本的觀察時間不算單段改約，整份報價仍綁定完整來源。
    offer = row["offer"].copy()
    for field in ("price_source", "inventory_source"):
        offer[field] = {key: value for key, value in offer[field].items() if key != "observed_at"}
    return request_hash(dict(detail=row["detail"], offer=offer))


def quotation(package):
    binding = package["binding"]
    scope = Scope(binding["tenant_id"], binding["work_id"], binding["quote_id"])
    lines = frozenset(Line(item, row["offer"]["kind"], row["offer"]["currency"],
                           int(row["offer"]["total_amount_minor_units"]), _line_terms(row))
                      for item, row in package["lines"].items())
    return Quote(scope, package["revision"], request_hash(package), lines)


def impacts(package, item):
    """只有受事件波及的段，與整案原有待辦分開。"""
    affected = {item}
    while more := {k for k, line in package["lines"].items()
                   if affected.intersection(line["detail"]["depends_on"])} - affected:
        affected.update(more)
    return {k: package["lines"][k]["detail"] for k in sorted(affected)}


def detail(package, results, now, lead: timedelta, *, previous=None, consent_hash=None, existing=()):
    if package["previous_hash"] != (request_hash(previous) if previous else None):
        raise ValueError("缺少正確前版")
    _check_currency_scales(package["lines"], previous)
    current = quotation(package)
    instant = parse_timestamp(now)
    rows = []
    origins = {}
    for item, line in package["lines"].items():
        info, result = line["detail"], results[item]
        origins[item] = result["operation"]
        rows.append(Observation(
            current.scope, item, result["revision"], result["status"], info["owner"],
            parse_timestamp(info["due_at"]), info["connection_impact"], info["cancellation_impact"],
            frozenset(info["depends_on"]), parse_timestamp(result["hold_until"])
            if result.get("hold_until") else None, result.get("evidence_id"),
            result.get("contact_at_hold", bool(result.get("contact")))))
    expired_hold = any(row.status == "EXPIRED" or (row.hold_until and row.hold_until <= instant) for row in rows)
    valid = not expired_hold and consent_hash == current.content_hash and instant < parse_timestamp(package["expires_at"])
    state = aggregate_itinerary(rows, quote=current, now=instant, lead=lead,
                                previous=quotation(previous) if previous else None,
                                valid_consent=current if valid else None)
    create, stale = reconcile_work(state, existing, case_id=package["binding"]["case_id"],
                                   origins=origins, now=instant)
    return state, next_wakeup(state, now=instant), create, stale
