import json

import pytest

from services.delivery.notification_state import project_notification


SCOPE = dict(tenant_id="merchant", notification_id="voucher-1")
ISSUED = dict(event_type="RESULT", transaction_id="issued-42",
              voucher_ref="immutable://synthetic/ticket-42/v1", required=True)
FIRST = dict(event_type="DISPATCH", attempt_id="first")
RESEND = dict(event_type="DISPATCH", attempt_id="resend")


def receipt(status, receipt_id, attempt_id="first"):
    return dict(event_type=status, receipt_id=receipt_id, attempt_id=attempt_id)


FAILED = receipt("FAILED", "failure")
DELIVERED = receipt("DELIVERED", "proof", "resend")


def replay(*events):
    stream = [{**SCOPE, **event} for event in events]
    state = project_notification(stream, **SCOPE)
    assert project_notification(json.loads(json.dumps(stream)), **SCOPE) == state
    return state


def test_resend_issued_voucher_and_late_failure():
    events = [ISSUED, FIRST, FAILED]
    failed = replay(*events)
    assert failed.next_action == "RESEND_NOTIFICATION"
    assert not failed.requirement_met
    events.extend([RESEND, DELIVERED])
    delivered = replay(*events)
    assert delivered == replay(*events, DELIVERED, FAILED)
    final = replay(*events, receipt("FAILED", "late"), receipt("FAILED", "late2", "resend"))
    assert final.status == "DELIVERED" and final.requirement_met
    assert final.next_action == "NONE"
    assert final.transaction_id == failed.transaction_id == "issued-42"
    assert final.voucher_ref == failed.voucher_ref == ISSUED["voucher_ref"]
    assert final.attempts == {"first": "FAILED", "resend": "DELIVERED"}
    assert final.receipts["proof"] == ("resend", "DELIVERED")
