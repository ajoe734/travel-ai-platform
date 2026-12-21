"""共用對話入口。路由、授權與內容保存由部署端的可信目錄逐次解析。"""
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

from db.repository import conversation_repository as repository, full_v1
from services.conversations import agent, ownership, text
from services.conversations.timeline_projection import ViewerAccess, project_workbench_timeline
from services.voice.errors import VoiceError
from .http import Application, InvalidApplicationRequest, StaticSessionResolver, _HttpError


_READS = {"timeline", "audio", "citations", "receipts"}
_COMMANDS = {
    "claim": {"expected_epoch"}, "release": {"expected_epoch"},
    "reply": {"expected_epoch", "causation_id", "text"},
    "transfer": {"session_id"}, "turn": {"session_id"},
    "inbound": {"provider", "payload", "signature"},
}


def unavailable():
    raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未配置有效的對話服務或渠道帳號")


def dispatch(runtime, context, method, thread, action, body, key):
    if not ((method == "GET" and action in _READS) or
            (method == "POST" and action in _COMMANDS)):
        raise _HttpError(404, "RESOURCE_NOT_FOUND", "未知對話操作")
    if context.actor["actor_kind"] != "EMPLOYEE":
        raise PermissionError
    if runtime is None:
        unavailable()
    if method == "POST":
        if set(body) != _COMMANDS[action] or any(
                type(v) is not str or not v.strip() for k, v in body.items() if k != "expected_epoch"):
            raise InvalidApplicationRequest("對話命令欄位不符")
        if "expected_epoch" in body and (type(body["expected_epoch"]) is not int or body["expected_epoch"] < 1):
            raise InvalidApplicationRequest("租約版本無效")
        if action in {"claim", "release", "reply"} and not key:
            raise InvalidApplicationRequest("缺少 Idempotency-Key")
    try:
        for value in [thread] + [body[k] for k in ("session_id", "causation_id") if k in body]:
            if str(UUID(value)) != value:
                raise ValueError
        if action in {"claim", "release", "reply"} and str(UUID(key)) != key:
            raise ValueError
    except ValueError as exc:
        raise InvalidApplicationRequest("需要標準 UUID") from exc
    try:
        if action == "inbound":
            result = runtime.receive(context, thread, **body)
            return (409 if result["outcome"] == "CONFLICT" else 202), result
        if action == "turn":
            return 200, runtime.run_turn(context, thread, **body)
        return 200, runtime.workbench(context, thread, action, body, key)
    except (ValueError, VoiceError) as exc:
        raise _HttpError(409, "THREAD_CONFLICT", "對話狀態或證據不符，請重新讀取") from exc
    except OSError as exc:
        raise _HttpError(503, "CHANNEL_UNAVAILABLE", "渠道暫時不可用，請先查核收據") from exc


@dataclass(frozen=True)
class ThreadRuntime:
    connect: object
    authorize: object
    environment: str
    channels: object = None
    evidence: object = None
    claims: object = None
    replies: object = None
    voice: object = None
    turns: object = None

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
        with self.transaction(context, thread, action) as conn:
            lease = ownership.locked_lease(conn, thread, required=action in {"claim", "release", "reply"})
            history = text.load_text_thread_state(conn, thread_id=thread)
            if not history["sessions"]:
                raise PermissionError
            if action in _READS:
                return self.project(conn, context, history, lease, action)
            if action in {"claim", "release"}:
                actor = dict(tenant_id=context.tenant_id, id=context.actor["actor_id"])
                event = ownership.LeaseEvent(event_id=key, thread=history["thread"],
                    expected_epoch=body["expected_epoch"], actor=actor, attempt=lease["handoff_attempt"],
                    kind="CLAIM" if action == "claim" else "RETURN")
                reader = None
                if action == "claim":
                    if self.claims is None:
                        unavailable()
                    from dataclasses import replace
                    source, accepted, connected, reader = self.claims(conn, context, event)
                    event = replace(event, source=source, accepted_evidence=accepted, connected_evidence=connected)
                result = ownership.apply_thread_event(conn, event, read_evidence=reader)
                return dict(state=result["state"], owner_epoch=result["owner_epoch"])
            if action == "reply":
                return self.reply(conn, context, history, lease, body, key)
            if action != "transfer" or self.voice is None:
                unavailable()
            session = next((s for s in history["sessions"] if s["session"]["id"] == body["session_id"]), None)
            if not session or session["status"] != "ACTIVE" or not any(
                    c["conversation"] == session["conversation"] and c["channel_type"] == "VOICE"
                    for c in history["conversations"]):
                raise PermissionError
            gateway, destination = self.voice(conn, context, session)
        transfer = gateway.request_transfer(context.tenant_id, session["provider_session_ref"], destination)
        return dict(state="REQUESTED", transfer_id=transfer.transfer_id) if transfer else dict(state="FAILED")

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
        viewer = ViewerAccess(context.tenant_id, context.actor["actor_id"],
            allowed_visibilities=frozenset(visible), can_view_internal_notes=internal,
            can_view_pii="threads:pii" in caps, can_view_transcript="threads:transcript" in caps,
            can_play_audio=audio, audio_access_purpose="SUPPORT" if audio else None,
            expires_at=context.expires_at)
        evidence = self.evidence(conn, context, history) if self.evidence else {}
        timeline = project_workbench_timeline(history, viewer=viewer, environment=self.environment,
            now=ownership.database_now(conn), lease=lease, **evidence)
        if action == "timeline":
            return timeline
        if action == "audio":
            return {"sessions": [{"session_id": s["session_id"], "audio": s["audio"]}
                                 for s in timeline["sessions"] if "audio" in s]}
        if action == "citations":
            return {"citations": [dict(event_id=e["event_id"], links=e["evidence_links"])
                                  for e in timeline["events"] if e["evidence_links"]]}
        return {"receipts": [e for e in timeline["events"] if e["event_type"] in {"TOOL_RECEIPT", "DELIVERY"}]}
