"""PostgreSQL regressions for the current identity-link reader.

The callback is the external-effect boundary in these tests.  It is mocked,
but the authorization decision itself uses the production migration,
repository writers and app_role/RLS connection.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest

from db.repository import case_repository, db, full_v1
from db.repository import conversation_repository as conversations
from db.repository.full_v1 import thread_scope
from db.seeds import full_v1 as seed
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.conversations.identity_link import IdentityLinkDenied, authorize_current_link, submit_or_deliver

START = "2020-01-01T00:00:00Z"
VERIFIED = "2020-01-01T00:01:00Z"
END = "2099-01-01T00:00:00Z"


def uid():
    return str(uuid4())


def ref(store, value):
    return {"tenant_id": store, "id": str(value)}


@pytest.fixture
def scenario(conn, admin_database_url):
    namespace, actor = uuid4(), uid()
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        login = conn.execute("SELECT session_user").fetchone()[0]
        seed.enroll(admin, namespace, actor, login)
    return actor, seed.ids(namespace, "north"), seed.ids(namespace, "south")


def _room(conn, x, *, thread, channel="WEB", status="ACTIVE"):
    session, account, conversation = uid(), uid(), uid()
    conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,%s)",
                 (x["store"], account, uid(), channel))
    conversations.register_session(
        conn, thread_id=thread, conversation_id=conversation, session_id=session,
        account_id=account, channel=channel, external_ref=conversation, provider_ref=session,
        case_ids=[x["case"]], status=status,
    )
    return session, conversation


def _grant(conn, x, *, session, conversation, subject=None):
    subject, channel_identity, link_id, proof = subject or uid(), uid(), uid(), uid()
    identity = {
        "schema_version": "1.0", "tenant_id": x["store"], "link": ref(x["store"], link_id),
        "revision": 1, "conversation": ref(x["store"], conversation),
        "channel_identity": ref(x["store"], channel_identity), "subject": ref(x["store"], subject),
        "status": "VERIFIED", "proof": ref(x["store"], proof),
    }
    full_v1.append_identity(conn, identity, case_id=x["case"])
    link = {
        "schema_version": "1.1", "tenant_id": x["store"], "identity": identity,
        "challenge": {
            "schema_version": "1.1", "tenant_id": x["store"], "challenge": ref(x["store"], uid()),
            "conversation": ref(x["store"], conversation),
            "channel_identity": ref(x["store"], channel_identity), "subject": ref(x["store"], subject),
            "method": "OTP", "issued_at": START, "verified_at": VERIFIED, "expires_at": END,
            "evidence_ref": ref(x["store"], proof),
        },
        "identity_grant": ref(x["store"], uid()), "case": ref(x["store"], x["case"]),
        "resource": ref(x["store"], x["order"]), "purpose": "BOOK", "expires_at": END,
        "revoked_at": None,
    }
    thread_scope.issue_grant(conn, link, session_id=session)
    return link


def _binding(link, *, session, thread):
    identity = link["identity"]
    return {
        "schema_version": "1.1", "tenant_id": link["tenant_id"], "environment": "MOCK",
        "thread": ref(link["tenant_id"], thread), "thread_revision": 1,
        "session": ref(link["tenant_id"], session), "conversation": identity["conversation"],
        "channel_identity": identity["channel_identity"], "subject": identity["subject"],
        "identity_grant": link["identity_grant"], "link_revision": 1, "case": link["case"],
        "case_revision": 1, "demand_revision": 1, "work": ref(link["tenant_id"], uid()),
        "work_revision": 1, "owner": ref(link["tenant_id"], uid()), "owner_epoch": 1,
        "owner_revision": 0, "resource": link["resource"], "purpose": link["purpose"],
    }


def _prepared(conn, x):
    thread = uid()
    session, conversation = _room(conn, x, thread=thread)
    link = _grant(conn, x, session=session, conversation=conversation)
    return link, _binding(link, session=session, thread=thread)


def test_reader_allows_current_scoped_grant_and_rejects_cross_store(conn, scenario):
    actor, north, south = scenario
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        link, binding = _prepared(conn, north)
        current = authorize_current_link(binding, tenant_id=north["store"],
                                         read_current=PostgresIdentityLinkReader(conn, binding))
        assert current.link["identity_grant"] == link["identity_grant"]
    with full_v1.store_transaction(conn, tenant_id=south["store"], actor_id=actor):
        with pytest.raises(PermissionError):
            PostgresIdentityLinkReader(conn, binding).read()


@pytest.mark.parametrize("order", ["revocation_commits_first", "reader_finishes_first"])
@pytest.mark.parametrize("mutation", ["revoked", "reverified_with_new_proof"])
def test_latest_revision_race_never_runs_callback_after_fresh_reader(
    conn, app_database_url, scenario, order, mutation,
):
    actor, north, _ = scenario
    store = {"tenant_id": north["store"], "actor_id": actor}
    with full_v1.store_transaction(conn, **store):
        link, binding = _prepared(conn, north)
    ready, reader_finished, revocation_committed = Barrier(2), Barrier(2), Barrier(2)
    callbacks = []

    def revoke():
        with db.connect(app_database_url) as other, full_v1.store_transaction(other, **store):
            ready.wait(timeout=10)
            if order == "reader_finishes_first":
                reader_finished.wait(timeout=10)
            change = (dict(link["identity"], revision=2, status="REVOKED",
                           revocation=ref(north["store"], uid())) if mutation == "revoked" else
                      dict(link["identity"], revision=2, proof=ref(north["store"], uid())))
            full_v1.append_identity(other, change, case_id=north["case"])
        revocation_committed.wait(timeout=10)

    def submit():
        with db.connect(app_database_url) as other, full_v1.store_transaction(other, **store):
            reader = PostgresIdentityLinkReader(other, binding)
            ready.wait(timeout=10)
            if order == "reader_finishes_first":
                authorize_current_link(binding, tenant_id=north["store"], read_current=reader)
                reader_finished.wait(timeout=10)
            revocation_committed.wait(timeout=10)
            with pytest.raises(IdentityLinkDenied):
                submit_or_deliver(binding, tenant_id=north["store"], read_current=reader,
                                  perform=lambda: callbacks.append("effect"))

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda fn: fn(), (revoke, submit)))
    assert callbacks == []
    with full_v1.store_transaction(conn, **store):
        assert conn.execute("SELECT revision,status FROM identity_link ORDER BY revision").fetchall() == [
            (1, "VERIFIED"), (2, "REVOKED" if mutation == "revoked" else "VERIFIED")]


def test_invalid_session_or_expired_grant_preserve_history_but_deny_old_binding(conn, admin_database_url, scenario):
    actor, north, _ = scenario
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        thread = uid()
        session, conversation = _room(conn, north, thread=thread, status="CLOSED")
        link = _grant(conn, north, session=session, conversation=conversation)
        binding = _binding(link, session=session, thread=thread)
        with pytest.raises(PermissionError):
            PostgresIdentityLinkReader(conn, binding).read()
        # An independent split link is usable; the closed session/grant is retained.
        active_link, active_binding = _prepared(conn, north)
        delivered = []
        submit_or_deliver(active_binding, tenant_id=north["store"],
                          read_current=PostgresIdentityLinkReader(conn, active_binding),
                          perform=lambda: delivered.append("once"))
        assert delivered == ["once"]
        assert conn.execute("SELECT count(*) FROM identity_link").fetchone() == (2,)
        assert conn.execute("SELECT count(*) FROM session_grant").fetchone() == (2,)
        assert link["identity_grant"] != active_link["identity_grant"]
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("UPDATE session_grant SET expires_at=clock_timestamp() WHERE tenant_id=%s AND id=%s",
                      (north["store"], active_link["identity_grant"]["id"]))
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        with pytest.raises(IdentityLinkDenied):
            authorize_current_link(active_binding, tenant_id=north["store"],
                                   read_current=PostgresIdentityLinkReader(conn, active_binding))
