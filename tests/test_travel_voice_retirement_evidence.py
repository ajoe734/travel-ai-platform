"""VOICE-E2E-TRAVEL-01 的 canary_recovery 離線驗收，僅用合成收據。"""
import json

import pytest

from scripts import verify_travel_voice as voice
from voice_evidence_test import SHA, bundle, run, write


KEY = "canary_recovery"


def test_reference_alone_is_incomplete(tmp_path):
    path = bundle(tmp_path)
    rows = json.loads(path.read_text())
    row = next(item for item in rows if item["id"] == KEY)
    row.pop("deployment_inventory", None)
    write(path, rows)
    receipt = tmp_path / row["receipt"]
    data = json.loads(receipt.read_text())
    assert data["refs"]["retirement_decision"]
    for field in ("retirement_decision", "assessment_id", "snapshots"):
        data.pop(field, None)
    write(receipt, data)
    assert "missing_retirement_decision" in run(path, 1)["gaps"][KEY]


def canary(tmp_path, simulated=False):
    path = bundle(tmp_path, simulated)
    rows = json.loads(path.read_text())
    row = next(item for item in rows if item["id"] == KEY)
    receipt = tmp_path / row["receipt"]
    return path, rows, row, receipt, json.loads(receipt.read_text())


def rejected(path, reason):
    report = run(path, 1)
    assert not report["structure_complete"]
    assert report["retirement_decision"] is None
    assert set(report["gaps"]) == {KEY}
    assert any(issue.split(".")[-1] == reason for issue in report["gaps"][KEY])


@pytest.mark.parametrize("simulated", [False, True])
@pytest.mark.parametrize("decision", ["KEEP_LEGACY", "REQUEST_REVIEW"])
def test_keep_or_review_only(tmp_path, simulated, decision):
    path, rows, row, receipt, data = canary(tmp_path, simulated)
    data["retirement_decision"] = decision
    if decision == "KEEP_LEGACY":
        del row["deployment_inventory"], data["assessment_id"], data["snapshots"]
    else:
        row["deployment_inventory"]["channels"].reverse()
        data["snapshots"].reverse()
    write(path, rows)
    write(receipt, data)
    report = run(path, int(simulated))
    assert report["structure_complete"]
    assert report["retirement_decision"] == decision


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("candidate_sha", "b" * 40, "candidate_sha_mismatch"),
    ("tenant_id", "tenant-b", "tenant_id_mismatch"),
    ("environment", "production", "environment_mismatch"),
    ("assessment_id", "window-2", "assessment_id_mismatch"),
    ("channels", [], "EMPTY_INVENTORY"),
    ("channels", ["line", "phone", "phone"], "DUPLICATE_EXPECTED_SCOPE"),
    ("channels", ["line", "phone", "web"], "MISSING_SNAPSHOT"),
    ("channels", ["line"], "UNEXPECTED_SNAPSHOT"),
    ("channels", ["line", "phone", {}], "INVALID_SCOPE"),
    ("snapshots", [], "unexpected_field"),
])
def test_independent_inventory(tmp_path, field, value, reason):
    path, rows, row, _, _ = canary(tmp_path)
    row["deployment_inventory"][field] = value
    write(path, rows)
    rejected(path, reason)


def test_review_requires_inventory_even_with_complete_snapshots(tmp_path):
    path, rows, row, _, _ = canary(tmp_path)
    del row["deployment_inventory"]
    write(path, rows)
    rejected(path, "missing_deployment_inventory")


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("retirement_decision", "RETIRED", "invalid_retirement_decision"),
    ("retirement_decision", "KEEP_LEGACY", "conflicting_retirement_evidence"),
    ("deployment_inventory", {}, "unexpected_field"),
    ("assessment_id", "window-2", "assessment_id_mismatch"),
    ("snapshots", None, "missing_snapshots"),
    ("snapshots", [{}], "invalid_scope"),
    ("snapshots", [], "MISSING_SNAPSHOT"),
])
def test_invalid_review_claim(tmp_path, field, value, reason):
    path, _, _, receipt, data = canary(tmp_path)
    data[field] = value
    write(receipt, data)
    rejected(path, reason)


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("remaining_callers", 1, "REMAINING_CALLERS"),
    ("calls", 1, "CALLS"),
    ("in_flight", 1, "IN_FLIGHT"),
    ("pending", 1, "PENDING"),
    ("unknown", 1, "UNKNOWN"),
    ("calls", False, "INVALID_CALLS"),
    ("traffic_source", "STATIC", "MISSING_RUNTIME_EVIDENCE"),
    ("runtime_ref", None, "MISSING_RUNTIME_EVIDENCE"),
    ("writes_stopped", False, "UNCONFIRMED_WRITES_STOPPED"),
    ("migration_verified", None, "MISSING_MIGRATION_VERIFIED"),
    ("replay_verified", 1, "UNCONFIRMED_REPLAY_VERIFIED"),
    ("rollback_verified", None, "MISSING_ROLLBACK_VERIFIED"),
    ("ready_for_review", True, "unexpected_field"),
    ("tenant_id", "tenant-b", "UNEXPECTED_SNAPSHOT"),
    ("channel", "web", "UNEXPECTED_SNAPSHOT"),
    ("assessment_id", "window-2", "MISSING_SNAPSHOT"),
])
def test_one_bad_snapshot_blocks_batch(tmp_path, field, value, reason):
    path, _, _, receipt, data = canary(tmp_path)
    snapshot = data["snapshots"][1]
    if value is None:
        del snapshot[field]
    else:
        snapshot[field] = value
    write(receipt, data)
    rejected(path, reason)


def test_duplicate_snapshot(tmp_path):
    path, _, _, receipt, data = canary(tmp_path)
    data["snapshots"].append(data["snapshots"][0])
    write(receipt, data)
    rejected(path, "AMBIGUOUS_SNAPSHOT")


def test_canary_receipt_cannot_escape_directory(tmp_path):
    directory = tmp_path / "bundle"
    directory.mkdir()
    path, _, _, receipt, _ = canary(directory)
    receipt.symlink_to(receipt.rename(tmp_path / "outside.json"))
    rejected(path, "invalid_receipt_path")


def test_changed_receipt_between_audit_and_review(tmp_path, monkeypatch):
    path, _, _, receipt, data = canary(tmp_path)
    audit = voice.shared.audit

    def audit_then_replace(*args):
        result = audit(*args)
        data["snapshots"].reverse()
        write(receipt, data)
        return result

    monkeypatch.setattr(voice.shared, "audit", audit_then_replace)
    report = voice.verify(SHA, path)
    assert report["gaps"] == {KEY: ["receipt_changed"]}
    assert report["retirement_decision"] is None
    assert report["external_acceptance"] == "external_pending"
