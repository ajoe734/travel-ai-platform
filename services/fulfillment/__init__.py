"""ENG-05 第一條接單耐久流程: the booking/fulfillment durable workflow.

See services/fulfillment/service.py and specs/fulfillment/README.md.
"""


def booking_conditions_met(conditions) -> bool:
    """訂位確認及其餘條件須同時成立，供應回應和後到的送達回執共用。"""
    return (any(c.get("condition_id") == "booking_confirmed" for c in conditions)
            and all(c.get("satisfied") is True for c in conditions))
