"""由已驗簽的 HTTP 收件進入正式投影及受管內容庫。替換 SQL 連線，不啟動伺服器。"""
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from psycopg.pq import TransactionStatus

from connectors.messaging import SignedTextWebhookVerifier, WebhookAccountConfig
from connectors.voice_gateway.types import RecordingDecision, RecordingProofKind, TransportKind, VerificationTier
from services.application.http import Application, AuthenticatedContext, StaticSessionResolver
from services.application.thread_channels import SignedTextRoute
from services.application.threads import ThreadRuntime
from services.conversations.ingress import ChannelAccount
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.application.test_thread_content import read_content, sample_audio
from tests.full_v1.conversations.test_text_mapping import _attachment
from tests.full_v1.conversations.test_text_webhook_and_opt_in import SYNTHETIC_SECRET, _signed_headers
from tests.full_v1.delivery.test_verified_ingress import (
    ACCOUNT_A, ACTOR, CASE, CONVERSATION, NOW, SESSION, TENANT, THREAD, ObservableConnection, QueryResult,
    adapter, binding, uid,
)

INSTANT = datetime.fromisoformat(NOW)
END = INSTANT + timedelta(hours=1)
BODY = "請查核原案件"


class Receipts(ObservableConnection):
    ambiguous = broken = False

    def execute(self, sql, args=()):
        if sql == "SELECT clock_timestamp()":
            return QueryResult((INSTANT,))
        if sql == "SHOW transaction_isolation":
            return QueryResult(("read committed",))
        if "JOIN thread_case tc" in sql:
            if self.ambiguous:
                return QueryResult()
            event = self.events[-1]
            return QueryResult((TENANT, THREAD, CASE, SESSION, event["event_id"],
                                event["content_ref"]["id"], event["content_hash"]))
        if "SELECT e.event_type,e.visibility,i.raw_hash" in sql:
            row, = self.inbox.values()
            event = self.events[-1]
            return QueryResult((event["event_type"], event["visibility"], row[6]))
        if "INSERT INTO conversation_content " in sql:
            assert self.info.transaction_status == TransactionStatus.INTRANS
            if args[2] == "AUDIO":
                assert args == (TENANT, self.events[-1]["event_id"], "AUDIO", sample_audio(), AUDIO_END)
                self.calls.append("AUDIO")
            else:
                assert args == (TENANT, self.events[-1]["event_id"], "TEXT", BODY.encode(), END)
                self.calls.append("CONTENT")
            if self.broken:
                raise ConnectionError
            self.stored = args
            result = QueryResult()
            result.rowcount = 1
            return result
        return super().execute(sql, args)


def signed_route(conn):
    channel = adapter()
    verifier = SignedTextWebhookVerifier({"web": WebhookAccountConfig("web", channel, SYNTHETIC_SECRET)},
                                        resolve_binding=lambda *_: binding(), clock=lambda: NOW)
    return SignedTextRoute(ChannelAccount(TENANT, ACCOUNT_A, "MOCK", channel.producer, ACTOR),
                           "WEB", verifier, lambda _: None, lambda _: conn.calls.append("ACK"))


def application(conn, route=None, **options):
    route = route or signed_route(conn)
    runtime = ThreadRuntime(lambda: nullcontext(conn), lambda *_: True, "MOCK", channels=lambda *_: route,
                            **options)
    login = AuthenticatedContext(TENANT, dict(actor_kind="EMPLOYEE", actor_id=ACTOR), "MERCHANT_USER",
                                 frozenset({"workbench:read", "workbench:write"}))
    return Application(sessions=StaticSessionResolver({"merchant": login}), workbench=None, threads=runtime)


def send(app, *, headers=None, **changes):
    payload = dict(source_event_id="event", external_conversation_ref="external-room",
                   provider_session_ref="provider-session", external_actor_ref="external-user",
                   occurred_at=NOW, text=BODY, content_ref_id=uid(10), attachments=[asdict(_attachment())],
                   retain_until="2100-01-01T00:00:00Z", can_retain=True)
    raw = json.dumps(dict(payload, **changes), ensure_ascii=False)
    signature = _signed_headers("WEB", raw.encode(), timestamp=NOW)["X-Webhook-Signature"]
    body = dict(provider="web", payload=raw, timestamp=NOW, signature=signature)
    return call(app, "POST", f"/v1/threads/{THREAD}/inbound", body=dict(body, **(headers or {})))[:2]


def test_signed_text_is_saved_once_before_commit_and_ack():
    conn, retention = Receipts(), Mock(return_value=END)
    app = application(conn, retain_until=retention)
    status, result = send(app)
    assert status == 202 and result["outcome"] == "CREATED"
    assert conn.calls[-4:] == ["CONTENT", "UPDATE", "COMMIT", "ACK"]
    tx, key, kind = retention.call_args.args
    assert tx is conn and kind == "INBOUND_MESSAGE"
    assert (key.tenant_id, key.thread_id, key.case_id, key.session_id, key.event_id) == (
        TENANT, THREAD, CASE, SESSION, result["inbox_event_id"])
    assert BODY not in repr((result, conn.events))
    assert send(app) == (202, dict(result, outcome="DUPLICATE"))
    assert send(app, text="異內容") == (409, dict(result, outcome="CONFLICT"))
    assert retention.call_count == conn.calls.count("CONTENT") == 1
    assert conn.calls.count("ACK") == 2 and len(conn.events) == 1


def test_created_receipt_is_only_readable_with_an_independent_live_grant():
    class PolicyStore(Receipts):
        granted = False
        purpose = None

        def cursor(self, **kwargs):
            return nullcontext(self)

        def execute(self, sql, args=()):
            if "FROM reply_lease" in sql or "EXTERNAL_CONVERSATION_CLOSED" in sql:
                return QueryResult()
            if "FROM voice_transfer" in sql:
                return Mock(fetchall=lambda: [])
            if "set_config('app.content_purpose'" in sql:
                self.purpose = args[0] if args else None
                return QueryResult()
            if "SELECT e.id::text" in sql and "JOIN conversation_content c" in sql:
                assert self.purpose == "CASE_REVIEW"
                rows = (
                    [(self.stored[1],)]
                    if self.granted and self.stored and self.stored[2] == "TEXT" and self.stored[1] in args["event_ids"]
                    else []
                )
                return SimpleNamespace(fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows)
            if "SELECT c.payload FROM conversation_event" in sql:
                assert self.purpose == "CASE_REVIEW"
                assert self.stored[:3] == (args["tenant_id"], args["event_id"], args["kind"])
                return QueryResult((self.stored[3],) if self.granted else None)
            return super().execute(sql, args)

    conn = PolicyStore()
    app = application(conn, retain_until=lambda *_: END)
    status, receipt = send(app)
    assert status == 202
    args = app, THREAD, receipt["inbox_event_id"], "text"
    for granted in (False, True, False):
        conn.granted = granted
        t_status, timeline, _ = call(app, "GET", f"/v1/threads/{THREAD}/timeline")
        assert t_status == 200 and conn.purpose is None
        row = next(e for e in timeline["events"] if e["event_id"] == receipt["inbox_event_id"])
        assert row["content_available"] is granted
        status, payload, _ = read_content(*args)
        assert status == read_content(*args, method="HEAD")[0] == (200 if conn.granted else 403)
        assert (BODY.encode() in payload) == conn.granted and conn.purpose is None


@pytest.mark.parametrize("scenario", ["unset", "denied", "expired", "ambiguous", "metadata", "attachment_only"])
def test_signed_payload_cannot_enable_retention(scenario):
    conn = Receipts()
    conn.ambiguous = scenario == "ambiguous"
    policy = Mock(return_value={"denied": None, "expired": INSTANT}.get(scenario, END))
    app = application(conn, **({} if scenario == "unset" else {"retain_until": policy}))
    change = {"metadata": dict(retention="METADATA_ONLY", content_ref_id=None),
              "attachment_only": dict(text="")}.get(scenario, {})
    assert send(app, **change)[0] == 202
    assert "CONTENT" not in conn.calls and conn.calls[-1] == "ACK"
    assert policy.call_count == int(scenario in {"denied", "expired"})


def test_invalid_request_or_failed_content_storage_never_acknowledges():
    conn, policy = Receipts(), Mock(return_value=END)
    app = application(conn, retain_until=policy)
    assert send(app, headers={"retain_until": END.isoformat()})[0] == 400
    assert send(app, headers={"signature": "invalid"})[0] == 403
    assert not conn.inbox and not policy.called and "ACK" not in conn.calls
    conn.broken = True
    assert send(app)[0] == 503
    assert not conn.inbox and not conn.events and conn.calls[-1] == "ROLLBACK"
    assert "ACK" not in conn.calls
    conn.broken = False
    assert send(app)[0] == 202 and len(conn.events) == 1 and conn.calls[-1] == "ACK"


@pytest.mark.parametrize("invalid", [True, END.isoformat(), END.replace(tzinfo=None)])
def test_retention_deadline_must_be_trusted_and_timezone_aware(invalid):
    conn = Receipts()
    assert send(application(conn, retain_until=lambda *_: invalid))[0] == 409
    assert not conn.inbox and not conn.events and "ACK" not in conn.calls


AUDIO_END = END - timedelta(minutes=15)


def recording_consent(tenant, provider_ref, *, thread=THREAD, case=CASE, session=SESSION):
    from tests.db.full_v1_voice.test_travel_gateway_pg import connected
    from tests.full_v1.voice.test_travel_gateway import Projection

    store = Projection()
    binding = replace(store.route.binding, tenant_id=tenant, thread_id=thread, case_id=case, provider_ref=provider_ref)
    store.route = replace(store.route, binding=binding, session_id=session, transport=TransportKind.WEBRTC)
    gateway = connected(store, store.route).boundary
    scope = store.route.gateway()
    gateway.record_recording_notice(**scope, notice_ref="travel:notice-v1", notice_played_evidence_ref="played")
    return gateway.apply_recording_consent(
        **scope, decision=RecordingDecision.GRANTED, channel_proof=RecordingProofKind.DTMF,
        transcript_retention_allowed=True)


def with_recording(capture, consent, audio, *, purpose="CASE_REVIEW", retention="RETAINED", repeat=1):
    from services.conversations.inbound import _canonical_hash

    media = [dict(content_ref=consent.manifest_ref, content_hash=sha256(audio).hexdigest(),
                  purpose=purpose, retention=retention) for _ in range(repeat)]
    raw = dict(capture.raw_payload, media=media)
    return replace(capture, raw_payload=raw, raw_hash=_canonical_hash(raw), media_references=tuple(media))


def voice_ingress(scenario, *, recording=None, metadata=None):
    from tests.db.full_v1_application.test_thread_http import Provider
    from tests.db.full_v1_schema.test_thread import inbound, ref
    from services.conversations.inbound import _canonical_hash

    class VoiceReceipts(Receipts):
        def execute(self, sql, args=()):
            if "SELECT 1 FROM channel_session" in sql:
                return QueryResult((1,))
            if "FROM channel_conversation" in sql:
                return QueryResult([(CONVERSATION, ACCOUNT_A, "VOICE", "external-room")])
            if "FROM voice_turn t" in sql:
                assert args == (TENANT, CASE, SESSION, uid(21))
                assert "FOR SHARE OF t,v" in sql and "t.status IN ('FINAL','CONFIRMED')" in sql
                if scenario == "missing":
                    return QueryResult()
                transcript = {"no_transcript": None, "separate_ref": "offline-asr-fixture-1"}.get(scenario, uid(22))
                status = "DECLINED" if scenario == "declined" else "RECORDING"
                flags = dict(recording=True)
                if scenario == "unknown_policy":
                    flags["other"] = True
                return QueryResult((transcript, status, flags, "provider-session"))
            return super().execute(sql, args)

    class VoiceProvider(Provider):
        def normalize_event(self, source):
            capture = super().normalize_event(source)
            retention = "METADATA_ONLY" if scenario == "metadata" else "RETAINED"
            raw = dict(capture.raw_payload, retention=retention)
            capture = replace(capture, raw_payload=raw, raw_hash=_canonical_hash(raw), retention=retention,
                              message=replace(capture.message, text=BODY))
            return capture if metadata is None else metadata(capture)

    x = dict(store=TENANT, case=CASE)
    event = dict(inbound(x, SESSION, 1), event_type="TRANSCRIPT", visibility="restricted",
                 content_ref=ref(x, uid(22)), content_hash="f"*64 if scenario == "wrong_hash" else
                 sha256(BODY.encode()).hexdigest(), segment=dict(schema_version="1.0", tenant_id=TENANT,
                     turn=ref(x, uid(21)), sequence=1, start_ms=0, end_ms=1000, confidence=0.9, language="zh-TW"))
    conn, policy = VoiceReceipts(), Mock(return_value=END)
    provider = VoiceProvider(x, ACTOR, "VOICE", (SESSION, ACCOUNT_A, CONVERSATION), event)
    options = {"retain_until": policy} if scenario != "audio_only" else {}
    if recording is not None:
        options["recording_source"] = recording
    target = application(conn, provider, **options)
    data = dict(provider="voice", signature="verified", payload="opaque")

    def send_turn():
        return call(target, "POST", f"/v1/threads/{THREAD}/inbound", body=data)

    return send_turn, conn, policy, provider


@pytest.mark.parametrize("scenario", ["retained", "no_transcript", "metadata", "wrong_hash", "missing"])
def test_voice_requires_a_final_retained_turn_and_verified_text(scenario):
    send_turn, conn, policy, provider = voice_ingress(scenario)
    status, _, _ = send_turn()
    if scenario == "wrong_hash":
        assert status == 409 and not provider.acks and not conn.events
    else:
        assert status == 202 and provider.acks == ["CREATED"]
    assert policy.call_count == int(scenario in {"retained", "wrong_hash"})
    assert conn.calls.count("CONTENT") == int(scenario == "retained")


@pytest.mark.parametrize("scenario", [
    "both", "spoken", "audio_only", "no_transcript", "separate_ref", "missing", "metadata", "declined", "unknown_policy",
    "no_ref", "two_refs", "other_purpose", "no_retention", "unavailable", "expired", "naive",
    "bad_manifest", "bad_hash", "truncated", "other_event", "other_tenant", "other_session", "other_turn",
    "wrong_catalog", "wrong_notice", "bad_tier", "no_evidence", "no_notice", "no_consent", "no_proof", "revoked", "inactive",
])
def test_voice_recording_is_bound_to_the_verified_turn_and_independently_retained_once(scenario):
    consent = recording_consent(TENANT, "provider-session")
    audio = sample_audio()
    if scenario == "truncated":
        audio = audio[:-8]

    def metadata(capture):
        return with_recording(capture, consent, audio,
                              purpose="TRANSCRIBE" if scenario == "other_purpose" else "CASE_REVIEW",
                              retention="METADATA_ONLY" if scenario == "no_retention" else "RETAINED",
                              repeat={"two_refs": 2, "no_ref": 0}.get(scenario, 1))

    def resolve(tx, key, turn, manifest):
        from services.conversations.content_access import RetainedRecording
        assert tx is conn and tx.info.transaction_status == TransactionStatus.INTRANS
        assert (key.tenant_id, key.thread_id, key.session_id, key.case_id) == (TENANT, THREAD, SESSION, CASE)
        assert key.event_id == conn.events[0]["event_id"] and key.content_ref == uid(22)
        assert turn == uid(21) and manifest == consent.manifest_ref
        if scenario == "unavailable":
            return None
        changes = {
            "spoken": dict(channel_proof=RecordingProofKind.SPOKEN_ATTESTATION),
            "other_tenant": dict(tenant_id=uid(37)), "other_session": dict(voice_session_id=uid(38)),
            "wrong_catalog": dict(catalog_id="other"), "no_evidence": dict(notice_played_evidence_ref=" "),
            "no_notice": dict(notice_ref=None), "no_consent": dict(consent_id=""),
            "wrong_notice": dict(notice_ref="elsewhere:notice-v1"),
            "no_proof": dict(channel_proof=RecordingProofKind.POLICY_DISABLED),
            "revoked": dict(decision=RecordingDecision.REVOKED), "inactive": dict(recording_active=False),
            "bad_manifest": dict(manifest_ref="other"),
        }
        return RetainedRecording(
            key=replace(key, event_id=uid(36)) if scenario == "other_event" else key,
            turn_id=uid(23) if scenario == "other_turn" else turn,
            consent=replace(consent, **changes.get(scenario, {})),
            tier="REAL_MEDIA_CARRIER" if scenario == "bad_tier" else VerificationTier.CONTRACT_UNIT,
            retain_until={"naive": END.replace(tzinfo=None), "expired": INSTANT}.get(scenario, AUDIO_END),
            wav=audio + b"x" if scenario == "bad_hash" else audio)

    source = Mock(side_effect=resolve)
    send_turn, conn, policy, provider = voice_ingress(scenario, recording=source, metadata=metadata)
    for expected in ("CREATED", "DUPLICATE"):
        status, result, _ = send_turn()
        assert status == 202 and result["outcome"] == expected
    assert provider.acks == ["CREATED", "DUPLICATE"] and len(conn.events) == 1
    assert source.call_count == int(scenario not in {
        "missing", "metadata", "declined", "unknown_policy", "no_ref", "two_refs", "other_purpose", "no_retention"})
    assert conn.calls.count("AUDIO") == int(scenario in {"both", "spoken", "audio_only", "no_transcript", "separate_ref"})
    assert conn.calls.count("CONTENT") == policy.call_count == int(
        scenario not in {"metadata", "missing", "audio_only", "no_transcript", "separate_ref"})
    assert "RIFF" not in repr((conn.inbox, conn.events))
    assert all("wav" not in e and "audio" not in e for e in conn.events)


@pytest.mark.parametrize("mismatch", ["event", "turn", "manifest", "hash"])
def test_recording_with_separate_transcript_ref_still_requires_the_exact_segment(mismatch):
    from services.conversations.content_access import RetainedRecording
    consent = recording_consent(TENANT, "provider-session")
    audio = sample_audio()

    def resolve(tx, key, turn, manifest):
        assert manifest == consent.manifest_ref and turn == uid(21)
        return RetainedRecording(
            key=replace(key, event_id=uid(36)) if mismatch == "event" else key,
            turn_id=uid(23) if mismatch == "turn" else turn,
            consent=replace(consent, manifest_ref="other") if mismatch == "manifest" else consent,
            tier=VerificationTier.CONTRACT_UNIT, retain_until=AUDIO_END,
            wav=audio + b"x" if mismatch == "hash" else audio)

    source = Mock(side_effect=resolve)
    send_turn, conn, policy, provider = voice_ingress(
        "separate_ref", recording=source, metadata=lambda capture: with_recording(capture, consent, audio))
    for outcome in ("CREATED", "DUPLICATE"):
        status, receipt, _ = send_turn()
        assert status == 202 and receipt["outcome"] == outcome
    assert source.call_count == 1 and not policy.called
    assert "AUDIO" not in conn.calls and "CONTENT" not in conn.calls
    assert provider.acks == ["CREATED", "DUPLICATE"] and len(conn.events) == 1


def test_recording_commit_failure_rolls_back_without_ack_and_rechecks_current_recording():
    from services.conversations.content_access import RetainedRecording
    consent = recording_consent(TENANT, "provider-session")
    audio = sample_audio()
    enabled = True

    def archive(tx, key, turn, manifest):
        if not enabled:
            return None
        recording = RetainedRecording(key=key, turn_id=turn, consent=consent, retain_until=AUDIO_END,
                                      tier=VerificationTier.CONTRACT_UNIT, wav=audio)
        assert recording.valid_for(key, turn, "provider-session", manifest, "MOCK")
        assert not recording.valid_for(key, turn, "provider-session", manifest, "PRODUCTION")
        assert "RIFF" not in repr(recording)
        return recording

    source = Mock(side_effect=archive)
    send_turn, conn, policy, provider = voice_ingress(
        "both", recording=source, metadata=lambda capture: with_recording(capture, consent, audio))
    conn.broken = True
    assert send_turn()[0] == 503
    assert not conn.inbox and not conn.events and not provider.acks
    assert conn.calls[-1] == "ROLLBACK" and conn.calls.count("AUDIO") == 1
    conn.broken = enabled = False
    assert send_turn()[0] == 202
    assert source.call_count == 2 and conn.calls.count("AUDIO") == 1
    assert provider.acks == ["CREATED"] and len(conn.events) == 1
    assert conn.calls.count("CONTENT") == policy.call_count == 1


def test_retain_content_accepts_ai_response_and_guards_missing_event_type(monkeypatch):
    from services.conversations import content_access as ca

    event_id, ref_id = uid(41), uid(42)
    ai_text = "AI 已為您確認目前價格"
    stored = []
    policy = Mock(return_value=END)

    class DummyConn:
        def execute(self, sql, args=()):
            assert sql == "SELECT clock_timestamp()"
            return QueryResult((INSTANT,))

    monkeypatch.setattr(ca, "resolve_content_key", lambda *a, **kw: ca.ContentKey(
        tenant_id=TENANT, thread_id=THREAD, case_id=CASE, session_id=SESSION,
        event_id=event_id, content_ref=ref_id, content_hash=sha256(ai_text.encode()).hexdigest(),
    ))
    monkeypatch.setattr(ca, "store_content", lambda conn, key, **kw: stored.append((key, kw)) or True)
    # 簡化夾具或缺 event_type / 非 dict 不應拋出 KeyError。
    ca.retain_content(DummyConn(), policy=policy, tenant_id=TENANT, thread_id=THREAD,
                      event={"event_id": "answer"}, text=ai_text)
    ca.retain_content(DummyConn(), policy=policy, tenant_id=TENANT, thread_id=THREAD,
                      event="not-a-dict", text=ai_text)
    assert not policy.called and not stored
    event = {
        "event_id": event_id, "event_type": "AI_RESPONSE", "retention": "RETAINED",
        "case": {"id": CASE}, "session": {"id": SESSION}, "content_ref": {"id": ref_id},
        "content_hash": sha256(ai_text.encode()).hexdigest(),
    }
    ca.retain_content(DummyConn(), policy=policy, tenant_id=TENANT, thread_id=THREAD, event=event, text=ai_text)
    assert policy.call_count == 1 and policy.call_args.args[2] == "AI_RESPONSE"
    assert len(stored) == 1 and stored[0][1]["content"] == ai_text


@pytest.mark.parametrize("mode", ["text_reply_result", "dict_only", "no_policy"])
def test_run_turn_knowledge_path_retains_ai_response_in_same_transaction(monkeypatch, mode):
    from services.application import threads
    from services.application.thread_channels import KnowledgeRoute
    from services.conversations import agent, knowledge
    from services.conversations.text import TextReplyResult

    ai_id, ref_id = uid(50), uid(51)
    ai_text = "入住時間為下午三點"
    event = {
        "event_id": ai_id, "event_type": "AI_RESPONSE", "retention": "RETAINED",
        "case": {"id": CASE}, "session": {"id": SESSION}, "content_ref": {"id": ref_id},
        "content_hash": sha256(ai_text.encode()).hexdigest(),
    }
    tx_conn = object()
    ctx = type("Ctx", (), {"tenant": TENANT, "actor": ACTOR, "conn": tx_conn})()
    binding = {"tenant_id": TENANT, "environment": "MOCK", "thread": {"id": THREAD},
               "session": {"id": SESSION}, "case": {"id": CASE}, "owner_epoch": 1,
               "identity_grant": {"id": uid(52)}}
    retained = []
    monkeypatch.setattr(threads.full_v1, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(threads.repository, "scope", lambda conn: (TENANT, "MOCK"))
    monkeypatch.setattr(agent, "run_turn", lambda **kw: {
        "tool": "knowledge.search", "result": {"status": "FOUND"}, "binding": binding,
    })
    monkeypatch.setattr(knowledge, "append_response", lambda *a, **kw: "CREATED")
    monkeypatch.setattr(threads, "retain_content", lambda conn, **kw: retained.append((conn, kw)))
    response_obj = TextReplyResult(thread={}, event=event, rendered_text=ai_text) if mode != "dict_only" else event
    route = {
        "read": lambda conn: agent.View(binding, [], [], []),
        "model": lambda _: {"tool": "knowledge.search"},
        "holder": "test",
        "knowledge": KnowledgeRoute(
            type("Src", (), {"retrieve": lambda *a, **kw: None, "selected": None,
                             "session": type("Sess", (), {"command": lambda *_: nullcontext(ctx)})()})(),
            "description", lambda *a, **kw: None, lambda _ctx, _turn: response_obj,
        ),
    }
    policy = None if mode == "no_policy" else (lambda *_: END)
    runtime = ThreadRuntime(lambda: nullcontext(tx_conn), lambda *_: True, "MOCK",
                            turns=lambda *_: route, retain_until=policy)
    login = AuthenticatedContext(TENANT, dict(actor_kind="EMPLOYEE", actor_id=ACTOR), "MERCHANT_USER",
                                 frozenset({"workbench:read", "workbench:write"}))
    target = Application(sessions=StaticSessionResolver({"merchant": login}), workbench=None, threads=runtime)
    status, body, _ = call(target, "POST", f"/v1/threads/{THREAD}/turn", body={"session_id": SESSION})
    assert status == 200 and body == {"status": "FOUND", "event_id": ai_id}
    assert len(retained) == 1
    conn_seen, kw = retained[0]
    assert conn_seen is tx_conn and kw["policy"] is policy
    assert kw["text"] == (None if mode == "dict_only" else ai_text)
    assert kw["event"]["event_id"] == ai_id


@pytest.mark.parametrize("hash_mismatch", [False, True])
def test_run_turn_delivery_path_retains_ai_response_and_strips_rendered_text(monkeypatch, hash_mismatch):
    from services.application import threads
    from services.conversations import agent, delivery as delivery_mod, content_access as ca

    ai_id, ref_id, attempt_id, corr_id = uid(60), uid(61), uid(62), uid(63)
    ai_text = "目前總價為 1800 元"
    event = {
        "event_id": ai_id, "event_type": "AI_RESPONSE", "retention": "RETAINED",
        "case": {"id": CASE}, "session": {"id": SESSION}, "content_ref": {"id": ref_id},
        "content_hash": "0" * 64 if hash_mismatch else sha256(ai_text.encode()).hexdigest(),
    }
    binding = {"tenant_id": TENANT, "environment": "MOCK", "thread": {"id": THREAD},
               "session": {"id": SESSION}, "case": {"id": CASE}, "owner_epoch": 1,
               "identity_grant": {"id": uid(64)}}

    class DeliveryConn:
        def execute(self, sql, args=()):
            if "SELECT envelope FROM conversation_event" in sql:
                return QueryResult((json.dumps(event, ensure_ascii=False),))
            if sql == "SELECT clock_timestamp()":
                return QueryResult((INSTANT,))
            raise AssertionError(sql)

    tx_conn = DeliveryConn()
    submitted = []
    stored = []
    monkeypatch.setattr(threads.full_v1, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(threads.repository, "scope", lambda conn: (TENANT, "MOCK"))
    monkeypatch.setattr(agent, "_snapshot", lambda conn, read: (
        type("View", (), {"binding": binding, "receipts": []})(), None, None,
    ))
    monkeypatch.setattr(agent, "run_turn", lambda **kw: {"tool": "quote.lookup", "binding": binding})
    monkeypatch.setattr(ca, "resolve_content_key", lambda *a, **kw: ca.ContentKey(
        tenant_id=TENANT, thread_id=THREAD, case_id=CASE, session_id=SESSION,
        event_id=ai_id, content_ref=ref_id, content_hash=event["content_hash"],
    ))

    def fake_store(conn, key, *, content, retain_until, attachments=()):
        if sha256(content.encode()).hexdigest() != key.content_hash:
            raise ValueError("content hash mismatch")
        stored.append((key, content, retain_until))
        return True

    monkeypatch.setattr(ca, "store_content", fake_store)

    def fake_submit(conn, *, binding, **kwargs):
        assert "rendered_text" not in kwargs
        submitted.append(kwargs)
        return delivery_mod.DeliveryReceipt("DELIVERED", "msg-1", "v1", NOW, NOW)

    monkeypatch.setattr(delivery_mod, "submit_customer_reply", fake_submit)

    def delivery_fn(conn, result):
        return {
            "reply_event_id": ai_id, "attempt_id": attempt_id, "retry_key": ai_id,
            "correlation_id": corr_id, "payload": {"amount": "1800"}, "occurred_at": NOW,
            "submit": lambda: None, "rendered_text": ai_text,
        }

    route = {"read": lambda conn: None, "model": lambda _: None, "holder": "test", "delivery": delivery_fn}
    runtime = ThreadRuntime(lambda: nullcontext(tx_conn), lambda *_: True, "MOCK",
                            turns=lambda *_: route, retain_until=lambda *_: END)
    login = AuthenticatedContext(TENANT, dict(actor_kind="EMPLOYEE", actor_id=ACTOR), "MERCHANT_USER",
                                 frozenset({"workbench:read", "workbench:write"}))
    target = Application(sessions=StaticSessionResolver({"merchant": login}), workbench=None, threads=runtime)
    status, body, _ = call(target, "POST", f"/v1/threads/{THREAD}/turn", body={"session_id": SESSION})
    if hash_mismatch:
        assert status == 409 and body["code"] == "THREAD_CONFLICT"
        assert not submitted and not stored
    else:
        assert status == 200 and body == {"status": "DELIVERED", "event_id": ai_id}
        assert len(stored) == 1 and stored[0][1] == ai_text
        assert len(submitted) == 1 and submitted[0]["reply_event_id"] == ai_id
