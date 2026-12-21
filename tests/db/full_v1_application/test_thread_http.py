"""正式 schema、app_role、WSGI 與新連線。只模擬登入、provider 與證據來源。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

from db.repository import db, full_v1, voice_repository
from db.repository.full_v1 import thread_scope
from services.application.http import Application, AuthenticatedContext, StaticSessionResolver
from services.application.threads import ThreadRuntime
from services.conversations.identity_resolution import Message, Subject
from services.conversations.inbound import _canonical_hash
from services.conversations.ingress import ChannelAccount, NormalizedInbound
from tests.db.full_v1_schema.test_thread import END, inbound, ref, room, stores, uid
from tests.full_v1.application.test_http_entrypoint import call


class Provider:
    def __init__(self, x, actor, channel, session, event):
        self.account = ChannelAccount(x["store"], session[1], "MOCK", event["producer"], actor)
        self.channel, self.session, self.record = channel, session, event
        self.acks = []

    def verify_signature(self, raw):
        if raw[1] != "verified":
            raise PermissionError
        return raw[0].decode()

    def normalize_event(self, source):
        tenant = self.account.tenant_id
        record = self.record
        msg = Message(Subject(tenant, self.channel, "guest"), record["source_event_id"],
                      self.session[2], "", "", record["case"]["id"])
        capture = dict(source=source, retention="RETAINED", receipt=dict(
            tenant_id=tenant, channel=self.channel, subject_id="guest", source_event_id=msg.source_event_id,
            conversation_id=msg.conversation_id, case_id=msg.case_id))
        return NormalizedInbound(msg, capture, _canonical_hash(capture), record["occurred_at"],
                                 record["received_at"], retention="RETAINED")

    def resolve_channel_account(self, normalized):
        return self.account

    def event(self, conn, normalized):
        return self.record

    def identity_ids(self, subject):
        return None

    def acknowledge_provider(self, receipt):
        self.acks.append(receipt.outcome)


def login(x, actor):
    return AuthenticatedContext(x["store"], dict(actor_kind="EMPLOYEE", actor_id=actor), "MERCHANT_USER",
                                frozenset({"workbench:read", "workbench:write", "threads:transcript"}))


def test_line_voice_http_replay_takeover(conn, stores, app_database_url):
    actor, x, other = stores
    thread, turn, attempt = uid(), uid(), ref(x, uid())
    path = f"/v1/threads/{thread}/"
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        line = room(conn, x, "LINE", thread, [x["case"]])
        voice = room(conn, x, "VOICE", thread, [x["case"]])
        voice_repository.append_turn(conn, tenant_id=x["store"], turn_id=turn, session_id=voice[0],
                                     demand_revision=1, status="FINAL", transcript_ref="fixture")
        lease = dict(schema_version="1.1", tenant_id=x["store"], thread=ref(x, thread), owner=ref(x, uid()),
                     owner_epoch=1, state="AI_ACTIVE", expires_at=END, handoff_attempt=None,
                     accepted_evidence=None, connected_evidence=None)
        thread_scope.append_lease(conn, lease, expected_epoch=0)
        from services.conversations.ownership import LeaseEvent, apply_thread_event
        apply_thread_event(conn, LeaseEvent(event_id=uid(), thread=lease["thread"], kind="REQUEST",
                                            expected_epoch=1, attempt=attempt))
    transcript = dict(inbound(x, voice[0], 1), event_type="TRANSCRIPT", visibility="restricted",
                      segment=dict(schema_version="1.0", tenant_id=x["store"], turn=ref(x, turn),
                                   sequence=1, start_ms=0, end_ms=40, confidence=0.9, language="zh-TW"))
    providers = dict(line=Provider(x, actor, "TEXT", line, inbound(x, line[0], 1)),
                     voice=Provider(x, actor, "VOICE", voice, transcript))
    sessions = StaticSessionResolver({"merchant": login(x, actor), "south": login(other, actor)})
    accepted, connected, claim_id = ref(x, uid()), ref(x, uid()), uid()
    proof = dict(thread=lease["thread"], attempt=attempt, actor=ref(x, actor), expected_epoch=2,
                 accepted=accepted, connected=connected, outcome="CLAIMED")
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
        channels=lambda conn, ctx, tid, provider: providers.get(provider),
        claims=lambda *_: ("INBOX", accepted, connected, lambda source, key: proof if key == claim_id else None))

    def request(action, body=None, **kwargs):
        app = Application(sessions=sessions, workbench=None, threads=runtime)
        return call(app, "GET" if body is None else "POST", path + action, body=body, **kwargs)[:2]

    data = dict(provider="line", signature="verified", payload="quote")
    assert request("inbound", dict(data, signature="bad"))[0] == 403
    assert request("inbound", dict(data, provider="unknown"))[0] == 422
    assert request("inbound", data, token="south")[0] == 403
    assert request("inbound", data)[1]["outcome"] == "CREATED"
    assert request("inbound", dict(data, provider="voice"))[1]["outcome"] == "CREATED"
    assert request("inbound", dict(data, provider="voice"))[1]["outcome"] == "DUPLICATE"
    assert request("inbound", dict(data, provider="voice", payload="changed"))[0] == 409
    assert providers["voice"].acks == ["CREATED", "DUPLICATE"]
    providers["line"].record = inbound(x, line[0], 1)
    gate = Barrier(2)

    def send(_):
        gate.wait(timeout=10)
        return request("inbound", dict(data, payload="continue"))[1]["outcome"]

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(send, range(2))) == ["CREATED", "DUPLICATE"]
    status, timeline = request("timeline")
    assert status == 200 and timeline["header"]["revision"] == 3
    assert [e["sequence"] for e in timeline["events"]] == [1, 3]
    assert request("timeline", token="south")[0] == 403
    assert request("audio")[1]["sessions"][0]["audio"]["status"] != "PLAYABLE"
    assert request("receipts") == (200, {"receipts": []})
    assert request("citations") == (200, {"citations": []})
    assert request("claim", {"expected_epoch": 2}, headers={"HTTP_IDEMPOTENCY_KEY": uid()})[0] == 403
    assert request("claim", {"expected_epoch": 2}, headers={"HTTP_IDEMPOTENCY_KEY": claim_id}) == (
        200, {"state": "HUMAN_ACTIVE", "owner_epoch": 3})
    assert request("release", {"expected_epoch": 2}, headers={"HTTP_IDEMPOTENCY_KEY": uid()})[0] == 409
    assert request("release", {"expected_epoch": 3}, headers={"HTTP_IDEMPOTENCY_KEY": uid()}) == (
        200, {"state": "AI_RESUME_PENDING", "owner_epoch": 4})
    sessions.revoke("merchant")
    assert request("timeline")[0] == 401
