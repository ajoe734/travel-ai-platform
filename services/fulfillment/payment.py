"""付款由原金流收取。返回訊號只啟動原鍵查核，不接受前端交易結果。"""
from datetime import timedelta
from uuid import uuid4

from connectors.errors import CapabilityUnavailableError
from connectors.types import Pending, Succeeded
from db.repository import work_repository as works
from services.authorization.temporal import parse_timestamp
from services.voice.validation import payment_link_is_safe
from .errors import WorkPhaseMismatchError

REASON = "付款與供應尚未核對一致，查核原交易並處置差異"


def validate_terms(terms):
    if "payment" not in terms:
        return
    route = terms["payment"]
    fields = {"account_id", "environment", "route", "link_ref"}
    if (not isinstance(route, dict) or set(route) != fields
            or not all(isinstance(value, str) and value.strip() for value in route.values())
            or route["environment"] not in ("sandbox", "test", "production")
            or not payment_link_is_safe(route["link_ref"])):
        raise ValueError("invalid payment handoff")


def handoff(snapshot):
    route = snapshot["quote"]["terms"]["payment"]
    return dict(order_id=snapshot["order_id"], business_key="payment.capture:" + snapshot["order_id"],
                link_ref=route["link_ref"], route=route["route"],
                amount_minor=int(snapshot["total_amount_minor_units"]), currency=snapshot["currency"])


def check_account(provider, tenant, route):
    account = getattr(provider, "account", None)
    if (not account or (account.tenant_id, account.account_id, account.environment) !=
            (tenant, route["account_id"], route["environment"])):
        raise WorkPhaseMismatchError("payment account mismatch")


def observe(provider, tenant, snapshot):
    route = snapshot["quote"]["terms"]["payment"]
    check_account(provider, tenant, route)
    request = handoff(snapshot)
    try:
        result = provider.lookup(tenant, "payment.capture", request["business_key"])
    except (KeyError, TimeoutError, ConnectionError, CapabilityUnavailableError):
        return "UNKNOWN", None
    if isinstance(result, Pending):
        return "PENDING", result
    if (isinstance(result, Succeeded) and isinstance(result.data, dict)
            and type(result.data.get("amount_minor")) is int
            and all(result.data.get(field) == request[field]
                    for field in ("order_id", "amount_minor", "currency", "route"))):
        return "CAPTURED", result
    return "UNKNOWN", result


def track(conn, tenant, task, order, now, owner):
    scope = dict(tenant_id=tenant, task_id=task["id"])
    if order["payment_status"] != "CAPTURED" or order["supplier_booking_status"] != "CONFIRMED":
        works.create_escalation_if_absent(
            conn, **scope, escalation_id=str(uuid4()), work_id=task["work_id"], reason=REASON,
            owner=owner, due_at=(parse_timestamp(now) + timedelta(hours=1)).isoformat(),
        )
    else:
        opened = works.get_open_escalation_for_task(conn, **scope)
        if opened and opened["reason"] == REASON:
            works.resolve_escalation(conn, tenant_id=tenant, escalation_id=opened["id"],
                                     resolution_ref=order["payment_external_transaction_id"])
