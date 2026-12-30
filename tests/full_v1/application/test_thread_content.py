"""真實 WSGI、投影與事件內容讀取，僅以合成登入、PG 讀取和時間代替外部資源。"""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
import json
from types import SimpleNamespace

import pytest
from psycopg.pq import TransactionStatus

from services.application import threads
from services.conversations.timeline_projection import ContentRetention
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_acceptance.test_transcript_audio_access import _synthetic_wav
from tests.full_v1.application.test_http_entrypoint import app, call
from tests.full_v1.workbench.test_timeline_projection import (
    NOW, TENANT, make_mixed_thread_11, uid, valid_recording,
)


def sample_audio():
    return _synthetic_wav(duration_ms=1000)


def read_content(target, thread, event, kind, *, method="GET", token="merchant"):
    captured = {}
    body = b"".join(target({
        "PATH_INFO": f"/v1/threads/{thread}/content/{event}/{kind}",
        "REQUEST_METHOD": method, "HTTP_AUTHORIZATION": "Bearer " + token, "CONTENT_LENGTH": "0",
    }, lambda status, headers: captured.update(status=int(status[:3]), headers=dict(headers))))
    assert "no-store" in captured["headers"]["Cache-Control"]
    assert captured["headers"]["X-Content-Type-Options"] == "nosniff"
    if method == "HEAD":
        assert not body
    else:
        assert int(captured["headers"]["Content-Length"]) == len(body)
    return captured["status"], body, captured["headers"]["Content-Type"]


@pytest.fixture
def desk(monkeypatch):
    history = dict(make_mixed_thread_11(), environment="PRODUCTION")
    caps = {"workbench:read", "threads:restricted", "threads:pii", "threads:transcript", "threads:audio"}
    user = replace(app()._sessions.resolve("Bearer merchant"), tenant_id=TENANT, capabilities=frozenset(caps))
    record = valid_recording(allowed_purposes=frozenset({"CASE_REVIEW"}))

    class Database:
        info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        transaction = nullcontext
        purpose = None
        recording = record
        retentions = ()
        operator = user
        grants = {(uid(41), "TEXT"): b"hello", (uid(42), "TEXT"): "逐字稿".encode(),
                  (uid(42), "AUDIO"): sample_audio()}
        reads = []

        def execute(self, sql, params=()):
            def result(row=None):
                return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [])

            if sql.startswith("SELECT set_config"):
                if "app.content_purpose" in sql:
                    self.purpose = params[0] if params else None
                return result()
            if "SELECT organization_id FROM tenant" in sql:
                return result((uid(8),) if params == (TENANT,) else None)
            if "CASE environment WHEN" in sql:
                return result((TENANT, "PRODUCTION"))
            if sql == "SELECT clock_timestamp()":
                return result((datetime.fromisoformat(NOW),))
            if "FROM voice_transfer" in sql:
                return result()
            if sql == "SHOW transaction_isolation":
                return result(("read committed",))
            if "FROM conversation_event e" in sql and "JOIN thread_case" in sql:
                fields = ("tenant_id", "thread_id", "case_id", "session_id", "event_id", "content_ref", "content_hash")
                assert all(params[k] for k in fields)
                return result(tuple(params[k] for k in fields))
            if "SELECT e.id::text" in sql and "JOIN conversation_content c" in sql:
                assert self.purpose == "CASE_REVIEW"
                kind = params["kind"]
                assert kind in ("TEXT", "AUDIO")
                rows = [(eid,) for eid in params["event_ids"] if (eid, kind) in self.grants]
                return SimpleNamespace(fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows)
            if "SELECT c.payload FROM conversation_event" in sql:
                assert self.purpose == "CASE_REVIEW"
                key = params["event_id"], params["kind"]
                self.reads.append(key)
                return result((self.grants[key],) if key in self.grants else None)
            raise AssertionError(sql)

    db = Database()
    monkeypatch.setattr(threads.ownership, "locked_lease", lambda *_a, **_kw: None)
    monkeypatch.setattr(threads.text, "load_text_thread_state", lambda *_a, **_kw: history)

    def connect():
        return nullcontext(db)

    def authorize(conn, context, thread, action):
        return conn is db and context is db.operator and thread == uid(4) and action in ("content", "timeline")

    runtime = threads.ThreadRuntime(connect, authorize, "PRODUCTION", provider_allowed=lambda *_: False,
                                    evidence=lambda *_: {"recording_access": [db.recording],
                                                         "content_retentions": db.retentions})
    target = threads.create_application(
        sessions=SimpleNamespace(resolve=lambda token: db.operator if token == "Bearer merchant" else None),
        threads=runtime, repository=PostgresWorkbenchRepository(connect, actor_id=user.actor["actor_id"]),
        connector=SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")))
    return target, db


def test_event_access_rechecks_media_and_purpose_each_time(desk):
    target, db = desk
    event = uid(42)
    status, timeline, _ = call(target, "GET", f"/v1/threads/{uid(4)}/timeline")
    assert status == 200 and "逐字稿" not in str(timeline) and not db.reads
    availability = {row["event_id"]: row["content_available"] for row in timeline["events"]}
    assert availability[uid(41)] is True and availability[uid(42)] is True
    assert availability[uid(43)] is False and availability[uid(45)] is False
    assert db.purpose is None
    for n, expected in [(41, "hello"), (42, "逐字稿")]:
        status, data, mime = read_content(target, uid(4), uid(n), "text")
        assert (status, mime) == (200, "application/json")
        assert json.loads(data) == {"event_id": uid(n), "text": expected}
    assert read_content(target, uid(4), event, "audio") == (200, sample_audio(), "audio/wav")
    assert read_content(target, uid(4), event, "audio", method="HEAD")[:2] == (200, b"")
    del db.grants[event, "AUDIO"]
    assert read_content(target, uid(4), event, "audio", method="HEAD")[0] == 403
    assert read_content(target, uid(4), event, "text")[0] == 200
    del db.grants[event, "TEXT"]
    assert read_content(target, uid(4), event, "text")[0] == 403
    assert db.purpose is None


@pytest.mark.parametrize("change", [
    {"consent_revoked": True}, {"allowed_purposes": frozenset({"MARKETING"})}, {"expires_at": NOW},
])
def test_denied_recording_never_fetches_audio_or_suppresses_permitted_text(desk, change):
    target, db = desk
    db.recording = replace(db.recording, **change)
    assert read_content(target, uid(4), uid(42), "audio")[0] == 403 and not db.reads
    assert read_content(target, uid(4), uid(42), "audio", method="HEAD")[0] == 403 and not db.reads
    assert read_content(target, uid(4), uid(42), "text")[0] == 200
    assert read_content(target, uid(4), uid(42), "text", method="HEAD")[0] == 200


def test_expired_transcript_keeps_only_the_independently_authorized_audio(desk):
    target, db = desk
    event = uid(42)
    db.retentions = [ContentRetention(tenant_id=TENANT, event_id=event, expires_at=NOW)]
    status, timeline, _ = call(target, "GET", f"/v1/threads/{uid(4)}/timeline")
    assert status == 200
    row = next(item for item in timeline["events"] if item["event_id"] == event)
    assert row["retention"] == "EXPIRED" and row["content_ref"] is None
    assert row["content_available"] is False and row["audio"]["playable"] is True
    args = target, uid(4), event
    for method in ("GET", "HEAD"):
        assert read_content(*args, "text", method=method)[0] == 403
    assert not db.reads
    assert read_content(*args, "audio") == (200, sample_audio(), "audio/wav")
    assert read_content(*args, "audio", method="HEAD")[:2] == (200, b"")
    assert db.reads == [(event, "AUDIO")] * 2
    del db.grants[event, "AUDIO"]
    for method in ("HEAD", "GET"):
        assert read_content(*args, "audio", method=method)[0] == 403
    db.grants[event, "AUDIO"] = sample_audio()
    db.recording = replace(db.recording, expires_at=NOW)
    db.reads.clear()
    for method in ("HEAD", "GET"):
        assert read_content(*args, "audio", method=method)[0] == 403
    assert not db.reads


@pytest.mark.parametrize("missing", ["threads:restricted", "threads:transcript", "threads:audio"])
def test_playback_requires_visible_event_and_audio_permission_even_when_text_expires(desk, missing):
    target, db = desk
    db.retentions = [ContentRetention(tenant_id=TENANT, event_id=uid(42), expires_at=NOW)]
    db.operator = replace(db.operator, capabilities=db.operator.capabilities - {missing})
    for method in ("GET", "HEAD"):
        assert read_content(target, uid(4), uid(42), "audio", method=method)[0] == 403
    assert not db.reads


def test_invalid_or_truncated_media_is_not_served_as_playable(desk):
    target, db = desk
    for payload in (b"not audio", sample_audio()[:-2]):
        db.grants[uid(42), "AUDIO"] = payload
        assert read_content(target, uid(4), uid(42), "audio")[0] == 422


def test_untrusted_or_invisible_content_rejected_before_access(desk):
    target, db = desk
    path = f"/v1/threads/{uid(4)}/content/{uid(42)}/text"
    for bad in ("?purpose=anything", "?content_ref=other", "?tenant_id=other"):
        assert call(target, "GET", path + bad)[0] == 400
    assert call(target, "GET", path, body={"purpose": "CASE_REVIEW"})[0] == 400
    assert call(target, "POST", path, body={})[0] == 404
    assert read_content(target, uid(4), "invalid", "text")[0] == 400
    assert read_content(target, uid(9), uid(42), "text")[0] == 403
    assert read_content(target, uid(4), uid(99), "text")[0] == 403
    assert read_content(target, uid(4), uid(41), "audio")[0] == 403
    assert read_content(target, uid(4), uid(42), "text", token="other")[0] == 401
    db.operator = replace(db.operator, capabilities=frozenset({"workbench:read"}))
    assert read_content(target, uid(4), uid(42), "text")[0] == 403
    db.operator = replace(db.operator, tenant_id=uid(123))
    assert read_content(target, uid(4), uid(41), "text")[0] == 403
    assert not db.reads


def test_stale_store_snapshot_rejected_before_content_access(desk):
    from services.application.store_selection import snapshot
    from services.organization.effective_scope import Principal, Scope

    target, db = desk
    db.operator = replace(db.operator, session_id=uid(77))
    principal = Principal(tenant_id=TENANT, org_id=uid(8), actor_id=db.operator.actor["actor_id"])
    scope_a = Scope(principal=principal, revision=1, location_ids=frozenset({TENANT}))
    current = [scope_a]
    target._choices = lambda _user: None
    target._store = SimpleNamespace(
        selected_store=lambda *_a, **_kw: current[0],
        environment="PRODUCTION",
        session=lambda _ctx: nullcontext(
            (SimpleNamespace(command=lambda _s: nullcontext(SimpleNamespace(conn=db, role="MANAGER"))), current[0])
        ),
    )

    def send(snap):
        captured = {}
        environ = {
            "PATH_INFO": f"/v1/threads/{uid(4)}/content/{uid(42)}/text",
            "REQUEST_METHOD": "GET",
            "HTTP_AUTHORIZATION": "Bearer merchant",
            "CONTENT_LENGTH": "0",
        }
        if snap is not None:
            environ["HTTP_X_STORE_SNAPSHOT"] = snap
        body = b"".join(target(environ, lambda status, headers: captured.update(status=int(status[:3]), headers=dict(headers))))
        return captured["status"], json.loads(body)

    status, payload = send(snapshot(scope_a))
    assert status == 200 and payload == {"event_id": uid(42), "text": "逐字稿"}
    db.reads.clear()
    current[0] = replace(scope_a, revision=2)
    status, payload = send(snapshot(scope_a))
    assert status == 403 and payload["code"] == "SCOPE_DENIED" and not db.reads
    status, payload = send(None)
    assert status == 403 and payload["code"] == "SCOPE_DENIED" and not db.reads


def test_ai_response_content_visibility_and_revocation_on_timeline_and_content(desk):
    target, db = desk
    ai_event = uid(43)
    body = "AI 報價說明：總價 1800 元。"

    def ai_available():
        status, timeline, _ = call(target, "GET", f"/v1/threads/{uid(4)}/timeline")
        assert status == 200 and db.purpose is None
        return next(row for row in timeline["events"] if row["event_id"] == ai_event)["content_available"]

    assert ai_available() is False
    assert read_content(target, uid(4), ai_event, "text")[0] == 403
    assert read_content(target, uid(4), ai_event, "text", method="HEAD")[0] == 403
    assert not db.reads

    db.grants[ai_event, "TEXT"] = body.encode()
    assert ai_available() is True
    assert not db.reads
    status, payload, mime = read_content(target, uid(4), ai_event, "text")
    assert (status, mime) == (200, "application/json")
    assert json.loads(payload) == {"event_id": ai_event, "text": body}
    assert read_content(target, uid(4), ai_event, "text", method="HEAD")[:2] == (200, b"")

    del db.grants[ai_event, "TEXT"]
    assert read_content(target, uid(4), ai_event, "text")[0] == 403
    assert read_content(target, uid(4), ai_event, "text", method="HEAD")[0] == 403
    assert ai_available() is False
    assert db.purpose is None


def test_timeline_audio_playable_tracks_audio_grant_and_preserves_expired_transcript(desk):
    target, db = desk
    event = uid(42)

    def transcript_row():
        status, timeline, _ = call(target, "GET", f"/v1/threads/{uid(4)}/timeline")
        assert status == 200 and db.purpose is None
        return next(row for row in timeline["events"] if row["event_id"] == event)

    # 有 AUDIO 授權：timeline 標記 playable=True 且不讀 payload，GET/HEAD 200。
    row = transcript_row()
    assert row["content_available"] is True and row["audio"]["playable"] is True
    assert row["audio"]["access_status"] == "PLAYABLE"
    assert not db.reads
    assert read_content(target, uid(4), event, "audio") == (200, sample_audio(), "audio/wav")
    assert read_content(target, uid(4), event, "audio", method="HEAD")[:2] == (200, b"")

    # 撤銷／未授 AUDIO 授權：timeline 改回 DENIED 與 playable=False，GET/HEAD 403，TEXT 仍可讀。
    del db.grants[event, "AUDIO"]
    db.reads.clear()
    row = transcript_row()
    assert row["audio"] == {"playable": False, "audio_ref": None, "access_status": "DENIED"}
    assert row["content_available"] is True
    assert not db.reads
    assert read_content(target, uid(4), event, "audio")[0] == 403
    assert read_content(target, uid(4), event, "audio", method="HEAD")[0] == 403
    assert not db.reads
    assert json.loads(read_content(target, uid(4), event, "text")[1])["text"] == "逐字稿"

    # 逐字稿到期但仍有獨立 AUDIO 授權：保留錄音 playable=True 與 200，撤權後轉為 DENIED/403。
    db.grants[event, "AUDIO"] = sample_audio()
    db.retentions = [ContentRetention(tenant_id=TENANT, event_id=event, expires_at=NOW)]
    db.reads.clear()
    row = transcript_row()
    assert row["content_available"] is False and row["audio"]["playable"] is True
    assert not db.reads
    assert read_content(target, uid(4), event, "audio") == (200, sample_audio(), "audio/wav")
    assert read_content(target, uid(4), event, "audio", method="HEAD")[:2] == (200, b"")
    del db.grants[event, "AUDIO"]
    db.reads.clear()
    row = transcript_row()
    assert row["content_available"] is False
    assert row["audio"] == {"playable": False, "audio_ref": None, "access_status": "DENIED"}
    assert not db.reads
    assert read_content(target, uid(4), event, "audio")[0] == 403
    assert read_content(target, uid(4), event, "audio", method="HEAD")[0] == 403
    assert not db.reads
