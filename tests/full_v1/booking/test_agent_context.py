"""FV1-EXECUTION-TOOLS 接回點。合成服務端快照，沿用 1.1 契約驗證。"""
from copy import deepcopy

import pytest
from jsonschema import ValidationError

from services.conversations.context import ScopedEvent, ScopedReceipt, build_agent_context
from specs.full_v1.shared.thread_scope import check_agent_output, check_proposal
from specs.full_v1.shared.validation import validate
from tests.full_v1.contracts.test_conversation_event import thread, uid
from tests.full_v1.contracts.test_thread_scope import (
    BASE, BINDING, LEASE, LINK, NOW, OLD, PROPOSAL, TENANT, ref,
)


def channel(voice=False):
    binding = dict(deepcopy(BINDING), thread=ref(4), thread_revision=3, case=ref(2), subject=ref(51),
                   session=ref(33 if voice else 31), conversation=ref(13 if voice else 11),
                   channel_identity=ref(55 if voice else 5), identity_grant=ref(58 if voice else 8))
    identity = {k: binding[k] for k in ("subject", "conversation", "channel_identity")}
    link = dict(LINK, case=binding["case"], identity_grant=binding["identity_grant"],
                identity=dict(LINK["identity"], **identity), challenge=dict(LINK["challenge"], **identity))
    return dict(tenant_id=TENANT, environment="MOCK", binding=binding, now=NOW,
                lease=dict(LEASE, thread=ref(4)), link=link)


def events():
    record = thread()
    record["schema_version"] = "1.1"
    line, note, voice = record["events"]
    source = dict(OLD, source=ref(80), account=ref(21), scope=ref(81), external_ref="date-12-24",
                  source_revision="v1", observed_at=NOW, purpose="BOOK", usage="ACTIVE")
    citation = dict(BASE, source=source, evidence_ref=ref(88), payload_hash="c"*64,
                    visibility="traveler_visible")
    line.update(schema_version="1.1", identity_grant=ref(8), evidence_links=[
        citation, dict(citation, visibility="internal", evidence_ref=ref(89))])
    note.update(case=ref(3), visibility="internal")
    record["sessions"][2]["case"] = ref(2)
    voice.update(case=ref(2), visibility="traveler_visible", retention="RETAINED", content_ref=ref(63))
    return validate(record, tenant_id=TENANT, environment="MOCK")["events"]


def test_line_to_voice():
    rows = events()
    line, voice = channel(), channel(True)
    line["binding"]["thread_revision"] = 2
    original = dict(PROPOSAL, binding=line["binding"])
    renewed = dict(original, binding=voice["binding"], proposal_revision=3)
    for scope, current, ids in ((line, original, [uid(41)]), (voice, renewed, [uid(41), uid(43)])):
        binding = scope["binding"]
        context = build_agent_context(**scope, events=[ScopedEvent(binding, e) for e in reversed(rows)],
                                      proposals=[current])
        assert context == dict(BASE, binding=binding, latest_events=ids,
                               evidence_links=[ref(88)], open_proposals=[ref(16)], receipts=[])
        check_proposal(current, current=current, context=context, **without_binding(scope))
    with pytest.raises(ValueError):
        check_proposal(original, current=renewed, context=context, **without_binding(voice))


def without_binding(scope):
    return {k: v for k, v in scope.items() if k != "binding"}


@pytest.mark.parametrize("change", [
    {"demand_revision": 2}, {"owner_epoch": 4}, {"identity_grant": ref(78)},
    {"owner_revision": 2}, {"case_revision": 3}, {"work_revision": 4},
])
def test_rebuild_drops_old_proposal_and_confirmation(change):
    scope = channel(True)
    old = scope["binding"]
    proposal = dict(PROPOSAL, binding=old)
    current = dict(old, **change)
    scope.update(binding=current, lease=dict(scope["lease"], owner_epoch=current["owner_epoch"]),
                 link=dict(scope["link"], identity_grant=current["identity_grant"]))
    line, _, voice = events()
    confirmation = dict(voice, consent=ref(99))
    rows = [ScopedEvent(old, line), ScopedEvent(current, confirmation)]
    if "demand_revision" in change:
        revised = deepcopy(line)
        revised.update(event_id=uid(44), sequence=4, aggregate_version=4, content_ref=ref(64))
        revised["evidence_links"][0].update(evidence_ref=ref(90))
        revised["evidence_links"][0]["source"].update(external_ref="date-12-25", source_revision="v2")
        current.update(thread_revision=4)
        rows.append(ScopedEvent(current, revised))
    context = build_agent_context(**scope, events=rows, proposals=[proposal])
    assert context["open_proposals"] == []
    assert context["latest_events"] == ([uid(44)] if "demand_revision" in change else [])
    assert context["evidence_links"] == ([ref(90)] if "demand_revision" in change else [])
    with pytest.raises(ValueError, match="stale"):
        check_proposal(proposal, current=proposal, context=context, **without_binding(scope))


def test_revocation_and_lease_checked_even_without_proposals():
    scope = channel(True)
    for change in (dict(link=dict(scope["link"], revoked_at=NOW)),
                   dict(link=dict(scope["link"], expires_at=NOW)),
                   dict(link=dict(scope["link"], identity_grant=ref(8))),
                   dict(link=channel()["link"]), dict(environment="SANDBOX"),
                   dict(lease=dict(scope["lease"], owner_epoch=4)),
                   dict(lease=dict(scope["lease"], state="SUSPENDED")),
                   dict(lease=dict(scope["lease"], expires_at=NOW))):
        with pytest.raises(ValueError):
            build_agent_context(**dict(scope, **change))
    original = dict(PROPOSAL, binding=scope["binding"])
    with pytest.raises(ValueError, match="revoked"):
        check_proposal(original, current=original,
                       context=build_agent_context(**scope, proposals=[original]),
                       **dict(without_binding(scope), link=dict(scope["link"], revoked_at=NOW)))


def test_only_visible_current_references_and_no_model_override():
    scope = channel(True)
    binding = scope["binding"]
    line, note, _ = events()
    hidden = [note, dict(note, visibility="traveler_visible"), dict(line, visibility="internal"),
              dict(line, visibility="restricted"), dict(line, tenant_id=uid(22)),
              dict(line, work=ref(83)), dict(line, retention="METADATA_ONLY", content_ref=None)]
    rows = [ScopedEvent(binding, dict(e, event_id=uid(i))) for i, e in enumerate(hidden, 100)]
    rows.append(ScopedEvent(dict(binding, subject=ref(99)), line))
    context = build_agent_context(**scope, events=rows,
                                  proposals=[dict(PROPOSAL, binding=binding, expires_at=NOW)])
    assert not any(context[k] for k in ("latest_events", "evidence_links", "open_proposals", "receipts"))
    for key, value in dict(tenant_id=uid(99), confirmed=True, owner_epoch=98, resource=ref(98)).items():
        output = {"tool": "booking.propose", key: value}
        with pytest.raises(ValidationError):
            check_agent_output(output)
        with pytest.raises(ValidationError):
            build_agent_context(**scope, proposals=[dict(PROPOSAL, binding=binding, output=output)])
    binding["resource"]["id"] = uid(99)
    assert context["binding"]["resource"] == ref(9)


def receipt_for(binding, status="ACCEPTED"):
    original = channel()["binding"]
    accepted = dict(PROPOSAL, binding=original)
    actor = dict(actor_kind="AI_AGENT", actor_id=uid(11))
    ownership = dict(OLD, owner=actor, owner_revision=1, scope="EXECUTION", case=ref(2), work=ref(14))
    source = dict(OLD, source=ref(41), account=ref(42), scope=ref(43), external_ref="mock",
                  observed_at=NOW, source_revision="1", usage="ACTIVE", purpose="BOOK")
    keys = dict(operation="book", task=ref(45), business_key="booking:create:45", request_hash="a"*64)
    operation = dict(OLD, **keys, actor=actor, ownership=ownership, resource=ref(9), target_revision=2,
                     demand_revision=1, policy_version="1", source=source)
    result = dict(BASE, **keys, binding=original, proposal=ref(16), proposal_revision=2,
                  receipt=ref(46), evidence_ref=ref(47), status=status)
    return ScopedReceipt(binding, result, accepted, operation)


@pytest.mark.parametrize("status", ["ACCEPTED", "PENDING", "UNKNOWN"])
def test_receipt_replay_keeps_original_key_and_never_reopens(status):
    scope = channel(True)
    binding = scope["binding"]
    row = receipt_for(binding, status)
    original = deepcopy(row)
    proposal = dict(PROPOSAL, binding=binding)
    for _ in range(2):
        context = build_agent_context(**scope, proposals=[proposal], receipts=[row, row])
        assert context["receipts"] == [ref(46)]
        assert context["open_proposals"] == []
        assert row == original
    foreign = receipt_for(binding)
    foreign.result["binding"]["case"] = ref(77)
    assert build_agent_context(**scope, receipts=[foreign])["receipts"] == []
    row.result["business_key"] = "booking:create:46"
    with pytest.raises(ValueError, match="operation receipt"):
        build_agent_context(**scope, receipts=[row])


def test_stale_source_and_duplicate_event_replay():
    scope = channel(True)
    line = events()[0]
    line["evidence_links"][0]["source"]["usage"] = "HISTORICAL_ONLY"
    row = ScopedEvent(scope["binding"], line)
    context = build_agent_context(**scope, events=[row, row])
    assert context["latest_events"] == [uid(41)]
    assert context["evidence_links"] == []
    changed = ScopedEvent(scope["binding"], dict(line, content_ref=ref(99)))
    with pytest.raises(ValueError, match="conflicting event"):
        build_agent_context(**scope, events=[row, changed])


def test_receipts_cannot_reassign_task_or_key_across_rows():
    scope = channel(True)
    row = receipt_for(scope["binding"])
    for change in (dict(task=ref(99)), dict(business_key="booking:create:99")):
        other = deepcopy(row)
        other.result.update(change, receipt=ref(98))
        other.operation.update(change)
        with pytest.raises(ValueError, match="conflicting operation"):
            build_agent_context(**scope, receipts=[row, other])


def test_replay_rejects_conflicting_sequence_and_receipt_status():
    scope = channel(True)
    binding = scope["binding"]
    line = events()[0]
    with pytest.raises(ValueError, match="sequence"):
        build_agent_context(**scope, events=[ScopedEvent(binding, line),
                                             ScopedEvent(binding, dict(line, event_id=uid(84)))])
    with pytest.raises(ValueError, match="conflicting operation"):
        build_agent_context(**scope, receipts=[receipt_for(binding, "UNKNOWN"),
                                               receipt_for(binding, "SUCCEEDED")])


def test_replay_excludes_other_purpose_and_delivery_metadata():
    scope = channel(True)
    line, _, voice = events()
    line["evidence_links"][0]["source"]["purpose"] = "REFUND"
    voice.update(event_type="DELIVERY")
    context = build_agent_context(**scope, events=[ScopedEvent(scope["binding"], e) for e in (line, voice)])
    assert context["latest_events"] == [line["event_id"]]
    assert context["evidence_links"] == []


@pytest.mark.parametrize("change", ["second_operation", "changed_request", "reconcile", "independent"])
def test_accepted_proposal_revision_keeps_one_operation(change):
    scope = channel(True)
    first = receipt_for(scope["binding"], "UNKNOWN")
    later = receipt_for(scope["binding"], "SUCCEEDED")
    later.result.update(receipt=ref(98), evidence_ref=ref(97))
    if change != "reconcile":
        keys = dict(task=ref(99), business_key="booking:create:99")
        later.result.update(keys)
        later.operation.update(keys)
    if change in ("changed_request", "independent"):
        for item in (later.accepted, later.result, later.operation):
            item["request_hash"] = "b" * 64
    if change == "independent":
        later.accepted["proposal"] = later.result["proposal"] = ref(96)
    # 每筆單獨都符合正式契約，矛盾只會出現在跨渠道合併時。
    assert build_agent_context(**scope, receipts=[later])["receipts"] == [ref(98)]
    for rows in ([first, later], [later, first]):
        if change in ("second_operation", "changed_request"):
            with pytest.raises(ValueError, match="conflicting operation"):
                build_agent_context(**scope, receipts=rows)
        else:
            assert build_agent_context(**scope, receipts=rows)["receipts"] == [ref(46), ref(98)]


def receipt_event(row, sequence):
    from services.authorization.canonical_json import payload_hash

    result = row.result
    event = dict(operation="booking.create" if result["operation"] == "book" else result["operation"],
                 event_id=result["receipt"]["id"], sequence=sequence, retention="RETAINED",
                 content_hash=payload_hash(result), content_ref=result["receipt"],
                 correlation_id=result["task"]["id"])
    event.update({key: result[key] for key in ("task", "business_key", "request_hash",
                                               "proposal", "proposal_revision")})
    event.update({key: result["binding"][key] for key in ("tenant_id", "case", "work", "session",
                                                         "identity_grant", "owner_epoch", "owner_revision")})
    return event, dict(result=result, accepted=row.accepted, operation=row.operation)


@pytest.mark.parametrize("change", ["missing", "duplicate", "tampered", "task", "grant", "future",
                                    "subject", "resource", "conflict", "reconciled", "pending"])
def test_latest_booking_receipt_projection(change):
    from services.conversations.context import _latest_booking_receipts

    scope = channel(True)
    b = scope["binding"]
    b["thread_revision"] = 5
    first = receipt_for(b, "UNKNOWN")
    later = receipt_for(b, "PENDING" if change == "pending" else "SUCCEEDED")
    later.result.update(receipt=ref(39), evidence_ref=ref(97))
    if change in ("subject", "resource"):
        later.result["binding"][change] = ref(99)
        later.accepted["binding"][change] = ref(99)
    if change == "conflict":
        for item in (later.result, later.operation):
            item.update(task=ref(99), business_key="booking:create:99")
    event, payload = receipt_event(later, 5)
    history = [receipt_event(first, 4), (event, payload)]
    if change == "missing":
        history[-1] = event, None
    elif change == "duplicate":
        history.append(history[-1])
    elif change == "tampered":
        payload["result"]["status"] = "UNKNOWN"
    elif change == "task":
        event["task"] = ref(80)
    elif change == "grant":
        event["identity_grant"] = b["identity_grant"]
    elif change == "future":
        b["thread_revision"] = 4
    elif change in ("subject", "resource", "reconciled", "pending"):
        before = deepcopy(history)
        rows = _latest_booking_receipts(b, history)
        expected = first if change in ("subject", "resource") else later
        assert rows == [expected]
        assert build_agent_context(**scope, receipts=rows)["receipts"] == [expected.result["receipt"]]
        assert history == before
        return
    with pytest.raises(ValueError):
        _latest_booking_receipts(b, history)


@pytest.mark.parametrize("change", ["proposal", "revision", "policy", "SUCCEEDED", "FAILED", "retry"])
def test_booking_history_preserves_accepted_snapshot_and_terminal_result(change):
    from services.conversations.context import _latest_booking_receipts

    b = channel(True)["binding"]
    b["thread_revision"] = 5
    first = receipt_for(b, change if change in ("SUCCEEDED", "FAILED") else "UNKNOWN")
    later = deepcopy(first)
    later.result.update(receipt=ref(99), evidence_ref=ref(98), status="UNKNOWN")
    if change == "proposal":
        later.accepted["proposal"] = later.result["proposal"] = ref(97)
    elif change == "revision":
        later.accepted["proposal_revision"] = later.result["proposal_revision"] = 3
    elif change == "policy":
        later.operation["policy_version"] = "2"
    history = [receipt_event(first, 4), receipt_event(later, 5)]
    assert _latest_booking_receipts(b, history[1:]) == [later]
    if change == "retry":
        assert _latest_booking_receipts(b, history) == [later]
    else:
        with pytest.raises(ValueError, match="booking history"):
            _latest_booking_receipts(b, history)
