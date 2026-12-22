"""FV1-RECOVERY-CANARY-DEV-19：停機期間到期的回覆租約，還原後的攔截與單次停用。成果接回 FV1-RECOVERY-CANARY。

沿用 test_owner_lease_restore 的隔離雙庫、正式入口與合成證據，沒有真實渠道 I/O。
到期一律等待資料庫時鐘越過期限，不改寫租約列、不停用觸發器，也不替換 database_now。
"""
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest

from db.repository import db
from db.repository.full_v1.thread_scope import append_lease
from services.conversations.handoff import AiOutput
from services.conversations.ownership import LeaseEvent, apply_thread_event, database_now
from tests.db.full_v1_recovery.test_owner_lease_restore import (  # noqa: F401
    CLAIM_EVENTS, FENCE_LOGGER, HUMAN_HISTORY, _claimed_thread, _differences, _dump_and_restore,
    _migrated_schema, _prepare_source, _queue, _read, _replies, _report, _store,
)
from tests.db.full_v1_recovery.test_restore_rehearsal import recovery_sandbox  # noqa: F401
from tests.db.full_v1_schema.test_thread import ref, room, uid

TASK = "FV1-RECOVERY-CANARY-DEV-19"
RESUSPEND_TASK = "FV1-RECOVERY-CANARY-DEV-20"
# 須涵蓋建立租約、備份、還原及到期前的反例。時間不足會由斷言指出，不會略過。
LEASE_SECONDS = 30
# 現任狀態對應已送出的事件數、租約歷史長度，以及到期前可成立的下一個狀態。
THREADS = {
    "AI_ACTIVE": (0, 1, "HUMAN_REQUESTED"),
    "HUMAN_QUEUED": (3, 3, "HUMAN_ACTIVE"),
    "HUMAN_ACTIVE": (4, 4, "AI_RESUME_PENDING"),
}


def _clock(dsn):
    with db.connect(dsn) as conn:
        return datetime.fromisoformat(database_now(conn))


def _wait_until(read_clock, moment):
    deadline = time.monotonic() + LEASE_SECONDS + 30
    while (now := read_clock()) < moment:
        assert time.monotonic() < deadline, "資料庫時鐘未在時限內越過期限"
        time.sleep(min(0.5, (moment - now).total_seconds()))


def _opening(expires_at):
    """首筆租約同樣走正式 append_lease，只把期限改為短效。後續轉移沿用同一期限。"""
    def opening(conn, x):
        thread = uid()
        room(conn, x, "WEB", thread, [x["case"]])
        owner = conn.execute("SELECT current_owner FROM case_record WHERE tenant_id=%s AND id=%s",
                             (x["store"], x["case"])).fetchone()[0]["actor_id"]
        lease = dict(schema_version="1.1", tenant_id=x["store"], thread=ref(x, thread), owner=ref(x, owner),
                     owner_epoch=1, state="AI_ACTIVE", handoff_attempt=None, accepted_evidence=None,
                     connected_evidence=None, expires_at=expires_at.isoformat())
        append_lease(conn, lease, expected_epoch=0)
        return lease, LeaseEvent(event_id=uid(), kind="REQUEST", expected_epoch=1,
                                 thread=lease["thread"], attempt=ref(x, uid()))
    return opening


@pytest.fixture()
def expiring(recovery_sandbox):  # noqa: F811
    """租戶 A 三條 Thread 共用短效期限，租戶 B 的租約未到期。備份與還原都在到期前完成。"""
    pair = _prepare_source(recovery_sandbox)
    source_dsn = pair.source_dsn
    expires_at = _clock(source_dsn) + timedelta(seconds=LEASE_SECONDS)
    with db.connect(source_dsn) as conn:
        sides = {state: _claimed_thread(conn, pair.north, pair.actor, opening=_opening(expires_at), steps=steps)
                 for state, (steps, _, _) in THREADS.items()}
        other = _claimed_thread(conn, pair.south, pair.actor)

    def read(dsn):
        return {name: _read(dsn, side) for name, side in [*sides.items(), ("other", other)]}

    before = read(source_dsn)
    assert _clock(source_dsn) < expires_at, "備份前租約已到期"
    timings = _dump_and_restore(pair.cfg)
    assert _clock(source_dsn) < expires_at, "備份完成前租約已到期"
    yield SimpleNamespace(sides=sides, other=other, expires_at=expires_at, before=before, read=read,
                          timings=timings, target_dsn=pair.target_dsn)
    # 目標庫的後續操作不得回寫來源庫。
    assert read(source_dsn) == before


def _apply(conn, side, event):
    return apply_thread_event(conn, event, read_evidence=lambda *_: side.proof)


def _expire(side, lease, until):
    return LeaseEvent(event_id=uid(), kind="EXPIRE", thread=side.thread, expected_epoch=lease["owner_epoch"],
                      attempt=lease["handoff_attempt"], suspended_until=until.isoformat())


def _close(side, lease):
    return LeaseEvent(event_id=uid(), kind="CLOSE", thread=side.thread, expected_epoch=lease["owner_epoch"],
                      attempt=lease["handoff_attempt"])


def _next_event(state, side):
    """各狀態的下一個正式事件：要求真人、真人認領、真人交還。"""
    request, claim = side.events[0], side.events[3]
    return {"AI_ACTIVE": request, "HUMAN_QUEUED": claim,
            "HUMAN_ACTIVE": replace(claim, kind="RETURN", expected_epoch=4, event_id=uid(), source=None,
                                    accepted_evidence=None, connected_evidence=None)}[state]


def _reply(conn, side, epoch):
    return _queue(conn, side, AiOutput(side.tenant, side.case, "REPLY", uid(), 0), epoch, uid())


def _rejected(dsn, side, match, attempt):
    """拒絕後照常提交交易，再以新連線核對。漏寫會留在庫內，不靠回滾掩蓋。"""
    before = _read(dsn, side)
    with db.connect(dsn) as conn, _store(conn, side):
        with pytest.raises(ValueError, match=match):
            attempt(conn)
    assert _read(dsn, side) == before
    return 1


def _added(before, after):
    """既有列須原樣保留，只回傳新增列。"""
    assert [row for row in after if row in before] == before
    return [row for row in after if row not in before]


def test_lease_expired_during_downtime_rejects_replies_and_handoffs(expiring, capsys):
    dsn, other, before = expiring.target_dsn, expiring.other, expiring.before
    until = _clock(dsn) + timedelta(hours=1)
    expiry = {}
    rejected = 0

    # 到期前。同一批事件此時可成立，EXPIRE 則遭拒，到期後的差異才能歸因於期限。
    for state, side in expiring.sides.items():
        event = expiry[state] = _expire(side, before[state][1], until)
        rejected += _rejected(dsn, side, "expiry fence", lambda conn: _apply(conn, side, event))
        with db.connect(dsn) as conn, _store(conn, side), conn.transaction(force_rollback=True):
            assert _apply(conn, side, _next_event(state, side))["state"] == THREADS[state][2]
    ai = expiring.sides["AI_ACTIVE"]
    with db.connect(dsn) as conn, _store(conn, ai), conn.transaction(force_rollback=True):
        assert _reply(conn, ai, 1)
    assert _clock(dsn) < expiring.expires_at, "反例未在到期前完成"

    _wait_until(lambda: _clock(dsn), expiring.expires_at)
    restored = expiring.read(dsn)
    for state, side in expiring.sides.items():
        steps, length, _ = THREADS[state]
        snapshot, lease = before[state]
        thread = side.thread["id"]
        # 先確認備份當下確有完整歷史，再逐欄比對，避免兩邊皆空仍算一致。
        rows = [row for row in snapshot["reply_lease"] if row["thread_id"] == thread]
        assert [(row["owner_epoch"], row["state"]) for row in rows] == HUMAN_HISTORY[:length]
        assert {datetime.fromisoformat(row["expires_at"]) for row in rows} == {expiring.expires_at}
        events = [row["payload"] for row in snapshot["outbox_event"] if row["aggregate_id"] == thread]
        assert [(e["kind"], str(e["owner_epoch"])) for e in events] == CLAIM_EVENTS[:steps]
        assert lease["state"] == state and _replies(snapshot) == []
        assert _differences(snapshot, restored[state][0]) == []
    assert restored == before

    # 到期後。AI 回覆、認領、交還與關閉都由期限攔下，不是由 epoch 或狀態攔下。
    for state, side in expiring.sides.items():
        lease = before[state][1]
        for epoch in range(1, lease["owner_epoch"] + 1):
            rejected += _rejected(dsn, side, "expired lease", lambda conn: _reply(conn, side, epoch))
        for event in (_next_event(state, side), _close(side, lease)):
            rejected += _rejected(dsn, side, "expired lease", lambda conn: _apply(conn, side, event))

    # 跨租戶。同一 EXPIRE 在所屬租戶可成立，遭拒便不是事件本身無效。
    foreign = _expire(other, before["other"][1], until)
    rejected += _rejected(dsn, other, "expiry fence", lambda conn: _apply(conn, other, foreign))
    for state, side in expiring.sides.items():
        rejected += _rejected(dsn, other, "missing lease", lambda conn: _apply(conn, other, expiry[state]))
        rejected += _rejected(dsn, side, "missing lease", lambda conn: _apply(conn, side, foreign))
        with db.connect(dsn) as conn, _store(conn, side), conn.transaction(force_rollback=True):
            assert _apply(conn, side, expiry[state])["state"] == "SUSPENDED"
    with db.connect(dsn) as conn, _store(conn, other), conn.transaction(force_rollback=True):
        assert _apply(conn, other, _next_event("HUMAN_ACTIVE", other))["state"] == "AI_RESUME_PENDING"

    # 停用期限也過期後仍不能直接關閉，須先以新事件再次停用，才能在新期限內關閉。
    with db.connect(dsn) as conn, _store(conn, ai), conn.transaction(force_rollback=True):
        def soon():
            return datetime.fromisoformat(database_now(conn)) + timedelta(seconds=2)

        def wait(moment):
            _wait_until(lambda: datetime.fromisoformat(database_now(conn)), moment)

        short = soon()
        event = _expire(ai, before["AI_ACTIVE"][1], short)
        suspended = _apply(conn, ai, event)
        wait(short)
        for stuck, match in ((_close(ai, suspended), "expired lease"),
                             (replace(event, expected_epoch=2), "replayed event"),
                             (_expire(ai, suspended, short), "expired lease")):
            with pytest.raises(ValueError, match=match):
                _apply(conn, ai, stuck)
        short = soon()
        again = _apply(conn, ai, _expire(ai, suspended, short))
        assert again == dict(suspended, owner_epoch=3, expires_at=short.isoformat())
        closed = _apply(conn, ai, _close(ai, again))
        assert closed == dict(again, state="CLOSED", owner_epoch=4)
        # 已關閉的租約即使到期也不再轉移。
        wait(short)
        with pytest.raises(ValueError, match="^closed$"):
            _apply(conn, ai, _expire(ai, closed, until))

    assert expiring.read(dsn) == before
    _report(capsys, expiring, task=TASK, case="expired_lease_fence", lease_seconds=LEASE_SECONDS,
            rejected=rejected, replies_queued=0)


def test_concurrent_expire_suspends_once_and_keeps_ai_silent(expiring, caplog, capsys):
    caplog.set_level(logging.INFO, logger=FENCE_LOGGER)
    dsn, other = expiring.target_dsn, expiring.other
    _wait_until(lambda: _clock(dsn), expiring.expires_at)
    until = _clock(dsn) + timedelta(hours=1)
    epochs = {}
    rejected = 0

    for state, side in expiring.sides.items():
        snapshot, lease = _read(dsn, side)
        assert lease == expiring.before[state][1]
        events = [_expire(side, lease, until) for _ in range(2)]
        barrier = Barrier(2)

        def send(event):
            with db.connect(dsn) as conn, _store(conn, side):
                barrier.wait(timeout=10)
                try:
                    return _apply(conn, side, event)["state"]
                except ValueError as exc:
                    return str(exc)

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(send, events))
        assert sorted(outcomes) == ["SUSPENDED", "expiry fence"]
        winner = events[outcomes.index("SUSPENDED")]

        after, current = _read(dsn, side)
        epoch = epochs[state] = lease["owner_epoch"] + 1
        # owner、交接 attempt 與認領證據全數保留，只有 epoch、狀態與期限改變。
        assert current == dict(lease, owner_epoch=epoch, state="SUSPENDED", expires_at=current["expires_at"])
        assert datetime.fromisoformat(current["expires_at"]) == until
        assert [(row["thread_id"], row["owner_epoch"]) for row in _added(
            snapshot["reply_lease"], after["reply_lease"])] == [(side.thread["id"], epoch)]
        (added,) = _added(snapshot["outbox_event"], after["outbox_event"])
        assert (added["event_type"], added["aggregate_id"]) == ("Thread.LeaseEvent", side.thread["id"])
        payload = added["payload"]
        assert (payload["event_id"], payload["kind"], payload["state"]) == (winner.event_id, "EXPIRE", "SUSPENDED")
        assert str(payload["owner_epoch"]) == str(epoch)

        caplog.clear()
        for old in range(1, epoch):
            rejected += _rejected(dsn, side, "stale thread or epoch", lambda conn: _reply(conn, side, old))
        rejected += _rejected(dsn, side, "AI reply owner", lambda conn: _reply(conn, side, epoch))
        assert [record.msg for record in caplog.records if record.name == FENCE_LOGGER] == [
            dict(event="ai_reply_fence", tenant_id=side.tenant, outcome="STALE_OWNER_EPOCH")] * (epoch - 1)

        for event in (*events, replace(winner, expected_epoch=epoch)):
            rejected += _rejected(dsn, side, "expiry fence", lambda conn: _apply(conn, side, event))
        # 限制。停用後不能要求真人或恢復 AI，只驗證到可關閉。
        close = _close(side, current)
        attempt = dict(tenant_id=side.tenant, id=uid())
        for event, match in ((replace(close, kind="REQUEST", attempt=attempt), "illegal lease transition"),
                             (replace(close, kind="RESUME", actor=side.ai), "resume state")):
            rejected += _rejected(dsn, side, match, lambda conn: _apply(conn, side, event))
        with db.connect(dsn) as conn, _store(conn, side), conn.transaction(force_rollback=True):
            assert _apply(conn, side, close)["state"] == "CLOSED"
        assert _read(dsn, side) == (after, current)

    final, _ = _read(dsn, expiring.sides["AI_ACTIVE"])
    assert _replies(final) == []
    baseline = expiring.before["AI_ACTIVE"][0]
    assert {table: len(_added(baseline[table], final[table])) for table in baseline} == {
        "reply_lease": len(THREADS), "outbox_event": len(THREADS)}
    assert _read(dsn, other) == expiring.before["other"]
    _report(capsys, expiring, task=TASK, case="concurrent_expire", lease_seconds=LEASE_SECONDS,
            suspended_epochs=epochs, rejected=rejected, replies_queued=len(_replies(final)))


def test_expired_suspension_resuspends_once_then_closes(expiring, capsys):
    """DEV-20：停用期限也過期後，兩條連線同時再停用只成立一筆，隨後可在新期限內關閉。"""
    dsn, other = expiring.target_dsn, expiring.other
    _wait_until(lambda: _clock(dsn), expiring.expires_at)
    short = _clock(dsn) + timedelta(seconds=10)
    first = {}
    for state, side in expiring.sides.items():
        first[state] = _expire(side, expiring.before[state][1], short)
        with db.connect(dsn) as conn, _store(conn, side):
            assert _apply(conn, side, first[state])["state"] == "SUSPENDED"
    until = short + timedelta(hours=1)
    epochs = {}
    rejected = 0
    for state, side in expiring.sides.items():
        rejected += _rejected(dsn, side, "expiry fence",
                              lambda conn: _apply(conn, side, _expire(side, _read(dsn, side)[1], until)))
    assert _clock(dsn) < short, "反例未在停用期限前完成"
    _wait_until(lambda: _clock(dsn), short)

    for state, side in expiring.sides.items():
        original = expiring.before[state][1]
        snapshot, suspended = _read(dsn, side)
        old = suspended["owner_epoch"]
        assert suspended == dict(original, owner_epoch=original["owner_epoch"] + 1, state="SUSPENDED",
                                 expires_at=suspended["expires_at"])
        # 逾期時直接關閉、重播、舊 epoch、已過的新期限與錯置的 attempt 均不得寫入。
        fresh = _expire(side, suspended, until)
        for event, match in ((_close(side, suspended), "expired lease"),
                             (first[state], "expiry fence"),
                             (replace(first[state], expected_epoch=old, suspended_until=until.isoformat()),
                              "replayed event"),
                             (replace(fresh, expected_epoch=old - 1), "expiry fence"),
                             (_expire(side, suspended, short), "expired lease"),
                             (replace(fresh, attempt=dict(tenant_id=side.tenant, id=uid())), "handoff attempt")):
            rejected += _rejected(dsn, side, match, lambda conn: _apply(conn, side, event))
        rejected += _rejected(dsn, other, "missing lease", lambda conn: _apply(conn, other, fresh))
        for epoch in range(1, old + 1):
            rejected += _rejected(dsn, side, "expired lease", lambda conn: _reply(conn, side, epoch))

        events = [fresh, _expire(side, suspended, until)]
        barrier = Barrier(2)

        def send(event):
            with db.connect(dsn) as conn, _store(conn, side):
                barrier.wait(timeout=10)
                try:
                    return _apply(conn, side, event)["state"]
                except ValueError as exc:
                    return str(exc)

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(send, events))
        assert sorted(outcomes) == ["SUSPENDED", "expiry fence"]
        winner = events[outcomes.index("SUSPENDED")]

        after, current = _read(dsn, side)
        epoch = epochs[state] = old + 1
        # owner、交接 attempt 與認領證據保留。只新增一列租約與一筆事件。
        assert current == dict(suspended, owner_epoch=epoch, expires_at=current["expires_at"])
        assert datetime.fromisoformat(current["expires_at"]) == until
        assert [(row["thread_id"], row["owner_epoch"], row["state"]) for row in _added(
            snapshot["reply_lease"], after["reply_lease"])] == [(side.thread["id"], epoch, "SUSPENDED")]
        (added,) = _added(snapshot["outbox_event"], after["outbox_event"])
        assert (added["event_type"], added["aggregate_id"]) == ("Thread.LeaseEvent", side.thread["id"])
        payload = added["payload"]
        assert (payload["event_id"], payload["kind"], payload["state"], str(payload["owner_epoch"])) == (
            winner.event_id, "EXPIRE", "SUSPENDED", str(epoch))

        for event in (*events, replace(winner, expected_epoch=epoch)):
            rejected += _rejected(dsn, side, "expiry fence", lambda conn: _apply(conn, side, event))
        for stale in range(1, epoch):
            rejected += _rejected(dsn, side, "stale thread or epoch", lambda conn: _reply(conn, side, stale))
        rejected += _rejected(dsn, side, "AI reply owner", lambda conn: _reply(conn, side, epoch))

        close = _close(side, current)
        rejected += _rejected(dsn, side, "stale thread or epoch",
                              lambda conn: _apply(conn, side, replace(close, expected_epoch=old)))
        rejected += _rejected(dsn, other, "missing lease", lambda conn: _apply(conn, other, close))
        with db.connect(dsn) as conn, _store(conn, side):
            assert _apply(conn, side, close)["state"] == "CLOSED"
        final, closed = _read(dsn, side)
        assert closed == dict(current, owner_epoch=epoch + 1, state="CLOSED")
        assert [len(_added(after[table], final[table])) for table in after] == [1, 1]
        rejected += _rejected(dsn, side, "^closed$", lambda conn: _apply(
            conn, side, replace(close, event_id=uid(), expected_epoch=epoch + 1)))
        rejected += _rejected(dsn, side, "AI reply owner", lambda conn: _reply(conn, side, epoch + 1))

    final, _ = _read(dsn, expiring.sides["AI_ACTIVE"])
    assert _replies(final) == []
    baseline = expiring.before["AI_ACTIVE"][0]
    # 每條 Thread 依序為停用、再停用、關閉，既有列原樣保留。
    assert {table: len(_added(baseline[table], final[table])) for table in baseline} == {
        "reply_lease": 3 * len(THREADS), "outbox_event": 3 * len(THREADS)}
    assert _read(dsn, other) == expiring.before["other"]
    _report(capsys, expiring, task=RESUSPEND_TASK, case="resuspend_then_close", lease_seconds=LEASE_SECONDS,
            resuspended_epochs=epochs, rejected=rejected, replies_queued=len(_replies(final)))
