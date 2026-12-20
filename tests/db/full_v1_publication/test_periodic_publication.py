"""以正式來源、批准、ExecutionTask 及排程重啟，僅渠道和政策端點採模擬。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import Failed, Pending, SideEffectDisposition, Succeeded, SupportLevel
from db.repository import execution_repository as tasks, full_v1, publication_repository as repo
from db.repository.outbox_inbox_repository import list_outbox_events
from services.insights import InsightService
from services.publication.service import PublicationError, PublicationService
from services.publication.schedule import control, follow_order_change, prepare, register, report_manual
from services.publication.worker import run_due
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
        if self.case == "retry" and len(self.calls) == 1:
            return Failed("BUSY", "稍後", True, SideEffectDisposition.NOT_APPLIED, ("ref",), now)
        return Pending(external, "review", "審核中", ("ref",), now)

    def reconcile(self, tenant, key, token, now):
        self.calls.append(("read", key))
        return self.read_channel(tenant, "OTA", self.source, now)

    def read_channel(self, tenant, channel, external, now):
        return Succeeded(external, dict(tenant_id=tenant, channel=channel, account=self.account.account_id,
            environment="MOCK", content={"description": "人工異動" if self.case == "stale" else "新版"}, observed_sales_state="LIVE_VERIFIED"),
            ("readback",), now, "2")


@pytest.mark.parametrize("case", ["retry", "stop", "timeout", "revoked", "policy", "check", "manual", "relogin", "changed", "stale", "stop_before"])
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
        if case == "manual":
            channel.configure("publication.update", support=SupportLevel.UNSUPPORTED)
        for op in ("publication.update", "publication.read"):
            full_v1.record_capability(conn, tenant_id=tenant, descriptor=channel.describe_capability(op),
                                      contract_version="v1")
        change = dict(account=account, environment="MOCK", external_ref=source, if_match="1",
            interval_seconds=60, due_at=now.isoformat(), expires_at=(now+timedelta(hours=1)).isoformat(),
            contract_version="v1", api_product_version="mock-v1", patch={"description": "新版"},
            mode="CHECK" if case == "check" else "UPDATE", notify="EXCEPTIONS")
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
        outcome = prepare(ctx, proposal_id=proposal["id"],
            expected_revision=2, now=when, base_content={}, service_id=service_id, version=2,
            approval_id=approval, targets=[target], connectors={("OTA", account, "MOCK"): channel})
        (pid, tid), = outcome["tasks"].items()
        assert register(ctx, pid) == tid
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
    first = run()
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
        return
    assert first["status"] == ("FAILED" if case == "retry" else "PENDING")
    assert run()["status"] == first["status"] and len(channel.calls) == 1

    def due():
        with session.command(scope) as ctx:
            state, _, _ = repo.schedule_row(ctx.conn, tenant, tid)
            repo.advance_schedule(ctx.conn, tenant, tid, state, now)
            task = tasks.get_execution_task(ctx.conn, tenant_id=tenant, task_id=tid)
            tasks.update_task_status(ctx.conn, tenant_id=tenant, task_id=tid, expected_revision=task["revision"],
                                     new_status=task["status"], next_run_at=now.isoformat())

    if case in ("stop", "relogin", "stale"):
        with session.command(scope) as ctx:
            if case == "stop":
                control(ctx, tid, "STOPPED")
    else:
        due()
        assert run()["status"] == "PENDING"
    due()
    if case == "stale":
        assert run()["status"] == "PENDING" and len(channel.calls) == 2
        return
    assert run()["status"] == "LIVE"
    due()
    assert run()["status"] == "LIVE"
    assert channel.calls == [("write", key)] * (2 if case == "retry" else 1) + [
        ("read", key)]
