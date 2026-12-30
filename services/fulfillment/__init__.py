"""ENG-05 第一條接單耐久流程: the booking/fulfillment durable workflow.

See services/fulfillment/service.py and specs/fulfillment/README.md.
"""
from datetime import datetime


def booking_conditions_met(conditions, verified_ids) -> bool:
    """訂位確認及其餘條件須同時成立並各有已驗證據，供應回應和後到的送達回執共用。"""
    return (any(c.get("condition_id") == "booking_confirmed" for c in conditions)
            and all(c.get("satisfied") is True and c.get("evidence_ref") in verified_ids for c in conditions))


def verified_supply_ids(evidence) -> set[str]:
    return {e["id"] for e in evidence
            if e["verified_at"] and e["evidence_type"] == "SUPPLIER_BOOKING_CONFIRMATION"}


def database_time(conn) -> datetime:
    """派送、送達與完成只採資料庫附時區的時間。"""
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    if not row or not isinstance(row[0], datetime) or row[0].utcoffset() is None:
        raise RuntimeError("database clock unavailable")
    return row[0]
