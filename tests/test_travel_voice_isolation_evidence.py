"""VOICE-E2E-TRAVEL-01 接回 UCV-AT-012。只驗證合成收據結構。"""
import json
from uuid import uuid4

import pytest

from voice_evidence_test import bundle, run, voice, write

KEY = "UCV-AT-012"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def check(tmp_path, receipt, valid=False):
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", int(not valid))
    assert report["structure_complete"] is valid
    assert (KEY in report["structurally_valid"]) is valid
    assert set(report["gaps"]) == (set() if valid else {KEY})
    assert report["external_acceptance"] == "external_pending"
    return report["gaps"].get(KEY, [])


def test_generic_events_only(tmp_path, receipt):
    for index, event in enumerate(receipt["events"], 1):
        del event["read_access"]
        event["event_id"] = f"e{index}"
    for kind in ("thread", "dataset"):
        del receipt["refs"][kind + "_denial"]
    receipt["refs"]["negative_result"] = f"ref-{KEY}-negative_result"
    assert {"missing_thread_denial", "missing_dataset_denial"} <= set(check(tmp_path, receipt))


def test_independent_denials_in_any_order(tmp_path, receipt):
    receipt["events"].reverse()
    check(tmp_path, receipt, valid=True)


@pytest.mark.parametrize("index,kind", [(0, "thread"), (1, "dataset")])
def test_missing_resource(tmp_path, receipt, index, kind):
    receipt["events"].pop(index)
    assert f"missing_{kind}_denial" in check(tmp_path, receipt)


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("field,value", [
    ("outcome", "ALLOWED"), ("leaked_records", 1), ("leaked_records", False),
    ("leaked_records", 0.0), ("leaked_records", "0"), ("tenant_id", "tenant-b"),
    ("candidate_sha", "b" * 40), ("run_id", "run-2"), ("environment", "production"),
    ("negative_result_ref", str(uuid4())), ("target_tenant_ref", str(uuid4())),
    ("target_tenant_ref", None), ("resource_ref", "raw-resource"),
    ("resource_type", []), ("content", "synthetic"),
])
def test_invalid_read_access(tmp_path, receipt, index, field, value):
    receipt["events"][index]["read_access"][field] = value
    check(tmp_path, receipt)


@pytest.mark.parametrize("field", ["outcome", "leaked_records", "resource_ref", "run_id",
                                   "target_tenant_ref", "negative_result_ref"])
def test_missing_observation(tmp_path, receipt, field):
    del receipt["events"][0]["read_access"][field]
    check(tmp_path, receipt)


def test_same_tenant_even_with_valid_uuid(tmp_path, receipt):
    tenant = str(uuid4())
    receipt["tenant_id"] = tenant
    for event in receipt["events"]:
        event["tenant_id"] = tenant
        event["read_access"].update(tenant_id=tenant, target_tenant_ref=tenant)
    assert "invalid_isolation_target" in voice.check_events(KEY, receipt, simulated=False)
    for event in receipt["events"]:
        event["tenant_id"] = event["read_access"]["tenant_id"] = "tenant-a"
        event["read_access"]["target_tenant_ref"] = "tenant-a"
    receipt["tenant_id"] = "tenant-a"
    assert "invalid_isolation_target" in check(tmp_path, receipt)


@pytest.mark.parametrize("what", ["event", "resource", "role", "reference", "tenant"])
def test_reused_or_unbound_evidence(tmp_path, receipt, what):
    first, second = receipt["events"]
    if what == "event":
        second["event_id"] = receipt["refs"]["dataset_denial"] = first["event_id"]
    elif what == "resource":
        second["read_access"]["resource_ref"] = first["read_access"]["resource_ref"]
    elif what == "role":
        receipt["events"].append(dict(first, event_id=str(uuid4())))
    elif what == "reference":
        receipt["refs"]["thread_denial"] = str(uuid4())
    else:
        second["tenant_id"] = "tenant-b"
    check(tmp_path, receipt)
