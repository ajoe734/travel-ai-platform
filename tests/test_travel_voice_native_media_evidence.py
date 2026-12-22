"""VOICE-E2E-TRAVEL-01 的語音媒體情境收據。所有申報均為本機合成，不代表真實語音已實測。"""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from connectors.voice_gateway.boundary import ALLOWED_MEDIA_EVENT_KINDS
from connectors.voice_gateway.types import (
    RecordingDecision, RecordingProofKind, ToolOutcome, TransferState, TransportKind, VerificationTier)
from scripts import verify_travel_voice as voice
from services.conversations.timeline_projection import (
    RecordingAccess, ViewerAccess, _evaluate_audio_access, _normalize_recording_snapshot, _time)
from specs.full_v1.shared.thread_scope import SCOPE
from voice_evidence_test import SHA, bundle, run, write

KEY = "native_voice_media"
SOURCES = ("phone", "webrtc")
SCENARIOS = ("dialogue", "barge_in", "tool_result", "reconnect", "transfer_no_agent", "transfer_connected",
             "handback", "recording", "permission")
STEPS = [(name, step) for name in SCENARIOS for step in voice.MEDIA_SCENARIOS[name]]


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def token():
    return str(uuid4())


def find(receipt, scenario, source="phone"):
    rows = receipt["media_scenarios"]
    index = next(i for i, row in enumerate(rows) if (row["source"], row["scenario"]) == (source, scenario))
    return rows[index], f"media_scenarios[{index}]."


def check(tmp_path, receipt, code=0):
    write(tmp_path / f"{KEY}.json", receipt)
    return run(tmp_path / "rows.json", code)


def reject(tmp_path, receipt, *issues):
    result = check(tmp_path, receipt, 1)
    assert not result["structure_complete"]
    assert KEY not in result["structurally_valid"]
    assert set(result["gaps"]) == {KEY}
    assert set(issues) <= set(result["gaps"][KEY]), result["gaps"][KEY]


def reject_only(tmp_path, receipt, *issues):
    """確認拒絕只來自指定原因，避免其他欄位先失敗而掩蓋規則。"""
    assert sorted(check(tmp_path, receipt, 1)["gaps"][KEY]) == sorted(issues)


def accept(tmp_path, receipt):
    result = check(tmp_path, receipt)
    assert result["structure_complete"] and KEY in result["structurally_valid"]
    assert result["external_acceptance"] == "external_pending"


# 修正前只核對引用非空、閘道版本格式與兩個來源名稱，這份收據會通過。
def test_refs_and_sources_alone_are_insufficient(tmp_path, receipt):
    del receipt["media_scenarios"]
    receipt["refs"] = {name: "arbitrary" for name in voice.REQUIRED_REFS[KEY]} | {"gateway_sha": "b" * 40}
    reject(tmp_path, receipt, "invalid_media_ref",
           *(f"missing_scenario_{source}.{name}" for source in SOURCES for name in SCENARIOS))


@pytest.mark.parametrize("simulated", [True, False])
def test_complete_receipt_keeps_external_pending(tmp_path, simulated):
    result = run(bundle(tmp_path, simulated), int(simulated))
    assert result["structure_complete"] and KEY in result["structurally_valid"]
    assert result["mode"] == ("simulation" if simulated else "supplier_test_claim")
    assert result["external_acceptance"] == "external_pending"


def test_rules_follow_production_contract():
    """欄位值須取自正式契約，契約改名時在此失敗。"""
    kinds = {kind for steps in voice.MEDIA_SCENARIOS.values() for rules in steps.values() for kind in rules["kind"]}
    callbacks = {f"transfer_{state.value.lower()}" for state in TransferState} | {"human_owner_released"}
    leases = {"CLAIM", "RETURN", "RESUME"}
    decisions = {decision.value for decision in RecordingDecision}
    assert kinds <= ALLOWED_MEDIA_EVENT_KINDS | callbacks | leases | decisions | {"CORRECTED", "timeline_projection"}
    states = {rules["state"][0] for name in ("transfer_no_agent", "transfer_connected")
              for step, rules in voice.MEDIA_SCENARIOS[name].items() if step != "claim"}
    assert states <= {state.value for state in TransferState}
    assert {value for values in voice.MEDIA_TRANSPORTS.values() for value in values} == {t.value for t in TransportKind}
    assert set(voice.TOOL_OUTCOMES.values()) <= {outcome.value for outcome in ToolOutcome}
    assert set(voice.MEDIA_SCENARIOS["recording"]["granted"]["channel_proof"]) <= {k.value for k in RecordingProofKind}
    assert {"REAL_MEDIA_CARRIER", "LOOPBACK_SIMULATION", "CONTRACT_UNIT"} == {tier.value for tier in VerificationTier}
    definitions = SCOPE["$defs"]
    tools = {*definitions["AgentOutput"]["oneOf"][2]["properties"]["tool"]["enum"],
             definitions["KnowledgeSearch"]["properties"]["tool"]["const"]}
    assert {*voice.WRITE_TOOLS, "receipt.lookup", *voice.MEDIA_SCENARIOS["tool_result"]["result"]["tool"]} <= tools


@pytest.mark.parametrize("step,status", [("audio_denied", "RECORDING"), ("audio_revoked", "REDACTED")])
def test_audio_denials_match_timeline_projection(receipt, step, status):
    """以正式投影重算拒聽結果，避免收據採用不存在的狀態。"""
    tenant, session = token(), token()
    entry = RecordingAccess(
        tenant_id=tenant, session_id=session, recording_status=status, recording_policy={"recording": True},
        recording_consent_ref=dict(tenant_id=tenant, id=token()), consent_revoked=status == "REDACTED",
        audio_ref=dict(tenant_id=tenant, id=token()), allowed_purposes=frozenset({"CASE_REVIEW"}))
    viewer = ViewerAccess(tenant_id=tenant, viewer_id=token(), viewer_kind="EMPLOYEE", can_read=True,
                          allowed_visibilities=frozenset({"traveler_visible", "restricted"}))
    actual = _evaluate_audio_access(_normalize_recording_snapshot(entry, tenant), viewer, _time("2026-12-22T01:00:00Z"))
    event = find(receipt, "recording")[0]["events"][step]
    assert actual == {k: event[k] for k in ("access_status", "playable", "audio_ref")}


@pytest.mark.parametrize("value", [{}, "ref", None, 1])
def test_malformed_report(tmp_path, receipt, value):
    receipt["media_scenarios"] = value
    reject(tmp_path, receipt, "invalid_media_scenarios", "missing_scenario_phone.dialogue")


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_missing_scenario(tmp_path, receipt, source, scenario):
    receipt["media_scenarios"].remove(find(receipt, scenario, source)[0])
    reject_only(tmp_path, receipt, f"missing_scenario_{source}.{scenario}")


@pytest.mark.parametrize("source", SOURCES)
def test_one_source_cannot_replace_the_other(tmp_path, receipt, source):
    receipt["media_scenarios"] = [row for row in receipt["media_scenarios"] if row["source"] == source]
    other = SOURCES[1 - SOURCES.index(source)]
    reject_only(tmp_path, receipt, *(f"missing_scenario_{other}.{name}" for name in SCENARIOS))


def test_relabelled_source_evidence(tmp_path, receipt):
    phone = [row for row in receipt["media_scenarios"] if row["source"] == "phone"]
    copies = deepcopy(phone)
    for row in copies:
        row.update(source="webrtc", source_ref=receipt["refs"]["webrtc"], media_source="webrtc", transport="WEBRTC")
        if row["scenario"] in ("dialogue", "barge_in"):
            row["evidence_ref"] = receipt["refs"]["webrtc"]
    receipt["media_scenarios"] = phone + copies
    reject_only(tmp_path, receipt, *(f"media_scenarios[{i}].reused_ref" for i in range(9, 18)))


def test_duplicate_scenario(tmp_path, receipt):
    receipt["media_scenarios"].append(deepcopy(find(receipt, "dialogue")[0]))
    reject(tmp_path, receipt, "duplicate_scenario_phone.dialogue", "media_scenarios[18].reused_ref")


@pytest.mark.parametrize("scenario,step", STEPS)
def test_missing_step(tmp_path, receipt, scenario, step):
    row, prefix = find(receipt, scenario, "webrtc")
    del row["events"][step]
    reject(tmp_path, receipt, f"{prefix}missing_event_{step}")


@pytest.mark.parametrize("scenario,step", STEPS)
def test_every_step_field_is_required_and_closed(receipt, scenario, step):
    events = find(receipt, scenario)[0]["events"]
    assert voice.check_media_steps(scenario, events) == []
    for field in list(events[step]):
        for value in (None, "", [], {}, True, 0, "other"):
            if type(value) is type(events[step][field]) and value == events[step][field]:
                continue
            changed = deepcopy(events)
            changed[step][field] = value
            assert voice.check_media_steps(scenario, changed) == [f"{step}.invalid_{field}"]
        changed = deepcopy(events)
        del changed[step][field]
        assert voice.check_media_steps(scenario, changed) == [f"{step}.missing_{field}"]
    events[step]["transcript"] = "text"
    assert voice.check_media_steps(scenario, events) == [step + ".unexpected_field"]


@pytest.mark.parametrize("field", sorted(voice.MEDIA_FIELDS - {"source", "scenario"}))
def test_missing_scenario_field(tmp_path, receipt, field):
    row, prefix = find(receipt, "dialogue")
    del row[field]
    reject(tmp_path, receipt, f"{prefix}missing_{field}")


@pytest.mark.parametrize("field,value,issue", [
    ("source", "sip", "invalid_source"), ("source", ["phone"], "invalid_source"),
    ("scenario", "success", "invalid_scenario"), ("scenario", None, "invalid_scenario"),
    ("audio_url", "https://example.invalid", "unexpected_field"), ("events", [], "invalid_events"),
])
def test_invalid_scenario_shape(tmp_path, receipt, field, value, issue):
    row, prefix = find(receipt, "dialogue")
    row[field] = value
    reject(tmp_path, receipt, prefix + issue)


@pytest.mark.parametrize("value", [None, "dialogue", []])
def test_invalid_scenario_entry(tmp_path, receipt, value):
    receipt["media_scenarios"].append(value)
    reject_only(tmp_path, receipt, "media_scenarios[18].invalid_scenario")


def test_unexpected_or_malformed_step(tmp_path, receipt):
    row, prefix = find(receipt, "dialogue")
    row["events"].update(summary={}, first_input="heard")
    reject(tmp_path, receipt, prefix + "unexpected_event", prefix + "invalid_event_first_input")


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("field,value", [
    ("tenant_id", "tenant-b"), ("environment", "production"), ("run_id", "run-2"),
    ("candidate_sha", "c" * 40), ("data_source", "fixture"), ("gateway_sha", "d" * 40),
    ("source_ref", "other"), ("evidence_ref", "other"),
])
def test_scenario_binding(receipt, scenario, field, value):
    row, prefix = find(receipt, scenario)
    row[field] = value
    assert voice.check_native_media(receipt, receipt["refs"], False) == [f"{prefix}{field}_mismatch"]


@pytest.mark.parametrize("value", [None, "b" * 39, "B" * 40])
def test_gateway_version_format(tmp_path, receipt, value):
    receipt["refs"]["gateway_sha"] = value
    for row in receipt["media_scenarios"]:
        row["gateway_sha"] = value
    reject(tmp_path, receipt, "invalid_gateway_sha")


@pytest.mark.parametrize("name", ["travel_api", "webrtc", "phone", "handoff", "consent"])
@pytest.mark.parametrize("value", ["arbitrary", "0912345678", None])
def test_refs_must_be_tokens(tmp_path, receipt, name, value):
    receipt["refs"][name] = value
    reject(tmp_path, receipt, "invalid_media_ref")


def test_refs_must_be_distinct(tmp_path, receipt):
    old, new = receipt["refs"]["handoff"], receipt["refs"]["consent"]
    reject_only(tmp_path, json.loads(json.dumps(receipt).replace(old, new)), "invalid_media_ref")


@pytest.mark.parametrize("fields,issue", [
    (dict(transport="SIP_TEST"), "invalid_transport"), (dict(transport="WEBRTC"), "invalid_transport"),
    (dict(verification_tier="LOOPBACK_SIMULATION"), "invalid_verification_tier"),
    (dict(verification_tier="CONTRACT_UNIT"), "invalid_verification_tier"),
    (dict(media_source="fixture"), "media_source_mismatch"), (dict(media_source="ARI loopback"), "media_source_mismatch"),
    (dict(media_source="pstn"), "media_source_mismatch"), (dict(catalog_id="drts"), "invalid_catalog"),
    (dict(session_id="call-1"), "invalid_scenario_ref"),
])
def test_simulated_or_foreign_media(tmp_path, receipt, fields, issue):
    row, prefix = find(receipt, "transfer_connected")
    row.update(fields)
    reject(tmp_path, receipt, prefix + issue)


@pytest.mark.parametrize("value", ["fixture", "SIP_TEST", "ARI loopback", "webrtc", None])
def test_fake_phone_source_on_every_layer(tmp_path, receipt, value):
    receipt["phone_source"] = value
    for row in receipt["media_scenarios"]:
        if row["source"] == "phone":
            row["media_source"] = value
    reject_only(tmp_path, receipt, "invalid_phone_source")


def test_phone_over_pstn_trunk(tmp_path, receipt):
    receipt["phone_source"] = "pstn"
    for row in receipt["media_scenarios"]:
        if row["source"] == "phone":
            row.update(media_source="pstn", transport="SIP_TRUNK")
    accept(tmp_path, receipt)


def test_simulated_scenarios_in_provider_claim(tmp_path, receipt):
    folder = tmp_path / "simulation"
    folder.mkdir()
    bundle(folder, True)
    simulated = json.loads((folder / f"{KEY}.json").read_text())
    receipt.update({k: simulated[k] for k in ("refs", "media_scenarios")})
    write(tmp_path / f"{KEY}.json", receipt)
    gaps = voice.verify(SHA, tmp_path / "rows.json")["gaps"]
    assert set(gaps) == {KEY}
    for index in range(18):
        assert {f"media_scenarios[{index}].{issue}" for issue in (
            "data_source_mismatch", "media_source_mismatch", "invalid_verification_tier")} <= set(gaps[KEY])


def test_drts_project_result(tmp_path, receipt):
    rows = json.loads((tmp_path / "rows.json").read_text())
    next(row for row in rows if row["id"] == KEY)["project"] = "drts-fleet-platform"
    write(tmp_path / "rows.json", rows)
    write(tmp_path / f"{KEY}.json", receipt | {"project": "drts-fleet-platform"})
    assert "invalid_project" in run(tmp_path / "rows.json", 1)["gaps"][KEY]


@pytest.mark.parametrize("scenario,step,field", [
    ("transfer_connected", "requested", "target_queue"), ("recording", "notice", "notice_ref")])
def test_drts_namespace(tmp_path, receipt, scenario, step, field):
    row, prefix = find(receipt, scenario)
    row["events"][step][field] = "drts:" + token()
    reject_only(tmp_path, receipt, f"{prefix}{step}.invalid_{field}")


def edit(receipt, scenario, **steps):
    row, prefix = find(receipt, scenario)
    for step, fields in steps.items():
        row["events"][step].update(fields)
    return prefix


@pytest.mark.parametrize("scenario,steps,issue", [
    ("dialogue", dict(first_input=dict(demand_revision=2)), "invalid_dialogue_version"),
    ("dialogue", dict(first_reply=dict(playback_generation=2)), "invalid_dialogue_version"),
    ("barge_in", dict(interrupted=dict(previous_response_id=token())), "invalid_interruption"),
    ("barge_in", dict(interrupted=dict(new_generation=1)), "invalid_interruption"),
    ("barge_in", dict(interrupted=dict(previous_generation=2, new_generation=3), reply=dict(playback_generation=3)),
     "invalid_interruption"),
    ("barge_in", dict(reply=dict(playback_generation=1)), "invalid_interruption"),
    ("barge_in", dict(corrected=dict(demand_revision=1), corrected_input=dict(demand_revision=1)), "invalid_correction"),
    ("barge_in", dict(corrected_input=dict(demand_revision=1)), "invalid_correction"),
    ("tool_result", dict(result=dict(turn_id=token())), "tool_turn_mismatch"),
    ("tool_result", dict(result=dict(item_id=token())), "tool_turn_mismatch"),
    ("reconnect", dict(lookup=dict(turn_id=token())), "tool_turn_mismatch"),
    ("reconnect", dict(original=dict(outcome="ok")), "invalid_tool_outcome"),
    ("reconnect", dict(lookup=dict(outcome="unknown")), "invalid_tool_outcome"),
    ("reconnect", dict(original=dict(operation_ref=token())), "original_receipt_mismatch"),
    ("reconnect", dict(lookup=dict(original_receipt_ref=token())), "original_receipt_mismatch"),
    ("reconnect", dict(lookup=dict(task_id=token())), "original_receipt_mismatch"),
    ("reconnect", dict(lookup=dict(business_key="booking.create:other")), "original_receipt_mismatch"),
    ("reconnect", dict(lookup=dict(request_hash="d" * 64)), "original_receipt_mismatch"),
    ("reconnect", dict(original=dict(status="SUCCEEDED", outcome="ok")), "invalid_lookup_result"),
    ("transfer_no_agent", dict(failed=dict(transfer_id=token())), "transfer_id_mismatch"),
    ("transfer_connected", dict(connected=dict(transfer_id=token())), "transfer_id_mismatch"),
    ("transfer_connected", dict(ringing=dict(transfer_id=token())), "transfer_id_mismatch"),
    ("transfer_connected", dict(claim=dict(local_transfer_id=token())), "invalid_human_claim"),
    ("transfer_connected", dict(claim=dict(connected_evidence_ref=token())), "invalid_human_claim"),
    ("handback", dict(released=dict(refreshed_state_ref=token())), "invalid_ai_resume"),
    ("handback", dict(resumed=dict(reply_owner_epoch=4)), "invalid_ai_resume"),
    ("recording", dict(granted=dict(consent_id=token())), "consent_id_mismatch"),
    ("recording", dict(audio_revoked=dict(consent_id=token())), "consent_id_mismatch"),
    # 閘道版本
    ("dialogue", dict(second_reply=dict(generation=2)), "second_reply.invalid_generation"),
    ("dialogue", dict(second_reply=dict(owner_epoch=2)), "second_reply.invalid_owner_epoch"),
    ("reconnect", dict(resumed=dict(generation=1)), "resumed.invalid_generation"),
    ("reconnect", dict(lookup=dict(generation=1)), "lookup.invalid_generation"),
    ("transfer_no_agent", dict(failed=dict(owner_epoch=2)), "failed.invalid_owner_epoch"),
    ("transfer_connected", dict(connected=dict(owner_epoch=1)), "connected.invalid_owner_epoch"),
])
def test_broken_relation(tmp_path, receipt, scenario, steps, issue):
    prefix = edit(receipt, scenario, **steps)
    reject_only(tmp_path, receipt, prefix + issue)


@pytest.mark.parametrize("count", [0, 2, True, 1.0, None])
@pytest.mark.parametrize("step", ["disconnected", "lookup"])
def test_reconnect_adds_no_write_dispatch(tmp_path, receipt, step, count):
    prefix = edit(receipt, "reconnect", **{step: dict(write_dispatch_count=count)})
    reject_only(tmp_path, receipt, f"{prefix}{step}.invalid_write_dispatch_count")


@pytest.mark.parametrize("status,outcome", [("UNKNOWN", "unknown"), ("PENDING", "pending")])
def test_unresolved_lookup_is_not_a_result(tmp_path, receipt, status, outcome):
    prefix = edit(receipt, "reconnect", lookup=dict(status=status, outcome=outcome))
    reject_only(tmp_path, receipt, prefix + "lookup.invalid_status")


@pytest.mark.parametrize("status,outcome", [("SUCCEEDED", "ok"), ("FAILED", "rejected")])
def test_settled_receipt_is_read_back(tmp_path, receipt, status, outcome):
    row, _ = find(receipt, "reconnect")
    original = row["events"]["original"]
    original.update(status=status, outcome=outcome)
    row["events"]["lookup"].update(status=status, outcome=outcome, receipt_id=original["receipt_id"])
    accept(tmp_path, receipt)


def test_settled_receipt_cannot_change(tmp_path, receipt):
    row, prefix = find(receipt, "reconnect")
    original = row["events"]["original"]
    original.update(status="SUCCEEDED", outcome="ok")
    row["events"]["lookup"].update(status="FAILED", outcome="rejected", receipt_id=original["receipt_id"])
    reject_only(tmp_path, receipt, prefix + "invalid_lookup_result")


@pytest.mark.parametrize("fields,issue", [
    (dict(kind="transfer_bridged_connected"), "invalid_kind"), (dict(state="BRIDGED_CONNECTED"), "invalid_state"),
    (dict(connected_evidence_ref=token()), "invalid_connected_evidence_ref"),
    (dict(followup_preserved=False), "invalid_followup_preserved"),
])
def test_no_agent_is_never_connected(tmp_path, receipt, fields, issue):
    prefix = edit(receipt, "transfer_no_agent", failed=fields)
    reject_only(tmp_path, receipt, f"{prefix}failed.{issue}")


@pytest.mark.parametrize("field", ["transfer_id", "local_transfer_id"])
def test_failed_transfer_borrowed_as_connected(tmp_path, receipt, field):
    failed = find(receipt, "transfer_no_agent")[0]["events"]["failed"][field]
    for scenario in ("transfer_connected", "handback"):
        for event in find(receipt, scenario)[0]["events"].values():
            if field in event:
                event[field] = failed
    reject_only(tmp_path, receipt, find(receipt, "transfer_connected")[1] + "reused_ref")


@pytest.mark.parametrize("fields", [dict(source="INBOX"), dict(outcome="CLAIMED"), dict(state="HUMAN_QUEUED"),
                                    dict(connected_evidence_ref=None)])
def test_connected_requires_pbx_claim(tmp_path, receipt, fields):
    prefix = edit(receipt, "transfer_connected", claim=fields)
    reject_only(tmp_path, receipt, f"{prefix}claim.invalid_{next(iter(fields))}")


# test_travel_gateway_pg 先寫入 PBX CLAIM 再套用接通，兩種先後都屬正式流程。
def test_claim_may_precede_bridge(tmp_path, receipt):
    events = find(receipt, "transfer_connected")[0]["events"]
    events["claim"]["occurred_at"] = events["ringing"]["occurred_at"]
    accept(tmp_path, receipt)


def test_claim_before_ringing(tmp_path, receipt):
    row, prefix = find(receipt, "transfer_connected")
    row["events"]["claim"]["occurred_at"] = row["events"]["requested"]["occurred_at"]
    reject_only(tmp_path, receipt, prefix + "invalid_event_order")


@pytest.mark.parametrize("steps", [
    dict(returned=dict(local_transfer_id=token())), dict(resumed=dict(local_transfer_id=token())),
    dict(released=dict(transfer_id=token())), dict(returned=dict(connected_evidence_ref=token())),
    dict(returned=dict(claim_event_id=token())), dict(returned=dict(actor_id=token())),
    dict(released=dict(human_actor_ref=token())), dict(resumed=dict(actor_id=token())),
    dict(returned=dict(reply_owner_epoch=5), resumed=dict(reply_owner_epoch=6)), dict(released=dict(owner_epoch=4)),
])
def test_handback_links_same_connected_transfer(tmp_path, receipt, steps):
    prefix = edit(receipt, "handback", **steps)
    reject_only(tmp_path, receipt, prefix + "connected_transfer_mismatch")


def test_handback_from_another_source_or_session(tmp_path, receipt):
    phone, prefix = find(receipt, "handback")
    other, other_prefix = find(receipt, "handback", "webrtc")
    phone["events"], other["events"] = other["events"], phone["events"]
    reject(tmp_path, receipt, prefix + "connected_transfer_mismatch", other_prefix + "connected_transfer_mismatch")


def test_handback_in_another_call(tmp_path, receipt):
    row, prefix = find(receipt, "handback")
    row["session_id"] = row["authorization"]["session_id"] = token()
    row["authorization"]["identity_grant_id"] = token()
    reject_only(tmp_path, receipt, prefix + "connected_transfer_mismatch")


def test_handback_before_connection(tmp_path, receipt):
    row, prefix = find(receipt, "handback")
    text = json.dumps(row).replace("T02:", "T01:").replace(":00:1", ":00:0").replace(":00:05Z", ":00:00Z")
    receipt["media_scenarios"][receipt["media_scenarios"].index(row)] = json.loads(text)
    reject(tmp_path, receipt, prefix + "connected_transfer_mismatch")


@pytest.mark.parametrize("scenario", ["dialogue", "barge_in", "tool_result", "reconnect", "transfer_no_agent"])
def test_ai_scenario_during_human_control(receipt, scenario):
    call = find(receipt, "transfer_connected")[0]
    row, prefix = find(receipt, scenario)
    row["session_id"] = call["session_id"]
    row["authorization"].update({k: call["authorization"][k] for k in ("session_id", "identity_grant_id")})
    for event in row["events"].values():
        event["owner_epoch"] = 2
    assert prefix + "human_controlled_session" in voice.check_native_media(receipt, receipt["refs"], False)


def test_session_version_cannot_go_back(tmp_path, receipt):
    call = find(receipt, "handback")[0]
    row, prefix = find(receipt, "dialogue")
    row["session_id"] = call["session_id"]
    row["authorization"].update({k: call["authorization"][k] for k in ("session_id", "identity_grant_id")})
    for index, event in enumerate(row["events"].values()):
        event["occurred_at"] = f"2026-12-22T03:00:1{index}Z"
    reject_only(tmp_path, receipt, prefix + "stale_session_version")
    for event in row["events"].values():
        event["owner_epoch"] = 3
    accept(tmp_path, receipt)


@pytest.mark.parametrize("step", ["notice", "granted"])
def test_recording_needs_notice_and_consent(tmp_path, receipt, step):
    row, prefix = find(receipt, "recording")
    del row["events"][step]
    reject_only(tmp_path, receipt, f"{prefix}missing_event_{step}")


@pytest.mark.parametrize("step,field,value", [
    ("notice", "notice_played_evidence_ref", None), ("notice", "notice_ref", ""), ("notice", "recording_active", True),
    ("granted", "kind", "DECLINED"), ("granted", "channel_proof", "NONE"), ("granted", "channel_proof", "POLICY_DISABLED"),
    ("granted", "policy_permitted", False), ("audio_denied", "playable", True), ("audio_denied", "access_status", "PLAYABLE"),
    ("revoked", "recording_active", True), ("revoked", "recording_status", "RECORDING"),
    ("audio_revoked", "recording_active", True), ("audio_revoked", "recording_status", "RECORDING"),
    ("audio_revoked", "audio_ref", token()), ("audio_revoked", "playable", True),
])
def test_recording_state(tmp_path, receipt, step, field, value):
    prefix = edit(receipt, "recording", **{step: {field: value}})
    reject_only(tmp_path, receipt, f"{prefix}{step}.invalid_{field}")


@pytest.mark.parametrize("scenario", [name for name in SCENARIOS if len(voice.MEDIA_SCENARIOS[name]) > 1])
def test_reversed_event_order(tmp_path, receipt, scenario):
    row, prefix = find(receipt, scenario)
    first, second = list(row["events"].values())[:2]
    first["occurred_at"], second["occurred_at"] = second["occurred_at"], first["occurred_at"]
    reject_only(tmp_path, receipt, prefix + "invalid_event_order")


def test_equal_event_time_is_not_reversed(tmp_path, receipt):
    events = find(receipt, "dialogue")[0]["events"]
    events["second_input"]["occurred_at"] = events["first_reply"]["occurred_at"]
    accept(tmp_path, receipt)


@pytest.mark.parametrize("scenario", ["dialogue", "permission"])
@pytest.mark.parametrize("field,value", [
    ("tenant_id", "tenant-b"), ("session_id", token()), ("case_id", token()), ("link_status", "UNVERIFIED"),
    ("subject_id", "0912345678"), ("identity_grant_id", None), ("simulated", True),
])
def test_authorization_scope(tmp_path, receipt, scenario, field, value):
    row, prefix = find(receipt, scenario)
    row["authorization"][field] = value
    reject_only(tmp_path, receipt, prefix + "invalid_authorization")


@pytest.mark.parametrize("scenario,status", [("handback", "REVOKED"), ("permission", "VERIFIED")])
def test_authorization_state_must_match_scenario(tmp_path, receipt, scenario, status):
    row, prefix = find(receipt, scenario)
    row["authorization"]["link_status"] = status
    reject_only(tmp_path, receipt, prefix + "invalid_authorization")


@pytest.mark.parametrize("scenario,field,value", [
    ("dialogue", "checked_at", "2026-12-22T01:00:11Z"), ("dialogue", "checked_at", "2026-12-22T00:49:59Z"),
    ("dialogue", "checked_at", "2026-12-22T01:00:05"), ("dialogue", "expires_at", "2026-12-22T01:00:13Z"),
    ("dialogue", "challenge_expiry", "2026-12-22T00:50:00Z"), ("dialogue", "verified_at", None),
    ("dialogue", "revoked_at", "2026-12-22T00:59:00Z"), ("permission", "revoked_at", None),
    ("permission", "revoked_at", "2026-12-22T01:00:06Z"), ("permission", "revoked_at", "2026-12-22T00:49:00Z"),
])
def test_authorization_time(tmp_path, receipt, scenario, field, value):
    row, prefix = find(receipt, scenario)
    row["authorization"][field] = value
    reject_only(tmp_path, receipt, prefix + "invalid_authorization_time")


@pytest.mark.parametrize("revoked_at", ["2026-12-22T01:00:00Z", "2026-12-22T01:59:00Z"])
def test_event_after_identity_revocation(tmp_path, receipt, revoked_at):
    denied = find(receipt, "permission")[0]
    row, prefix = find(receipt, "dialogue")
    denied["session_id"] = denied["authorization"]["session_id"] = row["session_id"]
    denied["authorization"].update(identity_grant_id=row["authorization"]["identity_grant_id"],
                                   revoked_at=revoked_at, checked_at="2026-12-22T02:00:00Z")
    denied["events"]["rejected"]["occurred_at"] = "2026-12-22T02:00:01Z"
    if revoked_at.startswith("2026-12-22T01:00"):
        reject_only(tmp_path, receipt, prefix + "event_after_revocation")
    else:
        accept(tmp_path, receipt)


@pytest.mark.parametrize("fields", [dict(write_dispatch_count=1), dict(error=None), dict(tool="quote.lookup")])
def test_revoked_identity_must_be_rejected(tmp_path, receipt, fields):
    prefix = edit(receipt, "permission", rejected=fields)
    reject_only(tmp_path, receipt, f"{prefix}rejected.invalid_{next(iter(fields))}")


def replace_ref(receipt, scenario, old, new):
    """整筆同步換號，使情境內引用仍一致，只留下跨情境重用。"""
    row, prefix = find(receipt, scenario)
    receipt["media_scenarios"][receipt["media_scenarios"].index(row)] = json.loads(json.dumps(row).replace(old, new))
    return prefix


@pytest.mark.parametrize("scenario,step,field", [
    (name, step, field) for name, step in STEPS
    for field, rule in (voice.MEDIA_SCENARIOS[name][step] | {"event_id": voice.NEW}).items() if rule == voice.NEW
])
def test_reused_identifier(receipt, scenario, step, field):
    """每個新識別碼都不得沿用另一來源的事件識別碼。"""
    borrowed = find(receipt, "dialogue", "webrtc")[0]["events"]["first_input"]["event_id"]
    prefix = replace_ref(receipt, scenario, find(receipt, scenario)[0]["events"][step][field], borrowed)
    issues = voice.check_native_media(receipt, receipt["refs"], False)
    assert any(issue.endswith(".reused_ref") for issue in issues), (prefix, issues)


@pytest.mark.parametrize("name", ["receipt_ref", "session_id", "subject", "grant", "business_key", "source", "event"])
def test_reused_scenario_identity(tmp_path, receipt, name):
    donor = find(receipt, "reconnect")[0]
    row, _ = find(receipt, "reconnect", "webrtc")
    if name in ("receipt_ref", "session_id"):
        old, new = row[name], donor[name]
    elif name == "subject":
        old, new = row["authorization"]["subject_id"], donor["case_id"]
    elif name == "grant":
        old, new = row["authorization"]["identity_grant_id"], donor["authorization"]["identity_grant_id"]
    elif name == "business_key":
        old, new = (r["events"]["original"]["business_key"] for r in (row, donor))
    elif name == "source":
        old, new = row["receipt_ref"], receipt["refs"]["phone"]
    else:
        old, new = row["events"]["lookup"]["receipt_id"], row["events"]["resumed"]["event_id"]
    index = receipt["media_scenarios"].index(row)
    receipt["media_scenarios"][index] = json.loads(json.dumps(row).replace(old, new))
    reject_only(tmp_path, receipt, f"media_scenarios[{index}].reused_ref")


def test_human_and_ai_share_no_identity(tmp_path, receipt):
    claim = find(receipt, "transfer_connected")[0]["events"]["claim"]
    text = json.dumps(receipt).replace(claim["prior_ai_ref"], claim["actor_id"])
    reject(tmp_path, json.loads(text), "media_scenarios[5].reused_ref")
