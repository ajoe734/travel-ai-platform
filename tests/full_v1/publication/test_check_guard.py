"""以有效的排程、模擬的儲存與渠道邊界驗證原工作及拒絕後的狀態。"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from connectors.types import Failed, SideEffectDisposition, Succeeded
from services.publication import schedule, worker
from services.publication.plan import next_action


INVALID_WORK = [
    pytest.param(None, id="missing"),
    pytest.param({"tenant_id": "other", "id": "work", "case_id": "case"}, id="cross-tenant"),
    pytest.param({"tenant_id": "tenant", "id": "other", "case_id": "case"}, id="wrong-id"),
]
ACTIONS = [("NOT_STARTED", "DISPATCH"), ("LIVE", "CHECK"), ("UNKNOWN", "RECONCILE")]


@pytest.fixture
def scheduled(monkeypatch):
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    ctx = SimpleNamespace(conn=Mock(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1),
                          require=Mock())
    work = dict(tenant_id="tenant", id="work", case_id="case", status="RUNNING", authority_context={})
    change = dict(account="account", environment="MOCK", external_ref="source", if_match="1",
                  contract_version="v1", api_product_version="mock-v1", patch={"description": "新版"},
                  mode="UPDATE", notify="EXCEPTIONS", interval_seconds=60,
                  due_at=(now - timedelta(minutes=1)).isoformat(), expires_at=(now + timedelta(days=1)).isoformat())
    row = dict(tenant_id=ctx.tenant, id="publication", service_id="service", business_key="publication:work:ota",
               channel="OTA", connector_account_id="account", environment="MOCK", desired_version=2,
               status="NOT_STARTED", revision=1, failure_reason=None, reconciliation_token=None,
               submitted_version=None, observed_version=None, content={
                   "publication_sources": {"tenant_id": ctx.tenant, "work_id": "work"},
                   "eng11_proposal": {"asset_uses": []},
                   "channel_changes": {"OTA": change}})
    plan = schedule.target(row)
    task = dict(tenant_id=ctx.tenant, id="task", work_id="work", operation="publication.update",
                business_key=row["business_key"], request_snapshot=plan, request_hash=schedule.payload_hash(plan),
                status="NEW", revision=1, owner_revision=1, lease_holder=None, lease_until=None, lease_fence_token=0)
    connector = SimpleNamespace(account=SimpleNamespace(tenant_id="tenant", account_id="account", environment="MOCK",
                                contract_version="v1", api_product_version="mock-v1"),
                                ensure_capability=Mock(), read_channel=Mock(), submit_conditional=Mock(), reconcile=Mock())

    @contextmanager
    def command(_):
        # 模擬 command 例外回滾，確保 release 和對外拋錯分屬兩個交易邊界。
        before = task.copy()
        try:
            yield ctx
        except Exception:
            task.clear()
            task.update(before)
            raise

    def release(conn, *, tenant_id, task_id, fence_token):
        assert (conn, tenant_id, task_id, fence_token) == (ctx.conn, ctx.tenant, task["id"], task["lease_fence_token"])
        task.update(lease_holder=None, lease_until=None)

    monkeypatch.setattr(schedule.approval_repository, "lock_authority", Mock())
    monkeypatch.setattr(schedule.works, "get_work", Mock(return_value=work))
    monkeypatch.setattr(schedule.works, "list_work_events", Mock(return_value=[]))
    monkeypatch.setattr(schedule.works, "append_work_event", Mock(return_value=1))
    monkeypatch.setattr(schedule.outbox, "append_next_outbox_event", Mock())
    monkeypatch.setattr(schedule.tasks, "get_execution_task", Mock(return_value=task))
    monkeypatch.setattr(schedule.tasks, "get_execution_task_by_business_key", Mock(return_value=task))
    monkeypatch.setattr(schedule.tasks, "list_tasks_for_work", Mock(return_value=[task]))
    monkeypatch.setattr(schedule.tasks, "release_lease", Mock(side_effect=release))
    monkeypatch.setattr(schedule.repo, "get_publication_service_version", Mock(return_value=row))
    monkeypatch.setattr(schedule.repo, "due_channels", Mock(return_value=[task["id"]]))
    monkeypatch.setattr(schedule.repo, "schedule_row", Mock(return_value=("SCHEDULED", now, now)))
    monkeypatch.setattr(schedule.repo, "last_channel_event", Mock(return_value={"control": "ACTIVE"}))
    monkeypatch.setattr(schedule.repo, "has_newer_live_publication", Mock(return_value=False))
    monkeypatch.setattr(worker.PublicationService, "_check_dispatch", Mock())
    monkeypatch.setattr(worker.PublicationService, "channel_handoff", Mock(return_value={"state": "NOT_STARTED"}))
    monkeypatch.setattr(worker.engine, "_default_capability_check", Mock(return_value=True))
    for module, name in ((worker.tasks, "append_observation"), (worker.tasks, "update_task_status"),
                         (worker.tasks, "record_attempt"), (worker.repo, "advance_schedule"),
                         (worker.repo, "observe_publication"), (worker.engine, "aggregate_work")):
        monkeypatch.setattr(module, name, Mock())
    ctx.conn.execute.return_value.fetchone.return_value = (1,)
    return SimpleNamespace(ctx=ctx, session=SimpleNamespace(command=command), now=now, task=task, row=row,
                           work=work, connector=connector, resolve=Mock(return_value=connector),
                           authorize=Mock(return_value=True))


def assert_no_result():
    for operation in (schedule.works.append_work_event, schedule.outbox.append_next_outbox_event,
                      worker.repo.observe_publication, worker.tasks.append_observation,
                      worker.tasks.update_task_status, worker.repo.advance_schedule, worker.engine.aggregate_work):
        operation.assert_not_called()


def test_guard_rejection_is_not_a_channel_observation(scheduled):
    s = scheduled
    s.task.update(status="DONE", lease_holder="owner", lease_fence_token=1)
    s.row.update(status="LIVE", submitted_version=2)
    claim = worker.Claim("task", "attempt", 1, "CHECK", None, None)
    rejected = Failed("PUBLICATION_GUARD_REJECTED", "POLICY_DENIED", False,
                      SideEffectDisposition.NOT_APPLIED, (), s.now.isoformat())
    worker._save(s.ctx, claim, rejected)
    payload = schedule.works.append_work_event.call_args.kwargs["payload"]
    assert payload["reason"] == "POLICY_DENIED" and not payload.get("check")
    schedule.outbox.append_next_outbox_event.assert_not_called()
    worker.tasks.append_observation.assert_not_called()
    worker.tasks.release_lease.assert_called_once()


@pytest.mark.parametrize("work", INVALID_WORK)
@pytest.mark.parametrize("replay", [False, True])
def test_register_rejects_invalid_original_work_before_task_lookup(scheduled, work, replay):
    s = scheduled
    lookup = schedule.tasks.get_execution_task_by_business_key
    lookup.return_value = s.task if replay else None
    schedule.works.get_work.return_value = work
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        schedule.register(s.ctx, "publication")
    lookup.assert_not_called()
    assert_no_result()


def test_register_replay_checks_original_work_before_returning_existing_task(scheduled):
    assert schedule.register(scheduled.ctx, "publication") == "task"
    schedule.tasks.get_execution_task_by_business_key.assert_called_once_with(
        scheduled.ctx.conn, tenant_id="tenant", operation="publication.update", business_key="publication:work:ota")


@pytest.mark.parametrize("existing_work", ["other-work", None])
def test_register_replay_rejects_existing_task_with_different_original_work(scheduled, existing_work):
    scheduled.task["work_id"] = existing_work
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        schedule.register(scheduled.ctx, "publication")


@pytest.mark.parametrize("mismatch", ["source_tenant", "missing_work_id", "task_tenant", "publication_tenant"])
def test_register_replay_and_poll_reject_inconsistent_work_binding(scheduled, mismatch):
    s = scheduled
    source = s.row["content"]["publication_sources"]
    if mismatch == "missing_work_id":
        del source["work_id"]
    else:
        {"source_tenant": source, "task_tenant": s.task, "publication_tenant": s.row}[mismatch]["tenant_id"] = "other"
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        schedule.register(s.ctx, "publication")
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        worker.run_due(s.session, s.ctx.scope, "work", s.resolve, authorize=s.authorize)
    s.resolve.assert_not_called()
    assert_no_result()


@pytest.mark.parametrize("status,expected", ACTIONS)
@pytest.mark.parametrize("work", INVALID_WORK)
def test_claim_uses_formal_action_then_rejects_invalid_original_work(monkeypatch, scheduled, status, expected, work):
    s = scheduled
    s.row["status"] = status
    # load 通過，_gate 再讀時才失去原工作。能力證據拒絕不能吞掉衝突。
    schedule.works.get_work.side_effect = [s.work, work]
    worker.engine._default_capability_check.return_value = False
    action = Mock(wraps=next_action)
    monkeypatch.setattr(worker, "next_action", action)
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        worker._claim(s.ctx, "task", s.connector, s.authorize)
    action.assert_called_once()
    assert next_action(*action.call_args.args) == expected
    s.connector.ensure_capability.assert_not_called()
    s.authorize.assert_not_called()
    worker.tasks.record_attempt.assert_not_called()
    assert_no_result()


@pytest.mark.parametrize("status,action", ACTIONS)
@pytest.mark.parametrize("work", INVALID_WORK)
def test_formal_run_due_rejects_before_resolver_or_channel_io(scheduled, status, action, work):
    s = scheduled
    s.row["status"] = status
    assert next_action(s.row, "UPDATE", "ACTIVE", s.now, s.now, s.now + timedelta(days=1), False) == action
    schedule.works.get_work.return_value = work
    worker.engine._default_capability_check.return_value = False
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        worker.run_due(s.session, s.ctx.scope, "work", s.resolve, authorize=s.authorize)
    s.resolve.assert_not_called()
    s.authorize.assert_not_called()
    s.connector.ensure_capability.assert_not_called()
    worker.tasks.record_attempt.assert_not_called()
    assert_no_result()


def test_run_due_rejects_task_from_another_work_before_resolving_channel(scheduled):
    s = scheduled
    worker.engine._default_capability_check.return_value = False
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        worker.run_due(s.session, s.ctx.scope, "other-work", s.resolve, authorize=s.authorize)
    s.resolve.assert_not_called()
    assert_no_result()


@pytest.mark.parametrize("work", INVALID_WORK)
def test_order_followup_rechecks_work_before_reading_order(monkeypatch, scheduled, work):
    s = scheduled
    schedule.works.get_work.side_effect = [s.work, work]
    order = Mock(return_value={"case_id": "case", "id": "order", "quote_id": "quote"})
    monkeypatch.setattr(schedule, "order_terms", order)
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        schedule.follow_order_change(s.ctx, "task", "order", "evidence")
    order.assert_not_called()
    assert_no_result()


@pytest.mark.parametrize("work", INVALID_WORK)
def test_dispatch_rechecks_parent_in_engine_before_claim(monkeypatch, scheduled, work):
    s = scheduled
    # load、_gate 皆正常，只有統一執行層取得授權鎖後的重讀不符。
    schedule.works.get_work.side_effect = [s.work, s.work, work, s.work]
    monkeypatch.setattr(schedule.works, "check_work_fence", Mock())
    s.ctx.conn.execute.return_value.fetchone.side_effect = [(1,), ("SCHEDULED", s.now, "account", "ACTIVE",
                                                            True, None, s.now, False), (1,)]
    claim = Mock(return_value=None)
    monkeypatch.setattr(schedule.repo, "claim_publication_dispatch", claim)
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        worker._claim(s.ctx, "task", s.connector, s.authorize)
    claim.assert_not_called()
    worker.tasks.record_attempt.assert_not_called()
    assert_no_result()


@pytest.mark.parametrize("work", INVALID_WORK)
@pytest.mark.parametrize("when,status,action", [
    (when, status, action) for status, action in ACTIONS
    for when in ("after_claim", "after_reply", "transient", "during_save")
    if when != "during_save" or action != "CHECK"
])
def test_post_claim_conflict_commits_only_release(monkeypatch, scheduled, status, action, work, when):
    s = scheduled
    s.row.update(status="DISPATCHING" if action == "DISPATCH" else status, conditional=True)
    monkeypatch.setattr(schedule.repo, "get_publication", Mock(return_value=s.row))
    s.task.update(lease_holder="owner", lease_fence_token=7, lease_until=s.now + worker.LEASE)
    intent = None if action == "CHECK" else worker.DispatchIntent(
        "publication", "OTA", "account", "MOCK", s.task["business_key"], 2, s.row["revision"], tenant_id="tenant")
    # 從已提交的領取結果開始。tick、load、_owned、_gate、_perform、_save 都走正式路徑。
    claim = worker.Claim("task", "attempt", 7, action, intent, "provider-token")
    monkeypatch.setattr(worker, "_claim", Mock(return_value=claim))
    if when == "after_claim":
        schedule.works.get_work.return_value = work
    elif when == "transient":
        # I/O 前的 _gate 發現錯配，到寫回時已恢復，仍不能寫成一般渠道拒絕。
        schedule.works.get_work.side_effect = [s.work, work, s.work]

    def reply(*args):
        if when == "during_save":
            # _save 的 _owned 正常，record_connector_result 內的 _require_schedule 才讀到衝突。
            schedule.works.get_work.side_effect = [s.work, work]
        else:
            schedule.works.get_work.return_value = work
        return Succeeded("source", {}, ("channel:receipt",), s.now.isoformat(), "2")

    operations = {"DISPATCH": s.connector.submit_conditional, "CHECK": s.connector.read_channel,
                  "RECONCILE": s.connector.reconcile}
    for operation in operations.values():
        operation.side_effect = reply
    with pytest.raises(worker.PublicationError, match="^SCHEDULE_CONFLICT$"):
        worker.tick(s.session, s.ctx.scope, "task", s.connector, authorize=s.authorize)
    replied = when in ("after_reply", "during_save")
    for name, operation in operations.items():
        assert operation.call_count == int(replied and name == action)
    if action == "RECONCILE" and replied:
        assert s.connector.reconcile.call_args.args[1:3] == (s.task["business_key"], claim.token)
    worker.tasks.release_lease.assert_called_once()
    assert s.task["lease_holder"] is None and s.task["lease_until"] is None
    assert_no_result()


@pytest.mark.parametrize("action", ["DISPATCH", "CHECK", "RECONCILE"])
def test_expired_lease_remains_stale_attempt_and_writes_nothing(scheduled, action):
    s = scheduled
    claim = worker.Claim("task", "attempt", 1, action, None, None)
    s.task.update(lease_holder="owner", lease_fence_token=1, lease_until=s.now - timedelta(seconds=1))
    with pytest.raises(worker.PublicationError, match="^STALE_ATTEMPT$"):
        worker._perform(s.session, s.ctx.scope, claim, s.connector, s.authorize)
    s.connector.ensure_capability.assert_not_called()
    worker.tasks.release_lease.assert_not_called()
    assert_no_result()
