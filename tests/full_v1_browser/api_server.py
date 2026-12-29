"""工作台瀏覽器端到端測試的本機主機。只監聽 127.0.0.1，只在 GitHub 主機搭配拋棄式 PostgreSQL 執行。

提供 clients/full_v1 的原始檔，/v1 全部交給正式的 services.application.http.Application。資料準備、登入、
渠道與 Gateway 替身沿用 tests/db 的既有測試，這裡不組 API 回應，也不在頁面放憑證。

由 api.spec.mjs 啟動，每個案例一個程序。stdin 每行一個 JSON 指令，stdout 每行一個 JSON 結果。替身只有：
登入（StaticSessionResolver）、LINE 渠道供應商、PBX 結果、接手證據來源，以及部署端須提供的組裝掛點
（見 docs/verification/workbench-browser/README.md）。
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import inspect
import json
import os
from pathlib import Path
from socketserver import ThreadingMixIn
import sys
from threading import Barrier, Lock, Thread
from types import SimpleNamespace
from urllib.parse import urlsplit
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402

from connectors.messaging import (  # noqa: E402
    ChannelOptIn, SignedTextWebhookVerifier, TextChannelAdapter, WebhookAccountConfig, default_text_capabilities,
)
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock  # noqa: E402
from connectors.voice_gateway.types import TransferState, TransportKind, VerificationTier  # noqa: E402
from db.repository import case_repository, db, full_v1, work_repository  # noqa: E402
from db.repository.outbox_inbox_repository import append_next_outbox_event  # noqa: E402
from services.application.__main__ import workbench_assets  # noqa: E402
from services.application.http import StaticSessionResolver  # noqa: E402
from services.application.thread_channels import SignedTextRoute  # noqa: E402
from services.application.threads import ThreadRuntime, create_application  # noqa: E402
from services.conversations.ingress import ChannelAccount  # noqa: E402
from services.conversations.ownership import apply_thread_event  # noqa: E402
from services.conversations.text import TextThreadBinding  # noqa: E402
from services.voice.gateway import VoiceRoute  # noqa: E402
from services.voice.gateway_store import GatewayStore  # noqa: E402
from services.voice.service import VoiceService  # noqa: E402
from services.voice.thread_binding import TrustedVoiceBinding  # noqa: E402
from services.workbench.repository import PostgresWorkbenchRepository  # noqa: E402
from tests.db import conftest as database  # noqa: E402
from tests.db.full_v1_acceptance.test_transfer_attempt_http import (  # noqa: E402
    contradict, lose_commit, provider_requests, tenant_tables,
)
from tests.db.full_v1_application.decision_shop import LIMIT, DecisionShop, second_version  # noqa: E402
from tests.db.full_v1_application.test_thread_http import login  # noqa: E402
from tests.db.full_v1_application.test_thread_content_pg import CapturedContent  # noqa: E402
from tests.db.full_v1_execution._helpers import grant_proposal_operator  # noqa: E402
from tests.db.full_v1_conversations.test_text_channels_pg import SYNTHETIC_SECRET, _signed_headers  # noqa: E402
from tests.db.full_v1_execution.test_thread_lease import start  # noqa: E402
from tests.db.full_v1_integration.test_dev_bootstrap import launch, mark, sandbox  # noqa: E402
from tests.db.full_v1_schema.test_thread import END, START, VERIFIED, grant, ref, room, stores, uid  # noqa: E402
from tests.db.full_v1_voice.test_travel_gateway_pg import connected  # noqa: E402
from tests.full_v1.application.test_http_entrypoint import call  # noqa: E402

ASSETS = workbench_assets()
VIEW = {"threads:internal", "threads:restricted", "threads:pii"}


class Scenario:
    """一個 Thread、一個 LINE 會話與一個語音會話，租約已排入真人佇列（epoch 3）。"""

    def __init__(self, *, voice_case="second", media=False):
        self.admin = database.ADMIN_DATABASE_URL
        if urlsplit(self.admin or "").hostname not in ("localhost", "127.0.0.1"):
            raise SystemExit("只能使用本機的拋棄式 PostgreSQL")
        # 多個 worker 同時啟動時，遷移與測試登入角色只由一方建立。
        with psycopg.connect(self.admin, autocommit=True) as gate:
            gate.execute("SELECT pg_advisory_lock(61)")
            next(inspect.unwrap(database._migrated_schema)(self.admin))
        self.app_url = inspect.unwrap(database.app_database_url)(self.admin)
        self.actions, self.faults, self.barriers, self.lock = [], set(), {}, Lock()
        self.content = None
        with self.connect() as conn:
            self.build(conn, voice_case, media=media)

    def connect(self):
        return db.connect(self.app_url)

    def build(self, conn, voice_case, *, media=False):
        actor, x, other = inspect.unwrap(stores)(conn, self.admin)
        self.x, self.staff, self.colleague, tenant = x, actor, uid(), x["store"]
        self.tenants = [tenant, other["store"]]
        with conn.transaction():
            role, = conn.execute("SELECT session_user").fetchone()
        with psycopg.connect(self.admin) as admin:
            admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,%s)",
                          (tenant, self.colleague, role))
        store = dict(tenant_id=tenant, actor_id=actor)
        grant_proposal_operator(self.admin, **store)
        with full_v1.store_transaction(conn, **store):
            # 此營運案件尚無工作或 Thread 租約，供商家從總覽交代服務改版。
            case_repository.create_case(
                conn, tenant_id=tenant, case_id=uid(), case_type="OPERATIONS", demand_revision=1,
                current_owner=dict(actor_kind="EMPLOYEE", actor_id=actor), next_step={"summary": "服務改版需求"},
            )
            lease, request = start(conn, x)
            thread = lease["thread"]["id"]
            line, account, conversation = room(conn, x, "LINE", thread, [x["case"]])
            link = grant(conn, x, line, conversation, uid())
            called = x
            if voice_case == "second":
                # 同一 Thread 的另一案，仍由 AI 負責。真人接手第一案後，這通電話才可以提出轉接。
                case = database._make_case(conn, tenant)
                order = database._make_payment_chain(conn, tenant, case, captured_amount=1800)["order_id"]
                called = dict(x, case=case, order=order)
            binding = TrustedVoiceBinding(tenant, thread, uid(), uid(), uid(), called["case"], uid())
            conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')", (tenant, binding.account_id, uid()))
            voice = VoiceService(transfer_destinations={"desk"})
            session = voice.create_thread_bound_session(
                conn, binding=binding, transport="WEBRTC", provider_session_ref=binding.provider_ref,
                recording_policy={"recording": False}, recording_notice_given=False)
            subject = uid()
            voice_grant = grant(conn, called, session["id"], binding.conversation_id, subject)["identity_grant"]["id"]
            route = VoiceRoute(binding, session["id"], subject, voice_grant, 1, 1, TransportKind.WEBRTC,
                               VerificationTier.CONTRACT_UNIT)
            voice.start_session(conn, **route.local())

        @contextmanager
        def transaction(_):
            with self.connect() as fresh, full_v1.store_transaction(fresh, **store):
                yield fresh

        self.binding = binding
        self.gateway = connected(GatewayStore(voice=voice, transaction=transaction, agent_options=None,
                                              segment=None), route)
        self.accepted = provider_requests(self.gateway)

        adapter = TextChannelAdapter(
            tenant_id=tenant, account_id=account, environment="MOCK", channel_type="LINE", producer="line-fixture",
            capabilities=default_text_capabilities("LINE"), external_inbox_ref="inbox-line")
        text_binding = TextThreadBinding(tenant, "MOCK", thread, conversation, line, actor, uid(), x["case"],
                                         identity_grant_id=link["identity_grant"]["id"])
        verifier = SignedTextWebhookVerifier(
            {"line": WebhookAccountConfig("line", adapter, SYNTHETIC_SECRET)},
            resolve_binding=lambda *_: text_binding, clock=lambda: VERIFIED)
        channel = SignedTextRoute(ChannelAccount(tenant, account, "MOCK", adapter.producer, actor), "LINE", verifier,
                                  lambda _: None, lambda _: None)
        opt_in = ChannelOptIn(tenant, account, "MOCK", "LINE", "guest", "GRANTED", "CUSTOMER_REPLY",
                              evidence_ref_id=uid(), granted_at=START, expires_at=END, external_inbox_ref="inbox-line")

        def enqueue(c, result):
            # 渠道供應商替身只排入待送紀錄，與回覆事件同一交易，不送出。
            event = result.event
            append_next_outbox_event(
                c, tenant_id=tenant, event_id=uid(), aggregate_type="Case", aggregate_id=event["case"]["id"],
                event_type="Conversation.CustomerReplyRequested", schema_version="1.1",
                payload=dict(case_id=event["case"]["id"], thread_id=thread, reply_event_id=event["event_id"],
                             owner_epoch=event["owner_epoch"], text=result.rendered_text),
                occurred_at=event["occurred_at"], causation_id=event["event_id"])

        def replies(c, context, cause):
            revision, = c.execute("SELECT owner_revision FROM case_record WHERE tenant_id=%s AND id=%s",
                                  (context.tenant_id, cause["case"]["id"])).fetchone()
            return SimpleNamespace(adapter=adapter, owner_revision=revision, opt_in=opt_in, enqueue=enqueue)

        accepted, bridged = ref(x, uid()), ref(x, uid())

        def claims(_, context, event):
            # 收件匣替身：這次排隊（attempt、epoch 3）由目前登入者認領。是否成立仍由正式程式判定。
            proof = dict(thread=lease["thread"], attempt=request.attempt, actor=ref(x, context.actor["actor_id"]),
                         expected_epoch=3, accepted=accepted, connected=bridged, outcome="CLAIMED")
            return "INBOX", accepted, bridged, lambda source, key: proof

        def evidence(c, context, history):
            if self.content and history["thread"]["id"] == self.content.key.thread_id:
                return self.content.evidence(c)
            work, = c.execute("SELECT id::text FROM work WHERE tenant_id=%s AND case_id=%s AND status='RUNNING'",
                              (context.tenant_id, x["case"])).fetchone()
            case = ref(x, x["case"])
            return dict(identity_link=link, active_case=case, active_work=ref(x, work), active_work_case=case)

        merchant = login(x, actor)
        merchant = replace(merchant, capabilities=merchant.capabilities | VIEW | ({"threads:audio"} if media else set()))
        self.sessions = StaticSessionResolver({
            "staff": merchant,
            "colleague": replace(merchant, actor=dict(merchant.actor, actor_id=self.colleague)),
            "reader": replace(merchant, capabilities=merchant.capabilities - {"workbench:write"}),
            "south": replace(login(other, actor), capabilities=merchant.capabilities),
        })
        runtime = ThreadRuntime(self.connect, lambda *_: True, "MOCK", channels=lambda *_: channel, claims=claims,
                                evidence=evidence, replies=replies, voice=lambda *_: (self.gateway, "desk"))
        self.ai = lease["owner"]["id"]
        # PostgresWorkbenchRepository 綁定單一登入者，與正式組裝相同，每位員工各有一份 Application。
        self.apps = {employee: create_application(
            sessions=self.sessions, threads=runtime, environment="MOCK",
            repository=PostgresWorkbenchRepository(self.connect, actor_id=employee),
            connector=OtaDelayedPublicationMock(),
            source_reader=lambda *_: {"price": 1800}, ai_owner=dict(actor_kind="AI_AGENT", actor_id=self.ai))
            for employee in (self.staff, self.colleague)}

        payload = json.dumps(dict(
            source_event_id="line-1", external_conversation_ref=conversation, provider_session_ref=line,
            external_actor_ref="guest", external_inbox_ref="inbox-line", occurred_at=START, text="想改期",
            content_ref_id=uid()))
        status, result, _ = call(self.apps[actor], "POST", f"/v1/threads/{thread}/inbound", token="staff", body=dict(
            provider="line", payload=payload, signature=_signed_headers("LINE", payload.encode())["X-Line-Signature"]))
        if (status, result.get("outcome")) != (202, "CREATED"):
            raise RuntimeError(f"旅客訊息未入庫：{status} {result}")
        with full_v1.store_transaction(conn, **store):
            apply_thread_event(conn, request)
            queued = apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
            inbound, = conn.execute("SELECT id::text FROM conversation_event WHERE thread_id=%s", (thread,)).fetchone()
        assert (queued["state"], queued["owner_epoch"]) == ("HUMAN_QUEUED", 3)
        self.ids = dict(tenant=tenant, thread=thread, case=x["case"], work=x["work"], attempt=request.attempt["id"],
                        inbound=inbound, line=line, voice=session["id"], voice_case=called["case"], staff=actor,
                        colleague=self.colleague, ai=self.ai, south=other["store"])
        if media:
            self.content = CapturedContent(conn, self.admin, self.x, self.staff)
            self.ids.update(media_thread=self.content.key.thread_id, media_event=self.content.key.event_id)

    # -- 瀏覽器請求 ---------------------------------------------------------
    def __call__(self, environ, start_response):
        path = environ["PATH_INFO"]
        if not path.startswith("/v1/"):
            return ASSETS(environ, start_response)
        action = path.rsplit("/", 1)[-1]
        barrier = self.barriers.get(action)
        if barrier:
            barrier.wait(timeout=20)
        context = self.sessions.resolve(environ.get("HTTP_AUTHORIZATION"))
        application = self.apps[context.actor["actor_id"] if context else self.staff]
        sent = {}
        body = b"".join(application(environ, lambda status, headers: sent.update(status=status, headers=headers)))
        with self.lock:
            self.actions.append(dict(action=action, status=int(sent["status"][:3]),
                                     trace=dict(sent["headers"])["X-Trace-Id"]))
            cut = action in self.faults
            self.faults.discard(action)
        start_response(sent["status"], sent["headers"])
        return self.truncated(body) if cut else [body]

    @staticmethod
    def truncated(body):
        """伺服器已提交，回應標頭與第一個位元組送出後中斷。"""
        yield body[:1]
        raise ConnectionAbortedError

    # -- 案例指令 -----------------------------------------------------------
    def cut(self, action):
        self.faults.add(action)

    def switch_running_work(self):
        """原工作進入查核，同案另一項工作開始執行。由原有 evidence 讀回活動工作。"""
        tenant, work = self.ids["tenant"], self.ids["work"]
        with self.connect() as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=self.staff):
            original = work_repository.get_work(conn, tenant_id=tenant, work_id=work)
            assert original["status"] == "RUNNING"
            work_repository.update_work_status(conn, tenant_id=tenant, work_id=work,
                                               expected_revision=original["revision"], new_status="VERIFYING")
            return work_repository.create_work(
                conn, tenant_id=tenant, work_id=uid(), case_id=original["case_id"], work_type="BOOKING",
                objective="核對另一段行程", completion_contract_version="v1",
                completion_conditions=[dict(condition_id="confirmed", description="已查回來源確認")],
                principal=dict(actor_kind="EMPLOYEE", actor_id=self.staff),
            )["id"]

    def together(self, action, count):
        """同一動作湊滿 count 個請求才一起交給 Application。"""
        self.barriers[action] = Barrier(count)

    def pbx(self, state):
        state = TransferState[state]
        self.gateway.transfer_result(
            self.binding.tenant_id, self.binding.provider_ref, self.accepted[-1], state,
            connected_ref=uid() if state is TransferState.BRIDGED_CONNECTED else None)

    def lose_commit(self, stage):
        """INTENT 是呼叫供應商之前的提交失敗，RESULT 是供應商受理後的提交失敗。"""
        lose_commit(self.gateway, self.accepted, stage)

    def contradict(self, transfer):
        """讓這次轉接的紀錄與接通事件互相矛盾。"""
        with psycopg.connect(self.admin) as admin:
            contradict(admin, tenant_id=self.ids["tenant"], session_id=self.ids["voice"], transfer_id=transfer)

    def provider(self):
        """供應商端實際受理的轉接次數。"""
        return len(self.accepted)

    def revoke_session(self, token):
        self.sessions.revoke(token)

    def revoke_content(self, kind):
        self.content.revoke(kind)

    def revoke_membership(self):
        with psycopg.connect(self.admin) as admin:
            admin.execute("UPDATE store_membership SET revoked_at=now() WHERE tenant_id=%s AND actor_id=%s",
                          (self.x["store"], self.staff))

    def calls(self):
        with self.lock:
            return list(self.actions)

    def database(self):
        """應用連線的實際身分，由資料庫回報。"""
        with self.connect() as conn:
            row = conn.execute(
                """SELECT session_user, current_user, pg_has_role(session_user,'app_role','MEMBER'),
                          bool_or(rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb),
                          current_setting('server_version_num')::int / 10000
                   FROM pg_roles WHERE rolname IN (session_user, current_user)""").fetchone()
        return dict(zip(("login", "role", "member", "privileged", "version"), row))

    def facts(self):
        """以管理連線直接查表，不經過任何投影。內容指紋涵蓋兩個據點的所有租戶資料表。"""
        tenant, thread, case, work = (self.ids[key] for key in ("tenant", "thread", "case", "work"))
        with psycopg.connect(self.admin) as conn:
            def rows(query, *args):
                return [list(row) for row in conn.execute(query, args).fetchall()]

            result = dict(
                leases=rows("""SELECT owner_epoch,state,owner_id::text FROM reply_lease
                               WHERE tenant_id=%s AND thread_id=%s ORDER BY owner_epoch""", tenant, thread),
                lease_events=rows("""SELECT payload->>'kind',payload->>'event_id',(payload->>'owner_epoch')::int
                                     FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s
                                     AND event_type='Thread.LeaseEvent' ORDER BY sequence""", tenant, thread),
                case=rows("""SELECT current_owner->>'actor_kind',current_owner->>'actor_id',owner_revision
                             FROM case_record WHERE tenant_id=%s AND id=%s""", tenant, case)[0],
                ownership=rows("""SELECT owner_revision,scope,actor_id::text FROM ownership
                                  WHERE tenant_id=%s AND case_id=%s ORDER BY owner_revision,scope""", tenant, case),
                work_events=rows("""SELECT event_type,resource_revision FROM outbox_event WHERE tenant_id=%s
                                    AND aggregate_id=%s ORDER BY sequence""", tenant, work),
                replies=rows("""SELECT id::text,(envelope->>'owner_epoch')::int,envelope->'actor'->>'actor_id'
                                FROM conversation_event WHERE tenant_id=%s AND thread_id=%s
                                AND event_type='HUMAN_RESPONSE' ORDER BY sequence""", tenant, thread),
                reply_outbox=rows("""SELECT id::text,published_at IS NULL FROM outbox_event WHERE tenant_id=%s
                                     AND aggregate_id=%s AND event_type='HUMAN_RESPONSE' ORDER BY sequence""",
                                  tenant, thread),
                queued=rows("""SELECT payload->>'reply_event_id',(payload->>'owner_epoch')::int,payload->>'text',
                                      published_at IS NULL FROM outbox_event WHERE tenant_id=%s
                               AND event_type='Conversation.CustomerReplyRequested' ORDER BY sequence""", tenant),
                transfers=rows("""SELECT t.id::text,t.status,s.status FROM voice_transfer t JOIN voice_session s
                                  ON (s.tenant_id,s.id)=(t.tenant_id,t.session_id) WHERE t.tenant_id=%s
                                  ORDER BY t.created_at""", tenant),
                links=rows("""SELECT payload->>'local' FROM outbox_event WHERE tenant_id=%s
                              AND event_type='VoiceGateway.TransferRequested' ORDER BY sequence""", tenant))
        return dict(result, fingerprint=tenant_tables(self.admin, self.tenants))


class DecisionScenario(Scenario):
    """待商家決定的一筆訂位與一筆超出自動上限的退款。

    沿用 scripts/run_full_v1.py 建立的隔離據點與 create_dev_application() 的正式組裝，登入者是店長。
    瀏覽器請求、中斷與查核指令沿用 Scenario。
    """

    def __init__(self):
        cluster = database.ADMIN_DATABASE_URL
        if urlsplit(cluster or "").hostname not in ("localhost", "127.0.0.1"):
            raise SystemExit("只能使用本機的拋棄式 PostgreSQL")
        os.environ["FV1_DEV_REFUND_LIMIT"] = str(LIMIT)
        # 角色由整個叢集共用，與另一種情境共用同一把鎖。
        with psycopg.connect(cluster, autocommit=True) as gate:
            gate.execute("SELECT pg_advisory_lock(61)")
            env, admin, application = inspect.unwrap(sandbox)()
            with psycopg.connect(**admin) as conn:
                mark(conn, admin["dbname"])
            launch(env)
        self.actions, self.faults, self.barriers, self.lock = [], set(), {}, Lock()
        self.shop = shop = DecisionShop(admin, application)
        self.app_url, self.sessions = shop.url, shop.application._sessions
        self.staff = self.sessions.resolve("Bearer dev-merchant").actor["actor_id"]
        self.apps = {self.staff: shop.application}
        refund = shop.refund()
        self.ids = dict(tenant=shop.tenant, staff=self.staff, booking=shop.booking(), refund=refund)

    def expire(self, decision):
        self.shop.expire(decision)

    def swap(self, decision):
        """同一份退款換成第二版決策，只把兩個選項的說明對調。"""
        self.shop.redecide(decision, **self.shop.swapped(decision))

    def move(self, decision):
        """同一筆決定換成第二版，只改成屬於同案的另一個工作。"""
        self.shop.redecide(decision, **second_version(self.shop, decision, "work"))

    def strip(self, decision):
        """同一筆決定換成第二版，內容缺少原因所依據的項目，雜湊依新內容重算。"""
        self.shop.redecide(decision, **second_version(self.shop, decision, "source"))

    def requote(self, decision):
        """旅客同意後報價本身換成第二版，兩人改成一人，金額也不同。商家決策 decision 不變。"""
        self.shop.requote(self.ids["booking"])

    def settle(self, decision):
        """目前版本另由正式 repository 同意，不經工作台。"""
        self.shop.settle(decision, "APPROVE_EXCEPTION")

    def renew(self, decision):
        """同一筆待決定的內容換成第二版決策，各欄位與第一版相同。"""
        self.shop.redecide(decision)

    def revise(self):
        """旅客改需求，原報價不再適用。"""
        return self.shop.revise()

    def revoke_membership(self):
        self.shop.leave()

    def finish_refund(self):
        """旅客確認後由 worker 執行兩輪，回傳旅客收到的狀態碼。"""
        status, _ = self.shop.traveler_refund(self.ids["refund"])
        self.shop.refund_worker()
        self.shop.refund_worker()
        return status

    def facts(self):
        return self.shop.facts()


class Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class Handler(WSGIRequestHandler):
    def address_string(self):
        return self.client_address[0]

    def log_message(self, *_):
        pass


COMMANDS = ("cut", "switch_running_work", "together", "pbx", "lose_commit", "contradict", "provider", "revoke_session",
            "revoke_membership", "calls", "database", "facts", "expire", "revise", "renew", "swap",
            "move", "strip", "requote", "settle", "finish_refund", "revoke_content")


def main():
    # stdout 只給案例指令的回覆，遷移程式的輸出改走 stderr。
    replies = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    scenario = None
    for line in sys.stdin:
        try:
            command = json.loads(line)
            name = command.pop("op")
            if name == "open":
                kind = dict(thread=Scenario, decisions=DecisionScenario)[command.pop("kind", "thread")]
                scenario = kind(**command)
                server = Server(("127.0.0.1", 0), Handler)
                server.set_app(scenario)
                Thread(target=server.serve_forever, daemon=True).start()
                address, port = server.server_address
                result = dict(scenario.ids, address=address, url=f"http://{address}:{port}")
            elif name in COMMANDS:
                result = getattr(scenario, name)(**command)
            else:
                raise ValueError(name)
            print(json.dumps(dict(result=result)), file=replies)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            print(json.dumps(dict(error=f"{type(exc).__name__}: {exc}")), file=replies)


if __name__ == "__main__":
    main()
