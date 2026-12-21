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
