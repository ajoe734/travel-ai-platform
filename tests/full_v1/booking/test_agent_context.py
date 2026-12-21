"""FV1-EXECUTION-TOOLS 接回點。合成服務端快照，沿用 1.1 契約驗證。"""
from copy import deepcopy

import pytest
from jsonschema import ValidationError

from specs.full_v1.shared.thread_scope import check_agent_output, check_proposal
from specs.full_v1.shared.validation import validate
from tests.full_v1.contracts.test_conversation_event import thread, uid
from tests.full_v1.contracts.test_thread_scope import (
    BASE, BINDING, END, LEASE, LINK, NOW, OLD, PROPOSAL, TENANT, ref,
)


def channel(voice=False):
    binding = dict(BINDING, thread=ref(4), thread_revision=3, case=ref(2), subject=ref(51),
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
    from services.conversations.context import build_agent_context, ScopedEvent

    line, voice = channel(), channel(True)
    original = dict(PROPOSAL, binding=line["binding"])
    renewed = dict(original, binding=voice["binding"], proposal_revision=3)
    for scope, current in ((line, original), (voice, renewed)):
        binding = scope["binding"]
        context = build_agent_context(**scope, events=[ScopedEvent(binding, e) for e in reversed(rows)],
                                      proposals=[current])
        assert context == dict(BASE, binding=binding, latest_events=[uid(41), uid(43)],
                               evidence_links=[ref(88)], open_proposals=[ref(16)], receipts=[])
        check_proposal(current, current=current, context=context, **without_binding(scope))
    with pytest.raises(ValueError):
        check_proposal(original, current=renewed, context=context, **without_binding(voice))


def without_binding(scope):
    return {k: v for k, v in scope.items() if k != "binding"}
