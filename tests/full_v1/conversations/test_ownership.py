"""合成 inbox、PBX 與交還證據，驗證服務邊界。"""
from dataclasses import replace

import pytest

from services.conversations import ownership
from tests.full_v1.test_conversation_ownership import (
    AI, CLAIM, DRAFT, END, NOW, QUEUE, REQUEST, RESUME, RETURN, TENANT, apply, ref,
)


def test_claim_cannot_reuse_attempt_as_connection_proof():
    queued = apply(apply(AI, REQUEST), QUEUE)
    with pytest.raises(ValueError, match="claim evidence"):
        apply(queued, replace(CLAIM, connected_evidence=CLAIM.attempt))


@pytest.mark.parametrize("source,outcome", [("INBOX", "CLAIMED"), ("PBX", "BRIDGED")])
def test_verified_claim_checks_source_record(source, outcome):
    event = replace(CLAIM, source=source)
    evidence = dict(thread=event.thread, attempt=event.attempt, actor=event.actor,
                    expected_epoch=event.expected_epoch, accepted=event.accepted_evidence,
                    connected=event.connected_evidence, outcome=outcome)
    records = {(source, event.event_id): evidence}

    def read(channel, key):
        return records.get((channel, key))

    ownership.verified_claim(event, read_evidence=read)
    for change in (dict(actor=ref(55)), dict(attempt=ref(99)), dict(thread=ref(88)),
                   dict(connected_evidence=ref(33)), dict(expected_epoch=7), dict(event_id="late")):
        with pytest.raises(PermissionError):
            ownership.verified_claim(replace(event, **change), read_evidence=read)
    evidence["outcome"] = "RINGING"
    with pytest.raises(PermissionError):
        ownership.verified_claim(event, read_evidence=read)


def test_resume_rereads_every_scope_without_reusing_input():
    calls = []

    def read(name, thread, epoch):
        calls.append((name, thread, epoch))
        return ref(20 + len(calls))

    result = ownership.read_resume_evidence(RESUME, read)
    assert calls == [(name, RESUME.thread, 7) for name in
                     ("updates", "sources", "authorization", "work", "receipts")]
    assert result["updates"] != RESUME.updates_read
    for missing in result:
        with pytest.raises(ValueError):
            ownership.read_resume_evidence(
                RESUME, lambda key, *_: dict(ref(1), tenant_id=ref(91)["id"]) if key == missing else ref(1))


def test_expiry_suspends_without_reassigning_human_responsibility():
    human = apply(apply(apply(AI, REQUEST), QUEUE), CLAIM)
    expiry = replace(RETURN, kind="EXPIRE", suspended_until="2026-12-22T01:00:00Z")
    with pytest.raises(ValueError, match="expiry"):
        apply(human, expiry, now=NOW)
    suspended = apply(human, expiry, now=END)
    assert suspended == dict(human, state="SUSPENDED", owner_epoch=7, expires_at=expiry.suspended_until)
    with pytest.raises(ValueError):
        ownership.check_ai_reply(suspended, **dict(DRAFT, expected_epoch=7, now=END))
    with pytest.raises(ValueError):
        apply(suspended, RESUME, now=END)


def test_expired_suspension_can_be_suspended_again_then_closed():
    until, later = "2026-12-22T01:00:00Z", "2026-12-23T01:00:00Z"
    human = apply(apply(apply(AI, REQUEST), QUEUE), CLAIM)
    expiry = replace(RETURN, kind="EXPIRE", suspended_until=until)
    suspended = apply(human, expiry, now=END)
    again = replace(expiry, event_id="again", expected_epoch=7, suspended_until=later)
    close = replace(again, kind="CLOSE", event_id="close", suspended_until=None)

    # 停用期限內不得再停用。期限一到，關閉仍由 check_lease 攔下。
    with pytest.raises(ValueError, match="expiry fence"):
        apply(suspended, again, now=END)
    with pytest.raises(ValueError, match="expired lease"):
        apply(suspended, close, now=until)
    for change, match in ((dict(suspended_until=None), "expiry fence"), (dict(suspended_until=until), "expired lease"),
                          (dict(expected_epoch=6), "expiry fence"), (dict(expected_epoch=8), "expiry fence"),
                          (dict(thread=ref(99)), "expiry fence"), (dict(attempt=ref(99)), "handoff attempt"),
                          (dict(suspended_until="2026-12-23T01:00:00"), "timestamp")):
        with pytest.raises(ValueError, match=match):
            apply(suspended, replace(again, **change), now=until)
    with pytest.raises(ValueError, match="replayed"):
        apply(suspended, again, now=until, applied_event_ids=frozenset({"again"}))
    with pytest.raises(ValueError):
        apply(suspended, again, now=until, tenant_id=ref(99)["id"])

    renewed = apply(suspended, again, now=until)
    assert renewed == dict(human, state="SUSPENDED", owner_epoch=8, expires_at=later)
    for epoch in (7, 8):
        with pytest.raises(ValueError):
            ownership.check_ai_reply(renewed, **dict(DRAFT, expected_epoch=epoch, now=until))
    for kind in ("REQUEST", "CLAIM", "RETURN", "RESUME", "SUSPEND"):
        with pytest.raises(ValueError):
            apply(renewed, replace(CLAIM, kind=kind, event_id=kind, expected_epoch=8), now=until)
    closed = apply(renewed, replace(close, expected_epoch=8), now=until)
    assert closed == dict(renewed, state="CLOSED", owner_epoch=9)
    with pytest.raises(ValueError, match="^closed$"):
        apply(closed, replace(again, event_id="late", expected_epoch=9, suspended_until="2026-12-24T01:00:00Z"), now=later)


def test_tool_commit_reloads_lease_and_execution_before_submit(monkeypatch):
    from db.repository import approval_repository, conversation_repository
    from tests.full_v1.contracts import test_thread_scope as data

    # 只替代 PG 讀取及外部接收端，沿用正式 proposal、identity 與 execution 判定。
    monkeypatch.setattr(conversation_repository, "scope", lambda _: (TENANT, "MOCK"))
    monkeypatch.setattr(approval_repository, "lock_authority", lambda *_: None)
    monkeypatch.setattr(ownership, "database_now", lambda _: data.NOW)
    lease = data.LEASE.copy()
    monkeypatch.setattr(ownership, "locked_lease", lambda *_: lease)
    execution = dict(data.OLD, owner=dict(actor_kind="AI_AGENT", actor_id=data.ref(11)["id"]),
                     owner_revision=1, scope="EXECUTION", case=data.ref(13), work=data.ref(14))
    current = dict(proposal=data.PROPOSAL, context=data.CONTEXT, link=data.LINK, ownership=execution)
    submissions = []

    def commit():
        ownership.commit_ai_tool(None, proposal=data.PROPOSAL, reload_authority=lambda *_: current,
                                 submit=lambda _, p: submissions.append(p))

    commit()
    for change in (dict(owner_epoch=4), dict(expires_at=data.NOW)):
        lease.update(change)
        with pytest.raises(ValueError):
            commit()
        lease.update(data.LEASE)
    execution.update(owner_revision=2)
    with pytest.raises(ValueError):
        commit()
    assert submissions == [data.PROPOSAL]
