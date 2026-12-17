"""提案觀察期。只比較相鄰兩期的觀察值，不推論因果。"""
from datetime import date, datetime, time, timezone as dt_timezone
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from services.authorization.temporal import parse_timestamp
from .improvement_metrics import calculate_periods


def event_id(binding, kind):
    return str(uuid5(NAMESPACE_URL, "travel/improvement/v1/{tenant_id}/{proposal_id}/{revision}/".format(
        **binding) + kind))


def _boundaries(start: date, end: date, zone: ZoneInfo) -> tuple[date, date, date]:
    """以當地日曆回推前期，確認兩期都能用 UTC 時刻表示。"""
    if type(start) is not date or type(end) is not date or start >= end:
        raise ValueError("INVALID_OBSERVATION_WINDOW")
    try:
        days = (start - (end - start), start, end)
        lower, split, upper = (
            datetime.combine(day, time.min, zone).astimezone(dt_timezone.utc) for day in days
        )
    except OverflowError as exc:
        raise ValueError("INVALID_OBSERVATION_WINDOW") from exc
    if not lower < split < upper:
        raise ValueError("INVALID_OBSERVATION_WINDOW")
    return days


def window(start: date, end: date, timezone: str, minimum_sample: int, source_keys):
    _boundaries(start, end, ZoneInfo(timezone))
    keys = [tuple(key) for key in source_keys]
    if (type(minimum_sample) is not int or minimum_sample < 1
            or not keys or any(kind not in ("case", "order", "work")
                               or not isinstance(ref, str) or not ref.strip() for kind, ref in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("INVALID_OBSERVATION_WINDOW")
    return {"start": start.isoformat(), "end": end.isoformat(), "timezone": timezone,
            "minimum_sample": minimum_sample, "sources": [[k, r] for k, r in sorted(keys)]}


def phase(plan, now):
    instant = parse_timestamp(now)
    zone = ZoneInfo(plan["timezone"])
    for boundary, state in (("start", "SCHEDULED"), ("end", "OBSERVING")):
        if instant < datetime.combine(date.fromisoformat(plan[boundary]), time.min, zone):
            return state
    return "DUE"


def observations(plan, sources, now):
    """保留兩期各自的金額尺度與來源版本，整批核對成功後才交付寫入。"""
    if phase(plan, now) != "DUE":
        raise ValueError("OBSERVATION_NOT_DUE")
    snapshots = tuple(sources)
    tenant = plan["tenant_id"]
    if any((s.tenant_id, s.store_id, s.timezone) != (tenant, tenant, plan["timezone"])
           for s in snapshots):
        raise ValueError("OBSERVATION_SCOPE_MISMATCH")
    if sorted([s.kind, s.ref] for s in snapshots) != plan["sources"]:
        raise ValueError("OBSERVATION_SOURCES_MISMATCH")
    instant = parse_timestamp(now)
    if any(parse_timestamp(s.updated_at) > instant for s in snapshots):
        raise ValueError("FUTURE_SNAPSHOT")
    boundaries = _boundaries(date.fromisoformat(plan["start"]), date.fromisoformat(plan["end"]),
                             ZoneInfo(plan["timezone"]))
    baseline, observation = calculate_periods(
        snapshots, tenant_id=tenant, store_id=tenant, case_id=plan["case_id"],
        boundaries=boundaries, minimum_sample=plan["minimum_sample"])
    results = []
    for period, items in (("baseline", baseline), ("observation", observation)):
        for item in items:
            cutoff = parse_timestamp(item["period_end"])
            stale = [ref["ref"] for ref in item["evidence_refs"]
                     if ref["status"] == "ok" and parse_timestamp(ref["updated_at"]) < cutoff]
            if stale:
                item["coverage"].update(partial=True, complete=False, empty=False, stale_sources=stale)
            item["coverage"].update(proposal_id=plan["proposal_id"], proposal_revision=plan["revision"],
                                    work_id=plan["work_id"], period=period)
            results.append(item)
    return results
