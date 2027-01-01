"""Synthetic transport. The PG projection/authorization snapshot is supplied by the fixture."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import gc
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.ragflow import RagflowConfig, UrllibRagflowTransport, default_read_capability
from connectors.voice_gateway import VoiceGatewayBoundary
from connectors.voice_gateway.boundary import CatalogIsolationError
from connectors.voice_gateway.errors import HandoffIsolationError
from connectors.voice_gateway.types import (
    ControlOwner, MediaEventEnvelope, TransferState, TransportKind, VerificationTier,
    media_event_payload_hash, SessionState,
)
from services.conversations import agent
from services.conversations.context import ScopedReceipt
from services.ops.canary import CanaryClosed, CanaryRegistry, ChannelFlag
from services.voice.errors import VoiceStateConflict
from services.voice.gateway import NativeTurn, TravelGateway, VoiceRoute
from services.voice.gateway_store import GatewayStore, playback_reference, Segment
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding


def uid():
    return str(uuid4())


class Projection:
    def __init__(self):
        self.route = VoiceRoute(TrustedVoiceBinding(*(uid() for _ in range(7))), uid(), uid(), uid(),
                                1, 1, TransportKind.PBX_ARI_EXTERNAL_MEDIA, VerificationTier.CONTRACT_UNIT)
        self.events = []
        self.turn_id = uid()
        self.read_count = 0

    def validate(self, route):
        assert route == self.route

    def record(self, route, event, result, *, retain):
        self.events.append((event.kind, result))

    def turn(self, route, item, generation, key, tool, *, admit=True):
        if item != "utterance":
            raise PermissionError
        return NativeTurn(self.turn_id, item, generation, 1, 1, key)

    def execution(self, route, turn, tool, *, deadline):
        self.read_count += 1
        return dict(transaction=nullcontext, read=lambda _: self.view, holder="test")

    def resume(self, route, challenge_id, proof):
        return {"session": route.session_id} if proof == "verified" else None


def event(route, seq, kind, **payload):
    return MediaEventEnvelope(
        event_version="1.0", event_id=f"event-{seq}", source_event_id=f"source-{seq}", sequence=seq,
        **route.gateway(), transport=route.transport, verification_tier=route.tier,
        connection_generation=1, owner_epoch=1, playback_generation=1, playback_sequence=0,
        response_id="response", item_id="utterance", call_id=f"call-{seq}", kind=kind,
        occurred_at="2026-12-21T00:00:00Z", payload_hash=media_event_payload_hash(payload), payload=payload)


@pytest.fixture
def native():
    store = Projection()
    r = store.route
    b = r.binding
    gw = TravelGateway(VoiceGatewayBoundary(), tenants=[b.tenant_id], resolve=lambda *_: store.route, store=store)
    gw.connect(b.tenant_id, b.provider_ref, dict(connection_id="dev", channel="PJSIP/dev", format="ulaw",
                                                optimal_frame_size=160, ptime_ms=20))
    return gw, store, r


@pytest.mark.parametrize("audio_available", [True, False])
def test_gateway_query_progress_passes_trusted_audio_once(native, monkeypatch, audio_available):
    """網關是唯一的等待提示入口：無音訊仍寫文字事件，但不得建立播放列。"""
    from db.repository import outbox_inbox_repository, voice_repository

    gateway, store, route = native
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    voice, conn, enqueue, saved = VoiceService(clock=lambda: now), Mock(), Mock(), []
    conn.execute.return_value.fetchone.return_value = None

    def save(_conn, **row):
        saved.append(row)
        conn.execute.return_value.fetchone.return_value = (
            row["sequence"], row["event_type"], datetime.fromisoformat(row["occurred_at"]), row["payload"])

    case = dict(owner_revision=1, demand_revision=1, current_owner=dict(actor_kind="AI_AGENT", actor_id=uid()))
    monkeypatch.setattr(store, "control", lambda _: nullcontext((conn, voice)), raising=False)
    monkeypatch.setattr(voice_repository, "lock_session_and_case",
                        lambda *_args, **_kwargs: (dict(status="ACTIVE", case_owner_revision=1), case))
    monkeypatch.setattr(voice_repository, "resume_count", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(voice_repository, "create_playback", enqueue)
    monkeypatch.setattr(outbox_inbox_repository, "append_outbox_event", save)
    args = (route.binding.tenant_id, route.binding.provider_ref)
    query = dict(generation=1, demand_revision=1, query_id="price", topic="PRICE", audio_available=audio_available)

    assert gateway.query_progress(*args, **query, event="STARTED") is None
    now += timedelta(milliseconds=1999)
    assert gateway.query_progress(*args, **query, event="WAITING") is None
    now += timedelta(milliseconds=1)
    prompt = gateway.query_progress(*args, **query, event="WAITING")
    text = "正在查詢最新報價，請稍候。"
    assert prompt == dict(text=text, speech=text if audio_available else None,
                          playback_id=enqueue.call_args.kwargs["playback_id"] if audio_available else None)
    assert enqueue.call_count == int(audio_available)
    # 已消耗的文字等待不可因媒體恢復或 Gateway 重建而補播。
    assert gateway.query_progress(*args, **dict(query, audio_available=True), event="WAITING") is None
    rebuilt = TravelGateway(VoiceGatewayBoundary(), tenants=[args[0]], resolve=lambda *_: route, store=store)
    rebuilt.connect(*args, dict(connection_id="rebuilt", channel="PJSIP/rebuilt", format="ulaw",
                                optimal_frame_size=160, ptime_ms=20))
    assert rebuilt.query_progress(*args, **dict(query, audio_available=True), event="WAITING") is None
    assert enqueue.call_count == int(audio_available)
    assert [row["event_type"] for row in saved] == ["VoiceQueryStarted", "VoiceQueryWaiting"]
    assert saved[1]["payload"]["playback_id"] == prompt["playback_id"]


@pytest.mark.parametrize("value", [0, 1, None, "false"])
def test_gateway_query_progress_rejects_non_boolean_audio(native, value):
    gateway, _, route = native
    with pytest.raises(ValueError, match="audio_available"):
        gateway.query_progress(route.binding.tenant_id, route.binding.provider_ref, generation=1,
                               demand_revision=1, query_id="price", event="WAITING", topic="PRICE",
                               audio_available=value)


def test_gateway_query_progress_completion_before_waiting_is_terminal(native, monkeypatch):
    """完成先到要從 Gateway 寫終態，後到的兩秒計時器不能再提示。"""
    from db.repository import outbox_inbox_repository, voice_repository

    gateway, store, route = native
    now, rows = datetime(2026, 12, 21, tzinfo=timezone.utc), {}

    class QueryConn:
        def execute(self, _sql, params=()):
            return SimpleNamespace(fetchone=lambda: rows.get(params[1]))

    conn, voice = QueryConn(), VoiceService(clock=lambda: now)
    case = dict(owner_revision=1, demand_revision=1, current_owner=dict(actor_kind="AI_AGENT", actor_id=uid()))

    def save(_conn, **row):
        rows[row["aggregate_id"]] = (row["sequence"], row["event_type"],
                                       datetime.fromisoformat(row["occurred_at"]), row["payload"])

    monkeypatch.setattr(store, "control", lambda _: nullcontext((conn, voice)), raising=False)
    monkeypatch.setattr(voice_repository, "lock_session_and_case",
                        lambda *_args, **_kwargs: (dict(status="ACTIVE", case_owner_revision=1), case))
    monkeypatch.setattr(voice_repository, "resume_count", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(outbox_inbox_repository, "append_outbox_event", save)
    args = (route.binding.tenant_id, route.binding.provider_ref)
    query = dict(generation=1, demand_revision=1, query_id="completed-first", topic="PRICE", audio_available=False)
    assert gateway.query_progress(*args, **query, event="STARTED") is None
    assert gateway.query_progress(*args, **query, event="COMPLETED") is None
    now += timedelta(seconds=3)
    assert gateway.query_progress(*args, **query, event="WAITING") is None
    assert [row[1] for row in rows.values()] == ["VoiceQueryCompleted"]


def test_gateway_query_progress_rejects_old_generation_inactive_and_cross_tenant(native):
    """世代、連線狀態與 tenant 邊界都必須在 Gateway 層阻止等待事件。"""
    gateway, _, route = native
    args = (route.binding.tenant_id, route.binding.provider_ref)
    query = dict(demand_revision=1, query_id="price", event="WAITING", topic="PRICE", audio_available=False)
    gateway.ingest(event(route, 1, "disconnected"))
    assert gateway.query_progress(*args, generation=1, **query) is None
    record, _ = gateway.reconnect(*args, challenge_id=uid(), proof="verified")
    assert record.connection_generation == 2
    assert gateway.query_progress(*args, generation=1, **query) is None
    with pytest.raises(PermissionError, match="unverified voice session"):
        gateway.query_progress(uid(), args[1], generation=2, **query)


def test_gateway_query_progress_stays_silent_after_human_takeover(native):
    from connectors.voice_gateway.types import TransferState

    gateway, store, route = native
    args = (route.binding.tenant_id, route.binding.provider_ref)
    remote = gateway.boundary.request_transfer(**route.gateway(), target_queue="travel:desk", operation_key=uid())
    record = gateway.boundary.apply_transfer_result(
        **route.gateway(), transfer_id=remote.transfer_id, state=TransferState.BRIDGED_CONNECTED,
        connected_evidence_ref="bridge")
    store.route = replace(route, owner_epoch=record.owner_epoch_after)
    gateway._routes[args] = store.route
    assert gateway.query_progress(*args, generation=1, demand_revision=1, query_id="price", event="WAITING",
                                  topic="PRICE", audio_available=False) is None


def test_receipt_survives_barge_in_and_reconnect(native, monkeypatch):
    gw, store, r = native
    b = r.binding
    binding = dict(tenant_id=b.tenant_id, environment="MOCK", subject=r.subject_id, thread=b.thread_id,
                   case=b.case_id, work=uid(), resource=uid(), purpose="BOOK")
    receipt = dict(tenant_id=b.tenant_id, id=uid())
    original = dict(binding=binding, receipt=receipt, business_key="travel:original:1", status="PENDING")
    row = ScopedReceipt(binding, original, {}, dict(operation="book"))
    store.view = agent.View(binding, [], [], [row])
    # Replace only the PG snapshot. run_turn selects the existing receipt and never enters _Dispatch.
    monkeypatch.setattr(agent, "_snapshot", lambda conn, read: (
        read(conn), dict(receipts=[receipt], open_proposals=[]), None))
    gw.ingest(event(r, 1, "input_transcript"))
    gw.ingest(event(r, 2, "response_started"))
    gw.ingest(event(r, 3, "audio_output", duration_ms=20))
    tool = event(r, 4, "tool_proposal",
                 tool_name="booking.propose", arguments={}, business_operation_key="travel:original:1")
    result = gw.ingest(tool)["result"]
    assert result["data"] == dict(receipt_id=receipt["id"], status="PENDING")
    assert result["correlation_ref"] == "call-4" and result["evidence_refs"] == [store.turn_id]
    assert gw.ingest(event(r, 5, "barge_in_truncated"))["flush"]["new_generation"] == 2
    late = event(r, 6, "tool_proposal", tool_name="booking.propose", arguments={}, business_operation_key="travel:late:1")
    assert gw.ingest(late)["code"] == "stale_response_ignored"
    assert gw.ingest(event(r, 7, "audio_output", duration_ms=20))["status"] == "diagnostic"
    gw.ingest(event(r, 8, "disconnected"))
    with pytest.raises(PermissionError):
        gw.reconnect(b.tenant_id, b.provider_ref, challenge_id=uid(), proof="bad")
    record, continuation = gw.reconnect(b.tenant_id, b.provider_ref, challenge_id=uid(), proof="verified")
    assert record.connection_generation == 2 and continuation["session"] == r.session_id
    with pytest.raises(PermissionError):
        gw.ingest(tool)
    saved = gw.boundary.get_operation_receipt(**r.gateway(), operation_ref=receipt["id"],
        conversation_thread_id=b.thread_id, case_id=b.case_id, principal_grant_ref=record.principal_grant_ref)
    assert saved.data == result["data"] and store.read_count == 1
    assert record.state is SessionState.ACTIVE


@pytest.mark.parametrize("change", [dict(tenant_id=uid()), dict(verification_tier=VerificationTier.REAL_MEDIA_CARRIER),
                                    dict(owner_epoch=2), dict(transport=TransportKind.SIP_TRUNK), dict(catalog_id="other")])
def test_foreign_event_is_never_persisted(native, change):
    gw, store, r = native
    with pytest.raises(PermissionError):
        gw.ingest(replace(event(r, 1, "input_transcript"), **change))
    assert store.events == []


def test_identity_switch_and_async_media_rejected(native):
    gw, store, r = native
    store.route = replace(r, subject_id=uid())
    with pytest.raises(PermissionError):
        gw.ingest(event(r, 1, "input_transcript"))
    for transport in ("SIP_TEST", "AUDIO_MESSAGE"):
        with pytest.raises(ValueError):
            replace(r, transport=transport)


def test_separate_media_rights(native):
    _, _, r = native
    now = datetime.now(timezone.utc)
    grant = dict(**r.local(), case_id=r.binding.case_id, role="CASE_AGENT", purpose="CASE_REVIEW",
                 expires_at=now + timedelta(seconds=1), audio_ref="manifest", recording_status="RECORDING")
    assert playback_reference(route=r, access=lambda _: grant, now=now) == "manifest"
    for change in (dict(expires_at=now), dict(role="GUEST"), dict(purpose="MARKETING"),
                   dict(recording_status="NOTICE_GIVEN"), dict(session_id=uid()), dict(tenant_id=uid())):
        with pytest.raises(PermissionError):
            playback_reference(route=r, access=lambda _: dict(grant, **change), now=now)
    for confidence in (True, 1.1, float("nan")):
        with pytest.raises(ValueError):
            Segment("zh-TW", confidence, "FINAL")


def test_retry_projection_without_dispatching_again(native, monkeypatch):
    gw, store, route = native
    original = store.record
    attempts = []
    grant = replace(gw.boundary.get_recording_state(**route.gateway()), transcript_retention_allowed=True)
    reads = Mock(return_value=grant)
    monkeypatch.setattr(gw.boundary, "get_recording_state", reads)

    def transient(route, media, result, *, retain):
        attempts.append((media.source_event_id, retain))
        if len(attempts) == 1:
            raise ConnectionError("projection unavailable")
        original(route, media, result, retain=retain)

    monkeypatch.setattr(store, "record", transient)
    media = event(route, 1, "input_transcript", text="synthetic")
    with pytest.raises(ConnectionError):
        gw.ingest(media)
    for changed in (replace(media, item_id="other"), replace(media, payload={"text": "changed"})):
        with pytest.raises(PermissionError, match="exact replay"):
            gw.ingest(changed)
    assert gw.ingest(media)["status"] == "ok"
    assert gw.ingest(media)["code"] == "duplicate_event_ignored"
    assert attempts == [("source-1", True), ("source-1", True)]
    assert reads.call_count == 2
    assert len(store.events) == 1


@pytest.mark.parametrize(("consents", "retentions"), [
    pytest.param((None, True, True), [False, False], id="initial"),
    pytest.param((True, None, True), [True, False], id="replay"),
    pytest.param((True, False, True), [True, False, False], id="revoked"),
])
def test_pending_media_never_regains_transcript_rights(native, monkeypatch, consents, retentions):
    """補記若遇撤回或查不到同意，後續授權不能追溯到這個回合。"""
    gw, store, route = native
    media = event(route, 1, "input_transcript", text="合成語音")
    key = media.tenant_id, media.voice_session_id
    state = gw.boundary.get_recording_state(**route.gateway())
    reads = Mock(side_effect=[
        ConnectionError("consent unavailable") if allowed is None
        else replace(state, transcript_retention_allowed=allowed) for allowed in consents
    ])
    ingest = Mock(wraps=gw.boundary.ingest_media_event)
    record = Mock(wraps=store.record, side_effect=ConnectionError("store unavailable"))
    monkeypatch.setattr(gw.boundary, "get_recording_state", reads)
    monkeypatch.setattr(gw.boundary, "ingest_media_event", ingest)
    monkeypatch.setattr(store, "record", record)
    for attempt, allowed in enumerate(consents[:2], 1):
        with pytest.raises(ConnectionError, match="consent unavailable" if allowed is None else "store unavailable"):
            gw.ingest(replace(media))
        envelope, result, retain = gw._pending[key]
        assert envelope == replace(media, payload={}) and result["status"] == "ok"
        assert retain is all(consents[:attempt])
        for changed in (event(route, 2, "input_transcript", text="合成語音"),
                        event(route, 1, "input_transcript", text="不同內容")):
            with pytest.raises(PermissionError, match="exact replay"):
                gw.ingest(changed)
        assert gw._pending[key] == (envelope, result, retain)
        assert reads.call_count == attempt
        ingest.assert_called_once_with(media)

    record.side_effect = None
    assert gw.ingest(replace(media)) is result
    assert key not in gw._pending and store.events == [(media.kind, result)]
    assert reads.call_count == 3
    assert [call.kwargs["retain"] for call in record.call_args_list] == retentions
    ingest.assert_called_once_with(media)


def test_pending_turn_precedes_correction_and_owner_change(native, monkeypatch):
    gw, store, route = native
    args = route.binding.tenant_id, route.binding.provider_ref
    media = event(route, 1, "input_transcript")
    with monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            raise ConnectionError("projection unavailable")

        patch.setattr(store, "record", unavailable)
        with pytest.raises(ConnectionError):
            gw.ingest(media)

    changes = []

    class Voice:
        def interrupt_for_correction(self, conn, **kwargs):
            changes.append(kwargs["expected_demand_revision"])

    def prepare(conn, route, destination, attempt_id):
        changes.append(destination)
        return dict(local="local", target_queue="travel:" + destination)

    monkeypatch.setattr(store, "control", lambda _: nullcontext((None, Voice())), raising=False)
    monkeypatch.setattr(store, "prepare_transfer", prepare, raising=False)
    monkeypatch.setattr(store, "link_transfer", lambda *_: None, raising=False)
    with pytest.raises(PermissionError, match="pending media projection"):
        gw.request_transfer(*args, "desk")
    correction = dict(generation=1, demand_revision=1, resume_count=0)
    with pytest.raises(PermissionError, match="pending media projection"):
        gw.correct(*args, **correction)
    with pytest.raises(PermissionError, match="pending media projection"):
        gw.query_progress(*args, generation=1, demand_revision=1, query_id="price", event="WAITING",
                          topic="PRICE", audio_available=False)
    with pytest.raises(PermissionError, match="pending media projection"):
        gw.transfer_result(*args, "transfer", TransferState.BRIDGED_CONNECTED, connected_ref="bridge")
    assert not changes
    assert gw.ingest(media)["status"] == "ok"
    gw.correct(*args, **correction)
    assert gw.request_transfer(*args, "desk").transfer_id
    assert changes == [1, "desk"]


class Transfers:
    """只替代 PG 讀寫。open 記錄交易是否進行中，failure 在指定的第幾次提交失敗。"""

    def __init__(self, store, monkeypatch):
        self.operation = self.linked = None
        self.open, self.commits, self.failure, self.failed = False, 0, {}, []
        self.result, self.lost_ack = None, set()
        for name in ("control", "prepare_transfer", "unlinked_transfer", "link_transfer", "transfer_id"):
            monkeypatch.setattr(store, name, getattr(self, name), raising=False)

    @contextmanager
    def control(self, route):
        self.open, saved = True, (self.operation, self.linked, self.result)
        try:
            yield None, self
            self.commits += 1
            if self.commits in self.failure:
                raise self.failure[self.commits]
        except Exception:
            self.operation, self.linked, self.result = saved
            raise
        finally:
            self.open = False
        if self.commits in self.lost_ack:
            raise ConnectionError("commit response lost")

    def prepare_transfer(self, conn, route, destination, attempt_id):
        if self.operation:
            raise VoiceStateConflict("voice transfer already requested")
        self.operation = dict(local=attempt_id, target_queue="travel:" + destination)
        return self.operation

    def unlinked_transfer(self, conn, route, attempt_id=None):
        return None if self.linked or not self.operation else self.operation

    def link_transfer(self, conn, route, operation, remote):
        self.linked = operation["local"], remote.transfer_id

    def transfer_id(self, conn, route, remote):
        if not self.linked or self.linked[1] != remote:
            raise PermissionError("unknown transfer")
        return self.linked[0]

    def apply_transfer_result(self, conn, **result):
        if self.result and self.result["status"] == "CONNECTED" and self.result != result:
            raise VoiceStateConflict("conflicting transfer connection receipt")
        self.result = result
        if result["status"] == "FAILED":
            self.failed.append(result)


def _refuse_transfer_call(**_):
    raise AssertionError("不得重送轉接或向不符的會話查詢收據")


@pytest.fixture
def ringing(native, monkeypatch):
    gw, store, route = native
    args = route.binding.tenant_id, route.binding.provider_ref
    pg = Transfers(store, monkeypatch)
    remote = gw.request_transfer(*args, "desk", attempt_id=uid())
    gw.transfer_result(*args, remote.transfer_id, TransferState.RINGING)
    monkeypatch.setattr(gw.boundary, "request_transfer", _refuse_transfer_call)
    return gw, store, route, pg, (*args, remote.transfer_id)


def test_bridge_replay_after_handback_preserves_new_owner_and_thread_epochs(ringing, monkeypatch):
    gw, store, route, pg, transfer = ringing
    bridge = gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="bridge")
    store.route = replace(route, owner_epoch=2)
    monkeypatch.setattr(store, "handback", lambda *_: ("employee", "fresh-evidence", 5), raising=False)
    assert gw.release(*transfer).owner_epoch == 3
    store.route = replace(route, owner_epoch=3, thread_epoch=5)
    callbacks = gw.boundary.list_callbacks(**route.gateway())
    assert gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="bridge") == bridge
    assert gw.boundary.list_callbacks(**route.gateway()) == callbacks
    assert gw.ingest(replace(event(store.route, 1, "input_speech_started"), owner_epoch=3))["status"] == "ok"
    assert pg.result["status"] == "CONNECTED" and gw._current(*transfer[:2])[0] == store.route


@pytest.mark.parametrize("proof", [None, "", "  ", True])
def test_bridge_requires_nonblank_evidence_before_advancing_local_transfer(ringing, monkeypatch, proof):
    gw, _, _, pg, transfer = ringing
    monkeypatch.setattr(gw.boundary, "apply_transfer_result", _refuse_transfer_call)
    with pytest.raises(ValueError, match="connected evidence mismatch"):
        gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref=proof)
    assert pg.result["status"] == "RINGING"


@pytest.mark.parametrize("proof", ["", "bridge"])
def test_non_connected_transfer_rejects_connected_evidence(ringing, monkeypatch, proof):
    gw, _, _, pg, transfer = ringing
    monkeypatch.setattr(gw.boundary, "apply_transfer_result", _refuse_transfer_call)
    with pytest.raises(ValueError, match="connected evidence mismatch"):
        gw.transfer_result(*transfer, TransferState.RINGING, connected_ref=proof)
    assert pg.result["status"] == "RINGING"


@pytest.mark.parametrize("lost_ack,updated_directory", [(False, False), (True, False), (True, True)])
def test_bridge_replay_checks_original_receipt_after_commit_failure(ringing, monkeypatch, lost_ack, updated_directory):
    gw, store, route, pg, transfer = ringing
    # 第一次交易查已受理的鍵，第二次交易記錄接通。分別模擬回滾與已提交但連線中斷。
    if lost_ack:
        pg.lost_ack.add(pg.commits + 2)
    else:
        pg.failure[pg.commits + 2] = ConnectionError("commit failed")
    with pytest.raises(ConnectionError):
        gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="bridge")
    assert pg.result["status"] == ("CONNECTED" if lost_ack else "RINGING")
    assert gw.boundary.get_session(**route.gateway()).state is SessionState.HUMAN_CONTROLLED
    if updated_directory:
        store.route = replace(route, owner_epoch=2)
    callbacks = gw.boundary.list_callbacks(**route.gateway())
    original_lookup = gw.boundary.get_transfer_by_operation
    lookups = []

    def lookup(**scope):
        assert not pg.open and scope == dict(route.gateway(), operation_key=pg.operation["local"])
        lookups.append(scope)
        return original_lookup(**scope)

    monkeypatch.setattr(gw.boundary, "get_transfer_by_operation", lookup)
    monkeypatch.setattr(gw.boundary, "apply_transfer_result", _refuse_transfer_call)
    with pytest.raises(PermissionError):
        gw.ingest(event(route, 1, "input_speech_started"))
    with pytest.raises(PermissionError):
        gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="other-bridge")
    with pytest.raises(PermissionError):
        gw.transfer_result(*transfer, TransferState.FAILED_NO_AGENT)
    assert pg.result["status"] == ("CONNECTED" if lost_ack else "RINGING")
    lookups.clear()
    record = gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="bridge")
    assert len(lookups) == 1 and record.owner_epoch_after == 2
    assert pg.result == dict(tenant_id=transfer[0], transfer_id=pg.operation["local"],
                             status="CONNECTED", provider_result_ref="bridge")
    assert gw.boundary.list_callbacks(**route.gateway()) == callbacks
    store.route = replace(route, owner_epoch=2)
    assert gw._current(*transfer[:2])[0] == store.route


@pytest.fixture
def interrupted_bridge(ringing, monkeypatch):
    gw, _, _, pg, transfer = ringing
    original = gw.boundary.apply_transfer_result

    def lose_response(**payload):
        original(**payload)
        raise ConnectionError("gateway response lost")

    monkeypatch.setattr(gw.boundary, "apply_transfer_result", lose_response)
    with pytest.raises(ConnectionError, match="gateway response lost"):
        gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="bridge")
    monkeypatch.setattr(gw.boundary, "apply_transfer_result", _refuse_transfer_call)
    assert pg.result["status"] == "RINGING"
    return ringing


@pytest.mark.parametrize("change", [
    dict(verification_tier=VerificationTier.LOOPBACK_SIMULATION), dict(transport=TransportKind.WEBRTC),
    dict(tenant_id=uid()), dict(catalog_id="other"), dict(voice_session_id=uid()), dict(case_id=uid()),
    dict(conversation_thread_id=uid()), dict(admission_epoch=2), dict(owner_epoch=3), dict(control_owner=ControlOwner.AI),
])
def test_bridge_replay_requires_original_session_and_human_owner(interrupted_bridge, monkeypatch, change):
    gw, _, route, pg, transfer = interrupted_bridge
    session = replace(gw.boundary.get_session(**route.gateway()), **change)
    monkeypatch.setattr(gw.boundary, "get_session", lambda **_: session)
    monkeypatch.setattr(gw.boundary, "get_transfer_by_operation", _refuse_transfer_call)
    with pytest.raises(PermissionError):
        gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="bridge")
    assert pg.result["status"] == "RINGING"


@pytest.mark.parametrize("change", [
    None, dict(tenant_id=uid()), dict(catalog_id="other"), dict(voice_session_id=uid()), dict(transfer_id=uid()),
    dict(state=TransferState.RINGING), dict(connected_evidence_ref="other"), dict(owner_epoch_before=2),
    dict(owner_epoch_after=3),
])
def test_bridge_replay_keeps_pending_when_receipt_is_missing_or_conflicting(interrupted_bridge, monkeypatch, change):
    gw, _, route, pg, transfer = interrupted_bridge
    original = gw.boundary.get_transfer_by_operation(**route.gateway(), operation_key=pg.operation["local"])
    with monkeypatch.context() as patch:
        receipt = replace(original, **change) if change else None
        patch.setattr(gw.boundary, "get_transfer_by_operation", lambda **_: receipt)
        with pytest.raises(PermissionError):
            gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="bridge")
    assert pg.result["status"] == "RINGING"
    assert gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="bridge") == original


def test_bridge_replay_rechecks_admission_after_receipt_lookup(interrupted_bridge, monkeypatch):
    gw, store, route, pg, transfer = interrupted_bridge
    lookup = gw.boundary.get_transfer_by_operation

    def switch(**scope):
        store.route = replace(route, identity_grant_id=uid())
        return lookup(**scope)

    monkeypatch.setattr(gw.boundary, "get_transfer_by_operation", switch)
    with pytest.raises(PermissionError):
        gw.transfer_result(*transfer, TransferState.BRIDGED_CONNECTED, connected_ref="bridge")
    assert pg.result["status"] == "RINGING"


@pytest.mark.parametrize(("tier", "gateway_tier"), [
    (VerificationTier.CONTRACT_UNIT, VerificationTier.CONTRACT_UNIT),
    (VerificationTier.LOOPBACK_SIMULATION, VerificationTier.LOOPBACK_SIMULATION),
    (VerificationTier.REAL_MEDIA_CARRIER, VerificationTier.CONTRACT_UNIT),
    (VerificationTier.REAL_MEDIA_CARRIER, VerificationTier.REAL_MEDIA_CARRIER),
])
def test_production_transfer_lookup_after_hangup_and_restart_requires_real_tier(native, monkeypatch, tier, gateway_tier):
    """合成環境模擬正式租戶的查核，只讓可信路由與閘道都確認真實媒體層級的原鍵補記。"""
    from services.application import threads
    from services.conversations import transfer_evidence
    from services.voice import gateway_store

    gw, projection, route = native
    b, key = route.binding, uid()
    remote = gw.boundary.request_transfer(**route.gateway(), target_queue="travel:desk", operation_key=key)
    gw.ingest(event(route, 1, "ended"))
    closed = gw.boundary.get_session(**route.gateway())
    assert closed.state is SessionState.CLOSED
    gw._routes.clear()
    projection.route = replace(route, tier=tier)
    conn = SimpleNamespace(execute=lambda *_: SimpleNamespace(fetchone=lambda: (1,), fetchall=lambda: []))
    original_lookup = gw.boundary.get_transfer_by_operation
    transactions, queries, linked = [], [], []

    @contextmanager
    def transaction(*_):
        transactions.append(conn)
        try:
            yield conn
        finally:
            transactions.pop()

    def session(**scope):
        assert not transactions and scope == route.gateway()
        queries.append("session")
        return replace(closed, verification_tier=gateway_tier)

    def lookup(**scope):
        assert not transactions and scope == dict(route.gateway(), operation_key=key)
        queries.append(key)
        return original_lookup(**scope)

    def append(tx, **event_data):
        assert transactions == [conn] and tx is conn
        assert event_data["event_type"] == "VoiceGateway.TransferRequested"
        assert event_data["aggregate_id"] == route.session_id
        linked.append(event_data["payload"])

    monkeypatch.setattr(gw.boundary, "request_transfer", _refuse_transfer_call)
    monkeypatch.setattr(gw.boundary, "get_session", session)
    monkeypatch.setattr(gw.boundary, "get_transfer_by_operation", lookup)
    gw.store = GatewayStore(voice=None, transaction=transaction, agent_options=None, segment=None)
    monkeypatch.setattr(gateway_store.conversation_repository, "lock_thread", lambda *_: (b.tenant_id, "PRODUCTION"))
    monkeypatch.setattr(gateway_store, "_existing_session", lambda *_: dict(id=route.session_id,
                                                                           transport=route.transport.value))
    monkeypatch.setattr(gateway_store.voice_repository, "lock_session_and_case", lambda *_, **kw: (None, None))
    operation = dict(local=key, target_queue="travel:desk")
    monkeypatch.setattr(gw.store, "unlinked_transfer", lambda *_: operation)
    monkeypatch.setattr(gateway_store.outbox_inbox_repository, "append_next_outbox_event", append)
    monkeypatch.setattr(threads.ThreadRuntime, "transaction", transaction)
    monkeypatch.setattr(threads.ownership, "locked_lease", lambda *_, **kw: None)
    monkeypatch.setattr(threads.text, "load_text_thread_state", lambda *_, **kw: dict(sessions=[dict(
        session=dict(id=route.session_id), case=dict(id=b.case_id), provider_session_ref=b.provider_ref)]))
    monkeypatch.setattr(transfer_evidence, "read_unlinked_dispatch", lambda *_, **kw: operation)
    monkeypatch.setattr(transfer_evidence, "read_transfer_attempt_evidence", lambda *_, **kw:
                        SimpleNamespace(status="REQUESTED", connection=None) if linked else None)
    runtime = threads.ThreadRuntime(lambda: conn, lambda *_: True, "PRODUCTION",
                                    voice=lambda *_: (gw, "desk"), provider_allowed=lambda *_: True)
    result = runtime.transfer_evidence(SimpleNamespace(tenant_id=b.tenant_id), b.thread_id,
                                       case_id=b.case_id, session_id=route.session_id, attempt_id=key)
    real_route = tier is VerificationTier.REAL_MEDIA_CARRIER
    verified = real_route and gateway_tier is tier
    assert result == dict(status="REQUESTED" if verified else None, connected=False, connected_at=None)
    assert queries == (["session"] if real_route else []) + ([key] if verified else [])
    assert linked == ([dict(local=key, transfer_id=remote.transfer_id)] if verified else [])


@pytest.mark.parametrize("change", [
    dict(verification_tier=VerificationTier.LOOPBACK_SIMULATION), dict(transport=TransportKind.WEBRTC),
    dict(tenant_id=uid()), dict(catalog_id="other"), dict(voice_session_id=uid()),
    dict(conversation_thread_id=uid()), dict(case_id=uid()), dict(admission_epoch=2), dict(owner_epoch=2),
])
def test_transfer_lookup_rejects_mismatched_gateway_session_before_reading_receipt(native, monkeypatch, change):
    gw, store, route = native
    pg = Transfers(store, monkeypatch)
    key = uid()
    pg.operation = dict(local=key, target_queue="travel:desk")
    record = replace(gw.boundary.get_session(**route.gateway()), **change)
    monkeypatch.setattr(gw.boundary, "get_session", lambda **_: record)
    monkeypatch.setattr(gw.boundary, "get_transfer_by_operation", _refuse_transfer_call)
    monkeypatch.setattr(gw.boundary, "request_transfer", _refuse_transfer_call)
    with pytest.raises(PermissionError):
        gw.reconcile_transfer(route.binding.tenant_id, route.binding.provider_ref, key)
    assert pg.linked is None and pg.failed == []


def test_transfer_is_requested_once_between_two_commits(native, monkeypatch):
    """意圖提交後才呼叫供應商，且不在交易內。結果沒有落帳時不明，只能以原鍵查核補回。"""
    gw, store, route = native
    args = route.binding.tenant_id, route.binding.provider_ref
    pg, sent, request = Transfers(store, monkeypatch), [], gw.boundary.request_transfer

    def record(**kwargs):
        assert not pg.open and pg.operation, "供應商請求只能在意圖提交之後、交易之外發出"
        sent.append(kwargs["operation_key"])
        return request(**kwargs)

    monkeypatch.setattr(gw.boundary, "request_transfer", record)
    key = uid()
    pg.failure = {1: ConnectionError("commit lost")}
    with pytest.raises(ConnectionError, match="commit lost"):
        gw.request_transfer(*args, "desk", attempt_id=key)
    assert sent == [] and gw.boundary.get_session(**route.gateway()).state is SessionState.ACTIVE
    assert not gw.reconcile_transfer(*args, key)

    # 確實呼叫過供應商之後，即使原因屬於狀態衝突也不能原樣拋出。
    pg.failure = {pg.commits + 2: VoiceStateConflict("private")}
    with pytest.raises(ConnectionError, match="transfer outcome unknown"):
        gw.request_transfer(*args, "desk", attempt_id=key)
    assert sent == [key] and pg.linked is None
    with pytest.raises(VoiceStateConflict):
        gw.request_transfer(*args, "desk", attempt_id=key)
    assert gw.reconcile_transfer(*args, key) and pg.linked[0] == key
    assert not gw.reconcile_transfer(*args, key) and sent == [key]


def test_missing_provider_record_stays_unknown(native, monkeypatch):
    gw, store, route = native
    args = route.binding.tenant_id, route.binding.provider_ref
    pg = Transfers(store, monkeypatch)
    pg.operation = dict(local=uid(), target_queue="travel:desk")
    monkeypatch.setattr(gw.boundary, "request_transfer", lambda **_: pytest.fail("transfer sent again"))
    assert not gw.reconcile_transfer(*args)
    assert pg.linked is None and pg.failed == []


@pytest.mark.parametrize("code,known", [("SESSION_DISCONNECTED", True), ("SESSION_CLOSED", True),
                                        ("TRANSFER_ALREADY_PENDING", False), ("TRANSFER_KEY_CONFLICT", False)])
def test_only_a_definite_refusal_is_a_failure(native, monkeypatch, code, known):
    gw, store, route = native
    args = route.binding.tenant_id, route.binding.provider_ref
    pg, key = Transfers(store, monkeypatch), uid()

    def refuse(**_):
        raise HandoffIsolationError(code, "refused")

    monkeypatch.setattr(gw.boundary, "request_transfer", refuse)
    if known:
        assert gw.request_transfer(*args, "desk", attempt_id=key) is None
    else:
        with pytest.raises(ConnectionError, match="transfer outcome unknown"):
            gw.request_transfer(*args, "desk", attempt_id=key)
    assert pg.failed == ([dict(tenant_id=args[0], transfer_id=key, status="FAILED")] if known else [])
    assert pg.linked is None


@pytest.mark.parametrize("decision", ["GRANTED", "DECLINED"])
def test_recording_commit_failure_disables_retention_but_keeps_call(native, monkeypatch, decision):
    from contextlib import contextmanager
    from connectors.voice_gateway.types import RecordingDecision, RecordingProofKind

    gw, store, route = native
    args = route.binding.tenant_id, route.binding.provider_ref

    class Voice:
        def set_recording_status(self, conn, *, status, **kwargs):
            self.status = status

    @contextmanager
    def control(route):
        voice = Voice()
        yield None, voice
        if voice.status != "NOTICE_GIVEN":
            raise ConnectionError("commit outcome unknown")

    monkeypatch.setattr(store, "control", control, raising=False)
    gw.notice(*args, notice_ref="travel:notice", played_ref="played")
    with pytest.raises(ConnectionError, match="commit outcome unknown"):
        gw.recording(*args, decision=RecordingDecision(decision), proof=RecordingProofKind.DTMF,
                     retain_transcript=True)
    state = gw.boundary.get_recording_state(**route.gateway())
    assert not state.recording_active and state.manifest_ref is None
    assert not state.transcript_retention_allowed
    assert state.live_voice_allowed
    assert gw.ingest(event(route, 1, "input_transcript"))["status"] == "ok"


@pytest.mark.parametrize("initial", ["GRANTED", "DECLINED"])
def test_revocation_stops_capture_even_when_store_unavailable(native, monkeypatch, initial):
    from connectors.voice_gateway.types import RecordingDecision, RecordingProofKind

    gw, store, route = native
    args = route.binding.tenant_id, route.binding.provider_ref

    class Voice:
        def set_recording_status(self, conn, **kwargs):
            pass

    monkeypatch.setattr(store, "control", lambda _: nullcontext((None, Voice())), raising=False)
    gw.notice(*args, notice_ref="travel:notice", played_ref="played")
    active = gw.recording(*args, decision=RecordingDecision(initial), proof=RecordingProofKind.DTMF,
                          retain_transcript=True)
    assert active.recording_active == (initial == "GRANTED")
    assert active.transcript_retention_allowed

    def unavailable(route):
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(store, "control", unavailable)
    with pytest.raises(ConnectionError, match="store unavailable"):
        gw.recording(*args, decision=RecordingDecision.REVOKED, proof=RecordingProofKind.DTMF)
    state = gw.boundary.get_recording_state(**route.gateway())
    assert not state.recording_active and state.manifest_ref is None
    assert not state.transcript_retention_allowed
    assert state.channel_proof is RecordingProofKind.POLICY_DISABLED
    assert state.live_voice_allowed


CANCEL = "aftercare.cancel.propose"
KEY = "aftercare:demo:1"


class GatedStore(GatewayStore):
    """正式的 turn、execution 與開關判定。只替換 PG 的回合核對與事件寫入。"""

    validate = Projection.validate
    record = Projection.record

    def _turn(self, conn, route, item, generation, key, tool):
        return Projection.turn(self, route, item, generation, key, tool)


@pytest.fixture
def gated(monkeypatch):
    """正式 run_turn 與 Gateway。授權快照、領域交易及供應商為替身，送出前仍重讀 View。"""
    state = SimpleNamespace(registry=CanaryRegistry(), environment="MOCK", channel="VOICE", calls=[], receipts=[],
                            evaluations=0, stop_after=None)
    route = Projection().route
    b = route.binding

    def ref(value):
        return dict(tenant_id=b.tenant_id, id=value)

    owner = dict(actor_kind="AI_AGENT", actor_id=uid())
    binding = dict(tenant_id=b.tenant_id, environment="MOCK", owner_epoch=1, demand_revision=1, owner_revision=1,
                   purpose="CANCEL", session=ref(route.session_id), subject=ref(route.subject_id),
                   identity_grant=ref(route.identity_grant_id), case=ref(b.case_id), thread=ref(b.thread_id),
                   conversation=ref(b.conversation_id), work=ref(uid()), resource=ref(uid()), owner=ref(owner["actor_id"]))
    operation = dict(operation="aftercare.cancel", business_key=KEY, actor=owner, ownership=dict(owner=owner),
                     task=ref(uid()))
    proposal = dict(binding=binding, proposal=ref(uid()), output=dict(tool=CANCEL))

    def receipt(status, key=KEY):
        return ScopedReceipt(binding, dict(binding=binding, receipt=ref(uid()), business_key=key, status=status),
                             proposal, operation)

    class Conn:
        def execute(self, sql, params=()):
            if "FROM tenant" in sql:
                return SimpleNamespace(fetchone=lambda: (b.tenant_id, state.environment))
            assert "FROM channel_session" in sql and params == (b.tenant_id, b.thread_id, route.session_id)
            return SimpleNamespace(fetchone=lambda: state.channel and (state.channel,))

    class Remedy:
        """TX1 的 guard 通過後才呼叫供應商，與 AgentAftercare 的順序相同。"""

        def __init__(self, runtime, *, guard, **_):
            self.guard = guard

        def execute(self, conn, **_):
            self.guard(conn, {})
            state.calls.append(("submit", KEY))
            if state.timeout:
                raise TimeoutError
            state.receipts.append(receipt("PENDING"))
            self.receipt = state.receipts[-1].result

        def reconcile(self, conn, **_):
            state.calls.append(("lookup", KEY))
            self.receipt = receipt("SUCCEEDED").result

    def snapshot(conn, read):
        view = read(conn)
        return view, dict(receipts=[r.result["receipt"] for r in view.receipts],
                          open_proposals=[p["proposal"] for p in view.proposals]), SimpleNamespace(link=None, now=None)

    def canary():
        state.evaluations += 1
        if state.stop_after is not None and state.evaluations > state.stop_after:
            return state.registry.stop_mutations(b.tenant_id, "VOICE", policy_version="v2")
        return state.registry

    monkeypatch.setattr(agent, "_snapshot", snapshot)
    monkeypatch.setattr(agent, "AgentAftercare", Remedy)
    monkeypatch.setattr(agent, "check_operation_snapshot", lambda *_, **__: None)
    monkeypatch.setattr(agent.ownership, "commit_ai_tool",
                        lambda conn, *, proposal, reload_authority, submit: reload_authority(conn, proposal["binding"]))

    def read_tool(context, output, *, deadline):
        state.calls.append(("read", output["tool"]))
        return dict(binding=binding, tool=output["tool"], result={})

    store = GatedStore(voice=None, transaction=lambda _: nullcontext(Conn()), segment=None, canary=canary,
                       agent_options=lambda _: dict(
        holder="test", aftercare=SimpleNamespace(conn=Conn()), read_tool=read_tool,
        read=lambda _: agent.View(binding, [], [] if state.receipts else [proposal], list(state.receipts), operation)))
    store.route, store.events, store.turn_id = route, [], uid()

    def connect():
        gw = TravelGateway(VoiceGatewayBoundary(), tenants=[b.tenant_id], resolve=lambda *_: route, store=store)
        gw.connect(b.tenant_id, b.provider_ref, dict(connection_id="dev", channel="PJSIP/dev", format="ulaw",
                                                    optimal_frame_size=160, ptime_ms=20))
        gw.ingest(event(route, 1, "input_transcript"))
        return gw

    state.timeout = False
    state.store, state.route, state.receipt, state.connect, state.gateway = store, route, receipt, connect, connect()
    return state


def flag(state, mode="ENABLED", *, tenant=None, channel="VOICE", environment="MOCK"):
    return CanaryRegistry([ChannelFlag(tenant or state.route.binding.tenant_id, channel, environment, mode=mode,
                                       single_owner=True)])


def propose(state, seq, tool=CANCEL, key=KEY, **arguments):
    return state.gateway.ingest(event(state.route, seq, "tool_proposal", tool_name=tool, arguments=arguments,
                                      **({"business_operation_key": key} if key else {})))


READS = [("quote.lookup", {}), ("knowledge.search", dict(query="synthetic-private-text"))]


@pytest.mark.parametrize("closed", ["DEFAULT", "DISABLED", "STOPPED", "ENVIRONMENT", "OTHER_STORE", "OTHER_CHANNEL"])
@pytest.mark.parametrize("tool,arguments", [(CANCEL, {}), *READS])
def test_closed_channel_refuses_before_gateway_reserves_anything(gated, closed, tool, arguments):
    gated.registry = {
        "DEFAULT": CanaryRegistry(), "DISABLED": flag(gated, "DISABLED"), "STOPPED": flag(gated, "STOPPED"),
        "ENVIRONMENT": flag(gated, environment="SANDBOX"), "OTHER_STORE": flag(gated, tenant=uid()),
        "OTHER_CHANNEL": flag(gated, channel="LINE")}[closed]
    key = KEY if tool == CANCEL else None
    for _ in range(2):
        with pytest.raises(CanaryClosed) as refused:
            propose(gated, 2, tool, key, **arguments)
        assert refused.value.code == "CAPABILITY_UNAVAILABLE"
    assert gated.calls == [] and [kind for kind, _ in gated.store.events] == ["input_transcript"]
    # 同一事件、call_id 與業務鍵都未被占用。恢復後原樣重送，只送出一次。
    gated.registry = flag(gated)
    result = propose(gated, 2, tool, key, **arguments)
    assert result["status"] == "ok" and result["result"]["outcome"] in ("pending", "ok")
    if key:
        assert propose(gated, 3)["status"] == "reused"
    assert gated.calls == [("submit", KEY) if key else ("read", tool)]


@pytest.mark.parametrize("evaluations", [1, 2, 3])
def test_stop_after_admission_is_rejected_not_unknown(gated, evaluations):
    """前置檢查、兩次快照與提交前共四次判定。第一次之後任一時點停寫都不得送出。"""
    gated.registry, gated.stop_after = flag(gated), evaluations
    result = propose(gated, 2)["result"]
    assert gated.evaluations == evaluations + 1 and gated.calls == []
    assert (result["outcome"], result["error_code"], result["operation_ref"], result["reconciliation_token"]) == (
        "rejected", "CAPABILITY_UNAVAILABLE", None, None)
    assert gated.store.events[-1][1]["result"] == result
    # 已知限制：boundary 已保留此鍵，同一程序恢復後只讀回舊拒絕。
    gated.stop_after = None
    replay = propose(gated, 3)
    assert (replay["status"], replay["result"]["outcome"], gated.calls) == ("reused", "rejected", [])
    # 重建 Gateway 後可用同一業務鍵送出，且只送出一次。
    gated.gateway = gated.connect()
    assert propose(gated, 4)["result"]["outcome"] == "pending"
    assert propose(gated, 5)["status"] == "reused" and gated.calls == [("submit", KEY)]


@pytest.mark.parametrize("evaluations", [1, 2])
@pytest.mark.parametrize("tool,arguments", READS)
def test_stop_after_admission_blocks_read_tools(gated, evaluations, tool, arguments):
    gated.registry, gated.stop_after = flag(gated), evaluations
    result = propose(gated, 2, tool, None, **arguments)["result"]
    assert (result["outcome"], result["error_code"]) == ("rejected", "CAPABILITY_UNAVAILABLE")
    assert gated.calls == []


def test_stop_race_returns_original_receipt_instead_of_rejecting_accepted_operation(gated):
    """Gateway 重建後沒有快取。原鍵先前已送出時，停寫競態不得回報為未送出。"""
    gated.registry, gated.stop_after = flag(gated), 1
    gated.receipts = [gated.receipt("UNKNOWN")]
    result = propose(gated, 2)["result"]
    assert (result["outcome"], result["error_code"]) == ("unknown", None)
    assert result["data"]["receipt_id"] == gated.receipts[0].result["receipt"]["id"] and gated.calls == []


def test_stop_race_does_not_return_receipt_of_another_key(gated):
    gated.registry, gated.stop_after = flag(gated), 1
    gated.receipts = [gated.receipt("PENDING", "aftercare:other:1")]
    result = propose(gated, 2)["result"]
    assert (result["outcome"], result["data"], gated.calls) == ("rejected", {}, [])


def test_stopped_channel_still_looks_up_original_operation(gated):
    gated.registry, gated.timeout = flag(gated), True
    assert propose(gated, 2)["result"]["outcome"] == "unknown"
    gated.receipts = [gated.receipt("UNKNOWN")]
    gated.registry = flag(gated, "STOPPED")
    with pytest.raises(CanaryClosed):
        propose(gated, 3)
    result = propose(gated, 3, "receipt.lookup", None)["result"]
    assert (result["outcome"], result["data"]["status"]) == ("ok", "SUCCEEDED")
    assert gated.calls == [("submit", KEY), ("lookup", KEY)]


def test_only_the_gate_is_reported_as_rejected(gated):
    """供應商逾時與登錄表讀取失敗都不是「開關關閉」，維持 UNKNOWN。"""
    gated.registry, gated.timeout = flag(gated), True
    result = propose(gated, 2)["result"]
    assert (result["outcome"], result["error_code"]) == ("unknown", "PROVIDER_TIMEOUT")

    gated.gateway, gated.calls[:] = gated.connect(), []
    reads = iter([gated.registry])
    gated.store.canary = lambda: next(reads)
    with pytest.raises(StopIteration):
        propose(gated, 3)
    gated.store.canary = lambda: gated.registry
    replay = propose(gated, 4)["result"]
    assert (replay["outcome"], replay["error_code"], gated.calls) == ("unknown", "EXECUTOR_EXCEPTION", [])


@pytest.mark.parametrize("environment,allowed", [("MOCK", True), ("SANDBOX", False), ("PRODUCTION", False)])
def test_missing_registry_only_opens_mock(gated, environment, allowed):
    gated.store.canary, gated.environment = None, environment
    if allowed:
        assert propose(gated, 2)["result"]["outcome"] == "pending"
    else:
        with pytest.raises(CanaryClosed):
            propose(gated, 2)
    assert bool(gated.calls) is allowed


def test_channel_and_environment_come_from_database(gated):
    gated.registry, gated.channel = flag(gated), "LINE"
    with pytest.raises(CanaryClosed):
        propose(gated, 2)
    gated.channel, gated.environment = "VOICE", "SANDBOX"
    with pytest.raises(CanaryClosed):
        propose(gated, 2)
    gated.channel, gated.environment = None, "MOCK"
    with pytest.raises(PermissionError):
        propose(gated, 2)
    assert gated.calls == []


def test_stop_does_not_block_projection_of_dispatched_operation(gated, monkeypatch):
    """送出後寫入失敗，停寫時仍可用原事件補寫，不再送出。"""
    gated.registry, original = flag(gated), gated.store.record

    def unavailable(*args, **kwargs):
        raise ConnectionError("projection unavailable")

    monkeypatch.setattr(gated.store, "record", unavailable)
    with pytest.raises(ConnectionError):
        propose(gated, 2)
    monkeypatch.setattr(gated.store, "record", original)
    gated.registry = flag(gated, "STOPPED")
    assert propose(gated, 2)["result"]["outcome"] == "pending" and gated.calls == [("submit", KEY)]


@pytest.fixture
def spoken(monkeypatch):
    """從 Gateway 到 RAGFlow connector 都走正式程式。授權快照、PG 來源列與 connector 時鐘為替身。"""
    from connectors.ragflow import retrieval as adapter
    from services.conversations.knowledge import read_tools
    from services.source_context.knowledge import RegisteredRetrieval
    from tests.full_v1.acceptance.test_cross_channel_knowledge import _access, accept_all
    from tests.full_v1.source_context.test_ragflow_retrieval import (
        BASE_URL, FakeTransport, T_NOW, _make_chunk, _make_mapping, _ok_response)

    mapping = _make_mapping(channel="VOICE")
    access = _access(mapping, channel="VOICE")
    b = access.binding
    # clock 為 None 時使用實際時間。spend 指定各階段耗用的秒數。
    state = SimpleNamespace(clock=None, spend={}, rows=[mapping], answer=_ok_response([_make_chunk(mapping)]),
                            judge=accept_all)

    def spent(stage):
        if state.clock is not None:
            state.clock += state.spend.get(stage, 0)

    def knowledge_access():
        spent("authorization")
        return access

    def rows(self, ctx, scope):
        spent("database")
        return state.rows

    def credential():
        spent("credential")
        return "synthetic"

    monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: monotonic() if state.clock is None else state.clock)
    monkeypatch.setattr(adapter, "_now_utc", lambda clock: T_NOW)
    monkeypatch.setattr(RegisteredRetrieval, "_rows", rows)
    context = dict(binding=b)
    monkeypatch.setattr(agent, "_snapshot", lambda conn, read: (read(conn), context, None))
    monkeypatch.setattr(GatedStore, "_canary_open", lambda *_: True)
    route = VoiceRoute(TrustedVoiceBinding(b["tenant_id"], b["thread"]["id"], b["conversation"]["id"], uid(), uid(),
                                           b["case"]["id"], uid()),
                       b["session"]["id"], b["subject"]["id"], b["identity_grant"]["id"], 1, 1,
                       TransportKind.PBX_ARI_EXTERNAL_MEDIA, VerificationTier.CONTRACT_UNIT,
                       thread_epoch=b["owner_epoch"])
    state.route, state.transport = route, FakeTransport(lambda request: state.answer)

    def connect(base_url=BASE_URL, transport=None, timeout=5.0):
        retrieval = RegisteredRetrieval(
            SimpleNamespace(command=lambda selected: nullcontext()), None,
            RagflowConfig(base_url=base_url, api_key_provider=credential, timeout_seconds=timeout),
            transport or state.transport, default_read_capability(), "room", "zh-TW")
        tools = read_tools(current=lambda: (context, access.now), quote_request=None,
                           knowledge_access=knowledge_access, connector=retrieval, judge_evidence=lambda *args, **kw: state.judge(*args, **kw))
        store = GatedStore(voice=None, transaction=lambda _: nullcontext(), segment=None,
                           agent_options=lambda _: dict(holder="test", read_tool=tools,
                                                        read=lambda _: agent.View(b, [], [], [])))
        store.route, store.events, store.turn_id = route, [], uid()
        gw = TravelGateway(VoiceGatewayBoundary(), tenants=[b["tenant_id"]], resolve=lambda *_: route, store=store)
        gw.connect(b["tenant_id"], route.binding.provider_ref, dict(
            connection_id="dev", channel="PJSIP/dev", format="ulaw", optimal_frame_size=160, ptime_ms=20))
        gw.ingest(event(route, 1, "input_transcript"))
        return gw

    state.connect = connect
    return state


def ask(gateway, route, seq, *, query="入住時間為何？", arguments=None, **payload):
    result = gateway.ingest(event(route, seq, "tool_proposal", tool_name="knowledge.search",
                                  arguments=dict(query=query, **(arguments or {})), **payload))["result"]
    assert (result["outcome"], result["error_code"]) == ("ok", None)
    return result["data"]["result"]


@pytest.mark.parametrize("deadline_ms,configured,spend,expected", [
    (800, 5.0, {}, 0.8),
    (800, 5.0, dict(authorization=0.1, database=0.2, credential=0.1), 0.3),
    (30000, 5.0, dict(authorization=0.1), 5.0),
    (800, 0.5, {}, 0.5),
    (None, 5.0, dict(database=1), 4.0),
])
def test_gateway_deadline_limits_request_to_ragflow(spoken, deadline_ms, configured, spend, expected):
    """授權在送出前讀兩次。未帶 deadline_ms 時由 boundary 補上契約預設的 5000。"""
    gateway = spoken.connect(timeout=configured)
    spoken.clock, spoken.spend = 1000.0, spend
    result = ask(gateway, spoken.route, 2, **({} if deadline_ms is None else dict(deadline_ms=deadline_ms)))
    assert [r.timeout_seconds for r in spoken.transport.requests] == [pytest.approx(expected)]
    assert result["status"] == "FOUND" and len(result["citations"]) == 1


@pytest.mark.parametrize("stage", ["authorization", "database", "credential"])
def test_expired_deadline_sends_nothing_and_call_continues(spoken, stage):
    gateway = spoken.connect()
    spoken.clock, spoken.spend = 1000.0, {stage: 0.8}
    result = ask(gateway, spoken.route, 2, deadline_ms=800)
    assert (result["status"], result["citations"], spoken.transport.requests) == ("UNKNOWN", [], [])
    # 截止點只屬於該次提案，不影響下一次查詢。
    spoken.spend = {}
    assert ask(gateway, spoken.route, 3, deadline_ms=800)["status"] == "FOUND"
    assert [r.timeout_seconds for r in spoken.transport.requests] == [pytest.approx(0.8)]


def test_model_arguments_cannot_change_the_deadline(spoken):
    gateway = spoken.connect()
    for seq, name in enumerate(("deadline_ms", "deadline", "timeout_seconds"), 2):
        with pytest.raises(CatalogIsolationError):
            ask(gateway, spoken.route, seq, arguments={name: 30000}, deadline_ms=800)
    assert spoken.transport.requests == []


@contextmanager
def _without_cyclic_gc():
    """計時前先整理完整收集累積的垃圾，僅在必要計時區間暫停循環 GC，例外時仍還原原狀。"""
    enabled = gc.isenabled()
    gc.collect()
    if enabled:
        gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


def test_without_cyclic_gc_restores_state_on_exception():
    was_enabled = gc.isenabled()
    try:
        gc.enable()
        with _without_cyclic_gc():
            assert not gc.isenabled()
        assert gc.isenabled()
        with pytest.raises(RuntimeError, match="boom"):
            with _without_cyclic_gc():
                assert not gc.isenabled()
                raise RuntimeError("boom")
        assert gc.isenabled()

        gc.disable()
        with _without_cyclic_gc():
            assert not gc.isenabled()
        assert not gc.isenabled()
        with pytest.raises(RuntimeError, match="boom"):
            with _without_cyclic_gc():
                assert not gc.isenabled()
                raise RuntimeError("boom")
        assert not gc.isenabled()
    finally:
        if was_enabled:
            gc.enable()
        else:
            gc.disable()


@pytest.mark.parametrize("behavior", ["silent", "headers", "body"])
def test_slow_engine_returns_within_deadline_and_call_continues(spoken, behavior):
    from tests.full_v1.source_context.test_ragflow_retrieval import SlowRagflow

    threads = threading.active_count()
    with SlowRagflow(behavior, "ok", body=spoken.answer.body.encode()) as server:
        gateway = spoken.connect(server.url, UrllibRagflowTransport())
        with _without_cyclic_gc():
            started = time.monotonic()
            result = ask(gateway, spoken.route, 2, deadline_ms=300)
            elapsed = time.monotonic() - started
        assert (result["status"], result["citations"]) == ("UNKNOWN", [])
        assert 0.3 <= elapsed < 0.7
        # 沒有自動重送。下一個問題才會產生第二次請求，並正常取得答案。
        assert server.wait_for_complete_request(1, timeout=1.0)
        assert len(server.requests) == 1
        assert ask(gateway, spoken.route, 3, deadline_ms=5000)["status"] == "FOUND"
    assert len(server.requests) == 2 and server.closed_by_client == [True]
    assert threading.active_count() == threads


def test_revocation_during_slow_answer_is_not_skipped(spoken):
    """回應抵達時截止點已過，來源也已撤回，仍以重讀結果為準。"""
    gateway = spoken.connect()
    spoken.clock = 1000.0

    def answer(request):
        spoken.clock += 1
        spoken.rows = [replace(row, revoked_at="2026-12-20T10:59:00Z") for row in spoken.rows]
        return spoken.answer

    spoken.transport._handler = answer
    result = ask(gateway, spoken.route, 2, deadline_ms=800)
    assert len(spoken.transport.requests) == 1 and result["status"] != "FOUND" and result["citations"] == []


@pytest.mark.parametrize("status,supports", [("FOUND", (1,)), ("NO_ANSWER", ()), ("CONFLICT", (1,)), ("UNKNOWN", ())])
def test_gateway_returns_the_verdict_unchanged(spoken, status, supports):
    from tests.full_v1.acceptance.test_cross_channel_knowledge import judged

    spoken.judge = judged(status, *supports)
    result = ask(spoken.connect(), spoken.route, 2)
    assert (result["status"], len(result["citations"])) == (status, int(status == "FOUND"))


@pytest.mark.parametrize("engine,remaining", [(0.3, 0.5), (0.8, None)])
def test_gateway_deadline_covers_judgement(spoken, engine, remaining):
    from unittest.mock import Mock
    from services.source_context.evidence_judge import EvidenceJudge

    client, answer = Mock(), spoken.answer
    client.with_options.return_value.responses.create.side_effect = TimeoutError("synthetic")
    gateway = spoken.connect()
    spoken.clock, spoken.judge = 1000.0, EvidenceJudge(client, "synthetic", 5.0)

    def slow(request):
        spoken.clock += engine
        return answer

    spoken.transport._handler = slow
    result = ask(gateway, spoken.route, 2, deadline_ms=800)
    assert (result["status"], result["citations"]) == ("UNKNOWN", [])
    assert [c.kwargs["timeout"] for c in client.with_options.call_args_list] == (
        [] if remaining is None else [pytest.approx(remaining)])
    # 判定逾時只影響這次查詢，同一通話可繼續。
    from tests.full_v1.acceptance.test_cross_channel_knowledge import accept_all
    spoken.judge, engine = accept_all, 0
    assert ask(gateway, spoken.route, 3, deadline_ms=800)["status"] == "FOUND"


@pytest.mark.parametrize("timeout", [False, True])
def test_deadline_does_not_change_transaction_dispatch(gated, timeout):
    """deadline_ms 只限制知識檢索。交易仍送出一次，供應商逾時仍為 UNKNOWN，收據仍可查核。"""
    gated.registry, gated.timeout = flag(gated), timeout
    result = gated.gateway.ingest(event(gated.route, 2, "tool_proposal", tool_name=CANCEL, arguments={},
                                        business_operation_key=KEY, deadline_ms=1))["result"]
    assert result["outcome"] == ("unknown" if timeout else "pending")
    gated.receipts = [gated.receipt("UNKNOWN")]
    result = gated.gateway.ingest(event(gated.route, 3, "tool_proposal", tool_name="receipt.lookup", arguments={},
                                        deadline_ms=1))["result"]
    assert (result["outcome"], result["data"]["status"]) == ("ok", "SUCCEEDED")
    assert gated.calls == [("submit", KEY), ("lookup", KEY)]
