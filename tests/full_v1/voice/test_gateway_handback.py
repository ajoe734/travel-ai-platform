"""合成資料庫交易及投影，沿用正式 Gateway、交還與五項重讀。"""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest
from psycopg.pq import TransactionStatus

from connectors.voice_gateway.types import ControlOwner, SessionState, TransferState
from db.repository import case_repository, outbox_inbox_repository, voice_repository
from db.repository.full_v1 import thread_scope
from services.conversations import ownership
from services.conversations.transfer_evidence import TransferAttemptEvidence
from services.voice.gateway_store import GatewayStore
from tests.full_v1.voice.test_travel_gateway import (
    event, native as native, ringing as ringing, uid,
)


READS = ["updates", "sources", "authorization", "work", "receipts"]


class HandbackTransaction:
    """替代資料庫，提交失敗保留真人原狀，提交回應遺失保留已寫入的兩筆租約。"""

    def __init__(self, route, local, bridge, monkeypatch):
        self.route = route
        self.info = SimpleNamespace(transaction_status=TransactionStatus.INTRANS)
        self.tenant = route.binding.tenant_id
        self.human = self.actor = uid()
        self.assistant = uid()
        self.local, self.bridge, self.accepted = local, bridge, uid()
        self.connection = SimpleNamespace(verified=True, provider_result_ref=bridge)
        self.fail = self.missing = None
        self.open = False
        self.reads, self.events, self.writes = [], [], []
        self.session = dict(status="CLOSED", case_owner_revision=0)
        self.case = dict(owner_revision=1, current_owner=dict(actor_kind="HUMAN_MERCHANT", actor_id="transfer:" + local))
        self.lease = dict(schema_version="1.1", tenant_id=self.tenant, thread=self.ref(route.binding.thread_id),
                          owner=self.ref(self.actor), owner_epoch=3, state="HUMAN_ACTIVE",
                          handoff_attempt=self.ref(local), accepted_evidence=self.ref(self.accepted),
                          connected_evidence=self.ref(bridge), expires_at="2099-01-01T00:00:00Z")
        monkeypatch.setattr(ownership, "locked_lease", lambda *_: self.lease)
        monkeypatch.setattr(ownership, "database_now", lambda _: "2026-12-24T00:00:00Z")
        monkeypatch.setattr(voice_repository, "lock_session_and_case", lambda *_a, **_kw: (self.session, self.case))
        monkeypatch.setattr(thread_scope, "append_lease", self.append_lease)
        monkeypatch.setattr(outbox_inbox_repository, "append_next_outbox_event", self.outbox)
        monkeypatch.setattr(case_repository, "take_over_ownership", self.take_over)

    def ref(self, identifier):
        return dict(tenant_id=self.tenant, id=identifier)

    @contextmanager
    def transaction(self, route):
        assert not self.open
        saved = deepcopy((self.lease, self.case, self.session, self.events))
        self.open = True
        try:
            yield self
            if self.fail == "before":
                raise ConnectionError("commit failed")
        except Exception:
            self.lease, self.case, self.session, self.events = saved
            raise
        finally:
            self.open = False
        if self.fail == "after":
            raise ConnectionError("commit response lost")

    def reader(self, name, thread, epoch):
        assert self.open and thread == self.lease["thread"] and epoch == 4
        self.reads.append(name)
        if self.missing == name:
            raise PermissionError("missing " + name)
        return self.ref(uid())

    def execute(self, sql, params=()):
        assert self.open
        sql = " ".join(sql.split())
        if "SELECT owner_id::text FROM reply_lease" in sql:
            assert params == (self.tenant, self.route.binding.thread_id, 1)
            row = (self.assistant,)
        elif "current_setting('app.tenant_id'" in sql:
            row = (self.tenant, self.actor)
        elif "current_setting('app.actor_id'" in sql:
            row = (self.actor,)
        elif "LEFT JOIN reply_lease after" in sql:
            assert params[:4] == (4, 3, self.tenant, self.route.binding.thread_id)
            owner = (self.human, self.local, self.accepted, self.bridge)
            return SimpleNamespace(fetchall=lambda: [
                (p, "AI_RESUME_PENDING", *owner, "HUMAN_ACTIVE", *owner)
                for p in self.events if p["event_id"] == params[4]])
        elif "SELECT 1 FROM outbox_event" in sql and "NOT IN" in sql:
            row = (1,) if any(p["event_id"] != params[2] and p["owner_epoch"] == params[3]
                              for p in self.events) else None
        elif "SELECT 1 FROM outbox_event" in sql:
            row = (1,) if any(p["event_id"] == params[-1] for p in self.events) else None
        elif "SELECT payload FROM outbox_event" in sql:
            return SimpleNamespace(fetchall=lambda: [(p,) for p in self.events if p["event_id"] == params[2]
                                                     or len(params) > 3 and p["owner_epoch"] == params[3]])
        elif "UPDATE voice_session" in sql:
            assert self.session["status"] == "CLOSED" and params == (2, self.tenant, self.route.session_id)
            self.session.update(status="ACTIVE", case_owner_revision=params[0])
            self.writes.append("session")
            return SimpleNamespace(rowcount=1)
        else:
            raise AssertionError(sql)
        return SimpleNamespace(fetchone=lambda: row)

    def append_lease(self, conn, result, *, expected_epoch):
        assert self.lease["owner_epoch"] == expected_epoch
        self.writes.append(result["state"])
        self.lease = result

    def outbox(self, conn, **data):
        assert data["event_type"] == "Thread.LeaseEvent"
        self.events.append(data["payload"])

    def take_over(self, conn, **change):
        assert change["expected_owner_revision"] == self.case["owner_revision"] == 1
        self.writes.append("case")
        self.case.update(current_owner=change["new_owner"], owner_revision=2)
        return 2


@pytest.fixture
def connected(ringing, monkeypatch):
    gw, projection, route, pg, transfer = ringing
    bridge = uid()
    gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref=bridge)
    projection.route = replace(route, owner_epoch=2)
    tx = HandbackTransaction(projection.route, pg.linked[0], bridge, monkeypatch)
    gw.store = GatewayStore(voice=None, transaction=tx.transaction, agent_options=None, segment=None,
                            resume_reader=tx.reader)
    monkeypatch.setattr(gw.store, "_lock", lambda *_: None)

    def attempt(conn, r, remote):
        local = pg.transfer_id(conn, r, remote)
        return TransferAttemptEvidence(local, "CONNECTED" if tx.connection else "FAILED", tx.connection)

    monkeypatch.setattr(gw.store, "attempt_evidence", attempt)
    monkeypatch.setattr(gw.store, "record", projection.record)
    return gw, projection, tx, transfer


def interrupt(connected, monkeypatch, failure):
    gw, projection, tx, transfer = connected
    tx.fail = failure
    if failure == "gateway":
        release = gw.boundary.release_human_owner

        def lose_reply(**kwargs):
            release(**kwargs)
            raise ConnectionError("gateway response lost")

        monkeypatch.setattr(gw.boundary, "release_human_owner", lose_reply)
    with pytest.raises(ConnectionError):
        gw.release(*transfer)
    tx.fail = None
    assert tx.reads == READS
    assert gw.boundary.get_session(**tx.route.gateway()).control_owner is ControlOwner.AI
    assert tx.lease["state"] == ("AI_ACTIVE" if failure == "after" else "HUMAN_ACTIVE")
    tx.reads.clear()
    tx.writes.clear()
    monkeypatch.setattr(gw.boundary, "release_human_owner", lambda **_: pytest.fail("不可重送交還"))


@pytest.mark.parametrize("failure,updated_directory", [
    ("gateway", False), ("before", False), ("after", False), ("after", True),
])
def test_handback_replays_once_with_the_same_human_and_fresh_reads(connected, monkeypatch, failure, updated_directory):
    gw, projection, tx, transfer = connected
    interrupt(connected, monkeypatch, failure)
    resumed = replace(tx.route, owner_epoch=3, thread_epoch=5)
    if updated_directory:
        projection.route = resumed
    callbacks = gw.boundary.list_callbacks(**tx.route.gateway())
    released, = [c for c in callbacks if c.event_type == "human_owner_released"]
    assert released.payload["human_actor_ref"] == tx.actor
    record = gw.release(*transfer)
    assert record.state is SessionState.ACTIVE and record.owner_epoch == 3
    assert tx.reads == READS
    assert tx.writes == ([] if failure == "after" else ["AI_RESUME_PENDING", "AI_ACTIVE", "case", "session"])
    assert tx.session == dict(status="ACTIVE", case_owner_revision=2)
    assert tx.case["current_owner"] == dict(actor_kind="AI_AGENT", actor_id=tx.assistant)
    assert [e["kind"] for e in tx.events] == ["RETURN", "RESUME"]
    assert tx.events[-1]["event_id"] == released.payload["refreshed_state_ref"]
    assert gw.boundary.list_callbacks(**tx.route.gateway()) == callbacks
    projection.route = resumed
    assert gw.ingest(replace(event(resumed, 1, "input_speech_started"), owner_epoch=3))["status"] == "ok"
    with pytest.raises(PermissionError, match="not a connected human transfer"):
        gw.release(*transfer)


@pytest.mark.parametrize("failure", ["before", "after"])
@pytest.mark.parametrize("missing", READS + ["other_actor", "other_transfer"])
def test_handback_replay_stays_unresolved_without_matching_authority(connected, monkeypatch, failure, missing):
    gw, _, tx, transfer = connected
    interrupt(connected, monkeypatch, failure)
    before = deepcopy((tx.lease, tx.session, tx.case, tx.events))
    if missing == "other_actor":
        tx.actor = uid()
    elif missing == "other_transfer":
        transfer = (*transfer[:2], "other")
    else:
        tx.missing = missing
    with pytest.raises(PermissionError):
        gw.release(*transfer)
    assert (tx.lease, tx.session, tx.case, tx.events) == before
    with pytest.raises(PermissionError):
        gw.ingest(replace(event(tx.route, 1, "input_speech_started"), owner_epoch=2))


@pytest.mark.parametrize("fault", [
    "absent", "duplicate", "other_session", "wrong_actor", "blank_actor",
    "other_release", "blank_release", "wrong_epoch", "changed_grant",
])
def test_handback_receipt_must_match_the_original_session_and_actor(connected, monkeypatch, fault):
    gw, projection, tx, transfer = connected
    interrupt(connected, monkeypatch, "before")
    original = gw.boundary.list_callbacks

    def callbacks(**scope):
        assert not tx.open and scope == tx.route.gateway()
        cb, = [c for c in original(**scope) if c.event_type == "human_owner_released"]
        if fault == "absent":
            return ()
        if fault == "duplicate":
            return cb, cb
        if fault == "changed_grant":
            projection.route = replace(tx.route, identity_grant_id=uid())
        if fault == "wrong_actor":
            cb.payload["human_actor_ref"] = uid()
        if fault == "blank_actor":
            cb.payload["human_actor_ref"] = "  "
        if fault == "other_release":
            cb.payload["refreshed_state_ref"] = uid()
        if fault == "blank_release":
            cb.payload["refreshed_state_ref"] = ""
        if fault == "wrong_epoch":
            cb.payload["owner_epoch"] = 4
        return (replace(cb, voice_session_id=uid()) if fault == "other_session" else cb,)

    monkeypatch.setattr(gw.boundary, "list_callbacks", callbacks)
    with pytest.raises(PermissionError):
        gw.release(*transfer)
    assert tx.lease["state"] == "HUMAN_ACTIVE" and not tx.events and not tx.writes


@pytest.mark.parametrize("fault", [
    "no_return", "no_resume", "duplicate_resume", "wrong_epoch", "missing_read", "extra_read", "other_bridge",
    "different_assistant", "stale_case", "expired_lease", "changed_thread", "no_connection", "stale_connection",
])
def test_lost_ack_requires_durable_handback_and_current_case(connected, monkeypatch, fault):
    gw, projection, tx, transfer = connected
    interrupt(connected, monkeypatch, "after")
    if fault == "no_return":
        tx.events.pop(0)
    elif fault == "other_bridge":
        tx.events[0]["connected"] = tx.ref(uid())
    elif fault == "no_resume":
        tx.events.pop()
    elif fault == "duplicate_resume":
        tx.events.append(dict(tx.events[-1], event_id=uid()))
    elif fault == "wrong_epoch":
        tx.events[-1]["owner_epoch"] = 4
    elif fault == "missing_read":
        tx.events[-1]["reads"].pop("receipts")
    elif fault == "extra_read":
        tx.events[-1]["reads"]["extra"] = tx.ref(uid())
    elif fault == "different_assistant":
        tx.events[-1]["actor"] = tx.ref(uid())
    elif fault == "stale_case":
        tx.case["owner_revision"] += 1
    elif fault == "expired_lease":
        tx.lease["expires_at"] = "2026-12-01T00:00:00Z"
    elif fault == "no_connection":
        tx.connection = None
    elif fault == "stale_connection":
        tx.events[-1]["connected"] = tx.ref(uid())
    else:
        projection.route = replace(tx.route, owner_epoch=3, thread_epoch=8)
    with pytest.raises((PermissionError, ValueError)):
        gw.release(*transfer)
    assert not tx.writes and gw._routes[transfer[:2]] == tx.route


def test_handback_rejects_mismatched_connection_ref_before_mutating_state(connected):
    gw, _, tx, transfer = connected
    tx.connection = SimpleNamespace(verified=True, provider_result_ref=uid())
    with pytest.raises(PermissionError, match="unverified transfer handback"):
        gw.release(*transfer)
    assert tx.lease["state"] == "HUMAN_ACTIVE" and not tx.events and not tx.writes
