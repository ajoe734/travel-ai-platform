"""PostgreSQL-backed conversation orchestration.

This is deliberately a small adapter over the existing Case, Full V1 and
inbox/outbox repositories.  It is the process boundary missing from the
original conversation helpers: a resolver instance is no longer the source of
identity, revocation, ownership, order visibility, or a customer reply.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from db.repository import case_repository, outbox_inbox_repository
from db.repository import full_v1
from services.conversations.handoff import (
    AiOutput, ContextItem, HandoffEvent, HandoffState, ResumePlan, apply_event,
    decide_output, resume_plan,
)
from services.conversations.identity_resolution import CaseView, Message, Subject, VerifiedLink
from services.conversations.outbound import OrderTerms, ReplyAccess, prepare_reply
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.conversations.identity_link import submit_or_deliver
from services.conversations.ownership import commit_ai_reply


@dataclass(frozen=True)
class IdentityIds:
    """Trusted UUID references supplied by the authenticated channel adapter.

    Display name, message text and a channel's untrusted subject string are
    intentionally absent.  ``traveler_id`` is the verified person reference
    used when resolving cross-channel links.
    """

    link_id: str
    conversation_id: str
    channel_identity_id: str
    subject_id: str
    traveler_id: str
    proof_id: str = ""


def _identity_record(*, tenant_id: str, ids: IdentityIds, revision: int, status: str,
                     proof_id: str | None = None, revocation_id: str | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {
        "schema_version": "1.0", "tenant_id": tenant_id,
        "link": {"tenant_id": tenant_id, "id": ids.link_id}, "revision": revision,
        "conversation": {"tenant_id": tenant_id, "id": ids.conversation_id},
        "channel_identity": {"tenant_id": tenant_id, "id": ids.channel_identity_id},
        "subject": {"tenant_id": tenant_id, "id": ids.subject_id}, "status": status,
    }
    if proof_id is not None:
        record["proof"] = {"tenant_id": tenant_id, "id": proof_id}
    if revocation_id is not None:
        record["revocation"] = {"tenant_id": tenant_id, "id": revocation_id}
    return record


class PersistentIdentityResolver:
    """Resolver protocol implementation whose decisions come from migrations 0001/0014."""

    def __init__(self, conn: Any, identity_ids: Callable[[Subject], IdentityIds | None]):
        self._conn = conn
        self._identity_ids = identity_ids

    def resolve(self, message: Message) -> CaseView | None:
        if message.case_id is None:
            return None
        ids = self._identity_ids(message.subject)
        if ids is None:
            return None
        # Lock-free read is sufficient here: caller remains in the same short
        # transaction and all externally visible output is rechecked below.
        link = self._conn.execute(
            """SELECT status, proof_id::text FROM identity_link
               WHERE tenant_id=%s AND id=%s AND case_id=%s AND conversation_id=%s
                 AND channel_identity_id=%s AND subject_id=%s
               ORDER BY revision DESC LIMIT 1""",
            (message.subject.tenant_id, ids.link_id, message.case_id, ids.conversation_id,
             ids.channel_identity_id, ids.subject_id),
        ).fetchone()
        if (message.conversation_id != ids.conversation_id or link is None
                or link[0] != "VERIFIED" or str(link[1]) != ids.proof_id):
            return None
        case = case_repository.get_case(self._conn, tenant_id=message.subject.tenant_id, case_id=message.case_id)
        if case is None or case["status"] != "OPEN":
            return None
        joined = self._conn.execute(
            "SELECT 1 FROM case_conversation WHERE tenant_id=%s AND case_id=%s AND conversation_id=%s",
            (message.subject.tenant_id, message.case_id, ids.conversation_id),
        ).fetchone()
        if joined is None:
            return None
        orders = self._conn.execute(
            "SELECT id::text FROM order_record WHERE tenant_id=%s AND case_id=%s "
            "AND status <> 'CANCELLED' ORDER BY id", (message.subject.tenant_id, message.case_id),
        ).fetchall()
        works = self._conn.execute(
            "SELECT id::text FROM work WHERE tenant_id=%s AND case_id=%s "
            "AND status <> 'CANCELLED' ORDER BY id", (message.subject.tenant_id, message.case_id),
        ).fetchall()
        return CaseView(message.subject.tenant_id, message.case_id, ids.traveler_id,
                        tuple(row[0] for row in orders), tuple(row[0] for row in works))

    def current_view(self, subject: Subject, case_id: str) -> CaseView | None:
        ids = self._identity_ids(subject)
        return self.resolve(Message(subject, "durable-read", ids.conversation_id, "", "", case_id)) if ids else None

    def confirmed_view(self, subject: Subject, case_id: str, confirm: Callable[[], bool]) -> CaseView | None:
        # The durable transaction is the authority; check both before and
        # after the caller's ownership/version confirmation.
        view = self.current_view(subject, case_id)
        if view is None or not confirm():
            return None
        final = self.current_view(subject, case_id)
        return final if final == view else None


def read_order_terms(conn: Any, tenant_id: str, case_id: str, traveler_id: str, order_id: str) -> OrderTerms | None:
    """Build public order terms from the immutable accepted quote, never a model draft.

    ``traveler_id`` is deliberately checked by the resolver before this function
    is reached.  The SQL still binds tenant/case/order together so a valid link
    cannot be used to substitute an order from another Case.  The monetary
    fields come from both order and quote and must agree; descriptive fields
    only come from the immutable quote content.
    """
    row = conn.execute(
        """SELECT o.case_id::text,o.id::text,o.total_amount_minor_units,o.total_currency,
                  o.total_currency_scale_ref,q.content,q.total_amount_minor_units,
                  q.total_currency,q.total_currency_scale_ref
             FROM order_record o JOIN quote_snapshot q
               ON (o.tenant_id,o.case_id,o.quote_id)=(q.tenant_id,q.case_id,q.id)
             WHERE o.tenant_id=%s AND o.case_id=%s AND o.id=%s
               AND o.status IN ('CONFIRMED','COMPLETED')""",
        (tenant_id, case_id, order_id),
    ).fetchone()
    if row is None:
        return None
    actual_case, actual_order, amount, currency, scale_ref, content, quoted_amount, quoted_currency, quoted_scale = row
    if (str(actual_case), str(actual_order)) != (case_id, order_id) or (amount, currency, scale_ref) != (quoted_amount, quoted_currency, quoted_scale):
        return None
    if not isinstance(content, dict):
        return None
    try:
        service_date = date.fromisoformat(content["service_date"])
        zone = content["timezone"]
        point = content["meeting_point"]
        restrictions = content["restrictions"]
    except (KeyError, TypeError, ValueError):
        return None
    if type(zone) is not str or type(point) is not str or not isinstance(restrictions, list):
        return None
    return OrderTerms(
        tenant_id, case_id, traveler_id, order_id, service_date, zone,
        {"amount_minor_units": str(amount), "currency": str(currency), "currency_scale_ref": str(scale_ref)},
        point, tuple(restrictions),
    )


def resume_after_return(conn: Any, *, subject: Subject, case_id: str, resolver: PersistentIdentityResolver,
                        items: tuple[ContextItem, ...]) -> ResumePlan | None:
    """Rebuild a returned AI turn from durable Case ownership and UNKNOWN tasks.

    The original message/context objects are retained by the caller, but only
    confirmed references that remain visible after the new identity query are
    allowed back into the plan.  UNKNOWN operations become reconciliation work,
    never a resend instruction.
    """
    case = case_repository.get_case(conn, tenant_id=subject.tenant_id, case_id=case_id, for_update=True)
    if case is None:
        return None
    state = HandoffState(subject.tenant_id, case_id,
                         "AI" if case["current_owner"].get("actor_kind") == "AI_AGENT" else "HUMAN",
                         int(case["owner_revision"]))
    rows = conn.execute(
        """SELECT t.business_key FROM execution_task t
           JOIN work w ON (t.tenant_id,t.work_id)=(w.tenant_id,w.id)
           WHERE t.tenant_id=%s AND w.case_id=%s AND t.status='UNKNOWN'""",
        (subject.tenant_id, case_id),
    ).fetchall()
    return resume_plan(state, items, frozenset(str(row[0]) for row in rows),
                       lambda: resolver.current_view(subject, case_id))


def append_verified_identity(conn: Any, *, tenant_id: str, case_id: str, ids: IdentityIds) -> None:
    """Persist a verified link only after the Case/conversation relation exists."""
    # The Case row serializes the empty-link case too; PostgreSQL cannot lock
    # an aggregate and there is no identity row yet to lock on the first link.
    if case_repository.get_case(conn, tenant_id=tenant_id, case_id=case_id, for_update=True) is None:
        raise ValueError("case not found")
    conn.execute("""INSERT INTO case_conversation (tenant_id,case_id,conversation_id)
                    VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
                 (tenant_id, case_id, ids.conversation_id))
    if not ids.proof_id:
        raise ValueError("verification proof is required")
    row = conn.execute("""SELECT revision FROM identity_link WHERE tenant_id=%s AND id=%s
                          ORDER BY revision DESC LIMIT 1""",
                       (tenant_id, ids.link_id)).fetchone()
    revision = int(row[0]) + 1 if row is not None else 1
    full_v1.append_identity(conn, _identity_record(tenant_id=tenant_id, ids=ids, revision=revision,
                                                    status="VERIFIED", proof_id=ids.proof_id), case_id=case_id)


def revoke_identity(conn: Any, *, tenant_id: str, case_id: str, ids: IdentityIds, revocation_id: str) -> None:
    """Append, never erase, a REVOKED revision so restart and other workers agree."""
    # identity_link is append-only and app_role deliberately has no UPDATE
    # privilege; the parent Case lock serializes revisions without requiring
    # SELECT FOR UPDATE on immutable evidence history.
    if case_repository.get_case(conn, tenant_id=tenant_id, case_id=case_id, for_update=True) is None:
        raise ValueError("case not found")
    row = conn.execute("""SELECT revision FROM identity_link
                          WHERE tenant_id=%s AND id=%s AND case_id=%s
                          ORDER BY revision DESC LIMIT 1""",
                       (tenant_id, ids.link_id, case_id)).fetchone()
    if row is None:
        raise ValueError("identity link not found")
    full_v1.append_identity(conn, _identity_record(tenant_id=tenant_id, ids=ids, revision=int(row[0]) + 1,
                                                    status="REVOKED", proof_id=ids.proof_id,
                                                    revocation_id=revocation_id), case_id=case_id)


def read_handoff_state(conn: Any, *, tenant_id: str, case_id: str, for_update: bool = False) -> HandoffState | None:
    """Reconstruct reply ownership from durable Case and handoff events only.

    Outbox event ids are the replay record for handoffs.  Callers that will
    write a reply or another handoff must request ``for_update`` so a staff
    take-over cannot pass between this read and the following write.
    """
    case = case_repository.get_case(conn, tenant_id=tenant_id, case_id=case_id, for_update=for_update)
    if case is None:
        return None
    rows = conn.execute(
        """SELECT id::text FROM outbox_event WHERE tenant_id=%s AND aggregate_type='Case'
           AND aggregate_id=%s AND event_type IN ('Conversation.TAKEOVER','Conversation.RETURN')""",
        (tenant_id, case_id),
    ).fetchall()
    return HandoffState(
        tenant_id, case_id,
        "AI" if case["current_owner"].get("actor_kind") == "AI_AGENT" else "HUMAN",
        int(case["owner_revision"]), frozenset(str(row[0]) for row in rows),
    )


def apply_handoff(conn: Any, *, event: HandoffEvent, work_id: str, owner: dict[str, Any],
                  occurred_at: str) -> HandoffState:
    """Apply handoff with Case owner_revision as the durable compare-and-set version."""
    current = read_handoff_state(conn, tenant_id=event.tenant_id, case_id=event.case_id, for_update=True)
    if current is None:
        raise ValueError("case not found")
    expected_actor_kind = "HUMAN" if event.kind == "TAKEOVER" else "AI_AGENT"
    if owner.get("actor_kind") != expected_actor_kind:
        raise ValueError("handoff owner actor_kind does not match event")
    actor_id = owner.get("actor_id")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("handoff owner actor_id is required")
    transition = apply_event(current, event)
    if transition.outcome != "APPLIED":
        return current
    revision = case_repository.take_over_ownership(
        conn, tenant_id=event.tenant_id, case_id=event.case_id, new_owner=owner,
        expected_owner_revision=current.version,
    )
    conn.execute(
        """INSERT INTO ownership (tenant_id,case_id,work_id,scope,owner_revision,actor_kind,actor_id)
           VALUES (%s,%s,NULL,'REPLY',%s,%s,%s), (%s,%s,%s,'EXECUTION',%s,%s,%s)""",
        (event.tenant_id, event.case_id, revision, owner["actor_kind"], owner["actor_id"],
         event.tenant_id, event.case_id, work_id, revision, owner["actor_kind"], owner["actor_id"]),
    )
    outbox_inbox_repository.append_next_outbox_event(
        conn, tenant_id=event.tenant_id, event_id=event.event_id, aggregate_type="Case",
        aggregate_id=event.case_id, event_type=f"Conversation.{event.kind}", schema_version="1.0",
        payload={"case_id": event.case_id, "owner_revision": revision, "kind": event.kind},
        occurred_at=occurred_at, resource_revision=revision,
    )
    return HandoffState(event.tenant_id, event.case_id, transition.state.mode, revision,
                        current.applied_event_ids | frozenset({event.event_id}))


def queue_customer_reply(conn: Any, *, subject: Subject, output: AiOutput, resolver: PersistentIdentityResolver,
                         event_id: str,
                         occurred_at: str, reply_kwargs: dict[str, Any],
                         reply_binding: Mapping[str, Any] | None = None) -> str | None:
    """Render and durably queue a reply under a fresh grant and reply lease.

    This is intentionally an *intent* boundary: it only appends
    ``CustomerReplyRequested``.  Provider I/O belongs to
    :func:`services.conversations.delivery.submit_customer_reply`, which
    repeats both checks immediately before an attempt.  A legacy caller which
    cannot provide the signed session/grant/thread binding is not allowed to
    queue an AI reply.
    """
    # This is only a render-time snapshot.  Do not take the Case lock here:
    # commit_ai_reply deliberately takes the thread advisory lock first and
    # then locks the Case, matching append_event/lease writers.
    state = read_handoff_state(conn, tenant_id=output.tenant_id, case_id=output.case_id, for_update=False)
    if state is None or not decide_output(state, output).allowed:
        return None
    # A caller may choose locale and scale lookup but cannot substitute an
    # untrusted read_terms callback. Order facts are always reloaded here;
    # commit_ai_reply repeats the Case/lease decision at enqueue time.
    kwargs = dict(reply_kwargs)
    kwargs["read_terms"] = lambda tenant, case_id, traveler, order: read_order_terms(
        conn, tenant, case_id, traveler, order)
    text = prepare_reply(subject=subject, output=output, access=ReplyAccess(resolver, lambda *_: state), **kwargs)
    if text is None:
        return None
    if reply_binding is None:
        raise PermissionError("reply binding is required for durable customer reply")
    if (reply_binding.get("tenant_id") != output.tenant_id
            or reply_binding.get("case", {}).get("id") != output.case_id):
        raise PermissionError("reply binding does not match output")
    # The binding is a server-generated identity grant, not merely a Case
    # token.  Ensure it belongs to this exact channel subject/conversation
    # before any reply text can become a durable intent.
    if not isinstance(resolver, PersistentIdentityResolver):
        raise PermissionError("durable reply requires persistent identity resolver")
    ids = resolver._identity_ids(subject)
    if (ids is None or subject.tenant_id != output.tenant_id or subject.subject_id != ids.subject_id
            or reply_binding.get("subject", {}).get("id") != ids.subject_id
            or reply_binding.get("conversation", {}).get("id") != ids.conversation_id):
        raise PermissionError("reply binding does not match subject or conversation")

    def enqueue(_conn: Any, _output: AiOutput) -> str:
        outbox_inbox_repository.append_next_outbox_event(
            _conn, tenant_id=output.tenant_id, event_id=event_id, aggregate_type="Case", aggregate_id=output.case_id,
            event_type="Conversation.CustomerReplyRequested", schema_version="1.1",
            payload={"case_id": output.case_id, "turn_id": output.turn_id, "text": text,
                     "thread_id": reply_binding["thread"]["id"],
                     "identity_grant_id": reply_binding["identity_grant"]["id"],
                     "owner_epoch": reply_binding["owner_epoch"]},
            occurred_at=occurred_at, resource_revision=state.version,
        )
        return text

    # ``PostgresIdentityLinkReader`` reads the current append-only link and
    # session grant in this transaction. ``commit_ai_reply`` then acquires the
    # thread advisory lock and rechecks the owner epoch before the intent is
    # appended. Neither check accepts a process-local resolver snapshot.
    return submit_or_deliver(
        reply_binding, tenant_id=output.tenant_id,
        read_current=PostgresIdentityLinkReader(conn, reply_binding),
        perform=lambda: commit_ai_reply(
            conn, output=output, thread=reply_binding["thread"], owner=reply_binding["owner"],
            expected_epoch=reply_binding["owner_epoch"], enqueue=enqueue),
    )
