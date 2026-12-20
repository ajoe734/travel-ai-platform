"""PostgreSQL acceptance for the durable multi-channel conversation inbox."""
from __future__ import annotations

import uuid

from db.repository import db as repo_db
from services.conversations.identity_resolution import CaseView, IdentityResolver, Message, Subject, VerifiedLink
from services.conversations.inbound import receive_inbound_message


def test_cross_channel_receipt_is_durable_deduped_and_rechecks_split(conn, tenant_a):
    """F03/V1-AT-010--012,045: only proof joins channels; inbox owns replay."""
    web = Subject(tenant_a, "web-account", "web-user")
    partner = Subject(tenant_a, "partner-account", "partner-user")
    case_id = str(uuid.uuid4())
    view = CaseView(tenant_a, case_id, "traveler", ("order",), ("work",))
    web_link = VerifiedLink(web, "traveler", "web-proof")
    partner_link = VerifiedLink(partner, "traveler", "partner-proof")
    links = {web: web_link, partner: partner_link}
    resolver = IdentityResolver(links.get, lambda *scope: view if scope == (tenant_a, case_id, "traveler") else None)
    web_message = Message(web, "source-1", "web-conversation", "Same name", "continue", case_id)
    partner_message = Message(partner, "source-1", "partner-conversation", "Same name", "continue", case_id)

    def receive(message, *, producer, payload, event_id=None, digest="a" * 64):
        with repo_db.tenant_transaction(conn, tenant_a):
            return receive_inbound_message(
                conn,
                resolver=resolver,
                message=message,
                inbox_event_id=event_id or str(uuid.uuid4()),
                connector_account_id=None,
                environment="TEST",
                producer=producer,
                raw_hash=digest,
                raw_payload=payload,
                processed_at="2026-12-20T00:00:00+00:00",
            )

    web_first = receive(web_message, producer="web", payload={"event": "web-1"})
    partner_first = receive(partner_message, producer="partner", payload={"event": "partner-1"})
    assert web_first.outcome == partner_first.outcome == "CREATED"
    assert web_first.continuation == partner_first.continuation == view

    replay = receive(web_message, producer="web", payload={"event": "web-1"})
    assert replay.outcome == "DUPLICATE" and replay.continuation is None
    with repo_db.tenant_transaction(conn, tenant_a):
        rows = conn.execute(
            "SELECT producer, processing_status FROM inbox_event WHERE tenant_id=%s ORDER BY producer",
            (tenant_a,),
        ).fetchall()
    assert rows == [("partner", "PROCESSED"), ("web", "PROCESSED")]

    conflict = receive(web_message, producer="web", payload={"event": "changed"}, digest="b" * 64)
    assert conflict.outcome == "CONFLICT" and conflict.continuation is None
    with repo_db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            "SELECT processing_status FROM inbox_event WHERE tenant_id=%s AND producer='web'",
            (tenant_a,),
        ).fetchone()[0] == "QUARANTINED"

    resolver.split(partner_link)
    later_partner = Message(partner, "source-2", "partner-conversation", "Same name", "continue", case_id)
    split = receive(later_partner, producer="partner", payload={"event": "partner-2"})
    assert split.outcome == "CREATED" and split.continuation is None
    assert resolver.history(web) == (web_message,)
    assert resolver.history(partner) == (partner_message, later_partner)
