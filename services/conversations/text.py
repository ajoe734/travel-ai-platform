"""文字渠道與共用 ``ConversationThread``／``ResponseDelivery`` 的無狀態編排層。

本模組沿用既有邊界：
- ``connectors.messaging.text``：已驗證封套、帳號能力、OTA 缺件阻擋與映射；
- ``specs.full_v1.shared.validation``：完整主線重播與附掛驗證（1.0／1.1）；
- ``specs.full_v1.shared.thread_scope``：``OwnerLease`` 狀態與世代核對；
- ``services.conversations.identity_resolution``：身分與案件可見性判定（唯讀 ``resolve``）；
- ``services.conversations.outbound``：對客文字重建與接手／撤權重判（``prepare_reply``）。

本模組不建立資料庫 inbox、不簽署 webhook、不執行交易 mutation，也不保存文字專用對話狀態。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from typing import Any, Literal

from connectors.messaging.text import (
    CAPABILITY_OUTBOUND,
    ENVIRONMENTS,
    RETENTIONS,
    SESSION_STATUSES,
    ChannelOptIn,
    ChannelOptInError,
    EnvelopeValidationError,
    InboundCapture,
    ReadReceiptEvidence,
    ReadReceiptReplay,
    ReplayConflictError,
    ScopeMismatchError,
    TextChannelAdapter,
    VerifiedDeliveryReceiptEnvelope,
    VerifiedExternalConversationCloseEnvelope,
    VerifiedInboundTextEnvelope,
    _UUID_RE,
    _canonical_hash,
    _require_nonblank,
    _require_nonneg_int,
    _require_pos_int,
    _require_retention_ref,
    _require_timestamp,
    _require_uuid,
    _tenant_ref,
    check_channel_opt_in,
    ensure_supported_text_channel,
)
from connectors.types import SideEffect
from services.conversations.handoff import AiOutput
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject
from services.conversations.outbound import OrderTerms, ReplyAccess, ScaleLookup, prepare_reply
from specs.full_v1.shared.thread_scope import check_lease, check_proposal
from specs.full_v1.shared.validation import validate


_NEXT_ACTION_BY_STATUS: dict[str, str] = {
    "QUEUED": "WAIT",
    "ACCEPTED": "WAIT",
    "UNKNOWN": "RECONCILE",
    "FAILED": "CHECK_RESEND_POLICY",
    "DELIVERED": "NONE",
}

_CANONICAL_COMPARE_FIELDS = (
    "event_type",
    "session",
    "case",
    "occurred_at",
    "causation_id",
    "actor",
    "visibility",
    "content_ref",
    "content_hash",
    "retention",
    "producer",
    "source_event_id",
    "evidence_links",
    "delivery",
    "identity_grant",
    "consent",
)


class ReplyAuthorizationError(PermissionError):
    """對客回覆或人工回覆未通過接手租約、身分可見性或輸出授權核對。"""


@dataclass(frozen=True)
class TextThreadBinding:
    """服務端提供的可信主線、會話與來源引用綁定。"""

    tenant_id: str
    environment: str
    thread_id: str
    conversation_id: str
    session_id: str
    actor_id: str
    correlation_id: str
    case_id: str | None = None
    session_status: str = "ACTIVE"
    source_id: str | None = None
    scope_id: str | None = None
    evidence_ref_id: str | None = None
    identity_grant_id: str | None = None
    consent_id: str | None = None

    def __post_init__(self) -> None:
        _require_uuid(self.tenant_id, "binding.tenant_id")
        _require_nonblank(self.environment, "binding.environment")
        _require_uuid(self.thread_id, "binding.thread_id")
        _require_uuid(self.conversation_id, "binding.conversation_id")
        _require_uuid(self.session_id, "binding.session_id")
        _require_uuid(self.actor_id, "binding.actor_id")
        _require_uuid(self.correlation_id, "binding.correlation_id")
        if self.case_id is not None:
            _require_uuid(self.case_id, "binding.case_id")
        if type(self.session_status) is not str or self.session_status not in SESSION_STATUSES:
            raise EnvelopeValidationError(f"unsupported session_status: {self.session_status!r}")
        for field in ("source_id", "scope_id", "evidence_ref_id", "identity_grant_id", "consent_id"):
            value = getattr(self, field)
            if value is not None:
                _require_uuid(value, f"binding.{field}")


@dataclass(frozen=True)
class SessionRecipientQuery:
    """由已驗證的目標主線、會話與帳號範圍推導之服務端收件人查詢鍵。"""

    tenant_id: str
    account_id: str
    environment: str
    channel_type: str
    thread_id: str
    conversation_id: str
    session_id: str
    external_conversation_ref: str
    provider_session_ref: str
    external_inbox_ref: str | None = None

    def __post_init__(self) -> None:
        normalized_channel = ensure_supported_text_channel(self.channel_type)
        if self.channel_type != normalized_channel:
            object.__setattr__(self, "channel_type", normalized_channel)
        _require_uuid(self.tenant_id, "recipient_query.tenant_id")
        _require_uuid(self.account_id, "recipient_query.account_id")
        if type(self.environment) is not str or self.environment not in ENVIRONMENTS:
            raise EnvelopeValidationError(f"unsupported environment: {self.environment!r}")
        _require_uuid(self.thread_id, "recipient_query.thread_id")
        _require_uuid(self.conversation_id, "recipient_query.conversation_id")
        _require_uuid(self.session_id, "recipient_query.session_id")
        _require_nonblank(self.external_conversation_ref, "recipient_query.external_conversation_ref")
        _require_nonblank(self.provider_session_ref, "recipient_query.provider_session_ref")
        if self.external_inbox_ref is not None:
            _require_nonblank(self.external_inbox_ref, "recipient_query.external_inbox_ref")


@dataclass(frozen=True)
class TextSessionRecipient:
    """可信服務端保存的目標 ``session``／``conversation`` 實際收件人綁定。"""

    tenant_id: str
    account_id: str
    environment: str
    channel_type: str
    thread_id: str
    conversation_id: str
    session_id: str
    external_conversation_ref: str
    provider_session_ref: str
    subject: Subject
    external_inbox_ref: str | None = None
    revoked_at: str | None = None

    def __post_init__(self) -> None:
        normalized_channel = ensure_supported_text_channel(self.channel_type)
        if self.channel_type != normalized_channel:
            object.__setattr__(self, "channel_type", normalized_channel)
        _require_uuid(self.tenant_id, "recipient.tenant_id")
        _require_uuid(self.account_id, "recipient.account_id")
        if type(self.environment) is not str or self.environment not in ENVIRONMENTS:
            raise EnvelopeValidationError(f"unsupported environment: {self.environment!r}")
        _require_uuid(self.thread_id, "recipient.thread_id")
        _require_uuid(self.conversation_id, "recipient.conversation_id")
        _require_uuid(self.session_id, "recipient.session_id")
        _require_nonblank(self.external_conversation_ref, "recipient.external_conversation_ref")
        _require_nonblank(self.provider_session_ref, "recipient.provider_session_ref")
        if self.external_inbox_ref is not None:
            _require_nonblank(self.external_inbox_ref, "recipient.external_inbox_ref")
        if not isinstance(self.subject, Subject):
            raise EnvelopeValidationError("recipient.subject must be a trusted Subject")
        expected_scope = f"{normalized_channel}:{self.account_id}:{self.environment}"
        if self.subject.tenant_id != self.tenant_id or self.subject.channel != expected_scope:
            raise ScopeMismatchError("recipient.subject does not match recipient scope")
        if self.revoked_at is not None:
            _require_timestamp(self.revoked_at, "recipient.revoked_at")

    @property
    def binding_key(self) -> tuple[str, str, str, str, str, str, str]:
        return (
            self.tenant_id,
            self.account_id,
            self.environment,
            self.channel_type,
            self.thread_id,
            self.conversation_id,
            self.session_id,
        )


SessionRecipientResolver = Callable[[SessionRecipientQuery], TextSessionRecipient | None]


class TextSessionRecipientDirectory:
    """記憶體／無狀態服務端收件人綁定目錄，防覆寫、防跨 session 混用、防復活已撤銷綁定。"""

    def __init__(self) -> None:
        self._bindings: dict[tuple[str, str, str, str, str, str, str], TextSessionRecipient] = {}

    def bind(self, recipient: TextSessionRecipient) -> TextSessionRecipient:
        if not isinstance(recipient, TextSessionRecipient):
            raise EnvelopeValidationError("recipient must be a TextSessionRecipient")
        key = recipient.binding_key
        existing = self._bindings.get(key)
        if existing is not None:
            if existing.revoked_at is not None:
                raise ReplyAuthorizationError(
                    f"session recipient binding for {recipient.session_id!r} has been revoked"
                )
            if existing == recipient:
                return existing
            raise ScopeMismatchError(
                "session already bound to a different recipient or channel ref"
            )
        self._bindings[key] = recipient
        return recipient

    def bind_inbound(
        self,
        *,
        adapter: TextChannelAdapter,
        envelope: VerifiedInboundTextEnvelope,
        binding: TextThreadBinding,
    ) -> TextSessionRecipient:
        adapter._check_envelope_scope(envelope)
        if binding.tenant_id != adapter.tenant_id or binding.environment != adapter.environment:
            raise ScopeMismatchError("binding tenant_id or environment does not match adapter")
        recipient = TextSessionRecipient(
            tenant_id=adapter.tenant_id,
            account_id=adapter.account_id,
            environment=adapter.environment,
            channel_type=adapter.channel_type,
            thread_id=binding.thread_id,
            conversation_id=binding.conversation_id,
            session_id=binding.session_id,
            external_conversation_ref=envelope.external_conversation_ref,
            provider_session_ref=envelope.provider_session_ref,
            subject=Subject(adapter.tenant_id, adapter.channel_scope_id, envelope.external_actor_ref),
            external_inbox_ref=adapter.external_inbox_ref,
        )
        return self.bind(recipient)

    def revoke(
        self,
        *,
        tenant_id: str,
        account_id: str,
        environment: str,
        channel_type: str,
        thread_id: str,
        conversation_id: str,
        session_id: str,
        revoked_at: str,
    ) -> TextSessionRecipient:
        normalized_channel = ensure_supported_text_channel(channel_type)
        _require_timestamp(revoked_at, "revoked_at")
        key = (
            tenant_id,
            account_id,
            environment,
            normalized_channel,
            thread_id,
            conversation_id,
            session_id,
        )
        existing = self._bindings.get(key)
        if existing is None:
            raise ScopeMismatchError(
                f"no session recipient binding found for session {session_id!r}"
            )
        revoked = TextSessionRecipient(
            tenant_id=existing.tenant_id,
            account_id=existing.account_id,
            environment=existing.environment,
            channel_type=existing.channel_type,
            thread_id=existing.thread_id,
            conversation_id=existing.conversation_id,
            session_id=existing.session_id,
            external_conversation_ref=existing.external_conversation_ref,
            provider_session_ref=existing.provider_session_ref,
            subject=existing.subject,
            external_inbox_ref=existing.external_inbox_ref,
            revoked_at=revoked_at,
        )
        self._bindings[key] = revoked
        return revoked

    def resolve(self, query: SessionRecipientQuery) -> TextSessionRecipient | None:
        if not isinstance(query, SessionRecipientQuery):
            raise EnvelopeValidationError("query must be a SessionRecipientQuery")
        key = (
            query.tenant_id,
            query.account_id,
            query.environment,
            query.channel_type,
            query.thread_id,
            query.conversation_id,
            query.session_id,
        )
        existing = self._bindings.get(key)
        if existing is None:
            return None
        if (
            existing.external_conversation_ref != query.external_conversation_ref
            or existing.provider_session_ref != query.provider_session_ref
            or existing.external_inbox_ref != query.external_inbox_ref
        ):
            return None
        return existing

    def __call__(self, query: SessionRecipientQuery) -> TextSessionRecipient | None:
        return self.resolve(query)


class PostgresSessionRecipientResolver:
    """從真實 PG RLS 資料表查詢目標 ``session``／``conversation`` 的已驗簽入站收件人。"""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __call__(self, query: SessionRecipientQuery) -> TextSessionRecipient | None:
        if not isinstance(query, SessionRecipientQuery):
            raise EnvelopeValidationError("query must be a SessionRecipientQuery")
        channel_scope = f"{query.channel_type}:{query.account_id}:{query.environment}"
        rows = list(
            self._conn.execute(
                """SELECT DISTINCT i.raw_payload->'receipt'->>'subject_id'
                     FROM conversation_event e
                     JOIN channel_session s
                       ON (s.tenant_id, s.id, s.thread_id, s.conversation_id, s.account_id)
                        = (e.tenant_id, e.session_id, e.thread_id, e.conversation_id, e.account_id)
                     JOIN channel_conversation c
                       ON (c.tenant_id, c.id, c.thread_id, c.account_id, c.channel)
                        = (s.tenant_id, s.conversation_id, s.thread_id, s.account_id, s.channel)
                     JOIN inbox_event i
                       ON (i.tenant_id, i.id) = (e.tenant_id, e.inbox_id)
                    WHERE e.tenant_id = %s
                      AND e.thread_id = %s
                      AND e.conversation_id = %s
                      AND e.session_id = %s
                      AND e.account_id = %s
                      AND e.event_type = 'INBOUND_MESSAGE'
                      AND s.channel = %s
                      AND s.provider_ref = %s
                      AND c.external_ref = %s
                      AND i.connector_account_id = %s
                      AND i.environment = %s
                      AND i.processing_status = 'PROCESSED'
                      AND i.raw_payload->'receipt'->>'tenant_id' = %s
                      AND i.raw_payload->'receipt'->>'channel' = %s
                      AND i.raw_payload->'receipt'->>'conversation_id' = %s
                      AND (i.raw_payload->>'external_inbox_ref') IS NOT DISTINCT FROM %s""",
                (
                    query.tenant_id,
                    query.thread_id,
                    query.conversation_id,
                    query.session_id,
                    query.account_id,
                    query.channel_type,
                    query.provider_session_ref,
                    query.external_conversation_ref,
                    query.account_id,
                    query.environment,
                    query.tenant_id,
                    channel_scope,
                    query.conversation_id,
                    query.external_inbox_ref,
                ),
            )
        )
        if len(rows) != 1:
            return None
        subject_id = rows[0][0]
        if type(subject_id) is not str or not subject_id.strip():
            return None
        if _UUID_RE.fullmatch(subject_id) is not None:
            latest_link = self._conn.execute(
                """SELECT status FROM identity_link
                    WHERE tenant_id = %s AND conversation_id = %s AND subject_id = %s
                    ORDER BY revision DESC LIMIT 1""",
                (query.tenant_id, query.conversation_id, subject_id),
            ).fetchone()
            if latest_link is not None and latest_link[0] == "REVOKED":
                return None
        return TextSessionRecipient(
            tenant_id=query.tenant_id,
            account_id=query.account_id,
            environment=query.environment,
            channel_type=query.channel_type,
            thread_id=query.thread_id,
            conversation_id=query.conversation_id,
            session_id=query.session_id,
            external_conversation_ref=query.external_conversation_ref,
            provider_session_ref=query.provider_session_ref,
            subject=Subject(query.tenant_id, channel_scope, subject_id),
            external_inbox_ref=query.external_inbox_ref,
        )


def _resolve_verified_session_recipient(
    *,
    resolve_recipient: Any,
    adapter: TextChannelAdapter,
    thread_id: str,
    session: dict[str, Any],
    conversation: dict[str, Any],
    claimed_subject: Subject | None = None,
) -> TextSessionRecipient:
    """透過可信服務端解析器取得目標 ``session``／``conversation`` 的實際收件人並核對範圍。"""
    if not callable(resolve_recipient):
        raise ReplyAuthorizationError(
            "traveler_visible reply requires trusted server-side recipient resolver"
        )
    query = SessionRecipientQuery(
        tenant_id=adapter.tenant_id,
        account_id=adapter.account_id,
        environment=adapter.environment,
        channel_type=adapter.channel_type,
        thread_id=thread_id,
        conversation_id=conversation["conversation"]["id"],
        session_id=session["session"]["id"],
        external_conversation_ref=conversation["external_ref"],
        provider_session_ref=session["provider_session_ref"],
        external_inbox_ref=adapter.external_inbox_ref,
    )
    resolved = resolve_recipient(query)
    if resolved is None:
        raise ReplyAuthorizationError(
            f"missing server-side recipient binding for session {query.session_id!r}"
        )
    if not isinstance(resolved, TextSessionRecipient):
        raise EnvelopeValidationError(
            "recipient resolver must return TextSessionRecipient or None"
        )
    if resolved.revoked_at is not None:
        raise ReplyAuthorizationError(
            f"recipient binding for session {query.session_id!r} has been revoked"
        )
    if (
        resolved.tenant_id != query.tenant_id
        or resolved.account_id != query.account_id
        or resolved.environment != query.environment
        or resolved.channel_type != query.channel_type
        or resolved.thread_id != query.thread_id
        or resolved.conversation_id != query.conversation_id
        or resolved.session_id != query.session_id
        or resolved.external_conversation_ref != query.external_conversation_ref
        or resolved.provider_session_ref != query.provider_session_ref
        or resolved.external_inbox_ref != query.external_inbox_ref
        or resolved.subject.tenant_id != adapter.tenant_id
        or resolved.subject.channel != adapter.channel_scope_id
    ):
        raise ScopeMismatchError(
            "resolved session recipient does not match target session/conversation scope"
        )
    if claimed_subject is not None:
        if not isinstance(claimed_subject, Subject):
            raise EnvelopeValidationError("subject must be a trusted Subject")
        if (
            claimed_subject.tenant_id != adapter.tenant_id
            or claimed_subject.channel != adapter.channel_scope_id
            or claimed_subject != resolved.subject
        ):
            raise ScopeMismatchError("subject does not match target session recipient")
    return resolved


@dataclass(frozen=True)
class TextInboundResult:
    """入站文字映射與主線投影結果。"""

    outcome: Literal["CREATED", "DUPLICATE"]
    thread: dict[str, Any]
    event: dict[str, Any]
    capture: InboundCapture
    continuation: CaseView | None
    recipient: TextSessionRecipient | None = None


@dataclass(frozen=True)
class TextReplyResult:
    """AI 或真人回覆寫入共用主線的投影結果。"""

    thread: dict[str, Any]
    event: dict[str, Any]
    rendered_text: str


@dataclass(frozen=True)
class TextDeliveryResult:
    """投遞／已讀回執套用結果。

    ``work_notification_verified`` 固定為 ``False``：單一渠道投遞回執不等於
    ``Work.completion_conditions`` 的通知必送條件已通過驗證。
    """

    outcome: Literal["APPLIED", "DUPLICATE"]
    thread: dict[str, Any]
    event: dict[str, Any] | None
    delivery_status: str
    read_evidence: ReadReceiptEvidence
    reconciliation_required: bool
    can_auto_resend: bool
    next_action: str
    delivery_confirmed: bool
    work_notification_verified: bool = False
    read_replay: ReadReceiptReplay | None = None


def _index_by_ref(rows: list[dict[str, Any]], field: str) -> dict[str, dict[str, Any]]:
    return {row[field]["id"]: row for row in rows}


def _event_source_key(
    thread: dict[str, Any], event: dict[str, Any]
) -> tuple[str, str, str, str, str] | None:
    if "source_event_id" not in event:
        return None
    sessions = _index_by_ref(thread["sessions"], "session")
    conversations = _index_by_ref(thread["conversations"], "conversation")
    session = sessions[event["session"]["id"]]
    conversation = conversations[session["conversation"]["id"]]
    return (
        thread["tenant_id"],
        conversation["account"]["id"],
        thread["environment"],
        event["producer"],
        event["source_event_id"],
    )


def _same_canonical_source_event(
    existing: dict[str, Any], candidate: dict[str, Any]
) -> bool:
    return all(existing.get(field) == candidate.get(field) for field in _CANONICAL_COMPARE_FIELDS)


def _next_channel_sequence(thread: dict[str, Any] | None, session_id: str) -> int:
    if thread is None:
        return 1
    return (
        max(
            (e["channel_sequence"] for e in thread["events"] if e["session"]["id"] == session_id),
            default=0,
        )
        + 1
    )


def _resolve_session_and_conversation(
    thread: dict[str, Any], adapter: TextChannelAdapter, session_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    sessions = _index_by_ref(thread["sessions"], "session")
    conversations = _index_by_ref(thread["conversations"], "conversation")
    session = sessions.get(session_id)
    if session is None:
        raise ScopeMismatchError(f"session {session_id!r} not found in thread")
    conversation = conversations[session["conversation"]["id"]]
    if (
        conversation["account"]["id"] != adapter.account_id
        or conversation["channel_type"] != adapter.channel_type
    ):
        raise ScopeMismatchError("session conversation does not match adapter account/channel")
    return session, conversation


def _validate_existing_conversation_and_session(
    thread: dict[str, Any],
    adapter: TextChannelAdapter,
    *,
    conversation_id: str,
    session_id: str,
    external_conversation_ref: str,
    provider_session_ref: str,
    case_id: str | None,
) -> None:
    conversations = _index_by_ref(thread["conversations"], "conversation")
    sessions = _index_by_ref(thread["sessions"], "session")

    existing_conv = conversations.get(conversation_id)
    if existing_conv is not None:
        if (
            existing_conv["account"]["id"] != adapter.account_id
            or existing_conv["channel_type"] != adapter.channel_type
            or existing_conv["external_ref"] != external_conversation_ref
        ):
            raise ScopeMismatchError("existing conversation does not match adapter or external_ref")
    else:
        for conv in conversations.values():
            if (
                conv["account"]["id"] == adapter.account_id
                and conv["channel_type"] == adapter.channel_type
                and conv["external_ref"] == external_conversation_ref
            ):
                raise ScopeMismatchError(
                    "external_conversation_ref already bound to another conversation"
                )

    existing_session = sessions.get(session_id)
    if existing_session is not None:
        if (
            existing_session["conversation"]["id"] != conversation_id
            or existing_session["provider_session_ref"] != provider_session_ref
        ):
            raise ScopeMismatchError(
                "existing session does not match conversation or provider_session_ref"
            )
        bound_case = existing_session.get("case")
        expected_case = _tenant_ref(adapter.tenant_id, case_id) if case_id is not None else None
        if bound_case is not None and bound_case != expected_case:
            raise ScopeMismatchError("event case does not match existing session case")
    else:
        for sess in sessions.values():
            conv = conversations[sess["conversation"]["id"]]
            if (
                conv["account"]["id"] == adapter.account_id
                and sess["provider_session_ref"] == provider_session_ref
            ):
                raise ScopeMismatchError(
                    "provider_session_ref already bound to another session on this account"
                )


def _attempt_state(
    thread: dict[str, Any],
    response_event_id: str,
    session_id: str,
    attempt: int,
) -> tuple[str | None, str | None]:
    status: str | None = None
    external_ref: str | None = None
    for event in sorted(thread["events"], key=lambda row: row["sequence"]):
        if event["event_type"] != "DELIVERY":
            continue
        delivery = event["delivery"]
        if (
            event["causation_id"] == response_event_id
            and event["session"]["id"] == session_id
            and delivery["attempt"] == attempt
        ):
            status = delivery["status"]
            if "external_ref" in delivery:
                external_ref = delivery["external_ref"]
    return status, external_ref


def _validate_thread(thread: dict[str, Any], adapter: TextChannelAdapter) -> dict[str, Any]:
    if not isinstance(thread, dict):
        raise EnvelopeValidationError("thread must be a ConversationThread object")
    projection = validate(thread, tenant_id=adapter.tenant_id, environment=adapter.environment)
    if projection is None:
        raise EnvelopeValidationError("record is not a ConversationThread")
    return projection


def _validate_lease(
    owner_lease: Any,
    *,
    adapter: TextChannelAdapter,
    thread_ref: dict[str, str],
    owner_id: str,
    owner_epoch: int,
    expected_state: str,
    now: str,
) -> None:
    if not isinstance(owner_lease, dict):
        raise ReplyAuthorizationError(
            "owner_lease is required and must be a trusted OwnerLease object"
        )
    try:
        check_lease(owner_lease, tenant_id=adapter.tenant_id, now=now)
    except Exception as exc:
        raise ReplyAuthorizationError(f"invalid owner lease: {exc}") from exc
    expected_owner = _tenant_ref(adapter.tenant_id, owner_id)
    if (
        owner_lease["thread"] != thread_ref
        or owner_lease["owner"] != expected_owner
        or owner_lease["owner_epoch"] != owner_epoch
        or owner_lease["state"] != expected_state
    ):
        raise ReplyAuthorizationError(
            f"owner lease does not grant {expected_state} to {owner_id} at epoch {owner_epoch}"
        )


def _validate_reply_proposal_binding(
    *,
    context: dict[str, Any],
    adapter: TextChannelAdapter,
    thread: dict[str, Any],
    session: dict[str, Any],
    subject: Subject,
    output: AiOutput,
    actor_id: str,
    owner_epoch: int,
) -> None:
    """將通過 ``check_proposal`` 的快照再綁到這次實際要追加的回覆。"""
    binding = context["binding"]
    expected = {
        "thread": thread["thread"],
        "thread_revision": thread["revision"],
        "session": _tenant_ref(adapter.tenant_id, session["session"]["id"]),
        "conversation": session["conversation"],
        "subject": _tenant_ref(adapter.tenant_id, subject.subject_id),
        "case": _tenant_ref(adapter.tenant_id, output.case_id),
        "owner": _tenant_ref(adapter.tenant_id, actor_id),
        "owner_epoch": owner_epoch,
        "owner_revision": output.state_version,
    }
    if any(binding[key] != value for key, value in expected.items()):
        raise ReplyAuthorizationError("proposal binding does not match this AI reply")


def ingest_text_inbound(
    *,
    adapter: TextChannelAdapter,
    envelope: VerifiedInboundTextEnvelope,
    binding: TextThreadBinding,
    event_id: str,
    previous_thread: dict[str, Any] | None = None,
    channel_sequence: int | None = None,
    causation_id: str | None = None,
    resolver: IdentityResolver | None = None,
    source_revision: str | None = None,
    source_purpose: str = "INQUIRY",
    source_usage: str = "ACTIVE",
    recipient_directory: TextSessionRecipientDirectory | None = None,
) -> TextInboundResult:
    """映射已驗證入站文字事件並透過共用 ``validate`` 產生主線投影。

    重播完全相同的來源事件鍵會回傳 ``DUPLICATE`` 與 ``continuation=None``，
    不追加事件也不重新關聯案件；內容或歸屬不同則拋出 ``ReplayConflictError``。
    """
    if binding.tenant_id != adapter.tenant_id or binding.environment != adapter.environment:
        raise ScopeMismatchError("binding tenant_id or environment does not match adapter")
    if envelope.tenant_id != adapter.tenant_id or envelope.environment != adapter.environment:
        raise ScopeMismatchError("envelope tenant_id or environment does not match adapter")

    prior_projection: dict[str, Any] | None = None
    if previous_thread is not None:
        prior_projection = _validate_thread(previous_thread, adapter)
        if prior_projection["thread"]["id"] != binding.thread_id:
            raise ScopeMismatchError("previous_thread id does not match binding.thread_id")
        _validate_existing_conversation_and_session(
            prior_projection,
            adapter,
            conversation_id=binding.conversation_id,
            session_id=binding.session_id,
            external_conversation_ref=envelope.external_conversation_ref,
            provider_session_ref=envelope.provider_session_ref,
            case_id=binding.case_id,
        )

    sequence = len(prior_projection["events"]) + 1 if prior_projection is not None else 1
    ch_seq = (
        _next_channel_sequence(prior_projection, binding.session_id)
        if channel_sequence is None
        else _require_pos_int(channel_sequence, "channel_sequence")
    )
    mapped = adapter.map_inbound(
        envelope,
        conversation_id=binding.conversation_id,
        session_id=binding.session_id,
        event_id=event_id,
        sequence=sequence,
        channel_sequence=ch_seq,
        actor_id=binding.actor_id,
        correlation_id=binding.correlation_id,
        case_id=binding.case_id,
        causation_id=causation_id,
        session_status=binding.session_status,
        source_id=binding.source_id,
        scope_id=binding.scope_id,
        evidence_ref_id=binding.evidence_ref_id,
        source_revision=source_revision,
        source_purpose=source_purpose,
        source_usage=source_usage,
        identity_grant_id=binding.identity_grant_id,
        consent_id=binding.consent_id,
    )

    source_key = (
        adapter.tenant_id,
        adapter.account_id,
        adapter.environment,
        adapter.producer,
        envelope.source_event_id,
    )
    recipient = TextSessionRecipient(
        tenant_id=adapter.tenant_id,
        account_id=adapter.account_id,
        environment=adapter.environment,
        channel_type=adapter.channel_type,
        thread_id=binding.thread_id,
        conversation_id=binding.conversation_id,
        session_id=binding.session_id,
        external_conversation_ref=envelope.external_conversation_ref,
        provider_session_ref=envelope.provider_session_ref,
        subject=mapped.capture.message.subject,
        external_inbox_ref=adapter.external_inbox_ref,
    )
    if prior_projection is not None:
        for existing in prior_projection["events"]:
            if _event_source_key(prior_projection, existing) == source_key:
                if _same_canonical_source_event(existing, mapped.event):
                    return TextInboundResult(
                        outcome="DUPLICATE",
                        thread=deepcopy(previous_thread),
                        event=deepcopy(existing),
                        capture=mapped.capture,
                        continuation=None,
                        recipient=recipient,
                    )
                raise ReplayConflictError(
                    "same source_event_id replayed with different content or binding",
                    source_event_id=envelope.source_event_id,
                    existing_event_id=existing["event_id"],
                )

    if prior_projection is None:
        cases = [_tenant_ref(adapter.tenant_id, binding.case_id)] if binding.case_id else []
        candidate: dict[str, Any] = {
            "schema_version": "1.1",
            "tenant_id": adapter.tenant_id,
            "thread": _tenant_ref(adapter.tenant_id, binding.thread_id),
            "revision": 1,
            "environment": adapter.environment,
            "cases": cases,
            "conversations": [mapped.conversation],
            "sessions": [mapped.session],
            "events": [mapped.event],
        }
    else:
        cases = deepcopy(prior_projection["cases"])
        if binding.case_id is not None:
            case_ref = _tenant_ref(adapter.tenant_id, binding.case_id)
            if case_ref not in cases:
                cases.append(case_ref)
        conversations = deepcopy(prior_projection["conversations"])
        if binding.conversation_id not in _index_by_ref(conversations, "conversation"):
            conversations.append(mapped.conversation)
        sessions = deepcopy(prior_projection["sessions"])
        if binding.session_id not in _index_by_ref(sessions, "session"):
            sessions.append(mapped.session)
        events = deepcopy(prior_projection["events"])
        events.append(mapped.event)
        candidate = {
            "schema_version": "1.1",
            "tenant_id": adapter.tenant_id,
            "thread": deepcopy(prior_projection["thread"]),
            "revision": len(events),
            "environment": adapter.environment,
            "cases": cases,
            "conversations": conversations,
            "sessions": sessions,
            "events": events,
        }

    validate(
        candidate,
        tenant_id=adapter.tenant_id,
        environment=adapter.environment,
        previous_thread=previous_thread,
    )
    if recipient_directory is not None:
        recipient_directory.bind(recipient)
    continuation = resolver.resolve(mapped.capture.message) if resolver is not None else None
    return TextInboundResult(
        outcome="CREATED",
        thread=deepcopy(candidate),
        event=deepcopy(mapped.event),
        capture=mapped.capture,
        continuation=continuation,
        recipient=recipient,
    )


def prepare_text_ai_reply_event(
    *,
    adapter: TextChannelAdapter,
    thread: dict[str, Any],
    session_id: str,
    event_id: str,
    causation_id: str,
    correlation_id: str,
    actor_id: str,
    owner_epoch: int,
    owner_lease: dict[str, Any],
    output: AiOutput,
    subject: Subject,
    access: ReplyAccess,
    locale: str,
    purpose: Literal["ORDER_TERMS", "COMPLAINT"],
    read_terms: Callable[[str, str, str, str], OrderTerms | None],
    scale_for: ScaleLookup,
    occurred_at: str,
    received_at: str,
    order_id: str | None = None,
    draft: str | None = None,
    content_ref_id: str | None = None,
    retention: str = "RETAINED",
    channel_sequence: int | None = None,
    now: str,
    proposal: dict[str, Any] | None = None,
    current_proposal: dict[str, Any] | None = None,
    agent_context: dict[str, Any] | None = None,
    identity_link: dict[str, Any] | None = None,
    evidence_links: tuple[dict[str, Any], ...] = (),
    channel_opt_in: ChannelOptIn,
    recipient_resolver: SessionRecipientResolver,
) -> TextReplyResult:
    """經可信 ``OwnerLease``（``AI_ACTIVE``）、目標 session 收件人解析、``channel_opt_in``、既有 ``prepare_reply`` 與帳號能力核對後，追加 ``AI_RESPONSE`` 事件。"""
    adapter.ensure_capability(CAPABILITY_OUTBOUND, SideEffect.WRITE)
    _require_uuid(session_id, "session_id")
    _require_uuid(event_id, "event_id")
    _require_uuid(causation_id, "causation_id")
    _require_uuid(correlation_id, "correlation_id")
    _require_uuid(actor_id, "actor_id")
    _require_pos_int(owner_epoch, "owner_epoch")
    _require_timestamp(occurred_at, "occurred_at")
    _require_timestamp(received_at, "received_at")
    # `received_at` is event metadata, never the authorization clock.  The
    # caller must obtain `now` from a trusted server clock immediately before
    # this append so a delayed queue item cannot revive an expired lease.
    effective_now = _require_timestamp(now, "now")
    if type(retention) is not str or retention not in RETENTIONS:
        raise EnvelopeValidationError(f"unsupported retention policy: {retention!r}")
    _require_retention_ref(retention, content_ref_id)
    proposal_snapshot = (proposal, current_proposal, agent_context, identity_link)
    if any(value is not None for value in proposal_snapshot) and any(
        value is None for value in proposal_snapshot
    ):
        raise ReplyAuthorizationError(
            "proposal reply requires proposal, current_proposal, agent_context, and identity_link"
        )
    if type(evidence_links) is not tuple:
        raise EnvelopeValidationError("evidence_links must be a tuple")

    prior_projection = _validate_thread(thread, adapter)
    session, conversation = _resolve_session_and_conversation(prior_projection, adapter, session_id)
    events_by_id = {e["event_id"]: e for e in prior_projection["events"]}
    if causation_id not in events_by_id:
        raise EnvelopeValidationError(f"causation_id {causation_id!r} not found in thread")
    if not isinstance(subject, Subject):
        raise EnvelopeValidationError("subject must be a trusted Subject")
    if subject.tenant_id != adapter.tenant_id or subject.channel != adapter.channel_scope_id:
        raise ScopeMismatchError("subject does not match adapter tenant/channel scope")
    if output.tenant_id != adapter.tenant_id:
        raise ScopeMismatchError("output tenant_id does not match adapter tenant_id")
    if "case" in session and session["case"]["id"] != output.case_id:
        raise ScopeMismatchError("output case_id does not match session case")

    _validate_lease(
        owner_lease,
        adapter=adapter,
        thread_ref=prior_projection["thread"],
        owner_id=actor_id,
        owner_epoch=owner_epoch,
        expected_state="AI_ACTIVE",
        now=effective_now,
    )
    if session["status"] != "ACTIVE":
        raise ReplyAuthorizationError(
            f"session {session_id!r} is not ACTIVE (status={session['status']})"
        )
    # Resolve the authoritative recipient bound to the target session/conversation
    # from the trusted server-side directory/store; callers cannot substitute
    # another actor's Subject+opt-in pair or reuse a cross-channel causation actor.
    resolved_recipient = _resolve_verified_session_recipient(
        resolve_recipient=recipient_resolver,
        adapter=adapter,
        thread_id=prior_projection["thread"]["id"],
        session=session,
        conversation=conversation,
        claimed_subject=subject,
    )
    # Enforce channel opt-in against the resolved session recipient and actual
    # reply purpose; callers cannot omit or override either dimension.
    check_channel_opt_in(
        channel_opt_in,
        adapter=adapter,
        external_actor_ref=resolved_recipient.subject.subject_id,
        purpose=purpose,
        now=effective_now,
    )
    if proposal is not None:
        check_proposal(
            proposal,
            current=current_proposal,
            context=agent_context,
            lease=owner_lease,
            link=identity_link,
            tenant_id=adapter.tenant_id,
            environment=adapter.environment,
            now=effective_now,
        )
        _validate_reply_proposal_binding(
            context=agent_context,
            adapter=adapter,
            thread=prior_projection,
            session=session,
            subject=resolved_recipient.subject,
            output=output,
            actor_id=actor_id,
            owner_epoch=owner_epoch,
        )

    for link in evidence_links:
        if not isinstance(link, dict) or not isinstance(link.get("source"), dict):
            raise EnvelopeValidationError("evidence_link must contain source object")
        if link["source"].get("usage") == "HISTORICAL_ONLY":
            raise EnvelopeValidationError("HISTORICAL_ONLY source cannot be used for active reply")
        if link.get("visibility") != "traveler_visible":
            raise EnvelopeValidationError(
                "non-traveler_visible evidence cannot be attached to traveler_visible AI_RESPONSE"
            )

    rendered = prepare_reply(
        subject=resolved_recipient.subject,
        output=output,
        access=access,
        locale=locale,
        purpose=purpose,
        read_terms=read_terms,
        scale_for=scale_for,
        order_id=order_id,
        draft=draft,
    )
    if rendered is None:
        raise ReplyAuthorizationError("reply denied by handoff or identity authorization")

    sequence = len(prior_projection["events"]) + 1
    ch_seq = (
        _next_channel_sequence(prior_projection, session_id)
        if channel_sequence is None
        else _require_pos_int(channel_sequence, "channel_sequence")
    )
    case_ref = _tenant_ref(adapter.tenant_id, output.case_id)
    event: dict[str, Any] = {
        "schema_version": "1.1",
        "tenant_id": adapter.tenant_id,
        "event_id": event_id,
        "session": _tenant_ref(adapter.tenant_id, session_id),
        "case": case_ref,
        "sequence": sequence,
        "aggregate_version": sequence,
        "channel_sequence": ch_seq,
        "occurred_at": occurred_at,
        "received_at": received_at,
        "causation_id": causation_id,
        "correlation_id": correlation_id,
        "actor": {
            "actor_kind": "AI_AGENT",
            "actor_id": actor_id,
            "on_behalf_of_case_owner_revision": output.state_version,
        },
        "visibility": "traveler_visible",
        "event_type": "AI_RESPONSE",
        "content_ref": (
            _tenant_ref(adapter.tenant_id, content_ref_id) if content_ref_id is not None else None
        ),
        "content_hash": sha256(rendered.encode("utf-8")).hexdigest(),
        "retention": retention,
        "owner_revision": output.state_version,
        "owner_epoch": owner_epoch,
    }
    if proposal is not None:
        event["proposal"] = deepcopy(proposal["proposal"])
        event["proposal_revision"] = proposal["proposal_revision"]
    if evidence_links:
        event["evidence_links"] = deepcopy(list(evidence_links))

    cases = deepcopy(prior_projection["cases"])
    if case_ref not in cases:
        cases.append(case_ref)
    events = deepcopy(prior_projection["events"])
    events.append(event)
    candidate = {
        "schema_version": "1.1",
        "tenant_id": adapter.tenant_id,
        "thread": deepcopy(prior_projection["thread"]),
        "revision": len(events),
        "environment": adapter.environment,
        "cases": cases,
        "conversations": deepcopy(prior_projection["conversations"]),
        "sessions": deepcopy(prior_projection["sessions"]),
        "events": events,
    }
    validate(
        candidate,
        tenant_id=adapter.tenant_id,
        environment=adapter.environment,
        previous_thread=thread,
    )
    return TextReplyResult(thread=deepcopy(candidate), event=deepcopy(event), rendered_text=rendered)


def record_text_human_reply_event(
    *,
    adapter: TextChannelAdapter,
    thread: dict[str, Any],
    session_id: str,
    event_id: str,
    causation_id: str,
    correlation_id: str,
    actor_id: str,
    owner_epoch: int,
    owner_lease: dict[str, Any],
    owner_revision: int,
    text: str,
    occurred_at: str,
    received_at: str,
    visibility: Literal["traveler_visible", "internal"] = "traveler_visible",
    case_id: str | None = None,
    content_ref_id: str | None = None,
    retention: str = "RETAINED",
    channel_sequence: int | None = None,
    now: str,
    recipient_resolver: SessionRecipientResolver | None = None,
    channel_opt_in: ChannelOptIn | None = None,
) -> TextReplyResult:
    """經可信 ``OwnerLease``（``HUMAN_ACTIVE``）核對後，記錄真人對客回覆或內部備註（``internal`` 不可掛載對客 ``DELIVERY``）。"""
    if type(visibility) is not str or visibility not in ("traveler_visible", "internal"):
        raise EnvelopeValidationError(f"unsupported human reply visibility: {visibility!r}")
    if visibility == "traveler_visible":
        adapter.ensure_capability(CAPABILITY_OUTBOUND, SideEffect.WRITE)
    elif channel_opt_in is not None or recipient_resolver is not None:
        raise EnvelopeValidationError(
            "internal notes do not use customer recipient resolver or channel opt-in"
        )
    _require_uuid(session_id, "session_id")
    _require_uuid(event_id, "event_id")
    _require_uuid(causation_id, "causation_id")
    _require_uuid(correlation_id, "correlation_id")
    _require_uuid(actor_id, "actor_id")
    _require_pos_int(owner_epoch, "owner_epoch")
    _require_nonneg_int(owner_revision, "owner_revision")
    _require_nonblank(text, "text")
    _require_timestamp(occurred_at, "occurred_at")
    _require_timestamp(received_at, "received_at")
    # As for AI replies, event receipt time cannot authorize a delayed human
    # response or internal note after the current owner lease has expired.
    effective_now = _require_timestamp(now, "now")
    _require_retention_ref(retention, content_ref_id)
    if case_id is not None:
        _require_uuid(case_id, "case_id")

    prior_projection = _validate_thread(thread, adapter)
    session, conversation = _resolve_session_and_conversation(prior_projection, adapter, session_id)
    events_by_id = {e["event_id"]: e for e in prior_projection["events"]}
    if causation_id not in events_by_id:
        raise EnvelopeValidationError(f"causation_id {causation_id!r} not found in thread")
    case_ref = _tenant_ref(adapter.tenant_id, case_id) if case_id is not None else None
    if "case" in session and session["case"] != case_ref:
        raise ScopeMismatchError("human reply case does not match session case")

    _validate_lease(
        owner_lease,
        adapter=adapter,
        thread_ref=prior_projection["thread"],
        owner_id=actor_id,
        owner_epoch=owner_epoch,
        expected_state="HUMAN_ACTIVE",
        now=effective_now,
    )
    if visibility == "traveler_visible":
        if session["status"] != "ACTIVE":
            raise ReplyAuthorizationError(
                f"session {session_id!r} is not ACTIVE (status={session['status']})"
            )
        resolved_recipient = _resolve_verified_session_recipient(
            resolve_recipient=recipient_resolver,
            adapter=adapter,
            thread_id=prior_projection["thread"]["id"],
            session=session,
            conversation=conversation,
        )
        if channel_opt_in is None:
            raise ChannelOptInError(
                "traveler_visible human reply requires valid channel_opt_in"
            )
        check_channel_opt_in(
            channel_opt_in,
            adapter=adapter,
            external_actor_ref=resolved_recipient.subject.subject_id,
            purpose="CUSTOMER_REPLY",
            now=effective_now,
        )

    sequence = len(prior_projection["events"]) + 1
    ch_seq = (
        _next_channel_sequence(prior_projection, session_id)
        if channel_sequence is None
        else _require_pos_int(channel_sequence, "channel_sequence")
    )
    event: dict[str, Any] = {
        "schema_version": "1.1",
        "tenant_id": adapter.tenant_id,
        "event_id": event_id,
        "session": _tenant_ref(adapter.tenant_id, session_id),
        "case": case_ref,
        "sequence": sequence,
        "aggregate_version": sequence,
        "channel_sequence": ch_seq,
        "occurred_at": occurred_at,
        "received_at": received_at,
        "causation_id": causation_id,
        "correlation_id": correlation_id,
        "actor": {
            "actor_kind": "EMPLOYEE",
            "actor_id": actor_id,
            "on_behalf_of_case_owner_revision": owner_revision,
        },
        "visibility": visibility,
        "event_type": "HUMAN_RESPONSE",
        "content_ref": (
            _tenant_ref(adapter.tenant_id, content_ref_id) if content_ref_id is not None else None
        ),
        "content_hash": sha256(text.encode("utf-8")).hexdigest(),
        "retention": retention,
        "owner_revision": owner_revision,
        "owner_epoch": owner_epoch,
    }
    cases = deepcopy(prior_projection["cases"])
    if case_ref is not None and case_ref not in cases:
        cases.append(case_ref)
    events = deepcopy(prior_projection["events"])
    events.append(event)
    candidate = {
        "schema_version": "1.1",
        "tenant_id": adapter.tenant_id,
        "thread": deepcopy(prior_projection["thread"]),
        "revision": len(events),
        "environment": adapter.environment,
        "cases": cases,
        "conversations": deepcopy(prior_projection["conversations"]),
        "sessions": deepcopy(prior_projection["sessions"]),
        "events": events,
    }
    validate(
        candidate,
        tenant_id=adapter.tenant_id,
        environment=adapter.environment,
        previous_thread=thread,
    )
    return TextReplyResult(thread=deepcopy(candidate), event=deepcopy(event), rendered_text=text)


def apply_text_delivery_receipt(
    *,
    adapter: TextChannelAdapter,
    thread: dict[str, Any],
    envelope: VerifiedDeliveryReceiptEnvelope,
    session_id: str,
    event_id: str,
    correlation_id: str,
    actor_id: str,
    actor_kind: str = "CHANNEL_PRINCIPAL",
    channel_sequence: int | None = None,
    known_read_receipts: Mapping[tuple[str, str, str, str, str], ReadReceiptReplay] | None = None,
) -> TextDeliveryResult:
    """套用已驗證投遞／已讀回執至共用主線。

    - ``UNKNOWN`` 標記 ``reconciliation_required=True`` 且 ``can_auto_resend=False``；
    - 缺已讀能力時不偽造已讀，並於 ``READ`` 回執時拋出 ``CapabilityUnavailableError``；
    - 重播不新增事件、不倒退已知 ``DELIVERED``、不冒造送達或已讀，亦不產生交易。
    """
    prior_projection = _validate_thread(thread, adapter)
    session, _ = _resolve_session_and_conversation(prior_projection, adapter, session_id)
    events_by_id = {e["event_id"]: e for e in prior_projection["events"]}
    cause = events_by_id.get(envelope.response_event_id)
    if (
        cause is None
        or cause["event_type"] not in ("AI_RESPONSE", "HUMAN_RESPONSE")
        or cause["visibility"] != "traveler_visible"
    ):
        raise EnvelopeValidationError(
            "delivery receipt must reference an existing traveler_visible AI_RESPONSE or HUMAN_RESPONSE"
        )
    cause_case = cause["case"]
    if "case" in session and session["case"] != cause_case:
        raise ScopeMismatchError("delivery session case does not match response event case")
    case_id = cause_case["id"] if cause_case is not None else None

    sequence = len(prior_projection["events"]) + 1
    ch_seq = (
        _next_channel_sequence(prior_projection, session_id)
        if channel_sequence is None
        else _require_pos_int(channel_sequence, "channel_sequence")
    )
    mapped = adapter.map_delivery_receipt(
        envelope,
        session_id=session_id,
        event_id=event_id,
        sequence=sequence,
        channel_sequence=ch_seq,
        correlation_id=correlation_id,
        actor_id=actor_id,
        case_id=case_id,
        actor_kind=actor_kind,
    )
    # 來源五元鍵在同一 thread/inbox namespace 中只有一個 owner。READ 不追加
    # ConversationEvent，因而它的 durable replay snapshot 由呼叫端提供；其他回執
    # 則保留於 thread events。兩個位置都必須在分支前查詢，否則 READ 可把既有
    # 入站／投遞事件誤認為已讀，或 DELIVERED 可覆蓋既有 READ snapshot。
    existing_thread_event = next(
        (
            existing
            for existing in prior_projection["events"]
            if _event_source_key(prior_projection, existing) == mapped.source_key
        ),
        None,
    )
    existing_read = (
        known_read_receipts.get(mapped.source_key)
        if known_read_receipts is not None
        else None
    )

    if envelope.receipt_kind == "READ":
        # ``map_delivery_receipt`` has just rechecked current read capability.  Check the
        # present thread too before treating a source-key replay as harmless: an old READ
        # receipt must not confirm a later attempt, reply, session, or revoked account.
        current_status, current_external_ref = _attempt_state(
            prior_projection, envelope.response_event_id, session_id, envelope.attempt
        )
        if current_status != "DELIVERED" or current_external_ref != envelope.external_ref:
            raise EnvelopeValidationError(
                "read receipt requires a matching DELIVERED attempt with the same external_ref"
            )
        assert mapped.read_replay is not None
        if existing_thread_event is not None:
            raise ReplayConflictError(
                "read receipt source_event_id is already owned by a thread event",
                source_event_id=envelope.source_event_id,
                existing_event_id=existing_thread_event["event_id"],
            )
        if existing_read is not None:
            if existing_read == mapped.read_replay:
                return TextDeliveryResult(
                    outcome="DUPLICATE",
                    thread=deepcopy(thread),
                    event=None,
                    delivery_status=current_status or "UNKNOWN",
                    read_evidence=existing_read.read_evidence,
                    reconciliation_required=False,
                    can_auto_resend=False,
                    next_action="NONE",
                    delivery_confirmed=True,
                    work_notification_verified=False,
                    read_replay=existing_read,
                )
            raise ReplayConflictError(
                "same read receipt source_event_id replayed with different evidence",
                source_event_id=envelope.source_event_id,
            )

        return TextDeliveryResult(
            outcome="APPLIED",
            thread=deepcopy(thread),
            event=None,
            delivery_status="DELIVERED",
            read_evidence=mapped.read_evidence,
            reconciliation_required=False,
            can_auto_resend=False,
            next_action="NONE",
            delivery_confirmed=True,
            work_notification_verified=False,
            read_replay=mapped.read_replay,
        )

    assert mapped.event is not None and mapped.delivery_status is not None
    if existing_read is not None:
        raise ReplayConflictError(
            "delivery receipt source_event_id is already owned by a read receipt",
            source_event_id=envelope.source_event_id,
        )
    if existing_thread_event is not None:
        if _same_canonical_source_event(existing_thread_event, mapped.event):
            current_status, _ = _attempt_state(
                prior_projection, envelope.response_event_id, session_id, envelope.attempt
            )
            effective = current_status or mapped.delivery_status
            return TextDeliveryResult(
                outcome="DUPLICATE",
                thread=deepcopy(thread),
                event=deepcopy(existing_thread_event),
                delivery_status=effective,
                read_evidence=mapped.read_evidence,
                reconciliation_required=(effective == "UNKNOWN"),
                can_auto_resend=False,
                next_action=_NEXT_ACTION_BY_STATUS[effective],
                delivery_confirmed=(effective == "DELIVERED"),
                work_notification_verified=False,
            )
        raise ReplayConflictError(
            "same delivery receipt source_event_id replayed with different content or binding",
            source_event_id=envelope.source_event_id,
            existing_event_id=existing_thread_event["event_id"],
        )

    events = deepcopy(prior_projection["events"])
    events.append(mapped.event)
    candidate = {
        "schema_version": "1.1",
        "tenant_id": adapter.tenant_id,
        "thread": deepcopy(prior_projection["thread"]),
        "revision": len(events),
        "environment": adapter.environment,
        "cases": deepcopy(prior_projection["cases"]),
        "conversations": deepcopy(prior_projection["conversations"]),
        "sessions": deepcopy(prior_projection["sessions"]),
        "events": events,
    }
    validate(
        candidate,
        tenant_id=adapter.tenant_id,
        environment=adapter.environment,
        previous_thread=thread,
    )
    return TextDeliveryResult(
        outcome="APPLIED",
        thread=deepcopy(candidate),
        event=deepcopy(mapped.event),
        delivery_status=mapped.delivery_status,
        read_evidence=mapped.read_evidence,
        reconciliation_required=mapped.reconciliation_required,
        can_auto_resend=False,
        next_action=mapped.next_action,
        delivery_confirmed=(mapped.delivery_status == "DELIVERED"),
        work_notification_verified=False,
    )


@dataclass(frozen=True)
class ExternalCloseResult:
    """外部客服台關閉對話後的結果：僅關閉該 ``ChannelSession``，絕不關閉未完成 Work 或 Case。"""

    thread: dict[str, Any]
    closed_session_id: str
    previous_session_status: str
    external_status: Literal["CLOSED", "RESOLVED"]
    open_work_ids: tuple[str, ...]
    works_closed: tuple[str, ...] = ()
    case_closed: bool = False
    work_mutation_authorized: bool = False


def apply_external_conversation_close(
    *,
    adapter: TextChannelAdapter,
    thread: dict[str, Any],
    envelope: VerifiedExternalConversationCloseEnvelope,
    session_id: str,
    open_work_ids: tuple[str, ...] = (),
) -> ExternalCloseResult:
    """套用已驗簽的外部客服台關單通知，保留所有未完成 ``Work`` 與 ``Case`` 狀態。"""
    if not isinstance(envelope, VerifiedExternalConversationCloseEnvelope):
        raise EnvelopeValidationError(
            "envelope must be VerifiedExternalConversationCloseEnvelope"
        )
    adapter._check_envelope_scope(envelope)
    _require_uuid(session_id, "session_id")
    if type(open_work_ids) is not tuple or any(
        type(item) is not str or not item.strip() for item in open_work_ids
    ):
        raise EnvelopeValidationError("open_work_ids must be a tuple of non-blank strings")

    prior_projection = _validate_thread(thread, adapter)
    session, conversation = _resolve_session_and_conversation(
        prior_projection, adapter, session_id
    )
    if (
        conversation["external_ref"] != envelope.external_conversation_ref
        or session["provider_session_ref"] != envelope.provider_session_ref
    ):
        raise ScopeMismatchError(
            "external close envelope does not match session conversation or provider_session_ref"
        )

    sessions = deepcopy(prior_projection["sessions"])
    for row in sessions:
        if row["session"]["id"] == session_id:
            row["status"] = "CLOSED"
            break
    candidate = {
        "schema_version": prior_projection["schema_version"],
        "tenant_id": adapter.tenant_id,
        "thread": deepcopy(prior_projection["thread"]),
        "revision": prior_projection["revision"],
        "environment": adapter.environment,
        "cases": deepcopy(prior_projection["cases"]),
        "conversations": deepcopy(prior_projection["conversations"]),
        "sessions": sessions,
        "events": deepcopy(prior_projection["events"]),
    }
    validate(
        candidate,
        tenant_id=adapter.tenant_id,
        environment=adapter.environment,
        previous_thread=thread,
    )
    return ExternalCloseResult(
        thread=deepcopy(candidate),
        closed_session_id=session_id,
        previous_session_status=session["status"],
        external_status=envelope.external_status,
        open_work_ids=open_work_ids,
        works_closed=(),
        case_closed=False,
        work_mutation_authorized=False,
    )


@dataclass(frozen=True)
class DurableExternalCloseResult:
    """耐久外部關單結果：僅標記單一 ``ChannelSession`` 關閉，不動 ``reply_lease``／``Work``／``Case``。"""

    outcome: Literal["CLOSED", "DUPLICATE", "CONFLICT"]
    inbox_event_id: str
    close: ExternalCloseResult | None = None


def load_text_thread_state(conn: Any, *, thread_id: str) -> dict[str, Any]:
    """讀取正式 PG 主線並套用已提交的單 ``ChannelSession`` 外部關單投影。

    ``0015`` 將 ``channel_session`` 設為不可變且 ``app_role`` 無 ``UPDATE`` 權限；
    因此單 session 外部關單證據耐久寫入 ``inbox_event`` ＋ ``outbox_event``
    （``aggregate_type='ChannelSession'``, ``event_type='EXTERNAL_CONVERSATION_CLOSED'``），
    重讀時只將該 ``session_id`` 投影為 ``CLOSED``，保留其他渠道 session 與主線事件。
    """
    from db.repository import conversation_repository

    _require_uuid(thread_id, "thread_id")
    tenant, environment = conversation_repository.scope(conn)
    history = conversation_repository._history(conn, tenant, environment, thread_id)
    closed_ids = {
        str(row[0])
        for row in conn.execute(
            """SELECT aggregate_id::text FROM outbox_event
               WHERE tenant_id=%s AND aggregate_type='ChannelSession'
                 AND event_type='EXTERNAL_CONVERSATION_CLOSED'
                 AND payload->>'thread_id'=%s""",
            (tenant, thread_id),
        )
    }
    if closed_ids:
        for row in history["sessions"]:
            if row["session"]["id"] in closed_ids:
                row["status"] = "CLOSED"
    if history["events"]:
        validate(history, tenant_id=tenant, environment=environment)
    return history


def persist_external_conversation_close(
    conn: Any,
    *,
    adapter: TextChannelAdapter,
    envelope: VerifiedExternalConversationCloseEnvelope,
    thread_id: str,
    session_id: str,
    inbox_event_id: str,
    outbox_event_id: str,
    correlation_id: str,
    processed_at: str,
) -> DurableExternalCloseResult:
    """於既有 ``store_transaction`` 內耐久記錄單一 ``ChannelSession`` 外部關單。

    - 範圍／封套／綁定不符會在寫 DB 前拒絕；
    - 同來源鍵同內容重播回 ``DUPLICATE``（不重複寫 outbox）；
    - 同來源鍵異內容於 ``inbox_event_conflict`` 隔離並回 ``CONFLICT``；
    - 絕不修改 ``reply_lease``、``work``、``case_record`` 或同主線其他 session。
    """
    from db.repository import conversation_repository, outbox_inbox_repository

    if not isinstance(envelope, VerifiedExternalConversationCloseEnvelope):
        raise EnvelopeValidationError(
            "envelope must be VerifiedExternalConversationCloseEnvelope"
        )
    adapter._check_envelope_scope(envelope)
    _require_uuid(thread_id, "thread_id")
    _require_uuid(session_id, "session_id")
    _require_uuid(inbox_event_id, "inbox_event_id")
    _require_uuid(outbox_event_id, "outbox_event_id")
    _require_uuid(correlation_id, "correlation_id")
    _require_timestamp(processed_at, "processed_at")

    tenant, environment = conversation_repository.lock_thread(conn, thread_id)
    if tenant != adapter.tenant_id or environment != adapter.environment:
        raise ScopeMismatchError("adapter scope does not match database store scope")

    current_thread = load_text_thread_state(conn, thread_id=thread_id)
    case_ids = [item["id"] for item in current_thread["cases"]]
    if case_ids:
        open_work_ids = tuple(
            str(row[0])
            for row in conn.execute(
                """SELECT id::text FROM work
                   WHERE tenant_id=%s AND case_id = ANY(%s::uuid[])
                     AND status NOT IN ('COMPLETED', 'CANCELLED', 'FAILED')
                   ORDER BY id""",
                (tenant, case_ids),
            )
        )
    else:
        open_work_ids = ()

    close_result = apply_external_conversation_close(
        adapter=adapter,
        thread=current_thread,
        envelope=envelope,
        session_id=session_id,
        open_work_ids=open_work_ids,
    )
    close_binding: dict[str, Any] = {
        "tenant_id": tenant,
        "account_id": adapter.account_id,
        "environment": environment,
        "channel_type": adapter.channel_type,
        "thread_id": thread_id,
        "session_id": session_id,
        "external_conversation_ref": envelope.external_conversation_ref,
        "provider_session_ref": envelope.provider_session_ref,
        "external_status": envelope.external_status,
        "source_event_id": envelope.source_event_id,
    }
    if envelope.external_inbox_ref is not None:
        close_binding["external_inbox_ref"] = envelope.external_inbox_ref
    raw_payload: dict[str, Any] = {
        "source": deepcopy(envelope.raw_source),
        "close": close_binding,
    }
    raw_hash = _canonical_hash(raw_payload)

    inbox_res = outbox_inbox_repository.record_inbound_event(
        conn,
        tenant_id=tenant,
        event_id=inbox_event_id,
        connector_account_id=adapter.account_id,
        environment=environment,
        producer=adapter.producer,
        source_event_id=envelope.source_event_id,
        raw_hash=raw_hash,
        raw_payload=raw_payload,
    )
    stored_inbox_id = str(inbox_res.row["id"])
    if inbox_res.outcome == outbox_inbox_repository.InboxOutcome.CONFLICT:
        return DurableExternalCloseResult("CONFLICT", stored_inbox_id, None)
    if inbox_res.outcome == outbox_inbox_repository.InboxOutcome.DUPLICATE:
        status = inbox_res.row["processing_status"]
        if status == "QUARANTINED":
            return DurableExternalCloseResult("CONFLICT", stored_inbox_id, None)
        if status == "PROCESSED":
            return DurableExternalCloseResult("DUPLICATE", stored_inbox_id, None)
        if status != "RECEIVED":
            raise RuntimeError("inbox close event is not eligible for recovery")
    elif inbox_res.outcome != outbox_inbox_repository.InboxOutcome.CREATED:
        raise RuntimeError("unknown inbox outcome")

    outbox_payload: dict[str, Any] = {
        "thread_id": thread_id,
        "session_id": session_id,
        "account_id": adapter.account_id,
        "channel_type": adapter.channel_type,
        "external_conversation_ref": envelope.external_conversation_ref,
        "provider_session_ref": envelope.provider_session_ref,
        "external_status": envelope.external_status,
        "inbox_event_id": stored_inbox_id,
        "open_work_ids": list(open_work_ids),
        "works_closed": [],
        "case_closed": False,
        "work_mutation_authorized": False,
    }
    if envelope.external_inbox_ref is not None:
        outbox_payload["external_inbox_ref"] = envelope.external_inbox_ref
    outbox_inbox_repository.append_next_outbox_event(
        conn,
        tenant_id=tenant,
        event_id=outbox_event_id,
        aggregate_type="ChannelSession",
        aggregate_id=session_id,
        event_type="EXTERNAL_CONVERSATION_CLOSED",
        schema_version="1.1",
        payload=outbox_payload,
        occurred_at=envelope.occurred_at,
        correlation_id=correlation_id,
    )
    outbox_inbox_repository.mark_inbox_processed(
        conn,
        tenant_id=tenant,
        event_id=stored_inbox_id,
        processed_at=processed_at,
    )
    return DurableExternalCloseResult("CLOSED", stored_inbox_id, close_result)


@dataclass(frozen=True)
class TextReplyDraft:
    """未送出回覆草稿：獨立於 ``ConversationEvent``，不可見於旅客且不授權投遞或交易。"""

    draft_id: str
    tenant_id: str
    thread_id: str
    case_id: str | None
    session_id: str
    author_kind: Literal["AI_AGENT", "EMPLOYEE"]
    author_id: str
    text: str
    created_at: str
    base_thread_revision: int
    base_owner_epoch: int
    base_owner_revision: int
    proposal_id: str | None = None
    proposal_revision: int | None = None
    artifact_kind: Literal["DRAFT"] = "DRAFT"
    visibility: Literal["internal"] = "internal"
    is_sent: Literal[False] = False
    authorizes_delivery: Literal[False] = False
    authorizes_execution: Literal[False] = False

    def __post_init__(self) -> None:
        _require_uuid(self.draft_id, "draft.draft_id")
        _require_uuid(self.tenant_id, "draft.tenant_id")
        _require_uuid(self.thread_id, "draft.thread_id")
        if self.case_id is not None:
            _require_uuid(self.case_id, "draft.case_id")
        _require_uuid(self.session_id, "draft.session_id")
        if type(self.author_kind) is not str or self.author_kind not in ("AI_AGENT", "EMPLOYEE"):
            raise EnvelopeValidationError(f"unsupported draft author_kind: {self.author_kind!r}")
        _require_uuid(self.author_id, "draft.author_id")
        _require_nonblank(self.text, "draft.text")
        _require_timestamp(self.created_at, "draft.created_at")
        _require_pos_int(self.base_thread_revision, "draft.base_thread_revision")
        _require_pos_int(self.base_owner_epoch, "draft.base_owner_epoch")
        _require_nonneg_int(self.base_owner_revision, "draft.base_owner_revision")
        if (self.proposal_id is None) != (self.proposal_revision is None):
            raise EnvelopeValidationError(
                "draft proposal_id and proposal_revision must be provided together"
            )
        if self.proposal_id is not None:
            _require_uuid(self.proposal_id, "draft.proposal_id")
            _require_pos_int(self.proposal_revision, "draft.proposal_revision")
        if self.artifact_kind != "DRAFT":
            raise EnvelopeValidationError("draft artifact_kind must be 'DRAFT'")
        if self.visibility != "internal":
            raise EnvelopeValidationError("draft visibility must remain 'internal'")
        if self.is_sent is not False:
            raise EnvelopeValidationError("draft is_sent must remain False")
        if self.authorizes_delivery is not False:
            raise EnvelopeValidationError("draft authorizes_delivery must remain False")
        if self.authorizes_execution is not False:
            raise EnvelopeValidationError("draft authorizes_execution must remain False")


def create_text_reply_draft(
    *,
    adapter: TextChannelAdapter,
    thread: dict[str, Any],
    session_id: str,
    draft_id: str,
    author_kind: Literal["AI_AGENT", "EMPLOYEE"],
    author_id: str,
    text: str,
    created_at: str,
    base_owner_epoch: int,
    base_owner_revision: int,
    case_id: str | None = None,
    proposal_id: str | None = None,
    proposal_revision: int | None = None,
) -> TextReplyDraft:
    """建立未送出草稿快照，不追加 ``ConversationEvent`` 亦不變更輸入主線。"""
    _require_uuid(session_id, "session_id")
    if case_id is not None:
        _require_uuid(case_id, "case_id")
    prior_projection = _validate_thread(thread, adapter)
    session, _ = _resolve_session_and_conversation(prior_projection, adapter, session_id)
    if "case" in session:
        expected_case = session["case"]["id"]
        if case_id != expected_case:
            raise ScopeMismatchError("draft case_id does not match session case")
    return TextReplyDraft(
        draft_id=draft_id,
        tenant_id=adapter.tenant_id,
        thread_id=prior_projection["thread"]["id"],
        case_id=case_id,
        session_id=session_id,
        author_kind=author_kind,
        author_id=author_id,
        text=text,
        created_at=created_at,
        base_thread_revision=prior_projection["revision"],
        base_owner_epoch=base_owner_epoch,
        base_owner_revision=base_owner_revision,
        proposal_id=proposal_id,
        proposal_revision=proposal_revision,
    )


@dataclass(frozen=True)
class SeparatedThreadMessages:
    """將旅客訊息、內部備註、未送草稿、待投／UNKNOWN／FAILED 與實際已送訊息嚴格分離之檢視。"""

    traveler_messages: tuple[dict[str, Any], ...]
    internal_notes: tuple[dict[str, Any], ...]
    drafts: tuple[TextReplyDraft, ...]
    pending_messages: tuple[dict[str, Any], ...]
    unknown_delivery_messages: tuple[dict[str, Any], ...]
    failed_messages: tuple[dict[str, Any], ...]
    sent_messages: tuple[dict[str, Any], ...]
    delivery_status_by_event_id: Mapping[str, str]


def separate_text_thread_artifacts(
    *,
    adapter: TextChannelAdapter,
    thread: dict[str, Any],
    drafts: tuple[TextReplyDraft, ...] = (),
) -> SeparatedThreadMessages:
    """分離主線中的旅客訊息、內部備註、未送草稿、待投／UNKNOWN／FAILED 與實際已送（DELIVERED）訊息。"""
    if type(drafts) is not tuple or any(not isinstance(item, TextReplyDraft) for item in drafts):
        raise EnvelopeValidationError("drafts must be a tuple of TextReplyDraft")
    prior_projection = _validate_thread(thread, adapter)
    thread_id = prior_projection["thread"]["id"]
    event_ids = {event["event_id"] for event in prior_projection["events"]}
    seen_draft_ids: set[str] = set()
    for draft in drafts:
        if draft.tenant_id != adapter.tenant_id or draft.thread_id != thread_id:
            raise ScopeMismatchError("draft tenant_id or thread_id does not match thread")
        if draft.draft_id in event_ids:
            raise EnvelopeValidationError("draft_id must not collide with a persisted event_id")
        if draft.draft_id in seen_draft_ids:
            raise EnvelopeValidationError(f"duplicate draft_id: {draft.draft_id!r}")
        seen_draft_ids.add(draft.draft_id)

    traveler_messages: list[dict[str, Any]] = []
    internal_notes: list[dict[str, Any]] = []
    outbound_responses: list[dict[str, Any]] = []
    internal_note_ids: set[str] = set()
    deliveries_by_cause: dict[str, list[dict[str, Any]]] = {}

    for event in sorted(prior_projection["events"], key=lambda row: row["sequence"]):
        kind = event["event_type"]
        if kind == "INBOUND_MESSAGE":
            traveler_messages.append(deepcopy(event))
        elif kind == "HUMAN_RESPONSE" and event["visibility"] == "internal":
            internal_notes.append(deepcopy(event))
            internal_note_ids.add(event["event_id"])
        elif kind in ("AI_RESPONSE", "HUMAN_RESPONSE") and event["visibility"] == "traveler_visible":
            outbound_responses.append(deepcopy(event))
        elif kind == "DELIVERY":
            cause_id = event["causation_id"]
            if cause_id in internal_note_ids:
                raise EnvelopeValidationError(
                    "internal note must not carry a traveler DELIVERY event"
                )
            deliveries_by_cause.setdefault(cause_id, []).append(event)

    pending_messages: list[dict[str, Any]] = []
    unknown_delivery_messages: list[dict[str, Any]] = []
    failed_messages: list[dict[str, Any]] = []
    sent_messages: list[dict[str, Any]] = []
    delivery_status: dict[str, str] = {}

    for msg in outbound_responses:
        msg_id = msg["event_id"]
        related = deliveries_by_cause.get(msg_id, ())
        if not related:
            effective = "NOT_DISPATCHED"
        else:
            statuses = [row["delivery"]["status"] for row in related]
            effective = "DELIVERED" if "DELIVERED" in statuses else statuses[-1]
        delivery_status[msg_id] = effective
        if effective == "DELIVERED":
            sent_messages.append(msg)
        elif effective == "UNKNOWN":
            unknown_delivery_messages.append(msg)
        elif effective == "FAILED":
            failed_messages.append(msg)
        else:
            pending_messages.append(msg)

    return SeparatedThreadMessages(
        traveler_messages=tuple(traveler_messages),
        internal_notes=tuple(internal_notes),
        drafts=drafts,
        pending_messages=tuple(pending_messages),
        unknown_delivery_messages=tuple(unknown_delivery_messages),
        failed_messages=tuple(failed_messages),
        sent_messages=tuple(sent_messages),
        delivery_status_by_event_id=MappingProxyType(delivery_status),
    )
