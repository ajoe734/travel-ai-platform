import json

import pytest

from services.delivery.notification_state import current_reminder, project_notification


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
    assert failed.next_action == "CHECK_RESEND_POLICY"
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


@pytest.mark.parametrize(("outcomes", "action"), [
    ([], "RECONCILE"),
    ([receipt("UNKNOWN", "timeout")], "RECONCILE"),
    ([receipt("ACCEPTED", "queued"), receipt("UNKNOWN", "late")], "WAIT"),
])
def test_read_is_not_delivery_and_no_blind_retry(outcomes, action):
    events = [ISSUED, FIRST, *outcomes, dict(event_type="READ")]
    state = replay(*events)
    assert state.read and not state.requirement_met
    assert state.next_action == action
    with pytest.raises(ValueError, match="dispatch"):
        replay(*events, RESEND)
    assert replay(*events, receipt("DELIVERED", "verified")).requirement_met


def test_late_proof_for_first_attempt_outweighs_failed_resend():
    events = [ISSUED, FIRST, FAILED, RESEND, receipt("FAILED", "retry-failed", "resend")]
    proof = receipt("DELIVERED", "original-proof")
    state = replay(*events, proof)
    assert state == replay(*events[:-1], proof, events[-1], FIRST, ISSUED)
    assert state.status == "DELIVERED"
    with pytest.raises(ValueError, match="dispatch"):
        replay(*events, proof, dict(event_type="DISPATCH", attempt_id="third"))


@pytest.mark.parametrize("invalid", [
    dict(DELIVERED, tenant_id="other"),
    dict(RESEND, voucher_ref="replacement"),
    dict(DELIVERED, notification_id="other"),
    dict(DELIVERED, attempt_id="unrelated"),
    dict(DELIVERED, receipt_id="failure"),
    dict(DELIVERED, receipt_id=" "),
    dict(ISSUED, transaction_id="another"),
    dict(ISSUED, voucher_ref="replacement"),
    dict(ISSUED, required=False),
    dict(ISSUED, required=0),
])
def test_reject_unbound_or_conflicting_evidence(invalid):
    with pytest.raises(ValueError):
        replay(ISSUED, FIRST, FAILED, RESEND, invalid)


def test_optional_notification_does_not_block_or_imply_delivery():
    state = replay(dict(ISSUED, required=False))
    assert state.requirement_met and state.status == "PENDING"
    assert state.next_action == "CHECK_INITIAL_POLICY"


SLOT = dict(tenant_id="merchant", transaction_id="issued-42", purpose="pre-trip")
OLD = dict(SLOT, event_type="SCHEDULED", resource_revision=1,
           notification_id="old", due_at="2026-12-20T12:00:00+08:00")
NEW = dict(OLD, event_type="RESCHEDULED", resource_revision=2,
           notification_id="new", due_at="2026-12-23T12:00:00+08:00")
CANCEL = dict(SLOT, event_type="CANCELLED", resource_revision=3)


def test_replace_and_cancel_even_after_stale_replay():
    stream = [OLD, NEW, NEW, OLD]
    active = current_reminder(json.loads(json.dumps(stream)), **SLOT)
    assert active == current_reminder([NEW], **SLOT)
    assert active.notification_id == "new" and active.due_at == NEW["due_at"]
    cancelled = json.loads(json.dumps([*stream, CANCEL, NEW, CANCEL, OLD]))
    assert current_reminder(cancelled, **SLOT) is None


@pytest.mark.parametrize("invalid", [
    dict(CANCEL, tenant_id="other"), dict(CANCEL, transaction_id="other"),
    dict(CANCEL, purpose="other"), dict(CANCEL, resource_revision=True),
    dict(OLD, notification_id="duplicate"), dict(NEW, notification_id="old"),
])
def test_reject_ambiguous_or_foreign_reminder(invalid):
    with pytest.raises(ValueError):
        current_reminder([OLD, invalid], **SLOT)
