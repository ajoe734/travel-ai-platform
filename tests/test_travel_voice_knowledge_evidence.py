"""UCV-AT-010 合成去識別收據，只透過正式 CLI 核對結構。"""
import json
from uuid import uuid4

import pytest

from voice_evidence_test import CASES, KEYS, bundle, run, write

KEY = "UCV-AT-010"
PRIVATE = "private@example.invalid"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def check(tmp_path, receipt, *, valid=False):
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", 0 if valid else 1)
    assert report["structure_complete"] is valid
    assert report["invalid_rows"] == []
    assert set(report["structurally_valid"]) == set(KEYS + CASES) - (set() if valid else {KEY})
    assert set(report["gaps"]) == (set() if valid else {KEY})
    assert PRIVATE not in json.dumps(report)
    return report["gaps"].get(KEY, [])


def test_generic_channels_only_still_suffice_for_005(tmp_path, receipt):
    for event in receipt["events"]:
        del event["knowledge"]
        event.pop("transaction", None)
    assert set(check(tmp_path, receipt)) == {
        "invalid_text_knowledge", "invalid_voice_knowledge", "invalid_transaction_route"}


@pytest.mark.parametrize("channel,media", [("line", "phone"), ("web", "webrtc"), ("email", "phone")])
def test_each_scope_keeps_its_channel_in_either_order(tmp_path, receipt, channel, media):
    text, voice = receipt["events"]
    text["channel"] = channel
    for field in ("scope", "mapping"):
        text["knowledge"][field]["channel"] = channel.upper()
    if media == "webrtc":
        voice.update(channel=media, media_source=media)
    receipt["events"].reverse()
    check(tmp_path, receipt, valid=True)


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("path,value", [
    ("tenant_id", "other"), ("schema_version", "1.0"), ("tool", "chat"), ("status", "UNKNOWN"),
    ("policy_ref", str(uuid4())), ("citation", str(uuid4())), ("evidence_ref", None),
    ("scope", []), ("scope.tenant_id", "other"), ("scope.channel", "WEB"),
    ("scope.actor_role", "MANAGER"), ("scope.visibility", "internal"), ("scope.purpose", "FAQ"),
    ("scope.predicate", "meeting"), ("scope.predicate", "availability"), ("scope.predicate", {}),
    ("mapping", None), ("mapping.tenant_id", "other"), ("mapping.channel", "EMAIL"),
    ("mapping.store_id", str(uuid4())), ("mapping.visibility", "restricted"), ("mapping.purpose", "FAQ"),
    ("mapping.source_id", str(uuid4())), ("mapping.source_revision", "rev-2"),
    ("mapping.source_hash", "e" * 64), ("mapping.source_hash", []),
    ("mapping.chunk", PRIVATE), ("scope.query", PRIVATE), ("citation", PRIVATE),
])
def test_policy_drift_or_invalid_projection(tmp_path, receipt, index, path, value):
    result = receipt["events"][index]["knowledge"]
    parent, _, field = path.rpartition(".")
    (result[parent] if parent else result)[field] = value
    receipt["events"].reverse()
    check(tmp_path, receipt)


def test_different_store_even_when_mapping_matches_its_scope(tmp_path, receipt):
    knowledge = receipt["events"][1]["knowledge"]
    knowledge["scope"]["store_id"] = knowledge["mapping"]["store_id"] = str(uuid4())
    assert check(tmp_path, receipt) == ["knowledge_policy_mismatch"]


@pytest.mark.parametrize("path,value", [
    ("route", "knowledge.search"), ("predicate", "transfer"), ("knowledge_status", "FOUND"),
    ("retrieval_calls", False), ("retrieval_calls", 1), ("citations", [PRIVATE]),
    ("api_log_ref", "wrong"), ("tenant_id", "other"), ("read_offer", []), ("read_inventory", None),
    ("read_offer.tenant_id", "other"), ("read_inventory.tenant_id", "other"),
    ("read_offer.purpose", "guest_terms"), ("read_inventory.purpose", "PRICE"),
    ("read_inventory.source_id", "knowledge.search"), ("read_offer.usage", "REVOKED"),
    ("read_inventory.observed_at", []), ("read_offer.source_revision", " "),
    ("read_offer.account_id", PRIVATE), ("read_inventory.payload", PRIVATE),
])
def test_designated_source_and_both_readings_required(tmp_path, receipt, path, value):
    transaction = receipt["events"][0]["transaction"]
    parent, _, field = path.rpartition(".")
    (transaction[parent] if parent else transaction)[field] = value
    check(tmp_path, receipt)


@pytest.mark.parametrize("path", [
    "knowledge", "knowledge.scope", "knowledge.mapping", "knowledge.citation",
    "knowledge.mapping.source_revision", "knowledge.scope.store_id", "transaction",
    "transaction.api_log_ref", "transaction.read_offer", "transaction.read_inventory.source_id",
])
def test_missing_evidence(tmp_path, receipt, path):
    target = receipt["events"][0]
    *parents, field = path.split(".")
    for parent in parents:
        target = target[parent]
    del target[field]
    check(tmp_path, receipt)


@pytest.mark.parametrize("indices", [[], [0], [1], [0, 1, 1]])
def test_missing_or_duplicate_roles(tmp_path, receipt, indices):
    receipt["events"] = [dict(receipt["events"][i], event_id=f"event-{n}") for n, i in enumerate(indices)]
    check(tmp_path, receipt)
