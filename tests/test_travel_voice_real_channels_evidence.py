"""VOICE-E2E-TRAVEL-01 的渠道操作收據。所有申報均為本機合成，不代表真實渠道已實測。"""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from scripts import verify_travel_voice as voice
from voice_evidence_test import bundle, run, write

KEY = "real_channels"
SOURCES = ("line", "web", "email", "pms", "notification", "payment")
SCENARIOS = ("quote", "book", "reschedule", "cancel", "refund_lookup", "revoked", "rate_limited", "partial")
WRITES = ("book", "reschedule", "cancel", "refund")


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def token():
    return str(uuid4())


def find(receipt, scenario):
    rows = receipt["channel_operations"]["operations"]
    index = next(i for i, row in enumerate(rows) if row["scenario"] == scenario)
    return rows[index], f"operations[{index}]."


def add(receipt, scenario, **fields):
    """複製既有操作並換新識別碼，僅供建立另一筆合法操作。"""
    text = json.dumps(find(receipt, scenario)[0])
    row = json.loads(text)
    fresh = [row["receipt_ref"], row["authorization"]["authorization_ref"], *row["result"]["evidence_refs"],
             row["result"].get("external_reference")]
    if row["business_key"]:
        fresh.append(row["business_key"].split(":")[1])
    for old in filter(None, fresh):
        text = text.replace(old, token())
    row = json.loads(text)
    row.update(fields)
    rows = receipt["channel_operations"]["operations"]
    rows.append(row)
    return row, f"operations[{len(rows) - 1}]."


def move(row, receipt, source, **fields):
    row.update({"source": source, "source_ref": receipt["refs"].get(source), **fields})
    row["authorization"].update(source=source, account_id=row["account_id"], operation=row["operation"])


def check(tmp_path, receipt, code=0):
    write(tmp_path / f"{KEY}.json", receipt)
    return run(tmp_path / "rows.json", code)


def reject(tmp_path, receipt, *issues):
    result = check(tmp_path, receipt, 1)
    assert not result["structure_complete"]
    assert KEY not in result["structurally_valid"]
    assert set(result["gaps"]) == {KEY}
    assert set(issues) <= set(result["gaps"][KEY]), result["gaps"][KEY]


def accept(tmp_path, receipt):
    result = check(tmp_path, receipt)
    assert result["structure_complete"] and KEY in result["structurally_valid"]
    assert result["external_acceptance"] == "external_pending"


# 修正前只核對七個非空引用，這份收據會通過。
def test_refs_alone_are_insufficient(tmp_path, receipt):
    del receipt["channel_operations"]
    receipt["refs"] = {name: "arbitrary" for name in voice.REQUIRED_REFS[KEY]}
    reject(tmp_path, receipt, "missing_channel_operations")


@pytest.mark.parametrize("simulated", [True, False])
def test_complete_receipt_keeps_external_pending(tmp_path, simulated):
    result = run(bundle(tmp_path, simulated), int(simulated))
    assert result["structure_complete"] and KEY in result["structurally_valid"]
    assert result["external_acceptance"] == "external_pending"


@pytest.mark.parametrize("value", [[], "ref", {}, {"operations": []}, {"operations": {}, "ota": {}},
                                   {"operations": [], "ota": {}, "simulated": True}])
def test_malformed_report(tmp_path, receipt, value):
    receipt["channel_operations"] = value
    reject(tmp_path, receipt, "invalid_channel_operations")


def test_empty_operations_list_every_gap(tmp_path, receipt):
    receipt["channel_operations"]["operations"] = []
    reject(tmp_path, receipt, *("missing_source_" + s for s in SOURCES),
           *("missing_scenario_" + s for s in SCENARIOS))


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_missing_scenario(tmp_path, receipt, scenario):
    rows = receipt["channel_operations"]["operations"]
    rows.remove(find(receipt, scenario)[0])
    reject(tmp_path, receipt, "missing_scenario_" + scenario)


@pytest.mark.parametrize("source", SOURCES)
def test_missing_source(tmp_path, receipt, source):
    report = receipt["channel_operations"]
    report["operations"] = [row for row in report["operations"] if row["source"] != source]
    reject(tmp_path, receipt, "missing_source_" + source)


def test_supporting_records_do_not_replace_scenarios(tmp_path, receipt):
    notice, _ = find(receipt, "rate_limited")
    sent = deepcopy(find(receipt, "book")[0]["result"])
    sent.update(external_reference=token(), evidence_refs=[token()])
    notice.update(scenario="notify", dispatch_count=1, result=sent)
    result = check(tmp_path, receipt, 1)
    assert result["gaps"] == {KEY: ["missing_scenario_rate_limited"]}


def test_duplicate_operation(tmp_path, receipt):
    add(receipt, "book")
    reject(tmp_path, receipt, "duplicate_operation_web.book")


def test_same_scenario_from_another_source(tmp_path, receipt):
    row, _ = add(receipt, "book")
    move(row, receipt, "pms", account_id=token())
    accept(tmp_path, receipt)


@pytest.mark.parametrize("scenario,source", [
    ("quote", "payment"), ("refund_lookup", "pms"), ("book", "notification"), ("rate_limited", "payment"),
])
def test_unsupported_combination(tmp_path, receipt, scenario, source):
    row, prefix = find(receipt, scenario)
    move(row, receipt, source)
    reject(tmp_path, receipt, prefix + "unsupported_operation")


@pytest.mark.parametrize("scenario,operation", [
    ("book", "booking.create"), ("cancel", "aftercare.refund"), ("quote", "receipt.lookup"),
    ("revoked", "quote.lookup"), ("partial", ["book"]),
])
def test_operation_must_match_scenario(tmp_path, receipt, scenario, operation):
    row, prefix = find(receipt, scenario)
    row["operation"] = row["authorization"]["operation"] = operation
    reject(tmp_path, receipt, prefix + "unsupported_operation")


@pytest.mark.parametrize("field,value,issue", [
    ("source", "sms", "invalid_source"), ("source", ["line"], "invalid_source"),
    ("scenario", "success", "invalid_scenario"), ("scenario", None, "invalid_scenario"),
])
def test_unknown_source_or_scenario(tmp_path, receipt, field, value, issue):
    row, prefix = find(receipt, "book")
    row[field] = value
    reject(tmp_path, receipt, prefix + issue)


@pytest.mark.parametrize("field,value", [
    ("tenant_id", "tenant-b"), ("environment", "production"), ("run_id", "run-2"),
    ("candidate_sha", "c" * 40), ("data_source", "fixture"),
])
@pytest.mark.parametrize("scenario", ["quote", "refund_lookup", "partial"])
def test_operation_binding(tmp_path, receipt, scenario, field, value):
    row, prefix = find(receipt, scenario)
    row[field] = value
    reject(tmp_path, receipt, f"{prefix}{field}_mismatch")


def test_simulated_operations_in_provider_claim(tmp_path, receipt):
    folder = tmp_path / "simulation"
    folder.mkdir()
    bundle(folder, True)
    simulated = json.loads((folder / f"{KEY}.json").read_text())
    receipt.update({k: simulated[k] for k in ("refs", "channel_operations")})
    write(tmp_path / f"{KEY}.json", receipt)
    gaps = voice.verify("a" * 40, tmp_path / "rows.json")["gaps"]
    assert set(gaps) == {KEY}
    for index in range(len(receipt["channel_operations"]["operations"])):
        assert f"operations[{index}].data_source_mismatch" in gaps[KEY]


@pytest.mark.parametrize("field", sorted(voice.CHANNEL_FIELDS - {"source", "scenario"}))
def test_missing_operation_field(tmp_path, receipt, field):
    row, prefix = find(receipt, "book")
    del row[field]
    reject(tmp_path, receipt, f"{prefix}missing_{field}")


@pytest.mark.parametrize("target,issue", [
    (lambda row: row, "unexpected_field"), (lambda row: row["result"], "invalid_result"),
    (lambda row: row["authorization"], "invalid_authorization"),
])
def test_unknown_operation_field(tmp_path, receipt, target, issue):
    row, prefix = find(receipt, "book")
    target(row)["simulated"] = True
    reject(tmp_path, receipt, prefix + issue)


@pytest.mark.parametrize("value", [None, "book", []])
def test_invalid_operation_entry(tmp_path, receipt, value):
    receipt["channel_operations"]["operations"].append(value)
    reject(tmp_path, receipt, "operations[9].invalid_operation")


@pytest.mark.parametrize("field,value", [
    ("source", "line"), ("operation", "aftercare.cancel"), ("account_id", "other"), ("state", "EXPIRED"),
    ("state", "REVOKED"), ("evidence_ref", "other"), ("tenant_id", "tenant-b"),
    ("environment", "production"), ("authorization_ref", "opaque"),
])
def test_authorization_scope(tmp_path, receipt, field, value):
    row, prefix = find(receipt, "book")
    row["authorization"][field] = value
    reject(tmp_path, receipt, prefix + "invalid_authorization")


@pytest.mark.parametrize("lender", ["quote", "refund", "cancel", "revoked"])
def test_borrowed_authorization(tmp_path, receipt, lender):
    row, prefix = find(receipt, "book")
    borrowed = find(receipt, lender)[0]["authorization"]
    row["authorization"] = deepcopy(borrowed)
    reject(tmp_path, receipt, prefix + "invalid_authorization")


def test_borrowed_authorization_ref(tmp_path, receipt):
    row, prefix = find(receipt, "reschedule")
    row["authorization"]["authorization_ref"] = find(receipt, "book")[0]["authorization"]["authorization_ref"]
    reject(tmp_path, receipt, prefix + "reused_ref")


@pytest.mark.parametrize("field,value", [
    ("checked_at", "2026-12-22T02:00:01Z"), ("checked_at", "2026-12-22T01:00:00"), ("checked_at", None),
    ("revoked_at", "2026-12-22T01:58:00Z"),
])
def test_authorization_time(tmp_path, receipt, field, value):
    row, prefix = find(receipt, "book")
    row["authorization"][field] = value
    reject(tmp_path, receipt, prefix + "invalid_authorization_time")


@pytest.mark.parametrize("value", [None, "2026-12-22T01:59:01Z", "yesterday"])
def test_revocation_precedes_attempt(tmp_path, receipt, value):
    row, prefix = find(receipt, "revoked")
    row["authorization"]["revoked_at"] = value
    reject(tmp_path, receipt, prefix + "invalid_authorization_time")


def same_authorization(receipt):
    """讓撤權前的取消操作與撤權後的嘗試使用同一份授權。"""
    done, prefix = add(receipt, "cancel")
    revoked = find(receipt, "revoked")[0]
    done.update(scenario="cancel", account_id=revoked["account_id"])
    move(done, receipt, "web")
    done["authorization"].update(authorization_ref=revoked["authorization"]["authorization_ref"],
                                 checked_at="2026-12-22T01:56:00Z")
    return done, prefix


def test_operation_before_revocation(tmp_path, receipt):
    done, _ = same_authorization(receipt)
    done["result"]["observed_at"] = "2026-12-22T01:57:00Z"
    accept(tmp_path, receipt)


@pytest.mark.parametrize("observed", ["2026-12-22T01:58:00Z", "2026-12-22T02:00:00Z"])
def test_success_after_revocation(tmp_path, receipt, observed):
    done, prefix = same_authorization(receipt)
    done["result"]["observed_at"] = observed
    reject(tmp_path, receipt, prefix + "operation_after_revocation")


@pytest.mark.parametrize("scenario,field,value", [
    ("revoked", "code", "RATE_LIMITED"), ("revoked", "retryable", True),
    ("rate_limited", "code", "SOURCE_UNAVAILABLE"), ("rate_limited", "retryable", False),
    ("rate_limited", "retryable", 1),
])
def test_rejection_reason(tmp_path, receipt, scenario, field, value):
    row, prefix = find(receipt, scenario)
    row["result"][field] = value
    reject(tmp_path, receipt, prefix + "invalid_result")


@pytest.mark.parametrize("scenario", ["revoked", "rate_limited"])
def test_rejection_must_have_no_side_effect(tmp_path, receipt, scenario):
    row, prefix = find(receipt, scenario)
    row["result"].update(side_effect_disposition="REVERSED", compensation_ref=token())
    reject(tmp_path, receipt, prefix + "invalid_result")


@pytest.mark.parametrize("scenario", ["revoked", "rate_limited", "partial"])
def test_negative_scenario_claims_success(tmp_path, receipt, scenario):
    row, prefix = find(receipt, scenario)
    row["result"] = dict(status="SUCCEEDED", external_reference=token(), evidence_refs=[token()],
                         observed_at="2026-12-22T02:00:00Z")
    reject(tmp_path, receipt, prefix + "invalid_result")


@pytest.mark.parametrize("scenario,counts", [
    ("quote", (1, -1, False, 0.0, "0", None)), ("refund_lookup", (1, False, 0.0)),
    ("revoked", (1, False, 0.0, None)), ("rate_limited", (2, False, True, 1.0)),
    *((scenario, (0, 2, True, 1.0, "1", [1])) for scenario in (*WRITES, "partial")),
])
def test_dispatch_count(tmp_path, receipt, scenario, counts):
    row, prefix = find(receipt, scenario)
    for count in counts:
        row["dispatch_count"] = count
        reject(tmp_path, receipt, prefix + "invalid_dispatch_count")


def test_provider_rate_limit_after_one_attempt(tmp_path, receipt):
    find(receipt, "rate_limited")[0]["dispatch_count"] = 1
    accept(tmp_path, receipt)


@pytest.mark.parametrize("scenario", ["cancel", "revoked", "rate_limited", "partial"])
def test_repeated_business_key(tmp_path, receipt, scenario):
    row, prefix = find(receipt, scenario)
    row["business_key"] = find(receipt, "book")[0]["business_key"]
    reject(tmp_path, receipt, prefix + "duplicate_business_key")


@pytest.mark.parametrize("scenario,field,value,issue", [
    ("book", "business_key", None, "invalid_business_key"), ("book", "business_key", "王小明", "invalid_business_key"),
    ("book", "request_hash", "e" * 63, "invalid_request_hash"), ("book", "request_hash", None, "invalid_request_hash"),
    ("quote", "business_key", "quote:1", "invalid_business_key"), ("quote", "request_hash", "e" * 64, "invalid_business_key"),
    ("book", "source_ref", "other", "source_ref_mismatch"), ("book", "receipt_ref", "opaque", "invalid_operation_ref"),
    ("book", "account_id", 1, "invalid_operation_ref"),
])
def test_operation_identity(tmp_path, receipt, scenario, field, value, issue):
    row, prefix = find(receipt, scenario)
    row[field] = value
    reject(tmp_path, receipt, prefix + issue)


@pytest.mark.parametrize("group", ["completed", "incomplete"])
def test_partial_keeps_both_groups(tmp_path, receipt, group):
    row, prefix = find(receipt, "partial")
    for value in ([], None, [{}]):
        row["result"][group] = value
        reject(tmp_path, receipt, prefix + "invalid_result")
    del row["result"][group]
    reject(tmp_path, receipt, prefix + "invalid_result")


@pytest.mark.parametrize("source,target", [("completed", "incomplete"), ("incomplete", "completed")])
def test_partial_misclassified_item(tmp_path, receipt, source, target):
    row, prefix = find(receipt, "partial")
    item = deepcopy(row["result"][source][0])
    row["result"][target].append(item)
    reject(tmp_path, receipt, prefix + "invalid_result")


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "PARTIALLY_SUCCEEDED"])
def test_partial_status(tmp_path, receipt, status):
    row, prefix = find(receipt, "partial")
    row["result"]["status"] = status
    reject(tmp_path, receipt, prefix + "invalid_result")


@pytest.mark.parametrize("field,value", [
    ("status", "DONE"), ("status", ["SUCCEEDED"]), ("external_reference", None), ("external_reference", "PNR123"),
    ("evidence_refs", []), ("evidence_refs", "ref"), ("evidence_refs", [None]), ("observed_at", "2026-12-22"),
])
def test_result_contract(tmp_path, receipt, field, value):
    row, prefix = find(receipt, "book")
    row["result"][field] = value
    reject(tmp_path, receipt, prefix + "invalid_result")


@pytest.mark.parametrize("scenario", ["quote", "book", "reschedule", "cancel", "refund_lookup"])
def test_unresolved_result_is_not_an_outcome(tmp_path, receipt, scenario):
    row, prefix = find(receipt, scenario)
    row["result"] = dict(find(receipt, "refund")[0]["result"], reconciliation_token=token(),
                         dispatch_evidence_ref=token(), observed_at="2026-12-22T02:05:00Z")
    reject(tmp_path, receipt, prefix + "invalid_result")


def test_refund_without_lookup(tmp_path, receipt):
    rows = receipt["channel_operations"]["operations"]
    rows.remove(find(receipt, "refund_lookup")[0])
    reject(tmp_path, receipt, find(receipt, "refund")[1] + "unreconciled_refund")


@pytest.mark.parametrize("value", [None, [], token(), "book"])
def test_lookup_needs_original_refund(tmp_path, receipt, value):
    row, prefix = find(receipt, "refund_lookup")
    row["original_receipt_ref"] = find(receipt, "book")[0]["receipt_ref"] if value == "book" else value
    reject(tmp_path, receipt, prefix + "missing_original_refund")


@pytest.mark.parametrize("field,value", [
    ("business_key", "aftercare:other"), ("request_hash", "f" * 64), ("account_id", "new"), ("observed_at", None),
])
def test_lookup_must_match_original(tmp_path, receipt, field, value):
    row, prefix = find(receipt, "refund_lookup")
    if field == "observed_at":
        row["result"][field] = find(receipt, "refund")[0]["result"][field]
    elif field == "account_id":
        row[field] = row["authorization"][field] = token()
    else:
        row[field] = value
    reject(tmp_path, receipt, prefix + "original_refund_mismatch")


def test_lookup_from_another_channel(tmp_path, receipt):
    row, _ = find(receipt, "refund_lookup")
    move(row, receipt, "line", account_id=find(receipt, "quote")[0]["account_id"])
    accept(tmp_path, receipt)


@pytest.mark.parametrize("status", ["SUCCEEDED", "PENDING"])
def test_known_refund_can_be_read_back(tmp_path, receipt, status):
    original, _ = find(receipt, "refund")
    row, prefix = find(receipt, "refund_lookup")
    reference = row["result"]["external_reference"]
    result = dict(status=status, external_reference=reference, evidence_refs=[token()],
                  observed_at="2026-12-22T02:00:00Z")
    if status == "PENDING":
        result.update(reconciliation_token=reference, pending_reason="WAITING_RECEIPT")
    original["result"] = result
    accept(tmp_path, receipt)
    if status == "SUCCEEDED":
        row["result"]["external_reference"] = token()
        reject(tmp_path, receipt, prefix + "invalid_refund_lookup_result")


def test_failed_refund_lookup(tmp_path, receipt):
    row, prefix = find(receipt, "refund_lookup")
    row["result"] = dict(find(receipt, "rate_limited")[0]["result"], code="REFUND_ROUTE_MISMATCH", retryable=False,
                         evidence_refs=[token()], observed_at="2026-12-22T02:05:00Z")
    accept(tmp_path, receipt)
    row["result"].update(code="RATE_LIMITED", retryable=True)
    reject(tmp_path, receipt, prefix + "invalid_refund_lookup_result")


@pytest.mark.parametrize("reuse", [
    lambda row, other, refs: row.update(receipt_ref=other["receipt_ref"]),
    lambda row, other, refs: row.update(receipt_ref=refs["line"]),
    lambda row, other, refs: row["result"].update(external_reference=other["result"]["external_reference"]),
    lambda row, other, refs: row["result"].update(evidence_refs=other["result"]["evidence_refs"]),
    lambda row, other, refs: row["result"].update(evidence_refs=row["result"]["evidence_refs"] * 2),
    lambda row, other, refs: row["result"].update(evidence_refs=[row["account_id"]]),
])
def test_reused_identifier(tmp_path, receipt, reuse):
    row, prefix = find(receipt, "cancel")
    reuse(row, find(receipt, "book")[0], receipt["refs"])
    reject(tmp_path, receipt, prefix + "reused_ref")


def test_lookup_needs_new_evidence(tmp_path, receipt):
    row, prefix = find(receipt, "refund_lookup")
    row["result"]["evidence_refs"] = [find(receipt, "refund")[0]["result"]["dispatch_evidence_ref"]]
    reject(tmp_path, receipt, prefix + "reused_ref")


def test_reused_partial_item(tmp_path, receipt):
    row, prefix = find(receipt, "partial")
    row["result"]["incomplete"][0]["item_ref"] = row["result"]["completed"][0]["item_ref"]
    reject(tmp_path, receipt, prefix + "reused_ref")


@pytest.mark.parametrize("value", ["arbitrary", "line"])
def test_source_reference(tmp_path, receipt, value):
    ref = receipt["refs"]["line"] if value == "line" else value
    receipt["refs"]["web"] = ref
    for row in receipt["channel_operations"]["operations"]:
        if row["source"] == "web":
            row["source_ref"] = ref
    reject(tmp_path, receipt, "invalid_channel_ref")


def with_ota(receipt):
    row, prefix = add(receipt, "quote")
    ota = dict(applicable=True, authorization_ref=token(), receipt_ref=token())
    receipt["channel_operations"]["ota"] = ota
    move(row, receipt, "ota", account_id=token(), source_ref=ota["receipt_ref"])
    row["authorization"]["evidence_ref"] = ota["authorization_ref"]
    return row, prefix


def test_applicable_ota(tmp_path, receipt):
    row, _ = with_ota(receipt)
    accept(tmp_path, receipt)
    receipt["channel_operations"]["operations"].remove(row)
    reject(tmp_path, receipt, "missing_source_ota")


@pytest.mark.parametrize("field,name,issue", [
    ("evidence_ref", "authorization", "invalid_authorization"), ("source_ref", "line", "source_ref_mismatch"),
])
def test_ota_cannot_borrow_channel_evidence(tmp_path, receipt, field, name, issue):
    row, prefix = with_ota(receipt)
    (row["authorization"] if field == "evidence_ref" else row)[field] = receipt["refs"][name]
    reject(tmp_path, receipt, prefix + issue)


@pytest.mark.parametrize("field,name", [("authorization_ref", "authorization"), ("receipt_ref", "line")])
def test_ota_references_must_be_its_own(tmp_path, receipt, field, name):
    row, _ = with_ota(receipt)
    ref = receipt["channel_operations"]["ota"][field] = receipt["refs"][name]
    (row["authorization"] if field == "authorization_ref" else row).update(
        {"evidence_ref" if field == "authorization_ref" else "source_ref": ref})
    reject(tmp_path, receipt, "invalid_channel_ref")


def test_ota_operation_while_not_applicable(tmp_path, receipt):
    _, prefix = with_ota(receipt)
    receipt["channel_operations"]["ota"] = dict(applicable=False, reason_ref=token())
    reject(tmp_path, receipt, prefix + "conflicting_ota_operation")


@pytest.mark.parametrize("ota", [
    None, {}, {"applicable": False}, {"applicable": False, "reason_ref": " "}, {"applicable": True},
    {"applicable": True, "reason_ref": token()}, {"applicable": 0, "reason_ref": token()},
    {"applicable": "false", "reason_ref": token()}, {"applicable": False, "reason_ref": token(), "note": "x"},
])
def test_ota_applicability_is_explicit(tmp_path, receipt, ota):
    receipt["channel_operations"]["ota"] = ota
    reject(tmp_path, receipt, "invalid_ota")
