"""只替代持久化邊界，核對 CHECK 拒絕時正式 worker 與事件分流。"""
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from connectors.types import Failed, SideEffectDisposition, Succeeded
from services.publication import schedule, worker
from services.publication.plan import next_action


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


def test_register_replay_checks_original_work_before_returning_existing_task(monkeypatch):
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", require=Mock())
    row = {"id": "publication", "service_id": "service", "business_key": "publication:work:ota", "channel": "OTA",
           "connector_account_id": "account", "environment": "MOCK", "desired_version": 2,
           "content": {"publication_sources": {"work_id": "work"}, "eng11_proposal": {"asset_uses": []},
                       "channel_changes": {"OTA": {"account": "account", "environment": "MOCK",
                           "external_ref": "source", "if_match": "1", "contract_version": "v1",
                           "api_product_version": "mock-v1", "patch": {"description": "新版"},
                           "mode": "UPDATE", "notify": "SUMMARY", "interval_seconds": 60,
                           "due_at": "2000-01-01T00:00:00+00:00",
                           "expires_at": "2999-01-01T00:00:00+00:00"}}}}
    existing = {"id": "original-task", "work_id": "work",
                "request_hash": schedule.payload_hash(schedule.target(row))}
    monkeypatch.setattr(schedule.repo, "get_publication_service_version", Mock(return_value=row))
    monkeypatch.setattr(schedule.works, "get_work", Mock(return_value={"tenant_id": "tenant", "id": "work"}))
    lookup = Mock(return_value=existing)
    monkeypatch.setattr(schedule.tasks, "get_execution_task_by_business_key", lookup)

    assert schedule.register(ctx, "publication") == "original-task"
    lookup.assert_called_once_with(ctx.conn, tenant_id="tenant", operation="publication.update",
                                   business_key="publication:work:ota")


@pytest.mark.parametrize("existing_work", ["other-work", None])
def test_register_replay_rejects_existing_task_with_different_original_work(monkeypatch, existing_work):
    """既存 business key 也不能跳過原 Work 的同一性核對。"""
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", require=Mock())
    row = {"id": "publication", "service_id": "service", "business_key": "publication:work:ota", "channel": "OTA",
           "connector_account_id": "account", "environment": "MOCK", "desired_version": 2,
           "content": {"publication_sources": {"work_id": "work"}, "eng11_proposal": {"asset_uses": []},
                       "channel_changes": {"OTA": {"account": "account", "environment": "MOCK",
                           "external_ref": "source", "if_match": "1", "contract_version": "v1",
                           "api_product_version": "mock-v1", "patch": {"description": "新版"},
                           "mode": "UPDATE", "notify": "SUMMARY", "interval_seconds": 60,
                           "due_at": "2000-01-01T00:00:00+00:00",
                           "expires_at": "2999-01-01T00:00:00+00:00"}}}}
    monkeypatch.setattr(schedule.repo, "get_publication_service_version", Mock(return_value=row))
    monkeypatch.setattr(schedule.works, "get_work", Mock(return_value={"tenant_id": "tenant", "id": "work"}))
    monkeypatch.setattr(schedule.tasks, "get_execution_task_by_business_key", Mock(return_value={
        "id": "original-task", "work_id": existing_work,
        "request_hash": schedule.payload_hash(schedule.target(row)),
    }))

    with pytest.raises(worker.PublicationError, match="SCHEDULE_CONFLICT"):
        schedule.register(ctx, "publication")


@pytest.mark.parametrize("actual_work", [None, {"tenant_id": "other", "id": "work"},
                                             {"tenant_id": "tenant", "id": "other"}])
def test_register_replay_rejects_correct_existing_task_when_original_work_no_longer_matches(monkeypatch, actual_work):
    """既存 task 本身正確時，仍重新核對 repository 讀出的原 Work。"""
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", require=Mock())
    row = {"id": "publication", "service_id": "service", "business_key": "publication:work:ota", "channel": "OTA",
           "connector_account_id": "account", "environment": "MOCK", "desired_version": 2,
           "content": {"publication_sources": {"work_id": "work"}, "eng11_proposal": {"asset_uses": []},
                       "channel_changes": {"OTA": {"account": "account", "environment": "MOCK",
                           "external_ref": "source", "if_match": "1", "contract_version": "v1",
                           "api_product_version": "mock-v1", "patch": {"description": "新版"},
                           "mode": "UPDATE", "notify": "SUMMARY", "interval_seconds": 60,
                           "due_at": "2000-01-01T00:00:00+00:00",
                           "expires_at": "2999-01-01T00:00:00+00:00"}}}}
    monkeypatch.setattr(schedule.repo, "get_publication_service_version", Mock(return_value=row))
    monkeypatch.setattr(schedule.works, "get_work", Mock(return_value=actual_work))
    lookup = Mock(return_value={"id": "original-task", "work_id": "work",
                                "request_hash": schedule.payload_hash(schedule.target(row))})
    monkeypatch.setattr(schedule.tasks, "get_execution_task_by_business_key", lookup)

    with pytest.raises(worker.PublicationError, match="SCHEDULE_CONFLICT"):
        schedule.register(ctx, "publication")
    lookup.assert_not_called()


@pytest.mark.parametrize(("status", "expected"), [
    ("NOT_STARTED", "DISPATCH"), ("LIVE", "CHECK"), ("UNKNOWN", "RECONCILE"),
])
@pytest.mark.parametrize("work", [None, {"tenant_id": "other", "id": "work"},
                                  {"tenant_id": "tenant", "id": "other"}])
def test_claim_uses_formal_action_then_rejects_invalid_original_work(monkeypatch, status, expected, work):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1))
    plan = {"contract_version": "v1", "expires_at": "2999-01-01T00:00:00+00:00",
            "due_at": "2000-01-01T00:00:00+00:00", "interval_seconds": 60, "mode": "UPDATE"}
    task = {"id": "task", "work_id": "work", "status": "EXECUTING", "lease_until": None,
            "request_snapshot": plan, "owner_revision": 1, "request_hash": "hash"}
    row = {"id": "publication", "status": status, "revision": 1, "channel": "OTA",
           "connector_account_id": "account", "environment": "MOCK", "failure_reason": None}
    connector = SimpleNamespace(account=SimpleNamespace(tenant_id="tenant"), ensure_capability=Mock())
    authorize, events, advanced, observations = Mock(return_value=True), Mock(), Mock(), Mock()
    monkeypatch.setattr(worker, "load", lambda *_: (task, row, "ACTIVE", "SENT", now, now))
    action = Mock(wraps=next_action)
    monkeypatch.setattr(worker, "next_action", action)
    monkeypatch.setattr(worker.works, "get_work", Mock(return_value=work))
    monkeypatch.setattr(worker, "event", events)
    monkeypatch.setattr(worker.repo, "advance_schedule", advanced)
    monkeypatch.setattr(worker.repo, "observe_publication", observations)

    with pytest.raises(worker.PublicationError, match="SCHEDULE_CONFLICT"):
        worker._claim(ctx, "task", connector, authorize)

    connector.ensure_capability.assert_not_called()
    authorize.assert_not_called()
    events.assert_not_called()
    advanced.assert_not_called()
    observations.assert_not_called()
    action.assert_called_once()
    assert next_action(*action.call_args.args) == expected


def test_post_claim_schedule_conflict_from_formal_reload_only_releases_lease(monkeypatch):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1), require=Mock())
    claim = worker.Claim("task", "attempt", 1, "CHECK", None, None)
    session = SimpleNamespace(command=lambda _: nullcontext(ctx))
    monkeypatch.setattr(worker, "_claim", Mock(return_value=claim))
    monkeypatch.setattr(worker, "load", Mock(side_effect=worker.PublicationError("SCHEDULE_CONFLICT")))
    monkeypatch.setattr(schedule, "load", Mock(side_effect=worker.PublicationError("SCHEDULE_CONFLICT")))
    released, events, observations, advanced = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(worker.tasks, "release_lease", released)
    monkeypatch.setattr(worker, "event", events)
    monkeypatch.setattr(worker.tasks, "append_observation", observations)
    monkeypatch.setattr(worker.repo, "advance_schedule", advanced)

    connector = SimpleNamespace(read_channel=Mock())
    with pytest.raises(worker.PublicationError, match="SCHEDULE_CONFLICT"):
        worker.tick(session, ctx.scope, "task", connector, authorize=Mock(return_value=True))

    released.assert_called_once()
    events.assert_not_called()
    observations.assert_not_called()
    advanced.assert_not_called()


def test_save_conflict_after_channel_reply_only_releases_fence(monkeypatch):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant")
    claim = worker.Claim("task", "attempt", 7, "DISPATCH", None, None)
    monkeypatch.setattr(worker, "load", Mock(side_effect=worker.PublicationError("SCHEDULE_CONFLICT")))
    released, events, observations, advanced = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(worker.tasks, "release_lease", released)
    monkeypatch.setattr(worker, "event", events)
    monkeypatch.setattr(worker.tasks, "append_observation", observations)
    monkeypatch.setattr(worker.repo, "advance_schedule", advanced)

    worker._save(ctx, claim, Succeeded("source", {}, ("channel:receipt",), now.isoformat(), "2"))

    released.assert_called_once_with(ctx.conn, tenant_id="tenant", task_id="task", fence_token=7)
    events.assert_not_called()
    observations.assert_not_called()
    advanced.assert_not_called()


@pytest.mark.parametrize("action", ["DISPATCH", "CHECK", "RECONCILE"])
def test_expired_lease_remains_stale_attempt_and_writes_nothing(monkeypatch, action):
    """只把 Work 衝突轉為 guard；逾期 fence 不可落入 _save 的拒絕分支。"""
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1))
    session = SimpleNamespace(command=lambda _: nullcontext(ctx))
    claim = worker.Claim("task", "attempt", 1, action, None, None)
    task = {"id": "task", "work_id": "work", "lease_fence_token": 1, "lease_holder": "owner",
            "lease_until": now.replace(year=2000), "request_snapshot": {"contract_version": "v1"}}
    row = {"id": "publication", "revision": 1}
    connector = SimpleNamespace(submit_conditional=Mock(), read_channel=Mock())
    monkeypatch.setattr(worker, "load", Mock(return_value=(task, row, "ACTIVE", "SENT", now, now)))

    with pytest.raises(worker.PublicationError, match="STALE_ATTEMPT"):
        worker._perform(session, ctx.scope, claim, connector, Mock(return_value=True))

    connector.submit_conditional.assert_not_called()
    connector.read_channel.assert_not_called()


def test_formal_run_due_rejects_missing_work_before_resolver_or_channel_io(monkeypatch):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1),
                          require=Mock())
    session = SimpleNamespace(command=lambda _: nullcontext(ctx))
    task = {"id": "task", "work_id": "work", "operation": "publication.update"}
    resolver, authorize = Mock(), Mock(return_value=True)
    monkeypatch.setattr(schedule.approval_repository, "lock_authority", Mock())
    monkeypatch.setattr(schedule.tasks, "get_execution_task", Mock(return_value=task))
    monkeypatch.setattr(schedule.works, "get_work", Mock(return_value=None))
    monkeypatch.setattr(worker.repo, "due_channels", Mock(return_value=["task"]))

    with pytest.raises(worker.PublicationError, match="SCHEDULE_CONFLICT"):
        worker.run_due(session, ctx.scope, "work", resolver, authorize=authorize)

    authorize.assert_not_called()
    resolver.assert_not_called()


def test_perform_conflict_after_claim_does_not_call_channel(monkeypatch):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1))
    session = SimpleNamespace(command=lambda _: nullcontext(ctx))
    claim = worker.Claim("task", "attempt", 1, "CHECK", None, None)
    connector = SimpleNamespace(read_channel=Mock())
    monkeypatch.setattr(worker, "load", Mock(side_effect=worker.PublicationError("SCHEDULE_CONFLICT")))

    result = worker._perform(session, ctx.scope, claim, connector, Mock(return_value=True))

    assert result.code == "PUBLICATION_GUARD_REJECTED" and result.message == "SCHEDULE_CONFLICT"
    connector.read_channel.assert_not_called()
