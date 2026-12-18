"""以正式 VoiceService 及 PostgreSQL 驗證案件 UUID 重播。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg
import pytest

from db.repository import db, voice_repository
from db.repository.errors import IdempotencyConflict
from services.voice.service import VoiceService


@pytest.fixture
def event(tenant_a, case_factory):
    return dict(tenant_id=tenant_a, case_id=case_factory(tenant_a), producer_ref="line",
                source_event_id=str(uuid4()), media_kind="AUDIO_MESSAGE",
                asset_ref="quarantine://audio/1")


def receipt(conn, event):
    (row,) = conn.execute(
        """SELECT id, case_id, asset_ref, media_kind, payload_hash, status, created_at
           FROM asynchronous_media_intake WHERE producer_ref=%s AND source_event_id=%s""",
        (event["producer_ref"], event["source_event_id"]),
    ).fetchall()
    return row


@pytest.mark.parametrize("variant", [str.upper, lambda value: UUID(value).hex], ids=["upper", "compact"])
def test_replay(conn, tenant_a, event, variant):
    voice = VoiceService()
    with db.tenant_transaction(conn, tenant_a):
        assert voice.receive_asynchronous_media(conn, **event) is True
        before = receipt(conn, event)
        replay = dict(event, case_id=variant(event["case_id"]))
        assert voice.receive_asynchronous_media(conn, **replay) is False
        assert receipt(conn, event) == before


def digest(event):
    payload = {key: event[key] for key in ("asset_ref", "case_id", "media_kind")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_historical_receipt_and_conflicts(conn, tenant_a, case_factory, event):
    voice = VoiceService()
    other_case = case_factory(tenant_a)
    legacy = dict(event, case_id=UUID(event["case_id"]).hex.upper())
    with db.tenant_transaction(conn, tenant_a):
        # 僅建立舊版資料，重播及衝突均走正式服務。
        conn.execute(
            """INSERT INTO asynchronous_media_intake
               (tenant_id,id,case_id,producer_ref,source_event_id,media_kind,asset_ref,payload_hash,status)
               VALUES (%(tenant_id)s,%(id)s,%(case_id)s,%(producer_ref)s,%(source_event_id)s,
                       %(media_kind)s,%(asset_ref)s,%(hash)s,'READY')""",
            dict(legacy, id=uuid4(), hash=digest(legacy)),
        )
        before = receipt(conn, event)
        assert before[4] == digest(legacy) != digest(event)
        assert voice.receive_asynchronous_media(conn, **event) is False
        for change in (dict(case_id=other_case), dict(asset_ref="quarantine://audio/2"), dict(media_kind="VIDEO")):
            with pytest.raises(IdempotencyConflict):
                voice.receive_asynchronous_media(conn, **dict(event, **change))
        assert receipt(conn, event) == before


def test_tenant_scope(conn, tenant_a, tenant_b, case_factory, event):
    voice = VoiceService()
    other = dict(event, tenant_id=tenant_b, case_id=case_factory(tenant_b))
    with db.tenant_transaction(conn, tenant_a):
        assert voice.receive_asynchronous_media(conn, **event) is True
        first = receipt(conn, event)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.tenant_transaction(conn, tenant_b):
        voice.receive_asynchronous_media(conn, **dict(event, tenant_id=tenant_b))
    with db.tenant_transaction(conn, tenant_b):
        assert voice.receive_asynchronous_media(conn, **other) is True
        assert receipt(conn, other)[1] == UUID(other["case_id"])
    with db.tenant_transaction(conn, tenant_a):
        assert voice.receive_asynchronous_media(conn, **event) is False
        assert receipt(conn, event) == first


def test_competing_receipts(conn, tenant_a, app_database_url, event):
    voice = VoiceService()

    def replay(other):
        with db.tenant_transaction(other, tenant_a):
            return voice.receive_asynchronous_media(conn=other, **event)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            compact = dict(event, case_id=UUID(event["case_id"]).hex.upper())
            assert voice.receive_asynchronous_media(conn, **compact) is True
            pending = pool.submit(replay, other)
            deadline = monotonic() + 5
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (other.info.backend_pid,),
            ).fetchone()[0]:
                assert monotonic() < deadline, "第二條連線未等待首筆收件提交"
                sleep(0.01)
        assert pending.result(timeout=10) is False
    with db.tenant_transaction(conn, tenant_a):
        row = receipt(conn, event)
        assert row[1:6] == (UUID(event["case_id"]), event["asset_ref"], event["media_kind"],
                            digest(event), "RECEIVED")


def test_scan_with_recording_disabled(conn, tenant_a, event):
    voice = VoiceService()
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(
            conn, tenant_id=tenant_a, case_id=event["case_id"], transport="WEBRTC",
            provider_session_ref=str(uuid4()), recording_policy={"recording": False},
            recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        voice.start_session(conn, **scope)
        assert voice.receive_asynchronous_media(conn, **event) is True
        intake_id = receipt(conn, event)[0]
        for status in ("SCANNING", "READY"):
            voice.set_media_status(conn, tenant_id=tenant_a, intake_id=intake_id, status=status)
        assert voice.receive_asynchronous_media(conn, **dict(event, case_id=UUID(event["case_id"]).hex)) is False
        assert receipt(conn, event)[5] == "READY"
        assert voice_repository.get_session(conn, **scope)["recording_status"] == "NOT_REQUESTED"
