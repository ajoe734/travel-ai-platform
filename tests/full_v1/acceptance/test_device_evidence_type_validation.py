"""FV1-ACCEPT-CROSS-DEV-7 修正前，047／060 的 external_evidence 混入物件或陣列會讓
check_row 直接對 allowed 集合做成員查詢而拋出 unhashable type，CLI 以 exit 2 中止且
完全無法輸出 72 列報告。本檔重現該缺陷邊界並驗證修正後的既有契約判讀不退化。"""
import json

import pytest

from test_full_v1_evidence import SHA, TOTAL, audit, run, sample, write  # noqa: F401

DEVICE_KEYS = ("V1-AT-047", "V1-AT-060")
REQUIRED = {"V1-AT-047": ["mobile_device"], "V1-AT-060": ["physical_keyboard", "zoom", "no_audio"]}
NON_STRING_ELEMENTS = [{}, [], 1, True, None]
NON_STRING_IDS = ["dict", "list", "int", "bool", "none"]


def split_device_receipts(tmp_path, rows):
    """把 sample 預設共用的 device.json 拆成 047、060 各自獨立的收據檔。"""
    shared = json.loads((tmp_path / "device.json").read_text(encoding="utf-8"))
    for key in DEVICE_KEYS:
        row = next(r for r in rows if r["id"] == key)
        receipt_name = f"device_{key.lower().replace('-', '_')}.json"
        row["receipt"] = receipt_name
        write(tmp_path / receipt_name, {
            **shared,
            "run_id": f"synthetic-{key}",
            "external_evidence": list(REQUIRED[key]),
            "log": row["case"] + " PASSED [100%]",
        })
    return rows


@pytest.mark.parametrize("bad_element", NON_STRING_ELEMENTS, ids=NON_STRING_IDS)
@pytest.mark.parametrize("key", DEVICE_KEYS)
def test_independent_receipt_non_string_element_stays_external_pending(tmp_path, sample, key, bad_element):
    """修正前：該列收據混入非字串元素時，CLI 對 allowed 集合做成員查詢拋出
    unhashable type，以 exit 2 中止且無 JSON 輸出。修正後：該列維持
    external_pending 並回報 invalid_external_evidence，其餘 71 列照常輸出。"""
    rows, _ = sample
    split_device_receipts(tmp_path, rows)
    receipt_name = next(r for r in rows if r["id"] == key)["receipt"]
    receipt = json.loads((tmp_path / receipt_name).read_text(encoding="utf-8"))
    write(tmp_path / receipt_name, {**receipt, "external_evidence": [*REQUIRED[key], bad_element]})

    process = run(tmp_path, rows)

    assert process.returncode == 1, process.stderr
    report = json.loads(process.stdout)
    assert len(report["rows"]) == TOTAL
    assert report["counts"]["passed"] == TOTAL - 1
    result = next(item for item in report["rows"] if item["id"] == key)
    assert result["status"] == "external_pending"
    assert result["issues"] == ["invalid_external_evidence"]
    other_key = DEVICE_KEYS[1] if key == DEVICE_KEYS[0] else DEVICE_KEYS[0]
    other = next(item for item in report["rows"] if item["id"] == other_key)
    assert other["status"] == "passed" and not other["issues"]


@pytest.mark.parametrize("bad_element", NON_STRING_ELEMENTS, ids=NON_STRING_IDS)
def test_shared_receipt_non_string_element_affects_only_device_rows(tmp_path, sample, bad_element):
    """047、060 預設共用同一份 device.json；混入非字串元素會同時影響兩列，
    但不得波及其餘 70 列的既有狀態、證據及計數。"""
    rows, _ = sample
    receipt = json.loads((tmp_path / "device.json").read_text(encoding="utf-8"))
    write(tmp_path / "device.json", {
        **receipt,
        "external_evidence": ["mobile_device", "physical_keyboard", "zoom", "no_audio", bad_element],
    })

    process = run(tmp_path, rows)

    assert process.returncode == 1, process.stderr
    report = json.loads(process.stdout)
    assert len(report["rows"]) == TOTAL
    assert report["counts"]["passed"] == TOTAL - 2
    for key in DEVICE_KEYS:
        result = next(item for item in report["rows"] if item["id"] == key)
        assert result["status"] == "external_pending"
        assert result["issues"] == ["invalid_external_evidence"]
    unaffected = [item for item in report["rows"] if item["id"] not in DEVICE_KEYS]
    assert all(item["status"] == "passed" and not item["issues"] for item in unaffected)


@pytest.mark.parametrize("evidence_list, expected_status, expected_issue", [
    (["mobile_device"], "passed", None),
    ([], "external_pending", "missing_external_evidence_mobile_device"),
    (["mobile_device", "mobile_device"], "external_pending", "duplicate_external_evidence_mobile_device"),
    (["bluetooth"], "external_pending", "invalid_external_evidence"),
    ([1], "external_pending", "invalid_external_evidence"),
    ([True], "external_pending", "invalid_external_evidence"),
    ([None], "external_pending", "invalid_external_evidence"),
], ids=["legal", "missing", "duplicate", "unknown_string", "number", "boolean", "null"])
def test_device_evidence_value_matrix_for_047(
        tmp_path, sample, evidence_list, expected_status, expected_issue):
    """合法、缺項、重複、未知字串、數字、布林值及空值均需依既有契約判讀，
    非字串元素不得使整份報告中止。"""
    rows, _ = sample
    split_device_receipts(tmp_path, rows)
    row = next(r for r in rows if r["id"] == "V1-AT-047")
    receipt = json.loads((tmp_path / row["receipt"]).read_text(encoding="utf-8"))
    write(tmp_path / row["receipt"], {**receipt, "external_evidence": evidence_list})

    report = audit(tmp_path, rows)

    result = next(item for item in report["rows"] if item["id"] == "V1-AT-047")
    assert result["status"] == expected_status
    if expected_issue:
        assert expected_issue in result["issues"]
    else:
        assert result["issues"] == []


def test_059_operations_matrix_not_affected_by_device_evidence_fix(tmp_path, sample):
    """059 的 operations 集合查核與本次 047／060 external_evidence 修正互不影響，
    不得因本次修正而退化。"""
    rows, _ = sample
    receipt = json.loads((tmp_path / "supplier.json").read_text(encoding="utf-8"))
    write(tmp_path / "supplier.json",
          {**receipt, "operations": ["read", "write", "verify", "transfer", {}]})

    report = audit(tmp_path, rows)

    result = next(item for item in report["rows"] if item["id"] == "V1-AT-059")
    assert result["status"] == "external_pending"
    assert "invalid_operation" in result["issues"]
    device_results = [item for item in report["rows"] if item["id"] in DEVICE_KEYS]
    assert all(item["status"] == "passed" and not item["issues"] for item in device_results)
