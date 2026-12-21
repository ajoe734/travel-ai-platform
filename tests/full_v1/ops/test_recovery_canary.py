"""合成 OTA 與資料庫邊界，直接執行 RecoveryWorker 的交易內決策。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from services.ops import recovery
from tests.db.full_v1_execution._helpers import make_mock_connector


def test_live_stop_is_scoped_to_dispatch_and_source(monkeypatch):
    now = datetime.now(timezone.utc)
    health = dict(verified=True, contract="service-revision-publication-v1", api="mock-v1",
                  checked_at=now, support="SUPPORTED", authorization="ACTIVE",
                  consent="GRANTED", availability="AVAILABLE")
    monkeypatch.setattr(recovery.ops, "operation_window", lambda *a, **kw: (now, None))
    monkeypatch.setattr(recovery.ops, "operation_health", lambda *a, **kw: health)
    reserved = []
    monkeypatch.setattr(recovery.work_repository, "append_work_event",
                        lambda conn, **kw: reserved.append(kw["tenant_id"]))
    monkeypatch.setattr(recovery.PostgresExecutionStorage, "record_attempt",
                        lambda self, conn, **kw: kw["attempt_kind"])
    policies = {}
    workers = {}
    for tenant in ("north", "south"):
        for kind, op in (("DISPATCH", "publication.update"), ("RECONCILE", "publication.read")):
            policies[tenant, "account", "TEST", "publication.update", kind] = recovery.OperationPolicy(
                op, timedelta(hours=1), 2, timedelta(minutes=1))
        workers[tenant] = recovery.RecoveryWorker(
            lambda: None, actor_id="actor", policies=policies,
            connector=make_mock_connector(tenant, "account", now.isoformat()))

    def attempt(tenant, kind, channel="WEB", worker_tenant=None):
        storage = workers[worker_tenant or tenant]._storage
        task = dict(id="task", work_id="work", tenant_id=tenant, operation="publication.update",
                    request_snapshot={"channel": channel})
        monkeypatch.setattr(storage, "get_task", lambda *a, **kw: task)
        try:
            return storage.record_attempt(None, tenant_id=tenant, task_id="task",
                                          attempt_id="attempt", attempt_kind=kind)
        except recovery._Hold as hold:
            return hold.result["outcome"]

    key = "north", "account", "TEST", "publication.update", "DISPATCH"
    original = policies[key]
    policies[key] = replace(original, stopped_channels=frozenset({"WEB"}))
    assert [attempt("north", "RECONCILE"), attempt("south", "DISPATCH"),
            attempt("north", "DISPATCH", "PARTNER"), attempt("north", "DISPATCH")] == [
                "RECONCILE", "DISPATCH", "DISPATCH", "DISPATCH_STOPPED"]
    assert reserved == ["north", "south", "north"]
    assert attempt("south", "RECONCILE", worker_tenant="north") == "UNVERIFIED"
    health["authorization"] = "EXPIRED"
    assert attempt("north", "RECONCILE") == "EXPIRED"
    policies[key] = original
    assert attempt("north", "DISPATCH") == "EXPIRED"
    health["authorization"] = "ACTIVE"
    assert attempt("north", "DISPATCH") == "DISPATCH"

    def stop_while_waiting(*args, **kwargs):
        policies[key] = replace(original, stopped_channels=frozenset({"WEB"}))
        return now, None

    monkeypatch.setattr(recovery.ops, "operation_window", stop_while_waiting)
    assert attempt("north", "DISPATCH") == "POLICY_CHANGED"
    assert reserved == ["north", "south", "north", "north"]


@pytest.mark.parametrize("channels", ["WEB", {"WEB"}, frozenset({""}), frozenset({" web"})])
def test_invalid_stop_configuration(channels):
    with pytest.raises(ValueError):
        recovery.OperationPolicy("publication.update", timedelta(hours=1), 1,
                                 timedelta(minutes=1), stopped_channels=channels)
