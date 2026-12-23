"""只在 tmp_path 建立合成資料。實測格式正例也不代表有供應商操作。"""
from itertools import combinations
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from connectors.ragflow.pin import RAGFLOW_V1_1_0_PIN
from scripts import full_v1_evidence as shared
from scripts.ragflow_holdout import build_synthetic_holdout, evaluate_holdout
from scripts import verify_travel_voice as voice

# 淺層檢出也一定有 HEAD，不依賴特定歷史提交。
SHA = subprocess.run(["git", "rev-parse", "HEAD"], cwd=shared.ROOT, check=True, capture_output=True,
                     text=True).stdout.strip()
KEYS = ("operational_acceptance_sha", "real_channels", "native_voice_media",
        "ragflow_measurements", "design_and_devices", "release_matrix", "canary_recovery")
MEDIA_CLAIMS = {"phone": "sip_pbx", "webrtc": "webrtc"}
CASES = tuple(f"UCV-AT-{n:03}" for n in range(1, 13))


def write(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")


def continuation_events(links, refs, simulated):
    def token():
        return str(uuid4())

    refs.update({name: token() for name in voice.UCV_REFS})
    common = dict(links, schema_version="1.1", subject_id=token(), resource_id=token(),
                  purpose="BOOK", demand_revision=3, visibility="traveler_visible", retention="RETAINED")

    def source(channel, role, sequence, **fields):
        event = dict(common, channel=channel, channel_session_id=token(), event_id=token(),
                     owner_epoch=1, conversation_id=token(), channel_identity_id=token(),
                     identity_grant=token(), link_revision=2, sequence=sequence, event_type=role, **fields)
        proof = token()
        event["identity_link"] = dict(
            {k: event[k] for k in voice.LINK_BINDING}, revision=2, status="VERIFIED", revoked_at=None,
            link_id=token(), challenge_id=token(), method="OTP", evidence_ref=proof, proof_id=proof,
            issued_at="2026-12-20T08:00:00Z", verified_at="2026-12-20T08:01:00Z",
            challenge_expiry="2026-12-20T08:05:00Z", expires_at="2026-12-20T09:00:00Z")
        return event

    line = source("line", "INBOUND_MESSAGE", 2, confirmed=True, demand_ref=token())
    call = source("phone", "TRANSCRIPT", 5, media_source="fixture" if simulated else "pstn",
                  voice_status="ACTIVE", session_status="ACTIVE", owner_id=token(),
                  provider_receipt_ref=refs["provider_receipt"])
    reply = dict({k: call[k] for k in (*voice.EVENT_FIELDS, *voice.CONTINUATION_SCOPE, "media_source")},
                 owner_id=call["owner_id"], lease_expires_at="2026-12-20T09:10:00Z",
                 read_at="2026-12-20T08:15:00Z", owner_state="AI_ACTIVE", thread_revision=5,
                 causation_id=call["event_id"], latest_events=[line["event_id"], call["event_id"]],
                 used_demand_ref=line["demand_ref"], asked_again=False, api_log_ref=refs["api_log"],
                 negative_result_ref=refs["negative_result"])
    reply.update(event_type="AI_RESPONSE", event_id=token(), sequence=6)
    return [line, call, reply]


def reschedule_events(links, refs, simulated):
    def token():
        return str(uuid4())

    refs.update({name: token() for name in voice.UCV_REFS})
    scope = dict(links, schema_version="1.1", subject_id=token(), purpose="BOOK",
                 resource_id=links["case_id"], owner_revision=0)
    phone = dict(scope, channel="phone", channel_session_id=token(), owner_epoch=1,
                 media_source="fixture" if simulated else "pstn", demand_revision=3,
                 service_date_ref=token())
    line = dict(scope, channel="line", channel_session_id=token(), owner_epoch=2,
                demand_revision=4, service_date_ref=token())

    def proposal(digest):
        return dict(proposal_id=token(), proposal_revision=1, request_hash=digest * 64,
                    work_id=token(), work_revision=3, quote_id=token(), quote_revision=1,
                    expires_at="2026-12-25T00:00:00Z", total_currency="TWD",
                    total_currency_scale_ref="twd-v1", total_amount_minor_units="248000",
                    price_read_ref=token(), source_id=source, source_revision="rate-1")

    def confirmation(quote, method, digest):
        evidence = token()
        return dict(method=method, purpose="BOOKING_QUOTE_CONSENT", response="EXPLICIT_ACCEPT",
                    target_type="QUOTE", target_id=quote["quote_id"], target_revision=1,
                    target_hash=digest * 64, confirmation_nonce_id=evidence, evidence_ref=evidence,
                    decision_id=token())

    source, attempt = token(), token()
    old, new = proposal("a"), proposal("b")
    spoken = dict(confirmation(old, "VOICE_CONFIRMATION", "c"), readback_hash="c" * 64)
    text = confirmation(new, "TEXT_CONFIRMATION", "d")
    quoted, changed, repriced, order = token(), token(), token(), token()
    operation = dict(line, operation="book", business_key="booking.create:" + new["quote_id"],
                     task_id=refs["operation_receipt"], order_id=order,
                     confirmation_ref=text["evidence_ref"], decision_id=text["decision_id"],
                     target_hash=text["target_hash"], proposal_event_id=repriced,
                     **{k: new[k] for k in ("proposal_id", "proposal_revision", "request_hash",
                                            "work_id", "work_revision", "quote_id", "quote_revision")})
    return [
        dict(phone, event_id=quoted, event_type="phone_quote", sequence=1,
             proposal=old, confirmation=spoken),
        dict(line, event_id=changed, event_type="date_change", sequence=2,
             quote_event_id=quoted, prior_demand_revision=3, prior_service_date_ref=phone["service_date_ref"],
             invalidated=dict(proposal_id=old["proposal_id"], proposal_revision=old["proposal_revision"],
                              request_hash=old["request_hash"], quote_id=old["quote_id"], work_id=old["work_id"],
                              session_id=phone["channel_session_id"], owner_revision=phone["owner_revision"],
                              work_revision=old["work_revision"], decision_id=spoken["decision_id"], turn_id=spoken["evidence_ref"],
                              target_hash=spoken["target_hash"], turn_status="SUPERSEDED",
                              booking_confirmation=None, negative_result_ref=refs["negative_result"])),
        dict(line, event_id=new["price_read_ref"], event_type="read_offer", sequence=3,
             account_id=token(), observed_at="2026-12-22T02:00:00Z", usage="ACTIVE",
             change_event_id=changed, api_log_ref=refs["api_log"], purpose_of_read="PRICE",
             **{k: new[k] for k in ("source_id", "source_revision", "total_currency",
                                    "total_currency_scale_ref", "total_amount_minor_units")}),
        dict(line, event_id=repriced, event_type="line_quote", sequence=4,
             proposal=new, confirmation=text),
        dict(operation, event_id=refs["operation_receipt"], event_type="accepted", sequence=5,
             status="ACCEPTED", evidence_ref=attempt),
        dict(operation, event_id=attempt, event_type="result", sequence=6,
             status="SUCCEEDED", evidence_ref=refs["provider_receipt"],
             worker_log_ref=refs["worker_log"], booking_calls=1, orders_created=1),
    ]


def takeover_events(links, refs, simulated):
    phone = dict(links, channel="phone", channel_session_id="voice", transfer_id="transfer-a",
                 media_source="fixture" if simulated else "pstn")
    text = dict(links, channel="line", channel_session_id="text", transfer_id="transfer-a",
                owner_epoch=1, reply_owner_epoch=4, actor_id="staff-a")
    ai = dict(phone, owner_epoch=0, reply_owner_epoch=1, owner_revision=0,
              actor_id="assistant-a", response_id="response-a")
    fenced = dict(ai, takeover_event_id="taken", current_owner_epoch=1,
                  status="diagnostic", code="stale_owner_epoch_fenced", dispatched=False,
                  worker_log_ref=refs["worker_log"], negative_result_ref=refs["negative_result"])
    counts = dict(response_id=ai["response_id"], operation_ref=links["operation_ref"],
                  reply_calls=0, operation_calls=0)
    operation = dict(call_id="call-a", business_operation_key="travel:late:1")
    return [
        dict(ai, event_type="response_started", event_id="started", sequence=1,
             state="AI_ACTIVE", status="ok"),
        dict(phone, event_type="transfer_result", event_id="bridge", sequence=2,
             state="BRIDGED_CONNECTED", owner_epoch_before=0, owner_epoch=1,
             reply_owner_epoch=3, owner_revision=0, connected_evidence_ref=refs["provider_receipt"]),
        dict(text, event_type="CLAIM", event_id="claimed", sequence=3, expected_epoch=3,
             owner_revision=0, source="INBOX", outcome="CLAIMED", state="HUMAN_ACTIVE",
             accepted_evidence_ref="accepted", connected_evidence_ref=refs["provider_receipt"]),
        dict(text, event_type="TAKEOVER", event_id="taken", sequence=4, mode="HUMAN",
             owner_revision=1, claim_event_id="claimed"),
        dict(fenced, event_type="audio_output", event_id="late-audio", sequence=5,
             playback_allowed=False, worker_snapshot=dict(counts, event_id="late-audio")),
        dict(fenced, event_type="tool_proposal", event_id="late-tool", sequence=6,
             side_effect="MUTATE", **operation,
             worker_snapshot=dict(counts, event_id="late-tool", **operation),
             operation_receipt_ref=refs["operation_receipt"]),
    ]


def channel_operations(refs, binding):
    # 不連線供應商。各來源只取一或兩種操作，不補成來源與情境的全組合。
    def token():
        return str(uuid4())

    refs.update({name: token() for name in voice.REQUIRED_REFS["real_channels"]})
    accounts = {source: token() for source in voice.CHANNEL_OPERATIONS}

    def result(status, **fields):
        return dict(status=status, evidence_refs=[token()], observed_at="2026-12-22T02:00:00Z", **fields)

    def succeeded():
        return result("SUCCEEDED", external_reference=token())

    def failed(code, retryable=False):
        return result("FAILED", code=code, retryable=retryable, side_effect_disposition="NOT_APPLIED",
                      compensation_ref=None)

    def step(source, scenario, operation, outcome, count, key=None):
        return dict({k: binding[k] for k in voice.CHANNEL_BINDING}, receipt_ref=token(), source=source,
                    source_ref=refs[source], scenario=scenario, operation=operation,
                    account_id=accounts[source], business_key=key and f"{key}:{token()}",
                    request_hash=key and "e" * 64, dispatch_count=count, result=outcome,
                    authorization=dict(authorization_ref=token(), evidence_ref=refs["authorization"],
                                       source=source, account_id=accounts[source], operation=operation,
                                       tenant_id=binding["tenant_id"], environment=binding["environment"],
                                       state="ACTIVE", checked_at="2026-12-22T01:59:00Z", revoked_at=None))

    refund = step("payment", "refund", "aftercare.refund", dict(
        status="UNKNOWN", external_reference=None, reconciliation_token=token(), reason_code="RESPONSE_LOST",
        dispatch_evidence_ref=token(), observed_at="2026-12-22T02:00:00Z"), 1, "aftercare")
    lookup = step("payment", "refund_lookup", "receipt.lookup", succeeded(), 0, "aftercare")
    lookup.update({k: refund[k] for k in ("business_key", "request_hash")},
                  original_receipt_ref=refund["receipt_ref"])
    lookup["result"]["observed_at"] = "2026-12-22T02:05:00Z"
    revoked = step("web", "revoked", "aftercare.cancel", failed("AUTHORIZATION_REVOKED"), 0, "aftercare")
    revoked["authorization"].update(state="REVOKED", revoked_at="2026-12-22T01:58:00Z")
    partial = dict(status="PARTIAL", completed=[dict(item_ref=token(), result=succeeded())],
                   incomplete=[dict(item_ref=token(), result=failed("CAPABILITY_UNAVAILABLE"))])
    return dict(ota=dict(applicable=False, reason_ref=token()), operations=[
        step("line", "quote", "quote.lookup", succeeded(), 0),
        step("web", "book", "book", succeeded(), 1, "booking.create"),
        step("email", "reschedule", "aftercare.reschedule", succeeded(), 1, "aftercare"),
        step("line", "cancel", "aftercare.cancel", succeeded(), 1, "aftercare"),
        refund, lookup, revoked,
        step("notification", "rate_limited", "notification.send", failed("RATE_LIMITED", True), 0,
             "notification.send"),
        step("pms", "partial", "book", partial, 1, "booking.create"),
    ])


def native_media(refs, binding, simulated):
    # 只組出申報格式，不撥號。真人接通與交還同屬一通，其餘情境各用一通。
    def token():
        return str(uuid4())

    refs.update({name: token() for name in voice.REQUIRED_REFS["native_voice_media"]}, gateway_sha="b" * 40)
    common = {k: binding[k] for k in voice.CHANNEL_BINDING}
    people = dict(thread_id=token(), case_id=token())
    subject, staff, assistant = token(), token(), token()
    notice, queue = "travel:" + token(), "travel:" + token()
    rows = []
    for source, transport in (("phone", "PBX_ARI_EXTERNAL_MEDIA"), ("webrtc", "WEBRTC")):
        def scenario(name, start, session=None, withdrawn=False, **events):
            session = session or dict(session_id=token(), grant=token())
            for second, event in enumerate(events.values()):
                event.update(event_id=event.get("event_id") or token(),
                             occurred_at=f"2026-12-22T0{start}:00:{second + 10}Z")
            rows.append(dict(
                common, **people, session_id=session["session_id"], gateway_sha=refs["gateway_sha"],
                receipt_ref=token(), source=source, source_ref=refs[source], scenario=name,
                evidence_ref=refs[voice.MEDIA_EVIDENCE.get(name, source)], catalog_id="travel",
                transport=transport, media_source="fixture" if simulated else MEDIA_CLAIMS[source],
                verification_tier="LOOPBACK_SIMULATION" if simulated else "REAL_MEDIA_CARRIER",
                authorization=dict(
                    tenant_id=binding["tenant_id"], session_id=session["session_id"], case_id=people["case_id"],
                    identity_grant_id=session["grant"], subject_id=subject,
                    link_status="REVOKED" if withdrawn else "VERIFIED",
                    verified_at="2026-12-22T00:50:00Z", challenge_expiry="2026-12-22T00:55:00Z",
                    expires_at="2026-12-22T09:00:00Z", checked_at=f"2026-12-22T0{start}:00:05Z",
                    revoked_at=f"2026-12-22T0{start}:00:00Z" if withdrawn else None),
                events=events))

        def step(kind, epoch=1, generation=1, **fields):
            return dict(fields, kind=kind, owner_epoch=epoch, generation=generation)

        def heard(demand=1, **versions):
            return step("input_transcript", item_id=token(), turn_id=token(), status="FINAL",
                        demand_revision=demand, **versions)

        def played(playback=1):
            return step("playback_confirmed", response_id=token(), playback_generation=playback,
                        confirmed_audio_ms=900, outcome="completed")

        scenario("dialogue", 1, first_input=heard(), first_reply=played(), second_input=heard(), second_reply=played())
        cancelled = token()
        scenario(
            "barge_in", 1, playing=step("response_started", response_id=cancelled, playback_generation=1),
            interrupted=step("barge_in_truncated", previous_response_id=cancelled, previous_generation=1, new_generation=2),
            corrected=step("CORRECTED", prior_demand_revision=1, demand_revision=2),
            corrected_input=heard(2), reply=played(2))
        asked = heard()
        scenario(
            "tool_result", 1, input=asked,
            result=step("tool_proposal", call_id=token(), item_id=asked["item_id"], turn_id=asked["turn_id"],
                        tool="quote.lookup", outcome="ok", operation_ref=None, receipt_id=None), reply=played())
        operation = dict(task_id=token(), business_key="booking.create:" + token(), request_hash="c" * 64)
        original, again = token(), heard(generation=2)
        scenario(
            "reconnect", 1,
            original=step("tool_proposal", **operation, call_id=token(), item_id=token(), turn_id=token(),
                          tool="booking.propose", status="UNKNOWN", outcome="unknown", receipt_id=original,
                          operation_ref=original),
            disconnected=step("disconnected", write_dispatch_count=1),
            resumed=step("reconnected", generation=2, challenge_id=token()), lookup_input=again,
            lookup=step("tool_proposal", generation=2, **operation, call_id=token(), item_id=again["item_id"],
                        turn_id=again["turn_id"], tool="receipt.lookup", status="SUCCEEDED", outcome="ok",
                        receipt_id=token(), operation_ref=None, original_receipt_ref=original,
                        write_dispatch_count=1))
        missed = token()
        scenario(
            "transfer_no_agent", 1,
            requested=step("transfer_requested", transfer_id=missed, target_queue=queue, state="REQUESTED"),
            failed=step("transfer_failed_no_agent", transfer_id=missed, local_transfer_id=token(),
                        state="FAILED_NO_AGENT", connected_evidence_ref=None, followup_preserved=True,
                        reason="TRANSFER_FAILED"))
        call = dict(session_id=token(), grant=token())
        remote, local, bridge, claimed, resumed = (token() for _ in range(5))
        scenario(
            "transfer_connected", 1, call,
            requested=step("transfer_requested", transfer_id=remote, target_queue=queue, state="REQUESTED"),
            ringing=step("transfer_ringing", transfer_id=remote, state="RINGING", connected_evidence_ref=None),
            connected=step("transfer_bridged_connected", 2, transfer_id=remote, local_transfer_id=local,
                           state="BRIDGED_CONNECTED", connected_evidence_ref=bridge, followup_preserved=False,
                           ownership="TRANSFERRED"),
            claim=dict(kind="CLAIM", event_id=claimed, local_transfer_id=local, reply_owner_epoch=3, source="PBX",
                       outcome="BRIDGED", state="HUMAN_ACTIVE", actor_id=staff, prior_ai_ref=assistant,
                       accepted_evidence_ref=token(), connected_evidence_ref=bridge))
        scenario(
            "handback", 2, call,
            returned=dict(kind="RETURN", local_transfer_id=local, reply_owner_epoch=4, state="AI_RESUME_PENDING",
                          actor_id=staff, claim_event_id=claimed, connected_evidence_ref=bridge),
            resumed=dict(kind="RESUME", event_id=resumed, local_transfer_id=local, reply_owner_epoch=5,
                         state="AI_ACTIVE", actor_id=assistant),
            released=step("human_owner_released", 3, transfer_id=remote, human_actor_ref=staff,
                          refreshed_state_ref=resumed))
        consent = token()
        denied = dict(kind="timeline_projection", consent_id=consent, playable=False, audio_ref=None)
        scenario(
            "recording", 1,
            notice=dict(kind="NOTICE_GIVEN", consent_id=consent, notice_ref=notice, notice_played_evidence_ref=token(),
                        recording_status="NOTICE_GIVEN", recording_active=False),
            granted=dict(kind="GRANTED", consent_id=consent, channel_proof="DTMF", policy_permitted=True,
                         recording_status="RECORDING", recording_active=True, manifest_ref=token()),
            audio_denied=dict(denied, recording_status="RECORDING", consent_revoked=False, viewer_kind="EMPLOYEE",
                              can_play_audio=False, access_status="DENIED"),
            revoked=dict(kind="REVOKED", consent_id=consent, recording_status="REDACTED", recording_active=False,
                         manifest_ref=None, live_voice_allowed=True),
            audio_revoked=dict(denied, recording_status="REDACTED", recording_active=False, consent_revoked=True,
                               access_status="REDACTED"))
        scenario("permission", 1, withdrawn=True, rejected=step(
            "tool_proposal", call_id=token(), tool="booking.propose", error="PermissionError", write_dispatch_count=0))
    return rows


def design_and_devices(refs, binding, simulated):
    # 只組出申報格式，沒有設計成果或實機操作。
    refs.update({name: str(uuid4()) for name in voice.REQUIRED_REFS["design_and_devices"]})
    common = {k: binding[k] for k in voice.CHANNEL_BINDING}
    baseline = voice.design.load_baseline()
    version = dict(source_commit="e" * 40, spec_version=baseline.spec_version,
                   sample_data_version="sample-1", produced_date="2026-12-20")

    def items(names):
        return [dict(id=name, status="covered", review_status="reviewed", deliverable_ids=["design-a"],
                     states_covered=["normal", "exception"]) for name in names]

    receipt = dict(
        version, delivery_state="complete", synthetic=simulated,
        tool=dict(name="synthetic-tool", version="1.0", version_available=True),
        viewports=dict(desktop=dict(width=1440, height=900), narrow=dict(width=390, height=844),
                       reflow_rules=["single column"]),
        differences=["none"], changes_this_round=["first round"],
        review=dict(status="reviewed", reviewer=str(uuid4()), reviewed_date="2026-12-21",
                    actual_scope="all requirements", conclusion="accepted"),
        deliverables=[dict(version, id="design-a", title="synthetic design", kind="external_link",
                           url="https://example.invalid/design", access_conditions="project members",
                           states=["normal", "exception"],
                           requirements=[*baseline.ui_ids, *baseline.journey_ids])],
        requirements=dict(ui=items(baseline.ui_ids), journeys=items(baseline.journey_ids)))
    return dict(
        design_review=dict(common, review_ref=refs["design_review"], journeys_ref=refs["journeys"],
                           receipt=receipt),
        device_operations=[
            dict(common, operation=operation, evidence_ref=refs[operation], external_evidence=evidence,
                 device_environment="simulation" if simulated else "device_test",
                 device_source="fixture" if simulated else "physical device", result="passed")
            for operation, evidence in voice.DEVICE_OPERATIONS.items()])


def component_versions(refs, binding):
    refs.update({name: str(uuid4()) for name in voice.REQUIRED_REFS["operational_acceptance_sha"]})
    baseline = voice.candidate_baseline(SHA)
    versions = dict(migration=baseline.migration, db=baseline.migration, media="b" * 40,
                    model="model-2026-11-01", provider="line-messaging-api-v2", runtime="python-3.12.3",
                    ragflow=baseline.engine_image_digest)
    return [dict({k: binding[k] for k in voice.CHANNEL_BINDING}, component=name, evidence_ref=refs[name],
                 version=versions.get(name, SHA), result="passed")
            for name in voice.REQUIRED_REFS["operational_acceptance_sha"]]


def release_items(refs, binding):
    refs.update({name: str(uuid4()) for name in voice.RELEASE_ITEMS.values()})
    return [dict({k: binding[k] for k in voice.CHANNEL_BINDING}, item=item, layer=binding["environment"],
                 evidence_ref=refs[group], receipt_ref=str(uuid4()), result="passed",
                 checked_count=1, violation_count=0)
            for item, group in voice.RELEASE_ITEMS.items()]


def rollout_steps(refs, binding):
    refs.update({name: str(uuid4()) for name in voice.REQUIRED_REFS["canary_recovery"]})
    policies = dict(approval="v0", owner="v1", monitoring="v1", rollback="v3", reenable="v4")
    return [dict({k: binding[k] for k in voice.CHANNEL_BINDING}, channel="LINE", step=step, mode=mode,
                 policy_version=policies.get(step, "v2"), occurred_at=f"2026-12-22T0{hour}:00:00Z",
                 approval_ref=refs["approval"], evidence_ref=refs[step],
                 observed={**dict.fromkeys(counts, 1), **fixed}, result="passed")
            for hour, (step, (mode, counts, fixed)) in enumerate(voice.ROLLOUT_STEPS.items())]


# 只供測試比對，不是採用的門檻。
THRESHOLDS = dict(min_recall_at_k={"3": 0.8}, min_precision_at_k={"1": 0.8}, min_ndcg_at_k={"3": 0.8},
                  min_mrr=0.8, min_citation_correctness=0.8, min_abstention_rate=0.8,
                  min_conflict_detection_rate=0.8, max_p95_latency_ms=1000, max_index_lag_p95_ms=5000,
                  max_cost_per_1k_queries_usd=10)


def holdout_report(refs, run_id, simulated):
    # 僅在測試中模擬供應商申報格式，兩條路徑都使用正式離線計分器。
    annotations, observations = build_synthetic_holdout()
    observations["run_id"] = run_id
    if not simulated:
        annotations.update(source_kind="human_labeled", dataset_id="dataset-a")
        observations.update(source_kind="recorded_ragflow", engine=dict(
            release=RAGFLOW_V1_1_0_PIN.release, image_digest=RAGFLOW_V1_1_0_PIN.image_digest))
    report = evaluate_holdout(annotations, observations, thresholds=THRESHOLDS, require_pinned_engine=True)
    excerpt = {k: report[k] for k in ("schema_version", "data_source", "coverage", "thresholds", "gate",
                                      "isolation_metrics")}
    excerpt.update(holdout_ref=refs["holdout"], image_digest_ref=refs["image_digest"],
                   retrieval_metrics={k: report["retrieval_metrics"][k]
                                      for k in ("mrr", "recall_at_k", "precision_at_k", "ndcg_at_k")},
                   answer_metrics=report["answer_metrics"],
                   telemetry_metrics={k: report["telemetry_metrics"][k]
                                      for k in ("query_latency_ms", "cost_per_1k_queries",
                                                "index_update_lag_ms", "resources")})
    refs.update({k: voice.holdout_measurement_ref(k, excerpt) for k in voice.HOLDOUT_MEASUREMENTS})
    return excerpt


def ragflow_adoption(refs, binding):
    # 只組出申報格式，沒有執行演練，也沒有採用決定。
    refs.update({name: str(uuid4()) for name in (*voice.RAGFLOW_DRILLS, "adoption_review")})
    common = {k: binding[k] for k in voice.CHANNEL_BINDING}
    observed = dict(update=dict(previous_revision=1, current_revision=2, cited_revision=2, superseded_hits=0),
                    withdrawal=dict(withdrawn_hits=0), outage=dict(status="UNKNOWN", fallback_used=False),
                    restore=dict(expected_documents=12, restored_documents=12, cross_tenant_hits=0))
    return dict(
        ragflow_drills=[dict(common, drill=drill, evidence_ref=refs[drill], checked_count=3,
                             observed=observed[drill], result="passed") for drill in voice.RAGFLOW_DRILLS],
        adoption_review=dict(common, evidence_ref=refs["adoption_review"], reviewer=str(uuid4()),
                             conclusion="accepted"))


def write_release_matrix(directory, matrix, rows, simulated):
    # 即使旅程為模擬，實機與供應商專列仍用獨立合成收據測試正式欄位。
    v1 = []
    for key, spec in matrix.items():
        if not key.startswith("V1-AT-"):
            continue
        case = f"tests/test_release.py::test_result[{key}]"
        binding = dict(id=key, candidate_sha=SHA, case=case, run_id="release-run",
                       environment="supplier_test", data_source="real_provider",
                       tenant_id="tenant-a", project="travel-ai-platform", entry="release")
        extra = {}
        if key in shared.DEVICE_EVIDENCE:
            binding.update(environment="device_test", data_source="physical device")
            extra["external_evidence"] = list(shared.DEVICE_EVIDENCE[key])
        elif key == "V1-AT-059":
            extra.update(account_scope="synthetic", operations=list(shared.EXTERNAL_OPERATIONS))
        elif simulated:
            binding.update(environment="simulation", data_source="fixture")
        v1.append(dict(**binding, expected=spec["expected"], observed="synthetic observation",
                       status="passed", receipt=f"{key}.json"))
        write(directory / f"{key}.json", dict(**binding, **extra, log=f"{case} PASSED"))
    write(directory / "v1.json", v1)
    write(directory / "ucv.json", [row for row in rows if row["id"] in CASES])


def bundle(directory, simulated=False):
    matrix = shared.read_matrix(require_index=True)
    rows = []
    for key in KEYS + CASES:
        case = f"tests/test_journey.py::test_result[{key}]"
        binding = dict(id=key, project="travel-ai-platform", candidate_sha=SHA,
                       tenant_id="tenant-a", run_id="run-1", case=case, entry="travel",
                       environment="simulation" if simulated else "supplier_test",
                       data_source="fixture" if simulated else "real_provider")
        rows.append(dict(**binding, receipt=f"{key}.json", status="passed",
                         expected=matrix[key]["expected"] if key in CASES else key,
                         observed="synthetic observation"))
        refs = {name: f"ref-{key}-{name}" for name in voice.REQUIRED_REFS.get(key, voice.UCV_REFS)}
        data = dict(**binding, refs=refs, log=f"{case} PASSED [100%]")
        if key == "release_matrix":
            refs.update(v1="v1.json", ucv="ucv.json")
            data["release_items"] = release_items(refs, binding)
        if key == "operational_acceptance_sha":
            data["component_versions"] = component_versions(refs, binding)
        if key == "real_channels":
            data["channel_operations"] = channel_operations(refs, binding)
        if key == "ragflow_measurements":
            data["holdout_report"] = holdout_report(refs, binding["run_id"], simulated)
            data.update(ragflow_adoption(refs, binding))
        if key == "design_and_devices":
            data.update(design_and_devices(refs, binding, simulated))
        if key == "canary_recovery":
            data["rollout_steps"] = rollout_steps(refs, binding)
            rows[-1]["deployment_inventory"] = dict(
                candidate_sha=SHA, tenant_id="tenant-a", environment=binding["environment"],
                assessment_id="window-1", channels=["phone", "line"])
            data.update(retirement_decision="REQUEST_REVIEW", assessment_id="window-1", snapshots=[
                dict(tenant_id="tenant-a", channel=channel, assessment_id="window-1",
                     traffic_source="RUNTIME", runtime_ref=f"trace-{channel}",
                     remaining_callers=0, calls=0, in_flight=0, pending=0, unknown=0,
                     writes_stopped=True, migration_verified=True, replay_verified=True,
                     rollback_verified=True)
                for channel in ("line", "phone")
            ])
        if key == "native_voice_media":
            data.update({f"{source}_source": "fixture" if simulated else claim
                         for source, claim in MEDIA_CLAIMS.items()},
                        media_scenarios=native_media(refs, binding, simulated))
        if key in CASES:
            links = dict(tenant_id="tenant-a", thread_id=f"thread-{key}",
                         case_id=f"case-{key}", operation_ref=f"op-{key}")
            data.update(links)
            data["events"] = [
                dict(**links, channel="line", channel_session_id="text", event_id="e1", owner_epoch=1),
                dict(**links, channel="phone", channel_session_id="voice", event_id="e2",
                     owner_epoch=2, media_source="fixture" if simulated else "pstn"),
            ]
        if key == "UCV-AT-001":
            data["events"] = continuation_events(links, refs, simulated)
        if key == "UCV-AT-002":
            line, phone = data["events"]
            phone.update(event_id="quoted", owner_epoch=1)
            line.update(event_id="queried", owner_epoch=2)
            phone["phone_quote"] = dict(
                proposal_id="proposal-a", proposal_revision=1, expires_at="2026-12-22T00:00:00Z",
                total_amount_minor_units="248000", total_currency="TWD",
                total_currency_scale_ref="twd-connector-v1", source_id="source-a",
                source_revision="rev-2", source_hash="d" * 64, citation="citation-a")
            line["line_query"] = dict(phone["phone_quote"], quote_event_id=phone["event_id"])
        if key == "UCV-AT-003":
            data["events"] = reschedule_events(links, refs, simulated)
        if key == "UCV-AT-004":
            refs.update({name: str(uuid4()) for name in voice.UCV_REFS})
            data["events"] = []
            for kind in ("PHONE", "EMAIL"):
                source, decision, contact = (str(uuid4()) for _ in range(3))
                refs[kind.lower() + "_decision"] = decision
                scope = dict(links, channel="line", channel_session_id=str(uuid4()), owner_epoch=1,
                             contact_kind=kind, source_event_id=source, subject_id=str(uuid4()),
                             conversation_id=str(uuid4()), channel_identity_id=str(uuid4()),
                             challenge_id=str(uuid4()))
                data["events"].extend([
                    dict(scope, event_type="contact_match", event_id=source,
                         contact_ref=contact, matched_contact_ref=contact),
                    dict(scope, event_type="identity_resolution", event_id=decision,
                         schema_version="1.1", challenge_state="ISSUED", verified_at=None,
                         evidence_ref=None, outcome="CREATED", continuation=None, identity_merged=False,
                         denials={k: "IdentityLinkDenied" for k in
                                  ("ORDER", "PAYMENT", "ADDRESS", "RECORDING", "INTERNAL_NOTE")},
                         private_order_disclosed=False, internal_data_disclosed=False,
                         negative_result_ref=refs["negative_result"]),
                ])
        if key == "UCV-AT-005":
            data["events"] = takeover_events(links, refs, simulated)
        if key == "UCV-AT-006":
            line, phone = data["events"]
            phone.update(event_id=refs["operation_receipt"], owner_epoch=1)
            line.update(owner_epoch=2)
            operation = dict(schema_version="1.1", work_id="work-a", task_id=phone["event_id"],
                             operation="book", business_key="booking:create:quote-a", request_hash="c" * 64,
                             proposal_id="proposal-a", proposal_revision=2)
            data["events"].append(dict(phone, schema_version="1.1", event_type="DISCONNECTED",
                                       sequence=4, event_id="disconnect", accepted_event_id=phone["event_id"]))
            phone.update(operation, event_type="TOOL_RECEIPT", sequence=3, status="ACCEPTED")
            line.update(operation, event_type="receipt.lookup", sequence=6, disconnected_event_id="disconnect",
                        original_receipt_ref=phone["event_id"], result_receipt_ref="attempt-a",
                        evidence_ref=refs["provider_receipt"], attempt_kind="RECONCILE",
                        status="SUCCEEDED", worker_log_ref=refs["worker_log"], booking_calls=1, refund_calls=0)
        if key == "UCV-AT-007":
            phone = dict(data["events"][1], transfer_id="handoff-a")
            data["events"] = [
                dict(phone, event_type="transfer_result", status="CONNECTED", owner_epoch_before=1,
                     provider_result_ref=refs["provider_receipt"], case_owner_revision=3,
                     owner_before_ref="desk-a", owner_after_ref="transfer:handoff-a"),
                dict(phone, event_type="VoiceTransferConnected", event_id="connected", schema_version="1",
                     aggregate_type="VoiceTransfer", aggregate_id="handoff-a", sequence=1,
                     correlation_id="voice", session_id="voice", case_owner_revision=3,
                     owner_revision=3, ownership="TRANSFERRED"),
                dict(phone, event_type="HUMAN_RESPONSE", event_id="reply", connected_event_id="connected",
                     owner_revision=4, reply_owner_epoch=7, checked_at="2026-12-21T12:00:00Z",
                     actor_kind="EMPLOYEE", actor_id="staff-a", visibility="traveler_visible"),
                dict(phone, event_type="OwnerLease", event_id="lease", connected_event_id="connected",
                     owner_revision=4, reply_owner_epoch=7, owner_id="staff-a", state="HUMAN_ACTIVE",
                     handoff_attempt_ref="handoff-a", accepted_evidence_ref="claim-a",
                     connected_evidence_ref=refs["provider_receipt"], expires_at="2026-12-21T12:01:00Z"),
            ]
        if key == "UCV-AT-008":
            phone = dict(data["events"][1], transfer_id="handoff-a", reply_owner_epoch=7)

            def step(role, sequence, **fields):
                return dict(phone, event_type=role, event_id=f"id-{role}", sequence=sequence) | fields

            reads = ("updates", "sources", "authorization", "work", "receipts")
            work = dict(work_id="work-a", work_revision=3, status="RUNNING")
            source = dict(source_id="source-a", source_revision="rev-2")
            data["events"] = [
                step("CLAIM", 1, state="HUMAN_ACTIVE", source="PBX", actor_id="staff-a",
                     outcome="BRIDGED", expires_at="2026-12-21T12:01:00Z",
                     prior_ai_ref="assistant-a", accepted_evidence_ref="claim-a",
                     connected_evidence_ref=refs["provider_receipt"]),
                step("HUMAN_RESPONSE", 2, actor_kind="EMPLOYEE", actor_id="staff-a", visibility="traveler_visible"),
                step("source_change", 3, **source, previous_revision="rev-1"),
                step("open_work", 4, **work),
                step("RETURN", 5, reply_owner_epoch=8, state="AI_RESUME_PENDING",
                     checked_at="2026-12-21T12:00:00Z", actor_id="staff-a", claim_event_id="id-CLAIM"),
                step("updates", 6, reply_owner_epoch=8, latest_event_id="id-HUMAN_RESPONSE"),
                step("sources", 7, reply_owner_epoch=8, **source, change_event_id="id-source_change"),
                step("authorization", 8, reply_owner_epoch=8, identity_grant_ref="grant-a"),
                step("work", 9, reply_owner_epoch=8, **work, work_event_id="id-open_work"),
                step("receipts", 10, reply_owner_epoch=8, receipt_ref=refs["operation_receipt"]),
                step("RESUME", 11, reply_owner_epoch=9, state="AI_ACTIVE", actor_id="assistant-a",
                     checked_at="2026-12-21T12:00:01Z", identity_grant_ref="grant-a",
                     return_event_id="id-RETURN", **{f"{name}_read": f"id-{name}" for name in reads}),
                step("human_owner_released", 12, owner_epoch=3, reply_owner_epoch=9,
                     refreshed_state_ref="id-RESUME", human_actor_ref="staff-a"),
            ]
        if key == "UCV-AT-009":
            refs["negative_result"] = str(uuid4())
            source = dict(data["events"][1], event_type="TRANSCRIPT", schema_version="1.1",
                          event_id=str(uuid4()), channel_session_id=str(uuid4()), sequence=1,
                          aggregate_version=1, visibility="restricted", retention="RETAINED",
                          content_ref=str(uuid4()))
            viewer = dict(tenant_id=source["tenant_id"], viewer_id=str(uuid4()), viewer_kind="EMPLOYEE",
                          can_read=True, revoked=False, expired=False, restricted=True,
                          can_view_transcript=True, can_play_audio=False, audio_access_purpose=None)
            recording = dict(tenant_id=source["tenant_id"], session_id=source["channel_session_id"],
                             event_id=source["event_id"], recording_status="RECORDING",
                             retention="RETAINED", policy_permitted=True, consent_valid=True)
            data["events"] = [
                source,
                dict(source, event_type="timeline_projection", event_id=refs["negative_result"],
                     transcript_event_id=source["event_id"], content_available=True, viewer=viewer,
                     recording_access=recording, audio=dict(access_status="DENIED", playable=False,
                                                           audio_ref=None)),
            ]
        if key == "UCV-AT-010":
            store, policy, source, citation = (str(uuid4()) for _ in range(4))
            for event, channel in zip(data["events"], ("LINE", "VOICE")):
                scope = dict(tenant_id=data["tenant_id"], store_id=store, channel=channel,
                             purpose="POLICY", visibility="traveler_visible")
                event["knowledge"] = dict(
                    schema_version="1.1", tenant_id=data["tenant_id"], status="FOUND",
                    tool="knowledge.search", policy_ref=policy, citation=citation, evidence_ref=str(uuid4()),
                    scope=dict(scope, actor_role="TRAVELER", predicate="transfer"),
                    mapping=dict(scope, schema_version="1.1", source_id=source,
                                 source_revision="rev-1", source_hash="d" * 64))
            transaction = dict(tenant_id=data["tenant_id"], predicate="availability",
                               route="CHECK_DESIGNATED_SOURCE", knowledge_status="UNKNOWN",
                               retrieval_calls=0, citations=[], api_log_ref=refs["api_log"])
            for tool, purpose in (("read_offer", "PRICE"), ("read_inventory", "INVENTORY")):
                transaction[tool] = dict(schema_version="1.0", tenant_id=data["tenant_id"],
                                         source_id=str(uuid4()), account_id=str(uuid4()), usage="ACTIVE",
                                         purpose=purpose, source_revision="rev-2", observed_at="2026-12-21T10:00:00Z")
            data["events"][0]["transaction"] = transaction
        if key == "UCV-AT-011":
            line = data["events"][0]
            web = dict(line, channel="web", channel_session_id="web", owner_epoch=2)
            source = dict(line, connector_account_id="account-a", producer="line-adapter",
                          source_event_id="source-a", raw_hash="a" * 64, inbox_event_id="inbox-a")
            ingress = dict(source, event_type="verified_ingress", acknowledged=True,
                           canonical_event_id="canonical")
            operation = dict(operation="book", business_key="booking:create:quote-a", request_hash="b" * 64)
            attempt = dict(web, schema_version="1.0", reply_event_id="reply", causation_id="reply",
                           correlation_id="correlation", attempt_id="attempt", retry_key="send-a",
                           payload_hash="c" * 64)
            data["events"] = [
                dict(ingress, event_id="delivery-a", outcome="CREATED"),
                dict(ingress, event_id="delivery-b", outcome="DUPLICATE"),
                dict(source, event_type="INBOUND_MESSAGE", event_id="canonical",
                     sequence=4, channel_sequence=2, aggregate_version=4),
                dict(web, **operation, event_type="cross_channel_replay", event_id="read",
                     canonical_event_id="canonical", sequence=4, original_receipt_ref=refs["operation_receipt"]),
                dict(line, **operation, event_type="TOOL_RECEIPT", event_id=refs["operation_receipt"],
                     causation_id="canonical", work_id="work-a", task_id=refs["operation_receipt"],
                     status="ACCEPTED", worker_log_ref=refs["worker_log"], operation_calls=1, reply_calls=1),
                dict(web, event_type="AI_RESPONSE", event_id="reply", causation_id=refs["operation_receipt"],
                     actor_kind="AI_AGENT", visibility="traveler_visible", correlation_id="correlation"),
                dict(attempt, event_type="Conversation.DeliveryAttemptStarted", event_id="started",
                     aggregate_type="CustomerReplyDispatch", aggregate_id="attempt"),
                dict(attempt, event_type="Conversation.DeliveryAttemptRecorded", event_id="attempt",
                     aggregate_type="CustomerReplyDelivery", aggregate_id="reply", status="DELIVERED",
                     provider_message_id=refs["provider_receipt"]),
            ]
        if key == "UCV-AT-012":
            target = str(uuid4())
            refs["negative_result"] = str(uuid4())
            for event, kind in zip(data["events"], ("Thread", "dataset")):
                event["event_id"] = refs[kind.lower() + "_denial"] = str(uuid4())
                event["read_access"] = dict(
                    tenant_id=data["tenant_id"], candidate_sha=data["candidate_sha"],
                    run_id=data["run_id"], environment=data["environment"],
                    resource_type=kind, target_tenant_ref=target, resource_ref=str(uuid4()),
                    negative_result_ref=refs["negative_result"], outcome="DENIED", leaked_records=0)
        write(directory / f"{key}.json", data)
    write_release_matrix(directory, matrix, rows, simulated)
    write(directory / "rows.json", rows)
    return directory / "rows.json"


def run(path, code, sha=SHA):
    before = {p: p.read_bytes() for p in path.parent.iterdir()}
    result = subprocess.run([sys.executable, str(Path(voice.__file__)), sha, str(path)],
                            cwd=path.parent, capture_output=True, text=True, check=False)
    assert result.returncode == code, result.stdout + result.stderr
    assert before == {p: p.read_bytes() for p in path.parent.iterdir()}
    if code == 2:
        return result.stderr
    report = json.loads(result.stdout)
    assert report["external_acceptance"] == "external_pending"
    assert "synthetic observation" not in result.stdout
    assert "PASSED" not in result.stdout
    return report


@pytest.mark.parametrize("simulated", [False, True])
def test_structure_never_grants_acceptance(tmp_path, simulated):
    report = run(bundle(tmp_path, simulated), int(simulated))
    assert report["structure_complete"] and report["gaps"] == {}
    assert report["candidate_sha"] == report["tool_sha"] == SHA and type(report["tool_dirty"]) is bool
    assert report["mode"] == ("simulation" if simulated else "supplier_test_claim")


@pytest.mark.parametrize("key", KEYS + CASES)
def test_each_required_row(tmp_path, key):
    path = bundle(tmp_path)
    write(path, [row for row in json.loads(path.read_text()) if row["id"] != key])
    assert "missing_id" in run(path, 1)["gaps"][key]


@pytest.mark.parametrize("suffix", [".log", ".txt"])
def test_raw_receipt_preserves_other_gaps(tmp_path, suffix):
    path = bundle(tmp_path)
    rows = json.loads(path.read_text())
    rows = [row for row in rows if row["id"] != "UCV-AT-012"]
    row = next(row for row in rows if row["id"] == "UCV-AT-001")
    row.update(receipt=f"job{suffix}", run_attempt=1, job="validate")
    (tmp_path / row["receipt"]).write_text(
        "##[group]Run actions/checkout@v4\n"
        "[command]/usr/bin/git log -1 --format='%H'\n"
        f"'{SHA}'\n##[endgroup]\n{row['case']} PASSED [100%]\n",
        encoding="utf-8",
    )
    write(path, rows)
    report = run(path, 1)
    assert not report["structure_complete"]
    assert report["gaps"] == {
        "release_matrix": ["UCV-AT-001.journey_mismatch", "UCV-AT-012.journey_mismatch"],
        "UCV-AT-001": ["travel_json_receipt_required"],
        "UCV-AT-012": ["missing_id"],
    }
    assert len(report["structurally_valid"]) == 16


def test_missing_files_and_version(tmp_path):
    assert "rows.json" in run(tmp_path / "rows.json", 2)
    path = bundle(tmp_path)
    assert "SHA" in run(path, 2, SHA[:12])
    assert "無法讀取候選提交 " + "c" * 40 in run(path, 2, "c" * 40)
    (tmp_path / "UCV-AT-002.json").unlink()
    assert "receipt_missing" in run(path, 1)["gaps"]["UCV-AT-002"]


def test_receipts_for_another_version(tmp_path):
    path = bundle(tmp_path)
    for file in tmp_path.iterdir():
        file.write_text(file.read_text().replace(SHA, "c" * 40))
    assert len(run(path, 1)["gaps"]) == 19


@pytest.mark.parametrize(("field", "value", "issue"), [
    ("candidate_sha", "c" * 40, "receipt_sha_mismatch"),
    ("project", "drts-fleet-platform", "invalid_project"),
    ("tenant_id", "other", "tenant_id_mismatch"),
    ("environment", "simulation", "environment_mismatch"),
    ("data_source", "fixture", "data_source_mismatch"),
    ("id", "UCV-AT-007", "id_mismatch"),
    ("run_id", "other", "run_id_mismatch"),
    ("log", "tests/test_journey.py::test_result[UCV-AT-006] FAILED", "failed"),
    ("events", [], "missing_events"),
    ("refs", {}, "missing_ref_operation_receipt"),
])
def test_receipt_must_match_claim(tmp_path, field, value, issue):
    path = bundle(tmp_path)
    receipt = tmp_path / "UCV-AT-006.json"
    write(receipt, {**json.loads(receipt.read_text()), field: value})
    assert issue in run(path, 1)["gaps"]["UCV-AT-006"]


@pytest.mark.parametrize("field", ["tenant_id", "case_id", "thread_id", "operation_ref"])
def test_cross_channel_continuation(tmp_path, field):
    path = bundle(tmp_path)
    receipt = tmp_path / "UCV-AT-006.json"
    data = json.loads(receipt.read_text())
    data["events"][1][field] = "other"
    write(receipt, data)
    assert f"events[1].{field}_mismatch" in run(path, 1)["gaps"]["UCV-AT-006"]


@pytest.mark.parametrize("source", ["fixture", "SIP_TEST", "ARI loopback", "mock", "pstn fixture"])
def test_fake_media_even_with_real_provider_claim(tmp_path, source):
    path = bundle(tmp_path)
    native = tmp_path / "native_voice_media.json"
    write(native, {**json.loads(native.read_text()), "phone_source": source})
    receipt = tmp_path / "UCV-AT-001.json"
    data = json.loads(receipt.read_text())
    data["events"][1]["media_source"] = source
    write(receipt, data)
    gaps = run(path, 1)["gaps"]
    assert "invalid_phone_source" in gaps["native_voice_media"]
    assert "events[1].invalid_media_source" in gaps["UCV-AT-001"]


def test_duplicate_and_invalid_input(tmp_path):
    path = bundle(tmp_path)
    rows = json.loads(path.read_text())
    write(path, rows + [rows[0], {"id": "foreign"}])
    report = run(path, 1)
    assert report["invalid_rows"] == [21]
    assert "duplicate_id" in report["gaps"][KEYS[0]]
    path.write_text('[{"id":"x","id":"y"}]')
    assert "duplicate_json_field" in run(path, 2)


@pytest.mark.parametrize(("field", "value"), [
    ("media_source", "SIP_TEST"), ("simulated", True), ("source_project", "DRTS"),
])
def test_conflicting_provenance(tmp_path, field, value):
    path = bundle(tmp_path)
    receipt = tmp_path / "native_voice_media.json"
    write(receipt, {**json.loads(receipt.read_text()), field: value})
    assert "unexpected_field" in run(path, 1)["gaps"]["native_voice_media"]


@pytest.mark.parametrize(("field", "value", "issue"), [
    ("channel_session_id", "text", "invalid_channel_session_id"),
    ("event_id", "e1", "invalid_event_id"),
    ("channel", "web", "invalid_reconciliation_channel"),
    ("owner_epoch", True, "invalid_owner_epoch"),
])
def test_channel_event_integrity(tmp_path, field, value, issue):
    path = bundle(tmp_path)
    receipt = tmp_path / "UCV-AT-006.json"
    data = json.loads(receipt.read_text())
    data["events"][1][field] = value
    write(receipt, data)
    assert any(item.endswith(issue) for item in run(path, 1)["gaps"]["UCV-AT-006"])


def test_matching_foreign_claims_and_environment_drift(tmp_path):
    path = bundle(tmp_path)
    rows = json.loads(path.read_text())
    for row, changes in zip(rows[1:], [
        {"project": "drts-fleet-platform"}, {"environment": "production"},
        {"data_source": "fixture"}, {"tenant_id": "tenant-b"},
    ]):
        row.update(changes)
        receipt = tmp_path / row["receipt"]
        write(receipt, {**json.loads(receipt.read_text()), **changes})
    write(path, rows)
    gaps = run(path, 1)["gaps"]
    assert "invalid_project" in gaps["real_channels"]
    assert "invalid_environment" in gaps["native_voice_media"]
    assert "invalid_data_source" in gaps["ragflow_measurements"]
    assert "tenant_scope_mismatch" in gaps["design_and_devices"]


def test_missing_evidence_with_all_nineteen_rows_present(tmp_path):
    path = bundle(tmp_path)
    for key in KEYS:
        receipt = tmp_path / f"{key}.json"
        write(receipt, {**json.loads(receipt.read_text()), "refs": {}})
    report = run(path, 1)
    assert report["structurally_valid"] == list(CASES)
    assert set(report["gaps"]) == set(KEYS)
    for issues in report["gaps"].values():
        assert any(item.startswith("missing_ref_") for item in issues)


# 以下三份收據在修正前只核對引用非空。均為本機合成申報，不代表部署、發布或 canary 已執行。
SECTIONS = {"operational_acceptance_sha": ("component_versions", "component"),
            "release_matrix": ("release_items", "item"), "canary_recovery": ("rollout_steps", "step")}
ROWS = [(key, name) for key, names in (
    ("operational_acceptance_sha", voice.REQUIRED_REFS["operational_acceptance_sha"]),
    ("release_matrix", voice.RELEASE_ITEMS), ("canary_recovery", voice.ROLLOUT_STEPS)) for name in names]


def section_gaps(tmp_path, key, change):
    """改寫一份收據後回傳其缺件，確認其他收據不受影響。change 收到收據與以名稱索引的各列。"""
    path = bundle(tmp_path)
    receipt = tmp_path / f"{key}.json"
    data = json.loads(receipt.read_text())
    field, name = SECTIONS[key]
    change(data, {row[name]: row for row in data[field]})
    write(receipt, data)
    report = run(path, 1)
    assert not report["structure_complete"]
    assert set(report["gaps"]) == {key}
    return report["gaps"][key]


def position(key, name):
    return f"{SECTIONS[key][0]}[{[row[1] for row in ROWS if row[0] == key].index(name)}]."


@pytest.mark.parametrize("key", SECTIONS)
def test_section_refs_alone_are_insufficient(tmp_path, key):
    field, name = SECTIONS[key]

    def change(data, rows):
        del data[field]
        data["refs"].update({ref: "arbitrary" for ref in data["refs"] if ref not in ("v1", "ucv")})

    ref_issue = {"operational_acceptance_sha": "invalid_component_ref", "release_matrix": "invalid_release_ref",
                 "canary_recovery": "invalid_canary_ref"}[key]
    assert sorted(section_gaps(tmp_path, key, change)) == sorted(
        [ref_issue, *(f"missing_{name}_{row}" for owner, row in ROWS if owner == key)])


@pytest.mark.parametrize(("key", "name"), ROWS)
def test_missing_section_row(tmp_path, key, name):
    field, kind = SECTIONS[key]
    assert section_gaps(tmp_path, key, lambda data, rows: data[field].remove(rows[name])) == [
        f"missing_{kind}_{name}"]


@pytest.mark.parametrize(("key", "name"), [
    ("operational_acceptance_sha", "db"), ("release_matrix", "F07"), ("canary_recovery", "stop_writes")])
@pytest.mark.parametrize(("field", "value", "issue"), [
    ("candidate_sha", "c" * 40, "candidate_sha_mismatch"), ("tenant_id", "tenant-b", "tenant_id_mismatch"),
    ("environment", "production", "environment_mismatch"), ("run_id", "run-2", "run_id_mismatch"),
    ("data_source", "fixture", "data_source_mismatch"), ("evidence_ref", "arbitrary", "evidence_ref_mismatch"),
    ("result", "failed", "result_failed"), ("result", "not_run", "result_not_run"),
    ("result", "external_pending", "result_external_pending"), ("result", ["passed"], "invalid_result"),
    ("waived", True, "unexpected_field"),
])
def test_section_row_claim(tmp_path, key, name, field, value, issue):
    assert section_gaps(tmp_path, key, lambda data, rows: rows[name].update({field: value})) == [
        position(key, name) + issue]


@pytest.mark.parametrize("key", SECTIONS)
def test_duplicate_unknown_and_malformed_section_row(tmp_path, key):
    field, name = SECTIONS[key]
    size = sum(owner == key for owner, _ in ROWS)
    first = next(row for owner, row in ROWS if owner == key)

    def change(data, rows):
        data[field].extend([dict(rows[first]), dict(rows[first], **{name: "other"}), "row"])

    actual = section_gaps(tmp_path, key, change)
    assert {f"duplicate_{name}_{first}", f"{field}[{size + 1}].invalid_{name}",
            f"{field}[{size + 2}].invalid_{name}"} <= set(actual)


@pytest.mark.parametrize(("component", "version"), [
    ("migration", "0001_initial"), ("db", "0016_voice_transport"), ("media", "main"),
    ("ragflow", "sha256:" + "0" * 64), *((name, "c" * 40) for name in ("api", "worker", "ui", "ci", "channel_event",
                                                                     "operation_receipt", "negative_result")),
    ("api", SHA[:12]), ("model", "latest"), ("model", "model-2:latest"), ("provider", "stable"),
    ("runtime", "python"), ("runtime", ""), ("model", None), ("model", 3),
])
def test_component_version(tmp_path, component, version):
    key = "operational_acceptance_sha"
    assert section_gaps(tmp_path, key, lambda data, rows: rows[component].update(version=version)) == [
        position(key, component) + "invalid_version"]


def test_media_component_matches_native_gateway(tmp_path):
    key = "operational_acceptance_sha"
    assert section_gaps(tmp_path, key, lambda data, rows: rows["media"].update(version="d" * 40)) == [
        "media_gateway_mismatch"]


@pytest.mark.parametrize(("item", "field", "value", "issue"), [
    *(("F01", "layer", layer, "insufficient_layer_" + layer)
      for layer in ("not_run", "simulation", "database", "production")),
    ("ticket", "layer", "real", "invalid_layer"), ("UCV-11-12", "checked_count", 0, "invalid_checked_count"),
    ("UCV-11-12", "checked_count", True, "invalid_checked_count"),
    *((item, "violation_count", 1, "invalid_violation_count")
      for item in ("single_case", "single_submission", "human_takeover", "tenant_isolation")),
    ("tenant_isolation", "violation_count", None, "invalid_violation_count"),
    ("tenant_isolation", "violation_count", False, "invalid_violation_count"),
    ("agency", "receipt_ref", "arbitrary", "invalid_receipt_ref"),
])
def test_release_item(tmp_path, item, field, value, issue):
    key = "release_matrix"
    assert section_gaps(tmp_path, key, lambda data, rows: rows[item].update({field: value})) == [
        position(key, item) + issue]


def test_release_item_receipt_cannot_be_reused(tmp_path):
    key = "release_matrix"
    assert section_gaps(tmp_path, key, lambda data, rows: rows["F02"].update(
        receipt_ref=rows["F01"]["receipt_ref"])) == [position(key, "F02") + "reused_ref"]


@pytest.mark.parametrize(("step", "field", "value", "issue"), [
    ("owner", "mode", "DISABLED", "invalid_mode"), ("stop_writes", "mode", "ENABLED", "invalid_mode"),
    ("rollback", "mode", "STOPPED", "invalid_mode"), ("owner", "channel", "PHONE", "invalid_channel"),
    ("reenable", "approval_ref", "arbitrary", "approval_ref_mismatch"),
    ("owner", "policy_version", " v1", "invalid_policy_version"),
    ("restore", "occurred_at", "2026-12-22", "invalid_occurred_at"),
    ("owner", "observed", {"single_owner": False}, "invalid_observed"),
    ("monitoring", "observed", {"stop_alerts": 1, "export_failures": 0}, "invalid_observed"),
    ("monitoring", "observed", {"stop_alerts": 0}, "invalid_observed"),
    *(("stop_writes", "observed", observed, "invalid_observed") for observed in (
        {}, {"rejected_operations": 1}, {"dispatched_operations": 0},
        {"rejected_operations": 1, "dispatched_operations": 0, "unknown": 0},
        *({"rejected_operations": value, "dispatched_operations": 0} for value in (0, -1, True, 1.0, "1", None)),
        *({"rejected_operations": 1, "dispatched_operations": value} for value in (1, -1, False, 0.0, "0", None)))),
    *(("reconciliation", "observed", dict(dict(pending=0, unknown=0, in_flight=0), **{name: 1}), "invalid_observed")
      for name in ("pending", "unknown", "in_flight")),
    ("restore", "observed", {"replay_verified": True, "added_writes": 1}, "invalid_observed"),
    ("rollback", "observed", {"schema_compatible": True, "external_committed": True}, "invalid_observed"),
    ("rollback", "observed", {"schema_compatible": False, "external_committed": False}, "invalid_observed"),
])
def test_rollout_step(tmp_path, step, field, value, issue):
    key = "canary_recovery"
    assert section_gaps(tmp_path, key, lambda data, rows: rows[step].update({field: value})) == [
        position(key, step) + issue]


@pytest.mark.parametrize(("step", "field", "value", "issue"), [
    ("owner", "occurred_at", "2026-12-21T23:59:59Z", "owner.reversed_time"),
    ("rollback", "occurred_at", "2026-12-22T08:00:00Z", "reenable.reversed_time"),
    ("monitoring", "policy_version", "v9", "monitoring.policy_version_mismatch"),
    ("restore", "policy_version", "v9", "restore.policy_version_mismatch"),
    ("reenable", "policy_version", "v1", "reenable.reused_policy_version"),
    ("restore", "channel", "WEB", "mixed_rollout_channels"),
])
def test_rollout_relations(tmp_path, step, field, value, issue):
    assert section_gaps(tmp_path, "canary_recovery", lambda data, rows: rows[step].update({field: value})) == [issue]


# 每段的首步變更開關設定，其餘步驟沿用同一版本。
POLICY_SEGMENTS = {"approval": (), "owner": ("monitoring",), "stop_writes": ("reconciliation", "restore"),
                   "rollback": (), "reenable": ()}


@pytest.mark.parametrize(("earlier", "later"), combinations(POLICY_SEGMENTS, 2))
def test_rollout_policy_version_cannot_be_reused(tmp_path, earlier, later):
    def change(data, rows):
        for step in (later, *POLICY_SEGMENTS[later]):
            rows[step].update(policy_version=rows[earlier]["policy_version"])

    assert section_gaps(tmp_path, "canary_recovery", change) == [f"{later}.reused_policy_version"]


@pytest.mark.parametrize(("key", "check"), [
    ("operational_acceptance_sha", voice.check_operational), ("release_matrix", voice.check_release_items),
    ("canary_recovery", voice.check_rollout)])
def test_malformed_section_values_are_rejected_without_crashing(tmp_path, key, check):
    bundle(tmp_path)
    receipt = json.loads((tmp_path / f"{key}.json").read_text())
    field = SECTIONS[key][0]
    assert check(receipt, receipt["refs"]) == []
    targets = [(receipt, field), *((receipt[field], index) for index in range(len(receipt[field]))),
               *((row, name) for row in receipt[field] for name in row)]
    for target, name in targets:
        original = target[name]
        for value in (None, True, 1.5, "", [], {}, ["x"], {"a": 1}, [[]]):
            if value == original:
                continue  # 沒有必要觀察的步驟，observed 原本就是空物件。
            target[name] = value
            assert check(receipt, receipt["refs"]), (name, value)
        target[name] = original


def test_section_rules_follow_product_contracts(tmp_path, monkeypatch):
    # 工具本身不需資料庫套件，對照正式模組時才需要。
    pytest.importorskip("psycopg")
    from db.migrate import discover_migrations
    from services.application.offers import KINDS
    from services.ops import canary

    # 以工作樹的 migration 清單建立候選提交，核對選出的版本與正式模組一致。
    root = tmp_path / "repo"
    candidate = new_repo(root, baseline_files(repr(migration) for migration in discover_migrations()))
    monkeypatch.setattr(shared, "ROOT", root)
    assert voice.candidate_baseline(candidate).migration == repr(discover_migrations()[-1])
    assert {name for name, group in voice.RELEASE_ITEMS.items() if group == "services"} == {"agency", *KINDS}
    assert set(voice.ROLLOUT_CHANNELS) == canary.CANARY_CHANNELS
    assert {mode for mode, _, _ in voice.ROLLOUT_STEPS.values()} == canary.CANARY_MODES
    observed = {step: fixed for step, (_, _, fixed) in voice.ROLLOUT_STEPS.items()}
    registry = canary.CanaryRegistry([canary.ChannelFlag(
        "tenant-a", "LINE", "SANDBOX", mode="ENABLED", policy_version="v1", **observed["owner"])])
    stopped = registry.stop_mutations("tenant-a", "LINE", policy_version="v2")
    assessment = canary.assess_rollback_readiness(
        stopped.flag("tenant-a", "LINE"), unresolved=canary.UnresolvedOperations(**observed["reconciliation"]),
        **observed["rollback"])
    assert assessment.action == "ROLLBACK_READY"
    assert stopped.rollback(assessment, policy_version="v3").flag("tenant-a", "LINE").mode == "DISABLED"


ENGINE_PIN = "deploy/ragflow/engine-pin.json"


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(root, files):
    """以 files 作為完整內容建立提交，回傳完整 SHA。"""
    git(root, "rm", "-rq", "--ignore-unmatch", ".")
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "synthetic", "--allow-empty")
    return git(root, "rev-parse", "HEAD")


def new_repo(root, files):
    root.mkdir()
    git(root, "init", "-q")
    return commit(root, files)


def baseline_files(migrations, release=RAGFLOW_V1_1_0_PIN.release, digest=RAGFLOW_V1_1_0_PIN.image_digest):
    return {**{f"db/migrations/{name}.{way}.sql": "" for name in migrations for way in ("up", "down")},
            ENGINE_PIN: json.dumps(dict(release=release, primary_image=dict(digest=digest)))}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """暫存 Git 庫的候選提交之後，工具版本另有一筆 migration 與不同的引擎版本。"""
    root = tmp_path / "repo"
    candidate = new_repo(root, baseline_files(["0001_base", "0002_candidate"]))
    commit(root, baseline_files(["0001_base", "0002_candidate", "0003_tool"], "v9.9.9", "sha256:" + "9" * 64))
    monkeypatch.setattr(shared, "ROOT", root)
    monkeypatch.setattr(sys.modules[__name__], "SHA", candidate)
    return root


def evidence_gaps(tmp_path, key, change=lambda data: None):
    directory = tmp_path / "evidence"
    directory.mkdir(exist_ok=True)
    path = bundle(directory)
    data = json.loads((directory / f"{key}.json").read_text())
    change(data)
    write(directory / f"{key}.json", data)
    return voice.verify(SHA, path)["gaps"]


@pytest.mark.parametrize(("version", "valid"), [("0002_candidate", True), ("0003_tool", False), ("0001_base", False)])
def test_schema_version_follows_candidate_commit(tmp_path, repo, version, valid):
    key = "operational_acceptance_sha"

    def change(data):
        for row in data["component_versions"]:
            if row["component"] in ("migration", "db"):
                row["version"] = version

    assert evidence_gaps(tmp_path, key, change) == ({} if valid else {
        key: [position(key, name) + "invalid_version" for name in ("migration", "db")]})


@pytest.mark.parametrize(("release", "digest"), [
    ("v1.2.0", RAGFLOW_V1_1_0_PIN.image_digest), (RAGFLOW_V1_1_0_PIN.release, "sha256:" + "2" * 64)])
def test_engine_pin_follows_candidate_commit(tmp_path, repo, monkeypatch, release, digest):
    # 工具工作樹的引擎版本不同，仍以候選提交核對。
    holdout, operational = "ragflow_measurements", "operational_acceptance_sha"
    assert evidence_gaps(tmp_path, holdout) == {}
    # 換成引擎版本不同的候選提交。計分報告仍是舊版本，兩份收據各自列出不符。
    monkeypatch.setattr(sys.modules[__name__], "SHA", commit(repo, baseline_files(["0001_base"], release, digest)))
    assert evidence_gaps(tmp_path, holdout) == {holdout: ["invalid_holdout_source"]}

    def rescore(data):
        report = data["holdout_report"]
        source = {**report["data_source"], **{f"{kind}_engine_release": release for kind in ("expected", "observed")},
                  **{f"{kind}_engine_image_digest": digest for kind in ("expected", "observed")}}
        # 各指標都附同一份來源，須一併替換。
        replaced = json.loads(json.dumps(report), object_hook=lambda item: (
            source if item == report["data_source"] else item))
        data["holdout_report"] = replaced
        data["refs"].update({k: voice.holdout_measurement_ref(k, replaced) for k in voice.HOLDOUT_MEASUREMENTS})

    assert evidence_gaps(tmp_path, holdout, rescore) == {}

    def tool_digest(data):
        next(row for row in data["component_versions"] if row["component"] == "ragflow")["version"] = (
            "sha256:" + "9" * 64)

    assert evidence_gaps(tmp_path, operational, tool_digest)[operational] == [
        position(operational, "ragflow") + "invalid_version"]


PIN = json.loads(baseline_files([])[ENGINE_PIN])


@pytest.mark.parametrize(("files", "reason"), [
    ({ENGINE_PIN: json.dumps(PIN)}, "db/migrations 沒有 .up.sql"),
    ({"db/migrations/0001_base.up.sql": ""}, ENGINE_PIN),
    *(({"db/migrations/0001_base.up.sql": "", ENGINE_PIN: text}, reason) for text, reason in (
        ("{", ""), ("[]", "缺少 release"), (json.dumps(dict(PIN, primary_image=None)), "缺少 release"),
        (json.dumps(dict(PIN, release=" ")), "格式不符"),
        (json.dumps(dict(PIN, primary_image=dict(digest="latest"))), "格式不符"))),
])
def test_unreadable_candidate_never_falls_back_to_tool_tree(tmp_path, repo, files, reason):
    candidate = commit(repo, files)
    commit(repo, baseline_files(["0001_base", "0002_candidate"]))  # 工具工作樹的基準檔完整可讀。
    write(tmp_path / "rows.json", [])
    with pytest.raises(ValueError, match=f"無法讀取候選提交 {candidate} 的版本基準：.*{reason}"):
        voice.verify(candidate, tmp_path / "rows.json")


def test_candidate_must_be_an_existing_commit(tmp_path, repo):
    write(tmp_path / "rows.json", [])
    for sha in ("c" * 40, git(repo, "rev-parse", f"{SHA}^{{tree}}")):
        with pytest.raises(ValueError, match=f"無法讀取候選提交 {sha} 的版本基準"):
            voice.verify(sha, tmp_path / "rows.json")


def test_report_separates_candidate_and_tool_versions(tmp_path, repo):
    write(tmp_path / "rows.json", [])

    def versions():
        report = voice.verify(SHA, tmp_path / "rows.json")
        return report["candidate_sha"], report["tool_sha"], report["tool_dirty"]

    tool = git(repo, "rev-parse", "HEAD")
    assert tool != SHA
    assert versions() == (SHA, tool, False)
    (repo / "untracked.py").write_text("")
    assert versions() == (SHA, tool, True)
    (repo / "untracked.py").unlink()
    (repo / ENGINE_PIN).write_text("{}")
    assert versions() == (SHA, tool, True)
    git(repo, "add", "-A")
    assert versions() == (SHA, tool, True)


def test_tool_outside_worktree_root_has_no_version(tmp_path, repo, monkeypatch):
    write(tmp_path / "rows.json", [])
    monkeypatch.setattr(shared, "ROOT", repo / "db")
    with pytest.raises(ValueError, match="無法取得工具版本：.*不是 Git 工作樹的根目錄"):
        voice.verify(SHA, tmp_path / "rows.json")


def test_git_environment_cannot_redirect_queries(tmp_path, repo, monkeypatch):
    write(tmp_path / "rows.json", [])
    expected = voice.verify(SHA, tmp_path / "rows.json")
    new_repo(tmp_path / "other", {"other": ""})
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other/.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "other"))
    voice.candidate_baseline.cache_clear()
    assert voice.verify(SHA, tmp_path / "rows.json") == expected


def test_newer_tool_still_lists_named_gaps(tmp_path, repo):
    def reject(data):
        data["design_review"]["receipt"]["review"]["conclusion"] = "accepted with conditions"

    assert evidence_gaps(tmp_path, "design_and_devices", reject) == {"design_and_devices": ["unaccepted_design"]}
    assert evidence_gaps(tmp_path, "ragflow_measurements", lambda data: data.pop("ragflow_drills")) == {
        "ragflow_measurements": [f"missing_drill_{name}" for name in voice.RAGFLOW_DRILLS]}


GATEWAY_STORE = "services/voice/gateway_store.py"
GATED_STORE = """from services.ops.canary import canary_open


class GatewayStore:
    def _canary_open(self, conn, route):
        return canary_open(conn, self.canary, session_id=route.session_id)

    def turn(self, conn, route, tool):
        if tool != "receipt.lookup" and not self._canary_open(conn, route):
            raise PermissionError

    def execution(self, route):
        def read(conn):
            return self._canary_open(conn, route)
        return read
"""
GATE_CALL = "self._canary_open(conn, route)"
DIRECT_CALL = "canary_open(conn, self.canary, session_id=route.session_id)"


def rollout_gaps(tmp_path, repo, monkeypatch, candidate, tool, channel="VOICE", edit=None):
    """以兩份 gateway_store.py 分別建立候選與工具提交，None 表示沒有此檔。回傳單一渠道放量收據的缺件。"""
    base = baseline_files(["0001_base"])
    candidate, tool = (dict(base, **({} if text is None else {GATEWAY_STORE: text})) for text in (candidate, tool))
    monkeypatch.setattr(sys.modules[__name__], "SHA", commit(repo, candidate))
    commit(repo, tool)

    def change(data):
        for row in data["rollout_steps"]:
            row["channel"] = channel
            if edit:
                edit(row)

    return evidence_gaps(tmp_path, "canary_recovery", change)


@pytest.mark.parametrize("source", [
    None, "", "class GatewayStore(:\n", GATED_STORE + "\0", "x = " + "-" * 100_000 + "1\n" + GATED_STORE,
    GATED_STORE.replace(GATE_CALL, "True"),
    GATED_STORE.replace(f"not {GATE_CALL}", "False"),
    GATED_STORE.replace(f"return {GATE_CALL}", "return True"),
    GATED_STORE.replace(GATE_CALL, f"(True  # {GATE_CALL}\n            )"),
    GATED_STORE.replace(GATE_CALL, f'"{GATE_CALL}"'),
    GATED_STORE.replace(GATE_CALL, "self._canary_open"),
    GATED_STORE.replace(DIRECT_CALL, "True"),
    GATED_STORE.replace("from services.ops.canary import canary_open", "def canary_open(*args, **kwargs):\n    return True"),
    GATED_STORE.replace("class GatewayStore", "class OtherStore"),
], ids=["missing_file", "empty", "syntax_error", "null_byte", "too_deep", "unused_import", "turn_ungated",
        "execution_ungated", "comment", "string", "not_called", "helper_ignores_gate", "local_stub", "other_class"])
def test_voice_rollout_needs_gate_in_candidate(tmp_path, repo, monkeypatch, source):
    # 工具工作樹一律含有開關，不得用來代替候選內容。
    assert rollout_gaps(tmp_path, repo, monkeypatch, source, GATED_STORE) == {
        "canary_recovery": ["voice_gate_not_in_candidate"]}


@pytest.mark.parametrize("source", [
    GATED_STORE, GATED_STORE.replace(GATE_CALL, DIRECT_CALL),
    GATED_STORE.replace("import canary_open", "import canary_open as gate").replace("return canary_open", "return gate"),
    (shared.ROOT / GATEWAY_STORE).read_text(encoding="utf-8"),
], ids=["helper", "direct", "alias", "product"])
def test_voice_rollout_accepts_gated_candidate(tmp_path, repo, monkeypatch, source):
    assert rollout_gaps(tmp_path, repo, monkeypatch, source, None) == {}


@pytest.mark.parametrize("channel", [name for name in voice.ROLLOUT_CHANNELS if name != "VOICE"])
def test_other_rollouts_ignore_voice_gate(tmp_path, repo, monkeypatch, channel):
    assert rollout_gaps(tmp_path, repo, monkeypatch, None, None, channel) == {}


def test_voice_gate_is_listed_with_other_rollout_gaps(tmp_path, repo):
    # repo 的候選沒有語音閘道檔。步驟不全時仍要列出，避免補齊後才發現候選不適用。
    def change(data):
        data["rollout_steps"] = [dict(row, channel="VOICE") for row in data["rollout_steps"] if row["step"] != "restore"]

    assert sorted(evidence_gaps(tmp_path, "canary_recovery", change)["canary_recovery"]) == [
        "missing_step_restore", "voice_gate_not_in_candidate"]


@pytest.mark.parametrize("channel", voice.ROLLOUT_CHANNELS)
def test_stop_writes_counts_are_required_on_every_channel(tmp_path, repo, monkeypatch, channel):
    def edit(observed):
        return lambda row: row["step"] == "stop_writes" and row.update(observed=observed)

    assert rollout_gaps(tmp_path, repo, monkeypatch, GATED_STORE, None, channel, edit({})) == {
        "canary_recovery": [position("canary_recovery", "stop_writes") + "invalid_observed"]}
    assert rollout_gaps(tmp_path, repo, monkeypatch, GATED_STORE, None, channel, edit(
        {"rejected_operations": 3, "dispatched_operations": 0})) == {}


@pytest.mark.parametrize("channel", voice.ROLLOUT_CHANNELS)
def test_policy_versions_advance_on_every_channel(tmp_path, repo, monkeypatch, channel):
    def edit(row):
        row["policy_version"] = "v2" if row["step"] == "reenable" else "v1"

    assert rollout_gaps(tmp_path, repo, monkeypatch, GATED_STORE, None, channel, edit) == {
        "canary_recovery": [f"{step}.reused_policy_version" for step in ("owner", "stop_writes", "rollback")]}
