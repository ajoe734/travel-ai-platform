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
