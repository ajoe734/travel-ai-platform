"""Hosted PG only. WebRTC handshake capabilities here are synthetic, never carrier evidence."""
from contextlib import contextmanager
from dataclasses import replace
import time
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest

from connectors.voice_gateway.boundary import (
    CAP_TRANSPORT_MAP, VoiceGatewayBoundary, default_development_capabilities,
)
from connectors.voice_gateway.types import (
    MediaEventEnvelope, RecordingDecision, RecordingProofKind, SessionState, TransferState, TransportKind,
    VerificationTier, media_event_payload_hash,
)
from db.repository import full_v1, voice_repository
from db.seeds import full_v1 as seed
from services.ops.canary import CanaryClosed, CanaryRegistry, ChannelFlag
from services.ops.telemetry import TelemetryHandler
from services.voice.errors import VoiceStateConflict
from services.voice.gateway import TravelGateway, VoiceRoute
from services.voice.gateway_store import GatewayStore, Segment
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding
from tests.db.full_v1_schema.test_thread import END, grant, inbound, ref, room, stores
from tests.db.full_v1_source_context.test_ragflow_isolation import (  # noqa: F401
    EFF_FROM, EFF_UNTIL, _FakeSyncTransport, _bound_cfg, _boundary, _remote_doc, _ret_ok, _seed_source,
    _seed_sync_approval, _sync_ok, install, stores as merchant_stores,
)


def uid():
    return str(uuid4())


@pytest.fixture
def call(conn, admin_database_url, request):
    namespace, actor = uuid4(), uid()
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, "eng02_test_app_user")
    north = seed.ids(namespace, "north")
    tenant = north["store"]
    voice = VoiceService(transfer_destinations={"desk"})
    binding = TrustedVoiceBinding(tenant, uid(), uid(), uid(), uid(), north["case"], uid())

    def transaction(route):
        return full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor)

    with transaction(None):
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')", (tenant, binding.account_id, uid()))
        session = voice.create_thread_bound_session(
            conn, binding=binding, transport="WEBRTC", provider_session_ref=binding.provider_ref,
            recording_policy={"recording": getattr(request, "param", False)}, recording_notice_given=False)
        subject = uid()
        link = grant(conn, north, session["id"], binding.conversation_id, subject)
        route = VoiceRoute(binding, session["id"], subject, link["identity_grant"]["id"], 1, 1, TransportKind.WEBRTC,
                           VerificationTier.CONTRACT_UNIT)
        voice.start_session(conn, **route.local())
    store = GatewayStore(voice=voice, transaction=transaction, agent_options=lambda _: pytest.fail("no dispatch"),
                         segment=lambda *_: Segment("zh-TW", 0.42, "FINAL", "unretained", business_key="booking:demo:1"))
    return connected(store, route), route


def connected(store, route):
    tenant, binding = route.binding.tenant_id, route.binding
    caps = default_development_capabilities()
    key = CAP_TRANSPORT_MAP[TransportKind.WEBRTC]
    caps[key] = replace(caps[CAP_TRANSPORT_MAP[TransportKind.PBX_ARI_EXTERNAL_MEDIA]],
                        capability_key=key, inventory_model="WEBRTC_PEER")
    gateway = TravelGateway(VoiceGatewayBoundary(caps), tenants=[tenant], resolve=lambda *_: route, store=store)
    gateway.connect(tenant, binding.provider_ref, dict(peer_connection_ref="contract", codec="opus",
                                                       sample_rate_hz=48000, ice_state="connected"))
    return gateway


def send(gateway, route, index, kind, **payload):
    return gateway.ingest(MediaEventEnvelope(
        event_version="1.0", event_id=f"evt-{index}", source_event_id=f"src-{index}", sequence=index,
        **route.gateway(), transport=route.transport, verification_tier=route.tier, connection_generation=1,
        owner_epoch=route.owner_epoch, playback_generation=1, playback_sequence=0, response_id="response", item_id="item",
        call_id=f"call-{index}", kind=kind, occurred_at="2026-12-21T00:00:00Z",
        payload_hash=media_event_payload_hash(payload), payload=payload))


def test_denied_recording_live_turn_and_barge_in(call):
    gateway, route = call
    args = (route.binding.tenant_id, route.binding.provider_ref)
    gateway.notice(*args, notice_ref="travel:notice", played_ref="played")
    state = gateway.recording(*args, decision=RecordingDecision.DECLINED, proof=RecordingProofKind.DTMF)
    assert not state.recording_active and state.live_voice_allowed
    send(gateway, route, 1, "input_transcript", text="not retained")
    with pytest.raises(PermissionError, match="unverified proposal"):
        send(gateway, route, 2, "tool_proposal", tool_name="booking.propose", arguments={},
             business_operation_key="booking:demo:1")
    with gateway.store.control(route) as (conn, voice):
        turn = voice_repository.latest_turn(conn, **route.local())
        assert turn["transcript_ref"] is None and turn["status"] == "FINAL"
        playback = voice.create_playback(conn, **route.local(), demand_revision=turn["demand_revision"])
    send(gateway, route, 3, "response_started")
    send(gateway, route, 4, "barge_in_truncated")
    with gateway.store.control(route) as (conn, voice):
        assert conn.execute("SELECT status FROM voice_playback WHERE id=%s", (playback,)).fetchone() == ("INTERRUPTED",)
        events = conn.execute("SELECT payload FROM outbox_event WHERE aggregate_type='VoiceGateway' "
                              "AND aggregate_id=%s ORDER BY sequence", (route.session_id,)).fetchall()
        assert [e[0]["kind"] for e in events] == ["input_transcript", "response_started", "barge_in_truncated"]
        assert events[0][0]["turn_id"] == turn["id"] and "not retained" not in str(events)
    send(gateway, route, 5, "disconnected")
    with gateway.store.control(route) as (conn, voice):
        challenge = voice.issue_resume_challenge(conn, **route.local(), proof="verified", expires_at="infinity")
    record, resumed = gateway.reconnect(*args, challenge_id=challenge, proof="verified")
    assert record.connection_generation == 2 and resumed["id"] == route.session_id
    assert resumed["continuation"]["case_id"] == route.binding.case_id


def test_missed_transfer_preserves_work_before_connected(call):
    gateway, route = call
    args = (route.binding.tenant_id, route.binding.provider_ref)
    missed = gateway.request_transfer(*args, "desk")
    assert gateway.transfer_result(*args, missed.transfer_id, TransferState.FAILED_NO_AGENT).followup_preserved
    with gateway.store.control(route) as (conn, _):
        local = gateway.store.transfer_id(conn, route, missed.transfer_id)
        assert conn.execute("SELECT case_id::text FROM work WHERE id=%s", (local,)).fetchone() == (route.binding.case_id,)
    next_call = gateway.request_transfer(*args, "desk")
    gateway.transfer_result(*args, next_call.transfer_id, TransferState.RINGING)
    with pytest.raises(ValueError):
        gateway.transfer_result(*args, next_call.transfer_id, TransferState.BRIDGED_CONNECTED)
    bridge = gateway.transfer_result(*args, next_call.transfer_id, TransferState.BRIDGED_CONNECTED,
                                     connected_ref="contract-bridge")
    assert bridge.owner_epoch_after == 2
    with gateway.store.control(route) as (conn, _):
        _, case = voice_repository.lock_session_and_case(conn, **route.local())
        assert case["current_owner"]["actor_kind"] == "HUMAN_MERCHANT"


def ended_transfer(gateway, route, *, ringing=False):
    """旅客在轉接未決時掛斷。回傳遠端轉接、本地識別與讀取兩側狀態的函式。"""
    args = route.binding.tenant_id, route.binding.provider_ref
    transfer = gateway.request_transfer(*args, "desk")
    if ringing:
        gateway.transfer_result(*args, transfer.transfer_id, TransferState.RINGING)
    assert send(gateway, route, 1, "ended")["status"] == "ok"
    with gateway.store.control(route) as (conn, _):
        local = gateway.store.transfer_id(conn, route, transfer.transfer_id)

    def state():
        # 另開交易讀取，授權到期後仍可核對資料庫內容。
        with gateway.store.transaction(route) as conn:
            session, case = voice_repository.lock_session_and_case(conn, **route.local())
            rows = conn.execute("SELECT status,provider_result_ref FROM voice_transfer WHERE session_id=%s",
                                (route.session_id,)).fetchall()
            work = conn.execute("""SELECT w.id::text,w.work_type,e.event_type FROM work w JOIN work_event e
                                   ON (e.tenant_id,e.work_id)=(w.tenant_id,w.id) WHERE w.case_id=%s
                                   AND w.work_type='VOICE_TRANSFER_FOLLOWUP'""", (case["id"],)).fetchall()
        return (session["status"], case["current_owner"], case["owner_revision"], rows, work,
                gateway.boundary.get_session(**route.gateway()).state)

    return args, transfer.transfer_id, local, state


@pytest.mark.parametrize("ringing", [False, True])
@pytest.mark.parametrize("terminal", [TransferState.FAILED_NO_AGENT, TransferState.CANCELLED])
def test_provider_failure_after_caller_hung_up(call, terminal, ringing):
    gateway, route = call
    args, remote, local, state = ended_transfer(gateway, route, ringing=ringing)
    before = state()
    assert (before[0], before[4], before[5]) == ("CLOSED", [], SessionState.CLOSED)
    expected = ("CLOSED", *before[1:3], [("FAILED", remote)],
                [(local, "VOICE_TRANSFER_FOLLOWUP", "VoiceTransferFollowupRequested")], SessionState.CLOSED)
    for _ in range(2):
        record = gateway.transfer_result(*args, remote, terminal)
        assert (record.state, record.owner_epoch_after) == (terminal, route.owner_epoch)
        assert state() == expected
    with pytest.raises(VoiceStateConflict):
        gateway.transfer_result(*args, remote, TransferState.BRIDGED_CONNECTED, connected_ref="late-bridge")
    assert state() == expected


def test_late_bridge_and_expired_grant_stay_pending(call, admin_database_url):
    """晚到的接通仍須向供應商查證。授權到期後，失敗回報也不放行。"""
    gateway, route = call
    args, remote, _, state = ended_transfer(gateway, route, ringing=True)
    before = state()
    with pytest.raises(VoiceStateConflict):
        gateway.transfer_result(*args, remote, TransferState.BRIDGED_CONNECTED, connected_ref="late-bridge")
    assert state() == before
    with psycopg.connect(admin_database_url) as admin:
        # 授權只可新增。僅在測試中略過觸發器，模擬時間已過期限。
        admin.execute("SET session_replication_role = replica")
        assert admin.execute("UPDATE session_grant SET expires_at=clock_timestamp() WHERE id=%s",
                             (route.identity_grant_id,)).rowcount == 1
    with pytest.raises(PermissionError, match="expired or revoked"):
        gateway.transfer_result(*args, remote, TransferState.FAILED_NO_AGENT)
    assert state() == before


@pytest.mark.parametrize("kind", ["ended", "disconnected", "reconnecting"])
def test_media_after_human_bridge(call, kind):
    gateway, route = call
    args = route.binding.tenant_id, route.binding.provider_ref
    transfer = gateway.request_transfer(*args, "desk")
    gateway.transfer_result(*args, transfer.transfer_id, TransferState.RINGING)
    bridge = gateway.transfer_result(*args, transfer.transfer_id, TransferState.BRIDGED_CONNECTED,
                                     connected_ref="contract-bridge")
    route = replace(route, owner_epoch=bridge.owner_epoch_after)
    gateway.resolve = lambda *_: route
    assert send(gateway, route, 1, kind)["status"] == "ok"
    assert args not in gateway._pending
    with gateway.store.control(route) as (conn, _):
        session, case = voice_repository.lock_session_and_case(conn, **route.local())
        assert session["status"] == "CLOSED"
        assert case["current_owner"]["actor_kind"] == "HUMAN_MERCHANT"
        assert conn.execute("""SELECT payload->>'kind', payload->>'owner_epoch' FROM outbox_event
                               WHERE aggregate_id=%s AND event_type='VoiceGateway.Media'""",
                            (route.session_id,)).fetchall() == [(kind, "2")]


@pytest.mark.parametrize("call,initial,expected", [
    (True, RecordingDecision.GRANTED, "REDACTED"),
    (False, RecordingDecision.DECLINED, "DECLINED"),
], indirect=["call"])
def test_revoke_retention_after_decision(call, initial, expected):
    gateway, route = call
    args = route.binding.tenant_id, route.binding.provider_ref
    revoke = dict(decision=RecordingDecision.REVOKED, proof=RecordingProofKind.DTMF)
    with pytest.raises(VoiceStateConflict, match="invalid recording transition"):
        gateway.recording(*args, **revoke)
    gateway.notice(*args, notice_ref="travel:notice", played_ref="played")
    with pytest.raises(VoiceStateConflict, match="invalid recording transition"):
        gateway.recording(*args, **revoke)
    prior = gateway.recording(*args, decision=initial, proof=RecordingProofKind.SPOKEN_ATTESTATION,
                              retain_transcript=True)
    assert prior.transcript_retention_allowed and prior.recording_active == (initial is RecordingDecision.GRANTED)
    state = gateway.recording(*args, **revoke)
    assert state == gateway.boundary.get_recording_state(**route.gateway())
    assert state.decision is RecordingDecision.REVOKED and state.channel_proof is RecordingProofKind.DTMF
    assert state.live_voice_allowed and not state.transcript_retention_allowed
    assert not state.recording_active and state.manifest_ref is None
    with gateway.store.control(route) as (conn, _):
        session, _ = voice_repository.lock_session_and_case(conn, **route.local())
        assert session["recording_status"] == expected


def remedy_call(conn, stores, *, replies, canary=None):
    """LINE 主線上的語音售後操作。來源、供應商與登入為合成，交易、授權與收據走正式 repository。"""
    from db.repository.full_v1.thread_scope import issue_grant
    from services.aftercare.service import operation_key
    from services.aftercare.thread_tools import RemedyRuntime
    from services.conversations.agent import View
    from services.conversations.context import read_tool_receipts
    from services.conversations.text import load_text_thread_state
    from tests.db.full_v1_aftercare.test_thread_tools_pg import prepare

    actor, x, _ = stores
    source, selected, ownership, _ = prepare(conn, stores, "CANCEL")
    line = selected.binding
    tenant, thread = x["store"], line["thread"]["id"]
    plan = source.approved["plan"]
    key = operation_key(plan["order"], "CANCEL", plan["source"])

    def transaction(_=None):
        return full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor)

    with transaction():
        sid, account, conversation = room(conn, x, "VOICE", thread, [x["case"]])
        subject = source.subject["actor_id"]
        link = grant(conn, x, sid, conversation, subject)
        link.update(purpose="CANCEL", identity_grant=ref(x, uid()),
                    challenge=dict(link["challenge"], challenge=ref(x, uid())))
        issue_grant(conn, link, session_id=sid)
        binding = dict(line, session=ref(x, sid), conversation=ref(x, conversation),
                       identity_grant=link["identity_grant"], channel_identity=link["identity"]["channel_identity"])
    chosen = replace(selected, binding=binding)
    route = VoiceRoute(TrustedVoiceBinding(tenant, thread, conversation, account, conversation, x["case"], sid),
                       sid, subject, link["identity_grant"]["id"], 1, 1, TransportKind.WEBRTC,
                       VerificationTier.CONTRACT_UNIT)
    tool = "aftercare.cancel.propose"
    proposal = dict(schema_version="1.1", tenant_id=tenant, binding=binding, proposal=ref(x, chosen.preview),
                    proposal_revision=1, request_hash=chosen.digest, expires_at=plan["source"]["expires_at"],
                    output=dict(tool=tool))
    origin = dict(schema_version="1.0", tenant_id=tenant, source=ref(x, x["source"]), account=ref(x, x["account"]),
                  scope=ref(x, tenant), external_ref="mock", observed_at="2026-01-01T00:00:00Z",
                  source_revision="1", usage="ACTIVE", purpose="CANCEL")
    operation = dict(schema_version="1.0", tenant_id=tenant, actor=ownership["owner"], ownership=ownership,
                     task=ref(x, uid()), resource=binding["resource"], target_revision=plan["order"]["revision"],
                     demand_revision=1, operation="aftercare.cancel", business_key=key, request_hash=chosen.digest,
                     policy_version="v1", source=origin)
    source.replies = replies
    runtime = RemedyRuntime(conn, actor, source, source, lambda *_: (chosen, ownership, True))

    def read(c):
        current = dict(binding, thread_revision=load_text_thread_state(c, thread_id=thread)["revision"])
        rows = read_tool_receipts(c, current)
        return View(current, [], [] if rows else [proposal], rows, operation)

    store = GatewayStore(
        voice=VoiceService(), transaction=transaction, canary=canary,
        segment=lambda *_: Segment("zh-TW", 1.0, "FINAL", business_key=key),
        agent_options=lambda _: dict(holder="test", aftercare=runtime, read=read,
                                     read_tool=lambda *_, **__: pytest.fail("read reached")))

    def propose(gateway, index):
        return send(gateway, route, index, "tool_proposal", tool_name=tool, arguments={}, business_operation_key=key)

    return SimpleNamespace(store=store, route=route, source=source, key=key, line=line, transaction=transaction,
                           propose=propose, tenant=tenant, other=stores[2]["store"])


def voice_flag(tenant, mode="ENABLED", channel="VOICE", environment="MOCK"):
    return CanaryRegistry([ChannelFlag(tenant, channel, environment, mode=mode, single_owner=True)])


def test_voice_submission_then_line_lookup_reads_same_receipt(conn, stores):
    from services.conversations.agent import View, run_turn
    from services.conversations.context import read_tool_receipts

    x = remedy_call(conn, stores, replies=["PENDING"])
    route, sid = x.route, x.route.session_id
    gateway = connected(x.store, route)
    send(gateway, route, 1, "input_transcript")
    result = x.propose(gateway, 2)
    assert result["result"]["outcome"] == "pending"
    send(gateway, route, 3, "disconnected")
    text = dict(x.line, thread_revision=3)

    def read(c):
        return View(text, [], [], read_tool_receipts(c, text))

    lookup = run_turn(transaction=x.transaction, read=read, model=lambda _: dict(tool="receipt.lookup"), holder="test")
    assert lookup["receipt"]["id"] == result["result"]["data"]["receipt_id"]
    assert lookup["binding"]["session"]["id"] == sid and lookup["business_key"] == x.key
    assert x.source.calls == [("submit", x.key)]
    with x.transaction():
        saved = conn.execute("""SELECT payload FROM outbox_event WHERE aggregate_type='VoiceGateway'
                                AND aggregate_id=%s AND payload->>'kind'='tool_proposal'""", (sid,)).fetchone()[0]
        assert saved["receipt_id"] == lookup["receipt"]["id"] and saved["call_id"] == "call-2"


def remedy_rows(x):
    with x.transaction() as conn:
        return tuple(conn.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s AND business_key=%s",
                                  (x.tenant, x.key)).fetchone()[0] for table in ("remedy_action", "execution_task"))


def test_closed_voice_channel_never_reaches_provider_and_resumes_once(conn, stores):
    """渠道與環境讀自 PG。拒絕不占用業務鍵與 call_id，恢復後同一事件只送出一次。"""
    state = SimpleNamespace(registry=CanaryRegistry())
    x = remedy_call(conn, stores, replies=["PENDING"], canary=lambda: state.registry)
    gateway, exported = connected(x.store, x.route), []
    handler = TelemetryHandler(exported.append).attach()
    try:
        send(gateway, x.route, 1, "input_transcript", text="synthetic-private-text")
        for state.registry in (
                CanaryRegistry(), voice_flag(x.tenant, "DISABLED"), voice_flag(x.tenant, "STOPPED"),
                voice_flag(x.tenant, environment="SANDBOX"), voice_flag(x.tenant, channel="LINE"), voice_flag(x.other)):
            with pytest.raises(CanaryClosed):
                x.propose(gateway, 2)
            for tool, arguments in (("quote.lookup", {}), ("knowledge.search", dict(query="synthetic-private-text"))):
                with pytest.raises(CanaryClosed):
                    send(gateway, x.route, 2, "tool_proposal", tool_name=tool, arguments=arguments)
        assert x.source.calls == [] and remedy_rows(x) == (0, 0)
        state.registry = voice_flag(x.tenant)
        assert x.propose(gateway, 2)["result"]["outcome"] == "pending"
        assert x.propose(gateway, 3)["status"] == "reused"
    finally:
        handler.close()
    assert x.source.calls == [("submit", x.key)] and remedy_rows(x) == (1, 1)
    gates = [r["attributes"] for r in exported if r.get("event_name") == "canary_gate"]
    assert [g["travel.outcome"] for g in gates[::3][:6]] == [
        "DEFAULT_DISABLED", "CHANNEL_DISABLED", "MUTATIONS_STOPPED", "ENVIRONMENT_MISMATCH",
        "DEFAULT_DISABLED", "DEFAULT_DISABLED"]
    assert {(g["travel.channel"], g["travel.thread_id"], g["travel.channel_session_id"], g["travel.case_id"])
            for g in gates} == {("VOICE", x.route.binding.thread_id, x.route.session_id, x.route.binding.case_id)}
    assert "synthetic-private-text" not in str(exported)


def test_stopped_voice_channel_reconciles_unknown_with_original_key(conn, stores):
    state = SimpleNamespace(registry=None)
    x = remedy_call(conn, stores, replies=["TIMEOUT", "SUCCEEDED"], canary=lambda: state.registry)
    state.registry = voice_flag(x.tenant)
    gateway = connected(x.store, x.route)
    send(gateway, x.route, 1, "input_transcript")
    first = x.propose(gateway, 2)["result"]
    assert first["outcome"] == "unknown" and x.source.calls == [("submit", x.key)]

    # 停寫並重建 Gateway，模擬程序重啟後沒有快取。
    gateway = connected(x.store, x.route)
    send(gateway, x.route, 3, "input_transcript")
    evaluations = iter([voice_flag(x.tenant)])
    state.registry = voice_flag(x.tenant, "STOPPED")
    x.store.canary = lambda: next(evaluations, state.registry)
    # 前置檢查後才停寫。原鍵已受理，讀回原 UNKNOWN 收據，不回報為未送出。
    raced = x.propose(gateway, 4)["result"]
    assert (raced["outcome"], raced["data"]) == ("unknown", first["data"])
    with pytest.raises(CanaryClosed):
        x.propose(gateway, 5)
    final = send(gateway, x.route, 5, "tool_proposal", tool_name="receipt.lookup", arguments={})["result"]
    assert (final["outcome"], final["data"]["status"]) == ("ok", "SUCCEEDED")
    assert x.source.calls == [("submit", x.key), ("lookup", x.key)] and remedy_rows(x) == (1, 1)


@pytest.mark.parametrize("evaluations", [1, 2, 3])
def test_stop_after_admission_rolls_back_and_rejects(conn, stores, evaluations):
    """前置檢查、兩次快照及 TX1 內的提交前重讀。最後一次停寫時，已寫入的受理須整筆回滾。"""
    state = SimpleNamespace(seen=0, limit=evaluations)
    x = remedy_call(conn, stores, replies=["PENDING"])

    def canary():
        state.seen += 1
        return voice_flag(x.tenant, "ENABLED" if state.seen <= state.limit else "STOPPED")

    x.store.canary = canary
    gateway = connected(x.store, x.route)
    send(gateway, x.route, 1, "input_transcript")
    result = x.propose(gateway, 2)["result"]
    assert state.seen == evaluations + 1
    assert (result["outcome"], result["error_code"], result["operation_ref"]) == (
        "rejected", "CAPABILITY_UNAVAILABLE", None)
    assert x.source.calls == [] and remedy_rows(x) == (0, 0)
    with x.transaction():
        saved = conn.execute("""SELECT payload FROM outbox_event WHERE aggregate_type='VoiceGateway'
                                AND aggregate_id=%s AND payload->>'kind'='tool_proposal'""",
                             (x.route.session_id,)).fetchone()[0]
        assert (saved["outcome"], saved["receipt_id"]) == ("rejected", None)
    # 同一程序恢復後讀回舊拒絕。重建 Gateway 後才能以同一鍵送出一次。
    state.limit = float("inf")
    replay = x.propose(gateway, 3)
    assert (replay["status"], replay["result"]["outcome"], x.source.calls) == ("reused", "rejected", [])
    gateway = connected(x.store, x.route)
    send(gateway, x.route, 4, "input_transcript")
    assert x.propose(gateway, 5)["result"]["outcome"] == "pending"
    assert x.source.calls == [("submit", x.key)] and remedy_rows(x) == (1, 1)


def test_wait_correction_and_stale_generation(call):
    from datetime import datetime, timedelta, timezone
    gateway, route = call
    args = (route.binding.tenant_id, route.binding.provider_ref)
    now = datetime.now(timezone.utc)
    gateway.store.voice._clock = lambda: now
    send(gateway, route, 1, "input_transcript")
    query = dict(generation=1, demand_revision=1, query_id=uid(), topic="PRICE", audio_available=True)
    gateway.query_progress(*args, **query, event="STARTED")
    assert gateway.query_progress(*args, **query, event="WAITING") is None
    now += timedelta(seconds=3)
    wait = gateway.query_progress(*args, **query, event="WAITING")
    assert wait["playback_id"]
    with pytest.raises(PermissionError):
        gateway.correct(*args, generation=2, demand_revision=1, resume_count=0)
    assert gateway.correct(*args, generation=1, demand_revision=1, resume_count=0) == 2
    with gateway.store.control(route) as (conn, _):
        assert voice_repository.latest_turn(conn, **route.local())["status"] == "SUPERSEDED"
        assert conn.execute("SELECT status FROM voice_playback WHERE id=%s",
                            (wait["playback_id"],)).fetchone() == ("INTERRUPTED",)


def test_gateway_wait_without_audio_is_text_only_and_persists_across_rebuild(call):
    """正式 PG 路徑驗證：兩秒後只寫 VoiceQueryWaiting，絕不建立播放列或事後補播。"""
    from datetime import datetime, timedelta, timezone

    gateway, route = call
    args = (route.binding.tenant_id, route.binding.provider_ref)
    now = datetime.now(timezone.utc)
    gateway.store.voice._clock = lambda: now
    send(gateway, route, 1, "input_transcript")
    query = dict(generation=1, demand_revision=1, query_id=uid(), topic="PRICE", audio_available=False)
    assert gateway.query_progress(*args, **query, event="STARTED") is None
    now += timedelta(milliseconds=1999)
    assert gateway.query_progress(*args, **query, event="WAITING") is None
    now += timedelta(milliseconds=1)
    wait = gateway.query_progress(*args, **query, event="WAITING")
    assert wait == dict(text="正在查詢最新報價，請稍候。", speech=None, playback_id=None)
    assert gateway.query_progress(*args, **query, event="WAITING") is None
    rebuilt = connected(gateway.store, route)
    assert rebuilt.query_progress(*args, **dict(query, audio_available=True), event="WAITING") is None
    with rebuilt.store.control(route) as (conn, _):
        assert conn.execute("SELECT count(*) FROM voice_playback WHERE tenant_id=%s AND session_id=%s",
                            (args[0], route.session_id)).fetchone() == (0,)
        assert conn.execute("""SELECT event_type FROM outbox_event WHERE tenant_id=%s
                               AND aggregate_type='VoiceQuery' AND correlation_id=%s ORDER BY sequence""",
                            (args[0], route.session_id)).fetchall() == [
                                ("VoiceQueryStarted",), ("VoiceQueryWaiting",)]


def test_verified_human_return_requires_fresh_reads(call):
    from db.repository.full_v1.thread_scope import append_lease
    from services.conversations.ownership import LeaseEvent, apply_thread_event, locked_lease

    gateway, route = call
    b = route.binding
    args = (b.tenant_id, b.provider_ref)
    x = {"store": b.tenant_id}
    thread = ref(x, b.thread_id)
    bridge = uid()
    with gateway.store.control(route) as (conn, _):
        _, case = voice_repository.lock_session_and_case(conn, **route.local())
        owner = case["current_owner"]
        actor = conn.execute("SELECT current_setting('app.actor_id')").fetchone()[0]
        lease = dict(schema_version="1.1", tenant_id=b.tenant_id, thread=thread, owner=ref(x, owner["actor_id"]),
                     owner_epoch=1, state="AI_ACTIVE", handoff_attempt=None, accepted_evidence=None,
                     connected_evidence=None, expires_at="2099-01-01T00:00:00Z")
        append_lease(conn, lease, expected_epoch=0)
    transfer = gateway.request_transfer(*args, "desk")
    gateway.transfer_result(*args, transfer.transfer_id, TransferState.RINGING)
    with gateway.store.control(route) as (conn, _):
        local = gateway.store.transfer_id(conn, route, transfer.transfer_id)
        request = LeaseEvent(thread=thread, event_id=uid(), kind="REQUEST", expected_epoch=1, attempt=ref(x, local))
        apply_thread_event(conn, request)
        claim = replace(request, event_id=uid(), kind="CLAIM", expected_epoch=2, source="PBX",
                        actor=ref(x, actor), accepted_evidence=ref(x, uid()), connected_evidence=ref(x, bridge))
        proof = dict(thread=thread, attempt=claim.attempt, actor=claim.actor, expected_epoch=2,
                     accepted=claim.accepted_evidence, connected=claim.connected_evidence, outcome="BRIDGED")
        apply_thread_event(conn, claim, read_evidence=lambda *_: proof)
    gateway.transfer_result(*args, transfer.transfer_id, TransferState.BRIDGED_CONNECTED, connected_ref=bridge)
    gateway.resolve = lambda *_: replace(route, owner_epoch=2)
    with pytest.raises(PermissionError):
        gateway.release(*args, transfer.transfer_id)
    reads = []
    def reader(name, current, epoch):
        assert epoch == 4 and current == thread
        reads.append(name)
        return ref(x, uid())
    gateway.store.resume_reader = reader
    assert gateway.release(*args, transfer.transfer_id).owner_epoch == 3
    assert set(reads) == {"updates", "sources", "authorization", "work", "receipts"}
    with gateway.store.control(route) as (conn, _):
        session, case = voice_repository.lock_session_and_case(conn, **route.local())
        assert session["status"] == "ACTIVE" and case["current_owner"] == owner
        assert session["case_owner_revision"] == case["owner_revision"] == 2
        assert locked_lease(conn, b.thread_id)["owner_epoch"] == 5


def voice_document(session, selected, x):
    """經正式核准與同步入庫的語音渠道文件。引擎回應為合成資料。"""
    from hashlib import sha256
    from connectors.ragflow import DocumentPayload, RagflowIngestionConnector
    from services.source_context import ragflow_sync as sync

    inst, ds, doc = uid(), uid(), uid()
    cred = f"projects/ci/secrets/{ds}/versions/1"
    config, content = _bound_cfg(inst, cred), b"Check-in 15:00"
    payload = DocumentPayload(document_name="checkin.txt", source_uri="gs://travel-ci/a/checkin.txt",
                              source_hash=sha256(content).hexdigest(), mode="local", content_bytes=content)
    fields = dict(channel="VOICE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
                  source_context_purpose="guest_terms", visibility="traveler_visible")
    with session.command(selected) as ctx:
        sync.register_tenant_dataset(ctx, instance_id=inst, dataset_id=ds, isolation_mode="DEDICATED_DATASET",
                                     credential_ref=cred, base_url=config.base_url, embedding_model="BAAI/bge-m3@BAAI")
        source, revision = _seed_source(ctx, x, channel="VOICE")
        keys = dict(source_id=source, revision=revision, instance_id=inst, dataset_id=ds)
        approval, approved = _seed_sync_approval(ctx, x, **keys, **fields, payload=payload)
    boundary = _boundary(x["store"], inst, ds, cred)

    def engine(*replies):
        return RagflowIngestionConnector(boundary, transport=_FakeSyncTransport([_sync_ok(r) for r in replies]))

    sync.sync_source_document(session, selected, **keys, **fields, document_payload=payload, approval_id=approval,
                              approved_at=approved, effective_from=EFF_FROM, effective_until=EFF_UNTIL,
                              ingestion_connector=engine([{"id": doc}], {"id": doc}, {}))
    remote = _remote_doc(x["store"], doc, ds, source, revision, payload, instance_id=inst, **fields)
    sync.reconcile_document_index(session, selected, require_index_change=False, source_id=source, revision=revision,
                                  ingestion_connector=engine({"docs": [remote]}))
    return config, (source, revision), dict(id="c-1", content=content.decode(), document_id=doc,
                                document_keyword=remote["name"], dataset_id=ds, similarity=0.9)


def test_deadline_covers_authorization_and_database_reads(merchant_stores):
    """授權、來源與會話讀自 PG。截止點計入這些交易與內容判定，並保留檢索後的撤回核對。"""
    from connectors.ragflow import RagflowTimeoutError, default_read_capability
    from db.repository import conversation_repository as threads
    from db.repository.full_v1 import thread_scope
    from services.conversations import agent, knowledge
    from services.data_governance import access as governance
    from services.source_context.evidence_judge import EvidenceJudge
    from services.source_context.knowledge import RegisteredRetrieval
    from tests.full_v1.acceptance.test_cross_channel_knowledge import accept_all, judged

    session, x, _, _ = merchant_stores
    tenant = x["store"]
    selected = session.switch(tenant)
    config, (source, revision), chunk = voice_document(session, selected, x)
    state = SimpleNamespace(delay=0, answer=None, requests=[], judge=accept_all)

    def send_to_engine(request):
        state.requests.append(request)
        return state.answer()

    def found():
        return _ret_ok([chunk])

    def timed_out():
        raise RagflowTimeoutError("synthetic timeout")

    def withdrawn():
        with session.command(selected) as ctx:
            governance.withdraw(ctx, source, "guest_terms", revision=revision, reason="synthetic")
        return found()

    retrieval = RegisteredRetrieval(session, selected, config, SimpleNamespace(send=send_to_engine),
                                    default_read_capability(), "room-deluxe", "zh-TW")
    thread = uid()
    with session.command(selected) as ctx:
        conn = ctx.conn
        sid, account, conversation = room(conn, x, "VOICE", thread, [x["case"]])
        link = grant(conn, x, sid, conversation, uid())
        link = dict(link, purpose="POLICY", identity_grant=ref(x, uid()),
                    challenge=dict(link["challenge"], challenge=ref(x, uid())))
        thread_scope.issue_grant(conn, link, session_id=sid)
        lease = dict(schema_version="1.1", tenant_id=tenant, thread=ref(x, thread), owner=ref(x, ctx.actor),
                     owner_epoch=1, state="AI_ACTIVE", expires_at=END, handoff_attempt=None,
                     accepted_evidence=None, connected_evidence=None)
        thread_scope.append_lease(conn, lease, expected_epoch=0)
        threads.append_event(conn, thread_id=thread, account_id=account, expected_revision=0,
                             event=dict(inbound(x, sid, 1), identity_grant=link["identity_grant"]))
    b = dict(schema_version="1.1", tenant_id=tenant, environment="MOCK", thread=lease["thread"], thread_revision=1,
             session=ref(x, sid), conversation=ref(x, conversation), subject=link["identity"]["subject"],
             case=link["case"], identity_grant=link["identity_grant"],
             channel_identity=link["identity"]["channel_identity"], link_revision=1, owner=lease["owner"],
             owner_epoch=1, owner_revision=0, work=ref(x, x["work"]), work_revision=1, case_revision=1,
             resource=link["resource"], purpose="POLICY", demand_revision=1)

    def read(conn):
        return agent.View(b, [], [], [])

    def access():
        with session.command(selected) as ctx:
            ctx.conn.execute("SELECT pg_sleep(%s)", (state.delay,))
            return knowledge.session_access(ctx, read=read, retrieval=retrieval, predicate="description")

    @contextmanager
    def transaction(_=None):
        with session.command(selected) as ctx:
            yield ctx.conn

    def current():
        with transaction() as conn:
            _, context, identity = agent._snapshot(conn, read)
            return context, identity.now

    tools = knowledge.read_tools(current=current, quote_request=None, knowledge_access=access,
                                 connector=retrieval, judge_evidence=lambda *args, **kw: state.judge(*args, **kw))
    route = VoiceRoute(TrustedVoiceBinding(tenant, thread, conversation, account, conversation, x["case"], sid), sid,
                       link["identity"]["subject"]["id"], link["identity_grant"]["id"], 1, 1, TransportKind.WEBRTC,
                       VerificationTier.CONTRACT_UNIT)
    store = GatewayStore(voice=VoiceService(), transaction=transaction,
                         segment=lambda *_: Segment("zh-TW", 1.0, "FINAL"),
                         agent_options=lambda _: dict(holder="test", read=read, read_tool=tools))
    gateway = connected(store, route)
    send(gateway, route, 1, "input_transcript")

    def ask(index, deadline_ms, answer, delay=0):
        state.answer, state.delay, state.requests[:] = answer, delay, []
        result = send(gateway, route, index, "tool_proposal", tool_name="knowledge.search",
                      arguments=dict(query="幾點入住？"), deadline_ms=deadline_ms)["result"]
        assert result["outcome"] == "ok"
        result = result["data"]["result"]
        return result["status"], len(result["citations"]), [r.timeout_seconds for r in state.requests]

    assert ask(2, 30000, found) == ("FOUND", 1, [config.timeout_seconds])
    # 送出前授權讀兩次，各延遲 0.2 秒。
    status, citations, (timeout,) = ask(3, 3000, timed_out, delay=0.2)
    assert (status, citations) == ("UNKNOWN", 0) and 0 < timeout <= 2.6
    assert ask(4, 300, found, delay=0.2) == ("UNKNOWN", 0, [])
    assert ask(5, 30000, found) == ("FOUND", 1, [config.timeout_seconds])
    for index, verdict in enumerate((("NO_ANSWER",), ("CONFLICT", 1)), 6):
        state.judge = judged(*verdict)
        assert ask(index, 30000, found) == (verdict[0], 0, [config.timeout_seconds])
    # 引擎回應時截止點已過，仍重讀來源，但不送出判定。
    client = Mock()

    def slow():
        time.sleep(0.6)
        return found()

    state.judge = EvidenceJudge(client, "synthetic", 5.0)
    status, citations, sent = ask(8, 600, slow)
    assert (status, citations, len(sent), client.mock_calls) == ("UNKNOWN", 0, 1, [])
    state.judge = accept_all
    status, citations, sent = ask(9, 3000, withdrawn)
    assert status != "FOUND" and citations == 0 and len(sent) == 1
