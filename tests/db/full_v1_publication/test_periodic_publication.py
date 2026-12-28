"""以正式來源、批准、ExecutionTask 及排程重啟，僅渠道和政策端點採模擬。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import time
from uuid import uuid4
from unittest.mock import Mock

import pytest
from psycopg.types.json import Jsonb

from db.repository import approval_repository, case_repository, work_repository

from connectors.mocks.account import MockAccount
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import Failed, Pending, SideEffectDisposition, Succeeded, SupportLevel
from db.repository import execution_repository as tasks, full_v1, publication_repository as repo
from db.repository.outbox_inbox_repository import list_outbox_events
from services.authorization.canonical_json import payload_hash
from services.authorization.repository import PostgresAuthorizationRepository
from services.insights import InsightService
from services.publication.service import PublicationError, PublicationService
from services.publication import worker as publication_worker
from services.publication.schedule import control, follow_order_change, prepare, register, report_manual
from services.publication.worker import run_due, _claim, _perform, _save
from services.publication.schedule import detail
from tests.db.full_v1_source_context.test_context import fact, install, put, stores
from tests.db.test_insight_workflow import _approval


class Channel(OtaDelayedPublicationMock):
    def __init__(self, account, case, source):
        super().__init__(account=account)
        self.case, self.source = case, source
        self.calls = []

    def submit_conditional(self, tenant, key, channel, external, etag, patch, version, now):
        assert external == self.source and etag == "1" and patch == {"description": "新版"}
        self.calls.append(("write", key))
        if self.case == "timeout":
            raise TimeoutError
        if self.case in ("retry", "retry_guard") and len(self.calls) == 1:
            return Failed("BUSY", "稍後", True, SideEffectDisposition.NOT_APPLIED, ("ref",), now)
        return Pending(external, "review", "審核中", ("ref",), now)

    def lookup_publication(self, tenant, key, now):
        assert self.calls == [("write", key)]
        return self.reconcile(tenant, key, None, now)

    def reconcile(self, tenant, key, token, now):
        self.calls.append(("read", key))
        return self.read_channel(tenant, "OTA", self.source, now)

    def read_channel(self, tenant, channel, external, now):
        result = Succeeded(external, dict(tenant_id=tenant, channel=channel, account=self.account.account_id,
            environment="MOCK", content={"description": "人工異動" if self.case in ("stale", "readonly_diff") else "新版"}, observed_sales_state="LIVE_VERIFIED"),
            ("readback",), now, "2")
        # 模擬不經 dataclass 建構驗證的外部反序列化結果。
        if self.case in ("empty", "blank", "readonly_bad"):
            object.__setattr__(result, "evidence_refs", () if self.case == "empty" else (" ",))
        if self.case == "bad_time":
            return replace(result, observed_at="invalid")
        return result


def make_due(session, scope, tenant, tid, now=None):
    with session.command(scope) as ctx:
        # 排程與 task 的到期值必須同時前移。若案例未指定時刻，從同一
        # PostgreSQL clock 取得基準，避免 Python / DB 時鐘差讓 due_channels
        # 看見到期、但領取仍把 task 視為尚未到期。
        if now is None:
            now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0] - timedelta(seconds=1)
        state, _, _ = repo.schedule_row(ctx.conn, tenant, tid)
        repo.advance_schedule(ctx.conn, tenant, tid, state, now)
        task = tasks.get_execution_task(ctx.conn, tenant_id=tenant, task_id=tid)
        tasks.update_task_status(ctx.conn, tenant_id=tenant, task_id=tid, expected_revision=task["revision"],
                                 new_status=task["status"], next_run_at=now.isoformat())

CHECKS = ("check", "check_stop", "readonly_match", "empty", "blank", "bad_time", "readonly_diff", "readonly_bad")


@pytest.mark.parametrize("case", ["retry", "stop", "timeout", "revoked", "policy", *CHECKS,
    "owner", "owner_stale", "retry_guard", "live_denied", "live_pause", "live_stop",
    "auth_ok", "auth_mismatch", "auth_hash", "auth_expired", "auth_revoked", "manual", "relogin", "changed", "stale", "stop_before"])
def test_periodic_work(stores, case):
    session, store, other = stores
    tenant, work, account = store["store"], store["work"], store["account"]
    scope = session.switch(tenant)
    now, service_id = datetime.now(timezone.utc), str(uuid4())
    with session.command(scope) as ctx:
        conn = ctx.conn
        source = put(ctx, store, [fact("舊版", service=service_id, channel="OTA", predicate="description",
            valid_from=now-timedelta(days=1), valid_to=now+timedelta(days=1))], kind="SYSTEM")
        channel = Channel(MockAccount(tenant, account, now.isoformat(), environment="test"), case, source)
        if case == "manual" or case.startswith("readonly"):
            channel.configure("publication.update", support=SupportLevel.UNSUPPORTED)
        for op in ("publication.update", "publication.read"):
            full_v1.record_capability(conn, tenant_id=tenant, descriptor=channel.describe_capability(op),
                                      contract_version="v1")
        change = dict(account=account, environment="MOCK", external_ref=source, if_match="1",
            interval_seconds=60, due_at=now.isoformat(), expires_at=(now+timedelta(hours=1)).isoformat(),
            contract_version="v1", api_product_version="mock-v1", patch={"description": "新版"},
            mode="CHECK" if case in CHECKS else "UPDATE", notify="EXCEPTIONS")
        insights = InsightService()
        proposal = insights.propose_change(conn, tenant_id=tenant, case_id=store["case"], work_id=work,
            insight_id=None, evidence_refs=[{"ref": source}], hypothesis_refs=[],
            content_diff={"channel_changes": {"OTA": change}}, cost_impact={"labor": "10"},
            shared_resource_impact={"guide": "shared"}, required_material=[])
        content = insights.approve_proposal_for_service_version(conn, tenant_id=tenant, proposal_id=proposal["id"],
            expected_revision=1, now=now.isoformat(), base_content={}, ctx=ctx, service_id=service_id,
            channels={"OTA": ["description"]})
        approval, when = _approval(conn, tenant, work, service_id, 2, content, [("OTA", account)])
        target = dict(channel="OTA", connector_account_id=account, environment="MOCK")
        repo.set_channel_access(conn, tenant_id=tenant, **target, publication_enabled=True, reason=None)
        if case.startswith("owner"):
            for actor in ("HUMAN", "AI"):
                case_repository.take_over_ownership(conn, tenant_id=tenant, case_id=store["case"],
                                                    new_owner={"actor_kind": actor})
        outcome = prepare(ctx, proposal_id=proposal["id"],
            expected_revision=2, now=when, base_content={}, service_id=service_id, version=2,
            approval_id=approval, targets=[target], connectors={("OTA", account, "MOCK"): channel})
        (pid, tid), = outcome["tasks"].items()
        assert register(ctx, pid) == tid
        if case == "owner_stale":
            case_repository.take_over_ownership(conn, tenant_id=tenant, case_id=store["case"],
                                                new_owner={"actor_kind": "HUMAN"})
        if case.startswith("auth_"):
            ref = approval
            if case == "auth_mismatch":
                ref, _ = _approval(conn, tenant, work, service_id, 2, content, [("OTHER", account)])
            auth = str(uuid4())
            expiry = now + timedelta(minutes=-1 if case == "auth_expired" else 30)
            manifest = approval_repository.get_approval_record(conn, tenant_id=tenant, approval_id=ref)["scope_manifest"]
            digest = payload_hash([dict(manifest[0], channel="OTHER")] if case == "auth_hash" else manifest)
            PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=None).put_authorization(dict(
                id=auth, work_id=dict(tenant_id=tenant, id=work), root_business_key="publish",
                capabilities=["publication.update"], resource_refs=[manifest[0]["resource_ref"]],
                approval_refs=[dict(tenant_id=tenant, id=ref)], manifest_hash=digest, policy_versions=[],
                expiry=expiry, issued_at=now-timedelta(minutes=2)))
            conn.execute("UPDATE work SET authority_context=%s WHERE tenant_id=%s AND id=%s",
                (Jsonb(dict(execution_authorization_id=dict(tenant_id=tenant, id=auth))), tenant, work))
        key = repo.get_publication(conn, tenant_id=tenant, publication_id=pid)["business_key"]
        with pytest.raises(PublicationError, match="CONDITIONAL_DISPATCH_REQUIRED"):
            PublicationService(ctx).record_connector_result(conn, tenant_id=tenant, publication_id=pid,
                expected_revision=1, result=channel.read_channel(tenant, "OTA", source, when), now=when)
        assert follow_order_change(ctx, tid, store["order"], "ref")["purpose"] == "order_terms"
        follow_order_change(ctx, tid, store["order"], "ref")
        notice, = list_outbox_events(conn, tenant_id=tenant, aggregate_type="publication_schedule", aggregate_id=tid)
        assert notice["event_type"] == "publication.order_change" and notice["payload"]["work_sequence"] > 0
        with pytest.raises(PermissionError):
            follow_order_change(ctx, tid, other["order"], "ref")
        control(ctx, tid, "PAUSED")

    def run():
        return run_due(session, scope, work, lambda *args: channel,
                       authorize=lambda *args: case != "policy")["items"][0]

    assert run()["control"] == "PAUSED" and not channel.calls
    if case == "relogin":
        scope = session.switch(tenant)
    with session.command(scope) as ctx:
        if case == "stop_before":
            control(ctx, tid, "STOPPED")
            with pytest.raises(PublicationError, match="INVALID_SCHEDULE_TRANSITION"):
                control(ctx, tid, "ACTIVE")
        else:
            control(ctx, tid, "ACTIVE")
        if case == "manual":
            view = report_manual(ctx, tid, "merchant:reported")
            assert view["state"] == "AWAITING_VERIFICATION" and view["copy"] == {"description": "新版"}
        if case == "changed":
            put(ctx, store, [fact("新來源", service=service_id, channel="OTA", predicate="description",
                valid_from=now-timedelta(days=1), valid_to=now+timedelta(days=1))], kind="SYSTEM", key=source, rev=2)
        if case == "revoked":
            repo.set_channel_access(ctx.conn, tenant_id=tenant, **target, publication_enabled=False, reason="撤回")
        if case == "auth_revoked":
            approval_repository.revoke_approval(ctx.conn, tenant_id=tenant, revocation_id=str(uuid4()),
                approval_id=approval, revoked_by={"actor_kind": "HUMAN_MERCHANT", "actor_id": "merchant"},
                reason="撤回", effective_at=when)
        if case.startswith("readonly"):
            pending = detail(ctx, tid)
            assert pending["state"] == "AWAITING_VERIFICATION" and "copy" not in pending

    def reject_after_claim(command=None):
        with session.command(scope) as ctx:
            claim = _claim(ctx, tid, channel, lambda *args: True)
            assert claim
        if command:
            with session.command(scope) as ctx:
                control(ctx, tid, command)
        result = _perform(session, scope, claim, channel, lambda *args: False)
        assert result.code == "PUBLICATION_GUARD_REJECTED"
        with session.command(scope) as ctx:
            _save(ctx, claim, result)
            return detail(ctx, tid)

    if case == "check_stop":
        view = reject_after_claim("STOPPED")
        assert view["state"] == "STOPPED" and view["schedule_state"] == "CANCELLED"
        assert view["reason"] == "SCHEDULE_INACTIVE" and not channel.calls
        return
    first = run()
    if case == "readonly_match":
        assert first["state"] == "MATCH" and first["readback"]["ref"] == source
        assert "copy" not in first and first["report"] is None and not channel.calls
        return
    if case in ("owner", "auth_ok"):
        assert first["status"] == "PENDING" and channel.calls == [("write", key)]
        return
    if case.startswith("auth_") or case == "owner_stale":
        reason = "OWNER_REVISION_STALE" if case == "owner_stale" else "EXECUTION_AUTHORIZATION_INVALID"
        assert first["last"]["reason"] == reason and not channel.calls
        return
    if case in CHECKS and case != "check":
        assert first["state"] == ("DIFFERENT" if case == "readonly_diff" else "UNVERIFIED")
        assert not first["readback"] and first["schedule_state"] == "SCHEDULED"
        with session.command(scope) as ctx:
            task = tasks.get_execution_task(ctx.conn, tenant_id=tenant, task_id=tid)
            assert not task["lease_holder"] and task["status"] != "DONE"
            assert not any(e["task_id"] == tid for e in work_repository.list_completion_evidence(
                ctx.conn, tenant_id=tenant, work_id=work))
        return

    def due():
        make_due(session, scope, tenant, tid, now)

    if case == "retry_guard":
        assert first["status"] == "FAILED" and first["submitted_version"] == 2
        due()
        assert reject_after_claim()["status"] == "BLOCKED"
        due()
        assert run()["status"] == "PENDING" and channel.calls == [("write", key)] * 2
        return
    if case == "manual":
        assert first["report"]["ref"] == "merchant:reported" and first["readback"]["ref"] == source
        assert first["status"] == "BLOCKED" and first["state"] == "VERIFIED" and not channel.calls
        return
    if case == "stop_before":
        assert first["state"] == "STOPPED" and not channel.calls
        return
    if case in ("revoked", "policy", "changed"):
        assert first["status"] == "BLOCKED" and not channel.calls
        return
    if case == "check":
        assert first["state"] == "MATCH" and not channel.calls
        return
    if case in ("timeout", "retry"):
        assert first["submitted_version"] == 2
        with session.command(scope) as ctx:
            notices = list_outbox_events(ctx.conn, tenant_id=tenant, aggregate_type="publication_schedule",
                                         aggregate_id=tid)
            assert [n["event_type"] for n in notices] == ["publication.order_change", "publication.exception"]
    if case == "timeout":
        assert first["status"] == "UNKNOWN" and len(channel.calls) == 1
        due()
        assert run()["status"] == "LIVE" and channel.calls == [("write", key), ("read", key)]
        return
    assert first["status"] == ("FAILED" if case == "retry" else "PENDING")
    assert run()["status"] == first["status"] and len(channel.calls) == 1

    if case == "stop":
        with session.command(scope) as ctx:
            control(ctx, tid, "STOPPED")
    if case == "retry":
        due()
        assert run()["status"] == "PENDING"
    due()
    if case == "stale":
        assert run()["status"] == "PENDING" and len(channel.calls) == 2
        return
    assert run()["status"] == "LIVE"
    due()
    if case.startswith("live_"):
        command = {"live_pause": "PAUSED", "live_stop": "STOPPED"}.get(case)
        view = reject_after_claim(command)
        assert view["state"] == "LIVE" and not view["last"].get("check")
        assert view["reason"] == ("SCHEDULE_INACTIVE" if command else "POLICY_DENIED")
        with session.command(scope) as ctx:
            notices = list_outbox_events(ctx.conn, tenant_id=tenant, aggregate_type="publication_schedule",
                                         aggregate_id=tid)
            assert [n["event_type"] for n in notices] == ["publication.order_change"]
        return
    assert run()["status"] == "LIVE"
    assert channel.calls == [("write", key)] * (2 if case == "retry" else 1) + [
        ("read", key)]


class ImmediateChannel(Channel):
    def submit_conditional(self, tenant, key, channel, external, etag, patch, version, now):
        result = super().submit_conditional(tenant, key, channel, external, etag, patch, version, now)
        if isinstance(result, Failed):
            return result
        return self.read_channel(tenant, channel, external, now)


class ReconcileOnlyChannel(Channel):
    """允許 Work 恢復後首次以原鍵查回，因為此前可能尚未寫入。"""
    def lookup_publication(self, tenant, key, now):
        return self.reconcile(tenant, key, None, now)


def _approved_channel(ctx, store, adapter, case="ok"):
    tenant, work, account = store["store"], store["work"], store["account"]
    now, service_id = datetime.now(timezone.utc), str(uuid4())
    source = put(ctx, store, [fact("舊版", service=service_id, channel="OTA", predicate="description",
        valid_from=now-timedelta(days=1), valid_to=now+timedelta(days=1))], kind="SYSTEM")
    channel = adapter(MockAccount(tenant, account, now.isoformat(), environment="test"),
                      case, source)
    for operation in ("publication.update", "publication.read"):
        full_v1.record_capability(ctx.conn, tenant_id=tenant, descriptor=channel.describe_capability(operation),
                                  contract_version="v1")
    change = dict(account=account, environment="MOCK", external_ref=source, if_match="1",
        interval_seconds=60, due_at=now.isoformat(), expires_at=(now+timedelta(hours=1)).isoformat(),
        contract_version="v1", api_product_version="mock-v1", patch={"description": "新版"},
        mode="UPDATE", notify="EXCEPTIONS")
    proposal = InsightService().propose_change(ctx.conn, tenant_id=tenant, case_id=store["case"], work_id=work,
        insight_id=None, evidence_refs=[{"ref": source}], hypothesis_refs=[],
        content_diff={"channel_changes": {"OTA": change}}, cost_impact={"labor": "10"},
        shared_resource_impact={"guide": "shared"}, required_material=[])
    content = InsightService().approve_proposal_for_service_version(ctx.conn, tenant_id=tenant,
        proposal_id=proposal["id"], expected_revision=1, now=now.isoformat(), base_content={}, ctx=ctx,
        service_id=service_id, channels={"OTA": ["description"]})
    approval, when = _approval(ctx.conn, tenant, work, service_id, 2, content, [("OTA", account)])
    target = dict(channel="OTA", connector_account_id=account, environment="MOCK")
    repo.set_channel_access(ctx.conn, tenant_id=tenant, **target, publication_enabled=True, reason=None)
    command = dict(proposal_id=proposal["id"], expected_revision=2, now=when, base_content={},
                   service_id=service_id, version=2, approval_id=approval, targets=[target],
                   connectors={("OTA", account, "MOCK"): channel})
    return channel, command


def _publication_state(conn, tenant):
    """只讀正式資料表，包含一般渠道觀測、完成證據，以及提交領取時已存在的 attempt。"""
    return tuple(conn.execute(query, (tenant,)).fetchall() for query in (
        "SELECT * FROM change_proposal WHERE tenant_id=%s ORDER BY id",
        "SELECT * FROM service_version WHERE tenant_id=%s ORDER BY id",
        "SELECT * FROM channel_publication WHERE tenant_id=%s ORDER BY id",
        "SELECT * FROM operation_schedule WHERE tenant_id=%s ORDER BY task_id",
        "SELECT * FROM execution_attempt WHERE tenant_id=%s ORDER BY id",
        "SELECT * FROM execution_attempt_observation WHERE tenant_id=%s ORDER BY attempt_id,sequence",
        "SELECT * FROM completion_evidence WHERE tenant_id=%s ORDER BY id",
        "SELECT * FROM work_event WHERE tenant_id=%s ORDER BY work_id,sequence",
        "SELECT * FROM outbox_event WHERE tenant_id=%s ORDER BY id",
    ))


def _invalid_work(store, other, kind):
    return {"missing": None,
            "cross_tenant": {"tenant_id": other["store"], "id": store["work"]},
            "wrong_id": {"tenant_id": store["store"], "id": other["work"]}}[kind]


@pytest.mark.parametrize("invalid_kind", ["missing", "cross_tenant", "wrong_id"])
def test_prepare_rolls_back_version_and_proposal_if_register_rejects_work(stores, monkeypatch, invalid_kind):
    session, store, other = stores
    tenant = store["store"]
    with session.command(session.switch(tenant)) as ctx:
        channel, command = _approved_channel(ctx, store, ImmediateChannel)
        before = _publication_state(ctx.conn, tenant)
        tasks_before = tasks.list_tasks_for_work(ctx.conn, tenant_id=tenant, work_id=store["work"])
        with monkeypatch.context() as patch:
            lookup = Mock(return_value=_invalid_work(store, other, invalid_kind))
            patch.setattr(work_repository, "get_work", lookup)
            # prepare 已寫入版本、渠道和提案，再由 register 拒絕，必須整筆回滾。
            with pytest.raises(PublicationError, match="^SCHEDULE_CONFLICT$"):
                prepare(ctx, **command)
            lookup.assert_called_with(ctx.conn, tenant_id=tenant, work_id=store["work"])
        assert _publication_state(ctx.conn, tenant) == before
        assert tasks.list_tasks_for_work(ctx.conn, tenant_id=tenant, work_id=store["work"]) == tasks_before
        assert not channel.calls
        (publication_id, task_id), = prepare(ctx, **command)["tasks"].items()
        assert register(ctx, publication_id) == task_id


@pytest.mark.parametrize("stage, expected_action", [
    ("NOT_STARTED", "DISPATCH"), ("LIVE", "CHECK"), ("UNKNOWN", "RECONCILE"),
])
@pytest.mark.parametrize("invalid_kind", ["missing", "cross_tenant", "wrong_id"])
def test_run_due_rolls_back_original_work_conflict_then_resumes_with_same_task_and_key(
        stores, monkeypatch, invalid_kind, stage, expected_action):
    """正式 schema/repository 下，只有 Work 讀取邊界注入衝突。"""
    session, store, other = stores
    tenant, work = store["store"], store["work"]
    scope = session.switch(tenant)
    with session.command(scope) as ctx:
        if stage == "UNKNOWN":
            channel, command = _approved_channel(ctx, store, Channel, "timeout")
        else:
            channel, command = _approved_channel(ctx, store, ImmediateChannel)
        (publication_id, task_id), = prepare(ctx, **command)["tasks"].items()
        assert register(ctx, publication_id) == task_id
        business_key = tasks.get_execution_task(ctx.conn, tenant_id=tenant, task_id=task_id)["business_key"]

    if stage != "NOT_STARTED":
        run_due(session, scope, work, lambda *_: channel, authorize=lambda *_: True)
        make_due(session, scope, tenant, task_id)
    calls_before_conflict = list(channel.calls)
    # Channel.calls 記錄送出與原鍵查回，CHECK 的獨立渠道讀取也要觀察。
    read = Mock(wraps=channel.read_channel)
    monkeypatch.setattr(channel, "read_channel", read)

    def snapshot():
        with session.command(scope) as ctx:
            task = tasks.get_execution_task(ctx.conn, tenant_id=tenant, task_id=task_id)
            return task, _publication_state(ctx.conn, tenant)

    before = snapshot()
    formal_action = publication_worker.next_action
    action = Mock(wraps=formal_action)
    monkeypatch.setattr(publication_worker, "next_action", action)
    resolver, authorize = Mock(return_value=channel), Mock(return_value=True)
    with monkeypatch.context() as patch:
        patch.setattr(work_repository, "get_work", Mock(return_value=_invalid_work(store, other, invalid_kind)))
        with pytest.raises(PublicationError, match="^SCHEDULE_CONFLICT$"):
            with session.command(scope) as ctx:
                register(ctx, publication_id)
        with pytest.raises(PublicationError, match="^SCHEDULE_CONFLICT$"):
            publication_worker.tick(session, scope, task_id, channel, authorize=authorize)
        with pytest.raises(PublicationError, match="^SCHEDULE_CONFLICT$"):
            run_due(session, scope, work, resolver, authorize=authorize)
    assert snapshot() == before
    action.assert_not_called()
    resolver.assert_not_called()
    authorize.assert_not_called()
    read.assert_not_called()
    assert channel.calls == calls_before_conflict

    resumed = run_due(session, scope, work, resolver, authorize=authorize)
    assert resumed["items"][0]["task_id"] == task_id
    action.assert_called_once()
    assert formal_action(*action.call_args.args) == expected_action
    read.assert_called_once()
    if stage == "NOT_STARTED":
        assert channel.calls == calls_before_conflict + [("write", business_key)]
    elif stage == "LIVE":
        assert channel.calls == calls_before_conflict
    else:
        assert channel.calls == calls_before_conflict + [("read", business_key)]


@pytest.mark.parametrize("injection", ["after_claim", "after_reply", "during_save"])
def test_post_claim_work_conflict_commits_lease_release_without_mutating_publication_state(stores, monkeypatch, injection):
    """TX2 衝突先提交 release，detail 的 reload 不得把它回滾。"""
    session, store, _ = stores
    tenant, work = store["store"], store["work"]
    scope = session.switch(tenant)
    with session.command(scope) as ctx:
        channel, command = _approved_channel(ctx, store, ReconcileOnlyChannel)
        (publication_id, task_id), = prepare(ctx, **command)["tasks"].items()
        assert register(ctx, publication_id) == task_id
        business_key = tasks.get_execution_task(ctx.conn, tenant_id=tenant, task_id=task_id)["business_key"]

    expected = None
    reads_before_conflict = None
    original_get_work, original_record = work_repository.get_work, tasks.record_attempt

    def get_work(conn, *, tenant_id, work_id):
        nonlocal reads_before_conflict
        if reads_before_conflict is not None:
            if reads_before_conflict == 0:
                return None
            reads_before_conflict -= 1
        return original_get_work(conn, tenant_id=tenant_id, work_id=work_id)

    def record_attempt(conn, **kwargs):
        nonlocal expected, reads_before_conflict
        result = original_record(conn, **kwargs)
        expected = _publication_state(conn, tenant)
        if injection == "after_claim":
            reads_before_conflict = 0
        return result

    def reply_then_remove(*args):
        nonlocal reads_before_conflict
        result = submit(*args)
        # during_save 讓 _owned 通過，只在 _require_schedule 再讀時注入缺失。
        reads_before_conflict = 1 if injection == "during_save" else 0
        return result

    submit = channel.submit_conditional
    with monkeypatch.context() as patch:
        patch.setattr(work_repository, "get_work", get_work)
        patch.setattr(tasks, "record_attempt", record_attempt)
        if injection != "after_claim":
            patch.setattr(channel, "submit_conditional", reply_then_remove)
        with pytest.raises(PublicationError, match="^SCHEDULE_CONFLICT$"):
            run_due(session, scope, work, lambda *_: channel, authorize=lambda *_: True)
    with session.command(scope) as ctx:
        task = tasks.get_execution_task(ctx.conn, tenant_id=tenant, task_id=task_id)
        assert _publication_state(ctx.conn, tenant) == expected
        assert task["lease_holder"] is None and task["lease_until"] is None

    # 首次領取保留正式五分鐘租約。釋放後才縮短復原時窗，讓資料庫的
    # updated_at 自然超過查回門檻，不受原先 100ms 內必須完成派送的限制。
    monkeypatch.setattr(publication_worker, "LEASE", timedelta(seconds=1))
    time.sleep(1.1)
    make_due(session, scope, tenant, task_id)
    resumed = run_due(session, scope, work, lambda *_: channel, authorize=lambda *_: True)
    assert resumed["items"][0]["task_id"] == task_id
    assert channel.calls == (([] if injection == "after_claim" else [("write", business_key)]) + [("read", business_key)])


def test_five_channels_resume_only_two_failed(stores):
    session, store, _ = stores
    tenant, work = store["store"], store["work"]
    scope = session.switch(tenant)
    now, service = datetime.now(timezone.utc), str(uuid4())
    adapters, changes, targets = {}, {}, []
    with session.command(scope) as ctx:
        conn = ctx.conn
        for i in range(5):
            name, account = f"CHANNEL_{i}", str(uuid4())
            conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,%s)",
                         (tenant, account, store["source"], name))
            source = put(ctx, dict(store, account=account), [fact("原版", service=service, channel=name,
                predicate="description", valid_from=now-timedelta(days=1), valid_to=now+timedelta(days=1))],
                kind="SYSTEM")
            adapter = ImmediateChannel(MockAccount(tenant, account, now.isoformat(), environment="test"),
                                       "retry" if i >= 3 else "ok", source)
            adapters[name, account, "MOCK"] = adapter
            for op in ("publication.update", "publication.read"):
                full_v1.record_capability(conn, tenant_id=tenant, descriptor=adapter.describe_capability(op),
                                          contract_version="v1")
            changes[name] = dict(account=account, environment="MOCK", external_ref=source, if_match="1",
                interval_seconds=3600, due_at=now.isoformat(), expires_at=(now+timedelta(hours=2)).isoformat(),
                contract_version="v1", api_product_version="mock-v1", patch={"description": "新版"},
                mode="UPDATE", notify="EXCEPTIONS")
            targets.append(dict(channel=name, connector_account_id=account, environment="MOCK"))
            repo.set_channel_access(conn, tenant_id=tenant, **targets[-1], publication_enabled=True, reason=None)
        insights = InsightService()
        proposal = insights.propose_change(conn, tenant_id=tenant, case_id=store["case"], work_id=work,
            insight_id=None, evidence_refs=[{"ref": c["external_ref"]} for c in changes.values()], hypothesis_refs=[],
            content_diff={"channel_changes": changes}, cost_impact={"labor": "10"},
            shared_resource_impact={"guide": "shared"}, required_material=[])
        content = insights.approve_proposal_for_service_version(conn, tenant_id=tenant, proposal_id=proposal["id"],
            expected_revision=1, now=now.isoformat(), base_content={}, ctx=ctx, service_id=service,
            channels={name: ["description"] for name in changes})
        approval, when = _approval(conn, tenant, work, service, 2, content,
                                   [(name, account) for name, account, _ in adapters])
        prepare(ctx, proposal_id=proposal["id"], expected_revision=2, now=when, base_content={},
                service_id=service, version=2, approval_id=approval, targets=targets, connectors=adapters)

    def run():
        return run_due(session, scope, work, lambda tenant_id, *binding: adapters[binding],
                       authorize=lambda *args: True)

    first = run()
    assert first["status"] == "PARTIAL" and first["completed"] == 3
    assert sorted(item["status"] for item in first["items"]) == ["FAILED"]*2 + ["LIVE"]*3
    for item in first["items"]:
        if item["status"] == "FAILED":
            make_due(session, scope, tenant, item["task_id"], now)
    assert run()["completed"] == 5
    for adapter in adapters.values():
        assert adapter.calls == [("write", adapter.calls[0][1])] * (2 if adapter.case == "retry" else 1)
