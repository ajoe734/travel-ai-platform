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

from db.repository import db, full_v1
from db.repository import conversation_repository as conversations
from db.repository import voice_repository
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
        # The app connection is intentionally non-autocommit.  Finish this
        # authentication lookup before store_transaction(), which only accepts
        # an IDLE connection and establishes its own tenant-local transaction.
        with conn.transaction():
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


def _voice_room(conn, x, *, thread):
    """Make a VOICE channel session whose channel row can remain ACTIVE."""
    session, account, conversation, provider = uid(), uid(), uid(), uid()
    voice_repository.create_session(
        conn, tenant_id=x["store"], session_id=session, case_id=x["case"],
        transport="SIP_TEST", provider_session_ref=provider,
        recording_policy={"recording": False}, recording_status="NOT_REQUESTED",
        case_owner_revision=0,
    )
    voice_repository.apply_session_command(
        conn, tenant_id=x["store"], session_id=session, command="start",
    )
    conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,%s)",
                 (x["store"], account, uid(), "VOICE"))
    conversations.register_session(
        conn, thread_id=thread, conversation_id=conversation, session_id=session,
        account_id=account, channel="VOICE", external_ref=conversation, provider_ref=provider,
        case_ids=[x["case"]], session_case=x["case"], status="ACTIVE",
    )
    return session, conversation


def _grant(conn, x, *, session, conversation, subject=None, expires_at=END, method="OTP"):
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
            "method": method, "issued_at": START, "verified_at": VERIFIED, "expires_at": END,
            "evidence_ref": ref(x["store"], proof),
        },
        "identity_grant": ref(x["store"], uid()), "case": ref(x["store"], x["case"]),
        "resource": ref(x["store"], x["order"]), "purpose": "BOOK", "expires_at": expires_at,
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


def _retent(value, tenant_id):
    """Keep hostile foreign UUIDs while making their references schema-valid."""
    if isinstance(value, dict):
        return {key: (tenant_id if key == "tenant_id" else _retent(item, tenant_id))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_retent(item, tenant_id) for item in value]
    return value


def _prepared(conn, x):
    thread = uid()
    session, conversation = _room(conn, x, thread=thread)
    link = _grant(conn, x, session=session, conversation=conversation)
    return link, _binding(link, session=session, thread=thread)


def _event(x, *, session, grant, sequence=1):
    return {
        "schema_version": "1.1", "tenant_id": x["store"], "event_id": uid(),
        "session": ref(x["store"], session), "case": ref(x["store"], x["case"]),
        "sequence": sequence, "aggregate_version": sequence, "channel_sequence": sequence,
        "occurred_at": START, "received_at": VERIFIED, "causation_id": None,
        "correlation_id": uid(), "actor": {"actor_kind": "CUSTOMER", "actor_id": uid()},
        "visibility": "traveler_visible", "event_type": "INBOUND_MESSAGE", "producer": "fixture",
        "source_event_id": uid(), "content_hash": "a" * 64,
        "content_ref": ref(x["store"], uid()), "retention": "RETAINED",
        "identity_grant": grant,
    }


def _replay(conn, binding):
    return conversations.replay(
        conn, thread_id=binding["thread"]["id"], case_id=binding["case"]["id"],
        session_id=binding["session"]["id"], subject_id=binding["subject"]["id"],
        channel_identity_id=binding["channel_identity"]["id"],
        resource_id=binding["resource"]["id"], purpose=binding["purpose"],
    )


@pytest.mark.parametrize("method", ["OTP", "AUTHENTICATED_SESSION", "BOOKING_CONTACT"])
def test_reader_allows_current_scoped_grant_and_rejects_cross_store(conn, scenario, method):
    actor, north, south = scenario
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        thread = uid()
        session, conversation = _room(conn, north, thread=thread)
        link = _grant(conn, north, session=session, conversation=conversation, method=method)
        binding = _binding(link, session=session, thread=thread)
        current = authorize_current_link(binding, tenant_id=north["store"],
                                         read_current=PostgresIdentityLinkReader(conn, binding))
        assert current.link["identity_grant"] == link["identity_grant"]
    with full_v1.store_transaction(conn, tenant_id=south["store"], actor_id=actor):
        # Native north binding is rejected before SQL.  A re-tenanted copy
        # proves the complementary case: it is valid input carrying north's
        # UUIDs, reaches app_role/RLS, and sees no south grant.
        with pytest.raises(IdentityLinkDenied, match="identity link binding"):
            PostgresIdentityLinkReader(conn, binding).read()
        with pytest.raises(IdentityLinkDenied, match="current session grant"):
            PostgresIdentityLinkReader(conn, _retent(binding, south["store"])).read()


@pytest.mark.parametrize("command", ["disconnect", "close"])
def test_voice_disconnect_or_close_denies_even_when_channel_session_remains_active(conn, scenario, command):
    actor, north, _ = scenario
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        session, conversation = _voice_room(conn, north, thread=uid())
        link = _grant(conn, north, session=session, conversation=conversation)
        binding = _binding(link, session=session, thread=conn.execute(
            "SELECT thread_id::text FROM channel_session WHERE tenant_id=%s AND id=%s",
            (north["store"], session),
        ).fetchone()[0])
        assert authorize_current_link(binding, tenant_id=north["store"],
                                      read_current=PostgresIdentityLinkReader(conn, binding))
        voice_repository.apply_session_command(
            conn, tenant_id=north["store"], session_id=session, command=command,
        )
        assert conn.execute("SELECT status FROM channel_session WHERE tenant_id=%s AND id=%s",
                            (north["store"], session)).fetchone() == ("ACTIVE",)
        with pytest.raises(IdentityLinkDenied, match="current session grant"):
            authorize_current_link(binding, tenant_id=north["store"],
                                   read_current=PostgresIdentityLinkReader(conn, binding))


@pytest.mark.parametrize("order", ["revocation_commits_first", "reader_finishes_first"])
@pytest.mark.parametrize("mutation", ["revoked", "reverified_with_new_proof", "reverified_with_same_proof"])
def test_latest_revision_race_rechecks_submit_and_delivery_separately(
    conn, app_database_url, scenario, order, mutation,
):
    actor, north, _ = scenario
    store = {"tenant_id": north["store"], "actor_id": actor}
    with full_v1.store_transaction(conn, **store):
        link, binding = _prepared(conn, north)
    ready, submit_finished, revocation_committed = Barrier(2), Barrier(2), Barrier(2)
    # Keep the attempted boundaries separate from effect callbacks: an empty
    # callback list alone cannot establish that the submit path was exercised.
    boundaries, callbacks = [], []

    with full_v1.store_transaction(conn, **store):
        event = _event(north, session=binding["session"]["id"], grant=link["identity_grant"])
        assert conversations.append_event(
            conn, thread_id=binding["thread"]["id"], account_id=conn.execute(
                "SELECT account_id FROM channel_session WHERE id=%s", (binding["session"]["id"],),
            ).fetchone()[0], expected_revision=0, event=event,
        ) == "CREATED"
        assert _replay(conn, binding) == [{"event_id": event["event_id"], "sequence": 1,
                                           "event_type": "INBOUND_MESSAGE", "content_ref": event["content_ref"]}]

    def revoke():
        with db.connect(app_database_url) as other, full_v1.store_transaction(other, **store):
            ready.wait(timeout=10)
            if order == "reader_finishes_first":
                submit_finished.wait(timeout=10)
            change = (dict(link["identity"], revision=2, status="REVOKED",
                           revocation=ref(north["store"], uid())) if mutation == "revoked" else
                      dict(link["identity"], revision=2,
                           proof=(ref(north["store"], uid()) if mutation == "reverified_with_new_proof"
                                  else link["identity"]["proof"])))
            full_v1.append_identity(other, change, case_id=north["case"])
        revocation_committed.wait(timeout=10)

    def submit():
        with db.connect(app_database_url) as other, full_v1.store_transaction(other, **store):
            reader = PostgresIdentityLinkReader(other, binding)
            ready.wait(timeout=10)
            if order == "reader_finishes_first":
                # The submit boundary was valid before the distinct revoke
                # transaction commits.  Delivery is a new boundary and must
                # re-read after that commit.
                boundaries.append("submit")
                submit_or_deliver(binding, tenant_id=north["store"], read_current=reader,
                                  perform=lambda: callbacks.append("submit"))
                submit_finished.wait(timeout=10)
            revocation_committed.wait(timeout=10)
            # When revocation commits before either effect boundary, exercise
            # both submit and delivery.  Each call traverses
            # submit_or_deliver -> authorize_current_link -> reader and must
            # stop before its callback.
            for boundary in (("submit", "submit"), ("delivery", "delivery")):
                if order == "reader_finishes_first" and boundary[0] == "submit":
                    continue
                boundaries.append(boundary[0])
                with pytest.raises(IdentityLinkDenied):
                    submit_or_deliver(binding, tenant_id=north["store"], read_current=reader,
                                      perform=lambda boundary=boundary: callbacks.append(boundary[1]))

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda fn: fn(), (revoke, submit)))
    assert boundaries == ["submit", "delivery"]
    assert callbacks == (["submit"] if order == "reader_finishes_first" else [])
    with full_v1.store_transaction(conn, **store):
        assert conn.execute("SELECT revision,status FROM identity_link ORDER BY revision").fetchall() == [
            (1, "VERIFIED"), (2, "REVOKED" if mutation == "revoked" else "VERIFIED")]
        if mutation == "reverified_with_same_proof":
            # This binding now has the latest revision and the same proof, so
            # _check_identity alone would accept it.  The reader must still
            # reject the retained revision-1 grant before that shared gate.
            latest_binding = dict(binding, link_revision=2)
            with pytest.raises(IdentityLinkDenied):
                authorize_current_link(
                    latest_binding, tenant_id=north["store"],
                    read_current=PostgresIdentityLinkReader(conn, latest_binding),
                )
        assert conn.execute("SELECT count(*) FROM conversation_event").fetchone() == (1,)
        # replay uses the same current grant/revision rule and retains the
        # immutable event while withholding it from the stale binding.
        assert _replay(conn, binding) == []


def test_closed_session_denies_submit_and_delivery_before_callbacks(conn, scenario):
    actor, north, _ = scenario
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        # Keep the link itself current and VERIFIED.  The denial must come from
        # the reader's current session-status predicate, not from a stale grant
        # or identity-link revision.
        thread = uid()
        session, conversation = _room(conn, north, thread=thread, status="CLOSED")
        link = _grant(conn, north, session=session, conversation=conversation)
        binding = _binding(link, session=session, thread=thread)
        callbacks = []
        for boundary in ("submit", "delivery"):
            with pytest.raises(IdentityLinkDenied):
                # This exercises submit_or_deliver -> authorize_current_link
                # -> PostgresIdentityLinkReader at each effect boundary.
                submit_or_deliver(
                    binding, tenant_id=north["store"],
                    read_current=PostgresIdentityLinkReader(conn, binding),
                    perform=lambda boundary=boundary: callbacks.append(boundary),
                )
        assert callbacks == []


def test_split_reconnect_and_new_account_preserve_history_but_deny_old_binding(conn, scenario):
    actor, north, _ = scenario
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        thread = uid()
        session, conversation = _room(conn, north, thread=thread)
        link = _grant(conn, north, session=session, conversation=conversation)
        binding = _binding(link, session=session, thread=thread)
        event = _event(north, session=session, grant=link["identity_grant"])
        account = conn.execute(
            "SELECT account_id FROM channel_session WHERE id=%s", (session,),
        ).fetchone()[0]
        assert conversations.append_event(
            conn, thread_id=thread, account_id=account, expected_revision=0, event=event,
        ) == "CREATED"
        assert _replay(conn, binding) == [{"event_id": event["event_id"], "sequence": 1,
                                           "event_type": "INBOUND_MESSAGE", "content_ref": event["content_ref"]}]

        # The wrong old link is append-only revoked before a separate account
        # reconnects.  The old grant and its event remain durable, but cannot
        # authorize either a new submit or delivery.
        full_v1.append_identity(
            conn, dict(link["identity"], revision=2, status="REVOKED",
                       revocation=ref(north["store"], uid())),
            case_id=north["case"],
        )
        old_callbacks = []
        for boundary in ("submit", "delivery"):
            with pytest.raises(IdentityLinkDenied):
                submit_or_deliver(binding, tenant_id=north["store"],
                                  read_current=PostgresIdentityLinkReader(conn, binding),
                                  perform=lambda boundary=boundary: old_callbacks.append(boundary))
        assert old_callbacks == []
        assert _replay(conn, binding) == []

        # A newly established account/link is independent and remains usable.
        active_link, active_binding = _prepared(conn, north)
        delivered = []
        submit_or_deliver(active_binding, tenant_id=north["store"],
                          read_current=PostgresIdentityLinkReader(conn, active_binding),
                          perform=lambda: delivered.append("once"))
        assert delivered == ["once"]
        assert conn.execute("SELECT count(*) FROM identity_link").fetchone() == (3,)
        assert conn.execute("SELECT count(*) FROM session_grant").fetchone() == (2,)
        assert conn.execute(
            "SELECT grant_id::text,thread_id::text,session_id::text FROM conversation_event WHERE id=%s",
            (event["event_id"],),
        ).fetchone() == (link["identity_grant"]["id"], thread, session)
        assert link["identity_grant"] != active_link["identity_grant"]
        assert binding["channel_identity"] != active_binding["channel_identity"]
        assert binding["session"] != active_binding["session"]
        assert binding["conversation"] != active_binding["conversation"]


def test_short_lived_grant_uses_pg_clock_and_cannot_be_renewed_by_new_proof(conn, scenario):
    actor, north, _ = scenario
    store = {"tenant_id": north["store"], "actor_id": actor}
    with full_v1.store_transaction(conn, **store):
        thread = uid()
        session, conversation = _room(conn, north, thread=thread)
        expires_at = conn.execute(
            "SELECT clock_timestamp() + interval '0.2 second'"
        ).fetchone()[0].isoformat()
        link = _grant(conn, north, session=session, conversation=conversation, expires_at=expires_at)
        binding = _binding(link, session=session, thread=thread)
        assert authorize_current_link(binding, tenant_id=north["store"],
                                      read_current=PostgresIdentityLinkReader(conn, binding))
    with full_v1.store_transaction(conn, **store):
        # This wait and subsequent reader query both use PostgreSQL's clock,
        # never a test-process/client time source.
        conn.execute("SELECT pg_sleep(0.25)")
        with pytest.raises(IdentityLinkDenied):
            authorize_current_link(binding, tenant_id=north["store"],
                                   read_current=PostgresIdentityLinkReader(conn, binding))
