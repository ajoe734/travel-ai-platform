"""UCV-AT-003 以完整十九列合成收據執行正式 CLI，不連線到供應商。"""
import json

import pytest

from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-003"


@pytest.fixture
def events(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())["events"]


def check(tmp_path, events, code=1):
    path = tmp_path / f"{KEY}.json"
    write(path, dict(json.loads(path.read_text()), events=events))
    report = run(tmp_path / "rows.json", code)
    assert report["structure_complete"] is (code == 0)
    assert len(report["structurally_valid"]) == 19 - code
    assert set(report["gaps"]) == ({KEY} if code else set())
    return report["gaps"].get(KEY, [])


def test_generic_channels_only(tmp_path, events):
    links = {k: events[0][k] for k in ("tenant_id", "thread_id", "case_id", "operation_ref")}
    generic = [
        dict(links, channel="line", channel_session_id="text", event_id="e1", owner_epoch=1),
        dict(links, channel="phone", channel_session_id="voice", event_id="e2",
             owner_epoch=2, media_source="pstn"),
    ]
    assert "missing_phone_quote" in check(tmp_path, generic)


def test_same_price_new_read_in_sequence_order(tmp_path, events):
    assert events[0]["proposal"]["total_amount_minor_units"] == events[3]["proposal"]["total_amount_minor_units"]
    check(tmp_path, events[::-1], 0)


@pytest.mark.parametrize("index", range(6))
def test_missing_or_duplicate_step(tmp_path, events, index):
    assert "missing_" + events[index]["event_type"] in check(tmp_path, events[:index] + events[index + 1:])
    duplicate = dict(events[index], event_id="dbf005ef-1326-415b-af44-154c707d3225")
    assert "duplicate_" + events[index]["event_type"] in check(tmp_path, events + [duplicate])


@pytest.mark.parametrize("index", range(6))
def test_each_field_required(tmp_path, events, index):
    row = events[index]
    for snapshot in [row, *(v for v in row.values() if isinstance(v, dict))]:
        for key in list(snapshot):
            value = snapshot.pop(key)
            check(tmp_path, events)
            snapshot[key] = value


@pytest.mark.parametrize("index,path,value", [
    (0, "channel", "webrtc"), (1, "channel", "web"), (2, "sequence", 1),
    (0, "proposal.proposal_revision", True), (0, "proposal.quote_revision", 2),
    (0, "confirmation.readback_hash", "0" * 64), (0, "confirmation.method", "TEXT_CONFIRMATION"),
    (0, "confirmation.target_revision", True), (0, "confirmation.response", "SILENT"),
    (1, "prior_demand_revision", 2), (1, "demand_revision", 5),
    (1, "invalidated.turn_status", "CONFIRMED"), (1, "invalidated.booking_confirmation", False),
    (1, "invalidated.proposal_revision", True), (1, "invalidated.negative_result_ref", "foreign"),
    (2, "purpose_of_read", "INVENTORY"), (2, "usage", "RETIRED"), (2, "source_revision", "other"),
    (2, "observed_at", "2026-12-25T00:00:00Z"), (2, "total_amount_minor_units", "248001"),
    (2, "api_log_ref", "foreign"), (3, "proposal", []), (3, "confirmation", None),
    (3, "proposal.request_hash", []), (3, "proposal.expires_at", "tomorrow"),
    (3, "proposal.total_currency", "USD"), (3, "confirmation.target_type", "ORDER"),
    (4, "status", "SUCCEEDED"), (4, "owner_epoch", 1), (4, "operation", "aftercare.refund"),
    (4, "work_revision", 2), (4, "quote_revision", True), (4, "proposal_revision", 2),
    (5, "status", "UNKNOWN"), (5, "booking_calls", 2), (5, "orders_created", 2),
    (5, "orders_created", True), (5, "booking_calls", 0), (5, "evidence_ref", "other"),
    (5, "worker_log_ref", "foreign"), (5, "business_key", "booking.create:other"),
    (5, "owner_revision", False), (5, "schema_version", "1.0"),
])
def test_wrong_value(tmp_path, events, index, path, value):
    row = events[index]
    if "." in path:
        parent, path = path.split(".")
        row = row[parent]
    row[path] = value
    check(tmp_path, events)


@pytest.mark.parametrize("index,field", [
    (0, "thread_id"), (1, "quote_event_id"), (1, "subject_id"), (2, "change_event_id"),
    (2, "service_date_ref"), (2, "source_id"), (3, "channel_session_id"), (3, "case_id"),
    (4, "tenant_id"), (4, "resource_id"), (4, "evidence_ref"), (4, "proposal_event_id"),
    (5, "operation_ref"), (5, "order_id"), (5, "task_id"), (5, "work_id"),
    (5, "proposal_id"), (5, "confirmation_ref"), (5, "decision_id"), (5, "quote_id"),
])
def test_foreign_link(tmp_path, events, index, field):
    events[index][field] = "dbf005ef-1326-415b-af44-154c707d3225"
    check(tmp_path, events)


@pytest.mark.parametrize("field", ["proposal_id", "request_hash", "quote_id", "decision_id",
                                   "target_hash", "evidence_ref", "service_date_ref", "demand_revision"])
def test_consistent_reuse_of_stale_evidence(tmp_path, events, field):
    phone, _, _, line, accepted, result = events
    if field in ("service_date_ref", "demand_revision"):
        for row in events[1:]:
            row[field] = phone[field]
    elif field in ("decision_id", "target_hash", "evidence_ref"):
        stale = phone["confirmation"][field]
        line["confirmation"][field] = stale
        if field == "evidence_ref":
            line["confirmation"]["confirmation_nonce_id"] = stale
            field = "confirmation_ref"
        accepted[field] = result[field] = stale
    else:
        stale = phone["proposal"][field]
        line["proposal"][field] = accepted[field] = result[field] = stale
        if field == "quote_id":
            line["confirmation"]["target_id"] = stale
            accepted["business_key"] = result["business_key"] = "booking.create:" + stale
    check(tmp_path, events)


def test_reused_price_read(tmp_path, events):
    events[0]["proposal"]["price_read_ref"] = events[2]["event_id"]
    assert "invalid_price_read" in check(tmp_path, events)


def test_reject_extra_private_fields(tmp_path, events):
    events[3]["confirmation"]["transcript"] = "synthetic"
    check(tmp_path, events)


def test_new_revision_of_same_proposal(tmp_path, events):
    phone, _, _, line, accepted, result = events
    for snapshot in (line["proposal"], accepted, result):
        snapshot.update(proposal_id=phone["proposal"]["proposal_id"], proposal_revision=2)
    check(tmp_path, events, 0)


def test_second_booking_under_another_key(tmp_path, events):
    another = dict(events[-1], event_id="dbf005ef-1326-415b-af44-154c707d3225", sequence=7,
                   business_key="booking.create:" + events[0]["proposal"]["quote_id"])
    assert "duplicate_result" in check(tmp_path, events + [another])
