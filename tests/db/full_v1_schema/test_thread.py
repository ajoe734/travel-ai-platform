"""正式 PG16、合成據點、非管理員 login 及兩條獨立 app_role 連線。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest

from db.repository import case_repository, conversation_repository as repo, db, full_v1, voice_repository
from db.repository.full_v1 import thread_scope
from db.seeds import full_v1 as seed

START = "2020-01-01T00:00:00Z"
VERIFIED = "2020-01-01T00:01:00Z"
END = "2099-01-01T00:00:00Z"


def uid():
    return str(uuid4())


@pytest.fixture
def stores(conn, admin_database_url):
    namespace, actor = uuid4(), uid()
    with conn.transaction():
        login, role = conn.execute("SELECT session_user,current_user").fetchone()
        assert role == "app_role" and login != role
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, login)
    return actor, seed.ids(namespace, "north"), seed.ids(namespace, "south")


def room(conn, x, channel, thread, cases):
    sid, account, conversation = uid(), uid(), uid()
    conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,%s)", (x["store"], account, uid(), channel))
    if channel == "VOICE":
        voice_repository.create_session(conn, tenant_id=x["store"], session_id=sid, case_id=cases[0],
                                        transport="WEBRTC", provider_session_ref=sid, recording_policy={},
                                        recording_status="NOT_REQUESTED", case_owner_revision=0)
        voice_repository.apply_session_command(conn, tenant_id=x["store"], session_id=sid, command="start")
    repo.register_session(conn, thread_id=thread, conversation_id=conversation, session_id=sid,
                          account_id=account, channel=channel, external_ref=conversation, provider_ref=sid,
                          case_ids=cases, session_case=cases[0] if channel == "VOICE" else None)
    return sid, account, conversation


def ref(x, value):
    return dict(tenant_id=x["store"], id=value)


def inbound(x, sid, n):
    return dict(schema_version="1.1", tenant_id=x["store"], event_id=uid(), session=ref(x, sid),
                case=ref(x, x["case"]), sequence=n, aggregate_version=n, channel_sequence=n,
                occurred_at=START, received_at=VERIFIED, causation_id=None, correlation_id=uid(),
                actor=dict(actor_kind="CUSTOMER", actor_id=uid()), visibility="traveler_visible",
                event_type="INBOUND_MESSAGE", producer="fixture", source_event_id=uid(),
                content_hash="a"*64, content_ref=ref(x, uid()), retention="RETAINED")


def grant(conn, x, sid, conversation, subject):
    base = dict(schema_version="1.1", tenant_id=x["store"])
    binding = dict(channel_identity=ref(x, uid()), conversation=ref(x, conversation), subject=ref(x, subject))
    identity = dict(binding, schema_version="1.0", tenant_id=x["store"], link=ref(x, uid()),
                    revision=1, status="VERIFIED", proof=ref(x, uid()))
    full_v1.append_identity(conn, identity, case_id=x["case"])
    challenge = dict(base, **binding, method="OTP", challenge=ref(x, uid()), issued_at=START,
                     verified_at=VERIFIED, expires_at=END, evidence_ref=identity["proof"])
    link = dict(base, identity=identity, challenge=challenge, identity_grant=ref(x, uid()),
                case=ref(x, x["case"]), resource=ref(x, x["order"]), purpose="BOOK",
                expires_at=END, revoked_at=None)
    thread_scope.issue_grant(conn, link, session_id=sid)
    return link


def test_rebuild_and_revoke(conn, stores, app_database_url):
    actor, x, other = stores
    thread, second, subject = uid(), uid(), uid()
    store = dict(tenant_id=x["store"], actor_id=actor)
    with full_v1.store_transaction(conn, **store):
        case_repository.create_case(conn, tenant_id=x["store"], case_id=second, case_type="BOOKING",
                                    demand_revision=1, current_owner={"actor_kind": "EMPLOYEE", "actor_id": actor},
                                    next_step={"summary": "另一案"})
        events, links = [], []
        for n, channel in enumerate(("LINE", "WEB", "VOICE"), 1):
            sid, account, conversation = room(conn, x, channel, thread, [x["case"], second])
            link = grant(conn, x, sid, conversation, subject)
            links.append(link)
            event = dict(inbound(x, sid, n), identity_grant=link["identity_grant"])
            if channel == "VOICE":
                turn = uid()
                voice_repository.append_turn(conn, tenant_id=x["store"], turn_id=turn, session_id=sid,
                                             demand_revision=1, status="FINAL", transcript_ref="fixture")
                event.update(event_type="TRANSCRIPT", segment=dict(
                    schema_version="1.0", tenant_id=x["store"], turn=ref(x, turn), sequence=1,
                    start_ms=0, end_ms=40, confidence=0.9, language="zh-TW"))
            args = dict(thread_id=thread, account_id=account, expected_revision=n-1, event=event)
            assert repo.append_event(conn, **args) == "CREATED"
            assert repo.append_event(conn, **args) == "DUPLICATE"
            events.append(event)
            if n == 1:
                first = sid, account
        assert conn.execute("SELECT turn_id::text FROM transcript_segment").fetchall() == [(turn,)]
        args = dict(thread_id=thread, case_id=x["case"], session_id=sid, subject_id=subject,
                    channel_identity_id=link["identity"]["channel_identity"]["id"],
                    resource_id=x["order"], purpose="BOOK")
        with pytest.raises(PermissionError, match="resource"):
            thread_scope.issue_grant(conn, dict(link, resource=ref(x, other["order"])), session_id=sid)
        expected = repo.replay(conn, **args)
        assert [r["content_ref"] for r in expected] == [e["content_ref"] for e in events]
        for change in (dict(case_id=second), dict(subject_id=uid()), dict(purpose="FAQ"),
                       dict(channel_identity_id=uid()), dict(resource_id=other["order"])):
            assert repo.replay(conn, **dict(args, **change)) == []
        wrong = dict(inbound(x, first[0], 4), case=ref(x, second), identity_grant=links[0]["identity_grant"])
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            repo.append_event(conn, thread_id=thread, account_id=first[1], expected_revision=3, event=wrong)
        assert repo.append_event(conn, thread_id=thread, account_id=first[1], expected_revision=3,
                                 event=dict(inbound(x, first[0], 4), case=ref(x, second))) == "CREATED"
        assert conn.execute("SELECT count(*) FROM inbox_event").fetchone() == (4,)
        assert conn.execute("SELECT count(*) FROM outbox_event").fetchone() == (4,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute("DELETE FROM conversation_event")
    with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **store):
        assert repo.replay(fresh, **args) == expected
        for i in (0, 2):
            full_v1.append_identity(fresh, dict(links[i]["identity"], status="REVOKED", revision=2,
                                               revocation=ref(x, uid())), case_id=x["case"])
            assert repo.replay(fresh, **args) == (expected[1:] if i == 0 else [])
    with full_v1.store_transaction(conn, tenant_id=other["store"], actor_id=actor):
        assert not repo.replay(conn, **args)
        assert not conn.execute("SELECT FROM transcript_segment").fetchall()
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute("INSERT INTO conversation_thread VALUES (%s,%s)", (x["store"], uid()))
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute("INSERT INTO thread_case VALUES (%s,%s,%s)", (other["store"], thread, other["case"]))


def test_revision_race(conn, stores, app_database_url):
    actor, x, _ = stores
    thread, barrier = uid(), Barrier(2)
    store = dict(tenant_id=x["store"], actor_id=actor)
    with full_v1.store_transaction(conn, **store):
        sid, account, _ = room(conn, x, "WEB", thread, [x["case"]])

    def append(event):
        with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **store):
            barrier.wait(timeout=10)
            try:
                return repo.append_event(fresh, thread_id=thread, account_id=account,
                                         expected_revision=0, event=event)
            except ValueError as exc:
                return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(append, [inbound(x, sid, 1), inbound(x, sid, 1)])) == ["CREATED", "revision"]
    with full_v1.store_transaction(conn, **store):
        assert conn.execute("SELECT sequence FROM conversation_event").fetchall() == [(1,)]
        assert conn.execute("SELECT sequence FROM outbox_event").fetchall() == [(1,)]


def test_lease_delivery_and_mapping(conn, stores):
    actor, x, other = stores
    thread = uid()
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        seed.itinerary(conn, x)
        sid, account, _ = room(conn, x, "LINE", thread, [x["case"]])
        base = dict(schema_version="1.1", tenant_id=x["store"])
        lease = dict(base, thread=ref(x, thread), owner=ref(x, actor), owner_epoch=1, state="AI_ACTIVE",
                     expires_at=END, handoff_attempt=None, accepted_evidence=None, connected_evidence=None)
        thread_scope.append_lease(conn, lease, expected_epoch=0)
        args = dict(thread_id=thread, account_id=account)
        answer = dict(inbound(x, sid, 1), event_type="AI_RESPONSE", owner_epoch=1,
                      actor=dict(actor_kind="AI_AGENT", actor_id=actor),
                      evidence_links=[dict(base, source=seed.source(x), payload_hash="c"*64,
                                           visibility="internal", evidence_ref=ref(x, uid()))])
        assert repo.append_event(conn, **args, expected_revision=0, event=answer) == "CREATED"
        delivery = dict(inbound(x, sid, 2), event_type="DELIVERY", causation_id=answer["event_id"],
                        delivery=dict(schema_version="1.0", tenant_id=x["store"], attempt=1, status="UNKNOWN"))
        assert repo.append_event(conn, **args, expected_revision=1, event=delivery) == "CREATED"
        assert conn.execute("SELECT status FROM response_delivery").fetchall() == [("UNKNOWN",)]
        assert conn.execute("SELECT evidence_id::text FROM evidence_link").fetchone()[0] == (
            answer["evidence_links"][0]["evidence_ref"]["id"])
        human = dict(lease, owner_epoch=2, state="HUMAN_ACTIVE", handoff_attempt=ref(x, uid()),
                     accepted_evidence=ref(x, uid()), connected_evidence=ref(x, uid()))
        thread_scope.append_lease(conn, human, expected_epoch=1)
        with pytest.raises(PermissionError):
            repo.append_event(conn, **args, expected_revision=2, event=dict(
                answer, sequence=3, aggregate_version=3, channel_sequence=3, event_id=uid(), source_event_id=uid()))
        version = uid()
        source = dict(seed.source(x), purpose="FAQ", observed_at=START)
        full_v1.record_source(conn, source, version_id=version, revision=1, fragment_ref="doc", confirmed=True)
        scope = dict(channel="LINE", purpose="FAQ", visibility="traveler_visible")
        mapping = dict(base, **scope, store=ref(x, x["store"]), source=source["source"], dataset_id="fixture",
                       document="doc", source_revision="etag-1", source_hash="b"*64, approval=ref(x, uid()),
                       approved_at=START, effective_from=START, effective_until=END, revoked_at=None)
        with pytest.raises(ValueError, match="store"):
            thread_scope.map_dataset(conn, dict(mapping, store=ref(x, other["store"])), version_id=version, revision=1)
        thread_scope.map_dataset(conn, mapping, version_id=version, revision=1)
        assert thread_scope.current_datasets(conn, **scope)[0]["source"] == source["source"]
        full_v1.record_source(conn, dict(source, usage="HISTORICAL_ONLY"), version_id=version, revision=2,
                              fragment_ref="withdrawn", confirmed=True)
        assert thread_scope.current_datasets(conn, **scope) == []


def test_provider_retry_and_conflict(conn, stores):
    actor, x, other = stores
    thread = uid()
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        sid, account, _ = room(conn, x, "WEB", thread, [x["case"]])
        event = inbound(x, sid, 1)
        args = dict(thread_id=thread, account_id=account, expected_revision=0)
        with pytest.raises(ValueError, match="account"):
            repo.append_event(conn, **dict(args, account_id=other["account"]), event=event)
        with pytest.raises(ValueError, match="tenant_id"):
            repo.append_event(conn, **args, event=dict(event, content_ref=ref(other, uid())))
        assert repo.append_event(conn, **args, event=event) == "CREATED"
        retry = dict(event, event_id=uid(), sequence=2, aggregate_version=2, received_at=END)
        assert repo.append_event(conn, **args, event=retry) == "DUPLICATE"
        assert repo.append_event(conn, **args, event=dict(retry, content_hash="f"*64)) == "CONFLICT"
        assert conn.execute("SELECT processing_status FROM inbox_event").fetchall() == [("QUARANTINED",)]
        assert conn.execute("SELECT conflicting_hash FROM inbox_event_conflict").fetchall() == [("f"*64,)]
        assert conn.execute("SELECT id::text FROM conversation_event").fetchall() == [(event["event_id"],)]


def test_membership_boundary_and_foreign_account(conn, stores, admin_database_url):
    actor, x, other = stores
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        _, account, _ = room(conn, x, "WEB", uid(), [x["case"]])
    with full_v1.store_transaction(conn, tenant_id=other["store"], actor_id=actor):
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            repo.register_session(conn, thread_id=uid(), conversation_id=uid(), session_id=uid(),
                                  account_id=account, channel="WEB", external_ref="room", provider_ref="test",
                                  case_ids=[other["case"]])
        assert not conn.execute("SELECT * FROM conversation_thread").fetchall()
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("UPDATE store_membership SET revoked_at=now() WHERE tenant_id=%s", (x["store"],))
    with pytest.raises(PermissionError, match="store"):
        with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
            pytest.fail("revoked membership")
    with db.tenant_transaction(conn, x["store"]):
        assert not conn.execute("SELECT id FROM channel_session").fetchall()
