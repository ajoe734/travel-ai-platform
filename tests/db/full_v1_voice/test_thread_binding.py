"""Voice gateway 的 canonical Thread/Case 原子綁定（正式 PostgreSQL）。"""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest

from db.repository import case_repository, db, full_v1
from db.seeds import full_v1 as seed
from services.voice.errors import ResumeChallengeRejected, VoiceSessionNotFound
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding


def uid():
    return str(uuid4())


@pytest.fixture
def stores(conn, admin_database_url):
    namespace, actor = uuid4(), uid()
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, "eng02_test_app_user")
    return actor, seed.ids(namespace, "north"), seed.ids(namespace, "south")


def resolved(conn, store, case_id, *, provider_ref, thread_id=None, account_id=None, conversation_id=None, external_ref=None):
    account_id = account_id or uid()
    conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')", (store, account_id, uid()))
    return TrustedVoiceBinding(
        tenant_id=store, case_id=case_id, thread_id=thread_id or uid(),
        account_id=account_id, conversation_id=conversation_id or uid(),
        external_ref=external_ref or "gateway:" + uid(),
        provider_ref=provider_ref,
    )


def create(conn, binding):
    return VoiceService().create_thread_bound_session(
        conn, binding=binding, transport="WEBRTC", provider_session_ref=binding.provider_ref,
        recording_policy={}, recording_notice_given=False,
    )


def create_with_transport(conn, binding, transport):
    return VoiceService().create_thread_bound_session(
        conn, binding=binding, transport=transport, provider_session_ref=binding.provider_ref,
        recording_policy={}, recording_notice_given=False,
    )


def count(conn):
    return conn.execute("SELECT (SELECT count(*) FROM voice_session), (SELECT count(*) FROM channel_session), (SELECT count(*) FROM conversation_thread)").fetchone()


def case_and_order_count(conn):
    return conn.execute("SELECT (SELECT count(*) FROM case_record), (SELECT count(*) FROM order_record)").fetchone()


def test_trusted_binding_is_atomic_and_replay_returns_original_session(conn, stores):
    actor, north, _ = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        binding = resolved(conn, north["store"], north["case"], provider_ref="drts:call-1")
        first = create(conn, binding)
        replay = create(conn, binding)
        assert replay["id"] == first["id"]
        assert count(conn) == (1, 1, 1)
        linked = conn.execute("""SELECT s.id::text,s.voice_id::text,s.thread_id::text,s.case_id::text,
                                        v.provider_session_ref
                                 FROM channel_session s JOIN voice_session v
                                   ON (v.tenant_id,v.id)=(s.tenant_id,s.voice_id)""").fetchone()
        assert linked == (first["id"], first["id"], binding.thread_id, north["case"], "drts:call-1")


@pytest.mark.parametrize("change", ("case", "account", "thread", "conversation"))
def test_replay_binding_mismatch_rejects_without_orphans(conn, stores, change):
    actor, north, _ = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        binding = resolved(conn, north["store"], north["case"], provider_ref="drts:call-2")
        create(conn, binding)
        values = dict(binding.__dict__)
        if change == "case":
            other_case = uid()
            case_repository.create_case(conn, tenant_id=north["store"], case_id=other_case, case_type="BOOKING",
                                        demand_revision=1, current_owner={"actor_kind": "AI_AGENT", "actor_id": actor}, next_step={})
            values["case_id"] = other_case
        elif change == "account":
            values["account_id"] = uid()
        elif change == "thread":
            values["thread_id"] = uid()
        else:
            values["conversation_id"] = uid()
        with pytest.raises(ValueError, match="binding"):
            create(conn, TrustedVoiceBinding(**values))
        assert count(conn) == (1, 1, 1)


def test_provider_ref_mismatch_rejects_before_creating_any_session(conn, stores):
    actor, north, _ = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        binding = resolved(conn, north["store"], north["case"], provider_ref="drts:trusted")
        with pytest.raises(ValueError, match="provider reference"):
            VoiceService().create_thread_bound_session(
                conn, binding=binding, transport="WEBRTC", provider_session_ref="drts:untrusted",
                recording_policy={}, recording_notice_given=False,
            )
        assert count(conn) == (0, 0, 0)


@pytest.mark.parametrize("transport", ("SIP", "UNKNOWN", ""))
def test_invalid_transport_rejects_before_creating_or_replaying(conn, stores, transport):
    actor, north, _ = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        binding = resolved(conn, north["store"], north["case"], provider_ref="drts:transport-invalid:" + uid())
        with pytest.raises(ValueError, match="WEBRTC"):
            create_with_transport(conn, binding, transport)
        assert count(conn) == (0, 0, 0)
        create(conn, binding)
        with pytest.raises(ValueError, match="WEBRTC"):
            create_with_transport(conn, binding, transport)
        assert count(conn) == (1, 1, 1)


def test_replay_transport_must_match_original_voice_session(conn, stores):
    actor, north, _ = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        binding = resolved(conn, north["store"], north["case"], provider_ref="drts:transport-replay")
        first = create(conn, binding)
        assert create(conn, binding)["id"] == first["id"]
        with pytest.raises(ValueError, match="transport"):
            create_with_transport(conn, binding, "SIP_TEST")
        assert count(conn) == (1, 1, 1)


def test_cross_tenant_case_rejected_without_session(conn, stores):
    actor, north, south = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        binding = resolved(conn, north["store"], south["case"], provider_ref="drts:cross")
        with pytest.raises(VoiceSessionNotFound, match="case not found"):
            create(conn, binding)
        assert count(conn) == (0, 0, 0)


def test_register_failure_rolls_back_voice_and_thread_rows(conn, stores):
    actor, north, _ = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        binding = TrustedVoiceBinding(
            tenant_id=north["store"], case_id=north["case"], thread_id=uid(),
            conversation_id=uid(), account_id=uid(), external_ref="gateway:" + uid(),
            provider_ref="drts:missing-account",
        )
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            create(conn, binding)
        assert count(conn) == (0, 0, 0)


def test_disconnect_reconnect_returns_same_binding_without_case_or_transaction(conn, stores):
    actor, north, _ = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        binding = resolved(conn, north["store"], north["case"], provider_ref="drts:reconnect")
        before_case_and_order = case_and_order_count(conn)
        session = create(conn, binding)
        voice = VoiceService()
        voice.start_session(conn, tenant_id=north["store"], session_id=session["id"])
        voice.disconnect_session(conn, tenant_id=north["store"], session_id=session["id"])
        replay = create(conn, binding)
        assert replay["id"] == session["id"]
        assert replay["status"] == "DISCONNECTED"
        with pytest.raises(ResumeChallengeRejected):
            voice.issue_resume_challenge(
                conn, tenant_id=north["store"], session_id=session["id"], proof="", expires_at="infinity",
            )
        challenge = voice.issue_resume_challenge(
            conn, tenant_id=north["store"], session_id=session["id"], proof="trusted-resume", expires_at="infinity",
        )
        assert voice.resume_session(
            conn, tenant_id=north["store"], session_id=session["id"], challenge_id=challenge, proof="wrong-proof",
        ) is None
        assert create(conn, binding)["status"] == "DISCONNECTED"
        resumed = voice.resume_session(
            conn, tenant_id=north["store"], session_id=session["id"], challenge_id=challenge, proof="trusted-resume",
        )
        assert resumed is not None and resumed["status"] == "ACTIVE"
        assert conn.execute(
            "SELECT case_id::text FROM thread_case WHERE tenant_id=%s AND thread_id=%s",
            (north["store"], binding.thread_id),
        ).fetchall() == [(north["case"],)]
        assert count(conn) == (1, 1, 1)
        assert case_and_order_count(conn) == before_case_and_order


def test_concurrent_replay_keeps_one_binding(admin_database_url, app_database_url, stores):
    actor, north, _ = stores
    with db.connect(app_database_url) as setup, full_v1.store_transaction(setup, tenant_id=north["store"], actor_id=actor):
        binding = resolved(setup, north["store"], north["case"], provider_ref="drts:race")
    def worker():
        with db.connect(app_database_url) as connection, full_v1.store_transaction(connection, tenant_id=north["store"], actor_id=actor):
            return create(connection, binding)["id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert len(set(pool.map(lambda _unused: worker(), range(2)))) == 1
    with db.connect(app_database_url) as check, full_v1.store_transaction(check, tenant_id=north["store"], actor_id=actor):
        assert count(check) == (1, 1, 1)
