"""PostgreSQL acceptance for the durable multi-channel conversation inbox."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import uuid

import psycopg
import pytest

from db.repository import case_repository, execution_repository, fulfillment_repository, insight_repository, work_repository
from db.repository import conversation_repository, db, full_v1, outbox_inbox_repository
from services.conversations.case_intake import ingest_complaint_attachment, open_unverified_complaint
from services.conversations.durable import (
    IdentityIds, PersistentIdentityResolver, append_verified_identity, apply_handoff,
    queue_customer_reply, resume_after_return, revoke_identity,
)
from services.conversations.handoff import AiOutput, ContextItem, HandoffEvent
from services.conversations.identity_resolution import CaseView, Message, Subject
from services.conversations.inbound import _canonical_hash, receive_inbound_message
from services.conversations.ingress import ChannelAccount, NormalizedInbound, receive_verified_inbound
from tests.db.full_v1_schema.test_thread import inbound, room, stores, uid


def _grant_store(admin_database_url, tenant_id):
    """Create the organization and app-role membership required by 0014 RLS."""
    organization_id = str(uuid.uuid4())
    actor_id = str(uuid.uuid4())
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("INSERT INTO operating_organization (id,name) VALUES (%s,%s)",
                      (organization_id, f"conversation-{organization_id}"))
        admin.execute("UPDATE tenant SET organization_id=%s WHERE id=%s", (organization_id, tenant_id))
        admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,'eng02_test_app_user')",
                      (tenant_id, actor_id))
    return actor_id


class _SharedIngressAdapter:
    """Formal TEXT/VOICE adapter used against the real inbox schema."""

    def __init__(self, *, tenant_id, actor_id, channel, acknowledgements):
        self.tenant_id, self.actor_id, self.channel = tenant_id, actor_id, channel
        self.acknowledgements = acknowledgements

    def verify_signature(self, raw_event):
        if raw_event != {"provider": "verified"}:
            raise PermissionError("signature")
        return raw_event

    def normalize_event(self, _verified):
        message = Message(Subject(self.tenant_id, self.channel, "opaque-subject"), "provider-event",
                          str(uuid.UUID(int=99)), "traveler", "continue")
        payload = {"source": {"channel": self.channel}, "retention": "METADATA_ONLY",
                   "receipt": {"tenant_id": self.tenant_id, "channel": self.channel,
                               "subject_id": "opaque-subject", "source_event_id": "provider-event",
                               "conversation_id": message.conversation_id, "case_id": None}}
        return NormalizedInbound(message, payload, _canonical_hash(payload),
                                 "2026-12-21T09:00:00+00:00", "2026-12-21T09:01:00+00:00")

    def resolve_channel_account(self, _normalized):
        return ChannelAccount(self.tenant_id, None, "MOCK", f"shared-{self.channel}", self.actor_id)

    def persist_inbound(self, conn, *, normalized, account, resolver, inbox_event_id):
        return receive_inbound_message(
            conn, resolver=resolver, message=normalized.message, inbox_event_id=inbox_event_id,
            connector_account_id=None, environment=account.environment, producer=account.producer,
            raw_hash=normalized.raw_hash, raw_payload=normalized.raw_payload,
            processed_at=normalized.received_at,
        )

    def acknowledge_provider(self, receipt):
        self.acknowledgements.append(receipt.outcome)


@pytest.mark.parametrize("channel", ("TEXT", "VOICE"))
def test_shared_ingress_pg_replay_commits_before_ack(conn, admin_database_url, tenant_a, channel):
    """Restart-equivalent second call is a durable duplicate and re-ACKs only it."""
    actor_id = _grant_store(admin_database_url, tenant_a)
    acknowledgements = []
    adapter = _SharedIngressAdapter(tenant_id=tenant_a, actor_id=actor_id, channel=channel,
                                    acknowledgements=acknowledgements)
    resolver = PersistentIdentityResolver(conn, lambda _subject: None)
    first = receive_verified_inbound(conn, adapter=adapter, raw_event={"provider": "verified"},
                                     resolver=resolver, inbox_event_id=str(uuid.uuid4()))
    assert first.outcome == "CREATED" and acknowledgements == ["CREATED"]
    # Rebuild the adapter/resolver as a process-restart probe.  The provider
    # source key and capture hash, not in-memory objects, decide the replay.
    replay = receive_verified_inbound(
        conn,
        adapter=_SharedIngressAdapter(tenant_id=tenant_a, actor_id=actor_id, channel=channel,
                                      acknowledgements=acknowledgements),
        raw_event={"provider": "verified"}, resolver=PersistentIdentityResolver(conn, lambda _subject: None),
        inbox_event_id=str(uuid.uuid4()),
    )
    assert replay.outcome == "DUPLICATE" and replay.continuation is None
    assert replay.inbox_event_id == first.inbox_event_id
    assert acknowledgements == ["CREATED", "DUPLICATE"]


def test_interrupted_message_rollback_and_concurrent_recovery(conn, stores, app_database_url):
    """已提交的 RECEIVED 經交易回滾仍可復原，兩條新連線重送只提交一份投影。"""
    actor, north, south = stores
    tenant, thread, original = north["store"], uid(), uid()
    store = dict(tenant_id=tenant, actor_id=actor)
    with full_v1.store_transaction(conn, **store):
        session, account, conversation = room(conn, north, "WEB", thread, [north["case"]])
        event = inbound(north, session, 1)
        ids = IdentityIds(uid(), conversation, uid(), event["actor"]["actor_id"], uid(), uid())
        append_verified_identity(conn, tenant_id=tenant, case_id=north["case"], ids=ids)
        message = Message(Subject(tenant, "WEB", ids.subject_id), event["source_event_id"],
                          conversation, "", "hello", north["case"])
        payload = {
            "source": {"text": message.text},
            "receipt": dict(tenant_id=tenant, channel="WEB", subject_id=ids.subject_id,
                            source_event_id=message.source_event_id, conversation_id=conversation,
                            case_id=message.case_id),
        }
        capture = dict(connector_account_id=account, environment="MOCK", producer=event["producer"],
                       raw_payload=payload, raw_hash=_canonical_hash(payload))
        saved = outbox_inbox_repository.record_inbound_event(
            conn, tenant_id=tenant, event_id=original, source_event_id=message.source_event_id, **capture,
        )
        assert saved.require_row()["id"] == original

    def receive(connection):
        def project(receipt):
            assert conversation_repository.project_inbound_event(
                connection, thread_id=thread, account_id=account, inbox_event_id=receipt.inbox_event_id,
                raw_hash=capture["raw_hash"], event=event,
            ) == "CREATED"

        resolver = PersistentIdentityResolver(connection, lambda subject: ids if subject == message.subject else None)
        return receive_inbound_message(
            connection, resolver=resolver, message=message,
            inbox_event_id=uid(), processed_at=event["received_at"], before_processed=project, **capture,
        )

    with full_v1.store_transaction(conn, tenant_id=south["store"], actor_id=actor):
        assert outbox_inbox_repository.list_inbox_events(conn, tenant_id=tenant) == []
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            receive(conn)

    with full_v1.store_transaction(conn, **store):
        with conn.transaction(force_rollback=True):
            tentative = receive(conn)
            assert (tentative.outcome, tentative.inbox_event_id) == ("CREATED", original)
        row, = outbox_inbox_repository.list_inbox_events(conn, tenant_id=tenant)
        assert (row["id"], row["processing_status"], row["processed_at"]) == (original, "RECEIVED", None)
        assert conn.execute("SELECT count(*) FROM conversation_event").fetchone() == (0,)
        assert outbox_inbox_repository.list_outbox_events(conn, tenant_id=tenant) == []

    ready = Barrier(2)

    def retry():
        with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **store):
            ready.wait(timeout=10)
            return receive(fresh)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(retry) for _ in range(2)]
        results = [attempt.result() for attempt in attempts]
    recovered, duplicate = sorted(results, key=lambda r: r.outcome)
    assert [(r.outcome, r.inbox_event_id) for r in (recovered, duplicate)] == [
        ("CREATED", original), ("DUPLICATE", original),
    ]
    assert recovered.continuation == CaseView(tenant, north["case"], ids.traveler_id, (north["order"],), (north["work"],))
    assert duplicate.continuation is None
    with full_v1.store_transaction(conn, **store):
        row, = outbox_inbox_repository.list_inbox_events(conn, tenant_id=tenant)
        assert (row["id"], row["processing_status"]) == (original, "PROCESSED")
        assert row["processed_at"] is not None and row["raw_hash"] == capture["raw_hash"]
        assert conn.execute(
            "SELECT id::text, inbox_id::text, case_id::text, sequence FROM conversation_event WHERE thread_id=%s",
            (thread,),
        ).fetchall() == [(event["event_id"], original, north["case"], 1)]
        emitted, = outbox_inbox_repository.list_outbox_events(conn, tenant_id=tenant)
        assert (emitted["id"], emitted["aggregate_id"], emitted["sequence"]) == (event["event_id"], thread, 1)


def test_identity_link_revision_is_durable_across_resolvers(conn, admin_database_url, tenant_a):
    """0014, not a process-local revocation set, is the split authority."""
    actor_id = _grant_store(admin_database_url, tenant_a)
    case_id = str(uuid.uuid4())
    subject = Subject(tenant_a, "trusted-web", "opaque-channel-subject")
    ids = IdentityIds(*(str(uuid.uuid4()) for _ in range(6)))
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        case_repository.create_case(conn, tenant_id=tenant_a, case_id=case_id, case_type="BOOKING",
                                    demand_revision=1,
                                    current_owner={"actor_kind": "AI_AGENT", "actor_id": actor_id},
                                    next_step={"summary": "conversation fixture"})
        append_verified_identity(conn, tenant_id=tenant_a, case_id=case_id, ids=ids)
        resolver = PersistentIdentityResolver(conn, lambda value: ids if value == subject else None)
        message = Message(subject, "event-1", ids.conversation_id, "same", "continue", case_id)
        assert resolver.resolve(message) == CaseView(tenant_a, case_id, ids.traveler_id, (), ())
        revoke_identity(conn, tenant_id=tenant_a, case_id=case_id, ids=ids, revocation_id=str(uuid.uuid4()))
        # A fresh resolver observes the appended REVOKED revision as well.
        assert PersistentIdentityResolver(conn, lambda value: ids if value == subject else None).resolve(message) is None


def test_cross_channel_receipt_is_durable_deduped_and_rechecks_split(conn, admin_database_url, tenant_a):
    """F03/V1-AT-010--012,045: only proof joins channels; inbox owns replay."""
    actor_id = _grant_store(admin_database_url, tenant_a)
    web = Subject(tenant_a, "web-account", "web-user")
    partner = Subject(tenant_a, "partner-account", "partner-user")
    case_id = str(uuid.uuid4())
    web_ids = IdentityIds(*(str(uuid.uuid4()) for _ in range(6)))
    partner_ids = IdentityIds(*(str(uuid.uuid4()) for _ in range(4)), web_ids.traveler_id, str(uuid.uuid4()))
    identities = {web: web_ids, partner: partner_ids}
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        case_repository.create_case(conn, tenant_id=tenant_a, case_id=case_id, case_type="BOOKING",
                                    demand_revision=1,
                                    current_owner={"actor_kind": "AI_AGENT", "actor_id": actor_id},
                                    next_step={"summary": "conversation fixture"})
        append_verified_identity(conn, tenant_id=tenant_a, case_id=case_id, ids=web_ids)
        append_verified_identity(conn, tenant_id=tenant_a, case_id=case_id, ids=partner_ids)
    resolver = PersistentIdentityResolver(conn, identities.get)
    web_message = Message(web, "source-1", web_ids.conversation_id, "Same name", "continue", case_id)
    partner_message = Message(partner, "source-1", partner_ids.conversation_id, "Same name", "continue", case_id)

    def receive(message, *, producer, source, event_id=None):
        event_id = event_id or str(uuid.uuid4())
        payload = {
            "source": source,
            "receipt": {
                "tenant_id": message.subject.tenant_id,
                "channel": message.subject.channel,
                "subject_id": message.subject.subject_id,
                "source_event_id": message.source_event_id,
                "conversation_id": message.conversation_id,
                "case_id": message.case_id,
            },
        }
        with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
            return receive_inbound_message(
                conn,
                resolver=resolver,
                message=message,
                inbox_event_id=event_id,
                connector_account_id=None,
                environment="MOCK",
                producer=producer,
                raw_hash=_canonical_hash(payload),
                raw_payload=payload,
                processed_at="2026-12-20T00:00:00+00:00",
            )

    web_first = receive(web_message, producer="web", source={"event": "web-1"})
    partner_first = receive(partner_message, producer="partner", source={"event": "partner-1"})
    assert web_first.outcome == partner_first.outcome == "CREATED"
    assert web_first.continuation == partner_first.continuation == CaseView(tenant_a, case_id, web_ids.traveler_id, (), ())

    replay = receive(web_message, producer="web", source={"event": "web-1"})
    assert replay.outcome == "DUPLICATE" and replay.continuation is None
    assert replay.inbox_event_id == web_first.inbox_event_id
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        rows = conn.execute(
            "SELECT producer, processing_status FROM inbox_event WHERE tenant_id=%s ORDER BY producer",
            (tenant_a,),
        ).fetchall()
    assert rows == [("partner", "PROCESSED"), ("web", "PROCESSED")]

    conflict = receive(web_message, producer="web", source={"event": "changed"})
    assert conflict.outcome == "CONFLICT" and conflict.continuation is None
    quarantined = receive(web_message, producer="web", source={"event": "web-1"})
    assert quarantined == conflict and conflict.inbox_event_id == web_first.inbox_event_id
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        assert conn.execute(
            "SELECT processing_status FROM inbox_event WHERE tenant_id=%s AND producer='web'",
            (tenant_a,),
        ).fetchone()[0] == "QUARANTINED"

    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        revoke_identity(conn, tenant_id=tenant_a, case_id=case_id, ids=partner_ids, revocation_id=str(uuid.uuid4()))
    later_partner = Message(partner, "source-2", partner_ids.conversation_id, "Same name", "continue", case_id)
    split = receive(later_partner, producer="partner", source={"event": "partner-2"})
    assert split.outcome == "CREATED" and split.continuation is None
    # A newly constructed resolver sees the split, proving it was not held in
    # a process-local revocation set.  Inbox rows retain the original messages.
    fresh = PersistentIdentityResolver(conn, identities.get)
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        assert fresh.resolve(later_partner) is None


def test_no_order_complaint_and_attachment_remain_durable_non_marketing(conn, admin_database_url, tenant_a):
    """V1-AT-053 uses real 0001/0010 rows, not an aftercare mock."""
    actor_id = _grant_store(admin_database_url, tenant_a)
    case_id, complaint_id, asset_id = (str(uuid.uuid4()) for _ in range(3))
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        case_repository.create_case(conn, tenant_id=tenant_a, case_id=case_id, case_type="COMPLAINT",
                                    demand_revision=1,
                                    current_owner={"actor_kind": "AI_AGENT", "actor_id": actor_id},
                                    next_step={"summary": "complaint fixture"})
        receipt = open_unverified_complaint(
            conn, tenant_id=tenant_a, case_id=case_id, complaint_id=complaint_id,
            customer_statement="service was not delivered", requested_outcome={"kind": "CONTACT"},
            event_id=str(uuid.uuid4()), occurred_at="2026-12-20T00:00:00+00:00",
        )
        assert receipt.verification_state == "UNVERIFIED"
        asset = ingest_complaint_attachment(
            conn, tenant_id=tenant_a, asset_id=asset_id, source_ref="inbox:complaint-1",
            content=b"customer evidence", media_kind="DOCUMENT",
        )
        complaint = conn.execute(
            "SELECT order_id,verification_state FROM complaint WHERE tenant_id=%s AND id=%s",
            (tenant_a, complaint_id),
        ).fetchone()
        assert complaint == (None, "UNVERIFIED")
        assert asset["source_scope"] == "COMPLAINT_EVIDENCE"
        assert insight_repository.asset_has_invalid_ancestor(conn, tenant_id=tenant_a, asset_id=asset_id)
        # The migration itself rejects any attempt to promote this evidence to
        # a publicly available asset, independent of an AI/model decision.
        with pytest.raises(psycopg.errors.CheckViolation):
            with conn.transaction():
                conn.execute("UPDATE asset SET lifecycle_status='AVAILABLE' WHERE tenant_id=%s AND id=%s",
                             (tenant_a, asset_id))


def test_handoff_return_and_stale_replay_use_case_revision_and_outbox(conn, admin_database_url, tenant_a):
    """V1-AT-033/049: real 0001/0002/0014 ownership cannot revive stale AI."""
    actor_id = _grant_store(admin_database_url, tenant_a)
    case_id, work_id = str(uuid.uuid4()), str(uuid.uuid4())
    staff_id, ai_id = str(uuid.uuid4()), str(uuid.uuid4())
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        case_repository.create_case(conn, tenant_id=tenant_a, case_id=case_id, case_type="BOOKING",
                                    demand_revision=1,
                                    current_owner={"actor_kind": "AI_AGENT", "actor_id": ai_id},
                                    next_step={"summary": "handoff fixture"})
        conn.execute(
            """INSERT INTO work (tenant_id,id,case_id,work_type,objective,completion_contract_version,
                                   completion_conditions,principal,status)
               VALUES (%s,%s,%s,'BOOKING','handoff fixture','v1','{}'::jsonb,%s,'RUNNING')""",
            (tenant_a, work_id, case_id, '{"actor_kind":"AI_AGENT"}'),
        )
        taken = apply_handoff(
            conn, event=HandoffEvent(tenant_a, case_id, str(uuid.uuid4()), "TAKEOVER", 0), work_id=work_id,
            owner={"actor_kind": "HUMAN", "actor_id": staff_id}, occurred_at="2026-12-20T00:00:00+00:00",
        )
        assert taken.mode == "HUMAN" and taken.version == 1
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        returned = apply_handoff(
            conn, event=HandoffEvent(tenant_a, case_id, str(uuid.uuid4()), "RETURN", 1), work_id=work_id,
            owner={"actor_kind": "AI_AGENT", "actor_id": ai_id}, occurred_at="2026-12-20T00:01:00+00:00",
        )
        stale = apply_handoff(
            conn, event=HandoffEvent(tenant_a, case_id, str(uuid.uuid4()), "TAKEOVER", 0), work_id=work_id,
            owner={"actor_kind": "HUMAN", "actor_id": staff_id}, occurred_at="2026-12-20T00:02:00+00:00",
        )
        owners = conn.execute(
            "SELECT scope,owner_revision,actor_kind FROM ownership WHERE tenant_id=%s AND case_id=%s ORDER BY owner_revision,scope",
            (tenant_a, case_id),
        ).fetchall()
        events = conn.execute(
            "SELECT event_type,resource_revision FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s ORDER BY sequence",
            (tenant_a, case_id),
        ).fetchall()
        assert returned.mode == stale.mode == "AI" and stale.version == 2
        assert owners == [("EXECUTION", 1, "HUMAN"), ("REPLY", 1, "HUMAN"),
                          ("EXECUTION", 2, "AI_AGENT"), ("REPLY", 2, "AI_AGENT")]
        assert events == [("Conversation.TAKEOVER", 1), ("Conversation.RETURN", 2)]


def test_return_resume_and_customer_replies_use_real_work_order_and_outbox(conn, admin_database_url, tenant_a):
    """The durable adapter follows 0002 work/task and 0004 order/quote rows."""
    actor_id = _grant_store(admin_database_url, tenant_a)
    case_id, work_id, task_id = (str(uuid.uuid4()) for _ in range(3))
    quote_id, order_id, staff_id = (str(uuid.uuid4()) for _ in range(3))
    subject = Subject(tenant_a, "trusted-web", "customer")
    ids = IdentityIds(*(str(uuid.uuid4()) for _ in range(6)))
    resolver = PersistentIdentityResolver(conn, lambda value: ids if value == subject else None)
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        case_repository.create_case(conn, tenant_id=tenant_a, case_id=case_id, case_type="BOOKING",
                                    demand_revision=1,
                                    current_owner={"actor_kind": "AI_AGENT", "actor_id": actor_id},
                                    next_step={"summary": "durable reply fixture"})
        work_repository.create_work(
            conn, tenant_id=tenant_a, work_id=work_id, case_id=case_id, work_type="BOOKING",
            objective="reconcile unknown", completion_contract_version="v1", completion_conditions=[],
            principal={"actor_kind": "AI_AGENT", "actor_id": actor_id},
        )
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_a, task_id=task_id, work_id=work_id, kind="ACTION",
            operation="booking.create", business_key="booking:unknown", request_hash="a" * 64,
            request_snapshot={}, postcondition_version="v1", postcondition={},
        )
        execution_repository.update_task_status(
            conn, tenant_id=tenant_a, task_id=task_id, expected_revision=1, new_status="UNKNOWN",
        )
        append_verified_identity(conn, tenant_id=tenant_a, case_id=case_id, ids=ids)
        fulfillment_repository.create_quote_snapshot(
            conn, tenant_id=tenant_a, quote_id=quote_id, case_id=case_id,
            content={"service_date": "2026-12-22", "timezone": "Asia/Taipei",
                     "meeting_point": "LOBBY", "restrictions": ["NO_MEALS"]},
            content_hash="b" * 64, total_amount_minor_units="2480", total_currency="TWD",
            total_currency_scale_ref="scale-v1",
        )
        fulfillment_repository.create_order(
            conn, tenant_id=tenant_a, order_id=order_id, case_id=case_id, quote_id=quote_id,
            total_amount_minor_units="2480", total_currency="TWD", total_currency_scale_ref="scale-v1",
        )
        conn.execute("UPDATE order_record SET status='CONFIRMED' WHERE tenant_id=%s AND id=%s", (tenant_a, order_id))
        apply_handoff(
            conn, event=HandoffEvent(tenant_a, case_id, str(uuid.uuid4()), "TAKEOVER", 0), work_id=work_id,
            owner={"actor_kind": "HUMAN", "actor_id": staff_id}, occurred_at="2026-12-20T00:00:00+00:00",
        )
        returned = apply_handoff(
            conn, event=HandoffEvent(tenant_a, case_id, str(uuid.uuid4()), "RETURN", 1), work_id=work_id,
            owner={"actor_kind": "AI_AGENT", "actor_id": actor_id}, occurred_at="2026-12-20T00:01:00+00:00",
        )
        plan = resume_after_return(
            conn, subject=subject, case_id=case_id, resolver=resolver,
            items=(ContextItem(work_id, "WORK", True), ContextItem("private", "NOTE", False)),
        )
        assert plan is not None and plan.pending_checks == ("booking:unknown",)
        assert plan.context == (ContextItem(work_id, "WORK", True),)
        output = AiOutput(tenant_a, case_id, "REPLY", "order-turn", returned.version)
        # A Case/identity snapshot alone is deliberately insufficient after
        # UCV-06: a reply intent also needs the current channel session grant
        # and thread reply lease binding.
        with pytest.raises(PermissionError, match="reply binding"):
            queue_customer_reply(
                conn, subject=subject, output=output, resolver=resolver, event_id=str(uuid.uuid4()),
                occurred_at="2026-12-20T00:02:00+00:00",
                reply_kwargs={"locale": "zh-TW", "purpose": "ORDER_TERMS", "order_id": order_id,
                              "scale_for": lambda currency, ref: 0},
            )
        with pytest.raises(PermissionError, match="reply binding"):
            queue_customer_reply(
                conn, subject=subject,
                output=AiOutput(tenant_a, case_id, "REPLY", "complaint-turn", returned.version),
                resolver=resolver, event_id=str(uuid.uuid4()), occurred_at="2026-12-20T00:03:00+00:00",
                reply_kwargs={"locale": "zh-TW", "purpose": "COMPLAINT", "scale_for": lambda *_: 0},
            )
        apply_handoff(
            conn, event=HandoffEvent(tenant_a, case_id, str(uuid.uuid4()), "TAKEOVER", 2), work_id=work_id,
            owner={"actor_kind": "HUMAN", "actor_id": staff_id}, occurred_at="2026-12-20T00:04:00+00:00",
        )
        assert queue_customer_reply(
            conn, subject=subject, output=AiOutput(tenant_a, case_id, "REPLY", "blocked-turn", 2),
            resolver=resolver, event_id=str(uuid.uuid4()), occurred_at="2026-12-20T00:05:00+00:00",
            reply_kwargs={"locale": "zh-TW", "purpose": "COMPLAINT", "scale_for": lambda *_: 0},
        ) is None
        reply_events = conn.execute(
            "SELECT event_type FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s "
            "AND event_type='Conversation.CustomerReplyRequested' ORDER BY sequence", (tenant_a, case_id),
        ).fetchall()
        assert reply_events == []


def test_shared_projection_orders_late_voice_and_quarantines_changed_capture(conn, admin_database_url):
    from db.repository import conversation_repository as repo, voice_repository
    from db.seeds import full_v1 as seed
    from tests.db.full_v1_schema.test_thread import ref

    namespace, actor, thread, turn = uuid.uuid4(), uid(), uid(), uid()
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, login)
    x = seed.ids(namespace, "north")
    tenant = x["store"]
    store = dict(tenant_id=tenant, actor_id=actor)
    quote_sql = "SELECT content,content_hash FROM quote_snapshot WHERE tenant_id=%s AND id=%s"
    with full_v1.store_transaction(conn, **store):
        web = room(conn, x, "WEB", thread, [x["case"]])
        voice = room(conn, x, "VOICE", thread, [x["case"]])
        voice_repository.append_turn(conn, tenant_id=tenant, turn_id=turn, session_id=voice[0],
                                     demand_revision=1, status="FINAL", transcript_ref="fixture")
        quote = conn.execute(quote_sql, (tenant, x["quote"])).fetchone()
        assert quote is not None

    acks = []

    class Adapter(_SharedIngressAdapter):
        def __init__(self, session, event):
            super().__init__(tenant_id=tenant, actor_id=actor, channel="VOICE" if session == voice else "TEXT",
                             acknowledgements=acks)
            self.session, self.event = session, event

        def normalize_event(self, verified):
            msg = Message(Subject(tenant, self.channel, "opaque-subject"), self.event["source_event_id"],
                          self.session[2], "", "", x["case"])
            capture = {"source": dict(verified, content_hash=self.event["content_hash"]), "retention": "RETAINED",
                       "receipt": dict(tenant_id=tenant, channel=self.channel, subject_id=msg.subject.subject_id,
                                       source_event_id=msg.source_event_id, conversation_id=msg.conversation_id,
                                       case_id=msg.case_id)}
            return NormalizedInbound(msg, capture, _canonical_hash(capture), self.event["occurred_at"],
                                     self.event["received_at"], retention="RETAINED")

        def resolve_channel_account(self, _normalized):
            return ChannelAccount(tenant, self.session[1], "MOCK", self.event["producer"], actor)

        def persist_inbound(self, conn, *, normalized, account, resolver, inbox_event_id):
            def project(receipt):
                repo.project_inbound_event(conn, thread_id=thread, account_id=account.connector_account_id,
                                           inbox_event_id=receipt.inbox_event_id, raw_hash=normalized.raw_hash,
                                           event=self.event)

            return receive_inbound_message(
                conn, resolver=resolver, message=normalized.message, inbox_event_id=inbox_event_id,
                connector_account_id=account.connector_account_id, environment=account.environment,
                producer=account.producer, raw_hash=normalized.raw_hash, raw_payload=normalized.raw_payload,
                processed_at=normalized.received_at, before_processed=project,
            )

    def receive(session, event):
        return receive_verified_inbound(
            conn, adapter=Adapter(session, event), raw_event={"provider": "verified"},
            resolver=PersistentIdentityResolver(conn, lambda _: None), inbox_event_id=uid(),
        )

    newer = dict(inbound(x, web[0], 1), occurred_at="2020-01-01T00:00:30Z")
    late = dict(inbound(x, voice[0], 1), event_type="TRANSCRIPT", segment=dict(
        schema_version="1.0", tenant_id=tenant, turn=ref(x, turn), sequence=1,
        start_ms=0, end_ms=40, confidence=0.9, language="zh-TW"))
    assert receive(web, newer).outcome == "CREATED"
    assert receive(voice, late).outcome == "CREATED"
    assert receive(voice, late).outcome == "DUPLICATE"
    assert receive(web, inbound(x, web[0], 1)).outcome == "CREATED"
    conflict = receive(voice, dict(late, content_hash="b" * 64))
    assert conflict.outcome == "CONFLICT"
    assert acks == ["CREATED", "CREATED", "DUPLICATE", "CREATED"]
    with full_v1.store_transaction(conn, **store):
        assert conn.execute(
            "SELECT count(*) FROM inbox_event_conflict WHERE tenant_id=%s AND inbox_event_id=%s",
            (tenant, conflict.inbox_event_id),
        ).fetchone() == (1,)
        with pytest.raises(ValueError, match="revision"):
            repo.append_event(conn, thread_id=thread, account_id=web[1], expected_revision=1,
                              event=inbound(x, web[0], 4))
        rows = conn.execute(
            "SELECT envelope FROM conversation_event WHERE tenant_id=%s AND thread_id=%s ORDER BY sequence",
            (tenant, thread),
        ).fetchall()
        assert [(e["sequence"], e["channel_sequence"], e["event_type"]) for e, in rows] == [
            (1, 1, "INBOUND_MESSAGE"), (2, 1, "TRANSCRIPT"), (3, 2, "INBOUND_MESSAGE")]
        assert rows[1][0]["occurred_at"] < rows[0][0]["occurred_at"]
        assert conn.execute(quote_sql, (tenant, x["quote"])).fetchone() == quote
