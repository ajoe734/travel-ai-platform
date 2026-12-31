"""受管 WSGI、正式角色/RLS、跨連線交易。外部供應商與登入均為測試替身。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import (
    billing_repository, db, execution_repository as tasks, full_v1, publication_repository, work_repository,
)
from db.repository.approval_repository import revoke_approval
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.threads import ThreadRuntime, create_application
from services.delivery.orders import CONTRACT, Notice
from services.delivery.policy_events import append_policy_event
from services.fulfillment.service import FulfillmentService
from services.onboarding.service import Onboarding
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_managed_booking import _prepare_approved_pair
from tests.db.full_v1_application.test_managed_refund_http import _setup_two_refund_cases
from tests.db.full_v1_application.test_merchant_settings import (
    admin_scalar, command_lock_key, run_concurrent_same_key, run_under_lock_wait,
)
from tests.db.full_v1_execution._helpers import make_mock_connector
from tests.db.full_v1_organization.test_lifecycle import issue_ticket, stores
from tests.db.full_v1_source_context.test_context import install

__all__ = ("install", "stores")
PATH = "/v1/support"


def uid():
    return str(uuid4())


def detail(app, task_id, token="north"):
    return _call(app, PATH + "?task_id=" + task_id, token)


def post(app, task, *, action="reconcile", token="north", key="recover"):
    return _call(app, PATH + "/" + action, token, method="POST",
                 body=dict(task_id=task["id"], expected_revision=task["revision"]),
                 headers={"HTTP_IDEMPOTENCY_KEY": key})


def due(repo, tenant, work, operation):
    with repo.short_tx(tenant) as tx:
        task, = [t for t in tasks.list_tasks_for_work(tx, tenant_id=tenant, work_id=work)
                 if t["operation"] == operation and t["kind"] == "ACTION"]
        if task["next_run_at"]:
            now, = tx.execute("SELECT clock_timestamp()").fetchone()
            tasks.update_task_status(tx, tenant_id=tenant, task_id=task["id"], expected_revision=task["revision"],
                                     new_status=task["status"], next_run_at=(now - timedelta(seconds=1)).isoformat())
        return tasks.get_execution_task(tx, tenant_id=tenant, task_id=task["id"])


@pytest.mark.parametrize("state", ("valid", "revoked", "expired"))
def test_inspect_only_the_approved_connection_once(stores, app_database_url, state):
    manager, north, south, login = stores
    scope = manager.switch(north["store"])
    with manager.command(scope) as ctx:
        ticket = issue_ticket(ctx, north, login, uid(), seconds=2 if state == "expired" else 3600)
        approval = ticket["approval_id"]
        if state == "revoked":
            revoke_approval(ctx.conn, tenant_id=ctx.tenant, revocation_id=uid(), approval_id=approval,
                            reason="停止查核", revoked_by=dict(actor_kind="EMPLOYEE", actor_id=ctx.actor),
                            effective_at=datetime.now(timezone.utc).isoformat())
        if state == "expired":
            ctx.conn.execute("SELECT pg_sleep(2.1)")
    actor = ticket["actor_id"]
    user = AuthenticatedContext(north["store"], dict(actor_kind="EMPLOYEE", actor_id=actor),
                                "SUPPORT", frozenset({"support.inspect"}), session_id=uid())
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    app = create_application(
        environment="MOCK", sessions=StaticSessionResolver(dict(north=user, south=replace(user, tenant_id=south["store"]))),
        threads=ThreadRuntime(repo._connection_factory, lambda *_: False, "MOCK"), repository=repo,
        connector=OtaDelayedPublicationMock(), onboarding=Onboarding(connectors={}), organization_id=manager.org)
    args = dict(method="POST", body=dict(approval_id=approval))
    route = PATH + "/inspect"
    assert _call(app, PATH, "north")[0] == _call(app, PATH + "/resend", "north", **args)[0] == 403
    assert _call(app, route, "south", **args)[0] == 403
    assert _call(app, route, "north", method="POST", body=dict(approval_id=approval, task_id=uid()))[0] == 400
    if state == "valid":
        assert _call(app, route, "north", **args) == (200, dict(channel="OTA", checked_at=None))
    assert _call(app, route, "north", **args)[0] == 403
    with manager.command(scope) as ctx:
        audit = ctx.conn.execute("SELECT action FROM scope_event WHERE subject=%s ORDER BY seq", (approval,)).fetchall()
        expected = ["AUTHORIZE", "ENTER", "INSPECT", "EXIT"] if state == "valid" else ["AUTHORIZE"]
        assert [row[0] for row in audit] == expected


def test_refund_keeps_original_payment_reserved_and_rechecks_source(conn, stores, app_database_url):
    manager, north, south, _ = stores
    tenant, _, item, other, revoked, paused, rebuild = _setup_two_refund_cases(
        conn, manager, north, south, app_database_url)
    old = rebuild()
    repo, work, source = old._refunds.repository, item["loc"]["work"], item["source"]
    app = create_application(
        repository=repo, sessions=old._sessions, threads=old._threads, environment="MOCK",
        connector=OtaDelayedPublicationMock(), organization_id=manager.org, onboarding=Onboarding(connectors={}),
        refund_source=old._refunds.source, traveler_binding=old._traveler_work.binding)
    source.replies = ["TIMEOUT", "PENDING", "SUCCEEDED"]
    other["source"].replies = ["SUCCEEDED"]
    assert app.run_worker("Bearer merchant", "refund") == 2
    task = due(repo, tenant, work, "aftercare.refund")
    assert task["status"] == "UNKNOWN"
    # 兩案派送時各自重驗原旅客。失聯後只查原付款，不再借用旅客同意發起新退款。
    item["link"], source.merchant = None, None
    assert detail(app, task["id"], "foreign")[0] == post(app, task, token="foreign")[0] == 404
    revoked.add(work)
    assert detail(app, task["id"], "merchant")[0] == post(app, task, token="merchant")[0] == 403
    assert all(row["work_id"] != work for row in _call(app, PATH, "merchant")[1]["items"])
    revoked.clear()
    paused.add(work)
    status, missing = detail(app, task["id"], "merchant")
    assert status == 200 and missing["source"]["account_id"] == source.connector and not missing["available_actions"]
    assert post(app, task, token="merchant")[0] == 422
    paused.clear()
    assert source.calls == [("submit", task["business_key"])]
    status, result = post(app, task, token="merchant")
    assert status == 200 and result["status"] == "WAITING" and not result["available_actions"], result
    assert [row["attempt_kind"] for row in result["attempts"]] == ["DISPATCH", "RECONCILE"]
    assert post(app, task, token="merchant") == (status, result)
    assert post(app, task, token="merchant", key="stale")[0] == 409
    paused.add(work)
    assert post(app, task, token="merchant")[0] == 422
    assert source.calls == [("submit", task["business_key"]), ("lookup", task["business_key"])]
    with repo.short_tx(tenant) as tx:
        assert tx.execute("""SELECT p.refunded_amount_minor_units,p.reserved_amount_minor_units,r.state,r.business_key
            FROM payment p JOIN refund r ON (r.tenant_id,r.payment_id)=(p.tenant_id,p.id)
            WHERE p.tenant_id=%s AND p.id=%s""", (tenant, item["payment"]["id"])).fetchall() == [
                (0, 1800, "PENDING", task["business_key"])]


def booking(stores, conn, url, *, notice=None):
    manager, north, south, _ = stores
    tenant, merchant, repo, old, bindings, records = _prepare_approved_pair(conn, manager, north, url)
    item = records[0]
    sessions = StaticSessionResolver(dict(north=merchant, south=replace(merchant, tenant_id=south["store"])),
                                     clock=lambda: "2000-01-01T00:00:00Z")

    def resolve(tx, tenant_id, work, product):
        route = old._booking.source(tx, tenant_id, work, product)
        return replace(route, delivery=notice) if work == item["work_id"] else route

    app = create_application(
        repository=repo, sessions=sessions, threads=old._threads, environment="MOCK",
        connector=OtaDelayedPublicationMock(), organization_id=manager.org, onboarding=Onboarding(connectors={}),
        booking_source=resolve, traveler_binding=lambda _c, _ctx, work, *, purpose: bindings.get(work))
    return tenant, repo, app, item


def test_booking_only_looks_up_the_original_key_and_reads_its_own_fees(conn, stores, app_database_url):
    tenant, repo, app, item = booking(stores, conn, app_database_url)
    work, connector = item["work_id"], item["route"].connector
    original = connector.create_booking

    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise TimeoutError

    connector.create_booking = Mock(side_effect=lost)
    connector.lookup_booking = Mock(wraps=connector.lookup_booking)
    assert app.run_worker("Bearer north", "booking") == 2
    status, early = detail(app, item["task_id"])
    assert status == 200 and early["status"] == "UNKNOWN" and not early["available_actions"]
    task = due(repo, tenant, work, "booking.create")
    assert post(app, task, token="south")[0] == 404
    assert post(app, task, action="resend")[0] == 409
    status, result = post(app, task)
    assert status == 200 and result["status"] == "DONE", result
    assert [a["attempt_kind"] for a in result["attempts"]] == ["DISPATCH", "RECONCILE"]
    fee = uid()
    with repo.short_tx(tenant) as tx:
        billing_repository.record_business_fee(tx, tenant_id=tenant, fee_id=fee, contract_version_id=stores[1]["contract"],
            business_key="result:WORK_COMPLETED:" + work, request_hash="a" * 64, usage_kind="WORK_COMPLETED",
            usage_quantity=1, unit="work", amount_minor_units=9007199254740993, currency="TWD",
            currency_scale_ref="iso4217-TWD", occurred_at=datetime.now(timezone.utc).isoformat(), evidence={"ref": work})
    expected = [dict(id=fee, amount_minor_units="9007199254740993", currency="TWD",
                     usage_kind="WORK_COMPLETED", currency_scale_ref="iso4217-TWD")]
    assert post(app, task) == detail(app, task["id"]) == (200, dict(result, fees=expected))
    connector.create_booking.assert_called_once()
    connector.lookup_booking.assert_called_once_with(tenant, task["business_key"])


def failed_notice(stores, conn, url, *, unknown=False):
    manager, north, _, _ = stores
    account = north["account"]
    source = dict(connector_account_id=account, environment="MOCK", producer="notify-channel")
    sender = Mock()
    sender.authorize.return_value = True
    sender.plan.return_value = [Notice("VOUCHER", "contact", **source, voucher_ref="ticket@7", required=True)]
    sender.send.side_effect = [
        TimeoutError() if unknown else dict(kind="FAILED", source=source, source_event_id="first"),
        dict(kind="ACCEPTED", source=source, source_event_id="resend")]
    tenant, repo, app, item = booking(stores, conn, url, notice=sender)
    work = item["work_id"]
    with repo.short_tx(tenant) as tx:
        mock = make_mock_connector(tenant, account, datetime.now(timezone.utc).isoformat(), contract_version=CONTRACT)
        descriptor = replace(mock.describe_capability("publication.update"), capability_key="notification.send")
        full_v1.record_capability(tx, tenant_id=tenant, descriptor=descriptor, contract_version=CONTRACT)
        subject = work_repository.get_work(tx, tenant_id=tenant, work_id=work)["principal"]["actor_id"]
        for kind, purpose in (("ACTIVE", None), ("GRANTED", "SERVICE")):
            append_policy_event(tx, tenant_id=tenant, subject_id=subject, channel_id="contact",
                                event_type=kind, purpose=purpose, resource_revision=1,
                                expires_at="2099-01-01T00:00:00Z", **source)
    assert app.run_worker("Bearer north", "booking") == 2
    note = due(repo, tenant, work, "notification.send")
    service = FulfillmentService(item["route"].connector, delivery=sender, worker_actor_id=manager.actor,
                                 worker_connection_factory=repo._connection_factory)
    service.send_notification(tenant_id=tenant, work_id=work, notification_id=note["request_snapshot"]["notification_id"])
    task = due(repo, tenant, work, "notification.send")
    assert task["status"] == ("UNKNOWN" if unknown else "FAILED")
    sender.send.assert_called_once()
    return app, repo, task, sender


def test_unknown_notification_reconciles_without_send(conn, stores, app_database_url):
    app, _, task, sender = failed_notice(stores, conn, app_database_url, unknown=True)
    assert post(app, task, action="resend")[0] == 409
    status, result = post(app, task)
    assert status == 200 and result["status"] == "UNKNOWN" and result["available_actions"] == ["reconcile"]
    assert post(app, task) == (status, result)
    sender.send.assert_called_once()


@pytest.mark.parametrize("mode", ("revoked", "expiry", "concurrent"))
def test_only_one_failed_notice_resend_after_wait(conn, stores, app_database_url, admin_database_url, mode):
    app, repo, task, sender = failed_notice(stores, conn, app_database_url)
    tenant, actor = task["tenant_id"], stores[0].actor
    assert detail(app, task["id"])[1]["available_actions"] == ["resend"]
    assert post(app, task, action="resend", token="south")[0] == 404
    lock = command_lock_key(tenant, actor, "support", "resend", "recover")

    def send():
        return post(app, task, action="resend")

    if mode == "concurrent":
        responses = run_concurrent_same_key(admin_database_url, lock, send, send)
        assert sorted(r[0] for r in responses) in ([200, 200], [200, 409]), responses
        status, current = send()
        assert status == 200 and current["status"] == "WAITING" and current["available_actions"] == ["reconcile"]
        assert post(app, task, action="resend", key="other")[0] == 409
        first, second = [c.kwargs for c in sender.send.call_args_list]
        assert first["attempt_id"] != second["attempt_id"]
        for call in (first, second):
            assert call["business_key"] == task["business_key"] and call["snapshot"] == task["request_snapshot"]
        with repo.short_tx(tenant) as tx:
            assert tx.execute("""SELECT t.operation,count(*) FROM execution_task t JOIN execution_attempt a
                ON (a.tenant_id,a.task_id)=(t.tenant_id,t.id) WHERE t.tenant_id=%s AND t.work_id=%s
                GROUP BY t.operation ORDER BY t.operation""", (tenant, task["work_id"])).fetchall() == [
                    ("booking.create", 1), ("notification.send", 2)]
            assert work_repository.get_work(tx, tenant_id=tenant, work_id=task["work_id"])["status"] == "VERIFYING"
    else:
        deadline = (admin_scalar(admin_database_url, "SELECT clock_timestamp()") + timedelta(seconds=4)).isoformat()
        if mode == "expiry":
            session = app._sessions._sessions["north"]
            app._sessions._sessions["north"] = replace(session, expires_at=deadline)
        status, _ = run_under_lock_wait(admin_database_url, lock, send, mode=mode, tenant_id=tenant,
                                        actor_id=actor, deadline=deadline)
        assert status == 403
        sender.send.assert_called_once()
    expected = int(mode == "concurrent")
    assert admin_scalar(admin_database_url, """SELECT count(*) FROM scope_event
        WHERE tenant_id=%s AND subject=%s AND action='RECOVERY_REQUESTED'""", (tenant, task["id"])) == expected
    assert admin_scalar(admin_database_url, """SELECT count(*) FROM idempotency_key_record
        WHERE tenant_id=%s AND actor_id=%s AND operation='store.support.resend'""", (tenant, actor)) == expected


@pytest.mark.parametrize("scheduled", (False, True))
def test_publication_read_uses_the_durable_action_and_original_account(stores, app_database_url, scheduled):
    from services.application.store_selection import StoreSelection
    from tests.db.full_v1_execution._helpers import create_store_case
    from tests.db.full_v1_execution.test_inbox_schedule_and_obligations import _create_approved_publication_work
    from tests.db.full_v1_publication.test_periodic_publication import make_due
    from tests.db.full_v1_recovery.test_publication_worker_restore import _prepare
    from tests.full_v1.application.test_merchant_connection import policies

    manager, north, _, _ = stores
    tenant, account = north["store"], north["account"]
    scope = manager.switch(tenant)
    merchant = AuthenticatedContext(tenant, dict(actor_kind="EMPLOYEE", actor_id=manager.actor),
        "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}), session_id=uid())
    sessions = StaticSessionResolver(dict(north=merchant))
    sessions.selected_store = StoreSelection(merchant, manager, scope, directory=lambda _: {tenant: "北店"}).selected_store
    if scheduled:
        with manager.command(scope) as ctx:
            channel, _, tid, key = _prepare(ctx, north)
        work = north["work"]
    else:
        # 服務改版只接受 WEB / PARTNER。沿用據點來源，另登記 WEB 帳號，保留排程的 OTA 綁定。
        account = uid()
        now = datetime.now(timezone.utc)
        channel = make_mock_connector(tenant, account, (now - timedelta(minutes=2)).isoformat())
        with manager.command(scope) as ctx:
            ctx.conn.execute("INSERT INTO source_account (tenant_id,id,source_id,channel) VALUES (%s,%s,%s,'WEB')",
                             (tenant, account, north["source"]))
            publication_repository.set_channel_access(
                ctx.conn, tenant_id=tenant, channel="WEB", connector_account_id=account,
                environment="MOCK", publication_enabled=True, reason=None)
            for operation in ("publication.update", "publication.read"):
                full_v1.record_capability(ctx.conn, tenant_id=tenant, descriptor=channel.describe_capability(operation),
                                          contract_version=channel.account.contract_version)
        _, _, proposed, item = _create_approved_publication_work(
            app_database_url=app_database_url, tenant_id=tenant, actor_id=manager.actor, connector=channel,
            case_id=create_store_case(app_database_url, tenant_id=tenant, actor_id=manager.actor),
            now=now.isoformat(), due=(now + timedelta(hours=2)).isoformat(), channel="WEB")
        work, tid, key = proposed["id"], item["id"], item["business_key"]
        submit = channel.submit_publication
        channel.submit_publication = Mock(side_effect=lambda *args, **kw: submit(*args, simulate_response_lost=True))
        channel.reconcile = Mock(wraps=channel.reconcile)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=manager.actor)
    grants = {"work.trace", "publication.tick", "publication.update", "publication.read"}
    runtime = ThreadRuntime(repo._connection_factory, lambda c, u, w, op: w == work and op in grants, "MOCK")
    app = create_application(
        repository=repo, sessions=sessions, environment="MOCK", connector=channel, threads=runtime,
        organization_id=manager.org, onboarding=Onboarding(connectors={account: channel}),
        operation_policies=policies(tenant, account, "TEST"))
    app.run_worker("Bearer north", "publication", work_id=work)
    if scheduled:
        assert channel.calls == [("write", key)]
        make_due(manager, scope, tenant, tid)
    else:
        channel.submit_publication.assert_called_once()
    task = repo.get_task(tenant, tid)
    if not scheduled:
        task = due(repo, tenant, work, "publication.update")
    assert task["status"] == "UNKNOWN"
    grants.remove("publication.read")
    assert post(app, task)[0] == 403
    grants.add("publication.read")
    grants.remove("publication.update")
    status, original = detail(app, tid)
    assert status == 200 and original["source"]["account_id"] == account, original
    assert original["available_actions"] == ["reconcile"], original
    status, result = post(app, task)
    assert status == 200 and result["status"] == "WAITING", result
    assert post(app, task)[0] == 200
    if scheduled:
        assert channel.calls == [("write", key), ("lookup", key)]
    else:
        channel.submit_publication.assert_called_once()
        channel.reconcile.assert_called_once()
        assert channel.reconcile.call_args.args[:2] == (tenant, key)
    with repo.short_tx(tenant) as tx:
        assert tx.execute("""SELECT t.business_key,a.attempt_kind FROM execution_task t JOIN execution_attempt a
            ON (a.tenant_id,a.task_id)=(t.tenant_id,t.id) WHERE t.tenant_id=%s AND t.id=%s ORDER BY a.attempt_no""",
            (tenant, tid)).fetchall() == [(key, "DISPATCH"), (key, "RECONCILE")]


# ---------------------------------------------------------------------------
# FV1-UI-OPERATIONS-DEV-9: 受管報表、改善方案交辦、商業決定與觀察期控制
# ---------------------------------------------------------------------------


def _improvement_app(stores, url, *, report=None, connector=None, observe_work=None,
                     onboarding=None, operation_policies=None, support_ops=False):
    manager, north, south, _ = stores
    actor = manager.actor
    sessions = StaticSessionResolver({
        label: AuthenticatedContext(store["store"], dict(actor_kind="EMPLOYEE", actor_id=actor),
            "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}), session_id=str(uuid4()))
        for label, store in (("north", north), ("south", south))
    })

    def connect():
        return db.connect(url)

    def authorize(conn, context, work_id, action):
        permitted = action in {"work.trace", "publication.tick"} or (
            action == "metrics.observe" and work_id == observe_work
        ) or (support_ops and action in {"publication.update", "publication.read"})
        return (permitted and bool(conn.execute(
            "SELECT 1 FROM work WHERE tenant_id=%s AND id=%s AND case_id=%s",
            (context.tenant_id, work_id, north["case"])).fetchone()))

    return create_application(
        environment="MOCK", sessions=sessions, connector=connector or OtaDelayedPublicationMock(),
        threads=ThreadRuntime(connect, authorize, "MOCK"),
        repository=PostgresWorkbenchRepository(connect, actor_id=actor),
        organization_id=manager.org, onboarding=onboarding or Onboarding(connectors={}),
        operation_policies=operation_policies,
        reporting={north["store"]: report} if report else None)


def test_store_report_uses_real_payment_currency_and_missing_costs(stores, app_database_url):
    from services.application.store import ReportingScope
    from services.insights import FxRate
    from tests.db.full_v1_improvement.test_improvement_end_to_end import _create_order_chain

    manager, north, south, _ = stores
    now = datetime.now(timezone.utc)
    for store, unit, amount in ((north, "USD", 5), (north, "TWD", 10), (south, "USD", 600)):
        with manager.command(manager.switch(store["store"])) as ctx:
            _create_order_chain(ctx.conn, tenant_id=ctx.tenant, case_id=store["case"], currency=unit,
                                scale=unit + "-1", captured=amount, refunded=0, created_at=now.isoformat())
    fx = FxRate("USD", "USD-1", "TWD", "TWD-1", "30", "synthetic:bank", now.isoformat(),
                (now + timedelta(hours=1)).isoformat())
    report = ReportingScope(north["case"], "Asia/Taipei", "TWD", "TWD-1", (fx,))
    app = _improvement_app(stores, app_database_url, report=report)
    assert _call(app, "/v1/metrics", "south")[0] == 422
    status, data = _call(app, "/v1/metrics", "north")
    assert status == 200 and data["axes"]["Profit"]["state"] == "PARTIAL"
    buckets = data["currency_comparison"]["buckets"]
    revenue, = [row for row in buckets if row["metric_key"] == "refund_adjusted_revenue"]
    assert revenue["converted_total"]["value"] == 160
    assert {item["currency"] for item in revenue["native_groups"]} == {"USD", "TWD"}
    assert south["store"] not in str(data)


def _prepare_plans(manager, north, now):
    from services.authorization.canonical_json import payload_hash
    from services.authorization.repository import ref
    from tests.db.full_v1_execution._helpers import record_publication_capability
    from tests.db.full_v1_improvement.test_cost_evidence_work import _grant_standing_policy
    from tests.db.test_insight_workflow import _approval
    from tests.full_v1.application.test_improvement_operations import plans_for

    version, service = str(uuid4()), str(uuid4())
    plans = plans_for(now, version, north["account"])
    scope = manager.switch(north["store"])
    access = dict(tenant_id=north["store"], channel="OTA", connector_account_id=north["account"],
                  environment="MOCK")
    with manager.command(scope) as ctx:
        content = {"description": "原集合處"}
        approval, stamp = _approval(ctx.conn, ctx.tenant, north["work"], service, 1,
                                    content, [("OTA", north["account"])])
        publication_repository.create_service_version(
            ctx.conn, tenant_id=ctx.tenant, version_id=version, service_id=service,
            version=1, base_version=None, content=content, change_diff={}, content_hash=payload_hash(content),
            approval_id=approval, approved_at=stamp)
        publication_repository.set_channel_access(ctx.conn, **access, publication_enabled=True, reason=None)
        gate = publication_repository.get_channel_access(ctx.conn, **access)
        assert gate is not None and gate["revision"] == 1
        item_id = f"publish:{version}:OTA:{north['account']}:{gate['revision']}"
        for operation in ("publication.update", "publication.read"):
            record_publication_capability(ctx.conn, tenant_id=ctx.tenant, account_id=north["account"],
                                          checked_at=now.isoformat(), operation=operation)
        grant, _ = _grant_standing_policy(
            ctx.conn, tenant_id=ctx.tenant, employee=dict(actor_kind="EMPLOYEE", actor_id=ctx.actor),
            policy_work_id=north["work"], target=ref(ctx.tenant, service), account=north["account"],
            policy_version=plans[0].policy_version, expiry=plans[0].expires_at, now_iso=now.isoformat())
    return plans, service, item_id, access, grant


@pytest.mark.parametrize("reappointed", [False, True])
def test_plan_checks_the_original_policy_manager_under_rls(stores, app_database_url, reappointed):
    from services.application.store import ReportingScope
    from services.authorization.repository import ref
    from services.organization.context import StoreSession, change_member

    manager, north, _, login = stores
    peer = StoreSession(manager.conn, organization_id=manager.org, actor_id=uuid4())
    with manager.command(manager.switch(north["store"])) as ctx:
        change_member(ctx, peer.actor, role="MANAGER", login=login)
    issuer = manager if reappointed else peer
    now = datetime.now(timezone.utc)
    plans, _, _, _, grant = _prepare_plans(issuer, north, now)
    if reappointed:
        with peer.command(peer.switch(north["store"])) as ctx:
            change_member(ctx, manager.actor)
            change_member(ctx, manager.actor, role="MANAGER", login=login)

    report = ReportingScope(north["case"], "Asia/Taipei", plans=plans)
    app = _improvement_app(stores, app_database_url, report=report)
    status, data = _call(app, "/v1/metrics", "north")
    assert status == 200 and data["can_plan"]
    option = data["plans"]["options"][0]
    body = dict(option_id=option["option_id"], option_version=option["option_version"], objective="說明集合處")
    status, receipt = _call(app, "/v1/metrics/plan", "north", method="POST", body=body,
                            headers={"HTTP_IDEMPOTENCY_KEY": "manager-policy"})
    assert status == 200
    with manager.command(manager.switch(north["store"])) as ctx:
        assert ctx.conn.execute("SELECT actor_id::text FROM store_membership").fetchall() == [(manager.actor,)]
        assert ctx.conn.execute("SELECT approval_manager_retained(%s)", (grant["id"],)).fetchone() == (not reappointed,)
        refs = ctx.conn.execute("SELECT grant_refs FROM execution_authorization WHERE tenant_id=%s AND work_id=%s",
                                (ctx.tenant, receipt["work_id"])).fetchall()
        if reappointed:
            assert receipt["mode"] == "REQUIRES_DECISION" and receipt["status"] == "WAITING_DECISION"
            assert not refs and receipt["decision_reason"] == "OUTSIDE_STANDING_POLICY"
            assert not ctx.conn.execute("SELECT 1 FROM execution_task WHERE tenant_id=%s AND work_id=%s",
                                        (ctx.tenant, receipt["work_id"])).fetchone()
        else:
            assert receipt["mode"] == "POLICY_AUTHORIZED" and receipt["status"] == "RUNNING"
            assert refs == [([ref(ctx.tenant, grant["id"])],)]


@pytest.mark.parametrize("action", ["approve", "defer", "revoke", "renew"])
def test_plan_policy_then_commercial_decision_and_same_work_observation(stores, app_database_url, action):
    from services.application.store import ReportingScope
    from services.authorization.canonical_json import payload_hash
    from services.authorization.repository import ref
    from services.workbench.errors import WorkPhaseMismatchError

    manager, north, _, _ = stores
    now = datetime.now(timezone.utc)
    plans, service, item_id, access, _ = _prepare_plans(manager, north, now)
    scope = manager.switch(north["store"])
    connector = make_mock_connector(north["store"], north["account"], now.isoformat())
    writes, submit = [], connector.submit_publication

    def submit_once(tenant, key, channel, *args, **kwargs):
        writes.append((tenant, key, channel))
        return submit(tenant, key, channel, *args, **kwargs)

    connector.submit_publication = submit_once
    connector.reconcile = Mock(wraps=connector.reconcile)
    report = ReportingScope(north["case"], "Asia/Taipei", plans=plans, minimum_sample=8)
    app = _improvement_app(stores, app_database_url, connector=connector, report=report)
    status, data = _call(app, "/v1/metrics", "north")
    assert status == 200 and data["can_plan"]
    routine, commercial = data["plans"]["options"]

    def accept(option, key):
        body = dict(option_id=option["option_id"], option_version=option["option_version"], objective=option["title"])
        args = dict(method="POST", body=body, headers=dict(HTTP_IDEMPOTENCY_KEY=key))
        assert _call(app, "/v1/metrics/plan", "south", **args)[0] == 422
        status, receipt = _call(app, "/v1/metrics/plan", "north", **args)
        assert status == 200 and "nonce" not in str(receipt)
        return receipt

    def tick(receipt):
        return app.run_worker("Bearer north", "publication", work_id=receipt["work_id"])

    def affected():
        status, connections = _call(app, "/v1/connection", "north")
        assert status == 200
        account, = [a for a in connections["accounts"] if a["account_id"] == north["account"]]
        return [row for row in account["affected_works"] if row["task_id"] == original["id"]]

    first = accept(routine, "routine")
    assert first["mode"] == "POLICY_AUTHORIZED" and first["status"] == "RUNNING"
    assert accept(routine, "new-key") == dict(first, replayed=True)
    second = accept(commercial, "commercial")
    assert second["status"] == "WAITING_DECISION" and second["mode"] == "REQUIRES_DECISION"
    assert first["work_id"] != second["work_id"]
    for receipt in (first, second):
        path = f"/v1/journeys/{receipt['work_id']}/trace"
        assert _call(app, path, "south")[0] == 403
        status, trace = _call(app, path, "north")
        assert status == 200
        proposal, = trace["improvements"]
        assert proposal["id"] == receipt["proposal_id"] and proposal["cost_impact"] == plans[0].cost_impact
        effect = proposal["effect"]
        assert effect["execution"]["work_id"] == receipt["work_id"]
        assert effect["observation"]["state"] == "SCHEDULED" and effect["causality"] == "not_established"
        assert effect["observation"]["plan"]["minimum_sample"] == 8
        if receipt is first:
            assert len(trace["tasks"]) == 2 and all(t["operation"] == "publication.update" for t in trace["tasks"])
            original, = [t for t in trace["tasks"] if t["channel"] == "OTA"]
            original_key = original["business_key"]
            assert original_key == f"improvement:{routine['option_version']}:{item_id}"
        else:
            assert trace["tasks"] == []
    assert not writes
    with pytest.raises(PermissionError):
        app.run_worker("Bearer south", "publication", work_id=first["work_id"])
    with pytest.raises(WorkPhaseMismatchError):
        tick(second)
    after = tick(first)
    assert after["status"] == "WAITING_EXTERNAL"
    assert after["waiting_external"]["waiting_reason"] == "KNOWN_PENDING" and not after.get("completion_record")
    pending, = affected()
    assert pending["work_id"] == first["work_id"]
    assert pending["operation"] == "publication.update" and pending["task_status"] == "WAITING"
    # 同一登入、同一請求鍵仍須看見原工作已進入外部審核，且不再派送。
    assert accept(routine, "routine") == dict(first, status=after["status"], replayed=True)
    assert writes == [(north["store"], original_key, "OTA")]
    connector.reconcile.assert_not_called()

    # 重建應用與 repository，使用資料庫裡的原工作和渠道端已受理的同一筆提交。
    app = _improvement_app(stores, app_database_url, connector=connector, report=report)
    connector.advance_review(north["store"], original_key, "LIVE_VERIFIED")
    completed = tick(first)
    connector.reconcile.assert_called_once()
    assert connector.reconcile.call_args.args[:2] == (north["store"], original_key)
    assert completed["status"] == "COMPLETED" and completed["id"] == first["work_id"]
    assert not affected()
    assert accept(routine, "restart") == dict(first, status="COMPLETED", replayed=True)
    condition, = completed["completion_conditions"]
    evidence, = completed["completion_evidence"]
    assert condition["condition_id"] == f"item:{item_id}" and condition["satisfied"] is True
    assert condition["evidence_ref"] == evidence["id"] and evidence["task_id"]["id"] == original["id"]
    status, trace = _call(app, f"/v1/journeys/{first['work_id']}/trace", "north")
    assert status == 200 and trace["work_status"] == "COMPLETED"
    checked, = [t for t in trace["tasks"] if t["channel"] == "OTA"]
    assert (checked["id"], checked["business_key"], checked["status"]) == (original["id"], original_key, "DONE")
    proposal, = trace["improvements"]
    effect = proposal["effect"]
    assert proposal["id"] == first["proposal_id"] and effect["execution"]["work_id"] == first["work_id"]
    assert [e["id"] for e in effect["execution"]["evidence_refs"]] == [evidence["id"]]
    assert effect["summary_state"] == "UPDATED_AWAITING_OBSERVATION" and effect["causality"] == "not_established"
    # 合成渠道只回傳版號和狀態。另查交辦步驟、實際批准的內容與原工作執行快照。
    with manager.command(scope) as ctx:
        steps, diff, payload, digest = ctx.conn.execute("""
            SELECT wp.steps, p.content_diff, t.request_snapshot, t.request_hash
              FROM work_plan wp JOIN change_proposal p USING (tenant_id,work_id)
              JOIN execution_task t USING (tenant_id,work_id)
             WHERE wp.tenant_id=%s AND wp.work_id=%s AND wp.plan_revision=1
               AND p.id=%s AND p.case_id=%s AND t.kind='GROUP' AND t.business_key=%s""",
            (ctx.tenant, first["work_id"], first["proposal_id"], north["case"],
             "improvement:" + routine["option_version"])).fetchone()
        assert [step["description"] for step in steps] == routine["steps"]
        assert payload_hash(payload) == digest
        assert payload["work_id"] == ref(ctx.tenant, first["work_id"])
        assert payload["content_diff"] == diff == routine["content_diff"]
        assert payload["cost_impact"] == routine["cost_impact"]
        assert payload["shared_resource_impact"] == routine["shared_resource_impact"]

    work = f"/v1/workbench/works/{second['work_id']}"
    status, detail_view = _call(app, work + "/status", "north")
    assert status == 200 and detail_view["can_review_improvement"]
    card = detail_view["decision_card"]
    assert card["display_payload"]["content_diff"] == commercial["content_diff"] != routine["content_diff"]
    assert card["display_payload"]["work_revision"] == detail_view["revision"] + 1
    item, = card["display_payload"]["manifest_items"]
    assert item["item_id"] == item_id and item["resource_ref"] == ref(north["store"], service)
    assert (item["account"], item["channel"], item["resource_revision"]) == (north["account"], "OTA", 1)
    assert detail_view["waiting_decision"]["decision_ref"] == dict(tenant_id=north["store"], id=card["decision_id"])
    match = dict(if_match_revision=card["revision"], if_match_payload_hash=card["payload_hash"])
    status, confirm = _call(app, work + "/request-decision", "north", method="POST",
                            body=dict(match, expires_at=card["expires_at"], decision_id=card["decision_id"]))
    assert status == 200 and confirm["work"]["id"] == second["work_id"]
    if action in {"revoke", "renew"}:
        with manager.command(scope) as ctx:
            publication_repository.set_channel_access(ctx.conn, **access, publication_enabled=False,
                                                      reason="MERCHANT_PAUSED")
            if action == "renew":
                # 同帳號及服務版本重新啟用，舊授權版本仍不能沿用。
                publication_repository.set_channel_access(ctx.conn, **access, publication_enabled=True, reason=None)
                resumed = publication_repository.get_channel_access(ctx.conn, **access)
                assert resumed is not None and resumed["publication_enabled"] and resumed["revision"] == 3
    selected = "defer" if action == "defer" else "approve"
    args = dict(method="POST", body=dict(match, selected_option_id=selected), headers={
        "HTTP_X_APPROVAL_NONCE": confirm["approval_nonce_id"], "HTTP_IDEMPOTENCY_KEY": "improvement-confirm"})
    status, result = _call(app, f"/v1/workbench/decisions/{card['decision_id']}/submit", "north", **args)
    if action in {"revoke", "renew"}:
        assert status == 409 and result["code"] == "AUTHORIZATION_STALE"
    else:
        assert status == 200 and result["status"] == ("RUNNING" if action == "approve" else "CANCELLED")
    if action != "approve":
        with pytest.raises(WorkPhaseMismatchError):
            tick(second)
    with manager.command(scope) as ctx:
        action_tasks = ctx.conn.execute("""SELECT id,business_key FROM execution_task
            WHERE tenant_id=%s AND work_id=%s AND kind='ACTION'""", (ctx.tenant, second["work_id"])).fetchall()
        assert len(action_tasks) == (1 if action == "approve" else 0)
        assert not ctx.conn.execute("""SELECT FROM execution_attempt a JOIN execution_task t
            ON (t.tenant_id,t.id)=(a.tenant_id,a.task_id) WHERE a.tenant_id=%s AND t.work_id=%s""",
            (ctx.tenant, second["work_id"])).fetchall()
    assert writes == [(north["store"], original_key, "OTA")]
    if action == "approve":
        approved_key = action_tasks[0][1]
        assert approved_key == f"improvement:{commercial['option_version']}:{item_id}"
        assert approved_key != original_key
        assert tick(second)["status"] == "WAITING_EXTERNAL"
        assert writes == [(north["store"], original_key, "OTA"), (north["store"], approved_key, "OTA")]
        _check_observation(stores, app_database_url, app, report, first, second, effect)
        assert writes == [(north["store"], original_key, "OTA"), (north["store"], approved_key, "OTA")]


def _check_observation(stores, url, read_only, report, first, second, effect):
    work_id = first["work_id"]
    target = _improvement_app(stores, url, report=report, observe_work=work_id)
    original = effect["observation"]["plan"]
    path = f"/v1/workbench/works/{work_id}/status"
    assert not _call(read_only, path, "north")[1]["can_track"]
    assert _call(target, path, "north")[1]["can_track"]
    identity = dict(work_id=work_id, proposal_id=first["proposal_id"], expected_revision=original["revision"])
    end = (report.plans[0].observe_end + timedelta(days=2)).isoformat()
    extend = dict(identity, sequence=0, control="EXTEND", end=end)

    def submit(key, body, *, app=target, store="north"):
        return _call(app, "/v1/metrics/observe", store, method="POST", body=body,
                     headers={"HTTP_IDEMPOTENCY_KEY": key})

    assert submit("readonly", extend, app=read_only)[0] == 403
    assert submit("other", extend, store="south")[0] == 403
    assert submit("other-plan", dict(extend, proposal_id=second["proposal_id"]))[0] == 403
    assert submit("stale", dict(extend, expected_revision=original["revision"] + 1))[0] == 409
    status, change = submit("extend", extend)
    assert status == 200 and change["sequence"] == 1 and change["end"] == end
    assert submit("extend", extend) == (200, dict(change, replayed=True))
    assert submit("concurrent", extend)[0] == 409
    stop = dict(identity, sequence=1, control="STOP")
    status, stopped = submit("stop", stop)
    assert status == 200 and stopped["sequence"] == 2
    assert submit("stop", stop) == (200, dict(stopped, replayed=True))
    assert submit("closed", dict(stop, sequence=2))[0] == 409
    status, view = _call(read_only, path, "north")
    assert status == 200 and view["status"] == "COMPLETED"
    row, = view["improvements"]
    current = row["effect"]
    assert current["summary_state"] == "OBSERVATION_STOPPED" and current["execution"] == effect["execution"]
    assert current["observation"]["plan"] == dict(original, end=end, original_end=original["end"],
                                                  sequence=2, control="STOP")
    assert current["observation"]["comparisons"] == [] and current["causality"] == "not_established"


def test_improvement_unknown_publication_reconciles_via_support_without_resending(stores, app_database_url):
    from services.application.store import ReportingScope
    from tests.full_v1.application.test_merchant_connection import policies

    manager, north, _, _ = stores
    now = datetime.now(timezone.utc)
    plans, _, item_id, _, _ = _prepare_plans(manager, north, now)
    connector = make_mock_connector(north["store"], north["account"], now.isoformat())
    submit = connector.submit_publication
    connector.submit_publication = Mock(side_effect=lambda *args, **kw: submit(*args, simulate_response_lost=True))
    connector.reconcile = Mock(wraps=connector.reconcile)
    report = ReportingScope(north["case"], "Asia/Taipei", plans=plans, minimum_sample=8)
    app = _improvement_app(
        stores, app_database_url, connector=connector, report=report,
        onboarding=Onboarding(connectors={north["account"]: connector}),
        operation_policies=policies(north["store"], north["account"], "TEST"),
        support_ops=True,
    )
    status, metrics = _call(app, "/v1/metrics", "north")
    assert status == 200 and metrics["can_plan"]
    routine = metrics["plans"]["options"][0]
    status, first = _call(
        app, "/v1/metrics/plan", "north", method="POST",
        body=dict(option_id=routine["option_id"], option_version=routine["option_version"], objective=routine["title"]),
        headers={"HTTP_IDEMPOTENCY_KEY": "routine-lost"},
    )
    assert status == 200 and first["mode"] == "POLICY_AUTHORIZED"
    app.run_worker("Bearer north", "publication", work_id=first["work_id"])
    connector.submit_publication.assert_called_once()
    repo = app._workbench._repo
    action = due(repo, north["store"], first["work_id"], "publication.update")
    assert action["status"] == "UNKNOWN"
    assert action["business_key"] == f"improvement:{routine['option_version']}:{item_id}"
    status, viewed = detail(app, action["id"])
    assert status == 200 and viewed["source"]["account_id"] == north["account"]
    assert viewed["available_actions"] == ["reconcile"]
    status, reconciled = post(app, action, key="reconcile-improvement")
    assert status == 200 and reconciled["status"] == "WAITING"
    assert [row["attempt_kind"] for row in reconciled["attempts"]] == ["DISPATCH", "RECONCILE"]
    assert post(app, action, key="reconcile-improvement") == (200, reconciled)
    connector.submit_publication.assert_called_once()
    connector.reconcile.assert_called_once()
    assert connector.reconcile.call_args.args[:2] == (north["store"], action["business_key"])
