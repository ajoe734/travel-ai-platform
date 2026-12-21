"""正式 FV1 證據入口必須同時核對 V1 與 unified conversation 驗收。"""
import json

import pytest

from test_full_v1_evidence import OTHER, SHA, audit, evidence, sample  # noqa: F401


def test_combined_matrix_preserves_both_identifier_families_and_sources():
    matrix = evidence.read_matrix()

    assert len(matrix) == 72
    assert set(matrix) == ({f"V1-AT-{number:03}" for number in range(1, 61)}
                           | {f"UCV-AT-{number:03}" for number in range(1, 13)})
    assert matrix["V1-AT-001"]["spec_source"].endswith("14-full-v1-acceptance.md")
    ucv = matrix["UCV-AT-001"]
    assert ucv["spec_source"].endswith("full-v1-traceability.json:unified_conversation.acceptance")
    assert set(ucv) == {"features", "scenario", "expected", "definitions", "spec_source"}
    assert "tasks" not in ucv


def test_same_numeric_suffix_is_not_a_duplicate_and_every_row_has_evidence(tmp_path, sample):
    rows, _ = sample
    report = audit(tmp_path, rows)

    assert report["complete"]
    assert report["counts"]["passed"] == 72
    assert [row["id"] for row in report["rows"]][-1] == "UCV-AT-012"
    assert {row["id"] for row in report["rows"] if row["id"].endswith("-001")} == {
        "V1-AT-001", "UCV-AT-001"}
    assert all(row["evidence"]["candidate_sha"] == SHA for row in report["rows"])


def test_each_family_requires_its_own_complete_identifier_set(tmp_path, sample):
    rows, _ = sample
    v1 = next(row for row in rows if row["id"] == "V1-AT-001")
    ucv = next(row for row in rows if row["id"] == "UCV-AT-001")
    ucv["id"] = v1["id"]
    report = audit(tmp_path, rows)

    gaps = {gap["id"]: gap["issues"] for gap in report["gaps"]}
    assert gaps == {"V1-AT-001": ["duplicate_id"], "UCV-AT-001": ["missing_id"]}


def test_cross_channel_rows_reject_mixed_candidate_receipt_and_skip(tmp_path, sample):
    rows, _ = sample
    target = next(row for row in rows if row["id"] == "UCV-AT-012")
    target["candidate_sha"] = OTHER
    skipped = next(row for row in rows if row["id"] == "UCV-AT-011")
    skipped["status"] = "skipped"
    report = audit(tmp_path, rows)

    assert report["counts"]["not_run"] == 1
    assert report["counts"]["skipped"] == 1
    assert not report["complete"]
    assert report["rows"][-1]["issues"] == ["candidate_sha_mismatch"]


@pytest.mark.parametrize("field", ["features", "scenario", "expected", "definitions"])
def test_cross_channel_definition_fields_are_not_inferred_from_legacy_tasks(tmp_path, field):
    document = json.loads(evidence.INDEX.read_text(encoding="utf-8"))
    document["unified_conversation"]["acceptance"]["UCV-AT-001"].pop(field)
    index = tmp_path / "traceability.json"
    index.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(ValueError, match="跨渠道驗收欄位不完整 UCV-AT-001"):
        evidence.read_matrix(evidence.MATRIX, index)
