"""PostgreSQL app_role/RLS acceptance tests for FV1-CHANNELS-TEXT (UCV-07, ADR 0007–0009).

Exercises real migrations 0001–0015, ``store_transaction``, ``app_role`` RLS,
``SignedTextWebhookVerifier``, ``receive_verified_text_inbound``,
``conversation_repository``, ``work_repository``, ``execution_repository``,
``fulfillment_repository``, ``insight_repository``, ``apply_thread_event``,
``apply_handoff``, ``queue_customer_reply``, ``submit_customer_reply``, and
``case_intake.ingest_complaint_attachment``.
"""
from __future__ import annotations

from datetime import date
import json
from threading import Lock
from uuid import uuid4

import psycopg
import pytest

from connectors.messaging import (
    ChannelOptIn,
    ChannelOptInError,
    RawWebhookRequest,
    ScopeMismatchError,
    SignatureVerificationError,
    SignedTextWebhookVerifier,
    TextChannelAdapter,
    VerifiedDeliveryReceiptEnvelope,
    VerifiedExternalConversationCloseEnvelope,
    WebhookAccountConfig,
    compute_webhook_signature,
    default_text_capabilities,
)
from db.repository import (
    case_repository,
    conversation_repository,
    db,
    execution_repository,
    fulfillment_repository,
    full_v1,
    insight_repository,
    work_repository,
)
from db.repository.full_v1 import thread_scope
from db.seeds import full_v1 as seed
from services.conversations.case_intake import ingest_complaint_attachment
from services.conversations.delivery import DeliveryReceipt, submit_customer_reply
from services.conversations.durable import (
    IdentityIds,
    PersistentIdentityResolver,
    apply_handoff,
    append_verified_identity,
    queue_customer_reply,
    resume_after_return,
    revoke_identity,
)
from services.conversations.handoff import AiOutput, ContextItem, HandoffEvent, HandoffState
from services.conversations.identity_resolution import CaseView, IdentityResolver, Message, Subject, VerifiedLink
from services.conversations.ingress import receive_verified_text_inbound
from services.conversations.outbound import OrderTerms, ReplyAccess
from services.conversations.ownership import LeaseEvent, apply_thread_event
from services.conversations.text import (
    TextThreadBinding,
    apply_external_conversation_close,
    create_text_reply_draft,
    ingest_text_inbound,
    prepare_text_ai_reply_event,
)
from tests.db.full_v1_authorization.test_identity_link_reader import _binding, _grant


START = "2020-01-01T00:00:00Z"
VERIFIED = "2020-01-01T00:01:00Z"
NOW = "2026-12-21T10:00:00Z"
LATER = "2026-12-21T10:05:00Z"
END = "2099-01-01T00:00:00Z"
SYNTHETIC_SECRET = "pg-fixture-hmac-key-not-real-01"


def uid() -> str:
    return str(uuid4())


def ref(tenant_id: str, value: str) -> dict[str, str]:
    return {"tenant_id": tenant_id, "id": value}


def _signed_headers(channel_type: str, raw_body: bytes, *, timestamp: str = NOW) -> dict[str, str]:
    sig = compute_webhook_signature(
        channel_type,
        signing_secret=SYNTHETIC_SECRET,
        raw_body=raw_body,
        timestamp=timestamp if channel_type != "LINE" else None,
    )
    if channel_type == "LINE":
        return {"X-Line-Signature": sig}
    if channel_type == "WEB":
        return {"X-Webhook-Signature": sig, "X-Webhook-Timestamp": timestamp}
    return {"X-Email-Signature": sig, "X-Email-Timestamp": timestamp}


def _setup_stores(conn, admin_database_url: str, *, extra_actors: tuple[str, ...] = ()):
    namespace = uuid4()
    actor = uid()
    with conn.transaction():
        login, role = conn.execute("SELECT session_user,current_user").fetchone()
        assert role == "app_role" and login != role
    north = seed.ids(namespace, "north")
    south = seed.ids(namespace, "south")
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, login)
        for extra in extra_actors:
            admin.execute(
                "INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,%s)",
                (north["store"], extra, login),
            )
    return actor, north, south


def _register_text_room(
    conn,
    store: dict[str, str],
    *,
    thread_id: str,
    channel: str,
    conversation_id: str | None = None,
    session_id: str | None = None,
    account_id: str | None = None,
    source_id: str | None = None,
    external_ref: str | None = None,
    provider_ref: str | None = None,
    case_ids: list[str] | None = None,
    session_case: str | None = None,
):
    account_id = account_id or uid()
    source_id = source_id or uid()
    conversation_id = conversation_id or uid()
    session_id = session_id or uid()
    external_ref = external_ref or conversation_id
    provider_ref = provider_ref or session_id
    conn.execute(
        "INSERT INTO source_account VALUES (%s,%s,%s,%s)",
        (store["store"], account_id, source_id, channel),
    )
    conversation_repository.register_session(
        conn,
        thread_id=thread_id,
        conversation_id=conversation_id,
        session_id=session_id,
        account_id=account_id,
        channel=channel,
        external_ref=external_ref,
        provider_ref=provider_ref,
        case_ids=case_ids if case_ids is not None else [store["case"]],
        session_case=session_case,
    )
    return {
        "account_id": account_id,
        "source_id": source_id,
        "conversation_id": conversation_id,
        "session_id": session_id,
        "external_ref": external_ref,
        "provider_ref": provider_ref,
    }


class _CountingResolver:
    def __init__(self, tenant_id: str, case_id: str, view_traveler: str = "traveler-1"):
        self.tenant_id = tenant_id
        self.case_id = case_id
        self.view = CaseView(tenant_id, case_id, view_traveler, (), ())
        self.calls: list[str] = []
        self._lock = Lock()

    def resolve(self, message: Message) -> CaseView | None:
        with self._lock:
            self.calls.append(message.source_event_id)
        return self.view


def test_signed_text_webhook_ingress_replay_conflict_wrong_account_and_attachment_pg(
    conn, admin_database_url, app_database_url,
):
    """[text_mapping] V1-AT-045/053, UCV-AT-011: signed LINE/WEB/EMAIL ingress over real RLS."""
    actor, north, south = _setup_stores(conn, admin_database_url)
    tenant = north["store"]
    thread_id = uid()

    rooms: dict[str, dict[str, str]] = {}
    adapters: dict[str, TextChannelAdapter] = {}
    bindings: dict[str, TextThreadBinding] = {}
    accounts: dict[str, WebhookAccountConfig] = {}

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        for channel in ("LINE", "WEB", "EMAIL"):
            room = _register_text_room(conn, north, thread_id=thread_id, channel=channel)
            rooms[channel] = room
            adapter = TextChannelAdapter(
                tenant_id=tenant,
                account_id=room["account_id"],
                environment="MOCK",
                channel_type=channel,
                producer=f"pg-{channel.lower()}",
                capabilities=default_text_capabilities(channel),
                external_inbox_ref=f"inbox-{channel.lower()}",
            )
            adapters[channel] = adapter
            bindings[channel] = TextThreadBinding(
                tenant_id=tenant,
                environment="MOCK",
                thread_id=thread_id,
                conversation_id=room["conversation_id"],
                session_id=room["session_id"],
                actor_id=actor,
                correlation_id=uid(),
                case_id=north["case"],
            )
            accounts[channel.lower()] = WebhookAccountConfig(
                route_key=channel.lower(),
                adapter=adapter,
                signing_secret=SYNTHETIC_SECRET,
                require_timestamp=(channel != "LINE"),
            )

    verifier = SignedTextWebhookVerifier(
        accounts,
        resolve_binding=lambda adapter, _env: bindings[adapter.channel_type],
        clock=lambda: NOW,
    )
    resolver = _CountingResolver(tenant, north["case"])
    acks: list[tuple[str, str]] = []

    def make_ack(source_event_id: str, producer: str):
        def acknowledge(receipt):
            with db.connect(app_database_url) as reader, full_v1.store_transaction(
                reader, tenant_id=tenant, actor_id=actor
            ):
                row = reader.execute(
                    """SELECT id::text, processing_status FROM inbox_event
                       WHERE tenant_id=%s AND producer=%s AND source_event_id=%s""",
                    (tenant, producer, source_event_id),
                ).fetchone()
                event_row = reader.execute(
                    "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND inbox_id=%s",
                    (tenant, receipt.inbox_event_id),
                ).fetchone()
            assert row == (receipt.inbox_event_id, "PROCESSED")
            assert event_row == (1,)
            acks.append((source_event_id, receipt.outcome))

        return acknowledge

    # 1. Bad signature, tampered body, and wrong account fail BEFORE any DB write.
    good_payload = {
        "source_event_id": "bad-sig-1",
        "external_conversation_ref": rooms["WEB"]["external_ref"],
        "provider_session_ref": rooms["WEB"]["provider_ref"],
        "external_actor_ref": "guest-1",
        "external_inbox_ref": "inbox-web",
        "occurred_at": NOW,
        "text": "invalid",
        "content_ref_id": uid(),
    }
    good_bytes = json.dumps(good_payload, separators=(",", ":")).encode("utf-8")
    with pytest.raises(SignatureVerificationError):
        receive_verified_text_inbound(
            conn,
            verifier=verifier,
            raw_event=RawWebhookRequest("WEB", "web", {"X-Webhook-Signature": "sha256=bad", "X-Webhook-Timestamp": NOW}, good_bytes, NOW),
            resolver=resolver,
            inbox_event_id=uid(),
            processed_at=NOW,
            acknowledge=make_ack("bad-sig-1", "pg-web"),
        )
    wrong_tenant_bytes = json.dumps(dict(good_payload, tenant_id=south["store"]), separators=(",", ":")).encode("utf-8")
    with pytest.raises(ScopeMismatchError):
        receive_verified_text_inbound(
            conn,
            verifier=verifier,
            raw_event=RawWebhookRequest("WEB", "web", _signed_headers("WEB", wrong_tenant_bytes), wrong_tenant_bytes, NOW),
            resolver=resolver,
            inbox_event_id=uid(),
            processed_at=NOW,
            acknowledge=make_ack("bad-sig-1", "pg-web"),
        )
    assert acks == []
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("SELECT count(*) FROM inbox_event").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM conversation_event").fetchone() == (0,)

    # 2. Valid signed LINE / WEB / EMAIL webhooks commit inbox+event+outbox BEFORE ACK.
    for channel in ("LINE", "WEB", "EMAIL"):
        source_id = f"{channel.lower()}-evt-1"
        body = json.dumps(
            {
                "source_event_id": source_id,
                "external_conversation_ref": rooms[channel]["external_ref"],
                "provider_session_ref": rooms[channel]["provider_ref"],
                "external_actor_ref": f"{channel.lower()}-guest",
                "external_inbox_ref": f"inbox-{channel.lower()}",
                "occurred_at": NOW,
                "text": f"{channel} hello",
                "content_ref_id": uid(),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        res = receive_verified_text_inbound(
            conn,
            verifier=verifier,
            raw_event=RawWebhookRequest(channel, channel.lower(), _signed_headers(channel, body), body, NOW),
            resolver=resolver,
            inbox_event_id=uid(),
            processed_at=NOW,
            acknowledge=make_ack(source_id, f"pg-{channel.lower()}"),
        )
        assert res.receipt.outcome == "CREATED"
        assert res.acknowledged is True

    # 3. Same-key replay returns DUPLICATE and re-ACKs without re-running continuation.
    line_body = json.dumps(
        {
            "source_event_id": "line-evt-1",
            "external_conversation_ref": rooms["LINE"]["external_ref"],
            "provider_session_ref": rooms["LINE"]["provider_ref"],
            "external_actor_ref": "line-guest",
            "external_inbox_ref": "inbox-line",
            "occurred_at": NOW,
            "text": "LINE hello",
            "content_ref_id": uid(),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    dup = receive_verified_text_inbound(
        conn,
        verifier=verifier,
        raw_event=RawWebhookRequest("LINE", "line", _signed_headers("LINE", line_body), line_body, NOW),
        resolver=resolver,
        inbox_event_id=uid(),
        processed_at=NOW,
        acknowledge=make_ack("line-evt-1", "pg-line"),
    )
    assert dup.receipt.outcome == "DUPLICATE" and dup.continuation is None
    assert resolver.calls == ["line-evt-1", "web-evt-1", "email-evt-1"]

    # 4. Same-key changed body is quarantined as CONFLICT and never ACKed.
    conflict_body = json.dumps(
        {
            "source_event_id": "line-evt-1",
            "external_conversation_ref": rooms["LINE"]["external_ref"],
            "provider_session_ref": rooms["LINE"]["provider_ref"],
            "external_actor_ref": "line-guest",
            "external_inbox_ref": "inbox-line",
            "occurred_at": NOW,
            "text": "LINE tampered",
            "content_ref_id": uid(),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    conflict = receive_verified_text_inbound(
        conn,
        verifier=verifier,
        raw_event=RawWebhookRequest("LINE", "line", _signed_headers("LINE", conflict_body), conflict_body, NOW),
        resolver=resolver,
        inbox_event_id=uid(),
        processed_at=NOW,
        acknowledge=make_ack("line-evt-1", "pg-line"),
    )
    assert conflict.receipt.outcome == "CONFLICT" and conflict.acknowledged is False
    assert acks == [
        ("line-evt-1", "CREATED"),
        ("web-evt-1", "CREATED"),
        ("email-evt-1", "CREATED"),
        ("line-evt-1", "DUPLICATE"),
    ]

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        seqs = conn.execute(
            "SELECT sequence, channel_sequence, envelope#>>'{source_event_id}' FROM conversation_event "
            "WHERE tenant_id=%s AND thread_id=%s ORDER BY sequence",
            (tenant, thread_id),
        ).fetchall()
        assert seqs == [(1, 1, "line-evt-1"), (2, 1, "web-evt-1"), (3, 1, "email-evt-1")]
        assert conn.execute(
            "SELECT count(*) FROM inbox_event_conflict WHERE tenant_id=%s", (tenant,)
        ).fetchone() == (1,)

        # 5. Complaint attachment remains COMPLAINT_EVIDENCE and DB forbids promoting to AVAILABLE.
        asset_id = uid()
        asset = ingest_complaint_attachment(
            conn,
            tenant_id=tenant,
            asset_id=asset_id,
            source_ref="inbox:line-evt-1",
            content=b"synthetic complaint photo",
            media_kind="IMAGE",
        )
        assert asset["source_scope"] == "COMPLAINT_EVIDENCE"
        assert insight_repository.asset_has_invalid_ancestor(conn, tenant_id=tenant, asset_id=asset_id)
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(
                "UPDATE asset SET lifecycle_status='AVAILABLE' WHERE tenant_id=%s AND id=%s",
                (tenant, asset_id),
            )

    # 6. RLS isolation: south store sees zero rows from north.
    with full_v1.store_transaction(conn, tenant_id=south["store"], actor_id=actor):
        assert conn.execute("SELECT count(*) FROM conversation_thread").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM conversation_event").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM inbox_event").fetchone() == (0,)


def test_cross_channel_same_thread_date_change_revocation_and_external_close_preserves_work_pg(
    conn, admin_database_url, app_database_url,
):
    """[same_thread] V1-AT-010..013/035, UCV-AT-001..004: shared thread, demand revision, revoke & external close."""
    actor, north, _south = _setup_stores(conn, admin_database_url)
    tenant = north["store"]
    thread_id = uid()
    shared_subject = uid()

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        seed.itinerary(conn, north)
        line_room = _register_text_room(conn, north, thread_id=thread_id, channel="LINE")
        web_room = _register_text_room(conn, north, thread_id=thread_id, channel="WEB")

        # 1. Provisional unverified subject cannot resolve Case or replay Thread events.
        unverified_subject = Subject(tenant, f"WEB:{web_room['account_id']}:MOCK", "same-name-guest")
        provisional_resolver = PersistentIdentityResolver(conn, lambda _s: None)
        assert provisional_resolver.resolve(
            Message(unverified_subject, "prov-1", web_room["conversation_id"], "Same Name", "order?", north["case"])
        ) is None

        # 2. Issue VERIFIED links + session grants on LINE and WEB for same subject & Case.
        line_link = _grant(
            conn, north, session=line_room["session_id"], conversation=line_room["conversation_id"], subject=shared_subject
        )
        web_link = _grant(
            conn, north, session=web_room["session_id"], conversation=web_room["conversation_id"], subject=shared_subject
        )
        line_event = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "event_id": uid(),
            "session": ref(tenant, line_room["session_id"]),
            "case": ref(tenant, north["case"]),
            "sequence": 1,
            "aggregate_version": 1,
            "channel_sequence": 1,
            "occurred_at": START,
            "received_at": VERIFIED,
            "causation_id": None,
            "correlation_id": uid(),
            "actor": {"actor_kind": "CUSTOMER", "actor_id": shared_subject},
            "visibility": "traveler_visible",
            "event_type": "INBOUND_MESSAGE",
            "producer": "pg-line",
            "source_event_id": "line-shared-1",
            "content_hash": "a" * 64,
            "content_ref": ref(tenant, uid()),
            "retention": "RETAINED",
            "identity_grant": line_link["identity_grant"],
        }
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=line_room["account_id"], expected_revision=0, event=line_event
        ) == "CREATED"

        # WEB replays the exact LINE event from the shared thread/case/quote/work.
        web_replay = conversation_repository.replay(
            conn,
            thread_id=thread_id,
            case_id=north["case"],
            session_id=web_room["session_id"],
            subject_id=shared_subject,
            channel_identity_id=web_link["identity"]["channel_identity"]["id"],
            resource_id=north["order"],
            purpose="BOOK",
        )
        assert [row["event_id"] for row in web_replay] == [line_event["event_id"]]
        quote = fulfillment_repository.get_quote_snapshot(conn, tenant_id=tenant, quote_id=north["quote"])
        assert quote is not None and quote["total_amount_minor_units"] == "1800" and quote["total_currency"] == "TWD"

        # 3. Date change bumps Case.demand_revision -> old proposal binding is rejected.
        stale_binding = _binding(web_link, session=web_room["session_id"], thread=thread_id)
        stale_binding.update(
            thread_revision=1,
            work=ref(tenant, north["work"]),
            owner=ref(tenant, actor),
            demand_revision=1,
        )
        execution_repository.assert_agent_revisions(conn, stale_binding)
        new_demand_rev = case_repository.revise_demand(conn, tenant_id=tenant, case_id=north["case"])
        assert new_demand_rev == 2
        fulfillment_repository.create_quote_snapshot(
            conn,
            tenant_id=tenant,
            quote_id=uid(),
            case_id=north["case"],
            content={"service_date": "2027-01-20", "promise": "改期後新條件"},
            content_hash="b" * 64,
            total_amount_minor_units="2200",
            total_currency="TWD",
            total_currency_scale_ref="iso4217-TWD",
        )
        with pytest.raises(ValueError, match="stale case or work"):
            execution_repository.assert_agent_revisions(conn, stale_binding)
        assert conn.execute(
            "SELECT count(*) FROM order_record WHERE tenant_id=%s AND case_id=%s", (tenant, north["case"])
        ).fetchone() == (1,)

    # 4. Revoking WEB identity_link blocks replay on a fresh connection while keeping history.
    with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, tenant_id=tenant, actor_id=actor):
        web_ids = IdentityIds(
            web_link["identity"]["link"]["id"],
            web_room["conversation_id"],
            web_link["identity"]["channel_identity"]["id"],
            shared_subject,
            uid(),
            web_link["identity"]["proof"]["id"],
        )
        revoke_identity(fresh, tenant_id=tenant, case_id=north["case"], ids=web_ids, revocation_id=uid())
        assert conversation_repository.replay(
            fresh,
            thread_id=thread_id,
            case_id=north["case"],
            session_id=web_room["session_id"],
            subject_id=shared_subject,
            channel_identity_id=web_ids.channel_identity_id,
            resource_id=north["order"],
            purpose="BOOK",
        ) == []
        assert fresh.execute(
            "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (tenant, thread_id),
        ).fetchone() == (1,)

        # 5. External desk close transitions reply_lease & session to CLOSED without closing Work/Case.
        initial_lease = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "thread": ref(tenant, thread_id),
            "owner": ref(tenant, actor),
            "owner_epoch": 1,
            "state": "AI_ACTIVE",
            "handoff_attempt": None,
            "accepted_evidence": None,
            "connected_evidence": None,
            "expires_at": END,
        }
        thread_scope.append_lease(fresh, initial_lease, expected_epoch=0)
        closed_lease = apply_thread_event(
            fresh,
            LeaseEvent(event_id=uid(), thread=ref(tenant, thread_id), expected_epoch=1, kind="CLOSE"),
        )
        assert closed_lease["state"] == "CLOSED"

        work_row = work_repository.get_work(fresh, tenant_id=tenant, work_id=north["work"])
        case_row = case_repository.get_case(fresh, tenant_id=tenant, case_id=north["case"])
        assert work_row is not None and work_row["status"] == "RUNNING"
        assert case_row is not None and case_row["status"] == "OPEN"
        snap = work_repository.resume_snapshot(fresh, tenant, north["case"], thread_id).fetchone()[0]
        assert any(item["id"] == north["work"] for item in snap["work"])

    # Also verify pure-model external close helper keeps open_work_ids intact.
    web_adapter = TextChannelAdapter(
        tenant_id=tenant,
        account_id=web_room["account_id"],
        environment="MOCK",
        channel_type="WEB",
        producer="pg-web",
        capabilities=default_text_capabilities("WEB"),
    )
    web_binding = TextThreadBinding(
        tenant_id=tenant,
        environment="MOCK",
        thread_id=thread_id,
        conversation_id=web_room["conversation_id"],
        session_id=web_room["session_id"],
        actor_id=actor,
        correlation_id=uid(),
        case_id=north["case"],
    )
    from connectors.messaging import VerifiedInboundTextEnvelope

    inbound_mem = ingest_text_inbound(
        adapter=web_adapter,
        envelope=VerifiedInboundTextEnvelope(
            tenant_id=tenant,
            account_id=web_room["account_id"],
            environment="MOCK",
            channel_type="WEB",
            producer="pg-web",
            source_event_id="mem-web-1",
            external_conversation_ref=web_room["external_ref"],
            provider_session_ref=web_room["provider_ref"],
            external_actor_ref="guest-1",
            occurred_at=NOW,
            received_at=NOW,
            text="hello",
            raw_source={"id": "mem-web-1"},
            signature_verified=True,
            signature_ref="sig-1",
            content_ref_id=uid(),
        ),
        binding=web_binding,
        event_id=uid(),
    )
    close_res = apply_external_conversation_close(
        adapter=web_adapter,
        thread=inbound_mem.thread,
        envelope=VerifiedExternalConversationCloseEnvelope(
            tenant_id=tenant,
            account_id=web_room["account_id"],
            environment="MOCK",
            channel_type="WEB",
            producer="pg-web",
            source_event_id="desk-close-1",
            external_conversation_ref=web_room["external_ref"],
            provider_session_ref=web_room["provider_ref"],
            external_status="RESOLVED",
            occurred_at=LATER,
            received_at=LATER,
            raw_source={"status": "RESOLVED"},
            signature_verified=True,
            signature_ref="sig-2",
        ),
        session_id=web_room["session_id"],
        open_work_ids=(north["work"],),
    )
    assert close_res.thread["sessions"][0]["status"] == "CLOSED"
    assert close_res.open_work_ids == (north["work"],)
    assert close_res.works_closed == ()
    assert close_res.case_closed is False


def test_text_human_claim_blocks_late_ai_and_return_rereads_case_and_retry_only_delivers_pg(
    conn, admin_database_url,
):
    """[text_handoff] V1-AT-014/049, UCV-AT-005: INBOX claim, late AI fence, return reread & delivery-only retry."""
    ai_actor_id = uid()
    staff_id = uid()
    _actor, north, _south = _setup_stores(conn, admin_database_url, extra_actors=(ai_actor_id, staff_id))
    tenant = north["store"]
    thread_id = uid()
    unknown_task_id = uid()
    subject_id = uid()
    reply_event_id = uid()
    ai_thread_event_id = uid()

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ai_actor_id):
        web_room = _register_text_room(conn, north, thread_id=thread_id, channel="WEB")
        link = _grant(
            conn, north, session=web_room["session_id"], conversation=web_room["conversation_id"], subject=subject_id
        )
        # Ensure quote has full order-terms content so ORDER_TERMS rendering works cleanly.
        quote_id = uid()
        order_id = uid()
        fulfillment_repository.create_quote_snapshot(
            conn,
            tenant_id=tenant,
            quote_id=quote_id,
            case_id=north["case"],
            content={
                "service_date": "2026-12-28",
                "timezone": "Asia/Taipei",
                "meeting_point": "LOBBY",
                "restrictions": ["NO_MEALS"],
            },
            content_hash="c" * 64,
            total_amount_minor_units="2480",
            total_currency="TWD",
            total_currency_scale_ref="scale-v1",
        )
        fulfillment_repository.create_order(
            conn,
            tenant_id=tenant,
            order_id=order_id,
            case_id=north["case"],
            quote_id=quote_id,
            total_amount_minor_units="2480",
            total_currency="TWD",
            total_currency_scale_ref="scale-v1",
        )
        conn.execute(
            "UPDATE order_record SET status='CONFIRMED' WHERE tenant_id=%s AND id=%s",
            (tenant, order_id),
        )
        execution_repository.create_execution_task(
            conn,
            tenant_id=tenant,
            task_id=unknown_task_id,
            work_id=north["work"],
            kind="ACTION",
            operation="booking.create",
            business_key="booking:text-reconcile-1",
            request_hash="d" * 64,
            request_snapshot={},
            postcondition_version="v1",
            postcondition={},
        )
        execution_repository.update_task_status(
            conn,
            tenant_id=tenant,
            task_id=unknown_task_id,
            expected_revision=1,
            new_status="UNKNOWN",
        )
        initial_lease = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "thread": ref(tenant, thread_id),
            "owner": ref(tenant, ai_actor_id),
            "owner_epoch": 1,
            "state": "AI_ACTIVE",
            "handoff_attempt": None,
            "accepted_evidence": None,
            "connected_evidence": None,
            "expires_at": END,
        }
        thread_scope.append_lease(conn, initial_lease, expected_epoch=0)

        # Unsent draft does NOT append to conversation_event.
        inbound_event = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "event_id": uid(),
            "session": ref(tenant, web_room["session_id"]),
            "case": ref(tenant, north["case"]),
            "sequence": 1,
            "aggregate_version": 1,
            "channel_sequence": 1,
            "occurred_at": START,
            "received_at": VERIFIED,
            "causation_id": None,
            "correlation_id": uid(),
            "actor": {"actor_kind": "CUSTOMER", "actor_id": subject_id},
            "visibility": "traveler_visible",
            "event_type": "INBOUND_MESSAGE",
            "producer": "pg-web",
            "source_event_id": "web-handoff-1",
            "content_hash": "a" * 64,
            "content_ref": ref(tenant, uid()),
            "retention": "RETAINED",
            "identity_grant": link["identity_grant"],
        }
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=web_room["account_id"], expected_revision=0, event=inbound_event
        ) == "CREATED"
        web_adapter = TextChannelAdapter(
            tenant_id=tenant,
            account_id=web_room["account_id"],
            environment="MOCK",
            channel_type="WEB",
            producer="pg-web",
            capabilities=default_text_capabilities("WEB"),
        )
        draft = create_text_reply_draft(
            adapter=web_adapter,
            thread={
                "schema_version": "1.1",
                "tenant_id": tenant,
                "thread": ref(tenant, thread_id),
                "revision": 1,
                "environment": "MOCK",
                "cases": [ref(tenant, north["case"])],
                "conversations": [
                    {
                        "schema_version": "1.1",
                        "tenant_id": tenant,
                        "conversation": ref(tenant, web_room["conversation_id"]),
                        "channel_type": "WEB",
                        "external_ref": web_room["external_ref"],
                        "account": ref(tenant, web_room["account_id"]),
                    }
                ],
                "sessions": [
                    {
                        "schema_version": "1.0",
                        "tenant_id": tenant,
                        "session": ref(tenant, web_room["session_id"]),
                        "conversation": ref(tenant, web_room["conversation_id"]),
                        "provider_session_ref": web_room["provider_ref"],
                        "status": "ACTIVE",
                    }
                ],
                "events": [inbound_event],
            },
            session_id=web_room["session_id"],
            draft_id=uid(),
            author_kind="AI_AGENT",
            author_id=ai_actor_id,
            text="未送出草稿",
            created_at=NOW,
            base_owner_epoch=1,
            base_owner_revision=0,
            case_id=north["case"],
        )
        assert draft.is_sent is False
        assert conn.execute(
            "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (tenant, thread_id),
        ).fetchone() == (1,)

        # Human claim via REQUEST -> QUEUE -> CLAIM (INBOX) + Case TAKEOVER.
        attempt = ref(tenant, uid())
        accepted = ref(tenant, uid())
        connected = ref(tenant, uid())
        apply_thread_event(
            conn,
            LeaseEvent(event_id=uid(), thread=ref(tenant, thread_id), expected_epoch=1, kind="REQUEST", attempt=attempt),
        )
        apply_thread_event(
            conn,
            LeaseEvent(event_id=uid(), thread=ref(tenant, thread_id), expected_epoch=2, kind="QUEUE", attempt=attempt),
        )
        claim_ev = LeaseEvent(
            event_id=uid(),
            thread=ref(tenant, thread_id),
            expected_epoch=3,
            kind="CLAIM",
            source="INBOX",
            attempt=attempt,
            actor=ref(tenant, staff_id),
            accepted_evidence=accepted,
            connected_evidence=connected,
        )
        claimed = apply_thread_event(
            conn,
            claim_ev,
            read_evidence=lambda _src, _eid: {
                "thread": ref(tenant, thread_id),
                "attempt": attempt,
                "actor": ref(tenant, staff_id),
                "expected_epoch": 3,
                "accepted": accepted,
                "connected": connected,
                "outcome": "CLAIMED",
            },
        )
        assert claimed["state"] == "HUMAN_ACTIVE" and claimed["owner_epoch"] == 4
        taken = apply_handoff(
            conn,
            event=HandoffEvent(tenant, north["case"], uid(), "TAKEOVER", 0),
            work_id=north["work"],
            owner={"actor_kind": "HUMAN", "actor_id": staff_id},
            occurred_at=NOW,
        )
        assert taken.mode == "HUMAN" and taken.version == 1

    # Human records internal note; traveler replay must NOT expose it.
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=staff_id):
        internal_note = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "event_id": uid(),
            "session": ref(tenant, web_room["session_id"]),
            "case": ref(tenant, north["case"]),
            "sequence": 2,
            "aggregate_version": 2,
            "channel_sequence": 2,
            "occurred_at": NOW,
            "received_at": NOW,
            "causation_id": inbound_event["event_id"],
            "correlation_id": uid(),
            "actor": {
                "actor_kind": "EMPLOYEE",
                "actor_id": staff_id,
                "on_behalf_of_case_owner_revision": 1,
            },
            "visibility": "internal",
            "event_type": "HUMAN_RESPONSE",
            "content_ref": ref(tenant, uid()),
            "content_hash": "e" * 64,
            "retention": "RETAINED",
            "owner_revision": 1,
            "owner_epoch": 4,
            "identity_grant": link["identity_grant"],
        }
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=web_room["account_id"], expected_revision=1, event=internal_note
        ) == "CREATED"
        visible = conversation_repository.replay(
            conn,
            thread_id=thread_id,
            case_id=north["case"],
            session_id=web_room["session_id"],
            subject_id=subject_id,
            channel_identity_id=link["identity"]["channel_identity"]["id"],
            resource_id=north["order"],
            purpose="BOOK",
        )
        assert [row["event_id"] for row in visible] == [inbound_event["event_id"]]

    # Late AI from epoch 1 / revision 0 is blocked at queue, submit, and append_event.
    ids = IdentityIds(
        link["identity"]["link"]["id"],
        web_room["conversation_id"],
        link["identity"]["channel_identity"]["id"],
        subject_id,
        uid(),
        link["identity"]["proof"]["id"],
    )
    subject = Subject(tenant, f"WEB:{web_room['account_id']}:MOCK", subject_id)
    resolver = PersistentIdentityResolver(conn, lambda value: ids if value == subject else None)
    stale_binding = _binding(link, session=web_room["session_id"], thread=thread_id)
    stale_binding.update(owner=ref(tenant, ai_actor_id), owner_epoch=1)
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ai_actor_id):
        assert queue_customer_reply(
            conn,
            subject=subject,
            output=AiOutput(tenant, north["case"], "REPLY", "late-ai", 0),
            resolver=resolver,
            event_id=uid(),
            occurred_at=NOW,
            reply_kwargs={"locale": "zh-TW", "purpose": "COMPLAINT", "scale_for": lambda *_: 0},
            reply_binding=stale_binding,
        ) is None
        with pytest.raises(PermissionError, match="reply lease"):
            conversation_repository.append_event(
                conn,
                thread_id=thread_id,
                account_id=web_room["account_id"],
                expected_revision=2,
                event={
                    "schema_version": "1.1",
                    "tenant_id": tenant,
                    "event_id": uid(),
                    "session": ref(tenant, web_room["session_id"]),
                    "case": ref(tenant, north["case"]),
                    "sequence": 3,
                    "aggregate_version": 3,
                    "channel_sequence": 3,
                    "occurred_at": NOW,
                    "received_at": NOW,
                    "causation_id": inbound_event["event_id"],
                    "correlation_id": uid(),
                    "actor": {
                        "actor_kind": "AI_AGENT",
                        "actor_id": ai_actor_id,
                        "on_behalf_of_case_owner_revision": 0,
                    },
                    "visibility": "traveler_visible",
                    "event_type": "AI_RESPONSE",
                    "content_ref": ref(tenant, uid()),
                    "content_hash": "f" * 64,
                    "retention": "RETAINED",
                    "owner_revision": 0,
                    "owner_epoch": 1,
                },
            )
    late_sent: list[str] = []
    with pytest.raises(PermissionError, match="reply lease"):
        submit_customer_reply(
            conn,
            binding=stale_binding,
            reply_event_id=uid(),
            attempt_id=uid(),
            retry_key="late-ai-retry",
            correlation_id=uid(),
            payload={"text": "stale"},
            occurred_at=NOW,
            submit=lambda: late_sent.append("send"),  # type: ignore[arg-type,return-value]
        )
    assert late_sent == []

    # Human RETURN (actor_id must match current lease owner = staff_id).
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=staff_id):
        pending_resume = apply_thread_event(
            conn,
            LeaseEvent(
                event_id=uid(),
                thread=ref(tenant, thread_id),
                expected_epoch=4,
                kind="RETURN",
                attempt=attempt,
                actor=ref(tenant, staff_id),
            ),
        )
        assert pending_resume["state"] == "AI_RESUME_PENDING" and pending_resume["owner_epoch"] == 5
        returned = apply_handoff(
            conn,
            event=HandoffEvent(tenant, north["case"], uid(), "RETURN", 1),
            work_id=north["work"],
            owner={"actor_kind": "AI_AGENT", "actor_id": ai_actor_id},
            occurred_at=LATER,
        )
        assert returned.mode == "AI" and returned.version == 2

    # AI re-reads case/work/UNKNOWN task, resumes at epoch 6, and queues a fresh reply.
    fresh_binding = dict(stale_binding, owner_epoch=6, owner_revision=2)
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ai_actor_id):
        plan = resume_after_return(
            conn,
            subject=subject,
            case_id=north["case"],
            resolver=resolver,
            items=(ContextItem(north["work"], "WORK", True), ContextItem("private", "NOTE", False)),
        )
        assert plan is not None and plan.pending_checks == ("booking:text-reconcile-1",)
        assert plan.context == (ContextItem(north["work"], "WORK", True),)
        resumed = apply_thread_event(
            conn,
            LeaseEvent(
                event_id=uid(),
                thread=ref(tenant, thread_id),
                expected_epoch=5,
                kind="RESUME",
                attempt=attempt,
                actor=ref(tenant, ai_actor_id),
            ),
            resume_reader=lambda _name, _thread, _epoch: ref(tenant, uid()),
        )
        assert resumed["state"] == "AI_ACTIVE" and resumed["owner_epoch"] == 6

        queued_text = queue_customer_reply(
            conn,
            subject=subject,
            output=AiOutput(tenant, north["case"], "REPLY", "fresh-ai-turn", 2),
            resolver=resolver,
            event_id=reply_event_id,
            occurred_at=LATER,
            reply_kwargs={"locale": "zh-TW", "purpose": "ORDER_TERMS", "order_id": order_id, "scale_for": lambda *_: 0},
            reply_binding=fresh_binding,
        )
        assert queued_text is not None and "TWD 2480" in queued_text

    # Delivery retry: first UNKNOWN, reconcile -> DELIVERED without second submit or READ fabrication.
    submit_calls: list[str] = []
    delivery_kwargs = dict(
        binding=fresh_binding,
        reply_event_id=reply_event_id,
        attempt_id=uid(),
        retry_key="text-handoff-delivery-1",
        correlation_id=uid(),
        payload={"text": queued_text},
        occurred_at=LATER,
        submit=lambda: (
            submit_calls.append("submit")
            or DeliveryReceipt("UNKNOWN", None, "mock-v1", LATER, LATER)
        ),
    )
    assert submit_customer_reply(conn, **delivery_kwargs).status == "UNKNOWN"
    with pytest.raises(ValueError, match="unsupported delivery receipt status"):
        submit_customer_reply(
            conn,
            **delivery_kwargs,
            reconcile_unknown=lambda: DeliveryReceipt("READ", "forged", "mock-v1", LATER, LATER),
        )
    reconciled = submit_customer_reply(
        conn,
        **delivery_kwargs,
        reconcile_unknown=lambda: DeliveryReceipt("DELIVERED", "web-msg-final", "mock-v1", LATER, LATER),
    )
    assert reconciled.status == "DELIVERED" and submit_calls == ["submit"]

    # Record AI_RESPONSE + DELIVERY on thread; Work remains RUNNING and order count unchanged.
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ai_actor_id):
        ai_event = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "event_id": ai_thread_event_id,
            "session": ref(tenant, web_room["session_id"]),
            "case": ref(tenant, north["case"]),
            "sequence": 3,
            "aggregate_version": 3,
            "channel_sequence": 3,
            "occurred_at": LATER,
            "received_at": LATER,
            "causation_id": inbound_event["event_id"],
            "correlation_id": uid(),
            "actor": {
                "actor_kind": "AI_AGENT",
                "actor_id": ai_actor_id,
                "on_behalf_of_case_owner_revision": 2,
            },
            "visibility": "traveler_visible",
            "event_type": "AI_RESPONSE",
            "content_ref": ref(tenant, uid()),
            "content_hash": "a" * 64,
            "retention": "RETAINED",
            "owner_revision": 2,
            "owner_epoch": 6,
            "identity_grant": link["identity_grant"],
        }
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=web_room["account_id"], expected_revision=2, event=ai_event
        ) == "CREATED"
        delivery_event = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "event_id": uid(),
            "session": ref(tenant, web_room["session_id"]),
            "case": ref(tenant, north["case"]),
            "sequence": 4,
            "aggregate_version": 4,
            "channel_sequence": 4,
            "occurred_at": LATER,
            "received_at": LATER,
            "causation_id": ai_thread_event_id,
            "correlation_id": uid(),
            "actor": {"actor_kind": "CHANNEL_PRINCIPAL", "actor_id": uid()},
            "visibility": "internal",
            "event_type": "DELIVERY",
            "producer": "pg-web",
            "source_event_id": "deliv-final-1",
            "content_hash": "b" * 64,
            "content_ref": ref(tenant, uid()),
            "retention": "RETAINED",
            "delivery": {
                "schema_version": "1.0",
                "tenant_id": tenant,
                "attempt": 1,
                "status": "DELIVERED",
                "external_ref": "web-msg-final",
            },
        }
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=web_room["account_id"], expected_revision=3, event=delivery_event
        ) == "CREATED"
        assert conn.execute(
            "SELECT status, external_ref FROM response_delivery WHERE tenant_id=%s AND cause=%s",
            (tenant, ai_thread_event_id),
        ).fetchall() == [("DELIVERED", "web-msg-final")]
        work_row = work_repository.get_work(conn, tenant_id=tenant, work_id=north["work"])
        assert work_row is not None and work_row["status"] == "RUNNING"
        assert conn.execute(
            "SELECT count(*) FROM execution_task WHERE tenant_id=%s", (tenant,)
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT count(*) FROM order_record WHERE tenant_id=%s AND case_id=%s", (tenant, north["case"])
        ).fetchone() == (2,)  # seeded order + confirmed order created above


def test_text_channel_opt_in_and_original_source_traceability_pg(conn, admin_database_url):
    """[text_mapping][text_handoff] Opt-in fence prevents unauthorized AI_RESPONSE; evidence_link keeps source."""
    actor, north, _south = _setup_stores(conn, admin_database_url)
    tenant = north["store"]
    thread_id = uid()

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        line_room = _register_text_room(conn, north, thread_id=thread_id, channel="LINE")
        source_version_id = uid()
        source_ref = {
            "schema_version": "1.0",
            "tenant_id": tenant,
            "source": ref(tenant, line_room["source_id"]),
            "account": ref(tenant, line_room["account_id"]),
            "scope": ref(tenant, tenant),
            "external_ref": "line-source-1",
            "source_revision": "etag-1",
            "observed_at": NOW,
            "purpose": "QUOTE",
            "usage": "ACTIVE",
        }
        full_v1.record_source(
            conn, source_ref, version_id=source_version_id, revision=1, fragment_ref="line:terms", confirmed=True
        )
        ai_lease = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "thread": ref(tenant, thread_id),
            "owner": ref(tenant, actor),
            "owner_epoch": 1,
            "state": "AI_ACTIVE",
            "handoff_attempt": None,
            "accepted_evidence": None,
            "connected_evidence": None,
            "expires_at": END,
        }
        thread_scope.append_lease(conn, ai_lease, expected_epoch=0)

        adapter = TextChannelAdapter(
            tenant_id=tenant,
            account_id=line_room["account_id"],
            environment="MOCK",
            channel_type="LINE",
            producer="pg-line",
            capabilities=default_text_capabilities("LINE"),
            external_inbox_ref="inbox-line-optin",
        )
        binding = TextThreadBinding(
            tenant_id=tenant,
            environment="MOCK",
            thread_id=thread_id,
            conversation_id=line_room["conversation_id"],
            session_id=line_room["session_id"],
            actor_id=actor,
            correlation_id=uid(),
            case_id=north["case"],
        )
        subject = Subject(tenant, adapter.channel_scope_id, "line-traveler")
        link = VerifiedLink(subject, "traveler-1", "proof-1")
        view = CaseView(tenant, north["case"], "traveler-1", ("order-1",), (north["work"],))
        resolver = IdentityResolver(
            lambda value: link if value == subject else None,
            lambda *scope: view if scope == (tenant, north["case"], "traveler-1") else None,
        )
        from connectors.messaging import VerifiedInboundTextEnvelope

        inbound = ingest_text_inbound(
            adapter=adapter,
            envelope=VerifiedInboundTextEnvelope(
                tenant_id=tenant,
                account_id=line_room["account_id"],
                environment="MOCK",
                channel_type="LINE",
                producer="pg-line",
                source_event_id="line-optin-in-1",
                external_conversation_ref=line_room["external_ref"],
                provider_session_ref=line_room["provider_ref"],
                external_actor_ref="line-traveler",
                occurred_at=NOW,
                received_at=NOW,
                text="查詢取消規定",
                raw_source={"id": "line-optin-in-1"},
                signature_verified=True,
                signature_ref="sig-1",
                content_ref_id=uid(),
                external_inbox_ref="inbox-line-optin",
            ),
            binding=binding,
            event_id=uid(),
            resolver=resolver,
        )
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=line_room["account_id"], expected_revision=0, event=inbound.event
        ) == "CREATED"

        evidence_ref_id = uid()
        citation = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "source": source_ref,
            "payload_hash": "a" * 64,
            "visibility": "traveler_visible",
            "evidence_ref": ref(tenant, evidence_ref_id),
        }
        terms = OrderTerms(
            tenant,
            north["case"],
            "traveler-1",
            "order-1",
            date(2027, 1, 15),
            "Asia/Taipei",
            {"amount_minor_units": "1800", "currency": "TWD", "currency_scale_ref": "twd-0"},
            "MAIN_ENTRANCE",
            ("NON_REFUNDABLE",),
        )
        base_reply = dict(
            adapter=adapter,
            thread=inbound.thread,
            session_id=binding.session_id,
            event_id=uid(),
            causation_id=inbound.event["event_id"],
            correlation_id=binding.correlation_id,
            actor_id=actor,
            owner_epoch=1,
            owner_lease=ai_lease,
            output=AiOutput(tenant, north["case"], "REPLY", "opt-in-turn", 0),
            subject=subject,
            access=ReplyAccess(resolver, lambda *_: HandoffState(tenant, north["case"], "AI", 0)),
            locale="zh-TW",
            purpose="ORDER_TERMS",
            read_terms=lambda *_: terms,
            scale_for=lambda c, r: 0 if (c, r) == ("TWD", "twd-0") else None,
            occurred_at=LATER,
            received_at=LATER,
            order_id="order-1",
            content_ref_id=uid(),
            now=LATER,
            evidence_links=(citation,),
        )

        # Revoked opt-in rejects BEFORE appending AI_RESPONSE.
        revoked = ChannelOptIn(
            tenant_id=tenant,
            account_id=line_room["account_id"],
            environment="MOCK",
            channel_type="LINE",
            external_actor_ref="line-traveler",
            status="REVOKED",
            purpose="ORDER_TERMS",
            evidence_ref_id=uid(),
            granted_at=NOW,
            expires_at=END,
            revoked_at=LATER,
            external_inbox_ref="inbox-line-optin",
        )
        with pytest.raises(ChannelOptInError):
            prepare_text_ai_reply_event(**base_reply, channel_opt_in=revoked, opt_in_actor_ref="line-traveler")
        assert conn.execute(
            "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND event_type='AI_RESPONSE'",
            (tenant,),
        ).fetchone() == (0,)

        # Granted opt-in appends AI_RESPONSE and preserves evidence_link traceability in PG view.
        granted = ChannelOptIn(
            tenant_id=tenant,
            account_id=line_room["account_id"],
            environment="MOCK",
            channel_type="LINE",
            external_actor_ref="line-traveler",
            status="GRANTED",
            purpose="ORDER_TERMS",
            evidence_ref_id=uid(),
            granted_at=NOW,
            expires_at=END,
            external_inbox_ref="inbox-line-optin",
        )
        reply = prepare_text_ai_reply_event(
            **base_reply, channel_opt_in=granted, opt_in_actor_ref="line-traveler"
        )
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=line_room["account_id"], expected_revision=1, event=reply.event
        ) == "CREATED"
        ev_rows = conn.execute(
            "SELECT evidence_id::text, visibility FROM evidence_link WHERE tenant_id=%s AND id=%s",
            (tenant, reply.event["event_id"]),
        ).fetchall()
        assert ev_rows == [(evidence_ref_id, "traveler_visible")]
