"""FV1-RECOVERY-CANARY-DEV-18：隔離備份還原後的回覆租約。成果接回 FV1-RECOVERY-CANARY。

租約歷史、認領、交還與回覆入列一律走 services.conversations.ownership、
services.conversations.durable 及 services.execution.engine 的正式入口。
僅合成渠道認領證據、身分證明與外部來源讀取，沒有真實渠道 I/O。
"""
import json
import logging
import subprocess
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from db import migrate
from db.repository import db, full_v1, work_repository
from db.repository.full_v1.thread_scope import append_lease
from db.seeds import full_v1 as seed
from scripts.full_v1_recovery import (
    SOURCE_MARKER, TARGET_MARKER, _check_empty_and_marker, _sanitize_stderr,
    find_pg_tool, pg_subprocess_env,
)
from services.conversations.durable import (
    IdentityIds, PersistentIdentityResolver, queue_customer_reply, read_handoff_state,
)
from services.conversations.handoff import AiOutput
from services.conversations.identity_resolution import Subject
from services.conversations.ownership import (
    apply_thread_event, commit_ai_reply, database_now, locked_lease,
)
from services.execution import engine
from tests.db.full_v1_authorization.test_identity_link_reader import _binding, _grant
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_recovery.test_restore_rehearsal import mark_recovery_pair, recovery_sandbox
from tests.db.full_v1_schema.test_thread import ref, uid

FENCE_LOGGER = "services.ops.reply_fence_metrics"
REPLY_REQUESTED = "Conversation.CustomerReplyRequested"
HUMAN_HISTORY = [(1, "AI_ACTIVE"), (2, "HUMAN_REQUESTED"), (3, "HUMAN_QUEUED"), (4, "HUMAN_ACTIVE")]
RETURNED_HISTORY = HUMAN_HISTORY + [(5, "AI_RESUME_PENDING"), (6, "AI_ACTIVE")]
CLAIM_EVENTS = [("REQUEST", "2"), ("QUEUE", "3"), ("NO_ANSWER", "3"), ("CLAIM", "4")]
RETURNED_EVENTS = CLAIM_EVENTS + [("RETURN", "5"), ("RESUME", "6")]


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    """禁止上層 fixture 遷移維護庫，只在確認標記的來源庫遷移。"""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _store(conn, side):
    return full_v1.store_transaction(conn, tenant_id=side.tenant, actor_id=side.actor)


def _claimed_thread(conn, x, actor, *, opening=start, steps=4):
    """REQUEST、QUEUE、NO_ANSWER、CLAIM。Thread 已由真人認領，Case 仍由 AI 回覆。

    opening 建立首筆租約，steps 只送出前幾個事件，其餘留在 side.events 供呼叫端使用。
    """
    side = SimpleNamespace(tenant=x["store"], actor=actor, case=x["case"], work=x["work"])
    with _store(conn, side):
        lease, request = opening(conn, x)
        side.thread, side.ai = lease["thread"], lease["owner"]
        session, conversation = conn.execute(
            "SELECT id::text, conversation_id::text FROM channel_session WHERE tenant_id=%s AND thread_id=%s",
            (side.tenant, side.thread["id"])).fetchone()
        link = _grant(conn, x, session=session, conversation=conversation)
        identity = link["identity"]
        side.binding = dict(_binding(link, session=session, thread=side.thread["id"]), owner=side.ai)
        side.ids = IdentityIds(identity["link"]["id"], conversation, identity["channel_identity"]["id"],
                               identity["subject"]["id"], uid(), identity["proof"]["id"])
        claim = replace(request, kind="CLAIM", expected_epoch=3, event_id=uid(), actor=ref(x, actor),
                        source="INBOX", accepted_evidence=ref(x, uid()), connected_evidence=ref(x, uid()))
        side.proof = dict(thread=claim.thread, attempt=claim.attempt, actor=claim.actor, expected_epoch=3,
                          accepted=claim.accepted_evidence, connected=claim.connected_evidence, outcome="CLAIMED")
        side.events = [request, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()),
                       replace(request, kind="NO_ANSWER", expected_epoch=3, event_id=uid()), claim]
        for event in side.events[:steps]:
            apply_thread_event(conn, event, read_evidence=lambda *_: side.proof)
    return side


def _hand_back(conn, dsn, side):
    """正式接手 Work 後 RETURN，再由交還流程重讀來源並 RESUME。"""
    claim = side.events[3]
    with _store(conn, side):
        engine.take_over_work(conn, tenant_id=side.tenant, case_id=side.case, work_id=side.work,
                              new_owner=dict(actor_kind="EMPLOYEE", actor_id=side.actor),
                              reason="inbox", now=_now(), at_takeover_snapshot={"price": 100})
        returned = replace(claim, kind="RETURN", expected_epoch=4, event_id=uid(), source=None,
                           accepted_evidence=None, connected_evidence=None)
        assert apply_thread_event(conn, returned)["state"] == "AI_RESUME_PENDING"
    side.events.append(returned)
    result = engine.return_work_to_ai(
        lambda: db.connect(dsn), tenant_id=side.tenant, actor_id=side.actor, case_id=side.case,
        work_id=side.work, ai_owner=dict(actor_kind="AI_AGENT", actor_id=side.ai["id"]),
        source_reader=lambda: {"price": 120}, ai_proposal={"price": 110}, now=_now())
    assert (result["owner_epoch"], result["owner_revision"]) == (6, 2)


def _snapshot(conn):
    """目前租戶的全部欄位。不加租戶條件，讓 RLS 決定可見列。"""
    return {
        "reply_lease": [row[0] for row in conn.execute(
            "SELECT to_jsonb(t) FROM reply_lease t ORDER BY thread_id, owner_epoch")],
        "outbox_event": [row[0] for row in conn.execute(
            "SELECT to_jsonb(t) FROM outbox_event t ORDER BY aggregate_type, aggregate_id, sequence")],
    }


def _read(dsn, side):
    """每次以新連線讀取已提交的內容與現任租約。"""
    with db.connect(dsn) as conn, _store(conn, side):
        return _snapshot(conn), locked_lease(conn, side.thread["id"])


def _differences(expected, actual):
    return [table for table in expected if expected[table] != actual[table]]


def _lease_history(snapshot):
    return [(row["owner_epoch"], row["state"]) for row in snapshot["reply_lease"]]


def _lease_events(snapshot):
    return [row["payload"] for row in snapshot["outbox_event"] if row["event_type"] == "Thread.LeaseEvent"]


def _replies(snapshot):
    return [(row["id"], row["payload"]["owner_epoch"]) for row in snapshot["outbox_event"]
            if row["event_type"] == REPLY_REQUESTED]


def _dump_and_restore(cfg):
    timings = {}
    with tempfile.TemporaryDirectory(prefix="fv1-owner-lease-") as directory:
        dump = Path(directory) / "lease.dump"
        for tool, config, args in (
            ("pg_dump", cfg["source_admin"], ["--format=custom", f"--file={dump}"]),
            ("pg_restore", cfg["target_admin"], ["--exit-on-error", "--single-transaction", str(dump)]),
        ):
            if tool == "pg_restore":
                assert dump.stat().st_size > 0
                with psycopg.connect(**config, autocommit=True) as admin:
                    _check_empty_and_marker(admin, config["dbname"], TARGET_MARKER, "目標未標記", "目標非空")
            command = [find_pg_tool(tool), "--no-owner", "--host=127.0.0.1", "--username=postgres",
                       f"--port={config['port']}", f"--dbname={config['dbname']}", *args]
            started = time.perf_counter()
            result = subprocess.run(command, env=pg_subprocess_env(config["password"]),
                                    text=True, capture_output=True, timeout=120)
            timings[tool] = round((time.perf_counter() - started) * 1000, 3)
            assert result.returncode == 0, _sanitize_stderr(result.stderr, (config["password"],))
    return timings


def _prepare_source(sandbox):
    """標記雙庫，遷移並植入來源庫的兩個據點。Thread 與租約由呼叫端建立。"""
    _, cfg, maintenance = sandbox
    mark_recovery_pair(maintenance, cfg)
    source = cfg["source_admin"]
    source_dsn, target_dsn = make_conninfo(**cfg["source_app"]), make_conninfo(**cfg["target_app"])
    namespace, actor, outsider = uuid4(), uid(), uid()
    north, south = seed.ids(namespace, "north"), seed.ids(namespace, "south")
    with psycopg.connect(**source, autocommit=True) as admin:
        _check_empty_and_marker(admin, source["dbname"], SOURCE_MARKER, "來源未標記", "來源非空")
        migrate.upgrade(admin, migrate.discover_migrations(), None)
        with admin.transaction():
            seed.baseline(admin, namespace)
            # 同一人員有兩據點權限，用來證明隔離不只靠成員資格。outsider 只屬於租戶 B。
            seed.enroll(admin, namespace, actor, cfg["source_app"]["user"])
            admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,%s)",
                          (south["store"], outsider, cfg["source_app"]["user"]))
    return SimpleNamespace(cfg=cfg, source_dsn=source_dsn, target_dsn=target_dsn,
                           north=north, south=south, actor=actor, outsider=outsider)


@pytest.fixture()
def restored(recovery_sandbox):
    """租戶 A 停在 HUMAN_ACTIVE，租戶 B 已交還為 AI_ACTIVE。來源連線全部關閉後才備份。"""
    pair = _prepare_source(recovery_sandbox)
    source_dsn, actor = pair.source_dsn, pair.actor
    with db.connect(source_dsn) as conn:
        a, b = _claimed_thread(conn, pair.north, actor), _claimed_thread(conn, pair.south, actor)
        _hand_back(conn, source_dsn, b)
    before = {side.tenant: _read(source_dsn, side) for side in (a, b)}
    timings = _dump_and_restore(pair.cfg)
    yield SimpleNamespace(a=a, b=b, outsider=pair.outsider, before=before, timings=timings,
                          source_dsn=source_dsn, target_dsn=pair.target_dsn)
    # 目標庫的後續操作不得回寫來源庫。
    assert {side.tenant: _read(source_dsn, side) for side in (a, b)} == before


def _report(capsys, restored, *, task="FV1-RECOVERY-CANARY-DEV-18", **facts):
    with db.connect(restored.target_dsn) as conn:
        version = conn.execute("SHOW server_version").fetchone()[0]
    with capsys.disabled():
        print(json.dumps({"task": task, "server_version": version,
                          "elapsed_ms": restored.timings, **facts,
                          "skipped": ["real provider channel", "production database"]}), flush=True)


def test_restored_lease_history_owner_and_tenant_isolation(restored, capsys):
    a, b = restored.a, restored.b
    expected = {a.tenant: (HUMAN_HISTORY, CLAIM_EVENTS), b.tenant: (RETURNED_HISTORY, RETURNED_EVENTS)}
    for side in (a, b):
        snapshot, lease = restored.before[side.tenant]
        history, events = expected[side.tenant]
        # 先確認備份當下確有完整歷史，再逐欄比對，避免兩邊皆空仍算一致。
        assert _lease_history(snapshot) == history
        assert [(e["kind"], str(e["owner_epoch"])) for e in _lease_events(snapshot)] == events
        assert [e["event_id"] for e in _lease_events(snapshot)][:len(side.events)] == [
            event.event_id for event in side.events]

        actual, current = _read(restored.target_dsn, side)
        assert _differences(snapshot, actual) == []
        assert current == lease
        assert (current["owner_epoch"], current["state"]) == history[-1]
        assert current["owner"]["id"] == (side.actor if side is a else side.ai["id"])

        with db.connect(restored.target_dsn) as conn, _store(conn, side):
            assert work_repository.lock_case_leases(conn, side.tenant, side.case) == [lease]
            remaining = datetime.fromisoformat(current["expires_at"]) - datetime.fromisoformat(database_now(conn))
            assert remaining > timedelta(days=1)
            # 同一 epoch 不能再寫入第二個 owner。
            with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
                conn.execute(
                    """INSERT INTO reply_lease SELECT tenant_id,thread_id,owner_epoch,%s,state,expires_at,
                       handoff_attempt,accepted_evidence,connected_evidence FROM reply_lease
                       WHERE thread_id=%s AND owner_epoch=%s""",
                    (uid(), side.thread["id"], current["owner_epoch"]))

    # 反例。暫存 view 遮住每條 Thread 的最新 epoch，同一比對函式必須指出缺漏。
    snapshot, lease = restored.before[a.tenant]
    with db.connect(restored.target_dsn) as conn, _store(conn, a):
        with conn.transaction(force_rollback=True):
            conn.execute("""CREATE TEMP VIEW reply_lease AS SELECT r.* FROM public.reply_lease r
                            WHERE EXISTS (SELECT FROM public.reply_lease n WHERE n.tenant_id=r.tenant_id
                                          AND n.thread_id=r.thread_id AND n.owner_epoch>r.owner_epoch)""")
            truncated = _snapshot(conn)
            assert _differences(snapshot, truncated) == ["reply_lease"]
            assert _lease_history(truncated) == HUMAN_HISTORY[:-1]
            assert locked_lease(conn, a.thread["id"]) != lease
        assert _differences(snapshot, _snapshot(conn)) == []

    for mine, other in ((a, b), (b, a)):
        foreign = restored.before[other.tenant][1]
        epoch = foreign["owner_epoch"]
        close = replace(other.events[0], kind="CLOSE", attempt=foreign["handoff_attempt"],
                        expected_epoch=epoch, event_id=uid())
        # 同一事件在所屬租戶可成立，跨租戶遭拒便不是事件本身無效。
        with db.connect(restored.target_dsn) as conn, _store(conn, other):
            with conn.transaction(force_rollback=True):
                assert apply_thread_event(conn, close)["state"] == "CLOSED"
        with db.connect(restored.target_dsn) as conn, _store(conn, mine):
            assert conn.execute("SELECT DISTINCT tenant_id::text FROM reply_lease").fetchall() == [(mine.tenant,)]
            assert conn.execute("SELECT count(*) FROM reply_lease WHERE tenant_id=%s OR thread_id=%s",
                                (other.tenant, other.thread["id"])).fetchone() == (0,)
            with pytest.raises(ValueError, match="missing lease"):
                locked_lease(conn, other.thread["id"])
            with pytest.raises(ValueError, match="missing lease"):
                apply_thread_event(conn, close)
            with pytest.raises(ValueError, match="tenant_id"):
                append_lease(conn, dict(foreign, owner_epoch=epoch + 1), expected_epoch=0)
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"), conn.transaction():
                conn.execute("INSERT INTO reply_lease VALUES (%s,%s,%s,%s,'CLOSED',%s,NULL,NULL,NULL)",
                             (other.tenant, other.thread["id"], epoch + 1, mine.actor, foreign["expires_at"]))
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="permission denied"), conn.transaction():
                conn.execute("UPDATE reply_lease SET owner_id=%s WHERE tenant_id=%s", (mine.actor, other.tenant))
    with db.connect(restored.target_dsn) as conn:
        with pytest.raises(PermissionError, match="store access denied"):
            with full_v1.store_transaction(conn, tenant_id=a.tenant, actor_id=restored.outsider):
                locked_lease(conn, a.thread["id"])

    for side in (a, b):
        assert _read(restored.target_dsn, side) == restored.before[side.tenant]
    _report(capsys, restored, case="history_owner_isolation",
            lease_rows={"a": len(HUMAN_HISTORY), "b": len(RETURNED_HISTORY)},
            lease_events={"a": len(CLAIM_EVENTS), "b": len(RETURNED_EVENTS)})


def _queue(conn, side, output, epoch, event_id):
    subject = Subject(side.tenant, "trusted-web", side.ids.subject_id)
    return queue_customer_reply(
        conn, subject=subject, output=output, event_id=event_id, occurred_at=_now(),
        resolver=PersistentIdentityResolver(conn, lambda value: side.ids if value == subject else None),
        reply_kwargs=dict(locale="zh-TW", purpose="COMPLAINT", scale_for=lambda *_: 0),
        reply_binding=dict(side.binding, owner_epoch=epoch))


def _assert_replays_rejected(dsn, side):
    """拒絕後照常提交交易，任何漏寫都會留在庫內，不靠回滾掩蓋。"""
    before = _read(dsn, side)
    current = before[1]["owner_epoch"]
    with db.connect(dsn) as conn, _store(conn, side):
        for event in side.events:
            assert event.expected_epoch < current
            with pytest.raises(ValueError, match="stale thread or epoch"):
                apply_thread_event(conn, event, read_evidence=lambda *_: side.proof)
            with pytest.raises(ValueError, match="replayed event"):
                apply_thread_event(conn, replace(event, expected_epoch=current),
                                   read_evidence=lambda *_: dict(side.proof, expected_epoch=current))
    assert _read(dsn, side) == before
    return 2 * len(side.events)


def test_restored_epoch_fences_replies_replays_and_resume(restored, caplog, capsys):
    caplog.set_level(logging.INFO, logger=FENCE_LOGGER)
    a, b, dsn = restored.a, restored.b, restored.target_dsn
    snapshot, lease = restored.before[a.tenant]
    draft = AiOutput(a.tenant, a.case, "REPLY", uid(), 0)

    def outcomes():
        return [record.msg for record in caplog.records if record.name == FENCE_LOGGER]

    def rejection(outcome):
        return dict(event="ai_reply_fence", tenant_id=a.tenant, outcome=outcome)

    # Thread 由真人接手而 Case 仍可回覆。舊 AI epoch 必須由租約攔下，不是由 Case 狀態攔下。
    assert lease["state"] == "HUMAN_ACTIVE" and _replies(snapshot) == []
    with db.connect(dsn) as conn, _store(conn, a):
        state = read_handoff_state(conn, tenant_id=a.tenant, case_id=a.case)
        assert (state.mode, state.version) == ("AI", 0)
        with pytest.raises(ValueError, match="stale thread or epoch"):
            _queue(conn, a, draft, 1, uid())
        with pytest.raises(ValueError, match="stale thread or epoch"):
            commit_ai_reply(conn, output=draft, thread=a.thread, owner=a.ai, expected_epoch=1,
                            enqueue=lambda *_: pytest.fail("unexpected enqueue"))
    assert outcomes() == [rejection("STALE_OWNER_EPOCH")] * 2
    assert _read(dsn, a) == restored.before[a.tenant]

    replays = _assert_replays_rejected(dsn, a) + _assert_replays_rejected(dsn, b)

    with db.connect(dsn) as conn:
        _hand_back(conn, dsn, a)
    returned, current = _read(dsn, a)
    assert _lease_history(returned) == RETURNED_HISTORY
    assert returned["reply_lease"][:len(HUMAN_HISTORY)] == snapshot["reply_lease"]
    assert [(e["kind"], str(e["owner_epoch"])) for e in _lease_events(returned)] == RETURNED_EVENTS
    assert (current["owner"], current["owner_epoch"], current["state"]) == (a.ai, 6, "AI_ACTIVE")
    assert _replies(returned) == []

    caplog.clear()
    fresh, event_id = replace(draft, state_version=2, turn_id=uid()), uid()
    with db.connect(dsn) as conn, _store(conn, a):
        for epoch in range(1, 6):
            with pytest.raises(ValueError, match="stale thread or epoch"):
                _queue(conn, a, fresh, epoch, uid())
    assert outcomes() == [rejection("STALE_OWNER_EPOCH")] * 5
    assert _read(dsn, a) == (returned, current)

    with db.connect(dsn) as conn, _store(conn, a):
        assert _queue(conn, a, fresh, 6, event_id)
    with db.connect(dsn) as conn, _store(conn, a):
        # 同一回覆重送由 outbox 主鍵拒絕，舊 epoch 在新回覆入列後仍不得放行。
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            _queue(conn, a, fresh, 6, event_id)
        with pytest.raises(ValueError, match="stale thread or epoch"):
            _queue(conn, a, fresh, 1, uid())
    queued, after = _read(dsn, a)
    assert _replies(queued) == [(event_id, 6)]
    assert len(queued["outbox_event"]) == len(returned["outbox_event"]) + 1
    assert after == current and queued["reply_lease"] == returned["reply_lease"]

    replays += _assert_replays_rejected(dsn, a)
    assert _read(dsn, b) == restored.before[b.tenant]
    _report(capsys, restored, case="epoch_fence_replay_resume", rejected_replays=replays,
            replies_queued=len(_replies(queued)), final_epoch=after["owner_epoch"])
