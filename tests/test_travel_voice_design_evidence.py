"""VOICE-E2E-TRAVEL-01 的設計審查與裝置操作收據。所有申報均為本機合成，不代表設計或實機已驗收。"""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from scripts import full_v1_evidence as shared
from scripts import verify_travel_voice as voice
from voice_evidence_test import SHA, bundle, run, write

KEY = "design_and_devices"
UI = [f"UI-{n:02}" for n in range(1, 24)]
JOURNEYS = [f"J-{n:02}" for n in range(1, 17)]
OPERATIONS = ("mobile", "keyboard", "focus", "zoom", "no_audio")
FAKE_DEVICES = ("fixture", "simulator", "emulator", "mock", "not a physical device", "real_provider", "", None, True)


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


@pytest.fixture
def simulated_receipt(tmp_path):
    bundle(tmp_path, True)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def section(receipt, name):
    requirements = receipt["design_review"]["receipt"]["requirements"]
    return requirements["ui" if name.startswith("UI") else "journeys"]


def item(receipt, name):
    return next(row for row in section(receipt, name) if row["id"] == name)


def device(receipt, operation):
    index = OPERATIONS.index(operation)
    assert receipt["device_operations"][index]["operation"] == operation
    return receipt["device_operations"][index], f"device_operations[{index}]."


def gaps(tmp_path, receipt):
    write(tmp_path / f"{KEY}.json", receipt)
    result = run(tmp_path / "rows.json", 1)
    assert not result["structure_complete"]
    assert KEY not in result["structurally_valid"]
    assert set(result["gaps"]) == {KEY}
    return result["gaps"][KEY]


def reject(tmp_path, receipt, *issues):
    actual = gaps(tmp_path, receipt)
    assert set(issues) <= set(actual), actual


def reject_only(tmp_path, receipt, *issues):
    """確認拒絕只來自指定原因，避免其他欄位先失敗而掩蓋規則。"""
    assert sorted(gaps(tmp_path, receipt)) == sorted(issues)


# 修正前只核對引用非空，這份收據會通過。
def test_refs_alone_are_insufficient(tmp_path, receipt):
    receipt = {k: v for k, v in receipt.items() if k not in ("design_review", "device_operations")}
    receipt["refs"] = {name: "arbitrary" for name in voice.REQUIRED_REFS[KEY]}
    reject_only(tmp_path, receipt, "invalid_design_ref", "missing_design_review",
                *("missing_" + name for name in UI + JOURNEYS),
                *("missing_operation_" + name for name in OPERATIONS))


@pytest.mark.parametrize("simulated", [True, False])
def test_complete_receipt_keeps_external_pending(tmp_path, simulated):
    result = run(bundle(tmp_path, simulated), int(simulated))
    assert result["structure_complete"] and KEY in result["structurally_valid"]
    assert result["mode"] == ("simulation" if simulated else "supplier_test_claim")
    assert result["external_acceptance"] == "external_pending"


def test_rules_follow_shared_contracts():
    baseline = voice.design.load_baseline()
    assert (list(baseline.ui_ids), list(baseline.journey_ids)) == (UI, JOURNEYS)
    assert tuple(voice.DEVICE_OPERATIONS) == OPERATIONS
    assert set(voice.DEVICE_OPERATIONS.values()) == {
        name for names in shared.DEVICE_EVIDENCE.values() for name in names}
    assert set(voice.REQUIRED_REFS[KEY]) == {"design_review", "journeys", *OPERATIONS}


@pytest.mark.parametrize("name", UI + JOURNEYS)
def test_missing_requirement(tmp_path, receipt, name):
    section(receipt, name).remove(item(receipt, name))
    actual = gaps(tmp_path, receipt)
    assert [issue for issue in actual if issue.startswith("missing_")] == ["missing_" + name]


@pytest.mark.parametrize("name", ["UI-07", "J-16"])
def test_duplicate_requirement(tmp_path, receipt, name):
    section(receipt, name).append(deepcopy(item(receipt, name)))
    actual = gaps(tmp_path, receipt)
    assert "duplicate_" + name in actual
    assert not any(issue.startswith("missing_") for issue in actual)


@pytest.mark.parametrize(("name", "duplicate"), [("UI-23", "UI-01"), ("J-16", "J-01")])
def test_duplicate_cannot_hide_missing_requirement(tmp_path, receipt, name, duplicate):
    item(receipt, name)["id"] = duplicate
    reject(tmp_path, receipt, "missing_" + name, "duplicate_" + duplicate)


@pytest.mark.parametrize(("name", "unknown"), [("UI-01", "UI-24"), ("J-01", "J-17"), ("J-01", "J-00")])
def test_unknown_requirement(tmp_path, receipt, name, unknown):
    section(receipt, name).append(dict(item(receipt, name), id=unknown))
    reject(tmp_path, receipt, "unknown_" + unknown)


def test_misplaced_or_unreadable_requirement_reports_position(tmp_path, receipt):
    section(receipt, "UI-01").extend([deepcopy(item(receipt, "J-01")), dict(item(receipt, "UI-01"), id="私人備註")])
    actual = gaps(tmp_path, receipt)
    assert {f"design_receipt.requirements.ui[{n}].id.UNKNOWN_REQUIREMENT_ID" for n in (23, 24)} <= set(actual)
    assert not any("私人備註" in issue or issue == "unknown_J-01" for issue in actual)


@pytest.mark.parametrize("name", ["UI-03", "J-09"])
@pytest.mark.parametrize("status", ["pending", "not_applicable", None])
def test_unreviewed_requirement(tmp_path, receipt, name, status):
    item(receipt, name)["review_status"] = status
    reject(tmp_path, receipt, "unreviewed_" + name)


@pytest.mark.parametrize("name", ["UI-03", "J-09"])
def test_uncovered_requirement(tmp_path, receipt, name):
    item(receipt, name).update(status="gap", review_status="pending", deliverable_ids=[], gap="未畫")
    reject(tmp_path, receipt, "uncovered_" + name, "unreviewed_" + name)


# 沿用的檢查器允許完整交付保留待審狀態，驗收收據則必須完成審查。
def test_unreviewed_delivery(tmp_path, receipt):
    design = receipt["design_review"]["receipt"]
    design["review"] = {"status": "pending"}
    reject_only(tmp_path, receipt, "unreviewed_design")
    item(receipt, "UI-05")["review_status"] = "pending"
    reject_only(tmp_path, receipt, "unreviewed_design", "unreviewed_UI-05")


def test_partial_delivery_with_all_items_listed(tmp_path, receipt):
    design = receipt["design_review"]["receipt"]
    design["delivery_state"] = "partial"
    design["review"]["status"] = "partial"
    reject_only(tmp_path, receipt, "incomplete_design_delivery", "unreviewed_design")


def test_pending_delivery_lists_every_requirement(tmp_path, receipt):
    receipt["design_review"]["receipt"] = dict(
        delivery_state="pending", synthetic=False, deliverables=[], review={"status": "pending"},
        requirements={"ui": [], "journeys": []})
    reject_only(tmp_path, receipt, "incomplete_design_delivery", "unreviewed_design",
                *("missing_" + name for name in UI + JOURNEYS))


# 設計清單檢查器只要求結論非空，修正前 rejected 也會通過。
@pytest.mark.parametrize("conclusion", [
    "rejected", "not accepted", "conditionally accepted", "accepted with conditions", "附條件核准", "核准",
    "Accepted", "ACCEPTED", " accepted", "accepted\n", "accepted.",
])
def test_unaccepted_conclusion(tmp_path, receipt, conclusion):
    receipt["design_review"]["receipt"]["review"]["conclusion"] = conclusion
    reject_only(tmp_path, receipt, "unaccepted_design")


# 空值與非文字本來就不符設計清單契約，仍須同時指出未核准。
@pytest.mark.parametrize(("conclusion", "extra"), [
    (None, ()), (True, ()), (1, ()), (["accepted"], ()), ("", ()), (" ", ()),
    ({"accepted": True}, ("design_receipt.unexpected_field",)),
])
def test_missing_or_non_text_conclusion(tmp_path, receipt, conclusion, extra):
    receipt["design_review"]["receipt"]["review"]["conclusion"] = conclusion
    reject_only(tmp_path, receipt, "design_receipt.review.conclusion.MISSING_REVIEW_CONCLUSION",
                "design_receipt.review.status.CANNOT_MARK_VERIFIED_WITH_GAPS",
                "incomplete_design_delivery", "unaccepted_design", *extra)


def test_accepted_conclusion(tmp_path, receipt):
    receipt["design_review"]["receipt"]["review"]["conclusion"] = "accepted"
    write(tmp_path / f"{KEY}.json", receipt)
    result = run(tmp_path / "rows.json", 0)
    assert result["structure_complete"] and KEY in result["structurally_valid"]
    assert result["external_acceptance"] == "external_pending"


def test_reviewer_and_conclusion_are_both_reported(tmp_path, receipt):
    receipt["design_review"]["receipt"]["review"].update(reviewer="王小明", conclusion="rejected")
    reject_only(tmp_path, receipt, "invalid_design_reviewer", "unaccepted_design")


@pytest.mark.parametrize("status", ["pending", "partial"])
def test_unfinished_review_does_not_report_conclusion(tmp_path, receipt, status):
    receipt["design_review"]["receipt"]["review"].update(status=status, conclusion="rejected")
    reject_only(tmp_path, receipt, "unreviewed_design")


@pytest.mark.parametrize(("path", "value", "issue"), [
    (("spec_version",), "Design Specification 0.1", "design_receipt.spec_version.SPEC_VERSION_MISMATCH"),
    (("source_commit",), "main", "design_receipt.source_commit.INVALID_SOURCE_COMMIT"),
    (("viewports", "narrow"), None, "design_receipt.viewports.narrow.MISSING_NARROW_VIEWPORT"),
    (("deliverables",), [], "design_receipt.deliverables.EMPTY_DELIVERABLES_FOR_NON_PENDING"),
    (("deliverables", 0, "source_commit"), "f" * 40,
     "design_receipt.deliverables[0].source_commit.MIXED_SOURCE_COMMIT"),
    (("v1_at_047_credited",), True, "design_receipt.v1_at_047_credited.FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM"),
    (("review", "reviewer"), "王小明", "invalid_design_reviewer"),
    (("audited_by",), "drts", "design_receipt.unexpected_field"),
    (("deliverables", 0, "simulated"), True, "design_receipt.unexpected_field"),
    (("requirements", "ui", 0, "waived"), True, "design_receipt.unexpected_field"),
])
def test_design_receipt_follows_validator(tmp_path, receipt, path, value, issue):
    target = receipt["design_review"]["receipt"]
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    reject(tmp_path, receipt, issue)


def test_missing_local_export(tmp_path, receipt):
    deliverable = receipt["design_review"]["receipt"]["deliverables"][0]
    for field in ("url", "access_conditions"):
        del deliverable[field]
    deliverable.update(kind="local_export", path="design/google/not-delivered.png")
    reject(tmp_path, receipt, "design_receipt.deliverables[0].path.MISSING_LOCAL_DELIVERABLE_FILE")


@pytest.mark.parametrize("value", [[], "reviewed", None])
def test_invalid_design_receipt(tmp_path, receipt, value):
    receipt["design_review"]["receipt"] = value
    reject_only(tmp_path, receipt, "invalid_design_receipt", *("missing_" + name for name in UI + JOURNEYS))


@pytest.mark.parametrize("operation", OPERATIONS)
def test_missing_operation(tmp_path, receipt, operation):
    receipt["device_operations"].remove(device(receipt, operation)[0])
    reject_only(tmp_path, receipt, "missing_operation_" + operation)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_missing_operation_ref(tmp_path, receipt, operation):
    del receipt["refs"][operation]
    reject(tmp_path, receipt, "missing_ref_" + operation, device(receipt, operation)[1] + "evidence_ref_mismatch")


def test_duplicate_and_unknown_operation(tmp_path, receipt):
    rows = receipt["device_operations"]
    rows.extend([deepcopy(rows[0]), dict(rows[1], operation="voice_over"), "mobile", dict(rows[1], operation=["zoom"])])
    reject_only(tmp_path, receipt, "duplicate_operation_mobile",
                *(f"device_operations[{n}].invalid_operation" for n in (6, 7, 8)))


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(("result", "issue"), [
    ("failed", "result_failed"), ("skipped", "result_skipped"), ("not_run", "result_not_run"),
    ("external_pending", "result_external_pending"), ("ok", "invalid_result"), (True, "invalid_result"),
])
def test_operation_result(tmp_path, receipt, operation, result, issue):
    row, prefix = device(receipt, operation)
    row["result"] = result
    reject_only(tmp_path, receipt, prefix + issue)


@pytest.mark.parametrize("field", sorted(voice.DEVICE_FIELDS - {"operation"}))
def test_missing_operation_field(tmp_path, receipt, field):
    row, prefix = device(receipt, "zoom")
    del row[field]
    reject_only(tmp_path, receipt, prefix + "missing_" + field)


@pytest.mark.parametrize("part", ["design_review", *OPERATIONS])
@pytest.mark.parametrize(("field", "value"), [
    ("candidate_sha", "c" * 40), ("candidate_sha", SHA[:12]), ("tenant_id", "tenant-b"),
    ("environment", "production"), ("run_id", "run-2"), ("data_source", "fixture"),
])
def test_binding(tmp_path, receipt, part, field, value):
    row, prefix = (receipt[part], "design_review.") if part == "design_review" else device(receipt, part)
    row[field] = value
    reject_only(tmp_path, receipt, f"{prefix}{field}_mismatch")


@pytest.mark.parametrize("field", ["review_ref", "journeys_ref"])
def test_design_review_refs(tmp_path, receipt, field):
    receipt["design_review"][field] = str(uuid4())
    reject_only(tmp_path, receipt, f"design_review.{field}_mismatch")
    del receipt["design_review"][field]
    reject_only(tmp_path, receipt, f"design_review.missing_{field}")


def test_one_evidence_cannot_cover_two_operations(tmp_path, receipt):
    receipt["refs"]["focus"] = receipt["refs"]["keyboard"]
    device(receipt, "focus")[0]["evidence_ref"] = receipt["refs"]["keyboard"]
    reject_only(tmp_path, receipt, "invalid_design_ref")


def test_swapped_operation_evidence(tmp_path, receipt):
    (keyboard, first), (zoom, second) = device(receipt, "keyboard"), device(receipt, "zoom")
    for field in ("evidence_ref", "external_evidence"):
        keyboard[field], zoom[field] = zoom[field], keyboard[field]
    reject_only(tmp_path, receipt, *(prefix + issue for prefix in (first, second)
                                     for issue in ("evidence_ref_mismatch", "invalid_external_evidence")))


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("source", FAKE_DEVICES)
def test_simulation_cannot_claim_physical_device(tmp_path, receipt, operation, source):
    row, prefix = device(receipt, operation)
    row["device_source"] = source
    reject_only(tmp_path, receipt, prefix + "invalid_device_source")


@pytest.mark.parametrize("environment", ["simulation", "supplier_test", "browser", None])
def test_device_environment(tmp_path, receipt, environment):
    row, prefix = device(receipt, "mobile")
    row["device_environment"] = environment
    reject_only(tmp_path, receipt, prefix + "invalid_device_environment")


# V1-AT-047、060 接受的來源與環境，在此同樣接受。
@pytest.mark.parametrize("environment", shared.DEVICE_ENVIRONMENTS)
@pytest.mark.parametrize("source", sorted(shared.PHYSICAL_DEVICE_SOURCES) + ["  Physical   Device "])
def test_shared_device_sources(tmp_path, receipt, environment, source):
    for row in receipt["device_operations"]:
        row.update(device_environment=environment, device_source=source)
    write(tmp_path / f"{KEY}.json", receipt)
    assert run(tmp_path / "rows.json", 0)["structure_complete"]


def test_simulated_bundle_cannot_claim_real_evidence(tmp_path, simulated_receipt):
    receipt = simulated_receipt
    receipt["design_review"]["receipt"]["synthetic"] = False
    row, prefix = device(receipt, "mobile")
    row.update(device_environment="device_test", device_source="physical device")
    reject_only(tmp_path, receipt, "invalid_design_source", prefix + "invalid_device_environment",
                prefix + "invalid_device_source")


@pytest.mark.parametrize("synthetic", [True, None, 0, "false"])
def test_synthetic_design_cannot_claim_real_review(tmp_path, receipt, synthetic):
    receipt["design_review"]["receipt"]["synthetic"] = synthetic
    reject(tmp_path, receipt, "invalid_design_source")


@pytest.mark.parametrize(("part", "value", "issue"), [
    ("design_review", [], "invalid_design_review"), ("device_operations", {}, "invalid_device_operations"),
    ("device_operations", None, "invalid_device_operations"), ("simulated", True, "unexpected_field"),
])
def test_invalid_section(tmp_path, receipt, part, value, issue):
    receipt[part] = value
    reject(tmp_path, receipt, issue)


def test_unexpected_nested_field(tmp_path, receipt):
    receipt["design_review"]["source_project"] = "DRTS"
    row, prefix = device(receipt, "focus")
    row["simulated"] = True
    reject_only(tmp_path, receipt, "design_review.unexpected_field", prefix + "unexpected_field")
