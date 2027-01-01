"""隔離渠道。伺服器指定測試旅客、原對話與據點，不接受身分、付款或同意宣告。"""
from uuid import uuid4

from db.repository import work_repository
from services.aftercare.complaints import Complaints
from services.conversations.durable import PersistentIdentityResolver
from services.conversations.identity_resolution import Message, Subject
from services.conversations.inbound import receive_inbound_message
from services.voice.media import MediaPolicy
from services.voice.service import VoiceService
from services.voice.errors import VoiceError
from services.billing.results import digest
from services.workbench.errors import WorkNotFoundError
from . import journey
from .booking import Booking
from .http import InvalidApplicationRequest, _require_work_id, require_store_session
from .refunds import Refunds
from .runtime import identity
from .workspace import Workspace


class IntakeAuthority:
    def __init__(self, context, case):
        self.context, self.case = context, case

    def permits(self, conn, actor, purpose, resource):
        return (purpose == "INTAKE" and resource == self.case and actor == self.context.actor
                and self.context.subject_kind == "MERCHANT_USER" and "workbench:write" in self.context.capabilities)


class OfflineWorkspace(Workspace):
    """僅隔離據點使用同一組商家、工作與訂退來源，沒有受管對話授權。"""

    def __init__(self, repository, store, url, currency):
        super().__init__(repository, None, "MOCK")
        self.store = store
        self.booking = Booking.development(repository, url, store, currency)
        self.refunds = Refunds.development(repository, url, store)

    def work_trace(self, context, work_id):
        if context.tenant_id != self.store["store"] or "journeys:offline" not in context.capabilities:
            raise PermissionError
        _require_work_id(work_id)
        with self._session(context) as conn:
            return journey.trace(conn, context.tenant_id, work_id)

    def apply(self, context, work_id, action, body, key):
        tenant, case = self.store["store"], self.store["case"]
        if context.tenant_id != tenant:
            raise PermissionError
        _require_work_id(work_id)
        with self.repository.short_tx(tenant) as conn:
            # 重播也先核對原據點、在職權限及原案，不以舊收據作授權。
            require_store_session(conn, context, self.repository, "MOCK", development=True)
            if work_id != self.store["work"]:
                raise WorkNotFoundError("非合成行程")
            fields = {"call": set(), "end": {"session_id"}, "text": {"message"},
                      "complain": {"message", "category", "expectation"}}
            if action not in fields or set(body) != fields[action] or any(
                    not isinstance(v, str) or not v.strip() or len(v) > 4000 for v in body.values()):
                raise InvalidApplicationRequest("渠道命令內容不符")
            *_, now = journey._open(conn, tenant, work_id, case)
            binding, digest_value, prior = journey._request(
                conn, tenant, context.actor["actor_id"], "dev.journey." + action, work_id, body, key)
            if prior:
                return prior
            result = _receive(conn, self.store, context, action, body, key, now)
            work_repository.append_work_event(conn, tenant_id=tenant, work_id=work_id,
                event_type="journey." + action, schema_version="1.0", payload=result,
                occurred_at=now.isoformat(), correlation_id=case)
            return journey._save(conn, binding, digest_value, dict(result, work_id=work_id, case_id=case))


def _receive(conn, store, context, action, body, key, now):
    tenant, case = store["store"], store["case"]
    ids = identity(store)
    subject = Subject(tenant, "DIRECT", ids.subject_id)
    resolver = PersistentIdentityResolver(conn, lambda who: ids if who == subject else None)
    if action in ("text", "call") and not resolver.current_view(subject, case):
        raise PermissionError
    if action == "text":
        message = Message(subject, key, ids.conversation_id, "合成旅客", body["message"], case)
        raw = dict(source=body, receipt=dict(tenant_id=tenant, channel=subject.channel,
                   subject_id=subject.subject_id, source_event_id=key, conversation_id=ids.conversation_id,
                   case_id=case))
        receipt = receive_inbound_message(
            conn, resolver=resolver, message=message, inbox_event_id=str(uuid4()),
            connector_account_id=ids.channel_identity_id, environment="MOCK", producer="offline.direct",
            raw_hash=digest(raw), raw_payload=raw, processed_at=now.isoformat())
        if not receipt.continuation:
            raise InvalidApplicationRequest("未取得原案續接")
        result = dict(inbox_id=receipt.inbox_event_id, conversation_id=ids.conversation_id, status=receipt.outcome)
    elif action == "complain":
        cid = Complaints(IntakeAuthority(context, case)).intake(
            conn, actor=dict(context.actor), case_id=case, complaint_id=str(uuid4()),
            claim=body["message"], category=body["category"], expectation=body["expectation"], source="TEXT")
        result = dict(complaint_id=cid, status="OPEN")
    else:
        voice = VoiceService(media_policy_lookup=lambda t, c: MediaPolicy(live=(t, c) == (tenant, case)))
        try:
            if action == "call":
                session = voice.create_session(conn, tenant_id=tenant, case_id=case, transport="SIP_TEST",
                    provider_session_ref="offline:" + key, recording_policy={}, recording_notice_given=False)
                session = voice.start_session(conn, tenant_id=tenant, session_id=session["id"])
            else:
                if not conn.execute("""SELECT 1 FROM voice_session WHERE tenant_id=%s AND case_id=%s
                                      AND id::text=%s AND transport='SIP_TEST'""",
                                    (tenant, case, body["session_id"])).fetchone():
                    raise PermissionError
                session = voice.disconnect_session(conn, tenant_id=tenant, session_id=body["session_id"])
        except VoiceError as exc:
            raise InvalidApplicationRequest(exc.code) from exc
        result = dict(session_id=session["id"], status=session["status"])
    return result
