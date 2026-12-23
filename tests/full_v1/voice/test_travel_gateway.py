"""Synthetic transport. The PG projection/authorization snapshot is supplied by the fixture."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from connectors.voice_gateway import VoiceGatewayBoundary
from connectors.voice_gateway.types import (
    MediaEventEnvelope, TransportKind, VerificationTier, media_event_payload_hash, SessionState,
)
from services.conversations import agent
from services.conversations.context import ScopedReceipt
from services.ops.canary import CanaryClosed, CanaryRegistry, ChannelFlag
from services.voice.gateway import NativeTurn, TravelGateway, VoiceRoute
from services.voice.gateway_store import GatewayStore, playback_reference, Segment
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

    def execution(self, route, turn, tool):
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

    def transient(route, media, result, *, retain):
        attempts.append(media.source_event_id)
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
    assert attempts == ["source-1", "source-1"]
    assert len(store.events) == 1


def test_pending_turn_precedes_correction_and_owner_change(native, monkeypatch):
    from connectors.voice_gateway.types import TransferState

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
        def request_transfer(self, conn, **kwargs):
            changes.append(kwargs["destination_ref"])
            return "local"

        def interrupt_for_correction(self, conn, **kwargs):
            changes.append(kwargs["expected_demand_revision"])

    monkeypatch.setattr(store, "control", lambda _: nullcontext((None, Voice())), raising=False)
    monkeypatch.setattr(store, "link_transfer", lambda conn, route, local, request: request(), raising=False)
    with pytest.raises(PermissionError, match="pending media projection"):
        gw.request_transfer(*args, "desk")
    correction = dict(generation=1, demand_revision=1, resume_count=0)
    with pytest.raises(PermissionError, match="pending media projection"):
        gw.correct(*args, **correction)
    with pytest.raises(PermissionError, match="pending media projection"):
        gw.transfer_result(*args, "transfer", TransferState.BRIDGED_CONNECTED, connected_ref="bridge")
    assert not changes
    assert gw.ingest(media)["status"] == "ok"
    gw.correct(*args, **correction)
    assert gw.request_transfer(*args, "desk").transfer_id
    assert changes == [1, "desk"]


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

    def read_tool(context, output):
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
