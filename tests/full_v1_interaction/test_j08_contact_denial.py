"""J-08 拒絕新聯絡方式時，只能停在待確認；不得補送或重做交易。"""

from functools import partial

import pytest

from fulfillment_journey_assertions import assert_j08
from test_fulfillment_journey_assertions import check_trace, delivered, row, without_ticket


def denied_contact():
    """沿用獲准補送的相同原店、原單、原票與新收件人，只改授權結果。"""
    events = delivered()
    verify = next(i for i, event in enumerate(events) if event["kind"] == "verify_contact")
    pending = dict(events[verify], allowed=False)
    del pending["verification"]
    target = {key: pending[key] for key in ("order", "seller", "issuer", "operation", "ticket", "plan",
                                             "until", "issuance", "recipient", "contact", "channel")}
    return events[:verify] + [pending, row("ticket_view", **target, delivery="待確認",
                                            usage="待查", refund=None, complete=False)]


def test_contact_denial_stays_pending_with_original_ticket_and_requested_recipient():
    check_trace(partial(assert_j08, contact_authorized=False), "J-08", denied_contact())


@pytest.mark.parametrize("unknown", [True, False])
def test_not_issued_ticket_rejects_contact_authorization_choice(unknown):
    with pytest.raises(AssertionError, match=r"^J-08 #6 未出票情境不得指定聯絡方式授權"):
        assert_j08(without_ticket(unknown), contact_authorized=False)


def test_denial_cannot_enter_cancellation_at_input_boundary():
    with pytest.raises(AssertionError, match=r"^J-08 #0 未獲授權補送不可接續取消退款演練"):
        assert_j08(denied_contact(), contact_authorized=False, cancel=True)


def test_delivered_trace_rejects_denial_branch_selection():
    with pytest.raises(AssertionError, match=r"^J-08 #12 verify_contact"):
        assert_j08(delivered(), contact_authorized=False)


def test_delivered_trace_requires_authorization_choice():
    with pytest.raises(AssertionError, match=r"^J-08 #6 未指定聯絡方式授權情境"):
        assert_j08(delivered())


def test_scenario_must_explicitly_select_denial_branch():
    with pytest.raises(AssertionError, match=r"^J-08 #12 verify_contact"):
        assert_j08(denied_contact(), contact_authorized=True)


def test_scenario_must_be_a_boolean_input_not_an_observed_outcome():
    with pytest.raises(AssertionError, match=r"^J-08 #6 未指定聯絡方式授權情境"):
        assert_j08(denied_contact(), contact_authorized=None)


def test_same_named_alternate_contact_is_rejected():
    events = denied_contact()
    verify = next(i for i, event in enumerate(events) if event["kind"] == "verify_contact")
    events[verify]["contact"] = "contact-other"
    with pytest.raises(AssertionError, match=rf"^J-08 #{verify + 1} verify_contact\.contact"):
        assert_j08(events, contact_authorized=False)


def test_denial_rejects_success_verification_evidence():
    events = denied_contact()
    verify = next(i for i, event in enumerate(events) if event["kind"] == "verify_contact")
    events[verify]["verification"] = "V2"
    with pytest.raises(AssertionError, match=rf"^J-08 #{verify + 1} verify_contact 欄位不符"):
        assert_j08(events, contact_authorized=False)


@pytest.mark.parametrize("field,value", [
    ("delivery", "已送達"),
    ("complete", True),
    ("contact", "contact-other"),
    ("order", "別單"),
    ("ticket", "別票"),
])
def test_denial_rejects_pending_ticket_view_tampering(field, value):
    events = denied_contact()
    events[-1][field] = value
    with pytest.raises(AssertionError, match=rf"^J-08 #{len(events)} ticket_view"):
        assert_j08(events, contact_authorized=False)


@pytest.mark.parametrize("kind,fields", [
    ("redeliver", dict(key="N", attempt="D2", credential="QR", verification="V2")),
    ("change_contact", dict(recipient="林旅客", contact="contact-other")),
    ("issue", dict(key="I2")),
    ("charge", dict(key="P2")),
    ("delivery_result", dict(key="N", attempt="D2", credential="QR", verification="V2",
                              status="DELIVERED", receipt="D")),
])
def test_denial_rejects_every_additional_side_effect(kind, fields):
    events = denied_contact()
    verify = next(i for i, event in enumerate(events) if event["kind"] == "verify_contact")
    source = next(event for event in delivered() if event["kind"] == "redeliver")
    source_fields = {key: source[key] for key in ("order", "seller", "issuer", "ticket", "plan", "until",
                                                    "issuance", "recipient", "contact", "channel")}
    extra = row(kind, **(source_fields | fields))
    with pytest.raises(AssertionError, match=rf"^J-08 #{verify + 2} "):
        assert_j08(events[:verify + 1] + [extra] + events[verify + 1:], contact_authorized=False)


@pytest.mark.parametrize("kind", ["redeliver", "delivery_result", "ticket_view"])
def test_denial_rejects_late_success_after_pending_view(kind):
    events = denied_contact()
    late_success = next(event for event in delivered() if event["kind"] == kind)
    with pytest.raises(AssertionError, match=rf"^J-08 #{len(events) + 1} "):
        assert_j08(events + [late_success], contact_authorized=False)
