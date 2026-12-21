"""Voice gateway 的 canonical Thread/Case 原子綁定（正式 PostgreSQL）。"""
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from db import migrate
from db.repository import case_repository, conversation_repository, db, full_v1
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


def wait_for_advisory_lock(conn, waiting_pid, blocking_pid, future, *, timeout=5):
    deadline = monotonic() + timeout
    while monotonic() < deadline and not future.done():
        waiting = conn.execute(
            """SELECT locktype FROM pg_locks
                WHERE pid=%s AND locktype='advisory' AND NOT granted
                  AND %s = ANY(pg_blocking_pids(pid))""",
            (waiting_pid, blocking_pid),
        ).fetchone()
        if waiting:
            return waiting
        sleep(0.01)
    return None


def legacy_create_without_provider_serialization(conn, binding, transport):
    """建立 F4 修復前可存在的歧義資料，不複製 migration SQL。"""
    voice = VoiceService()
    session = voice.create_session(
        conn, tenant_id=binding.tenant_id, case_id=binding.case_id, transport=transport,
        provider_session_ref=binding.provider_ref, recording_policy={}, recording_notice_given=False,
    )
    conversation_repository.register_session(
        conn, thread_id=binding.thread_id, conversation_id=binding.conversation_id,
        session_id=session["id"], account_id=binding.account_id, channel="VOICE",
        external_ref=binding.external_ref, provider_ref=binding.provider_ref,
        case_ids=[binding.case_id], session_case=binding.case_id, status=session["status"],
    )
    return session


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
        for transport in ("SIP_TEST", "SIP_TRUNK", "PBX_ARI_EXTERNAL_MEDIA"):
            with pytest.raises(ValueError, match="transport does not match"):
                create_with_transport(conn, binding, transport)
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


def test_cross_account_provider_ref_race_commits_one_binding_and_replays_winner(
        conn, admin_database_url, app_database_url, stores,
):
    """F4：不同 Thread 不能繞過同一 provider ref 的 transaction lock。"""
    actor_a, north, _ = stores
    actor_b = uid()
    with psycopg.connect(admin_database_url) as admin:
        admin.execute(
            "INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,%s)",
            (north["store"], actor_b, "eng02_test_app_user"),
        )
    with db.connect(app_database_url) as setup:
        with full_v1.store_transaction(setup, tenant_id=north["store"], actor_id=actor_a):
            loser_case = uid()
            case_repository.create_case(
                setup, tenant_id=north["store"], case_id=loser_case, case_type="BOOKING",
                demand_revision=1,
                current_owner={"actor_kind": "AI_AGENT", "actor_id": actor_a}, next_step={},
            )
            winner = resolved(setup, north["store"], north["case"], provider_ref="drts:cross-account-race")
        with full_v1.store_transaction(setup, tenant_id=north["store"], actor_id=actor_b):
            loser = resolved(setup, north["store"], loser_case, provider_ref=winner.provider_ref)

    winner_created = Event()
    allow_winner_commit = Event()
    winner_backend_pids = Queue(maxsize=1)

    def create_winner():
        with db.connect(app_database_url) as connection:
            with full_v1.store_transaction(connection, tenant_id=north["store"], actor_id=actor_a):
                session = create(connection, winner)
                winner_backend_pids.put(connection.info.backend_pid)
                winner_created.set()
                if not allow_winner_commit.wait(timeout=10):
                    raise TimeoutError("test did not release winner transaction")
                return session

    def create_loser(connection):
        with full_v1.store_transaction(connection, tenant_id=north["store"], actor_id=actor_b):
            connection.execute("SET LOCAL statement_timeout = '10s'")
            return create_with_transport(connection, loser, "SIP_TEST")

    with db.connect(app_database_url) as loser_connection, ThreadPoolExecutor(max_workers=2) as pool:
        winner_future = pool.submit(create_winner)
        assert winner_created.wait(timeout=10), "winner did not create its binding"
        winner_backend_pid = winner_backend_pids.get(timeout=1)
        loser_future = pool.submit(create_loser, loser_connection)
        waiting = wait_for_advisory_lock(
            conn, loser_connection.info.backend_pid, winner_backend_pid, loser_future,
        )
        allow_winner_commit.set()
        winner_session = winner_future.result(timeout=12)
        with pytest.raises(ValueError, match="does not match existing"):
            loser_future.result(timeout=12)
        assert waiting == ("advisory",), "loser did not wait for the tenant/provider lock"

    with db.connect(app_database_url) as check:
        with full_v1.store_transaction(check, tenant_id=north["store"], actor_id=actor_a):
            assert count(check) == (1, 1, 1)
            assert check.execute(
                "SELECT count(*) FROM channel_session WHERE tenant_id=%s AND thread_id=%s",
                (north["store"], loser.thread_id),
            ).fetchone() == (0,)
            assert create(check, winner)["id"] == winner_session["id"]
    conn.commit()


def test_ambiguous_existing_provider_ref_is_rejected_without_new_rows(conn, stores):
    """F4：歷史歧義不能由 fetchone() 任選一筆當成可安全重播。"""
    actor, north, _ = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        other_case = uid()
        case_repository.create_case(
            conn, tenant_id=north["store"], case_id=other_case, case_type="BOOKING",
            demand_revision=1,
            current_owner={"actor_kind": "AI_AGENT", "actor_id": actor}, next_step={},
        )
        first = resolved(conn, north["store"], north["case"], provider_ref="drts:ambiguous")
        second = resolved(conn, north["store"], other_case, provider_ref=first.provider_ref)
        legacy_create_without_provider_serialization(conn, first, "WEBRTC")
        legacy_create_without_provider_serialization(conn, second, "SIP_TEST")
        with pytest.raises(ValueError, match="ambiguous"):
            create(conn, first)
        assert count(conn) == (2, 2, 2)


@pytest.mark.parametrize("transport", ("SIP_TRUNK", "PBX_ARI_EXTERNAL_MEDIA"))
def test_native_phone_persists_and_replays_without_transport_substitution(conn, stores, transport):
    actor, north, _ = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        binding = resolved(conn, north["store"], north["case"], provider_ref="drts:" + uid())
        before = case_and_order_count(conn)
        try:
            first = create_with_transport(conn, binding, transport)
        except psycopg.errors.CheckViolation:
            # 0015 仍受 0006 限制。確認 savepoint 回滾後保留原始錯誤。
            assert count(conn) == (0, 0, 0)
            assert case_and_order_count(conn) == before
            raise

    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        replay = create_with_transport(conn, binding, transport)
        assert replay["id"] == first["id"]
        assert replay["transport"] == first["transport"] == transport
        for other in {"WEBRTC", "SIP_TEST", "SIP_TRUNK", "PBX_ARI_EXTERNAL_MEDIA"} - {transport}:
            with pytest.raises(ValueError, match="transport does not match"):
                create_with_transport(conn, binding, other)
        assert count(conn) == (1, 1, 1)
        assert case_and_order_count(conn) == before


@pytest.fixture
def voice_upgrade_database(admin_database_url, app_database_url):
    # 正式 migration 自行 COMMIT，只在獨立空庫驗證降版。
    name = "voice_upgrade_" + uuid4().hex
    identifier = sql.Identifier(name)
    with psycopg.connect(admin_database_url, autocommit=True) as root:
        root.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(identifier))
        try:
            yield (make_conninfo(admin_database_url, dbname=name),
                   make_conninfo(app_database_url, dbname=name))
        finally:
            root.execute(sql.SQL("DROP DATABASE {}").format(identifier))


def binding_snapshot(admin):
    return {
        table: admin.execute(sql.SQL("SELECT * FROM {} ORDER BY tenant_id, id").format(
            sql.Identifier(table))).fetchall()
        for table in ("voice_session", "channel_session", "conversation_thread")
    }


@pytest.mark.parametrize("transport", ("SIP_TRUNK", "PBX_ARI_EXTERNAL_MEDIA"))
def test_populated_voice_upgrade_and_refused_downgrade(voice_upgrade_database, transport):
    admin_url, app_url = voice_upgrade_database
    migrations = migrate.discover_migrations()
    namespace, actor = uuid4(), uid()
    north = seed.ids(namespace, "north")
    with psycopg.connect(admin_url, autocommit=True) as admin:
        migrate.upgrade(admin, migrations, "0015")
        with admin.transaction():
            seed.baseline(admin, namespace)
            seed.enroll(admin, namespace, actor, "eng02_test_app_user")

        def add_session(kind):
            with db.connect(app_url) as app, full_v1.store_transaction(
                app, tenant_id=north["store"], actor_id=actor,
            ):
                binding = resolved(app, north["store"], north["case"], provider_ref="drts:" + uid())
                return binding, create_with_transport(app, binding, kind)["id"]

        add_session("WEBRTC")
        add_session("SIP_TEST")
        legacy = binding_snapshot(admin)
        assert all(len(rows) == 2 for rows in legacy.values())
        legacy_versions = migrate.applied_versions(admin)
        # upgrade 的目標是上限，缺少 0016 時也會正常返回。
        assert migrate.upgrade(admin, migrations, "0016") == ["0016"]
        assert binding_snapshot(admin) == legacy
        # 只含舊通話時必須可逆，不能用無條件拒絕降版來保護原生資料。
        assert migrate.downgrade(admin, migrations, "0015") == ["0016"]
        assert migrate.applied_versions(admin) == legacy_versions
        assert binding_snapshot(admin) == legacy
        with pytest.raises(psycopg.errors.CheckViolation) as refused:
            add_session(transport)
        assert refused.value.diag.constraint_name == "voice_session_transport_check"
        assert binding_snapshot(admin) == legacy
        assert migrate.upgrade(admin, migrations, "0016") == ["0016"]
        assert binding_snapshot(admin) == legacy
        binding, session_id = add_session(transport)
        before = binding_snapshot(admin)
        versions = migrate.applied_versions(admin)
        assert "0016" in versions
        with pytest.raises(psycopg.errors.CheckViolation) as blocked:
            migrate.downgrade(admin, migrations, "0015")
        assert blocked.value.diag.constraint_name == "voice_session_transport_check"
        admin.execute("ROLLBACK")
        assert migrate.applied_versions(admin) == versions
        assert binding_snapshot(admin) == before
        with db.connect(app_url) as app, full_v1.store_transaction(
            app, tenant_id=north["store"], actor_id=actor,
        ):
            assert create_with_transport(app, binding, transport)["id"] == session_id
            assert count(app) == (3, 3, 3)
