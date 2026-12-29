"""正式 schema、app_role、WSGI 與新連線。只模擬登入、provider 與證據來源。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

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


def test_line_voice_http_replay_takeover(conn, stores, app_database_url, admin_database_url):
    actor, x, other = stores
    thread, turn, attempt = uid(), uid(), ref(x, uid())
    path = f"/v1/threads/{thread}/"
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        line = room(conn, x, "LINE", thread, [x["case"]])
        voice = room(conn, x, "VOICE", thread, [x["case"]])
        voice_repository.append_turn(conn, tenant_id=x["store"], turn_id=turn, session_id=voice[0],
                                     demand_revision=1, status="FINAL", transcript_ref="fixture")
        ai_owner = conn.execute("SELECT current_owner FROM case_record WHERE tenant_id=%s AND id=%s",
                                (x["store"], x["case"])).fetchone()[0]
        lease = dict(schema_version="1.1", tenant_id=x["store"], thread=ref(x, thread),
                     owner=ref(x, ai_owner["actor_id"]),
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
    # 同一案兩個不同渠道並發，兩種提交順序都合法，但不能共用渠道序號或覆蓋彼此。
    start = Barrier(2)

    def receive(channel):
        start.wait(timeout=10)
        return request("inbound", dict(data, provider=channel))

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(receive, ("line", "voice")))
    assert [(status, result["outcome"]) for status, result in results] == [(202, "CREATED")] * 2
    assert len({result["inbox_event_id"] for _, result in results}) == 2
    assert providers["line"].acks == providers["voice"].acks == ["CREATED"]
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        from services.conversations.text import load_text_thread_state
        events = load_text_thread_state(conn, thread_id=thread)["events"]
        assert [e["sequence"] for e in events] == [1, 2]
        assert {(e["session"]["id"], e["channel_sequence"]) for e in events} == {(line[0], 1), (voice[0], 1)}
        assert all(e["case"] == ref(x, x["case"]) for e in events)
        line_sequence = next(e["sequence"] for e in events if e["session"]["id"] == line[0])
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
    assert [e["sequence"] for e in timeline["events"]] == [line_sequence, 3]
    assert request("timeline", token="south")[0] == 403
    assert request("audio")[1]["sessions"][0]["audio"]["access_status"] != "PLAYABLE"
    assert request("receipts") == (200, {"receipts": []})
    assert request("citations") == (200, {"citations": []})
    foreign_claim_id = uid()
    assert request("claim", {"expected_epoch": 2}, headers={"HTTP_IDEMPOTENCY_KEY": foreign_claim_id})[0] == 403
    assert request("claim", {"expected_epoch": 2}, headers={"HTTP_IDEMPOTENCY_KEY": claim_id}) == (
        200, {"state": "HUMAN_ACTIVE", "owner_epoch": 3})
    from services.workbench.repository import PostgresWorkbenchRepository
    from services.workbench.service import WorkbenchService
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    app = Application(sessions=sessions, threads=runtime, workbench=WorkbenchService(repo),
                      source_reader=lambda *_: {"price": 1800}, ai_owner=ai_owner)
    work = f"/v1/workbench/works/{x['work']}/"
    assert call(app, "POST", work + "take-over", body={"case_id": x["case"], "reason": "inbox"})[0] == 200
    from db.repository import conversation_repository
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        note = dict(inbound(x, line[0], 4), event_type="HUMAN_RESPONSE", channel_sequence=3,
                    actor=dict(actor_kind="EMPLOYEE", actor_id=actor, on_behalf_of_case_owner_revision=1),
                    owner_epoch=3, owner_revision=1, visibility="internal", causation_id=timeline["events"][-1]["event_id"])
        del note["source_event_id"], note["producer"]
        assert conversation_repository.append_event(conn, thread_id=thread, account_id=line[1],
                                                    expected_revision=3, event=note) == "CREATED"
    assert all(e["event_id"] != note["event_id"] for e in request("timeline")[1]["events"])
    staff = replace(login(x, actor), capabilities=login(x, actor).capabilities | {"threads:internal"})
    privileged = Application(sessions=StaticSessionResolver({"merchant": staff}), workbench=None, threads=runtime)
    assert call(privileged, "GET", path + "timeline")[1]["events"][-1]["event_id"] == note["event_id"]
    stale_release_id = uid()
    assert request("release", {"expected_epoch": 2}, headers={"HTTP_IDEMPOTENCY_KEY": stale_release_id})[0] == 409
    release_id = uid()
    assert request("release", {"expected_epoch": 3}, headers={"HTTP_IDEMPOTENCY_KEY": release_id}) == (
        200, {"state": "AI_RESUME_PENDING", "owner_epoch": 4})
    status, result, _ = call(app, "POST", work + "return-to-ai", body={"case_id": x["case"], "ai_proposal": {}})
    assert status == 200 and result["owner_epoch"] == 5
    assert request("timeline")[1]["header"]["ownership"]["state"] == "AI_ACTIVE"

    # 以正式 HTTP 流程留存的原始冪等鍵，核對本人 CLAIM 2→3、RETURN 3→4 及
    # 恢復至 5 後的歷史收據；錯鍵、過期 epoch 及遭 HTTP 拒絕的操作不得取得
    # 有效收據，查核前後持久化的 outbox／lease 筆數不變。
    from services.conversations.lease_operation_evidence import read_lease_operation_evidence

    def lease_counts():
        outbox = conn.execute(
            "SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s",
            (x["store"], thread)).fetchone()[0]
        leases = conn.execute(
            "SELECT count(*) FROM reply_lease WHERE tenant_id=%s AND thread_id=%s",
            (x["store"], thread)).fetchone()[0]
        return outbox, leases

    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        before = lease_counts()
        claim_evidence = read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=claim_id, kind="CLAIM", attempt=attempt, expected_epoch=2)
        assert claim_evidence.verified and claim_evidence.actor == ref(x, actor)
        assert claim_evidence.kind == "CLAIM" and claim_evidence.attempt == attempt
        assert claim_evidence.expected_epoch == 2 and claim_evidence.resulting_epoch == 3
        assert claim_evidence.state == "HUMAN_ACTIVE"
        # 重讀同一本人真實鍵得到完全相同結果，查核本身不持久化任何東西。
        assert claim_evidence == read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=claim_id, kind="CLAIM", attempt=attempt, expected_epoch=2)

        return_evidence = read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=release_id, kind="RETURN", attempt=attempt, expected_epoch=3)
        assert return_evidence.verified and return_evidence.actor == ref(x, actor)
        assert return_evidence.kind == "RETURN" and return_evidence.attempt == attempt
        assert return_evidence.expected_epoch == 3 and return_evidence.resulting_epoch == 4
        assert return_evidence.state == "AI_RESUME_PENDING"
        # 交還並恢復 AI 至 epoch 5 後，本人原始 CLAIM／RETURN 證據逐欄（含 kind、
        # 原 attempt、2／3 與本人）仍與恢復前完全相同，結果 epoch 與狀態不變。
        assert read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=claim_id, kind="CLAIM", attempt=attempt, expected_epoch=2) == claim_evidence
        assert read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=release_id, kind="RETURN", attempt=attempt, expected_epoch=3) == return_evidence

        assert read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=foreign_claim_id, kind="CLAIM", attempt=attempt, expected_epoch=2).verified is False
        assert read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=stale_release_id, kind="RETURN", attempt=attempt, expected_epoch=3).verified is False
        # 409 當時遭 HTTP 拒絕的原始組合（stale_release_id + RETURN + attempt +
        # expected_epoch=2，即該次 release 請求實際送出的鍵）本身也不得取得有效收據。
        assert read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=stale_release_id, kind="RETURN", attempt=attempt, expected_epoch=2).verified is False
        for stale_epoch in (1, 3, 4):
            assert read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
                event_id=claim_id, kind="CLAIM", attempt=attempt, expected_epoch=stale_epoch).verified is False
        for stale_epoch in (1, 2, 4):
            assert read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
                event_id=release_id, kind="RETURN", attempt=attempt, expected_epoch=stale_epoch).verified is False
        assert lease_counts() == before

    # 非本人：即使知道 claim_id／release_id 這兩把本人原始操作鍵，另一個不同
    # 但已授權的 actor 開自己的 session 查核，仍不得取得有效收據——查核的
    # actor 一律取自呼叫端自己的 session，不接受代查他人操作。
    import psycopg
    foreign_actor = uid()
    with conn.transaction():
        login_role = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("INSERT INTO store_membership (tenant_id, actor_id, login_role) VALUES (%s,%s,%s)",
                      (x["store"], foreign_actor, login_role))
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=foreign_actor):
        before = lease_counts()
        assert read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=claim_id, kind="CLAIM", attempt=attempt, expected_epoch=2).verified is False
        assert read_lease_operation_evidence(conn, tenant_id=x["store"], thread_id=thread,
            event_id=release_id, kind="RETURN", attempt=attempt, expected_epoch=3).verified is False
        assert lease_counts() == before

    sessions.revoke("merchant")
    assert request("timeline")[0] == 401


@pytest.mark.parametrize("interruption", ["timeout", "disconnect"])
def test_voice_reschedule_timeout_then_line_worker(conn, stores, app_database_url, interruption, monkeypatch):
    """已核准改期，電話執行逾時後由 LINE 查原操作，重建 worker 不重派。"""
    from db.repository.full_v1.thread_scope import issue_grant
    from services.aftercare.service import operation_key
    from services.aftercare.thread_tools import RemedyRuntime
    from services.conversations.agent import View
    from services.conversations.context import read_tool_receipts
    from tests.db.full_v1_aftercare.test_thread_tools_pg import prepare
    from tests.db.full_v1_schema.test_thread import grant

    actor, x, _ = stores
    source, selected, owner, _ = prepare(conn, stores, "RESCHEDULE")
    line = selected.binding
    thread = line["thread"]["id"]
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        sid, _, conversation = room(conn, x, "VOICE", thread, [x["case"]])
        link = grant(conn, x, sid, conversation, source.subject["actor_id"])
        link.update(purpose="RESCHEDULE", identity_grant=ref(x, uid()),
                    challenge=dict(link["challenge"], challenge=ref(x, uid())))
        issue_grant(conn, link, session_id=sid)
        voice = dict(line, session=ref(x, sid), conversation=ref(x, conversation),
                     identity_grant=link["identity_grant"], channel_identity=link["identity"]["channel_identity"])
    chosen = replace(selected, binding=voice)
    plan = source.approved["plan"]
    key = operation_key(plan["order"], "RESCHEDULE", plan["source"])
    tool = "aftercare.reschedule.propose"
    proposal = dict(schema_version="1.1", tenant_id=tenant, binding=voice, proposal=ref(x, chosen.preview),
                    proposal_revision=1, request_hash=chosen.digest, expires_at=plan["source"]["expires_at"],
                    output=dict(tool=tool))
    origin = dict(schema_version="1.0", tenant_id=tenant, source=ref(x, x["source"]), account=ref(x, x["account"]),
                  scope=ref(x, tenant), external_ref="mock", observed_at="2026-01-01T00:00:00Z",
                  source_revision="1", usage="ACTIVE", purpose="RESCHEDULE")
    operation = dict(schema_version="1.0", tenant_id=tenant, actor=owner["owner"], ownership=owner,
                     task=ref(x, uid()), resource=voice["resource"], target_revision=plan["order"]["revision"],
                     demand_revision=1, operation="aftercare.reschedule", business_key=key, request_hash=chosen.digest,
                     policy_version="v1", source=origin)
    source.replies = ["TIMEOUT", "SUCCEEDED"]
    path = f"/v1/threads/{thread}/turn"

    def build(connection):
        source.conn = connection

        def options(_, ctx, tid, session):
            def read(c):
                from services.conversations.text import load_text_thread_state
                revision = load_text_thread_state(c, thread_id=tid)["revision"]
                binding = dict(voice if session == sid else line, thread_revision=revision)
                rows = read_tool_receipts(c, binding)
                return View(binding, [], [] if rows else [proposal], rows, operation if not rows else None)

            return dict(read=read, model=lambda _: dict(tool=tool if session == sid else "receipt.lookup"),
                        holder="worker", aftercare=RemedyRuntime(connection, actor, source, source,
                                                               lambda *_: (chosen, owner, True)))

        runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK", turns=options)
        return Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)

    if interruption == "disconnect":
        from datetime import timedelta
        from services.aftercare import service
        source.replies = ["SUCCEEDED", "SUCCEEDED"]
        submit = source.submit

        def disconnect(command):
            submit(command)
            raise RuntimeError("channel disconnected after acceptance")

        source.submit = disconnect
        with pytest.raises(RuntimeError, match="channel disconnected"):
            call(build(conn), "POST", path, body=dict(session_id=sid))
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            receipt, = read_tool_receipts(conn, dict(voice, thread_revision=2))
            assert receipt.result["status"] == "ACCEPTED"
        clock = service.clock
        monkeypatch.setattr(service, "clock", lambda c: clock(c) + timedelta(minutes=3))
    else:
        status, initial, _ = call(build(conn), "POST", path, body=dict(session_id=sid))
        assert status == 200 and initial["status"] == "UNKNOWN"
    with db.connect(app_database_url) as fresh:
        app = build(fresh)
        final = app.run_worker("Bearer merchant", "turn", thread_id=thread, session_id=line["session"]["id"])
        assert final["status"] == "SUCCEEDED"
        assert call(app, "POST", path, body=dict(session_id=line["session"]["id"]))[:2] == (200, final)
        with full_v1.store_transaction(fresh, tenant_id=tenant, actor_id=actor):
            assert fresh.execute("SELECT id::text,state FROM remedy_action WHERE tenant_id=%s AND business_key=%s",
                                 (tenant, key)).fetchall() == [(operation["task"]["id"], "SUCCEEDED")]
    assert source.calls == [("submit", key), ("lookup", key)]


def test_signed_line_voice_line_quote_and_delivery(conn, stores, app_database_url, admin_database_url):
    import json
    from unittest.mock import Mock

    from connectors.messaging import (SignedTextWebhookVerifier, TextChannelAdapter, WebhookAccountConfig,
                                      default_text_capabilities)
    from db.repository import conversation_repository
    from services.application.thread_channels import SignedTextRoute
    from services.conversations.agent import View
    from services.conversations.context import read_agent_events
    from services.conversations.delivery import DeliveryReceipt
    from services.conversations.text import TextThreadBinding
    from services.execution.travel_tools import QuoteRequest
    from tests.db.full_v1_conversations.test_text_channels_pg import SYNTHETIC_SECRET, _signed_headers
    from tests.db.full_v1_execution.test_thread_lease import start
    from tests.db.full_v1_schema.test_thread import START, VERIFIED, grant
    from tests.full_v1.booking import test_quote_availability as prices

    actor, x, _ = stores
    tenant, subject = x["store"], uid()
    bindings = {}
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        lease, _ = start(conn, x)
        thread = lease["thread"]["id"]
        for channel in ("VOICE", "LINE"):
            sid, account, conversation = room(conn, x, channel, thread, [x["case"]])
            link = grant(conn, x, sid, conversation, subject)
            bindings[channel] = dict(schema_version="1.1", tenant_id=tenant, environment="MOCK",
                thread=lease["thread"], thread_revision=1, session=ref(x, sid), conversation=ref(x, conversation),
                subject=ref(x, subject), case=link["case"], channel_identity=link["identity"]["channel_identity"],
                link_revision=1, identity_grant=link["identity_grant"], owner=lease["owner"], owner_epoch=1,
                owner_revision=0, work=ref(x, x["work"]), work_revision=1, case_revision=1,
                resource=link["resource"], purpose="BOOK", demand_revision=1)
    # submit_customer_reply 使用實際租約 owner 開啟獨立交易，須為該據點的已授權服務帳號。
    import psycopg
    with conn.transaction():
        login_role = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("INSERT INTO store_membership (tenant_id, actor_id, login_role) VALUES (%s,%s,%s)",
                      (tenant, lease["owner"]["id"], login_role))
    adapter = TextChannelAdapter(tenant_id=tenant, account_id=account, environment="MOCK", channel_type="LINE",
        producer="line-fixture", capabilities=default_text_capabilities("LINE"), external_inbox_ref="inbox-line")
    binding = TextThreadBinding(tenant, "MOCK", thread, conversation, sid, actor, uid(), x["case"],
                                identity_grant_id=link["identity_grant"]["id"])
    verifier = SignedTextWebhookVerifier({"line": WebhookAccountConfig("line", adapter, SYNTHETIC_SECRET)},
        resolve_binding=lambda *_: binding, clock=lambda: VERIFIED)
    acks, seen, sent = [], [], []
    route = SignedTextRoute(ChannelAccount(tenant, account, "MOCK", adapter.producer, actor),
                            "LINE", verifier, lambda _: None, acks.append)
    payload = json.dumps(dict(source_event_id="line-1", external_conversation_ref=conversation,
        provider_session_ref=sid, external_actor_ref="guest", external_inbox_ref="inbox-line",
        occurred_at=START, text="兩人活動報價", content_ref_id=uid()))
    data = dict(provider="line", payload=payload, signature=_signed_headers("LINE", payload.encode())["X-Line-Signature"])
    product = prices.Product("experience", prices.PRICE, prices.STOCK, "TWD", "iso4217-minor-unit-2", {"shared": []})
    key = product.inventory.external_ref
    catalog = prices.QuoteCatalog()
    catalog.products[tenant, key] = product
    supplier = prices.SupplierMock(prices.MockAccount(tenant, prices.PRICE.account_id, START),
                                   {"rate": prices.Offer(300, "TWD", "v2", END)})
    stock = prices.ExperienceReservationMock({key: 3}, account=prices.account(tenant))
    supplier.quote = Mock(wraps=supplier.quote)
    stock.query_availability = Mock(wraps=stock.query_availability)
    quote = QuoteRequest(key, 2, END, END, catalog, supplier, stock)
    reply, attempt, correlation = uid(), uid(), uid()

    def deliver(c, result):
        assert result["result"]["total_amount_minor_units"] == "600"
        answer = dict(inbound(x, sid, 2), event_type="AI_RESPONSE", event_id=reply, owner_epoch=1,
                      identity_grant=link["identity_grant"], actor=dict(actor_kind="AI_AGENT", actor_id=lease["owner"]["id"]),
                      correlation_id=correlation)
        del answer["source_event_id"], answer["producer"]
        assert conversation_repository.append_event(c, thread_id=thread, account_id=account,
                                                    expected_revision=1, event=answer) == "CREATED"

        def submit():
            sent.append(reply)
            return DeliveryReceipt("DELIVERED", "line-message", "v1", VERIFIED, VERIFIED)

        return dict(reply_event_id=reply, attempt_id=attempt, retry_key=reply, correlation_id=correlation,
                    payload={"amount": "600"}, occurred_at=VERIFIED, submit=submit)

    def options(_, ctx, tid, session):
        b = next(v for v in bindings.values() if v["session"]["id"] == session)

        def model(snapshot):
            seen.append(snapshot["latest_events"])
            return dict(tool="quote.lookup")

        return dict(read=lambda c: View(b, read_agent_events(c, b), [], []), model=model, holder="worker",
                    quote_request=lambda _: quote, delivery=deliver if session == sid else None)

    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
                            channels=lambda *_: route, turns=options)
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/"
    assert call(app, "POST", path + "inbound", body=dict(data, payload=payload + " "))[0] == 403
    assert call(app, "POST", path + "inbound", body=data)[0] == 202
    assert len(acks) == 1
    voice = bindings["VOICE"]["session"]["id"]
    status, result, _ = call(app, "POST", path + "turn", body=dict(session_id=voice))
    assert status == 200 and result["quote"]["total_amount_minor_units"] == "600"
    assert app.run_worker("Bearer merchant", "turn", thread_id=thread, session_id=sid) == dict(status="DELIVERED", event_id=reply)
    assert seen[0] == seen[1] and len(seen[0]) == 1
    assert supplier.quote.call_count == stock.query_availability.call_count == 2
    assert sent == [reply]
    assert call(app, "GET", path + "receipts")[1]["receipts"][0]["status"] == "DELIVERED"
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("SELECT payload->>'status' FROM outbox_event WHERE tenant_id=%s AND id=%s",
                            (tenant, attempt)).fetchone() == ("DELIVERED",)

    # 同一份簽章收件提供真人回覆的 session recipient，租約競態不能讓舊 AI 再發送。
    from types import SimpleNamespace
    from connectors.messaging import ChannelOptIn
    from services.conversations.ownership import LeaseEvent, apply_thread_event
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        request = LeaseEvent(event_id=uid(), thread=lease["thread"], expected_epoch=1, kind="REQUEST",
                             attempt=ref(x, uid()))
        apply_thread_event(conn, request)
        claim = replace(request, event_id=uid(), kind="CLAIM", source="INBOX", expected_epoch=2,
                        actor=ref(x, actor), accepted_evidence=ref(x, uid()), connected_evidence=ref(x, uid()))
        apply_thread_event(conn, claim, read_evidence=lambda *_: dict(
            thread=claim.thread, attempt=claim.attempt, actor=claim.actor, expected_epoch=2,
            accepted=claim.accepted_evidence, connected=claim.connected_evidence, outcome="CLAIMED"))
    opt_in = ChannelOptIn(tenant, account, "MOCK", "LINE", "guest", "GRANTED", "CUSTOMER_REPLY",
                          evidence_ref_id=uid(), granted_at=START, expires_at=END, external_inbox_ref="inbox-line")
    queue = []
    replies = SimpleNamespace(adapter=adapter, owner_revision=0, opt_in=opt_in,
                              enqueue=lambda c, result: queue.append(result.event))
    from datetime import datetime

    def retain_reply(c, key, kind):
        assert key.session_id == sid and key.thread_id == thread and kind == "HUMAN_RESPONSE"
        return datetime.fromisoformat(END)

    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None,
                      threads=replace(runtime, replies=lambda *_: replies, retain_until=retain_reply))
    command = dict(expected_epoch=3, causation_id=seen[0][0], text="已接手核對")
    headers = {"HTTP_IDEMPOTENCY_KEY": uid()}
    assert call(app, "POST", path + "reply", body=command, headers=headers)[0] == 200
    assert call(app, "POST", path + "reply", body=command, headers=headers)[0] == 409
    assert len(queue) == 1 and queue[0]["actor"]["actor_id"] == actor
    with psycopg.connect(admin_database_url) as admin:
        assert admin.execute("""SELECT event_id::text,kind,payload FROM conversation_content WHERE tenant_id=%s""",
                             (tenant,)).fetchall() == [(queue[0]["event_id"], "TEXT", command["text"].encode())]

    # 租約不符是衝突，不是失去範圍：同店另一位員工代回、代交還，或以舊 epoch 回覆，都是 409 且不寫入。
    colleague = uid()
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,%s)",
                      (tenant, colleague, login_role))
    staff = Application(sessions=StaticSessionResolver({"merchant": login(x, actor), "colleague": login(x, colleague)}),
                        workbench=None, threads=replace(runtime, replies=lambda *_: replies))

    def written():
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            return [conn.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s", (tenant,)).fetchone()[0]
                    for table in ("conversation_event", "outbox_event", "reply_lease")]

    before = written()
    for token, action, body in (("merchant", "reply", dict(command, expected_epoch=2)), ("colleague", "reply", command),
                                ("colleague", "release", dict(expected_epoch=3))):
        status, problem, _ = call(staff, "POST", path + action, token=token, body=body,
                                  headers={"HTTP_IDEMPOTENCY_KEY": uid()})
        assert (status, problem["code"]) == (409, "THREAD_CONFLICT"), (token, action)
    assert written() == before and len(queue) == 1
    assert call(app, "POST", path + "turn", body=dict(session_id=sid))[0] in (403, 409)
    assert sent == [reply]
    assert call(app, "GET", path + "receipts")[1]["receipts"][0]["status"] == "DELIVERED"


def test_transfer_uses_bound_live_session(conn, stores, app_database_url):
    from connectors.voice_gateway.types import TransportKind, VerificationTier, TransferState
    from db.repository import conversation_repository
    from services.voice.gateway import VoiceRoute
    from services.voice.gateway_store import GatewayStore
    from services.voice.service import VoiceService
    from services.voice.thread_binding import TrustedVoiceBinding
    from tests.db.full_v1_schema.test_thread import grant
    from tests.db.full_v1_voice.test_travel_gateway_pg import connected

    actor, x, _ = stores
    tenant, thread, subject = x["store"], uid(), uid()
    binding = TrustedVoiceBinding(tenant, thread, uid(), uid(), uid(), x["case"], uid())
    voice = VoiceService(transfer_destinations={"desk"})

    def transaction(_):
        return full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor)

    with transaction(None):
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')", (tenant, binding.account_id, uid()))
        session = voice.create_thread_bound_session(conn, binding=binding, transport="WEBRTC",
            provider_session_ref=binding.provider_ref, recording_policy={"recording": False},
            recording_notice_given=False)
        sid = session["id"]
        link = grant(conn, x, sid, binding.conversation_id, subject)
        route = VoiceRoute(binding, sid, subject, link["identity_grant"]["id"], 1, 1,
                           TransportKind.WEBRTC, VerificationTier.CONTRACT_UNIT)
        voice.start_session(conn, **route.local())
        # 時間線契約要求至少一個已提交的事件。
        assert conversation_repository.append_event(conn, thread_id=thread, account_id=binding.account_id,
            expected_revision=0, event=inbound(x, sid, 1)) == "CREATED"
    gateway = connected(GatewayStore(voice=voice, transaction=transaction, agent_options=None, segment=None), route)
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
                            voice=lambda *_: (gateway, "desk"))
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/transfer"
    key = {"HTTP_IDEMPOTENCY_KEY": uid()}
    assert call(app, "POST", path, body=dict(session_id=uid()), headers=key)[0] == 403
    status, result, _ = call(app, "POST", path, body=dict(session_id=sid), headers=key)
    assert (status, result["state"], result["attempt_id"]) == (200, "REQUESTED", key["HTTP_IDEMPOTENCY_KEY"])
    gateway.transfer_result(tenant, binding.provider_ref, result["transfer_id"], TransferState.RINGING)
    with transaction(None):
        assert conn.execute("SELECT status FROM voice_transfer WHERE tenant_id=%s AND session_id=%s",
                            (tenant, sid)).fetchall() == [("RINGING",)]

    bridge = uid()
    gateway.transfer_result(tenant, binding.provider_ref, result["transfer_id"],
                            TransferState.BRIDGED_CONNECTED, connected_ref=bridge)
    with transaction(None):
        latest = gateway.store.transfer_id(conn, route, result["transfer_id"])
        assert latest == result["attempt_id"]
        # 模擬同一通話交還前的舊紀錄。只有新轉接具備可驗證的完整 outbox 證據。
        conn.execute("""INSERT INTO voice_transfer
            (tenant_id,id,session_id,destination_ref,status,provider_result_ref,created_at,updated_at)
            VALUES (%s,%s,%s,'desk','CONNECTED',%s,'2020-01-01','2020-01-01')""",
            (tenant, uid(), sid, uid()))
    for action in ("timeline", "audio", "citations", "receipts"):
        status, view, _ = call(app, "GET", f"/v1/threads/{thread}/{action}")
        assert status == 200
        if action == "timeline":
            item, = view["sessions"]
            assert item["connected_evidence_ref"] == ref(x, latest)
            assert item["provider_result_ref"] == bridge
            assert not item["connected_confirmed"]


def test_audio_access_reloads_consent_and_case(conn, stores, app_database_url):
    from tests.db.full_v1_acceptance.test_transcript_audio_access import _persist_transcript, _recording

    actor, x, _ = stores
    thread = uid()
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        saved = _persist_transcript(conn, x, thread)
    sid, audio_ref, consent = saved["sid"], ref(x, uid()), ref(x, uid())
    revoked = False

    def evidence(c, ctx, history):
        session = voice_repository.get_session(c, tenant_id=ctx.tenant_id, session_id=sid)
        recording = _recording(ctx.tenant_id, session, sid, None, expires_at=END, recording_consent_ref=consent,
                               audio_ref=audio_ref, allowed_purposes=frozenset({"CASE_REVIEW"}), consent_revoked=revoked)
        return dict(recording_access=[recording])

    user = login(x, actor)
    reader = replace(user, capabilities=user.capabilities | {"threads:restricted"})
    supervisor = replace(reader, capabilities=reader.capabilities | {"threads:audio"})
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK", evidence=evidence)
    app = Application(sessions=StaticSessionResolver({"merchant": reader, "supervisor": supervisor}),
                      workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/"
    event, = call(app, "GET", path + "timeline")[1]["events"]
    assert event["event_type"] == "TRANSCRIPT" and event["audio"]["audio_ref"] is None
    assert call(app, "GET", path + "audio")[1]["sessions"][0]["audio"]["audio_ref"] is None
    assert call(app, "GET", path + "audio", token="supervisor")[1]["sessions"][0]["audio"]["audio_ref"] == audio_ref
    revoked = True
    assert call(app, "GET", path + "audio", token="supervisor")[1]["sessions"][0]["audio"]["audio_ref"] is None


def test_work_trace_filters_threads_and_rechecks_work(conn, stores, app_database_url):
    actor, x, other = stores
    visible, hidden = uid(), uid()
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        for thread in (visible, hidden):
            room(conn, x, "LINE", thread, [x["case"]])

    allowed = {(x["work"], "work.trace"), (visible, "timeline")}
    runtime = ThreadRuntime(lambda: db.connect(app_database_url),
                            lambda c, ctx, resource, action: (resource, action) in allowed, "MOCK")
    user = login(x, actor)
    agent = replace(user, actor=dict(user.actor, actor_kind="AI_AGENT"))
    target = Application(sessions=StaticSessionResolver({"merchant": user, "agent": agent}),
                         workbench=None, threads=runtime)
    path = f"/v1/journeys/{x['work']}/trace"
    status, view, _ = call(target, "GET", path)
    assert status == 200 and view["case_id"] == x["case"] and view["threads"] == [visible]
    assert call(target, "GET", path, token="agent")[0] == 403
    assert call(target, "GET", f"/v1/journeys/{other['work']}/trace")[0] == 403
    allowed.remove((x["work"], "work.trace"))
    assert call(target, "GET", path)[0] == 403


def test_transfer_followup_trace_uses_each_original_attempt_without_contact(conn, stores, app_database_url):
    from datetime import datetime
    from db.repository import voice_repository
    from services.voice.service import VoiceService
    from services.voice.transfer_followup import ContactGrant
    from services.workbench.repository import PostgresWorkbenchRepository
    from services.workbench.service import WorkbenchService

    actor, x, other = stores
    tenant, thread = x["store"], uid()
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        sid, _, _ = room(conn, x, "VOICE", thread, [x["case"]])
        scope = dict(tenant_id=tenant, session_id=sid)
        unattended = VoiceService(transfer_destinations={"desk"}, on_duty=lambda *_: False)
        first = unattended.request_transfer(conn, **scope, destination_ref="desk")
        grant = ContactGrant(tenant, x["case"], sid, "MESSAGE", "private-contact", "private-grant",
                             datetime.fromisoformat(END))
        voice = VoiceService(transfer_destinations={"desk"}, contact_grant_lookup=lambda *_: grant)
        second = voice.request_transfer(conn, **scope, destination_ref="desk")
        voice.close_session(conn, **scope)
        voice.apply_transfer_result(conn, tenant_id=tenant, transfer_id=second, status="FAILED",
                                    provider_result_ref="private-receipt")

    def connect():
        return db.connect(app_database_url)

    allowed = {first, second}
    runtime = ThreadRuntime(connect, lambda c, ctx, wid, action:
                            ctx.tenant_id == tenant and wid in allowed and action == "work.trace", "MOCK")
    sessions = StaticSessionResolver({"merchant": login(x, actor), "south": login(other, actor)})
    app = Application(sessions=sessions, threads=runtime,
                      workbench=WorkbenchService(PostgresWorkbenchRepository(connect, actor_id=actor)))
    for work, reason, mode, action in (
        (first, "NO_ON_DUTY", "IN_SESSION_ONLY", "WAIT_FOR_RECONTACT"),
        (second, "TRANSFER_FAILED", "MESSAGE", "RECHECK_PERMISSION"),
    ):
        paths = (f"/v1/journeys/{work}/trace", f"/v1/workbench/works/{work}/status")
        for path in paths:
            status, view, _ = call(app, "GET", path)
            assert status == 200 and not view["completed"] and view["threads"] == []
            assert view["transfer_followup"] == dict(tenant_id=tenant, work_id=work, session_id=sid,
                case_id=x["case"], reason=reason, responsible_kind="AI_AGENT", mode=mode, next_action=action)
            assert "private-" not in str(view) and "合成舊案" not in str(view)
            assert call(app, "GET", path, token="south")[0] in (403, 404)
        allowed.remove(work)
        assert all(call(app, "GET", path)[0] == 403 for path in paths)
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        for wid in (first, second):
            assert voice_repository.get_transfer_followup(conn, tenant_id=tenant, transfer_id=wid)["work_status"] == "RUNNING"
            assert conn.execute("SELECT count(*) FROM work_event WHERE tenant_id=%s AND work_id=%s",
                                (tenant, wid)).fetchone() == (1,)
            assert not conn.execute("SELECT 1 FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s",
                                    (tenant, wid)).fetchone()


def test_expired_suspension_http_resuspend_and_close(conn, stores, app_database_url):
    """逾期停用的再停用與關閉。逐動作授權，操作人取自登入，AI 全程不得回覆。"""
    import time
    from datetime import datetime, timedelta
    from services.conversations.handoff import AiOutput
    from services.conversations.ownership import (
        LeaseEvent, apply_thread_event, commit_ai_reply, database_now, locked_lease,
    )

    actor, x, other = stores
    thread, attempt = uid(), ref(x, uid())
    accepted, connected = ref(x, uid()), ref(x, uid())
    path = f"/v1/threads/{thread}/"

    def store():
        return full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor)

    def clock():
        with store():
            return datetime.fromisoformat(database_now(conn))

    def wait(moment):
        deadline = time.monotonic() + 60
        while clock() < moment:
            assert time.monotonic() < deadline, "資料庫時鐘未在時限內越過期限"
            time.sleep(0.2)

    def snapshot():
        with store():
            return [conn.execute(query, (x["store"], thread)).fetchall() for query in (
                "SELECT to_jsonb(t) FROM reply_lease t WHERE tenant_id=%s AND thread_id=%s ORDER BY owner_epoch",
                "SELECT to_jsonb(t) FROM outbox_event t WHERE tenant_id=%s AND aggregate_id=%s ORDER BY sequence")]

    expires_at = clock() + timedelta(seconds=10)
    with store():
        room(conn, x, "WEB", thread, [x["case"]])
        ai = ref(x, conn.execute("SELECT current_owner FROM case_record WHERE tenant_id=%s AND id=%s",
                                 (x["store"], x["case"])).fetchone()[0]["actor_id"])
        lease = dict(schema_version="1.1", tenant_id=x["store"], thread=ref(x, thread), owner=ai, owner_epoch=1,
                     state="AI_ACTIVE", expires_at=expires_at.isoformat(), handoff_attempt=None,
                     accepted_evidence=None, connected_evidence=None)
        thread_scope.append_lease(conn, lease, expected_epoch=0)
        request_human = LeaseEvent(event_id=uid(), thread=lease["thread"], kind="REQUEST",
                                   expected_epoch=1, attempt=attempt)
        apply_thread_event(conn, request_human)
        claim = replace(request_human, event_id=uid(), kind="CLAIM", expected_epoch=2, actor=ref(x, actor),
                        source="INBOX", accepted_evidence=accepted, connected_evidence=connected)
        proof = dict(thread=claim.thread, attempt=attempt, actor=claim.actor, expected_epoch=2,
                     accepted=accepted, connected=connected, outcome="CLAIMED")
        human = apply_thread_event(conn, claim, read_evidence=lambda *_: proof)
    assert human["state"] == "HUMAN_ACTIVE"

    granted = set()
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor), "south": login(other, actor)}),
                      workbench=None, threads=ThreadRuntime(lambda: db.connect(app_database_url),
                                                            lambda c, ctx, tid, action: action in granted, "MOCK"))

    def send(action, epoch, until=None, *, key=None, token="merchant", **extra):
        body = dict(expected_epoch=epoch, **extra)
        if until is not None:
            body["suspended_until"] = until if isinstance(until, str) else until.isoformat()
        return call(app, "POST", path + action, body=body, token=token,
                    headers={"HTTP_IDEMPOTENCY_KEY": key or uid()})[:2]

    def refused(status, *args, **kwargs):
        before = snapshot()
        assert send(*args, **kwargs)[0] == status
        assert snapshot() == before

    def ai_refused(*epochs):
        before = snapshot()
        with store():
            for epoch in epochs:
                with pytest.raises(ValueError):
                    commit_ai_reply(conn, output=AiOutput(x["store"], x["case"], "REPLY", uid(), 0),
                                    thread=lease["thread"], owner=ai, expected_epoch=epoch,
                                    enqueue=lambda *_: pytest.fail("unexpected enqueue"))
        assert snapshot() == before

    def latest():
        with store():
            return locked_lease(conn, thread)

    far = clock() + timedelta(hours=1)
    # 服務中的對話不能停用，也不能由此入口關閉。
    granted.update({"expire", "close"})
    refused(409, "expire", 3, far)
    refused(409, "close", 3)
    assert clock() < expires_at, "反例未在到期前完成"
    wait(expires_at)

    # 其他動作的授權不能代替 expire。
    granted.clear()
    granted.update({"claim", "release", "reply", "close"})
    refused(403, "expire", 3, far)
    granted.add("expire")
    short = clock() + timedelta(seconds=5)
    first = uid()
    assert send("expire", 3, short, key=first) == (200, {"state": "SUSPENDED", "owner_epoch": 4})
    refused(409, "expire", 4, far)
    assert clock() < short, "反例未在停用期限前完成"
    wait(short)

    refused(409, "close", 4)
    refused(409, "expire", 3, far, key=first)
    refused(409, "expire", 4, far, key=first)
    refused(409, "expire", 3, far)
    refused(409, "expire", 4, short)
    refused(409, "expire", 4, far, token="south")
    for until in (far.replace(tzinfo=None), "tomorrow", None):
        refused(400, "expire", 4, until)
    for forged in (dict(actor=uid()), dict(tenant_id=other["store"])):
        refused(400, "expire", 4, far, **forged)
    ai_refused(1, 2, 3, 4)

    before, suspended = snapshot(), latest()
    start = Barrier(2)
    keys = [uid(), uid()]

    def resuspend(key):
        start.wait(timeout=10)
        return send("expire", 4, far, key=key)

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(resuspend, keys))
    assert sorted(status for status, _ in results) == [200, 409]
    winner = [status for status, _ in results].index(200)
    assert results[winner][1] == {"state": "SUSPENDED", "owner_epoch": 5}
    leases, events = snapshot()
    assert (leases[:-1], events[:-1]) == tuple(before)
    current = latest()
    assert current == dict(suspended, owner_epoch=5, expires_at=current["expires_at"])
    assert datetime.fromisoformat(current["expires_at"]) == far
    assert (current["owner"], current["handoff_attempt"], current["accepted_evidence"],
            current["connected_evidence"]) == (ref(x, actor), attempt, accepted, connected)
    payload = events[-1][0]["payload"]
    assert (payload["event_id"], payload["kind"], payload["actor"], payload["attempt"]) == (
        keys[winner], "EXPIRE", ref(x, actor), attempt)
    ai_refused(1, 2, 3, 4, 5)

    granted.remove("close")
    refused(403, "close", 5)
    granted.add("close")
    refused(409, "close", 4)
    refused(409, "close", 5, token="south")
    refused(400, "close", 5, far)
    closing = uid()
    assert send("close", 5, key=closing) == (200, {"state": "CLOSED", "owner_epoch": 6})
    leases, events = snapshot()
    payload = events[-1][0]["payload"]
    assert (payload["event_id"], payload["kind"], payload["actor"]) == (closing, "CLOSE", ref(x, actor))
    refused(409, "close", 5, key=closing)
    refused(409, "close", 6)
    refused(409, "expire", 6, far + timedelta(hours=1))
    ai_refused(5, 6)
    assert [row["state"] for row, in leases] == [
        "AI_ACTIVE", "HUMAN_REQUESTED", "HUMAN_ACTIVE", "SUSPENDED", "SUSPENDED", "CLOSED"]
    with store():
        assert conn.execute("""SELECT count(*) FROM outbox_event WHERE tenant_id=%s
            AND event_type='Conversation.CustomerReplyRequested'""", (x["store"],)).fetchone() == (0,)
