"""合成可信事件，依序帶入上一個判定結果。未模擬 PG 鎖、渠道驗簽或投遞。"""
from dataclasses import replace
from uuid import UUID

import pytest

from services.conversations.ownership import (
    LeaseEvent, check_ai_reply, check_ai_submission, transition_lease,
)
from specs.full_v1.shared.thread_scope import check_tool_result

TENANT = str(UUID(int=1))
NOW = "2026-12-21T01:00:00Z"
END = "2026-12-21T02:00:00Z"


def ref(i):
    return dict(tenant_id=TENANT, id=str(UUID(int=i)))


BASE = dict(schema_version="1.1", tenant_id=TENANT)
AI = dict(BASE, thread=ref(2), owner=ref(3), owner_epoch=3, expires_at=END, state="AI_ACTIVE",
          handoff_attempt=None, accepted_evidence=None, connected_evidence=None)
DRAFT = dict(tenant_id=TENANT, now=NOW, thread=ref(2), owner=ref(3), expected_epoch=3)
REQUEST = LeaseEvent(event_id="request", thread=ref(2), expected_epoch=3, kind="REQUEST", attempt=ref(4))
QUEUE = replace(REQUEST, event_id="queue", expected_epoch=4, kind="QUEUE")
CLAIM = replace(QUEUE, event_id="claim", expected_epoch=5, kind="CLAIM", actor=ref(5),
                source="PBX", accepted_evidence=ref(6), connected_evidence=ref(7))
RETURN = replace(QUEUE, event_id="return", expected_epoch=6, kind="RETURN", actor=ref(5))
RESUME = replace(QUEUE, event_id="resume", expected_epoch=7, kind="RESUME", actor=ref(3),
                 updates_read=ref(8), work_read=ref(9), authorization_read=ref(10))


def apply(current, event, **options):
    args = dict(tenant_id=TENANT, now=NOW, applied_event_ids=frozenset())
    return transition_lease(current, event, **{**args, **options})


@pytest.fixture
def queued():
    requested = apply(AI, REQUEST)
    assert requested["state"] == "HUMAN_REQUESTED"
    queued = apply(requested, QUEUE)
    assert queued["state"] == "HUMAN_QUEUED"
    return queued


def test_same_epoch_second_claim_and_late_reply(queued):
    check_ai_reply(AI, **DRAFT)
    human = apply(queued, CLAIM)
    assert human == dict(queued, owner_epoch=6, owner=ref(5), state="HUMAN_ACTIVE",
                         accepted_evidence=ref(6), connected_evidence=ref(7))
    assert queued["owner_epoch"] == 5 and queued["owner"] == ref(3)
    with pytest.raises(ValueError, match="epoch"):
        apply(human, replace(CLAIM, event_id="second", actor=ref(11)))
    with pytest.raises(ValueError):
        check_ai_reply(human, **DRAFT)
    with pytest.raises(ValueError):
        check_ai_reply(human, **dict(DRAFT, expected_epoch=6, owner=ref(5)))


def test_claim_evidence_and_scope(queued):
    assert apply(queued, replace(CLAIM, source="INBOX"))["state"] == "HUMAN_ACTIVE"
    foreign = dict(ref(6), tenant_id=ref(99)["id"])
    for change in (dict(actor=None), dict(source="MODEL"), dict(accepted_evidence=None), dict(connected_evidence=None),
                   dict(attempt=ref(99)), dict(thread=ref(99)), dict(actor=foreign),
                   dict(accepted_evidence=foreign), dict(connected_evidence=foreign),
                   dict(expected_epoch=6), dict(expected_epoch=5.0)):
        with pytest.raises(ValueError):
            apply(queued, replace(CLAIM, **change))
    accepted = dict(queued, accepted_evidence=ref(6))
    assert apply(accepted, CLAIM)["state"] == "HUMAN_ACTIVE"
    with pytest.raises(ValueError):
        apply(accepted, replace(CLAIM, accepted_evidence=ref(90)))
    with pytest.raises(ValueError):
        apply(AI, replace(REQUEST, attempt=None))
    with pytest.raises(ValueError):
        apply(queued, CLAIM, tenant_id=ref(99)["id"])
    with pytest.raises(ValueError, match="replayed"):
        apply(queued, CLAIM, applied_event_ids=frozenset({"claim"}))
    with pytest.raises(ValueError):
        apply(AI, replace(CLAIM, expected_epoch=3, attempt=None))


def test_no_automatic_release(queued):
    for kind in ("BUSY", "NO_ANSWER", "DISCONNECT"):
        assert apply(queued, replace(QUEUE, expected_epoch=5, kind=kind, event_id=kind)) == queued
    human = apply(queued, CLAIM)
    assert apply(human, replace(RETURN, kind="DISCONNECT", event_id="disconnect")) == human
    with pytest.raises(ValueError):
        apply(queued, replace(RETURN, expected_epoch=5))


def test_return_requires_owner_and_fresh_reads(queued):
    human = apply(queued, CLAIM)
    with pytest.raises(ValueError):
        apply(human, replace(RETURN, actor=ref(99)))
    with pytest.raises(ValueError):
        apply(human, replace(RESUME, expected_epoch=6))
    pending = apply(human, RETURN)
    assert pending == dict(human, state="AI_RESUME_PENDING", owner_epoch=7)
    with pytest.raises(ValueError):
        apply(pending, replace(RESUME, actor=None))
    for key in ("updates_read", "work_read", "authorization_read"):
        for bad in (None, dict(ref(8), tenant_id=ref(99)["id"])):
            with pytest.raises(ValueError):
                apply(pending, replace(RESUME, **{key: bad}))
    resumed = apply(pending, RESUME)
    assert resumed == dict(AI, owner_epoch=8)
    with pytest.raises(ValueError):
        check_ai_reply(resumed, **DRAFT)
    check_ai_reply(resumed, **dict(DRAFT, expected_epoch=8))


def test_expiry_and_output_scope():
    check_ai_reply(AI, **dict(DRAFT, now="2026-12-21T09:59:59.999999+08:00"))
    for now in (END, "2026-12-21T10:00:00+08:00", "2026-12-21T02:00:01Z"):
        with pytest.raises(ValueError, match="expired"):
            check_ai_reply(AI, **dict(DRAFT, now=now))
        with pytest.raises(ValueError, match="expired"):
            apply(AI, REQUEST, now=now)
    for change in (dict(owner=ref(99)), dict(thread=ref(99)), dict(tenant_id=ref(99)["id"])):
        with pytest.raises(ValueError):
            check_ai_reply(AI, **dict(DRAFT, **change))


def test_suspension_and_closure_block_output_and_reactivation():
    suspend = replace(REQUEST, kind="SUSPEND", attempt=None)
    suspended = apply(AI, suspend)
    closed = apply(suspended, replace(suspend, kind="CLOSE", event_id="close", expected_epoch=4))
    assert (suspended["state"], closed["state"]) == ("SUSPENDED", "CLOSED")
    for lease in (apply(AI, REQUEST), suspended, closed):
        with pytest.raises(ValueError):
            check_ai_reply(lease, **dict(DRAFT, expected_epoch=lease["owner_epoch"]))
        with pytest.raises(ValueError):
            apply(lease, replace(REQUEST, expected_epoch=lease["owner_epoch"]))


BINDING = dict(BASE, environment="MOCK", thread=ref(2), thread_revision=5, session=ref(12),
               conversation=ref(13), channel_identity=ref(14), subject=ref(15), identity_grant=ref(16),
               link_revision=1, case=ref(17), case_revision=2, demand_revision=1, work=ref(18),
               work_revision=3, owner=ref(3), owner_epoch=3, owner_revision=1, resource=ref(19),
               purpose="BOOK")
OLD = dict(BASE, schema_version="1.0")
ACTOR = dict(actor_kind="AI_AGENT", actor_id=ref(3)["id"])
EXECUTION = dict(OLD, owner=ACTOR, owner_revision=1, scope="EXECUTION", case=ref(17), work=ref(18))


def test_thread_reply_does_not_grant_execution(queued):
    args = dict(binding=BINDING, tenant_id=TENANT, environment="MOCK", now=NOW)
    check_ai_submission(AI, ownership=EXECUTION, **args)
    check_ai_reply(AI, **DRAFT)
    for changed in (dict(EXECUTION, owner_revision=3), dict(EXECUTION, case=ref(90)),
                    dict(EXECUTION, work=ref(90)), dict(EXECUTION, owner=dict(ACTOR, actor_id=ref(90)["id"])),
                    dict(OLD, owner=ACTOR, owner_revision=1, scope="REPLY", case=ref(17))):
        with pytest.raises(ValueError):
            check_ai_submission(AI, ownership=changed, **args)
    with pytest.raises(ValueError):
        check_ai_submission(apply(queued, CLAIM), ownership=EXECUTION, **args)


def test_accepted_receipt_keeps_original_key_after_takeover(queued):
    human = apply(queued, CLAIM)
    with pytest.raises(ValueError):
        check_ai_reply(human, **DRAFT)
    proposal = dict(BASE, binding=BINDING, proposal=ref(20), proposal_revision=2, expires_at=END,
                    output=dict(tool="booking.propose"), request_hash="a"*64)
    source = dict(OLD, source=ref(21), account=ref(22), scope=ref(23), external_ref="mock",
                  observed_at=NOW, source_revision="1", usage="ACTIVE", purpose="BOOK")
    keys = dict(operation="book", task=ref(24), business_key="booking:create:24", request_hash="a"*64)
    operation = dict(OLD, **keys, actor=ACTOR, ownership=EXECUTION, resource=ref(19),
                     target_revision=2, demand_revision=1, policy_version="1", source=source)
    args = dict(accepted=proposal, operation=operation, tenant_id=TENANT, environment="MOCK")
    for status in ("ACCEPTED", "UNKNOWN", "PENDING"):
        result = dict(BASE, **keys, binding=BINDING, proposal=ref(20), proposal_revision=2,
                      receipt=ref(25), evidence_ref=ref(26), status=status)
        check_tool_result(result, **args)
        with pytest.raises(ValueError):
            check_tool_result(dict(result, business_key="booking:create:25"), **args)
