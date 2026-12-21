"""UCV-AT-002 離線回歸。透過正式 CLI 判讀合成收據。"""
import json

import pytest

from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-002"
CHANGES = {
    "proposal_id": "proposal-b", "proposal_revision": 2,
    "total_amount_minor_units": "248001", "total_currency": "USD",
    "total_currency_scale_ref": "twd-connector-v2", "expires_at": "2026-12-22T00:00:00.0000001Z",
    "source_id": "source-b", "source_revision": "rev-3", "source_hash": "e" * 64,
    "citation": "citation-b",
}


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def check(tmp_path, receipt, code=1):
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", code)
    assert report["structure_complete"] == (code == 0)
    assert len(report["structurally_valid"]) == 19 - code
    if code:
        assert set(report["gaps"]) == {KEY}
        return report["gaps"][KEY]
    assert report["gaps"] == {}


@pytest.mark.parametrize("missing", [("phone_quote",), ("line_query",), ("phone_quote", "line_query")])
def test_channels_alone_cannot_prove_quote(tmp_path, receipt, missing):
    for event in receipt["events"]:
        for role in missing:
            event.pop(role, None)
    assert set(check(tmp_path, receipt)) >= {"missing_" + role for role in missing}


def test_empty_events_identifies_both_missing_snapshots(tmp_path, receipt):
    receipt["events"] = []
    assert set(check(tmp_path, receipt)) == {"missing_events", "missing_phone_quote", "missing_line_query"}


@pytest.mark.parametrize("field", CHANGES)
@pytest.mark.parametrize("index,role", [(0, "line_query"), (1, "phone_quote")])
def test_each_snapshot_requires_every_field(tmp_path, receipt, index, role, field):
    del receipt["events"][index][role][field]
    assert f"{role}.missing_{field}" in check(tmp_path, receipt)


@pytest.mark.parametrize("field,value", CHANGES.items())
def test_one_difference_rejects_only_quote_case(tmp_path, receipt, field, value):
    receipt["events"][0]["line_query"][field] = value
    assert check(tmp_path, receipt) == [f"quote.{field}_mismatch"]


@pytest.mark.parametrize("field,value", [
    ("proposal_revision", True), ("proposal_revision", 0), ("proposal_id", []),
    ("total_amount_minor_units", 248000), ("total_amount_minor_units", "01"),
    ("total_currency", "twd"), ("total_currency_scale_ref", " "),
    ("expires_at", "2026-12-22T00:00:00"), ("expires_at", "2026-02-30T00:00:00Z"),
    ("source_hash", "xxx"), ("citation", {}), ("source_revision", None),
])
def test_matching_invalid_values_are_not_evidence(tmp_path, receipt, field, value):
    line, phone = receipt["events"]
    line["line_query"][field] = phone["phone_quote"][field] = value
    assert set(check(tmp_path, receipt)) == {f"{r}.invalid_{field}" for r in ("phone_quote", "line_query")}


@pytest.mark.parametrize("reverse", [True, False])
def test_equivalent_instants_and_unrelated_event(tmp_path, receipt, reverse):
    line, phone = receipt["events"]
    line["line_query"]["expires_at"] = "2026-12-22T08:00:00.000+08:00"
    extra = dict(phone, event_id="unrelated")
    del extra["phone_quote"]
    receipt["events"].insert(0, extra)
    if reverse:
        receipt["events"].reverse()
    check(tmp_path, receipt, 0)


@pytest.mark.parametrize("link", [None, "queried", "unrelated", "unknown", []])
def test_query_must_point_to_quoted_event(tmp_path, receipt, link):
    line, phone = receipt["events"]
    extra = dict(phone, event_id="unrelated")
    del extra["phone_quote"]
    receipt["events"].append(extra)
    if link is None:
        del line["line_query"]["quote_event_id"]
    else:
        line["line_query"]["quote_event_id"] = link
    assert "line_query.invalid_quote_event_id" in check(tmp_path, receipt)


@pytest.mark.parametrize("field", ["tenant_id", "thread_id", "case_id", "operation_ref"])
def test_query_must_share_operation_scope(tmp_path, receipt, field):
    receipt["events"][0][field] = "other"
    assert f"events[0].{field}_mismatch" in check(tmp_path, receipt)


def test_wrong_channels(tmp_path, receipt):
    line, phone = receipt["events"]
    line["phone_quote"] = phone.pop("phone_quote")
    phone["line_query"] = line.pop("line_query")
    assert {"missing_phone_quote", "missing_line_query"} <= set(check(tmp_path, receipt))


@pytest.mark.parametrize("index,role", [(0, "line_query"), (1, "phone_quote")])
def test_ambiguous_or_malformed_snapshots(tmp_path, receipt, index, role):
    event = receipt["events"][index]
    receipt["events"].append(dict(event, event_id="duplicate"))
    assert "duplicate_" + role in check(tmp_path, receipt)
    receipt["events"].pop()
    event[role]["transcript"] = "unlisted"
    assert role + ".unexpected_field" in check(tmp_path, receipt)
    event[role] = []
    assert "invalid_" + role in check(tmp_path, receipt)


@pytest.mark.parametrize("status", ["failed", "skipped"])
def test_valid_snapshots_do_not_override_test_outcome(tmp_path, receipt, status):
    path = tmp_path / "rows.json"
    rows = json.loads(path.read_text())
    next(row for row in rows if row["id"] == KEY)["status"] = status
    write(path, rows)
    receipt["log"] = f"{receipt['case']} {status.upper()} [100%]"
    assert status in check(tmp_path, receipt)
