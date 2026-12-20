"""依已接受的容量單位選用原系統寫入器。查核不要求寫入能力仍然有效。"""
from copy import deepcopy
from datetime import date

from connectors.types import SideEffect
from .errors import WorkPhaseMismatchError


def atomic(quote):
    return quote["kind"] in ("ticket", "travel_service") or (
        quote["kind"] == "experience" and bool(quote["terms"].get("shared"))
    ) or (quote["kind"] == "lodging" and quote["terms"]["rooms"] > 1)


def check_writer(connector, quote, check_single):
    kind = quote["kind"]
    if kind == "experience":
        shared_writer = connector.describe_capability("booking.create").inventory_model == "TIMESLOT_SHARED"
        if shared_writer and not atomic(quote):
            raise WorkPhaseMismatchError("shared writer requires shared booking terms")
        if not shared_writer:
            check_single(quote)
    if kind == "transport":
        operation, lookup, model = "transport.reserve", "transport.reserve.lookup", "DEPARTURE_SEAT_OR_VEHICLE"
    else:
        operation, lookup = "booking.create", "booking.lookup"
        model = {"lodging": "ROOM_NIGHT", "experience": "TIMESLOT", "ticket": "TICKET_RESERVATION",
                 "travel_service": "SUPPLIER_CONFIRMATION"}[kind]
        if kind == "experience" and shared_writer:
            model = "TIMESLOT_SHARED"
        if kind == "lodging" and atomic(quote):
            model = "MULTI_ROOM_NIGHT"
    write = connector.ensure_capability(operation, SideEffect.WRITE)
    read = connector.ensure_capability(lookup, SideEffect.READ)
    if (write.inventory_model != model or read.inventory_model != model or not write.lookup
            or not write.idempotency or not write.idempotency.supported
            or (model in ("TIMESLOT_SHARED", "MULTI_ROOM_NIGHT", "TICKET_RESERVATION", "SUPPLIER_CONFIRMATION")
                and ("quote" not in write.writable_fields or not callable(getattr(connector, "reserve_quote", None))))):
        raise WorkPhaseMismatchError("no compatible booking writer and lookup")


def reserve(connector, tenant, key, snapshot, now):
    quote = snapshot["quote"]
    terms, resource = quote["terms"], snapshot["session_id"]
    if atomic(quote):
        # 不拆成多次寫入，不將核銷或發券當作預訂。
        return connector.reserve_quote(tenant, key, deepcopy(quote), now)
    if quote["kind"] == "lodging":
        return connector.create_booking(tenant, key, resource, date.fromisoformat(terms["check_in"]),
                                        date.fromisoformat(terms["check_out"]), now)
    if quote["kind"] == "transport":
        return connector.reserve(tenant, key, resource, terms["kind"], quote["units"], now)
    return connector.create_booking(tenant, key, resource, snapshot["party_size"], now)


def lookup(connector, tenant, task):
    if task["request_snapshot"]["quote"]["kind"] == "transport":
        return connector.lookup(tenant, "transport.reserve", task["business_key"])
    return connector.lookup_booking(tenant, task["business_key"])
