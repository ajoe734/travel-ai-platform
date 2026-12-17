"""合成告警取代資料庫回傳，實跑還原演練的查詢與逐筆核對。"""
from datetime import datetime, timedelta

import pytest

from db.repository import ops_repository
from scripts.full_v1_recovery import (
    StartupError, T_DEADLINE, T_RECONCILE_DUE, T_RESTART, _verify_restore_alerts,
)

DUE = datetime.fromisoformat(T_RECONCILE_DUE)
BEFORE = DUE - timedelta(microseconds=1)
LATER = datetime.fromisoformat(T_DEADLINE)
EXPECTED = {
    "a": {
        "tasks": {"booking": ("UNKNOWN", LATER, DUE), "refund": ("WAITING", DUE, LATER)},
        "publications": {"unknown": "UNKNOWN", "review": "PENDING"},
    },
    "b": {"tasks": {}, "publications": {"control": "PENDING"}},
}


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    # 覆寫 tests/db 的遷移，讓錯列反例也能離線執行。
    pass


@pytest.fixture
def query(monkeypatch):
    def install(mutate):
        calls = []

        def alerts(conn, *, tenant_id, now, stale_before):
            assert conn is connection and stale_before == "cutoff"
            instant = datetime.fromisoformat(now)
            calls.append((tenant_id, instant))
            tasks = []
            pubs = [dict(publication_id="control", status="PENDING")]
            if tenant_id == "a":
                pubs = [dict(publication_id="review", status="PENDING"),
                        dict(publication_id="unknown", status="UNKNOWN")]
                if instant >= DUE:
                    tasks = [dict(task_id="refund", status="WAITING", deadline=DUE, next_run_at=LATER),
                             dict(task_id="booking", status="UNKNOWN", deadline=LATER, next_run_at=DUE)]
            mutate(instant, tasks, pubs)
            return {"overdue_reconciliation": tasks, "stuck_publications": pubs}

        connection = object()
        monkeypatch.setattr(ops_repository, "operational_alerts", alerts)
        return connection, calls
    return install


def test_reordered_rows_and_due_boundaries(query):
    conn, calls = query(lambda *_: None)
    for tenant in ("a", "b"):
        result = _verify_restore_alerts(conn, tenant, "cutoff", EXPECTED[tenant])
        assert len(result["overdue_reconciliation"]) == (2 if tenant == "a" else 0)
        assert len(result["stuck_publications"]) == (2 if tenant == "a" else 1)
        assert (tenant, datetime.fromisoformat(T_RESTART)) in calls
    assert ("a", BEFORE) in calls and ("a", DUE) in calls


@pytest.mark.parametrize("tenant,corrupt", [
    ("a", lambda t, p: t[0].update(task_id="foreign")),
    ("a", lambda t, p: t.__setitem__(0, t[1])),
    ("a", lambda t, p: t[0].update(status="UNKNOWN")),
    ("a", lambda t, p: t[0].update(deadline=BEFORE)),
    ("a", lambda t, p: t[1].update(next_run_at=BEFORE)),
    ("a", lambda t, p: p[0].update(publication_id="control")),
    ("a", lambda t, p: p.__setitem__(0, p[1])),
    ("a", lambda t, p: p[0].update(status="UNKNOWN")),
    ("b", lambda t, p: p[0].update(publication_id="review")),
    ("b", lambda t, p: t.append(dict(task_id="booking", status="UNKNOWN", deadline=LATER, next_run_at=DUE))),
], ids=[
    "foreign-task", "duplicate-task", "task-status", "deadline", "next-run",
    "foreign-publication-a", "duplicate-publication", "publication-status",
    "foreign-publication-b", "unexpected-task-b",
])
def test_reject_wrong_rows_at_restart(query, tenant, corrupt):
    def mutate(now, tasks, pubs):
        if now == datetime.fromisoformat(T_RESTART):
            corrupt(tasks, pubs)

    conn, _ = query(mutate)
    with pytest.raises(StartupError, match="告警") as error:
        _verify_restore_alerts(conn, tenant, "cutoff", EXPECTED[tenant])
    assert all(key not in str(error.value) for key in ("foreign", "booking", "control", "review"))


@pytest.mark.parametrize("when", [BEFORE, DUE])
def test_reject_early_or_missing_at_due(query, when):
    def mutate(now, tasks, pubs):
        if now == when:
            if now == BEFORE:
                tasks.append(dict(task_id="booking", status="UNKNOWN", deadline=LATER, next_run_at=DUE))
            else:
                tasks.clear()

    conn, _ = query(mutate)
    with pytest.raises(StartupError, match="告警"):
        _verify_restore_alerts(conn, "a", "cutoff", EXPECTED["a"])
