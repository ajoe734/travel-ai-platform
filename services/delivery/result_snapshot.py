"""通知寫入與重播共用的原交易結果契約。"""

from services.delivery.notification_state import _text


def result_snapshot(transaction_id: object, voucher_ref: object, required: object, route: object) -> dict:
    if type(required) is not bool or not isinstance(route, dict):
        raise ValueError("invalid delivery policy or route")
    fields = {"subject_id", "channel_id", "purpose", "kind"}
    if route.get("kind") == "REMINDER":
        fields.update(("slot", "revision"))
        _text(route.get("slot"))
        revision = route.get("revision")
        if type(revision) is not int or not 1 <= revision <= 2147483647:
            raise ValueError("invalid reminder revision")
    elif route.get("kind") != "NOTICE":
        raise ValueError("invalid route kind")
    if set(route) != fields or route.get("purpose") not in ("SERVICE", "MARKETING"):
        raise ValueError("invalid route")
    _text(route["subject_id"])
    _text(route["channel_id"])
    return dict(transaction_id=_text(transaction_id), voucher_ref=_text(voucher_ref),
                required=required, route=route.copy())


def snapshot_from(record: dict) -> dict:
    """只提取 RESULT 欄位，不把任務來源或事件識別混入原結果。"""
    return result_snapshot(record.get("transaction_id"), record.get("voucher_ref"),
                           record.get("required"), record.get("route"))


def original_result(events: list[dict]) -> dict:
    """正式串流只有首筆可為 RESULT，後續只能是 DISPATCH。"""
    if not events or events[0]["event_type"] != "RESULT" or any(
        event["event_type"] != "DISPATCH" for event in events[1:]
    ):
        raise ValueError("invalid notification history")
    return snapshot_from(events[0])
