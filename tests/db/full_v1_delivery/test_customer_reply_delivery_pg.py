"""Formal app_role/RLS coverage for the customer-reply delivery boundary."""
from __future__ import annotations

from uuid import uuid4

import psycopg
import pytest

from db.repository import db, full_v1
from db.repository.full_v1 import thread_scope
from db.seeds import full_v1 as seed
from services.conversations.delivery import DeliveryReceipt, submit_customer_reply
from services.conversations.durable import IdentityIds, PersistentIdentityResolver, queue_customer_reply
from services.conversations.handoff import AiOutput
from services.conversations.identity_link import IdentityLinkDenied
from services.conversations.identity_resolution import Subject
from tests.db.full_v1_authorization.test_identity_link_reader import _binding, _grant, _room


def uid() -> str:
    return str(uuid4())


def ref(tenant_id: str, value: str) -> dict[str, str]:
    return {"tenant_id": tenant_id, "id": value}


@pytest.fixture
def delivery_scope(conn, admin_database_url):
    namespace, actor = uuid4(), uid()
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, login)
    x = seed.ids(namespace, "north")
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        thread = uid()
        session, conversation = _room(conn, x, thread=thread)
        link = _grant(conn, x, session=session, conversation=conversation)
        binding = _binding(link, session=session, thread=thread)
        binding.update(owner=ref(x["store"], actor), owner_epoch=1)
        lease = {
            "schema_version": "1.1", "tenant_id": x["store"], "thread": binding["thread"],
            "owner": binding["owner"], "owner_epoch": 1, "state": "AI_ACTIVE",
            "handoff_attempt": None, "accepted_evidence": None, "connected_evidence": None,
            "expires_at": "2099-01-01T00:00:00Z",
        }
        thread_scope.append_lease(conn, lease, expected_epoch=0)
    return actor, x, binding, link


def test_delivery_rechecks_app_role_grant_and_lease_and_replays_attempt(conn, delivery_scope):
    actor, x, binding, _link = delivery_scope
    reply, attempt, correlation = uid(), uid(), uid()
    payload = {"text": "合成客服回覆"}
    sent: list[str] = []

    def provider() -> DeliveryReceipt:
        sent.append("provider")
        return DeliveryReceipt("DELIVERED", "provider-message-1", "mock-v1",
                               "2026-12-21T10:00:01Z", "2026-12-21T10:00:02Z")

    kwargs = dict(binding=binding, reply_event_id=reply, attempt_id=attempt,
                  retry_key="retry-key-1", correlation_id=correlation, payload=payload,
                  occurred_at="2026-12-21T10:00:00Z", submit=provider)
    first = submit_customer_reply(conn, **kwargs)
    assert first.status == "DELIVERED" and sent == ["provider"]
    # Restart/retry with the same immutable attempt id reads the receipt.  It
    # must not invoke the provider a second time.
    assert submit_customer_reply(conn, **kwargs) == first
    assert sent == ["provider"]
    # The outbox primary key, rather than a mutable reply aggregate, is the
    # replay authority.  A reused attempt id with another reply is a conflict
    # before the provider callback can run.
    with pytest.raises(ValueError, match="delivery attempt replay conflict"):
        submit_customer_reply(conn, **(kwargs | {"reply_event_id": uid()}))
    for change in ({"payload": {"text": "changed"}}, {"retry_key": "changed"}, {"correlation_id": uid()}):
        with pytest.raises(ValueError, match="delivery attempt replay conflict"):
            submit_customer_reply(conn, **(kwargs | change))
    assert sent == ["provider"]
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        event = conn.execute(
            "SELECT event_type,payload->>'provider_message_id',payload->>'retry_key' FROM outbox_event "
            "WHERE tenant_id=%s AND id=%s", (x["store"], attempt),
        ).fetchone()
        assert event == ("Conversation.DeliveryAttemptRecorded", "provider-message-1", "retry-key-1")
        # app_role deliberately has no UPDATE privilege on reply_lease; the
        # production boundary uses the thread advisory lock instead.
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute("SELECT 1 FROM reply_lease WHERE tenant_id=%s FOR UPDATE", (x["store"],))


def test_stale_reply_lease_denies_provider_before_submit(conn, delivery_scope):
    actor, x, binding, _link = delivery_scope
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        thread_scope.append_lease(conn, {
            "schema_version": "1.1", "tenant_id": x["store"], "thread": binding["thread"],
            "owner": binding["owner"], "owner_epoch": 2, "state": "HUMAN_ACTIVE",
            "handoff_attempt": ref(x["store"], uid()), "accepted_evidence": ref(x["store"], uid()),
            "connected_evidence": ref(x["store"], uid()), "expires_at": "2099-01-01T00:00:00Z",
        }, expected_epoch=1)
    sent: list[str] = []
    with pytest.raises(PermissionError, match="reply lease"):
        submit_customer_reply(
            conn, binding=binding, reply_event_id=uid(), attempt_id=uid(), retry_key="retry-key-2",
            correlation_id=uid(), payload={"text": "不可送出"}, occurred_at="2026-12-21T10:00:00Z",
            submit=lambda: sent.append("provider"),
        )
    assert sent == []


def test_unknown_attempt_is_durable_before_lookup_and_never_resubmits(conn, delivery_scope):
    _actor, _x, binding, _link = delivery_scope
    reply, attempt, correlation = uid(), uid(), uid()
    calls: list[str] = []

    def provider():
        calls.append("submit")
        return DeliveryReceipt("UNKNOWN", None, "mock-v1", "2026-12-21T10:00:01Z", "2026-12-21T10:00:02Z")

    kwargs = dict(binding=binding, reply_event_id=reply, attempt_id=attempt, retry_key="unknown-key",
                  correlation_id=correlation, payload={"text": "unknown"},
                  occurred_at="2026-12-21T10:00:00Z", submit=provider)
    assert submit_customer_reply(conn, **kwargs).status == "UNKNOWN"
    # A retry is a receipt lookup, not another provider send.  The final
    # provider receipt becomes a distinct immutable reconciliation fact.
    final = submit_customer_reply(
        conn, **kwargs, reconcile_unknown=lambda: DeliveryReceipt(
            "DELIVERED", "provider-message-2", "mock-v1", "2026-12-21T10:01:01Z", "2026-12-21T10:01:02Z"),
    )
    assert final.status == "DELIVERED" and calls == ["submit"]
    # A later replay without a receipt callback reads the immutable
    # reconciliation instead of returning the stale UNKNOWN attempt.
    assert submit_customer_reply(conn, **kwargs).status == "DELIVERED"
    assert calls == ["submit"]


def test_reconciliation_rejects_forged_read_receipt(conn, delivery_scope):
    _actor, _x, binding, _link = delivery_scope
    kwargs = dict(binding=binding, reply_event_id=uid(), attempt_id=uid(), retry_key="read-key",
                  correlation_id=uid(), payload={"text": "unknown"},
                  occurred_at="2026-12-21T10:00:00Z",
                  submit=lambda: DeliveryReceipt("UNKNOWN", None, "mock-v1", "2026-12-21T10:00:01Z", "2026-12-21T10:00:02Z"))
    assert submit_customer_reply(conn, **kwargs).status == "UNKNOWN"
    with pytest.raises(ValueError, match="unsupported delivery receipt status"):
        submit_customer_reply(
            conn, **kwargs, reconcile_unknown=lambda: DeliveryReceipt(
                "READ", "forged", "mock-v1", "not-even-a-timestamp", "also-bad"),
        )


def test_revoked_identity_link_denies_provider_before_submit(conn, delivery_scope):
    actor, x, binding, link = delivery_scope
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        full_v1.append_identity(
            conn, dict(link["identity"], revision=2, status="REVOKED",
                       revocation=ref(x["store"], uid())),
            case_id=x["case"],
        )
    sent: list[str] = []
    with pytest.raises(IdentityLinkDenied):
        submit_customer_reply(
            conn, binding=binding, reply_event_id=uid(), attempt_id=uid(), retry_key="revoked-key",
            correlation_id=uid(), payload={"text": "不可送出"}, occurred_at="2026-12-21T10:00:00Z",
            submit=lambda: sent.append("provider"),
        )
    assert sent == []


def test_expired_grant_denies_provider_before_submit(conn, delivery_scope):
    actor, x, _binding_unused, _link_unused = delivery_scope
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        thread = uid()
        session, conversation = _room(conn, x, thread=thread)
        expires_at = conn.execute("SELECT clock_timestamp() + interval '0.2 second'").fetchone()[0].isoformat()
        link = _grant(conn, x, session=session, conversation=conversation, expires_at=expires_at)
        binding = _binding(link, session=session, thread=thread)
        binding.update(owner=ref(x["store"], actor), owner_epoch=1)
        thread_scope.append_lease(conn, {
            "schema_version": "1.1", "tenant_id": x["store"], "thread": binding["thread"],
            "owner": binding["owner"], "owner_epoch": 1, "state": "AI_ACTIVE",
            "handoff_attempt": None, "accepted_evidence": None, "connected_evidence": None,
            "expires_at": "2099-01-01T00:00:00Z",
        }, expected_epoch=0)
        conn.execute("SELECT pg_sleep(0.25)")
    sent: list[str] = []
    with pytest.raises(IdentityLinkDenied):
        submit_customer_reply(
            conn, binding=binding, reply_event_id=uid(), attempt_id=uid(), retry_key="expired-key",
            correlation_id=uid(), payload={"text": "不可送出"}, occurred_at="2026-12-21T10:00:00Z",
            submit=lambda: sent.append("provider"),
        )
    assert sent == []


def test_queue_customer_reply_appends_intent_for_current_matching_binding(conn, delivery_scope):
    actor, x, binding, link = delivery_scope
    ids = IdentityIds(
        link["identity"]["link"]["id"], link["identity"]["conversation"]["id"],
        link["identity"]["channel_identity"]["id"], link["identity"]["subject"]["id"], uid(),
        link["identity"]["proof"]["id"],
    )
    subject = Subject(x["store"], "trusted-web", ids.subject_id)
    resolver = PersistentIdentityResolver(conn, lambda value: ids if value == subject else None)
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        text = queue_customer_reply(
            conn, subject=subject, output=AiOutput(x["store"], x["case"], "REPLY", uid(), 0),
            resolver=resolver, event_id=uid(), occurred_at="2026-12-21T10:00:00Z",
            reply_kwargs={"locale": "zh-TW", "purpose": "COMPLAINT", "scale_for": lambda *_: 0},
            reply_binding=binding,
        )
        assert text == "謝謝您反映問題。沒有訂單號也可以先說明發生的情況，請勿提供付款密碼。"
        event = conn.execute(
            "SELECT event_type,payload->>'thread_id',payload->>'identity_grant_id' FROM outbox_event "
            "WHERE tenant_id=%s AND aggregate_id=%s AND event_type='Conversation.CustomerReplyRequested'",
            (x["store"], x["case"]),
        ).fetchone()
    assert event == ("Conversation.CustomerReplyRequested", binding["thread"]["id"],
                     binding["identity_grant"]["id"])


@pytest.mark.parametrize("mismatch", ["subject", "conversation"])
def test_queue_customer_reply_rejects_subject_not_bound_to_grant(conn, delivery_scope, mismatch):
    actor, x, binding, link = delivery_scope
    ids = IdentityIds(
        link["identity"]["link"]["id"], link["identity"]["conversation"]["id"],
        link["identity"]["channel_identity"]["id"], link["identity"]["subject"]["id"], uid(),
        link["identity"]["proof"]["id"],
    )
    subject = Subject(x["store"], "trusted-web", uid() if mismatch == "subject" else ids.subject_id)
    if mismatch == "conversation":
        binding = dict(binding, conversation=ref(x["store"], uid()))
    resolver = PersistentIdentityResolver(conn, lambda _value: ids)
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor), pytest.raises(
        PermissionError, match="subject or conversation",
    ):
        queue_customer_reply(
            conn, subject=subject, output=AiOutput(x["store"], x["case"], "REPLY", uid(), 0),
            resolver=resolver, event_id=uid(), occurred_at="2026-12-21T10:00:00Z",
            reply_kwargs={"locale": "zh-TW", "purpose": "COMPLAINT", "scale_for": lambda *_: 0},
            reply_binding=binding,
        )


@pytest.mark.parametrize("interrupted", [False, True])
def test_inflight_replay_and_restart_do_not_resend(conn, app_database_url, delivery_scope, interrupted):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    _, _, binding, _ = delivery_scope
    entered, release = Event(), Event()
    calls = []
    final = DeliveryReceipt("DELIVERED", "mock-id", "v1", "2026-12-21T10:00:01Z", "2026-12-21T10:00:02Z")

    def provider():
        calls.append("send")
        entered.set()
        assert release.wait(15)
        if interrupted:
            raise TimeoutError("receipt lost")
        return final

    kwargs = dict(binding=binding, reply_event_id=uid(), attempt_id=uid(), retry_key="restart",
                  correlation_id=uid(), payload={"text": "test"}, occurred_at="2026-12-21T10:00:00Z",
                  submit=provider)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(submit_customer_reply, conn, **kwargs)
        try:
            assert entered.wait(10)
            with db.connect(app_database_url) as second:
                second.execute("SET statement_timeout = '5s'")
                second.commit()
                assert submit_customer_reply(second, **kwargs).status == "UNKNOWN"
                with pytest.raises(ValueError, match="replay conflict"):
                    submit_customer_reply(second, **(kwargs | {"payload": {"text": "other"}}))
        finally:
            release.set()
        if interrupted:
            with pytest.raises(TimeoutError, match="receipt lost"):
                first.result()
        else:
            assert first.result() == final
    with db.connect(app_database_url) as restarted:
        if interrupted:
            assert submit_customer_reply(restarted, **kwargs).status == "UNKNOWN"
            assert submit_customer_reply(restarted, **kwargs, reconcile_unknown=lambda: final) == final
        assert submit_customer_reply(restarted, **kwargs) == final
    assert calls == ["send"]
