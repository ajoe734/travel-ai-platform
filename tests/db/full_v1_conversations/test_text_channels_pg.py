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
    outbox_inbox_repository,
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
    queue_customer_reply,
    resume_after_return,
    revoke_identity,
)
from services.conversations.handoff import AiOutput, ContextItem, HandoffEvent, HandoffState
from services.conversations.identity_link import IdentityLinkDenied
from services.conversations.identity_resolution import CaseView, IdentityResolver, Message, Subject, VerifiedLink
from services.conversations.ingress import receive_verified_text_inbound
from services.conversations.outbound import OrderTerms, ReplyAccess
from services.conversations.ownership import LeaseEvent, apply_thread_event, locked_lease
from services.conversations.text import (
    PostgresSessionRecipientResolver,
    ReplyAuthorizationError,
    TextThreadBinding,
    load_text_thread_state,
    persist_external_conversation_close,
    prepare_text_ai_reply_event,
    record_text_human_reply_event,
)
from tests.db.full_v1_authorization.test_identity_link_reader import _binding, _grant, _retent


START = "2020-01-01T00:00:00Z"
VERIFIED = "2020-01-01T00:01:00Z"
NOW = "2026-12-21T10:00:00Z"
LATER = "2026-12-21T10:05:00Z"
END = "2099-01-01T00:00:00Z"
SYNTHETIC_SECRET = "pg-fixture-hmac-key-not-real-01"
# 4c1123bc 的 {"text": "合成文字回覆"}，建立歷史資料時不經現行序列化器。
TEXT_REPLY_HASH = "2b680e2e111e8a23f99ea57484789fa357e8f0c243e4449074be289bd82d159b"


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

    def make_ack(source_event_id: str, producer: str, expected_inbox_ref: str | None = None):
        def acknowledge(receipt):
            with db.connect(app_database_url) as reader, full_v1.store_transaction(
                reader, tenant_id=tenant, actor_id=actor
            ):
                row = reader.execute(
                    """SELECT id::text, processing_status, raw_payload->>'external_inbox_ref' FROM inbox_event
                       WHERE tenant_id=%s AND producer=%s AND source_event_id=%s""",
                    (tenant, producer, source_event_id),
                ).fetchone()
                event_row = reader.execute(
                    "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND inbox_id=%s",
                    (tenant, receipt.inbox_event_id),
                ).fetchone()
            assert row == (receipt.inbox_event_id, "PROCESSED", expected_inbox_ref)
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
    first_payloads: dict[str, dict[str, str]] = {}
    first_bodies: dict[str, bytes] = {}
    for channel in ("LINE", "WEB", "EMAIL"):
        source_id = f"{channel.lower()}-evt-1"
        payload = {
            "source_event_id": source_id,
            "external_conversation_ref": rooms[channel]["external_ref"],
            "provider_session_ref": rooms[channel]["provider_ref"],
            "external_actor_ref": f"{channel.lower()}-guest",
            "external_inbox_ref": f"inbox-{channel.lower()}",
            "occurred_at": NOW,
            "text": f"{channel} hello",
            "content_ref_id": uid(),
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        first_payloads[channel] = payload
        first_bodies[channel] = body
        res = receive_verified_text_inbound(
            conn,
            verifier=verifier,
            raw_event=RawWebhookRequest(channel, channel.lower(), _signed_headers(channel, body), body, NOW),
            resolver=resolver,
            inbox_event_id=uid(),
            processed_at=NOW,
            acknowledge=make_ack(source_id, f"pg-{channel.lower()}", f"inbox-{channel.lower()}"),
        )
        assert res.receipt.outcome == "CREATED"
        assert res.acknowledged is True

    # 3. Exact-byte replay returns DUPLICATE and re-ACKs without re-running continuation.
    line_body = first_bodies["LINE"]
    dup = receive_verified_text_inbound(
        conn,
        verifier=verifier,
        raw_event=RawWebhookRequest("LINE", "line", _signed_headers("LINE", line_body), line_body, NOW),
        resolver=resolver,
        inbox_event_id=uid(),
        processed_at=NOW,
        acknowledge=make_ack("line-evt-1", "pg-line", "inbox-line"),
    )
    assert dup.receipt.outcome == "DUPLICATE" and dup.continuation is None
    assert dup.acknowledged is True
    assert resolver.calls == ["line-evt-1", "web-evt-1", "email-evt-1"]

    # 4a. Same-key replay with a DIFFERENT content_ref_id is quarantined as CONFLICT and never ACKed.
    diff_ref_body = json.dumps(
        dict(first_payloads["WEB"], content_ref_id=uid()), separators=(",", ":")
    ).encode("utf-8")
    ref_conflict = receive_verified_text_inbound(
        conn,
        verifier=verifier,
        raw_event=RawWebhookRequest("WEB", "web", _signed_headers("WEB", diff_ref_body), diff_ref_body, NOW),
        resolver=resolver,
        inbox_event_id=uid(),
        processed_at=NOW,
        acknowledge=make_ack("web-evt-1", "pg-web", "inbox-web"),
    )
    assert ref_conflict.receipt.outcome == "CONFLICT" and ref_conflict.acknowledged is False

    # 4b. Same-key changed text body is quarantined as CONFLICT and never ACKed.
    conflict_body = json.dumps(
        dict(first_payloads["LINE"], text="LINE tampered"), separators=(",", ":")
    ).encode("utf-8")
    conflict = receive_verified_text_inbound(
        conn,
        verifier=verifier,
        raw_event=RawWebhookRequest("LINE", "line", _signed_headers("LINE", conflict_body), conflict_body, NOW),
        resolver=resolver,
        inbox_event_id=uid(),
        processed_at=NOW,
        acknowledge=make_ack("line-evt-1", "pg-line", "inbox-line"),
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
        ).fetchone() == (2,)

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
    actor, north, south = _setup_stores(conn, admin_database_url)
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

        # 5. External desk close persists ONLY for WEB session; LINE session, reply_lease, Work & Case remain active.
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

        web_adapter = TextChannelAdapter(
            tenant_id=tenant,
            account_id=web_room["account_id"],
            environment="MOCK",
            channel_type="WEB",
            producer="pg-web",
            capabilities=default_text_capabilities("WEB"),
            external_inbox_ref="inbox-pg-web",
        )
        verifier = SignedTextWebhookVerifier(
            {"web": WebhookAccountConfig("web", web_adapter, SYNTHETIC_SECRET, require_timestamp=True)}
        )
        close_payload = {
            "source_event_id": "desk-close-1",
            "external_conversation_ref": web_room["external_ref"],
            "provider_session_ref": web_room["provider_ref"],
            "external_status": "RESOLVED",
            "occurred_at": LATER,
            "external_inbox_ref": "inbox-pg-web",
        }
        close_body = json.dumps(close_payload, separators=(",", ":")).encode("utf-8")
        _, close_env = verifier.verify_external_close_envelope(
            RawWebhookRequest("WEB", "web", _signed_headers("WEB", close_body, timestamp=LATER), close_body, LATER),
            now=LATER,
        )

        def close(connection, envelope=close_env):
            return persist_external_conversation_close(
                connection, adapter=web_adapter, envelope=envelope, thread_id=thread_id,
                session_id=web_room["session_id"], inbox_event_id=uid(), outbox_event_id=uid(),
                correlation_id=uid(), processed_at=LATER,
            )

        def close_events(connection):
            return outbox_inbox_repository.list_outbox_events(
                connection, tenant_id=tenant, aggregate_type="ChannelSession", aggregate_id=web_room["session_id"],
            )

        # 取正式入口產生的原始收據，回滾整次關單，僅以 repository 保存中斷時的 RECEIVED。
        with fresh.transaction(force_rollback=True):
            first = close(fresh)
            capture, = outbox_inbox_repository.list_inbox_events(fresh, tenant_id=tenant, producer=web_adapter.producer)
            assert first.outcome == "CLOSED" and first.inbox_event_id == capture["id"]
            assert capture["processing_status"] == "PROCESSED" and len(close_events(fresh)) == 1
        assert close_events(fresh) == []
        assert outbox_inbox_repository.list_inbox_events(fresh, tenant_id=tenant, producer=web_adapter.producer) == []
        saved = outbox_inbox_repository.record_inbound_event(
            fresh, tenant_id=tenant, event_id=first.inbox_event_id, connector_account_id=web_adapter.account_id,
            environment=web_adapter.environment, producer=web_adapter.producer, source_event_id=close_env.source_event_id,
            raw_hash=capture["raw_hash"], raw_payload=capture["raw_payload"],
        )
        assert saved.require_row()["processing_status"] == "RECEIVED"

    with full_v1.store_transaction(conn, tenant_id=south["store"], actor_id=actor):
        with pytest.raises(ScopeMismatchError, match="database store scope"):
            close(conn)
        assert conn.execute("SELECT count(*) FROM inbox_event").fetchone() == (0,)
        assert close_events(conn) == []

    with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, tenant_id=tenant, actor_id=actor):
        with fresh.transaction(force_rollback=True):
            tentative = close(fresh)
            assert tentative.outcome == "CLOSED" and tentative.inbox_event_id == first.inbox_event_id
        pending, = outbox_inbox_repository.list_inbox_events(fresh, tenant_id=tenant, producer=web_adapter.producer)
        assert (pending["id"], pending["processing_status"], pending["processed_at"]) == (
            first.inbox_event_id, "RECEIVED", None,
        )
        assert close_events(fresh) == []
        closed_res = close(fresh)
        assert closed_res.outcome == "CLOSED" and closed_res.inbox_event_id == first.inbox_event_id
        assert closed_res.close is not None
        assert closed_res.close.previous_session_status == "ACTIVE"
        assert closed_res.close.open_work_ids == (north["work"],)
        assert closed_res.close.works_closed == ()
        assert closed_res.close.case_closed is False
        assert closed_res.close.work_mutation_authorized is False

        # Replaying the exact close webhook is DUPLICATE; changed status is CONFLICT.
        dup_close = close(fresh)
        assert dup_close.outcome == "DUPLICATE" and dup_close.close is None
        assert dup_close.inbox_event_id == first.inbox_event_id
        tampered_close_body = json.dumps(dict(close_payload, external_status="CLOSED"), separators=(",", ":")).encode("utf-8")
        _, tampered_close_env = verifier.verify_external_close_envelope(
            RawWebhookRequest("WEB", "web", _signed_headers("WEB", tampered_close_body, timestamp=LATER), tampered_close_body, LATER),
            now=LATER,
        )
        conflict_close = close(fresh, tampered_close_env)
        assert conflict_close.outcome == "CONFLICT" and conflict_close.close is None
        assert conflict_close.inbox_event_id == first.inbox_event_id
        assert close(fresh) == conflict_close

    # Reload from a brand-new connection: only WEB session is CLOSED; LINE, lease, Work & Case stay open.
    with db.connect(app_database_url) as verify_conn, full_v1.store_transaction(
        verify_conn, tenant_id=tenant, actor_id=actor
    ):
        emitted, = close_events(verify_conn)
        assert (emitted["event_type"], emitted["sequence"]) == ("EXTERNAL_CONVERSATION_CLOSED", 1)
        assert emitted["payload"]["inbox_event_id"] == first.inbox_event_id
        assert emitted["payload"]["open_work_ids"] == [north["work"]]
        assert verify_conn.execute(
            "SELECT id::text, processing_status FROM inbox_event WHERE tenant_id=%s AND producer=%s",
            (tenant, web_adapter.producer),
        ).fetchall() == [(first.inbox_event_id, "QUARANTINED")]
        assert verify_conn.execute(
            "SELECT inbox_event_id::text FROM inbox_event_conflict WHERE tenant_id=%s", (tenant,),
        ).fetchall() == [(first.inbox_event_id,)]
        reloaded = load_text_thread_state(verify_conn, thread_id=thread_id)
        session_statuses = {row["session"]["id"]: row["status"] for row in reloaded["sessions"]}
        assert session_statuses == {
            web_room["session_id"]: "CLOSED",
            line_room["session_id"]: "ACTIVE",
        }
        assert locked_lease(verify_conn, thread_id)["state"] == "AI_ACTIVE"
        line_replay = conversation_repository.replay(
            verify_conn,
            thread_id=thread_id,
            case_id=north["case"],
            session_id=line_room["session_id"],
            subject_id=shared_subject,
            channel_identity_id=line_link["identity"]["channel_identity"]["id"],
            resource_id=north["order"],
            purpose="BOOK",
        )
        assert [row["event_id"] for row in line_replay] == [line_event["event_id"]]
        work_row = work_repository.get_work(verify_conn, tenant_id=tenant, work_id=north["work"])
        case_row = case_repository.get_case(verify_conn, tenant_id=tenant, case_id=north["case"])
        assert work_row is not None and work_row["status"] == "RUNNING"
        assert case_row is not None and case_row["status"] == "OPEN"
        snap = work_repository.resume_snapshot(verify_conn, tenant, north["case"], thread_id)
        assert any(item["id"] == north["work"] for item in snap["work"])

        # Attempting an outbound AI reply on the closed WEB session must fail.
        web_subject = Subject(tenant, web_adapter.channel_scope_id, shared_subject)
        web_opt_in = ChannelOptIn(
            tenant_id=tenant,
            account_id=web_room["account_id"],
            environment="MOCK",
            channel_type="WEB",
            external_actor_ref=shared_subject,
            status="GRANTED",
            purpose="COMPLAINT",
            evidence_ref_id=uid(),
            granted_at=NOW,
            expires_at=END,
            external_inbox_ref="inbox-pg-web",
        )
        with pytest.raises(ReplyAuthorizationError, match="not ACTIVE"):
            prepare_text_ai_reply_event(
                adapter=web_adapter,
                thread=reloaded,
                session_id=web_room["session_id"],
                event_id=uid(),
                causation_id=line_event["event_id"],
                correlation_id=uid(),
                actor_id=actor,
                owner_epoch=1,
                owner_lease=initial_lease,
                output=AiOutput(tenant, north["case"], "REPLY", "after-close-web", 0),
                subject=web_subject,
                access=ReplyAccess(IdentityResolver(lambda _s: None, lambda *_: None), lambda *_: HandoffState(tenant, north["case"], "AI", 0)),
                locale="zh-TW",
                purpose="COMPLAINT",
                read_terms=lambda *_: None,
                scale_for=lambda *_: 0,
                occurred_at=LATER,
                received_at=LATER,
                content_ref_id=uid(),
                recipient_resolver=PostgresSessionRecipientResolver(verify_conn),
                channel_opt_in=web_opt_in,
                now=LATER,
            )


@pytest.mark.parametrize("channel_status", ["DELIVERED", "FAILED"])
def test_text_human_claim_blocks_late_ai_and_return_rereads_case_and_retry_only_delivers_pg(
    conn, admin_database_url, channel_status,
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
        from services.conversations.text import create_text_reply_draft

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
    with pytest.raises(ValueError, match="delivery attempt replay conflict"):
        submit_customer_reply(conn, **(delivery_kwargs | {"attempt_id": uid()}))
    assert submit_calls == ["submit"]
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
    with pytest.raises(ValueError, match="delivery attempt replay conflict"):
        submit_customer_reply(conn, **(delivery_kwargs | {"attempt_id": uid(), "retry_key": "other"}))
    assert submit_calls == ["submit"]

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

    dispatch = dict(delivery_kwargs, reply_event_id=ai_thread_event_id, attempt_id=uid(),
                    correlation_id=ai_event["correlation_id"])
    if channel_status == "FAILED":
        dispatch["submit"] = lambda: submit_calls.append("accepted") or DeliveryReceipt(
            "ACCEPTED", "web-msg-final", "mock-v1", LATER, LATER)
        assert submit_customer_reply(conn, **dispatch).status == "ACCEPTED"

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ai_actor_id):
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
                "status": channel_status,
                "external_ref": "web-msg-final",
            },
        }
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=web_room["account_id"], expected_revision=3, event=delivery_event
        ) == "CREATED"
        assert conn.execute(
            "SELECT status, external_ref FROM response_delivery WHERE tenant_id=%s AND cause=%s",
            (tenant, ai_thread_event_id),
        ).fetchall() == [(channel_status, "web-msg-final")]
        work_row = work_repository.get_work(conn, tenant_id=tenant, work_id=north["work"])
        assert work_row is not None and work_row["status"] == "RUNNING"
        assert conn.execute(
            "SELECT count(*) FROM execution_task WHERE tenant_id=%s", (tenant,)
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT count(*) FROM order_record WHERE tenant_id=%s AND case_id=%s", (tenant, north["case"])
        ).fetchone() == (2,)  # seeded order + confirmed order created above

    # ThreadRuntime 以 AI_RESPONSE 本身作為 reply。已有送達證據即使缺 outbox 也不能重發。
    retry = dict(dispatch, attempt_id=uid())
    if channel_status == "DELIVERED":
        with pytest.raises(ValueError, match="delivery attempt replay conflict"):
            submit_customer_reply(conn, **retry)
        assert submit_calls == ["submit"]
    else:
        with pytest.raises(PermissionError, match="resend policy"):
            submit_customer_reply(conn, **retry)
        retry["check_resend_policy"] = lambda connection, claim: (
            connection is conn and claim["failed_attempt_ids"] == (dispatch["attempt_id"],)
        )
        retry["submit"] = lambda: submit_calls.append("retry") or DeliveryReceipt(
            "DELIVERED", "web-msg-retry", "mock-v1", LATER, LATER)
        assert submit_customer_reply(conn, **retry).status == "DELIVERED"
        assert submit_customer_reply(conn, **retry).status == "DELIVERED"
        assert submit_calls == ["submit", "accepted", "retry"]


def test_text_channel_opt_in_and_original_source_traceability_pg(conn, admin_database_url):
    """[text_mapping][text_handoff] Server-side session recipient binding, opt-in fence, and evidence_link traceability."""
    actor, north, _south = _setup_stores(conn, admin_database_url)
    tenant = north["store"]
    thread_id = uid()

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        line_room = _register_text_room(conn, north, thread_id=thread_id, channel="LINE")
        # Same LINE account with a second traveler session and one session with no inbound event.
        line_room_b = {
            "account_id": line_room["account_id"],
            "source_id": line_room["source_id"],
            "conversation_id": uid(),
            "session_id": uid(),
        }
        line_room_b["external_ref"] = line_room_b["conversation_id"]
        line_room_b["provider_ref"] = line_room_b["session_id"]
        conversation_repository.register_session(
            conn,
            thread_id=thread_id,
            conversation_id=line_room_b["conversation_id"],
            session_id=line_room_b["session_id"],
            account_id=line_room_b["account_id"],
            channel="LINE",
            external_ref=line_room_b["external_ref"],
            provider_ref=line_room_b["provider_ref"],
            case_ids=[north["case"]],
        )
        line_room_empty = {
            "account_id": line_room["account_id"],
            "source_id": line_room["source_id"],
            "conversation_id": uid(),
            "session_id": uid(),
        }
        line_room_empty["external_ref"] = line_room_empty["conversation_id"]
        line_room_empty["provider_ref"] = line_room_empty["session_id"]
        conversation_repository.register_session(
            conn,
            thread_id=thread_id,
            conversation_id=line_room_empty["conversation_id"],
            session_id=line_room_empty["session_id"],
            account_id=line_room_empty["account_id"],
            channel="LINE",
            external_ref=line_room_empty["external_ref"],
            provider_ref=line_room_empty["provider_ref"],
            case_ids=[north["case"]],
        )
        web_room = _register_text_room(conn, north, thread_id=thread_id, channel="WEB")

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
    web_adapter = TextChannelAdapter(
        tenant_id=tenant,
        account_id=web_room["account_id"],
        environment="MOCK",
        channel_type="WEB",
        producer="pg-web",
        capabilities=default_text_capabilities("WEB"),
        external_inbox_ref="inbox-web-optin",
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
    binding_b = TextThreadBinding(
        tenant_id=tenant,
        environment="MOCK",
        thread_id=thread_id,
        conversation_id=line_room_b["conversation_id"],
        session_id=line_room_b["session_id"],
        actor_id=actor,
        correlation_id=uid(),
        case_id=north["case"],
    )
    binding_web = TextThreadBinding(
        tenant_id=tenant,
        environment="MOCK",
        thread_id=thread_id,
        conversation_id=web_room["conversation_id"],
        session_id=web_room["session_id"],
        actor_id=actor,
        correlation_id=uid(),
        case_id=north["case"],
    )
    bindings_by_conv = {
        line_room["external_ref"]: binding,
        line_room_b["external_ref"]: binding_b,
        web_room["external_ref"]: binding_web,
    }
    verifier = SignedTextWebhookVerifier(
        {
            "line": WebhookAccountConfig("line", adapter, SYNTHETIC_SECRET),
            "web": WebhookAccountConfig("web", web_adapter, SYNTHETIC_SECRET, require_timestamp=True),
        },
        resolve_binding=lambda _adapter, env: bindings_by_conv[env.external_conversation_ref],
        clock=lambda: NOW,
    )

    def _ingest_signed(
        channel_type: str,
        route_key: str,
        room: dict[str, str],
        *,
        source_event_id: str,
        actor_ref: str,
        inbox_ref: str,
        text: str,
    ):
        payload = {
            "source_event_id": source_event_id,
            "external_conversation_ref": room["external_ref"],
            "provider_session_ref": room["provider_ref"],
            "external_actor_ref": actor_ref,
            "external_inbox_ref": inbox_ref,
            "occurred_at": NOW,
            "text": text,
            "content_ref_id": uid(),
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        result = receive_verified_text_inbound(
            conn,
            verifier=verifier,
            raw_event=RawWebhookRequest(
                channel_type, route_key, _signed_headers(channel_type, body), body, NOW
            ),
            resolver=_CountingResolver(tenant, north["case"]),
            inbox_event_id=uid(),
            processed_at=NOW,
            acknowledge=lambda _receipt: None,
        )
        assert result.receipt.outcome == "CREATED"
        return result

    # Persist real signed inbound events (and inbox_event receipts) while conn is IDLE.
    line_in_a = _ingest_signed(
        "LINE",
        "line",
        line_room,
        source_event_id="line-optin-in-a",
        actor_ref="line-traveler",
        inbox_ref="inbox-line-optin",
        text="查詢取消規定",
    )
    line_in_b = _ingest_signed(
        "LINE",
        "line",
        line_room_b,
        source_event_id="line-optin-in-b",
        actor_ref="other-traveler",
        inbox_ref="inbox-line-optin",
        text="我是另一位旅客",
    )
    web_in = _ingest_signed(
        "WEB",
        "web",
        web_room,
        source_event_id="web-optin-in-1",
        actor_ref="web-traveler",
        inbox_ref="inbox-web-optin",
        text="網頁渠道確認",
    )
    assert line_in_b.receipt.outcome == "CREATED" and web_in.receipt.outcome == "CREATED"

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        pg_recipients = PostgresSessionRecipientResolver(conn)
        thread_state = load_text_thread_state(conn, thread_id=thread_id)
        subject = Subject(tenant, adapter.channel_scope_id, "line-traveler")
        other_subject = Subject(tenant, adapter.channel_scope_id, "other-traveler")
        web_subject = Subject(tenant, web_adapter.channel_scope_id, "web-traveler")
        links = {
            subject: VerifiedLink(subject, "traveler-1", "proof-1"),
            other_subject: VerifiedLink(other_subject, "traveler-1", "proof-2"),
            web_subject: VerifiedLink(web_subject, "traveler-1", "proof-web"),
        }
        view = CaseView(tenant, north["case"], "traveler-1", ("order-1",), (north["work"],))
        resolver = IdentityResolver(
            lambda value: links.get(value),
            lambda *scope: view if scope == (tenant, north["case"], "traveler-1") else None,
        )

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
            thread=thread_state,
            session_id=binding.session_id,
            event_id=uid(),
            causation_id=line_in_a.mapped.event["event_id"],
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
            recipient_resolver=pg_recipients,
        )

        # Missing recipient_resolver, unbound session, wrong-actor swap, wrong-purpose, and revoked opt-in reject.
        with pytest.raises(ReplyAuthorizationError, match="recipient resolver"):
            prepare_text_ai_reply_event(
                **{
                    **base_reply,
                    "recipient_resolver": None,
                    "channel_opt_in": ChannelOptIn(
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
                    ),
                }
            )
        with pytest.raises(ReplyAuthorizationError, match="missing server-side recipient binding"):
            prepare_text_ai_reply_event(
                **{
                    **base_reply,
                    "session_id": line_room_empty["session_id"],
                    "channel_opt_in": ChannelOptIn(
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
                    ),
                }
            )
        # Same-account two-person swap rejected for both ORDER_TERMS and COMPLAINT.
        for purpose, order_id in (("ORDER_TERMS", "order-1"), ("COMPLAINT", None)):
            with pytest.raises(ScopeMismatchError, match="target session recipient"):
                prepare_text_ai_reply_event(
                    **{
                        **base_reply,
                        "subject": other_subject,
                        "purpose": purpose,
                        "order_id": order_id,
                        "channel_opt_in": ChannelOptIn(
                            tenant_id=tenant,
                            account_id=line_room["account_id"],
                            environment="MOCK",
                            channel_type="LINE",
                            external_actor_ref="other-traveler",
                            status="GRANTED",
                            purpose=purpose,
                            evidence_ref_id=uid(),
                            granted_at=NOW,
                            expires_at=END,
                            external_inbox_ref="inbox-line-optin",
                        ),
                    }
                )
        with pytest.raises(ScopeMismatchError, match="target session recipient"):
            prepare_text_ai_reply_event(
                **{
                    **base_reply,
                    "session_id": line_room_b["session_id"],
                    "causation_id": line_in_b.mapped.event["event_id"],
                    "subject": subject,
                    "channel_opt_in": ChannelOptIn(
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
                    ),
                }
            )
        # Cross-channel reply on WEB using LINE causation_id rejects LINE causation actor, accepts WEB recipient.
        with pytest.raises(ScopeMismatchError, match="target session recipient"):
            prepare_text_ai_reply_event(
                **{
                    **base_reply,
                    "adapter": web_adapter,
                    "session_id": binding_web.session_id,
                    "subject": Subject(tenant, web_adapter.channel_scope_id, "line-traveler"),
                    "purpose": "COMPLAINT",
                    "order_id": None,
                    "evidence_links": (),
                    "channel_opt_in": ChannelOptIn(
                        tenant_id=tenant,
                        account_id=web_room["account_id"],
                        environment="MOCK",
                        channel_type="WEB",
                        external_actor_ref="line-traveler",
                        status="GRANTED",
                        purpose="COMPLAINT",
                        evidence_ref_id=uid(),
                        granted_at=NOW,
                        expires_at=END,
                        external_inbox_ref="inbox-web-optin",
                    ),
                }
            )
        with pytest.raises(TypeError, match="channel_opt_in"):
            prepare_text_ai_reply_event(**base_reply)
        with pytest.raises(ChannelOptInError):
            prepare_text_ai_reply_event(**base_reply, channel_opt_in=None)  # type: ignore[arg-type]
        for bad_opt_in in (
            ChannelOptIn(
                tenant_id=tenant,
                account_id=line_room["account_id"],
                environment="MOCK",
                channel_type="LINE",
                external_actor_ref="other-traveler",
                status="GRANTED",
                purpose="ORDER_TERMS",
                evidence_ref_id=uid(),
                granted_at=NOW,
                expires_at=END,
                external_inbox_ref="inbox-line-optin",
            ),
            ChannelOptIn(
                tenant_id=tenant,
                account_id=line_room["account_id"],
                environment="MOCK",
                channel_type="LINE",
                external_actor_ref="line-traveler",
                status="GRANTED",
                purpose="MARKETING",
                evidence_ref_id=uid(),
                granted_at=NOW,
                expires_at=END,
                external_inbox_ref="inbox-line-optin",
            ),
            ChannelOptIn(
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
            ),
        ):
            with pytest.raises(ChannelOptInError):
                prepare_text_ai_reply_event(**base_reply, channel_opt_in=bad_opt_in)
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
        reply = prepare_text_ai_reply_event(**base_reply, channel_opt_in=granted)
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=line_room["account_id"], expected_revision=3, event=reply.event
        ) == "CREATED"
        ev_rows = conn.execute(
            "SELECT evidence_id::text, visibility FROM evidence_link WHERE tenant_id=%s AND id=%s",
            (tenant, reply.event["event_id"]),
        ).fetchall()
        assert ev_rows == [(evidence_ref_id, "traveler_visible")]

        # Human reply path: swap, unbound session, cross-channel causation spoof, revoke rejected;
        # valid own-recipient reply and internal note succeed.
        human_lease = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "thread": ref(tenant, thread_id),
            "owner": ref(tenant, actor),
            "owner_epoch": 2,
            "state": "HUMAN_ACTIVE",
            "handoff_attempt": ref(tenant, uid()),
            "accepted_evidence": ref(tenant, uid()),
            "connected_evidence": ref(tenant, uid()),
            "expires_at": END,
        }
        thread_scope.append_lease(conn, human_lease, expected_epoch=1)
        human_thread = load_text_thread_state(conn, thread_id=thread_id)
        human_base = dict(
            adapter=adapter,
            thread=human_thread,
            session_id=binding.session_id,
            event_id=uid(),
            causation_id=line_in_a.mapped.event["event_id"],
            correlation_id=binding.correlation_id,
            actor_id=actor,
            owner_epoch=2,
            owner_lease=human_lease,
            owner_revision=1,
            text="客服回覆",
            occurred_at=LATER,
            received_at=LATER,
            visibility="traveler_visible",
            case_id=north["case"],
            content_ref_id=uid(),
            now=LATER,
            recipient_resolver=pg_recipients,
        )
        with pytest.raises(ChannelOptInError):
            record_text_human_reply_event(
                **human_base,
                channel_opt_in=ChannelOptIn(
                    tenant_id=tenant,
                    account_id=line_room["account_id"],
                    environment="MOCK",
                    channel_type="LINE",
                    external_actor_ref="other-traveler",
                    status="GRANTED",
                    purpose="CUSTOMER_REPLY",
                    evidence_ref_id=uid(),
                    granted_at=NOW,
                    expires_at=END,
                    external_inbox_ref="inbox-line-optin",
                ),
            )
        with pytest.raises(ReplyAuthorizationError, match="missing server-side recipient binding"):
            record_text_human_reply_event(
                **{
                    **human_base,
                    "session_id": line_room_empty["session_id"],
                    "channel_opt_in": ChannelOptIn(
                        tenant_id=tenant,
                        account_id=line_room["account_id"],
                        environment="MOCK",
                        channel_type="LINE",
                        external_actor_ref="line-traveler",
                        status="GRANTED",
                        purpose="CUSTOMER_REPLY",
                        evidence_ref_id=uid(),
                        granted_at=NOW,
                        expires_at=END,
                        external_inbox_ref="inbox-line-optin",
                    ),
                }
            )
        # Cross-channel on WEB with LINE causation_id: reject LINE actor, accept WEB recipient.
        with pytest.raises(ChannelOptInError):
            record_text_human_reply_event(
                **{
                    **human_base,
                    "adapter": web_adapter,
                    "session_id": binding_web.session_id,
                    "channel_opt_in": ChannelOptIn(
                        tenant_id=tenant,
                        account_id=web_room["account_id"],
                        environment="MOCK",
                        channel_type="WEB",
                        external_actor_ref="line-traveler",
                        status="GRANTED",
                        purpose="CUSTOMER_REPLY",
                        evidence_ref_id=uid(),
                        granted_at=NOW,
                        expires_at=END,
                        external_inbox_ref="inbox-web-optin",
                    ),
                }
            )
        cross_human = record_text_human_reply_event(
            **{
                **human_base,
                "adapter": web_adapter,
                "session_id": binding_web.session_id,
                "channel_opt_in": ChannelOptIn(
                    tenant_id=tenant,
                    account_id=web_room["account_id"],
                    environment="MOCK",
                    channel_type="WEB",
                    external_actor_ref="web-traveler",
                    status="GRANTED",
                    purpose="CUSTOMER_REPLY",
                    evidence_ref_id=uid(),
                    granted_at=NOW,
                    expires_at=END,
                    external_inbox_ref="inbox-web-optin",
                ),
            }
        )
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=web_room["account_id"], expected_revision=4, event=cross_human.event
        ) == "CREATED"
        internal_note = record_text_human_reply_event(
            adapter=adapter,
            thread=load_text_thread_state(conn, thread_id=thread_id),
            session_id=binding.session_id,
            event_id=uid(),
            causation_id=line_in_a.mapped.event["event_id"],
            correlation_id=binding.correlation_id,
            actor_id=actor,
            owner_epoch=2,
            owner_lease=human_lease,
            owner_revision=1,
            text="內部備註免收件人與 opt-in",
            occurred_at=LATER,
            received_at=LATER,
            visibility="internal",
            case_id=north["case"],
            content_ref_id=uid(),
            now=LATER,
        )
        assert conversation_repository.append_event(
            conn, thread_id=thread_id, account_id=line_room["account_id"], expected_revision=5, event=internal_note.event
        ) == "CREATED"

        # 同一事件經 repository 重播不得推進主線或再次寫出 outbox。
        for room, result in ((line_room, reply), (web_room, cross_human), (line_room, internal_note)):
            assert conversation_repository.append_event(
                conn, thread_id=thread_id, account_id=room["account_id"],
                expected_revision=result.event["sequence"] - 1, event=result.event,
            ) == "DUPLICATE"
        stored = load_text_thread_state(conn, thread_id=thread_id)
        assert stored["revision"] == 6
        assert stored["events"][3:] == [reply.event, cross_human.event, internal_note.event]
        assert [event["channel_sequence"] for event in stored["events"][3:]] == [2, 2, 3]
        assert conn.execute(
            """SELECT id::text FROM outbox_event WHERE tenant_id=%s AND aggregate_type='ConversationThread'
                 AND aggregate_id=%s AND event_type IN ('AI_RESPONSE','HUMAN_RESPONSE') ORDER BY sequence""",
            (tenant, thread_id),
        ).fetchall() == [(event["event_id"],) for event in stored["events"][3:]]


@pytest.fixture
def text_attempt(conn, admin_database_url):
    actor, north, south = _setup_stores(conn, admin_database_url)
    tenant, thread = north["store"], uid()
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        room = _register_text_room(conn, north, thread_id=thread, channel="WEB")
        link = _grant(conn, north, session=room["session_id"], conversation=room["conversation_id"])
        binding = _binding(link, session=room["session_id"], thread=thread)
        binding["owner"] = ref(tenant, actor)
        thread_scope.append_lease(conn, {
            "schema_version": "1.1", "tenant_id": tenant, "thread": binding["thread"],
            "owner": binding["owner"], "owner_epoch": 1, "state": "AI_ACTIVE", "expires_at": END,
            "handoff_attempt": None, "accepted_evidence": None, "connected_evidence": None,
        }, expected_epoch=0)
    return dict(binding=binding, reply_event_id=uid(), attempt_id=uid(), correlation_id=uid(),
                retry_key="web-reply-once", payload={"text": "合成文字回覆"}, occurred_at=NOW), south["store"]


def test_text_delivery_recovers_lost_response_by_original_key_only_pg(conn, app_database_url, text_attempt):
    request, other_tenant = text_attempt
    binding, key = request["binding"], request["retry_key"]
    calls, provider = [], {}
    receipt = DeliveryReceipt("DELIVERED", "mock-web-msg", "v1", NOW, LATER)

    def send():
        calls.append(("send", key))
        provider[key] = receipt
        raise ConnectionError("mock response lost")

    def lookup():
        calls.append(("lookup", key))
        return provider[key]

    request["submit"] = send
    with db.connect(app_database_url) as sender, pytest.raises(ConnectionError, match="response lost"):
        submit_customer_reply(sender, **request)
    assert calls == [("send", key)]

    # 換一條 app_role 連線。只看得到已提交的 Started，還沒有 Recorded。
    with db.connect(app_database_url) as restarted:
        pending = submit_customer_reply(restarted, **request)
        assert pending.status == "UNKNOWN" and pending.provider_message_id is None
        assert calls == [("send", key)]
        request["reconcile_unknown"] = lookup
        for change in ({"retry_key": "another"}, {"payload": {"text": "變造"}}, {"correlation_id": uid()}):
            with pytest.raises(ValueError, match="replay conflict"):
                submit_customer_reply(restarted, **(request | change))
            assert calls == [("send", key)]
        assert submit_customer_reply(restarted, **request) == receipt
        assert calls == [("send", key), ("lookup", key)]

    # 兩店共用同一登入者。南店即使持有全部北店 UUID，也查不到北店收據或 grant。
    with pytest.raises(IdentityLinkDenied, match="current session grant"):
        submit_customer_reply(conn, **dict(request, binding=_retent(binding, other_tenant)))
    assert calls == [("send", key), ("lookup", key)]
    assert submit_customer_reply(conn, **request) == receipt
    assert calls == [("send", key), ("lookup", key)]
    with full_v1.store_transaction(conn, tenant_id=binding["tenant_id"], actor_id=binding["owner"]["id"]):
        rows = conn.execute(
            """SELECT event_type,payload FROM outbox_event WHERE tenant_id=%s AND correlation_id=%s
                 ORDER BY event_type""", (binding["tenant_id"], request["correlation_id"]),
        ).fetchall()
    assert [kind for kind, _ in rows] == [
        "Conversation.DeliveryAttemptReconciled", "Conversation.DeliveryAttemptStarted",
    ]
    assert all(body["attempt_id"] == request["attempt_id"] for _, body in rows)
    assert rows[1][1]["retry_key"] == key and rows[1][1]["received_at"] == pending.received_at
    assert rows[1][1]["payload_hash"] == TEXT_REPLY_HASH
    assert rows[0][1]["provider_message_id"] == receipt.provider_message_id


@pytest.mark.parametrize(("stage", "change"), [
    ("Recorded", {}),  # 合法舊版只有 Recorded，沒有 Started 或 provider 欄位
    ("Recorded", {"status": "READ"}),
    ("Recorded", {"received_at": "2026-12-21T10:00:00"}),
    ("Recorded", {"provider_message_id": 7}),
    ("Started", {"occurred_at": None}),
    ("Both", {"retry_key": "different"}),
    ("Reconciled", {"status": "UNKNOWN"}),
    ("Reconciled", {"attempt_id": "wrong-attempt"}),
])
def test_text_delivery_replays_immutable_history_without_provider_io_pg(conn, text_attempt, stage, change):
    request, _ = text_attempt
    binding, reply, attempt = request["binding"], request["reply_event_id"], request["attempt_id"]
    claim = {key: request[key] for key in ("reply_event_id", "attempt_id", "retry_key", "correlation_id")}
    claim.update(payload_hash=TEXT_REPLY_HASH, occurred_at=NOW, received_at=LATER)
    tenant = binding["tenant_id"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=binding["owner"]["id"]):
        # 使用正式 writer 建立歷史事實，不更新或刪除既有 outbox。
        def append(kind, payload):
            started = kind == "Started"
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=tenant, event_id=attempt if kind == "Recorded" else uid(),
                aggregate_type="CustomerReplyDispatch" if started else "CustomerReplyDelivery",
                aggregate_id=attempt if started else reply, event_type=f"Conversation.DeliveryAttempt{kind}",
                schema_version="1.0", payload=payload, occurred_at=LATER,
                causation_id=attempt if kind == "Reconciled" else reply, correlation_id=request["correlation_id"],
            )

        if stage == "Both":
            append("Started", claim | change)
            append("Recorded", dict(claim, status="FAILED"))
        elif stage == "Reconciled":
            append("Recorded", dict(claim, status="UNKNOWN"))
            append(stage, dict(attempt_id=attempt, status="DELIVERED", occurred_at=NOW, received_at=LATER) | change)
        elif stage == "Recorded":
            append(stage, dict(claim, status="DELIVERED") | change)
        else:
            append(stage, claim | change)

    calls = []
    request.update(submit=lambda: calls.append("send"), reconcile_unknown=lambda: calls.append("lookup"))
    if change:
        with pytest.raises(ValueError, match="receipt|provider_message_id|replay conflict"):
            submit_customer_reply(conn, **request)
        if stage == "Both":
            with pytest.raises(ValueError, match="replay conflict"):
                submit_customer_reply(conn, **dict(request, attempt_id=uid()))
    else:
        assert submit_customer_reply(conn, **request) == DeliveryReceipt("DELIVERED", None, None, NOW, LATER)
    assert calls == []


@pytest.mark.parametrize("orphan", [True, False])
def test_prior_reconciliation_blocks_fresh_attempt_pg(conn, text_attempt, orphan):
    from services.conversations.delivery import _append_reconciliation

    request, _ = text_attempt
    binding = request["binding"]
    calls = []

    def send():
        calls.append("send")
        return DeliveryReceipt("UNKNOWN", None, None, NOW, LATER)

    if not orphan:
        assert submit_customer_reply(conn, **request, submit=send).status == "UNKNOWN"
    with full_v1.store_transaction(conn, tenant_id=binding["tenant_id"], actor_id=binding["owner"]["id"]):
        for status in (["DELIVERED"] if orphan else ["FAILED", "DELIVERED"]):
            _append_reconciliation(
                conn, tenant_id=binding["tenant_id"], reply_event_id=request["reply_event_id"],
                attempt_id=request["attempt_id"], correlation_id=request["correlation_id"],
                receipt=DeliveryReceipt(status, "msg", "v1", NOW, LATER),
            )
    if not orphan:
        assert submit_customer_reply(conn, **request, submit=send).status == "DELIVERED"
    with pytest.raises(ValueError, match="no matching attempt|replay conflict"):
        submit_customer_reply(conn, **dict(request, attempt_id=uid()), submit=send)
    assert calls == ([] if orphan else ["send"])


def test_provider_io_is_serialized_without_holding_a_transaction_pg(conn, app_database_url, text_attempt):
    from psycopg.pq import TransactionStatus

    request, _ = text_attempt
    calls = []

    def failed():
        calls.append("send")
        assert conn.info.transaction_status == TransactionStatus.IDLE
        with db.connect(app_database_url) as other:
            for worker in (conn, other):
                pending = submit_customer_reply(
                    worker, **request, submit=lambda: pytest.fail("duplicate submit"),
                    reconcile_unknown=lambda: pytest.fail("lookup during active submission"),
                )
                assert pending.status == "UNKNOWN"
                with pytest.raises(ValueError, match="replay conflict"):
                    submit_customer_reply(worker, **dict(request, attempt_id=uid()),
                                          submit=lambda: pytest.fail("new attempt during submission"))
        return DeliveryReceipt("FAILED", None, None, NOW, LATER)

    request["attempt_id"] = request["attempt_id"].upper()
    assert submit_customer_reply(conn, **request, submit=failed).status == "FAILED"
    with db.connect(app_database_url) as other:
        sent = DeliveryReceipt("DELIVERED", "web-msg", "v1", NOW, LATER)
        receipt = submit_customer_reply(other, **dict(request, attempt_id=uid()),
                                        check_resend_policy=lambda _conn, claim: claim["failed_attempt_ids"] == (
                                            request["attempt_id"].lower(),),
                                        submit=lambda: calls.append("retry") or sent)
        assert receipt == sent and calls == ["send", "retry"]
