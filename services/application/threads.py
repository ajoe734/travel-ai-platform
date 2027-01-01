"""共用對話入口。路由、授權與內容保存由部署端的可信目錄逐次解析。"""
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
from uuid import UUID, uuid4

from jsonschema import ValidationError
from psycopg import OperationalError

from connectors.errors import CapabilityUnavailableError
from connectors.messaging.text import EnvelopeValidationError, ScopeMismatchError
from services.fulfillment.quote_availability import Unavailable
from db.repository import conversation_repository as repository, full_v1
from db.repository.conversation_content_repository import resolve_content_key
from services.conversations import agent, ownership, text
from services.conversations.content_access import (
    CASE_REVIEW, RecordingSource, RetentionPolicy, play_audio, playable_wav, read_text,
    readable_audio_events, readable_text_events, retain_content,
)
from services.conversations.timeline_projection import ViewerAccess, project_workbench_timeline
from services.ops.canary import CanaryRegistry, canary_open
from services.ops.operation_metrics import observe_operation_receipt
from services.voice.errors import VoiceError
from specs.full_v1.shared.thread_scope import _time, check_lease
from .thread_channels import SignedTextRoute
from .http import Application, InvalidApplicationRequest, StaticSessionResolver, _HttpError


_READS = {"timeline", "audio", "citations", "receipts"}
_COMMANDS = {
    "claim": {"expected_epoch"}, "release": {"expected_epoch"},
    # 到期租約的停用與停用後的關閉。部署端 authorize 須依動作名稱另行授權。
    "expire": {"expected_epoch", "suspended_until"}, "close": {"expected_epoch"},
    "reply": {"expected_epoch", "causation_id", "text"},
    "transfer": {"session_id"}, "turn": {"session_id"},
    "inbound": {"provider", "payload", "signature"},
    # 唯讀核對：呼叫端回報自己原本送出那次 claim／release 用的原始鍵與條件，由伺服器依
    # services.conversations.lease_operation_evidence.read_lease_operation_evidence 逐筆
    # 核對持久化歷史是否確實是「本次連線 session 已授權的 actor」完成，不接受以「目前狀態
    # 看起來像誰」反推成功。本身不是 claim／release，不會寫入或觸發任何操作。``attempt_id``
    # 只傳本地識別值（不是 ``{tenant_id, id}`` 參照）：attempt 一律屬於呼叫端自己的 tenant，
    # tenant_id 由伺服器用 context.tenant_id 重組，不信任、也不接受請求 body 自己宣告
    # tenant_id——body 任何位置出現 "tenant_id" 鍵都會被 Application._untrusted() 當成偽造
    # 受信任上下文而整請求拒收（見 http.py 的 _body()）。
    "lease-evidence": {"event_id", "kind", "attempt_id", "expected_epoch"},
    # 唯讀核對：attempt_id 就是送出那次 transfer 的 Idempotency-Key，回應中斷後也能查核，不是
    # provider 端的 transfer_id。由伺服器依 services.conversations.transfer_evidence.
    # read_transfer_attempt_evidence 逐筆核對該次轉接嘗試本身的狀態與接通證據，不把「session
    # 目前是否接通」（可能是轉接前既有的接通）當成這次轉接嘗試的結果。供應商是否受理不明時會以
    # 原鍵向供應商查詢，查到才補記受理編號。不發起、也不重送轉接。
    "transfer-evidence": {"case_id", "session_id", "attempt_id"},
    # 唯讀核對：本人先前送出的 work.take-over 是否已生效，見
    # services.conversations.work_takeover_evidence。欄位與 take-over 的 expected_lease 同值，
    # Thread 取自路徑，操作人取自登入，租戶由伺服器補上。
    "takeover-evidence": {"case_id", "work_id", "attempt_id", "owner_epoch"},
}
_LEASE_EVIDENCE_KINDS = ("CLAIM", "RETURN")
_LEASE_EVENTS = {"claim": "CLAIM", "release": "RETURN", "expire": "EXPIRE", "close": "CLOSE"}
# 需要目前租約的動作。transfer 必須帶鍵，但沒有租約的 Thread 也可以提出轉接。
_LEASED = _LEASE_EVENTS.keys() | {"reply"}
_KEYED = _LEASED | {"transfer"}


def unavailable():
    raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未配置有效的對話服務或渠道帳號")


def span_fields(thread, action):
    """路徑由請求控制，只把已知動作與標準 UUID 放進遙測。"""
    fields = dict(operation=action) if action in _READS | _COMMANDS.keys() | {"content"} else {}
    try:
        return fields | (dict(thread_id=thread) if str(UUID(thread)) == thread else {})
    except ValueError:
        return fields


def dispatch(runtime, context, method, thread, action, body, key):
    if not ((method == "GET" and action in _READS) or
            (method in ("GET", "HEAD") and action == "content" and set(body) == {"event_id", "kind"}
             and body["kind"] in ("text", "audio")) or
            (method == "POST" and action in _COMMANDS)):
        raise _HttpError(404, "RESOURCE_NOT_FOUND", "未知對話操作")
    if context.actor["actor_kind"] != "EMPLOYEE":
        raise PermissionError
    if runtime is None:
        unavailable()
    if method == "POST":
        fields = _COMMANDS[action]
        if action == "inbound" and "timestamp" in body:
            fields = fields | {"timestamp"}
        non_string_fields = {"expected_epoch", "owner_epoch"}
        if set(body) != fields or any(
                type(v) is not str or not v.strip() for k, v in body.items() if k not in non_string_fields):
            raise InvalidApplicationRequest("對話命令欄位不符")
        if any(type(body[k]) is not int or body[k] < 1 for k in non_string_fields & body.keys()):
            raise InvalidApplicationRequest("租約版本無效")
        if action == "lease-evidence" and body.get("kind") not in _LEASE_EVIDENCE_KINDS:
            raise InvalidApplicationRequest("lease-evidence 欄位不符")
        if action in _KEYED and not key:
            raise InvalidApplicationRequest("缺少 Idempotency-Key")
        if action == "expire":
            try:
                until = _time(body["suspended_until"]).astimezone(timezone.utc)
            except (ValueError, OverflowError) as exc:
                raise InvalidApplicationRequest("停用期限須為含時區的有效時間") from exc
            body = dict(body, suspended_until=until.isoformat())
    try:
        uuid_values = [thread] + [
            body[k] for k in ("session_id", "causation_id", "case_id", "work_id", "attempt_id", "event_id")
            if k in body]
        for value in uuid_values:
            if str(UUID(value)) != value:
                raise ValueError
        if action in _KEYED and str(UUID(key)) != key:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise InvalidApplicationRequest("需要標準 UUID") from exc
    try:
        if action == "inbound":
            result = runtime.receive(context, thread, **body)
            return (409 if result["outcome"] == "CONFLICT" else 202), result
        if action == "turn":
            return 200, runtime.run_turn(context, thread, **body)
        return 200, runtime.workbench(context, thread, action, body, key)
    except (Unavailable, CapabilityUnavailableError):
        unavailable()
    except InvalidApplicationRequest:
        raise
    except ScopeMismatchError as exc:
        raise PermissionError from exc
    except EnvelopeValidationError as exc:
        raise InvalidApplicationRequest("渠道事件格式無效") from exc
    except (ValidationError, ValueError, VoiceError) as exc:
        raise _HttpError(409, "THREAD_CONFLICT", "對話狀態或證據不符，請重新讀取") from exc
    except PermissionError:
        raise
    except (ConnectionError, TimeoutError, OperationalError) as exc:
        raise _HttpError(503, "CHANNEL_UNAVAILABLE", "渠道暫時不可用，請先查核收據") from exc


def _event_content(conn, tenant, thread, timeline, history, *, event_id, kind):
    # 先以本次檢視者的時間軸過濾可見範圍，再由 DB 重驗事件、用途、媒體及同意。
    event = next((row for row in timeline["events"] if row["event_id"] == event_id), None)
    if not event or not event.get("case"):
        raise PermissionError
    if kind == "audio":
        if event["event_type"] != "TRANSCRIPT" or (event.get("audio") or {}).get("playable") is not True:
            raise PermissionError
        # 逐字稿過期時投影隱去文字引用。僅在本次交易內用同一事件的原始引用定位錄音。
        source = next((row for row in history["events"] if row["event_id"] == event_id), None)
    elif kind == "text" and event.get("content_available") is True:
        source = event
    else:
        raise PermissionError
    if not source or not source.get("content_ref") or source.get("retention") != "RETAINED":
        raise PermissionError
    key = resolve_content_key(conn, tenant_id=tenant, thread_id=thread, event_id=event_id,
                              case_id=event["case"]["id"], session_id=event["session"]["id"],
                              content_ref=source["content_ref"]["id"], content_hash=event["content_hash"])
    if key is None:
        raise PermissionError
    if kind == "text":
        body = read_text(conn, key, purpose=CASE_REVIEW)
        if not body:
            raise PermissionError
        return {"event_id": event_id, "text": body}
    audio = play_audio(conn, key, purpose=CASE_REVIEW)
    if not audio:
        raise PermissionError
    if not playable_wav(audio):
        raise _HttpError(422, "AUDIO_UNAVAILABLE", "此錄音無法播放")
    return audio


@dataclass(frozen=True)
class ThreadRuntime:
    connect: Callable
    authorize: Callable
    environment: str
    channels: Callable | None = None
    evidence: Callable | None = None
    claims: Callable | None = None
    replies: Callable | None = None
    voice: Callable | None = None
    turns: Callable | None = None
    provider_allowed: Callable | None = None
    # 每次判定都重讀目前的 CanaryRegistry。MOCK 測試組裝以外未設定即關閉。
    canary: Callable[[], CanaryRegistry] | None = None
    retain_until: RetentionPolicy | None = None
    recording_source: RecordingSource | None = None

    def canary_open(self, conn, context, thread, **scope):
        return canary_open(conn, self.canary, tenant_id=context.tenant_id, environment=self.environment,
                           thread_id=thread, **scope)

    def require_canary(self, conn, context, thread, **scope):
        if not self.canary_open(conn, context, thread, **scope):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "此據點與渠道目前未開放新操作")

    def require_provider(self, conn, context, action, route):
        if not route:
            unavailable()
        if self.environment == "PRODUCTION" and (
            not self.provider_allowed or self.provider_allowed(conn, context, action, route) is not True
        ):
            unavailable()

    def work_trace(self, context, work_id):
        from .journey import trace
        if context.actor["actor_kind"] != "EMPLOYEE":
            raise PermissionError
        try:
            if str(UUID(work_id)) != work_id:
                raise ValueError
        except ValueError as exc:
            raise InvalidApplicationRequest("工作識別無效") from exc
        try:
            with self.transaction(context, work_id, "work.trace") as conn:
                view = trace(conn, context.tenant_id, work_id)
                rows = conn.execute(
                    "SELECT thread_id::text FROM thread_case WHERE tenant_id=%s AND case_id=%s ORDER BY thread_id",
                    (context.tenant_id, view["case_id"])).fetchall()
                view["threads"] = [tid for tid, in rows if self.authorize(conn, context, tid, "timeline") is True]
                return view
        except (ConnectionError, TimeoutError, OperationalError) as exc:
            raise _HttpError(503, "CHANNEL_UNAVAILABLE", "工作追蹤暫時不可用") from exc

    @contextmanager
    def transaction(self, context, thread, action):
        with self.connect() as conn, full_v1.store_transaction(
            conn, tenant_id=context.tenant_id, actor_id=context.actor["actor_id"]
        ):
            if repository.scope(conn) != (context.tenant_id, self.environment):
                raise PermissionError
            if self.authorize(conn, context, thread, action) is not True:
                raise PermissionError
            yield conn

    def workbench(self, context, thread, action, body, key):
        if action == "transfer-evidence":
            return self.transfer_evidence(context, thread, **body)
        with self.transaction(context, thread, action) as conn:
            if action == "content" and self.authorize(conn, context, thread, "timeline") is not True:
                raise PermissionError
            lease = ownership.locked_lease(conn, thread, required=action in _LEASED)
            history = text.load_text_thread_state(conn, thread_id=thread)
            if not history["sessions"]:
                raise PermissionError
            if action == "content":
                timeline = self.project(conn, context, history, lease, "timeline")
                return _event_content(conn, context.tenant_id, thread, timeline, history, **body)
            if action in _READS:
                return self.project(conn, context, history, lease, action)
            if action in _LEASE_EVENTS:
                if action == "close" and lease["state"] != "SUSPENDED":
                    raise ValueError("close requires suspended lease")
                actor = dict(tenant_id=context.tenant_id, id=context.actor["actor_id"])
                event = ownership.LeaseEvent(event_id=key, thread=history["thread"],
                    expected_epoch=body["expected_epoch"], actor=actor, attempt=lease["handoff_attempt"],
                    kind=_LEASE_EVENTS[action], suspended_until=body.get("suspended_until"))
                reader = None
                if action == "claim":
                    if self.claims is None:
                        unavailable()
                    claim = self.claims(conn, context, event)
                    if not claim:
                        raise PermissionError
                    source, accepted, connected, reader = claim
                    event = replace(event, source=source, accepted_evidence=accepted, connected_evidence=connected)
                try:
                    result = ownership.apply_thread_event(conn, event, read_evidence=reader)
                except PermissionError as exc:
                    if action != "release":
                        raise
                    # 據點與動作授權在此之前已核對，這裡只剩交還者不是目前接手者。
                    raise ValueError("release requires the current owner") from exc
                return dict(state=result["state"], owner_epoch=result["owner_epoch"])
            if action == "reply":
                return self.reply(conn, context, history, lease, body, key)
            if action == "lease-evidence":
                from services.conversations.lease_operation_evidence import read_lease_operation_evidence
                attempt = {"tenant_id": context.tenant_id, "id": body["attempt_id"]}
                evidence = read_lease_operation_evidence(conn, tenant_id=context.tenant_id, thread_id=thread,
                    event_id=body["event_id"], kind=body["kind"], attempt=attempt,
                    expected_epoch=body["expected_epoch"])
                return dict(verified=evidence.verified, state=evidence.state, resulting_epoch=evidence.resulting_epoch)
            if action == "takeover-evidence":
                from services.conversations.work_takeover_evidence import read_work_takeover_evidence
                return dict(verified=read_work_takeover_evidence(conn, tenant_id=context.tenant_id,
                    thread_id=thread, **body))
            if action != "transfer" or self.voice is None:
                unavailable()
            session = next((s for s in history["sessions"] if s["session"]["id"] == body["session_id"]), None)
            if not session or not any(
                    c["conversation"] == session["conversation"] and c["channel_type"] == "VOICE"
                    for c in history["conversations"]):
                raise PermissionError
            if session["status"] != "ACTIVE":
                # 會話屬於此 Thread，只是已在轉接中或已結束。這是狀態衝突，不是失去範圍。
                raise ValueError("voice session is not active")
            self.require_canary(conn, context, thread, session_id=body["session_id"],
                                case_id=(session.get("case") or {}).get("id"))
            route = self.voice(conn, context, session)
            self.require_provider(conn, context, action, route)
            gateway, destination = route
        from connectors.voice_gateway.types import VerificationTier
        resolved, _ = gateway._current(context.tenant_id, session["provider_session_ref"])
        if (resolved.session_id != body["session_id"] or resolved.binding.thread_id != thread
                or resolved.binding.conversation_id != session["conversation"]["id"]
                or session.get("case", {}).get("id") != resolved.binding.case_id):
            raise PermissionError
        if self.environment == "PRODUCTION" and resolved.tier is not VerificationTier.REAL_MEDIA_CARRIER:
            unavailable()
        transfer = gateway.request_transfer(context.tenant_id, session["provider_session_ref"], destination,
                                            attempt_id=key)
        if not transfer:
            return dict(state="FAILED", attempt_id=key)
        # transfer_id 是 provider 端編號，attempt_id 是 voice_transfer 的主鍵，兩者不可互換。
        return dict(state="REQUESTED", transfer_id=transfer.transfer_id, attempt_id=key)

    def transfer_evidence(self, context, thread, *, case_id, session_id, attempt_id):
        """以原鍵查核。供應商是否受理不明時，在交易外向供應商查詢，補記後重讀，絕不重送。"""
        from connectors.voice_gateway.errors import VoiceGatewayError
        from services.conversations.transfer_evidence import read_transfer_attempt_evidence, read_unlinked_dispatch

        def read():
            with self.transaction(context, thread, "transfer-evidence") as conn:
                ownership.locked_lease(conn, thread, required=False)
                history = text.load_text_thread_state(conn, thread_id=thread)
                if not history["sessions"]:
                    raise PermissionError
                attempt = read_transfer_attempt_evidence(conn, tenant_id=context.tenant_id, thread_id=thread,
                    case_id=case_id, session_id=session_id, transfer_id=attempt_id)
                session = next((s for s in history["sessions"] if s["session"]["id"] == session_id
                                and (s.get("case") or {}).get("id") == case_id), None)
                if (attempt or not session or self.voice is None or not read_unlinked_dispatch(
                        conn, tenant_id=context.tenant_id, session_id=session_id, transfer_id=attempt_id)):
                    return attempt, None
                route = self.voice(conn, context, session)
                if not route or (self.environment == "PRODUCTION" and (not self.provider_allowed or
                        self.provider_allowed(conn, context, "transfer-evidence", route) is not True)):
                    return None, None
                return None, (route[0], session["provider_session_ref"])

        attempt, provider = read()
        if provider:
            gateway, call = provider
            try:
                if gateway.reconcile_transfer(context.tenant_id, call, attempt_id):
                    attempt, _ = read()
            except (PermissionError, VoiceGatewayError):
                pass  # 通話授權已失效或供應商不再持有這通電話，沒有權威結果，維持不明。
        if attempt is None:
            return dict(status=None, connected=False, connected_at=None)
        connected = attempt.connection is not None and attempt.connection.verified
        return dict(status=attempt.status, connected=connected,
            connected_at=attempt.connection.connected_at if connected else None)

    def project(self, conn, context, history, lease, action):
        caps = context.capabilities
        internal = "threads:internal" in caps
        restricted = "threads:restricted" in caps
        audio = restricted and "threads:audio" in caps
        visible = {"traveler_visible"}
        if internal:
            visible.add("internal")
        if restricted:
            visible.add("restricted")
        viewer = ViewerAccess(tenant_id=context.tenant_id, viewer_id=context.actor["actor_id"],
            allowed_visibilities=frozenset(visible), can_view_internal_notes=internal,
            can_view_pii="threads:pii" in caps, can_view_transcript="threads:transcript" in caps,
            can_play_audio=audio, audio_access_purpose=CASE_REVIEW if audio else None,
            expires_at=context.expires_at)
        if self.environment == "PRODUCTION" and not self.evidence:
            unavailable()
        evidence = dict(self.evidence(conn, context, history)) if self.evidence else {}
        from services.conversations.transfer_evidence import read_transfer_connection_evidence
        transfers = conn.execute("""SELECT DISTINCT ON (s.id) t.id::text FROM voice_transfer t
            JOIN channel_session s ON (s.tenant_id,s.voice_id)=(t.tenant_id,t.session_id)
            WHERE s.tenant_id=%s AND s.thread_id=%s AND t.status='CONNECTED'
            ORDER BY s.id, t.updated_at DESC, t.created_at DESC, t.id DESC""",
            (context.tenant_id, history["thread"]["id"])).fetchall()
        evidence["connection_evidences"] = [
            read_transfer_connection_evidence(conn, tenant_id=context.tenant_id, transfer_id=row[0])
            for row in transfers]
        timeline = project_workbench_timeline(history, viewer=viewer, environment=self.environment,
            now=ownership.database_now(conn), lease=lease, **evidence)
        if action == "timeline":
            managed = {"INBOUND_MESSAGE", "AI_RESPONSE", "HUMAN_RESPONSE", "TRANSCRIPT"}
            candidates = [
                e["event_id"] for e in timeline["events"]
                if e.get("content_available") is True and e.get("event_type") in managed
            ]
            if candidates:
                readable = readable_text_events(
                    conn, tenant_id=context.tenant_id, thread_id=history["thread"]["id"],
                    event_ids=candidates, purpose=CASE_REVIEW,
                )
                for event in timeline["events"]:
                    if event.get("content_available") is True and event.get("event_type") in managed:
                        if event["event_id"] not in readable:
                            event["content_available"] = False
            audio_candidates = [
                e["event_id"] for e in timeline["events"]
                if e.get("event_type") == "TRANSCRIPT" and (e.get("audio") or {}).get("playable") is True
            ]
            if audio_candidates:
                readable_audio = readable_audio_events(
                    conn, tenant_id=context.tenant_id, thread_id=history["thread"]["id"],
                    event_ids=audio_candidates, purpose=CASE_REVIEW,
                )
                for event in timeline["events"]:
                    if (event.get("event_type") == "TRANSCRIPT"
                            and (event.get("audio") or {}).get("playable") is True
                            and event["event_id"] not in readable_audio):
                        event["audio"] = {"playable": False, "audio_ref": None, "access_status": "DENIED"}
            return timeline
        if action == "audio":
            return {"sessions": [{"session_id": s["session_id"], "audio": s["audio"]}
                                 for s in timeline["sessions"] if "audio" in s]}
        if action == "citations":
            return {"citations": [dict(event_id=e["event_id"], links=e["evidence_links"])
                                  for e in timeline["events"] if e["evidence_links"]]}
        receipts = [e for e in timeline["events"] if e["event_type"] in {"TOOL_RECEIPT", "DELIVERY"}]
        visible = [e["event_id"] for e in timeline["events"] if e["event_type"] in {"AI_RESPONSE", "HUMAN_RESPONSE"}]
        if visible:
            for reply, kind, payload in conn.execute("""SELECT aggregate_id::text,event_type,payload
                FROM outbox_event WHERE tenant_id=%s AND aggregate_type='CustomerReplyDelivery'
                AND aggregate_id=ANY(%s::uuid[]) AND event_type IN
                ('Conversation.DeliveryAttemptRecorded','Conversation.DeliveryAttemptReconciled')
                ORDER BY aggregate_id,sequence""", (context.tenant_id, visible)):
                receipts.append(dict(reply_event_id=reply, event_type=kind,
                    attempt_id=payload["attempt_id"], status=payload["status"], received_at=payload["received_at"]))
        return {"receipts": receipts}

    def reply(self, conn, context, history, lease, body, key):
        if self.replies is None:
            unavailable()
        cause = next((e for e in history["events"] if e["event_id"] == body["causation_id"]), None)
        if (not cause or cause["event_type"] != "INBOUND_MESSAGE" or not cause["case"]
                or cause["visibility"] != "traveler_visible"):
            raise PermissionError
        if any(e["event_id"] == key for e in history["events"]):
            raise ValueError("duplicate reply")
        self.require_canary(conn, context, history["thread"]["id"], session_id=cause["session"]["id"],
                            case_id=cause["case"]["id"], event_id=key, owner_epoch=body["expected_epoch"])
        route = self.replies(conn, context, cause)
        self.require_provider(conn, context, "reply", route)
        if not conn.execute("""SELECT 1 FROM case_record
                WHERE tenant_id=%s AND id=%s AND owner_revision=%s AND status='OPEN' FOR SHARE""",
                (context.tenant_id, cause["case"]["id"], route.owner_revision)).fetchone():
            raise PermissionError
        now = ownership.database_now(conn)
        # 尚未接手、已換手、epoch 過舊或租約到期是衝突，不是登入者失去範圍。403 會使工作台登出。
        check_lease(lease, tenant_id=context.tenant_id, now=now)
        if (lease["state"], lease["owner_epoch"], lease["owner"]["id"]) != (
                "HUMAN_ACTIVE", body["expected_epoch"], context.actor["actor_id"]):
            raise ValueError("reply requires the current lease")
        result = text.record_text_human_reply_event(
            adapter=route.adapter, thread=history, session_id=cause["session"]["id"],
            event_id=key, causation_id=cause["event_id"], correlation_id=cause["correlation_id"],
            actor_id=context.actor["actor_id"], owner_epoch=body["expected_epoch"],
            owner_lease=lease, owner_revision=route.owner_revision, text=body["text"],
            occurred_at=now, received_at=now, now=now, case_id=cause["case"]["id"],
            content_ref_id=key, recipient_resolver=text.PostgresSessionRecipientResolver(conn), channel_opt_in=route.opt_in)
        outcome = repository.append_event(conn, thread_id=history["thread"]["id"],
            account_id=route.adapter.account_id, expected_revision=history["revision"], event=result.event)
        if outcome != "CREATED":
            raise ValueError("reply conflict")
        # 保存內容與排隊均在本地交易內，不能把事件寫入當作已送達。
        retain_content(conn, policy=self.retain_until, tenant_id=context.tenant_id,
                       thread_id=history["thread"]["id"], event=result.event, text=result.rendered_text)
        route.enqueue(conn, result)
        return dict(event_id=key, status="QUEUED")

    def receive(self, context, thread, provider, payload, signature, timestamp=None):
        from services.conversations.durable import PersistentIdentityResolver
        from services.conversations.ingress import receive_verified_inbound

        if self.channels is None:
            unavailable()
        with self.transaction(context, thread, "inbound") as conn:
            route = self.channels(conn, context, thread, provider)
            self.require_provider(conn, context, "inbound", route)
            if route.account.connector_account_id is None:
                unavailable()
            if route.account.tenant_id != context.tenant_id or route.account.environment != self.environment:
                raise PermissionError
            # 未放行時不寫入也不 ACK，由轉送者保留原事件，開放後以原 source_event_id 重送。
            self.require_canary(conn, context, thread, account_id=route.account.connector_account_id)
            now = ownership.database_now(conn)
        with self.connect() as conn:
            resolver = PersistentIdentityResolver(conn, route.identity_ids)
            if isinstance(route, SignedTextRoute):
                receipt = route.receive(conn, thread=thread, provider=provider, payload=payload,
                    signature=signature, timestamp=timestamp, now=now, resolver=resolver, inbox_id=str(uuid4()),
                    retain_until=self.retain_until)
            else:
                if timestamp is not None:
                    raise InvalidApplicationRequest("此渠道不接受額外時間戳記")
                receipt = receive_verified_inbound(conn, adapter=_Ingress(self, context, thread, route),
                    raw_event=(payload.encode("utf-8"), signature), resolver=resolver, inbox_event_id=str(uuid4()))
        return dict(outcome=receipt.outcome, inbox_event_id=receipt.inbox_event_id)

    def run_turn(self, context, thread, session_id):
        """HTTP 與背景 worker 共用此方法。read 與模型只由可信組裝提供。"""
        if self.turns is None:
            unavailable()

        def transaction():
            return self.transaction(context, thread, "turn")

        with transaction() as conn:
            route = self.turns(conn, context, thread, session_id)
            self.require_provider(conn, context, "turn", route)
        options = dict(route)
        reader = options.pop("read")
        delivery = options.pop("delivery", None)

        def require_open(conn):
            self.require_canary(conn, context, thread, session_id=session_id)

        def read(conn):
            if self.authorize(conn, context, thread, "turn") is not True:
                raise PermissionError
            self.require_provider(conn, context, "turn", route)
            view = reader(conn)
            b = view.binding
            if (b["tenant_id"] != context.tenant_id or b["environment"] != self.environment
                    or b["thread"]["id"] != thread or b["session"]["id"] != session_id):
                raise PermissionError
            if self.canary_open(conn, context, thread, session_id=session_id, case_id=b["case"]["id"],
                                owner_epoch=b["owner_epoch"]):
                return view
            # 停寫後只留原鍵查核。沒有未決收據就不呼叫模型，有則移除可提交的提案。
            if not any(r.read_binding == b and r.result["status"] in ("PENDING", "UNKNOWN", "ACCEPTED")
                       for r in view.receipts):
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "此據點與渠道目前未開放新操作")
            return replace(view, proposals=[])

        quote = options.pop("quote_request", None)
        retrieval = options.pop("knowledge", None)
        if quote or retrieval:
            from services.conversations import knowledge
            from services.execution.travel_tools import ReadTools

            def current():
                with transaction() as conn:
                    _, snapshot, identity = agent._snapshot(conn, read)
                    return snapshot, identity.now

            def quote_request(binding):
                if not quote:
                    unavailable()
                request = quote(binding)
                if request is None:
                    unavailable()
                if self.environment == "PRODUCTION":
                    for connector in (request.price_connector, request.inventory_connector):
                        if not _production_account(connector):
                            unavailable()
                return request

            if retrieval:
                def access():
                    # knowledge.search 會將 OSError（含 PermissionError）降為 UNKNOWN。
                    # 本地授權明確拒絕時，保留 HTTP 的範圍錯誤。
                    try:
                        with retrieval.connector.session.command(retrieval.connector.selected) as ctx:
                            if ctx.tenant != context.tenant_id or ctx.actor != context.actor["actor_id"]:
                                raise PermissionError
                            return knowledge.session_access(ctx, read=read, retrieval=retrieval.connector,
                                                            predicate=retrieval.predicate)
                    except PermissionError as exc:
                        raise _HttpError(403, "SCOPE_DENIED", "目前身分沒有此工作範圍") from exc

                options["read_tool"] = knowledge.read_tools(current=current, quote_request=quote_request,
                    knowledge_access=access, connector=retrieval.connector, judge_evidence=retrieval.judge_evidence)
            else:
                options["read_tool"] = ReadTools(current, quote_request, unavailable, {})

        result = agent.run_turn(transaction=transaction, read=read, **options)
        if "receipt" in result:
            observe_operation_receipt(result)
            return dict(receipt=result["receipt"], status=result["status"])
        if result.get("tool") == "knowledge.search":
            status = result["result"]["status"]
            if status != "FOUND" or not retrieval:
                # 沒有 KnowledgeRoute 就無法寫入引用，不得回報有答案。
                return dict(status="UNKNOWN" if status == "FOUND" else status, tool="knowledge.search")
            with retrieval.connector.session.command(retrieval.connector.selected) as ctx:
                if (ctx.tenant != context.tenant_id or ctx.actor != context.actor["actor_id"]
                        or self.authorize(ctx.conn, context, thread, "turn") is not True):
                    raise PermissionError
                require_open(ctx.conn)
                response = retrieval.response(ctx, result)
                if isinstance(response, text.TextReplyResult):
                    event, rendered_text = response.event, response.rendered_text
                elif isinstance(response, dict):
                    event, rendered_text = response, None
                else:
                    raise TypeError("knowledge response must be a conversation event or TextReplyResult")
                if knowledge.append_response(ctx, read=read, retrieval=retrieval.connector,
                        predicate=retrieval.predicate, turn=result, event=event) != "CREATED":
                    raise ValueError("knowledge response conflict")
                retain_content(ctx.conn, policy=self.retain_until, tenant_id=context.tenant_id,
                               thread_id=thread, event=event, text=rendered_text)
            return dict(status=status, event_id=event["event_id"])
        if delivery is None:
            if result.get("tool") == "quote.lookup":
                return dict(status="QUOTED", quote={k: result["result"][k] for k in (
                    "product_id", "party_size", "total_amount_minor_units", "currency", "expires_at")})
            return {"status": "DRAFT", "tool": result.get("tool")}
        from services.conversations.delivery import submit_customer_reply
        with transaction() as conn:
            current, _, _ = agent._snapshot(conn, read)
            if current.binding != result["binding"]:
                raise PermissionError
            require_open(conn)
            request = dict(delivery(conn, result))
            rendered_text = request.pop("rendered_text", None)
            row = conn.execute("""SELECT envelope FROM conversation_event WHERE tenant_id=%s AND thread_id=%s
                AND session_id=%s AND id=%s AND event_type='AI_RESPONSE'
                AND envelope->>'correlation_id'=%s AND envelope->'identity_grant'->>'id'=%s
                AND envelope->>'owner_epoch'=%s""", (context.tenant_id, thread, session_id,
                request["reply_event_id"], request["correlation_id"], current.binding["identity_grant"]["id"],
                str(current.binding["owner_epoch"]))).fetchone()
            if not row:
                raise PermissionError
            event = json.loads(row[0]) if isinstance(row[0], str) else row[0]
            retain_content(conn, policy=self.retain_until, tenant_id=context.tenant_id,
                           thread_id=thread, event=event, text=rendered_text)
        with self.connect() as conn:
            receipt = submit_customer_reply(conn, binding=current.binding, **request)
        return dict(status=receipt.status, event_id=request["reply_event_id"])


@dataclass(frozen=True)
class _Ingress:
    runtime: ThreadRuntime
    context: object
    thread: str
    route: object

    def verify_signature(self, raw_event):
        return self.route.verify_signature(raw_event)

    def normalize_event(self, verified_event):
        return self.route.normalize_event(verified_event)

    def resolve_channel_account(self, normalized):
        account = self.route.resolve_channel_account(normalized)
        if account != self.route.account:
            raise PermissionError
        return account

    def persist_inbound(self, conn, *, normalized, account, resolver, inbox_event_id):
        from services.conversations.inbound import receive_inbound_message
        if (repository.scope(conn) != (account.tenant_id, account.environment)
                or self.runtime.authorize(conn, self.context, self.thread, "inbound") is not True):
            raise PermissionError
        self.runtime.require_provider(conn, self.context, "inbound", self.route)
        event = self.route.event(conn, normalized)
        message = normalized.message
        if (event["occurred_at"] != normalized.occurred_at or event["received_at"] != normalized.received_at
                or event["case"] != dict(tenant_id=account.tenant_id, id=message.case_id)
                or not conn.execute("""SELECT 1 FROM channel_session
                    WHERE tenant_id=%s AND thread_id=%s AND id=%s AND conversation_id=%s AND account_id=%s""",
                    (account.tenant_id, self.thread, event["session"]["id"], message.conversation_id,
                     account.connector_account_id)).fetchone()):
            raise PermissionError

        def project(receipt):
            outcome = repository.project_inbound_event(conn, thread_id=self.thread,
                account_id=account.connector_account_id, inbox_event_id=receipt.inbox_event_id,
                raw_hash=normalized.raw_hash, event=event)
            if outcome != "CREATED":
                raise RuntimeError("canonical inbound projection already exists")
            if normalized.retention == "RETAINED" and event["event_type"] == "TRANSCRIPT":
                retain_content(conn, policy=self.runtime.retain_until, tenant_id=account.tenant_id,
                               thread_id=self.thread, event=event, text=message.text,
                               recording=self.runtime.recording_source, media=normalized.media_references,
                               environment=account.environment)

        return receive_inbound_message(conn, resolver=resolver, message=message, inbox_event_id=inbox_event_id,
            connector_account_id=account.connector_account_id, environment=account.environment,
            producer=account.producer, raw_hash=normalized.raw_hash, raw_payload=normalized.raw_payload,
            processed_at=ownership.database_now(conn), before_processed=project)

    def acknowledge_provider(self, receipt):
        self.route.acknowledge_provider(receipt)


def _production_account(connector):
    environment = getattr(getattr(connector, "account", None), "environment", None)
    return isinstance(environment, str) and environment.upper() == "PRODUCTION"


def create_application(*, sessions, repository, connector, threads, source_reader=None, ai_owner=None,
                       organization_id=None, onboarding=None, onboarding_dispatcher=None,
                       onboarding_terms=None, member_login=None, operation_policies=None,
                       environment="PRODUCTION",
                       traveler_binding=None, traveler_brands=None, mock_traveler_authorization=None,
                       booking_source=None, refund_source=None, reporting=None,
                       complaint_deadline=None, traveler_verifier=None, traveler_attachments=None,
                       mock_workspace=None, inbound_event=None):
    """沿用同一應用入口。預設要求受管登入，只有明確的隔離環境才能載入合成依賴。"""
    from collections.abc import Mapping
    from functools import partial
    from services.workbench.service import WorkbenchService
    from .recovery import ManagedWorkbench
    from services.workbench.repository import PostgresWorkbenchRepository
    from . import complaints
    from .booking import Booking
    from .refunds import Refunds
    from .store import StoreServices
    from .traveler import (
        AFTERCARE_READ, CONTACT_HUMAN, CONTACT_MESSAGE, CONTACT_READ, CONTACT_VERIFY,
        TravelerWork, project_work,
    )
    from .workspace import Workspace

    if (not isinstance(repository, PostgresWorkbenchRepository) or not repository._actor_id
            or not connector or not callable(getattr(sessions, "resolve", None))):
        raise ValueError("需要正式登入與對話授權")
    booking = refunds = None
    if environment == "MOCK":
        import os
        from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
        from .__main__ import require_non_production_environment

        require_non_production_environment(os.environ, environment=environment, provider_mode="offline",
                                           bind_host="127.0.0.1")
        if (not isinstance(sessions, StaticSessionResolver) or not isinstance(connector, OtaDelayedPublicationMock)
                or _production_account(connector)
                or (threads is not None and getattr(threads, "environment", None) != "MOCK")):
            raise ValueError("隔離組裝需要合成登入與測試依賴")
        if mock_workspace is not None:
            from .channels import OfflineWorkspace
            if (not isinstance(mock_workspace, OfflineWorkspace) or mock_workspace.repository is not repository
                    or mock_workspace.store["store"] != getattr(connector.account, "tenant_id", None)
                    or any(dep is not None for dep in (threads, traveler_binding, inbound_event))):
                raise ValueError("隔離據點不能混用受管對話、身分或其他收件來源")
            booking, refunds = mock_workspace.booking, mock_workspace.refunds
    elif (environment != "PRODUCTION" or isinstance(sessions, StaticSessionResolver)
          or not _production_account(connector) or getattr(threads, "environment", None) != "PRODUCTION"
          or not callable(getattr(threads, "authorize", None)) or not callable(getattr(threads, "provider_allowed", None))
          or any(dep is not None for dep in (mock_workspace, inbound_event, mock_traveler_authorization))):
        raise ValueError("需要正式登入與對話授權")

    refund_review = None
    if booking_source is not None or refund_source is not None:
        if (not callable(traveler_binding) or not threads or not callable(threads.authorize)
                or mock_traveler_authorization is not None):
            raise ValueError("訂退需要受管來源、對話與逐次核對的旅客目錄")
        if booking_source is not None:
            booking = Booking(repository, threads, booking_source, partial(traveler_binding, purpose="BOOK"))
        if refund_source is not None:
            refunds = Refunds(repository, threads, refund_source, partial(traveler_binding, purpose="REFUND"))
            refund_review = refunds.for_order
    traveler_capabilities = {"traveler:work:read"}
    if booking is not None:
        traveler_capabilities.add("traveler:booking:confirm")
    if refunds is not None:
        traveler_capabilities.add("traveler:refund:confirm")

    traveler_work = None
    if complaint_deadline is not None and (not callable(complaint_deadline) or not traveler_binding or not threads):
        raise ValueError("客訴跟催須有受管身分、渠道及時限來源")
    if traveler_verifier is not None and (not callable(traveler_verifier) or not traveler_binding or not threads):
        raise ValueError("旅客驗身須有受管身分目錄及對話授權")
    if traveler_attachments is not None and (
        not traveler_binding or not threads
        or not callable(getattr(traveler_attachments, "list_available", None))
        or not callable(getattr(traveler_attachments, "resolve", None))
    ):
        raise ValueError("旅客補件須有受管附件來源、身分目錄及對話授權")
    if traveler_brands is not None and (not traveler_binding or not threads or not isinstance(traveler_brands, Mapping)
            or any(not isinstance(label, str) or not label.strip() or len(label) > 120
                   for label in traveler_brands.values())):
        raise ValueError("公開品牌須依據點配置，並具備受管旅客目錄和對話授權")
    if traveler_binding is not None:
        if not callable(traveler_binding) or mock_traveler_authorization is not None:
            raise ValueError("旅客工作需要單一授權目錄")
        if threads is not None:
            traveler_capabilities.update({CONTACT_READ, CONTACT_HUMAN, CONTACT_MESSAGE,
                                          AFTERCARE_READ, complaints.READ, complaints.REOPEN})
            if traveler_verifier is not None:
                traveler_capabilities.add(CONTACT_VERIFY)
        traveler_work = TravelerWork(repository, traveler_binding, environment, threads, traveler_brands or {},
                                     refund_review=refund_review, complaint_deadline=complaint_deadline,
                                     verifier=traveler_verifier, attachment_source=traveler_attachments)
    elif mock_traveler_authorization is not None:
        if not callable(mock_traveler_authorization):
            raise ValueError("隔離旅客授權必須可查核")
        traveler_work = partial(project_work, repository, mock_traveler_authorization)

    store = None
    if member_login is not None and not callable(member_login):
        raise ValueError("據點成員須使用受管登入目錄")
    if onboarding_terms is not None and not callable(onboarding_terms):
        raise ValueError("商家補充須使用受管授權來源")
    if operation_policies is not None and not isinstance(operation_policies, Mapping):
        raise ValueError("操作政策須依據點、帳號、環境及操作設定")
    if any(item is not None for item in (onboarding, onboarding_dispatcher, onboarding_terms,
                                         organization_id, reporting, member_login, operation_policies)):
        if not organization_id:
            raise ValueError("導入需要組織與導入服務")
        store = StoreServices(repository, organization_id, onboarding, reporting,
                              environment=environment, source_dispatcher=onboarding_dispatcher,
                              selected_store=getattr(sessions, "selected_store", None),
                              threads=threads, member_login=member_login,
                              operation_policies=operation_policies,
                              booking=booking if booking_source is not None else None,
                              refunds=refunds if refund_source is not None else None,
                              onboarding_terms=onboarding_terms)

    class BoundSessions:
        def __init__(self):
            self.store_choices = getattr(sessions, "store_choices", None)
            self.select_store = getattr(sessions, "select_store", None)

        def resolve(self, authorization):
            context = sessions.resolve(authorization)
            if context is None:
                return None
            if context.expires_at is not None:
                try:
                    if _time(context.expires_at) <= datetime.now(timezone.utc):
                        return None
                except (TypeError, ValueError):
                    return None
            if context.subject_kind == "TRAVELER":
                # 旅客不能借用據點成員的操作權。投影逐次以當前 session 查核工作和原單。
                if (traveler_binding is None or not context.session_id or context.actor["actor_kind"] != "CUSTOMER"
                        or not context.capabilities or not context.capabilities <= traveler_capabilities):
                    raise PermissionError
            elif context.actor["actor_id"] != repository._actor_id or "journeys:offline" in context.capabilities:
                raise PermissionError
            return context

    def ordinary_publication(tenant, task):
        # 取得一般 worker 的租約前，依它剛重讀的分項再驗一次。分類後新增的排程也不能落入一般途徑。
        if (task["tenant_id"] != tenant or task["kind"] != "ACTION" or task["operation"] != "publication.update"
                or "publication_id" in task["request_snapshot"]):
            raise PermissionError
        return connector

    workspace = mock_workspace if mock_workspace is not None else Workspace(repository, threads, environment)
    workbench = (ManagedWorkbench(repository, connector, store=store, threads=threads,
                                  connector_resolver=ordinary_publication) if store and threads
                 else WorkbenchService(repository, connector, store=store, threads=threads))
    return Application(sessions=BoundSessions() if environment == "PRODUCTION" else sessions,
                       workbench=workbench,
                       threads=threads,
                       source_reader=source_reader, ai_owner=ai_owner,
                       onboarding_command=store.onboard if store else None,
                       traveler_work=traveler_work, booking=booking, refunds=refunds,
                       store=store,
                       workspace=workspace, inbound_event=inbound_event)
