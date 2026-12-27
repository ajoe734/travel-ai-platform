"""只替代持久化邊界，核對 CHECK 拒絕時正式 worker 與事件分流。"""
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from connectors.types import Failed, SideEffectDisposition
from services.publication import schedule, worker


def test_guard_rejection_is_not_a_channel_observation(monkeypatch):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=object(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1))
    claim = worker.Claim("task", "attempt", 1, "CHECK", None, None)
    task = dict(id="task", work_id="work", status="DONE", revision=1, lease_fence_token=1, lease_holder="owner",
                request_snapshot=dict(notify="EXCEPTIONS", interval_seconds=60, patch={"listed": True}, assets=[]))
    row = dict(status="LIVE", failure_reason=None, submitted_version=2)
    monkeypatch.setattr(worker, "load", lambda *_: (task, row, "ACTIVE", "DONE", now, now))
    events, notices, observations = Mock(return_value=1), Mock(), Mock()
    monkeypatch.setattr(worker.works, "append_work_event", events)
    monkeypatch.setattr(schedule.outbox, "append_next_outbox_event", notices)
    monkeypatch.setattr(worker.tasks, "append_observation", observations)
    for module, name in ((worker.tasks, "update_task_status"), (worker.tasks, "release_lease"),
                         (worker.repo, "advance_schedule"), (worker.engine, "aggregate_work")):
        monkeypatch.setattr(module, name, Mock())
    rejected = Failed("PUBLICATION_GUARD_REJECTED", "POLICY_DENIED", False,
                      SideEffectDisposition.NOT_APPLIED, (), now.isoformat())
    worker._save(ctx, claim, rejected)
    payload = events.call_args.kwargs["payload"]
    assert payload["reason"] == "POLICY_DENIED" and not payload.get("check")
    notices.assert_not_called()
    observations.assert_not_called()
    worker.tasks.release_lease.assert_called_once()


@pytest.mark.parametrize("work", [None, {"tenant_id": "other", "id": "work"},
                                  {"tenant_id": "tenant", "id": "other"}])
def test_register_rejects_missing_cross_tenant_or_wrong_original_work(monkeypatch, work):
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", require=Mock())
    row = {"content": {"publication_sources": {"work_id": "work"}}}
    monkeypatch.setattr(schedule.repo, "get_publication_service_version", Mock(return_value=row))
    monkeypatch.setattr(schedule.works, "get_work", Mock(return_value=work))
    existing = Mock()
    monkeypatch.setattr(schedule.tasks, "get_execution_task_by_business_key", existing)

    with pytest.raises(worker.PublicationError, match="SCHEDULE_CONFLICT"):
        schedule.register(ctx, "publication")

    existing.assert_not_called()


@pytest.mark.parametrize("action", ["DISPATCH", "CHECK", "RECONCILE"])
@pytest.mark.parametrize("work", [None, {"tenant_id": "other", "id": "work"},
                                  {"tenant_id": "tenant", "id": "other"}])
def test_claim_rejects_invalid_original_work_before_channel_or_schedule_mutation(monkeypatch, action, work):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1))
    plan = {"contract_version": "v1", "expires_at": "2999-01-01T00:00:00+00:00",
            "due_at": "2000-01-01T00:00:00+00:00", "interval_seconds": 60, "mode": "UPDATE"}
    task = {"id": "task", "work_id": "work", "status": "EXECUTING", "lease_until": None,
            "request_snapshot": plan, "owner_revision": 1, "request_hash": "hash"}
    row = {"id": "publication", "status": "LIVE", "revision": 1, "channel": "OTA",
           "connector_account_id": "account", "environment": "MOCK", "failure_reason": None}
    connector = SimpleNamespace(account=SimpleNamespace(tenant_id="tenant"), ensure_capability=Mock())
    authorize, events, advanced = Mock(return_value=True), Mock(), Mock()
    monkeypatch.setattr(worker, "load", lambda *_: (task, row, "ACTIVE", "SENT", now, now))
    monkeypatch.setattr(worker, "next_action", lambda *_: action)
    monkeypatch.setattr(worker.works, "get_work", Mock(return_value=work))
    monkeypatch.setattr(worker, "event", events)
    monkeypatch.setattr(worker.repo, "advance_schedule", advanced)

    with pytest.raises(worker.PublicationError, match="SCHEDULE_CONFLICT"):
        worker._claim(ctx, "task", connector, authorize)

    connector.ensure_capability.assert_not_called()
    authorize.assert_not_called()
    events.assert_not_called()
    advanced.assert_not_called()


def test_post_claim_schedule_conflict_only_releases_lease(monkeypatch):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1))
    claim = worker.Claim("task", "attempt", 1, "CHECK", None, None)
    task = {"id": "task", "work_id": "work", "status": "VERIFYING", "revision": 1,
            "lease_fence_token": 1, "lease_holder": "owner",
            "request_snapshot": {"notify": "EXCEPTIONS", "interval_seconds": 60, "patch": {}}}
    row = {"status": "LIVE", "failure_reason": None, "submitted_version": 2}
    monkeypatch.setattr(worker, "load", lambda *_: (task, row, "ACTIVE", "SENT", now, now))
    released, events, observations, advanced = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(worker.tasks, "release_lease", released)
    monkeypatch.setattr(worker, "event", events)
    monkeypatch.setattr(worker.tasks, "append_observation", observations)
    monkeypatch.setattr(worker.repo, "advance_schedule", advanced)

    rejected = Failed("PUBLICATION_GUARD_REJECTED", "SCHEDULE_CONFLICT", False,
                      SideEffectDisposition.NOT_APPLIED, (), now.isoformat())
    worker._save(ctx, claim, rejected)

    released.assert_called_once()
    events.assert_not_called()
    observations.assert_not_called()
    advanced.assert_not_called()


@pytest.mark.parametrize("entry", ["tick", "run_due"])
def test_formal_schedule_entries_reject_missing_work_before_channel_io(monkeypatch, entry):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1),
                          require=Mock())
    session = SimpleNamespace(command=lambda _: nullcontext(ctx))
    plan = {"contract_version": "v1", "expires_at": "2999-01-01T00:00:00+00:00",
            "due_at": "2000-01-01T00:00:00+00:00", "interval_seconds": 60, "mode": "UPDATE"}
    task = {"id": "task", "work_id": "work", "status": "EXECUTING", "lease_until": None,
            "request_snapshot": plan, "owner_revision": 1, "request_hash": "hash"}
    row = {"id": "publication", "status": "LIVE", "revision": 1, "channel": "OTA",
           "connector_account_id": "account", "environment": "MOCK", "failure_reason": None}
    connector = SimpleNamespace(account=SimpleNamespace(tenant_id="tenant"), ensure_capability=Mock())
    resolver, authorize = Mock(return_value=connector), Mock(return_value=True)
    monkeypatch.setattr(worker, "load", lambda *_: (task, row, "ACTIVE", "SENT", now, now))
    monkeypatch.setattr(worker, "next_action", lambda *_: "CHECK")
    monkeypatch.setattr(worker.works, "get_work", Mock(return_value=None))
    monkeypatch.setattr(worker.repo, "due_channels", Mock(return_value=["task"]))

    with pytest.raises(worker.PublicationError, match="SCHEDULE_CONFLICT"):
        if entry == "tick":
            worker.tick(session, ctx.scope, "task", connector, authorize=authorize)
        else:
            worker.run_due(session, ctx.scope, "work", resolver, authorize=authorize)

    connector.ensure_capability.assert_not_called()
    authorize.assert_not_called()
    if entry == "run_due":
        resolver.assert_called_once_with("tenant", "OTA", "account", "MOCK")


def test_perform_conflict_after_claim_does_not_call_channel(monkeypatch):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1))
    session = SimpleNamespace(command=lambda _: nullcontext(ctx))
    claim = worker.Claim("task", "attempt", 1, "CHECK", None, None)
    task = {"id": "task", "work_id": "work", "lease_until": now.replace(year=2999),
            "request_snapshot": {"contract_version": "v1"}}
    row = {"id": "publication"}
    connector = SimpleNamespace(read_channel=Mock())
    monkeypatch.setattr(worker, "_owned", lambda *_: (task, row, "ACTIVE", "SENT", now))
    monkeypatch.setattr(worker, "current_work", Mock(side_effect=worker.PublicationError("SCHEDULE_CONFLICT")))

    result = worker._perform(session, ctx.scope, claim, connector, Mock(return_value=True))

    assert result.code == "PUBLICATION_GUARD_REJECTED" and result.message == "SCHEDULE_CONFLICT"
    connector.read_channel.assert_not_called()
