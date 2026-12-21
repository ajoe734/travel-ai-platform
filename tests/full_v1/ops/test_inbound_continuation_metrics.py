"""以正式文字入口驗證接續觀測，模擬驗簽、連線及 ACK。"""
import logging
from dataclasses import replace

import pytest

from connectors.messaging.text import ReplayConflictError
from services.conversations.identity_resolution import CaseView, IdentityResolver
from tests.full_v1.delivery.test_verified_ingress import (
    CASE, TENANT, ObservableConnection, Verifier, receive, resolver, uid, verified,
)

LOGGER = "services.ops.inbound_continuation_metrics"


@pytest.fixture
def records(caplog):
    caplog.set_level(logging.INFO, logger="services.ops")
    return lambda name=LOGGER: [r.msg for r in caplog.records if r.name == name]


def test_created_with_and_without_continuation(records):
    for index, lookup in enumerate((resolver(), IdentityResolver(lambda _: None, lambda *_: None))):
        event = verified(source=f"source-{index}", raw={"audio": "private", "email": "private"})
        result = receive(Verifier(event, []), resolver_instance=lookup, acknowledge=lambda _: None)
        assert result.receipt.outcome == "CREATED"
        assert isinstance(result.continuation, CaseView) if index == 0 else result.continuation is None

    assert records("services.ops.inbound_metrics") == [
        {"event": "verified_text_inbound", "tenant_id": TENANT, "outcome": "CREATED"},
    ] * 2
    assert records() == [
        {"event": "verified_text_continuation", "tenant_id": TENANT, "outcome": outcome}
        for outcome in ("CONTINUED", "NOT_CONTINUED")
    ]


def test_no_case_target_is_undetermined(records):
    base = verified()
    event = replace(base, binding=replace(base.binding, case_id=None))

    class UnboundSession(ObservableConnection):
        def execute(self, sql, args=()):
            result = super().execute(sql, args)
            if "SELECT s.id,s.conversation_id,s.provider_ref" in " ".join(sql.split()):
                row, = result.row
                result.row = [(*row[:4], None, None)]
            return result

    result = receive(Verifier(event, []), conn=UnboundSession(), acknowledge=lambda _: None)
    assert result.receipt.outcome == "CREATED" and result.continuation is None
    assert records() == []


@pytest.mark.parametrize("view", [
    object(), CaseView(uid(50), CASE, "private", (), ()), CaseView(TENANT, uid(51), "private", (), ()),
])
def test_invalid_or_out_of_scope_result_is_not_a_decision(records, view):
    class InvalidResolver:
        def resolve(self, message):
            return view

    result = receive(Verifier(verified(), []), resolver_instance=InvalidResolver(), acknowledge=lambda _: None)
    assert result.acknowledged and records() == []


def test_rejections_commit_failure_and_replay(records):
    base = verified()
    conn = ObservableConnection()
    verifier = Verifier(base, [])
    acks = []

    def ack(receipt):
        acks.append(receipt.outcome)

    with pytest.raises(RuntimeError, match="commit failed"):
        receive(verifier, conn=ObservableConnection(fail_commit=True), acknowledge=ack)
    assert records() == acks == []

    def lost_ack(receipt):
        assert conn.calls[-1] == "COMMIT"
        assert records() == [
            {"event": "verified_text_continuation", "tenant_id": TENANT, "outcome": "CONTINUED"}
        ]
        raise ConnectionError("lost ACK")

    with pytest.raises(ConnectionError, match="lost ACK"):
        receive(verifier, conn=conn, acknowledge=lost_ack)
    replay = receive(verifier, conn=conn, acknowledge=ack)
    changed = replace(base, envelope=replace(base.envelope, text="變更"))
    with pytest.raises(ReplayConflictError):
        receive(Verifier(changed, []), conn=conn, acknowledge=ack, previous_thread=replay.mapped.thread)
    conflict = receive(Verifier(verified(raw={"changed": True}), []), conn=conn, acknowledge=ack)
    assert conflict.receipt.outcome == "CONFLICT"
    assert acks == ["DUPLICATE"]
    assert len(records()) == 1


def test_continuation_logger_failure_preserves_receipt_and_ack(records, monkeypatch):
    attempts = []
    acks = []

    def fail(record):
        attempts.append(record["outcome"])
        raise RuntimeError("unavailable")

    monkeypatch.setattr(logging.getLogger(LOGGER), "info", fail)
    result = receive(Verifier(verified(), []), acknowledge=acks.append)
    assert result.acknowledged and acks == [result.receipt]
    assert attempts == ["CONTINUED"]
    assert [r["outcome"] for r in records("services.ops.inbound_metrics")] == ["CREATED"]
