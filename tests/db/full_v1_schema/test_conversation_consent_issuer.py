"""0018 核發邊界。使用合成據點、確認證據及受管內容，正式 PG16 角色與交易。"""
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest

from db import migrate
from db.repository import db, full_v1
from db.repository.conversation_content_repository import store_content
from db.seeds import full_v1 as seed
from services.authorization.repository import PostgresAuthorizationRepository
from services.authorization.service import AuthorizationService
from services.conversations.content_access import play_audio, read_text
from tests.db.full_v1_conversations.test_conversation_content_access import (
    AUDIO, END, PURPOSE, _authorize, _capture,
)
from tests.db.full_v1_schema.test_thread import ref, stores, uid
from tests.db.full_v1_voice.test_thread_binding import voice_upgrade_database

BODY = "合成逐字稿"
PAYLOADS = {"TEXT": BODY.encode(), "AUDIO": AUDIO}

# 直接以 app_role 嘗試新增同意。沿用已記錄的旅客資料，每次使用新主鍵和 nonce。
INSERT_PROBE = """
    INSERT INTO customer_consent
      (tenant_id,id,case_id,subject,target_type,target_id,target_revision,target_hash,
       purpose,confirmation_nonce_id,evidence_ref,issued_at,expires_at)
    SELECT %(store)s,%(id)s,%(case)s,subject,%(target_type)s,%(target_id)s,1,%(digest)s,
           %(purpose)s,%(nonce)s,evidence_ref,issued_at,expires_at
    FROM customer_consent WHERE tenant_id=%(source_tenant)s AND id=%(source_id)s
    RETURNING target_type"""


def _record_booking(conn, x):
    tenant = x["store"]
    evidence = dict(
        tenant_id=tenant, case_id=ref(x, x["case"]), subject=dict(actor_kind="CUSTOMER", actor_id=uid()),
        target_type="QUOTE", target_id=x["quote"], target_revision=1, target_hash="a" * 64,
        purpose="BOOKING_QUOTE_CONSENT", confirmation_nonce_id=uid(), evidence_ref=uid(),
        issued_at="2020-01-01T00:00:00Z", expires_at=END.isoformat(),
        method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT",
    )
    proofs = {(tenant, evidence["evidence_ref"]): evidence}
    authority = SimpleNamespace(confirmation=lambda t, key: proofs.get((t, key)))
    service = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority))
    args = dict(tenant_id=tenant, evidence_ref=evidence["evidence_ref"])
    quote = service.record_customer_consent(**args)
    assert quote["target_type"] == "QUOTE" and quote["target_id"] == x["quote"]
    assert service.record_customer_consent(**args)["id"] == quote["id"]
    return quote["id"]


def test_booking_consent_is_store_scoped(conn, stores):
    actor, north, south = stores
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        quote = _record_booking(conn, north)
        # 使用南店既有案件和報價，排除無效外鍵或內容類型限制導致的拒絕。
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute(INSERT_PROBE, dict(
                store=south["store"], case=south["case"], id=uid(), nonce=uid(),
                target_type="QUOTE", target_id=south["quote"], digest="a" * 64,
                purpose="BOOKING_QUOTE_CONSENT", source_tenant=north["store"], source_id=quote,
            ))
    with full_v1.store_transaction(conn, tenant_id=south["store"], actor_id=actor):
        assert conn.execute("SELECT id FROM customer_consent").fetchall() == []
        _record_booking(conn, south)


def _snapshot(admin):
    return (
        admin.execute("SELECT * FROM customer_consent ORDER BY tenant_id,id").fetchall(),
        admin.execute("SELECT * FROM conversation_content ORDER BY tenant_id,event_id,kind").fetchall(),
        admin.execute("""SELECT * FROM conversation_content_grant
                         ORDER BY tenant_id,event_id,kind,actor_id,consent_id""").fetchall(),
    )


def _check_writes(admin, app, actor, x, key, *, restricted):
    policy = admin.execute("""
        SELECT permissive,cmd,roles FROM pg_policies WHERE schemaname='public'
        AND tablename='customer_consent' AND policyname='conversation_consent_issuer'
        """).fetchone()
    assert policy == (("RESTRICTIVE", "INSERT", ["app_role"]) if restricted else None)
    issued = {}
    with full_v1.store_transaction(app, tenant_id=x["store"], actor_id=actor):
        assert app.execute("SELECT current_user").fetchone() == ("app_role",)
        quote = _record_booking(app, x)
        for kind, payload in PAYLOADS.items():
            args = dict(
                store=key.tenant_id, case=key.case_id, id=uid(), nonce=uid(),
                target_type="CONVERSATION_" + kind, target_id=key.event_id,
                digest=sha256(payload).hexdigest(), purpose=PURPOSE,
                source_tenant=x["store"], source_id=quote,
            )
            if restricted:
                with pytest.raises(psycopg.errors.InsufficientPrivilege), app.transaction():
                    app.execute(INSERT_PROBE, args)
            else:
                assert app.execute(INSERT_PROBE, args).fetchone() == (args["target_type"],)
                issued[kind] = args["id"]
    return issued


def test_0017_allows_both_content_consents_until_0018_and_on_downgrade(voice_upgrade_database):
    admin_url, app_url = voice_upgrade_database
    migrations = migrate.discover_migrations()
    namespace, actor = uuid4(), uid()
    north = seed.ids(namespace, "north")
    store = dict(tenant_id=north["store"], actor_id=actor)
    with psycopg.connect(admin_url, autocommit=True) as admin, db.connect(app_url) as app:
        assert admin.info.server_version // 10000 == 16
        assert migrate.upgrade(admin, migrations, "0017")[-1] == "0017"
        with admin.transaction():
            seed.baseline(admin, namespace)
            seed.enroll(admin, namespace, actor, app.info.user)
        with full_v1.store_transaction(app, **store):
            key, _ = _capture(app, north, actor, voice=True, body=BODY)
            assert store_content(app, key, content=BODY, retain_until=END)
            assert store_content(app, key, content=AUDIO, retain_until=END)

        legacy = _check_writes(admin, app, actor, north, key, restricted=False)
        before = _snapshot(admin)
        assert len(before[0]) == 3
        assert migrate.upgrade(admin, migrations, "0018") == ["0018"]
        assert _snapshot(admin) == before
        _check_writes(admin, app, actor, north, key, restricted=True)
        with full_v1.store_transaction(app, **store):
            assert read_text(app, key, purpose=PURPOSE) is None
            assert play_audio(app, key, purpose=PURPOSE) is None
            for kind, payload in PAYLOADS.items():
                # 即使持有 0017 留下的相符同意，也不能替自己新增 grant。
                with pytest.raises(psycopg.errors.InsufficientPrivilege), app.transaction():
                    app.execute("""
                        INSERT INTO conversation_content_grant
                          (tenant_id,event_id,kind,actor_id,consent_id,valid_from,valid_until)
                        VALUES (%s,%s,%s,%s,%s,now(),%s)
                        """, (key.tenant_id, key.event_id, kind, actor, legacy[kind], END))
                _authorize(admin, key, actor, kind, payload)
            assert read_text(app, key, purpose=PURPOSE) == BODY
            assert play_audio(app, key, purpose=PURPOSE) == AUDIO

        before = _snapshot(admin)
        assert migrate.downgrade(admin, migrations, "0017") == ["0018"]
        assert _snapshot(admin) == before
        _check_writes(admin, app, actor, north, key, restricted=False)
        before = _snapshot(admin)
        assert migrate.upgrade(admin, migrations, "0018") == ["0018"]
        assert _snapshot(admin) == before
        _check_writes(admin, app, actor, north, key, restricted=True)
        with full_v1.store_transaction(app, **store):
            assert read_text(app, key, purpose=PURPOSE) == BODY
            assert play_audio(app, key, purpose=PURPOSE) == AUDIO
        with full_v1.store_transaction(app, tenant_id=seed.ids(namespace, "south")["store"], actor_id=actor):
            assert read_text(app, key, purpose=PURPOSE) is None
            assert play_audio(app, key, purpose=PURPOSE) is None
