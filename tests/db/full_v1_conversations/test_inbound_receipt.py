"""PostgreSQL acceptance for the durable multi-channel conversation inbox."""
from __future__ import annotations

import uuid

import psycopg

from db.repository import case_repository
from db.repository import full_v1
from services.conversations.durable import IdentityIds, PersistentIdentityResolver, append_verified_identity, revoke_identity
from services.conversations.identity_resolution import CaseView, Message, Subject
from services.conversations.inbound import _canonical_hash, receive_inbound_message


def test_identity_link_revision_is_durable_across_resolvers(conn, admin_database_url, tenant_a):
    """0014, not a process-local revocation set, is the split authority."""
    organization_id = str(uuid.uuid4())
    actor_id = str(uuid.uuid4())
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("INSERT INTO operating_organization (id,name) VALUES (%s,%s)",
                      (organization_id, f"conversation-{organization_id}"))
        admin.execute("UPDATE tenant SET organization_id=%s WHERE id=%s", (organization_id, tenant_a))
        admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,'eng02_test_app_user')",
                      (tenant_a, actor_id))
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
    organization_id = str(uuid.uuid4())
    actor_id = str(uuid.uuid4())
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("INSERT INTO operating_organization (id,name) VALUES (%s,%s)",
                      (organization_id, f"conversation-{organization_id}"))
        admin.execute("UPDATE tenant SET organization_id=%s WHERE id=%s", (organization_id, tenant_a))
        admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,'eng02_test_app_user')",
                      (tenant_a, actor_id))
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
    with full_v1.store_transaction(conn, tenant_id=tenant_a, actor_id=actor_id):
        rows = conn.execute(
            "SELECT producer, processing_status FROM inbox_event WHERE tenant_id=%s ORDER BY producer",
            (tenant_a,),
        ).fetchall()
    assert rows == [("partner", "PROCESSED"), ("web", "PROCESSED")]

    conflict = receive(web_message, producer="web", source={"event": "changed"})
    assert conflict.outcome == "CONFLICT" and conflict.continuation is None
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
