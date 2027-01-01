"""正式受管 WSGI。合成登入、DB 連線及來源，跨交易結果另由 PostgreSQL 案例核對。"""
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import execution_repository
from services.aftercare.service import Aftercare, operation_key
from services.application import recovery
from services.application.http import AuthenticatedContext, StaticSessionResolver, _HttpError
from services.application.offers import BookingRoute
from services.application.refunds import RefundRoute
from services.application.threads import create_application
from services.authorization.canonical_json import payload_hash
from services.delivery import service as delivery
from services.delivery.orders import CONTRACT
from services.fulfillment.service import FulfillmentService
from services.ops.recovery import RecoveryWorker
from services.organization.context import StoreSession
from tests.full_v1.application.test_merchant_connection import ACCOUNT, connection as connection
from tests.full_v1.application.test_http_entrypoint import ACTOR, TENANT, call, managed_store as managed_store
from tests.full_v1.application.test_merchant_settings import merchant as merchant
from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult


def inspect(app, task):
    return call(app, "GET", "/v1/support?task_id=" + task)[:2]


def submit(app, task, action="reconcile", revision=4, key="lookup", **body):
    return call(app, "POST", "/v1/support/" + action, headers={"HTTP_IDEMPOTENCY_KEY": key},
                body=dict(task_id=task, expected_revision=revision, **body))[:2]


def test_managed_support_http_contract(merchant):
    config, db, users = merchant
    app = create_application(**config)
    assert call(app, "GET", "/v1/support")[:2] == (200, {"items": []})
    for query in ("task_id=", "task_id=x", "task_id=x&task_id=y", "work_id=x", "account_id=y"):
        assert call(app, "GET", "/v1/support?" + query)[0] == 400
    for action in ("reconcile", "resend"):
        assert submit(app, db.case, action, revision=True)[0] == 400
        assert submit(app, db.case, action, account_id=db.case)[0] == 400
        assert submit(app, db.case, action, key="")[0] == 400
    assert call(app, "POST", "/v1/support/inspect", body={"approval_id": db.case})[0] == 403
    users["Bearer merchant"] = replace(users["Bearer merchant"], session_id=None)
    assert call(app, "GET", "/v1/support")[0] == 403


def test_offline_merchant_can_only_read_the_store_backlog(merchant, monkeypatch):
    config, db, users = merchant
    # 比照 create_dev_application(store_label="north")，合成登入沒有受管會話或 ThreadRuntime。
    user = replace(users["Bearer merchant"], session_id=None)
    offline = replace(user, capabilities=user.capabilities | {"journeys:offline"})
    sessions = StaticSessionResolver({"merchant": offline, "plain": user})
    db.environment = "MOCK"
    work, task = str(uuid4()), str(uuid4())
    db.open_tasks = [(TENANT, work, task, "aftercare.refund", "UNKNOWN",
                      None, None, None, None, None, "UNKNOWN", None, "UNKNOWN")]
    app = create_application(**dict(config, environment="MOCK", sessions=sessions, threads=None,
                                    connector=OtaDelayedPublicationMock()))
    status, result, _ = call(app, "GET", "/v1/support")
    assert status == 200, result
    item, = result["items"]
    assert (item["work_id"], item["task_id"], item["refund"]) == (work, task, "UNKNOWN")
    assert inspect(app, task)[0] == 403
    for action in ("reconcile", "resend"):
        assert submit(app, task, action)[0] == 403
    assert call(app, "GET", "/v1/support", token="plain")[0] == 403
    db.role = "VIEWER"
    assert call(app, "GET", "/v1/support")[0] == 403
    db.role, db.environment = "MANAGER", "PRODUCTION"
    assert call(app, "GET", "/v1/support")[0] == 403
    db.environment = "MOCK"
    execute = db.execute

    def revoke_during_read(query, params=()):
        result = execute(query, params)
        if "LEFT JOIN operation_schedule" in query:
            sessions.revoke("merchant")
        return result

    monkeypatch.setattr(db, "execute", revoke_during_read)
    status, denied, _ = call(app, "GET", "/v1/support")
    assert status == 401 and "items" not in denied


def test_support_login_cannot_borrow_merchant_authority(merchant, monkeypatch):
    config, db, users = merchant
    support = AuthenticatedContext(TENANT, ACTOR, "SUPPORT", frozenset({"support.inspect"}), session_id=str(uuid4()))
    for override in (dict(session_id=None), dict(capabilities={"support.inspect", "workbench:read"}),
                     dict(actor=dict(ACTOR, actor_kind="CUSTOMER"))):
        with pytest.raises(ValueError):
            replace(support, **override)
    users["Bearer agent"] = support
    app = create_application(**config)
    status, ctx, _ = call(app, "GET", "/v1/context", token="agent")
    assert status == 200 and ctx["subject_kind"] == "SUPPORT" and ctx["available_views"] == []
    assert ctx["capabilities"] == ["support.inspect"]
    for method, path in (("POST", "/v1/context"), ("GET", "/v1/support"), ("GET", "/v1/settings"),
                         ("POST", "/v1/support/resend"), ("POST", "/v1/support/reconcile"),
                         ("POST", "/v1/settings/permissions")):
        assert call(app, method, path, token="agent")[0] == 403
    with pytest.raises(_HttpError) as denied:
        app.run_worker("Bearer agent", "booking")
    assert denied.value.status == 403

    audit = []
    execute = db.execute

    def query(sql, params=()):
        if "SELECT support_action(" in sql:
            assert params[0] == db.case
            audit.append(params[1])
            return _FakeResult((dict(channel="OTA", checked_at=None, account="private"),))
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)

    def ticket(**body):
        return call(app, "POST", "/v1/support/inspect", body=body, token="agent")[:2]

    assert ticket(approval_id=db.case, account_id=db.case)[0] == 400
    assert ticket(approval_id=7)[0] == 400
    assert ticket(approval_id=db.case) == (200, {"channel": "OTA", "checked_at": None})
    assert audit == ["ENTER", "INSPECT", "EXIT"]
    users["Bearer agent"] = replace(support, expires_at=(db.today - timedelta(seconds=1)).isoformat())
    assert ticket(approval_id=db.case)[0] in (401, 403)
    assert audit == ["ENTER", "INSPECT", "EXIT"]


def recovery_trace(merchant, monkeypatch, operation="booking.create", *, workbench_kind=None):
    config, db, _ = merchant
    task, work, order, note = (str(uuid4()) for _ in range(4))
    account = SimpleNamespace(tenant_id=TENANT, account_id=ACCOUNT, environment="PRODUCTION")
    connector = Mock(account=account)
    db.effects, db.audit, db.allowed, db.provider, db.receipt = [], [], True, True, True
    db.synced = []
    db.resent, db.authorized, db.race = "RESEND_NOTIFICATION", True, False
    inventory = {"source": {"id": db.case}, "account": {"id": ACCOUNT}, "external_ref": "formal-slot"}
    target = {"work_id": {"tenant_id": TENANT, "id": work}, "order_id": order, "party_size": 2, "quote_id": db.case,
                  "quote": {"product_id": "tour", "inventory_source": inventory}, "root_business_key": "booking.create:" + db.case}
    snapshot, key, status = target, target["root_business_key"], "UNKNOWN"
    if operation == "aftercare.refund":
        payment = {"id": str(uuid4()), "environment": "PRODUCTION", "captured": 4350, "collector": "merchant"}
        original = {"tenant_id": TENANT, "work_id": work, "order_id": order, "payment": payment}
        source = {"tenant_id": TENANT, "operation": "REFUND", "order_id": order, "connector": ACCOUNT,
                      "route": payment, "amount": 4350, "account": payment["collector"], "item": "original-seat"}
        plan = {"operation": "REFUND", "option": "FULL", "order": original, "source": source}
        key = operation_key(original, "REFUND", source)
        snapshot = {"operation": "REFUND", "plan": plan, "hash": payload_hash(plan), "key": key, "id": task}
    elif operation == "notification.send":
        snapshot, key = {"notification_id": note, "transaction_id": order, "account_id": ACCOUNT,
                         "connector_account_id": ACCOUNT, "environment": "PRODUCTION", "producer": "notice"}, "notification.send:" + note
        status = "FAILED"
    elif operation == "publication.update":
        db.publication_grants = {"work.trace", "publication.read"}
        channel = "WEB" if workbench_kind == "SERVICE_REVISION" else "OTA"
        snapshot = {"channel": channel, "account": ACCOUNT}
        key = f"publication.update:{work}:{channel.lower()}"
        if workbench_kind:
            improvement = workbench_kind == "IMPROVEMENT"
            db.root = "improvement:option" if improvement else "publication.batch:" + work
            item = f"publish:{uuid4()}:OTA:{ACCOUNT}:1" if improvement else "publish:web"
            snapshot.update(item_id=item, operation=operation,
                            resource_ref=dict(tenant_id=TENANT, id=str(uuid4()) if improvement else work))
            if improvement:
                key = f"{db.root}:{item}"
    db.operation = row = {"tenant_id": TENANT, "work_id": work, "id": task, "operation": operation, "kind": "ACTION", "revision": 4,
                              "request_snapshot": snapshot, "business_key": key, "postcondition_version": CONTRACT,
                              "request_hash": snapshot.get("hash", payload_hash(snapshot)),
                              "status": status, "lease_until": None, "next_run_at": None}
    for name in execution_repository._LEASE_COLUMNS:
        row.setdefault(name, None)
    if workbench_kind:
        row.update(parent_task_id=str(uuid4()), postcondition_version="service-revision-publication-v1")
    execute = db.execute

    def sql(query, params=()):
        if "LEFT JOIN operation_schedule" in query:
            return _FakeResult(rows=[(TENANT, work, task, operation, row["status"], db.today,
                                      None, None, None, None, None, None)])
        if "JOIN idempotency_key_record r" in query:
            assert params[1] == TENANT and params[3:5] == (task, task) and "t.status<>'NEW'" in query
            return _FakeResult(rows=[(task, work, row["status"], snapshot)] if db.receipt else [])
        if "JOIN idempotency_key_record i" in query:
            assert params[0] == TENANT and params[2:] == (task, task) and "a.root_task_id=" in query
            return _FakeResult(rows=[(str(uuid4()), {}, task, snapshot["plan"])] if db.receipt else [])
        if "FROM remedy_action a" in query and "FOR UPDATE OF a" in query:
            assert params == (TENANT, task)
            return _FakeResult(("UNKNOWN", snapshot, row["status"]))
        if "FROM execution_task t JOIN work w" in query:
            return _FakeResult((db.case, work, task, operation, row["business_key"], row["status"]) if params == (TENANT, task) else None)
        if "FROM execution_task" in query and "lease_fence_token" in query:
            record = tuple(row.get(name) for name in execution_repository._LEASE_COLUMNS)
            return _FakeResult(record if params == (TENANT, task) else None)
        if "SELECT 1 FROM execution_attempt" in query:
            assert params == (TENANT, task, row["request_hash"])
            return _FakeResult((1,) if db.receipt else None)
        if "FROM execution_attempt a" in query and "JOIN LATERAL" not in query:
            if operation == "notification.send" and row["status"] == "UNKNOWN":
                # 已落帳的派送在通道回覆前，LEFT JOIN 仍有 attempt，但沒有觀察。
                assert "LEFT JOIN execution_attempt_observation" in query
                return _FakeResult(rows=[(task, 1, "DISPATCH", "private", None, None, None, None, None)])
            return _FakeResult(rows=[(task, 1, "DISPATCH", "private", 1, status, None, None, db.today)])
        if any(part in query for part in ("FROM completion_evidence WHERE", "FROM order_record o",
                                          "FROM channel_publication WHERE")):
            return _FakeResult(rows=[])
        if "FROM business_fee_charge" in query:
            assert params == (TENANT, work, TENANT, work)
            return _FakeResult(rows=[(db.case, "WORK_COMPLETED", "9007199254740993", "JPY", "iso4217-JPY")])
        if "SELECT 1 FROM source_account" in query:
            return _FakeResult((1,) if params == (TENANT, ACCOUNT, db.case) else None)
        if "SELECT id FROM notification_condition" in query:
            return _FakeResult((note,) if params == (note,) else None)
        if "SELECT id FROM source_account" in query:
            return _FakeResult((ACCOUNT,) if params == (ACCOUNT,) else None)
        if "JOIN LATERAL" in query and "source(status)" in query:
            assert params["tenant"] == TENANT and params["account"] == ACCOUNT
            return _FakeResult(rows=[(work, task, operation, key, "UNKNOWN", "UNKNOWN", "UNKNOWN", db.today, None)])
        if "INSERT INTO scope_event" in query:
            assert params[:4] == (TENANT, ACTOR["actor_id"], "RECOVERY_REQUESTED", task)
            db.audit.append(params[4].obj)
            return _FakeResult()
        return execute(query, params)

    def authorize(conn, context, identifier, action):
        if action == "work.trace":
            return context.tenant_id == TENANT and identifier == work and (
                operation != "publication.update" or action in db.publication_grants)
        if operation == "publication.update":
            return (db.allowed and context.tenant_id == TENANT and identifier == work
                    and action in getattr(db, "publication_grants", ()))
        assert action in {"booking.lookup", "refund.lookup"}
        return db.allowed and context.tenant_id == TENANT and identifier == work

    def effect(action, new_status):
        assert db.keys and db.audit
        db.effects.append((action, task, key))
        row.update(status=new_status, revision=row["revision"] + 1)

    def booking_lookup(self, conn, *, tenant_id, task_id, **kwargs):
        assert (tenant_id, task_id) == (TENANT, task)
        effect("reconcile", "DONE")

    def refund_lookup(self, conn, command, attempt, lookup):
        assert lookup and command == snapshot and command["id"] == task
        effect("reconcile", "WAITING")

    def publication_lookup(self, tenant_id, task_id, **kwargs):
        assert (tenant_id, task_id) == (TENANT, task)
        effect("reconcile", "DONE")

    def review(conn, *, tenant_id, work_id, notification_id, dispatch=None, **kwargs):
        assert (tenant_id, work_id, notification_id) == (TENANT, work, note)
        if not kwargs.get("read_only"):
            db.synced.append((work_id, notification_id))
        if dispatch is not None:
            live = dict(row, revision=5) if db.race else row
            if dispatch.authorize(conn, tenant_id=TENANT, work={"id": work}, task=live, now=db.today):
                return {"attempt_id": "new-attempt", "business_key": key, "snapshot": snapshot}
        return {"next_action": db.resent, "status": row["status"]}

    def send(*, tenant_id, business_key, **kw):
        assert (tenant_id, business_key) == (TENANT, key)
        effect("resend", "WAITING")
        return {"kind": "ACCEPTED"}

    db.sender = SimpleNamespace(authorize=lambda *a, **kw: db.authorized, send=send)
    monkeypatch.setattr(db, "execute", sql)
    # StoreSession 以 with 取得連線，worker 使用獨立 short_tx 並自行 close。
    monkeypatch.setattr(type(db), "__enter__", lambda self: self, raising=False)
    monkeypatch.setattr(type(db), "__exit__", lambda *_: None, raising=False)
    monkeypatch.setattr(db, "close", lambda: None, raising=False)
    monkeypatch.setattr(config["repository"], "_connection_factory", lambda: db)
    monkeypatch.setattr(FulfillmentService, "reconcile_booking", booking_lookup)
    monkeypatch.setattr("services.aftercare.service.claim_attempt", Mock(return_value=("attempt", 1, 4)))
    monkeypatch.setattr(Aftercare, "_call", refund_lookup)
    monkeypatch.setattr(RecoveryWorker, "reconcile_task", publication_lookup)
    for service, name in ((FulfillmentService, "dispatch_booking"), (Aftercare, "execute"),
                          (RecoveryWorker, "dispatch_task")):
        monkeypatch.setattr(service, name, Mock(side_effect=AssertionError("不可重送原操作")))
    monkeypatch.setattr(recovery, "BookingAuthority", lambda *_: SimpleNamespace(confirmed=True, target=target))
    monkeypatch.setattr(recovery, "get_work", lambda *a, **kw: {"id": work, "tenant_id": TENANT})
    monkeypatch.setattr(recovery, "review", review)
    monkeypatch.setattr(delivery, "review", review)
    monkeypatch.setattr(delivery, "receive", lambda *a, **kw: kw)
    monkeypatch.setattr(FulfillmentService, "_worker_transaction", lambda *a: nullcontext(db))
    config = dict(config, threads=replace(config["threads"], authorize=authorize, provider_allowed=lambda *_: db.provider),
                  traveler_binding=Mock(side_effect=AssertionError("查核不可重建同意")),
                  booking_source=lambda *_: BookingRoute(connector, delivery=db.sender),
                  refund_source=lambda *_: RefundRoute(Mock(), connector, "PRODUCTION", "merchant", ACCOUNT))
    return create_application(**config), db, task, work


@pytest.mark.parametrize("operation, action, final", [
    ("booking.create", "reconcile", "DONE"), ("aftercare.refund", "reconcile", "WAITING"),
    ("notification.send", "resend", "WAITING"),
])
def test_original_only_and_request_replay(merchant, monkeypatch, operation, action, final):
    app, db, task, work = recovery_trace(merchant, monkeypatch, operation)
    status, before = inspect(app, task)
    assert status == 200 and before["available_actions"] == [action] and before["revision"] == 4
    assert before["work_id"] == work and not db.effects and not db.audit
    assert before["fees"] == [dict(id=db.case, usage_kind="WORK_COMPLETED", amount_minor_units="9007199254740993",
                                   currency="JPY", currency_scale_ref="iso4217-JPY")]
    assert submit(app, task, action, 3)[0] == 409
    assert submit(app, task, action, key="")[0] == 400
    assert submit(app, task, action, business_key="injected")[0] == 400
    assert submit(app, str(uuid4()), action)[0] == 404
    assert submit(app, task, "resend" if action == "reconcile" else "reconcile")[0] == 409
    status, result = submit(app, task, action)
    assert status == 200 and result["status"] == final and result["task_id"] == task
    assert result["revision"] == 5 and "private" not in str(result) and result["fees"] == before["fees"]
    assert submit(app, task, action) == inspect(app, task) == (200, result)
    assert submit(app, task, action, 5)[0] == 400
    assert submit(app, task, action, 4, "other")[0] == 409
    assert db.effects == [(action, task, db.operation["business_key"])]
    assert db.audit == [{"operation": operation, "command": action, "revision": 4, "work_id": work}]


@pytest.mark.parametrize("operation", ["booking.create", "aftercare.refund"])
def test_no_previews_cross_scope_or_replaced_source(merchant, monkeypatch, operation):
    app, db, task, _ = recovery_trace(merchant, monkeypatch, operation)
    for change in ("allowed", "receipt", "provider"):
        setattr(db, change, False)
        assert inspect(app, task)[1]["available_actions"] == []
        assert submit(app, task)[0] in {403, 422}
        setattr(db, change, True)
    for status in ("NEW", "DONE", "FAILED", "CANCELLED"):
        db.operation.update(status=status)
        assert inspect(app, task)[1]["available_actions"] == []
        assert submit(app, task)[0] == 409
    db.operation.update(status="UNKNOWN", lease_until=db.today + timedelta(seconds=1))
    assert submit(app, task)[0] == 409
    db.operation.update(lease_until=None, next_run_at=db.today + timedelta(seconds=1))
    assert submit(app, task)[0] == 409
    db.operation.update(next_run_at=None)
    db.role = "OPERATOR"
    assert inspect(app, task)[1]["available_actions"] == []
    assert submit(app, task)[0] == 403
    db.role = None
    assert inspect(app, task)[0] == submit(app, task)[0] == 403
    assert not db.audit and not db.effects


@pytest.mark.parametrize("operation", ["booking.create", "aftercare.refund"])
@pytest.mark.parametrize("change, expected", [
    ("allowed", 403), ("provider", 422), ("role", 403), ("elapsed", 403), ("revision", 409),
])
def test_order_lookup_revalidates_after_receipt(merchant, monkeypatch, operation, change, expected):
    app, db, task, _ = recovery_trace(merchant, monkeypatch, operation)
    users = merchant[2]
    expiry = (db.today + timedelta(minutes=1)).isoformat()
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expiry)
    assert inspect(app, task)[1]["available_actions"] == ["reconcile"]
    execute = db.execute

    def change_after_acceptance(query, params=()):
        result = execute(query, params)
        if "INSERT INTO idempotency_key_record" in query:
            if change == "elapsed":
                db.transaction_time = db.today + timedelta(minutes=1)
            elif change == "revision":
                db.operation["revision"] += 1
            else:
                setattr(db, change, "OPERATOR" if change == "role" else False)
        return result

    monkeypatch.setattr(db, "execute", change_after_acceptance)
    assert submit(app, task)[0] == expected
    assert db.operation["status"] == "UNKNOWN" and not db.effects
    assert len(db.keys) == len(db.audit) == 1
    # 先前收據已成立，再次送出只能查回原任務，不能遲延啟動這次查核。
    db.allowed = db.provider = True
    db.role = "MANAGER"
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=None)
    assert submit(app, task) == inspect(app, task)
    assert len(db.audit) == 1 and not db.effects


def test_notification_requires_current_delivery_authority_and_failure(merchant, monkeypatch):
    app, db, task, _ = recovery_trace(merchant, monkeypatch, "notification.send")
    for status, next_action in (("WAITING", "RECONCILE"), ("UNKNOWN", "RECONCILE"),
                                ("FAILED", "REVIEW_ALTERNATIVE"), ("NEW", "SEND")):
        db.operation["status"], db.resent = status, next_action
        assert "resend" not in inspect(app, task)[1]["available_actions"]
        assert submit(app, task, "resend")[0] in {403, 409}
    db.operation["status"], db.resent = "FAILED", "RESEND_NOTIFICATION"
    db.race = True
    assert submit(app, task, "resend")[0] == 409
    db.race, db.authorized = False, False
    assert inspect(app, task)[1]["available_actions"] == []
    assert submit(app, task, "resend", key="new")[0] == 403
    assert not db.effects


def test_unknown_notification_never_turns_a_read_into_a_send(merchant, monkeypatch):
    app, db, task, work = recovery_trace(merchant, monkeypatch, "notification.send")
    db.resent = "RECONCILE"
    db.operation["status"] = "UNKNOWN"
    status, detail = inspect(app, task)
    assert status == 200 and detail["available_actions"] == ["reconcile"]
    assert detail["attempts"] == [{"attempt_no": 1, "attempt_kind": "DISPATCH", "observation_sequence": None,
                                    "observed_at": None, "outcome": None}]
    assert submit(app, task)[1]["status"] == "UNKNOWN"
    assert submit(app, task) == inspect(app, task)
    assert submit(app, task, "resend", key="resend")[0] == 409
    assert db.synced == [(work, db.operation["request_snapshot"]["notification_id"])]
    assert not db.effects and len(db.audit) == 1


@pytest.mark.parametrize("action", ["reconcile", "resend"])
@pytest.mark.parametrize("change, expected", [
    ("selection", 403), ("elapsed", 403), ("provider", 422), ("revision", 409), ("lease", 409),
])
def test_notification_rechecks_scope_before_sync_or_resend(merchant, monkeypatch, action, change, expected):
    config, db, users = merchant
    expiry = (db.today + timedelta(minutes=1)).isoformat()
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expiry)
    session = StoreSession(db, organization_id=config["organization_id"], actor_id=ACTOR["actor_id"])
    scope = session.switch(TENANT)
    config["sessions"].selected_store = lambda _: nullcontext((session, scope))
    app, db, task, _ = recovery_trace(merchant, monkeypatch, "notification.send")
    if action == "reconcile":
        db.operation["status"], db.resent = "UNKNOWN", "RECONCILE"
    assert inspect(app, task)[1]["available_actions"] == [action]
    execute = db.execute

    def change_after_acceptance(query, params=()):
        result = execute(query, params)
        if "INSERT INTO idempotency_key_record" in query:
            if change == "selection":
                session.switch(TENANT)
            elif change == "elapsed":
                db.transaction_time = db.today + timedelta(minutes=1)
            elif change == "provider":
                db.provider = False
            elif change == "revision":
                db.operation["revision"] += 1
            else:
                db.operation["lease_until"] = db.today + timedelta(seconds=30)
        return result

    monkeypatch.setattr(db, "execute", change_after_acceptance)
    assert submit(app, task, action)[0] == expected
    assert not db.synced and not db.effects and len(db.keys) == len(db.audit) == 1
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=None)
    db.provider, db.operation["lease_until"] = True, None
    if change != "selection":
        assert submit(app, task, action) == inspect(app, task)
    scope = session.switch(TENANT)
    assert inspect(app, task)[0] == 200
    assert submit(app, task, action)[0] == 400
    assert not db.synced and not db.effects and len(db.audit) == 1


@pytest.mark.parametrize("change, expected", [
    ("elapsed", 403), ("allowed", 403), ("provider", 422), ("revision", 409),
])
def test_notification_waiting_for_receipts_rechecks_before_sync(merchant, monkeypatch, change, expected):
    app, db, task, _ = recovery_trace(merchant, monkeypatch, "notification.send")
    users = merchant[2]
    expiry = db.today + timedelta(seconds=1)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expiry.isoformat())
    db.operation["status"], db.resent = "UNKNOWN", "RECONCILE"
    original = recovery.review

    def review_after_wait(conn, **kwargs):
        state = original(conn, **kwargs)
        if db.keys and kwargs.get("read_only"):
            # 正式 review 會等候 notification_condition 鎖及重播原簽收事件。
            monkeypatch.setattr(recovery, "review", original)
            if change == "elapsed":
                db.transaction_time = expiry
            elif change == "revision":
                db.operation["revision"] += 1
            else:
                setattr(db, change, False)
        return state

    monkeypatch.setattr(recovery, "review", review_after_wait)
    assert inspect(app, task)[1]["available_actions"] == ["reconcile"]
    assert submit(app, task)[0] == expected
    assert not db.synced and not db.effects and db.operation["status"] == "UNKNOWN"
    assert len(db.audit) == len(db.keys) == 1
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=None)
    db.allowed = db.provider = True
    assert submit(app, task) == inspect(app, task)
    assert not db.synced and not db.effects and len(db.audit) == 1


def test_resend_cannot_outlive_session_while_checking_channel(merchant, monkeypatch):
    app, db, task, _ = recovery_trace(merchant, monkeypatch, "notification.send")
    users = merchant[2]
    expiry = db.today + timedelta(seconds=1)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expiry.isoformat())

    def channel_check(conn, **kwargs):
        if db.synced:
            # 受理後實際保留補送嘗試的交易，渠道授權查核期間登入到期。
            db.transaction_time = expiry
        return True

    monkeypatch.setattr(db.sender, "authorize", channel_check)
    assert inspect(app, task)[1]["available_actions"] == ["resend"]
    assert submit(app, task, "resend")[0] == 403
    assert not db.effects and db.operation["status"] == "FAILED"
    assert len(db.audit) == len(db.keys) == 1
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=None)
    assert submit(app, task, "resend") == inspect(app, task)
    assert not db.effects and len(db.audit) == 1


@pytest.mark.parametrize("operation", ["booking.create", "aftercare.refund", "publication.update"])
@pytest.mark.parametrize("accepted", [False, True])
def test_original_rechecked_after_provider_wait(connection, monkeypatch, operation, accepted):
    app, db, task, _ = recovery_trace(connection[:3], monkeypatch, operation)
    users = connection[2]
    expiry = db.today + timedelta(seconds=1)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expiry.isoformat())
    assert inspect(app, task)[1]["available_actions"] == ["reconcile"]
    runtime = type(connection[0]["threads"])
    original = runtime.require_provider

    def check_after_wait(self, conn, context, action, route):
        original(self, conn, context, action, route)
        if bool(db.keys) == accepted:
            db.transaction_time = expiry

    monkeypatch.setattr(runtime, "require_provider", check_after_wait)
    assert submit(app, task)[0] == 403
    assert len(db.audit) == len(db.keys) == int(accepted)
    assert not db.effects and db.operation["status"] == "UNKNOWN"


@pytest.mark.parametrize("kind", ["IMPROVEMENT", "SERVICE_REVISION"])
@pytest.mark.parametrize("fault", [None, "no_dispatch", "bad_hash", "other_key", "withdrawn"])
def test_workbench_dispatch_recovery_uses_original_group_evidence(connection, monkeypatch, kind, fault):
    app, db, task, work = recovery_trace(connection[:3], monkeypatch, "publication.update", workbench_kind=kind)
    snapshot, key = db.operation["request_snapshot"], db.operation["business_key"]
    db.access = False, "MERCHANT_PAUSED", 2
    execute = db.execute

    def sql(query, params=()):
        # 工作台 GROUP 的分項只記 execution.dispatch_started，沒有另建 channel_publication。
        if kind == "SERVICE_REVISION":
            if "FROM source_account a" in query:
                assert params == (TENANT, ACCOUNT, ACCOUNT)
                return _FakeResult(rows=[(ACCOUNT, "WEB", db.case, ["publication.read", "publication.update"])])
            if "FROM channel_publication_access" in query:
                assert params == (TENANT, "WEB", ACCOUNT, "PRODUCTION")
                return _FakeResult((*params, *db.access, db.today))
            if "FROM channel_publication " in query and "GROUP BY status" in query:
                assert params == (TENANT, "WEB", "PRODUCTION")
                return _FakeResult(rows=[])
        if "JOIN LATERAL" in query and "source(status)" in query:
            return _FakeResult(rows=[])
        if "execution.dispatch_started" in query:
            assert (params["tenant"], params["work"], params["task"], params["account"], params["environment"]) == (
                TENANT, work, task, ACCOUNT, "PRODUCTION")
            assert params["hash"] == payload_hash(snapshot) and params["key"] == key
            return _FakeResult(None if fault == "no_dispatch" else (kind, db.root))
        if "INSERT INTO idempotency_key_record" in query and fault == "withdrawn":
            db.publication_grants.remove("publication.read")
        return execute(query, params)

    monkeypatch.setattr(db, "execute", sql)
    if fault == "bad_hash":
        db.operation["request_hash"] = "0" * 64
    if fault == "other_key":
        db.operation["business_key"] = key = "other:" + key
    if fault in ("no_dispatch", "bad_hash", "other_key"):
        assert inspect(app, task)[1]["available_actions"] == []
        assert submit(app, task)[0] == 403
        assert not db.audit and not db.effects
        return
    assert inspect(app, task)[1]["available_actions"] == ["reconcile"]
    if fault == "withdrawn":
        assert submit(app, task)[0] == 403
        assert db.operation["status"] == "UNKNOWN" and not db.effects
    else:
        assert submit(app, task)[1]["status"] == "DONE"
        assert submit(app, task) == inspect(app, task)
        assert db.effects == [("reconcile", task, key)]
    assert len(db.keys) == len(db.audit) == 1


def test_publication_reads_the_bound_source_and_never_writes(connection, monkeypatch):
    config, db, users, _ = connection
    app, db, task, _ = recovery_trace((config, db, users), monkeypatch, "publication.update")
    db.degraded = "publication.read"
    assert inspect(app, task)[1]["available_actions"] == []
    assert submit(app, task)[0] == 403
    db.degraded = None
    assert inspect(app, task)[1]["available_actions"] == ["reconcile"]
    assert submit(app, task)[1]["status"] == "DONE"
    assert db.effects == [("reconcile", task, db.operation["business_key"])]


@pytest.mark.parametrize("missing", ["work.trace", "publication.read", "provider"])
def test_publication_lookup_rechecks_original_work_and_provider(connection, monkeypatch, missing):
    app, db, task, _ = recovery_trace(connection[:3], monkeypatch, "publication.update")
    assert inspect(app, task)[1]["available_actions"] == ["reconcile"]
    if missing == "provider":
        db.provider = False
    else:
        db.publication_grants.remove(missing)
    if missing == "work.trace":
        assert inspect(app, task)[0] == 403
    else:
        assert inspect(app, task)[1]["available_actions"] == []
    assert submit(app, task)[0] == (422 if missing == "provider" else 403)
    assert not db.audit and not db.effects


def test_publication_revoked_after_acceptance_never_reaches_the_worker(connection, monkeypatch):
    app, db, task, _ = recovery_trace(connection[:3], monkeypatch, "publication.update")
    execute = db.execute

    def revoke_after_receipt(query, params=()):
        result = execute(query, params)
        if "INSERT INTO idempotency_key_record" in query:
            db.publication_grants.remove("publication.read")
        return result

    monkeypatch.setattr(db, "execute", revoke_after_receipt)
    assert submit(app, task)[0] == 403
    assert len(db.audit) == 1 and not db.effects
    assert submit(app, task)[0] == 403
    assert not db.effects


@pytest.mark.parametrize("change, expected", [
    ("elapsed", 403), ("rebound", 403), ("work.trace", 403), ("publication.read", 403), ("revision", 409),
])
def test_publication_rechecks_after_waiting_for_source(connection, monkeypatch, change, expected):
    config, db, users, connector = connection
    expiry = (db.today + timedelta(minutes=1)).isoformat()
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expiry)
    app, db, task, _ = recovery_trace(connection[:3], monkeypatch, "publication.update")
    execute = db.execute

    def change_during_lookup(query, params=()):
        result = execute(query, params)
        if db.keys and "JOIN LATERAL" in query and "source(status)" in query:
            monkeypatch.setattr(db, "execute", execute)
            if change == "elapsed":
                db.transaction_time = db.today + timedelta(minutes=1)
            elif change == "rebound":
                config["onboarding"].connectors[ACCOUNT] = Mock(account=connector.account)
            elif change == "revision":
                db.operation["revision"] += 1
            else:
                db.publication_grants.remove(change)
        return result

    monkeypatch.setattr(db, "execute", change_during_lookup)
    assert submit(app, task)[0] == expected
    assert len(db.keys) == len(db.audit) == 1 and not db.effects
    assert db.operation["status"] == "UNKNOWN"


def test_schedule_without_current_selection_cannot_use_generic_recovery(connection, monkeypatch):
    config, db, users, _ = connection
    app, db, task, _ = recovery_trace((config, db, users), monkeypatch, "publication.update")
    db.operation["request_snapshot"]["publication_id"] = str(uuid4())
    assert inspect(app, task)[1]["available_actions"] == []
    assert submit(app, task)[0] == 403
    assert not db.effects and not db.audit


def test_revoke_while_reserving_notice_rolls_back_before_send(merchant, monkeypatch):
    app, db, task, _ = recovery_trace(merchant, monkeypatch, "notification.send")
    reserve = delivery.review

    def revoked(conn, **kwargs):
        result = reserve(conn, **kwargs)
        if "attempt_id" in result:
            db.role = "OPERATOR"
        return result

    monkeypatch.setattr(delivery, "review", revoked)
    assert submit(app, task, "resend")[0] == 403
    assert not db.effects and len(db.audit) == 1


@pytest.mark.parametrize("operation,action", [
    ("booking.create", "reconcile"), ("aftercare.refund", "reconcile"),
    ("publication.update", "reconcile"), ("notification.send", "resend"),
])
def test_external_fact_survives_revocation_without_disclosing_it(connection, monkeypatch, operation, action):
    app, db, task, _ = recovery_trace(connection[:3], monkeypatch, operation)

    class WithdrawAfterCall(list):
        def append(self, result):
            super().append(result)
            db.allowed = False

    db.effects = WithdrawAfterCall()
    assert submit(app, task, action)[0] == 403
    assert submit(app, task, action)[0] == 403
    db.allowed = True
    assert submit(app, task, action) == inspect(app, task)
    assert len(db.effects) == len(db.audit) == 1 and db.operation["revision"] == 5


@pytest.mark.parametrize("route", ["ordinary", "scheduled", "mixed", "refused", "no_selection", "no_actions"])
def test_managed_worker_commits_to_one_publication_route(connection, monkeypatch, route):
    config, db, users, _ = connection
    if route != "no_selection":
        session = StoreSession(db, organization_id=config["organization_id"], actor_id=ACTOR["actor_id"])
        scope = session.switch(TENANT)
        config["sessions"].selected_store = lambda _: nullcontext((session, scope))
    app, db, task, work = recovery_trace((config, db, users), monkeypatch, "publication.update")
    db.publication_grants.add("publication.tick")
    group = dict(db.operation, kind="GROUP", id=str(uuid4()))
    scheduled = dict(db.operation, id=str(uuid4()), request_snapshot={"publication_id": str(uuid4())})
    rows = [group]
    if route in ("ordinary", "mixed"):
        rows.append(db.operation)
    if route not in ("ordinary", "no_actions"):
        rows.append(scheduled)
    monkeypatch.setattr(recovery, "list_tasks_for_work", lambda *_a, **_kw: rows)
    monkeypatch.setattr(config["repository"], "short_tx", lambda _t: nullcontext(db))
    monkeypatch.setattr(config["repository"], "get_work", lambda t, w: {"id": w})
    ordinary, periodic = Mock(return_value={"id": work}), Mock()
    monkeypatch.setattr(recovery.WorkbenchService, "run_worker_tick", ordinary)
    monkeypatch.setattr(recovery.publications, "run_due", periodic)
    if route == "refused":
        periodic.side_effect = PermissionError

    def tick():
        return app.run_worker("Bearer merchant", "publication", work_id=work)

    if route in ("ordinary", "scheduled"):
        assert tick() == {"id": work}
    elif route in ("mixed", "no_actions"):
        with pytest.raises(recovery.VersionConflictError):
            tick()
    else:
        with pytest.raises(PermissionError):
            tick()
    assert ordinary.call_count == int(route == "ordinary")
    assert periodic.call_count == int(route in ("scheduled", "refused"))
    with pytest.raises(PermissionError):
        app._workbench._connector_resolver(TENANT, scheduled)
    assert not db.effects


def test_unsubmitted_publication_cannot_acquire_a_read_attempt(connection, monkeypatch):
    app, db, task, _ = recovery_trace(connection[:3], monkeypatch, "publication.update")
    db.receipt = False
    assert inspect(app, task)[1]["available_actions"] == []
    assert submit(app, task)[0] == 403
    assert not db.keys and not db.audit and not db.effects


def test_resend_replay_rechecks_sender_and_bound_notice_channel(merchant, monkeypatch):
    app, db, task, _ = recovery_trace(merchant, monkeypatch, "notification.send")
    db.sender.source = dict(connector_account_id=str(uuid4()), environment="PRODUCTION", producer="notice")
    assert submit(app, task, "resend")[0] == 403
    assert not db.keys and not db.effects
    db.sender.source["connector_account_id"] = ACCOUNT
    assert submit(app, task, "resend")[0] == 200
    db.authorized = False
    assert submit(app, task, "resend")[0] == 403
    db.authorized = True
    db.sender.source["producer"] = "changed"
    assert submit(app, task, "resend")[0] == 403
    assert len(db.effects) == len(db.audit) == 1


def test_work_trace_retains_original_fee_scale_and_bigint(merchant, monkeypatch):
    config, db, _ = merchant
    work, fee = str(uuid4()), str(uuid4())
    config["threads"] = replace(config["threads"], authorize=lambda c, user, wid, action:
                                (user.tenant_id, wid, action) == (TENANT, work, "work.trace"))
    execute = db.execute
    charge = {"id": fee, "usage_kind": "WORK_COMPLETED", "amount_minor_units": "9007199254740993",
              "currency": "JPY", "currency_scale_ref": "iso4217-JPY", "source_id": work}

    def sql(query, params=()):
        if "FROM work w JOIN case_record c" in query:
            assert params == (TENANT, work)
            return _FakeResult((db.case, "COMPLETED", 5, 2, {}, "上架行程", "IMPROVEMENT"))
        if query.startswith("SELECT to_jsonb(item)"):
            assert params == {"tenant": TENANT, "case": db.case, "work": work}
            if "FROM business_fee_charge" in query:
                assert "amount_minor_units::text" in query and "currency_scale_ref" in query
                assert "WHERE tenant_id=%(tenant)s" in query and "work_id=%(work)s" in query
                return _FakeResult(rows=[(charge,)])
            return _FakeResult(rows=[])
        if "FROM thread_case" in query:
            return _FakeResult(rows=[])
        return execute(query, params)

    monkeypatch.setattr(db, "execute", sql)
    app = create_application(**config)
    assert call(app, "GET", f"/v1/journeys/{uuid4()}/trace")[0] == 403
    status, result, _ = call(app, "GET", f"/v1/journeys/{work}/trace")
    assert status == 200 and result["fees"] == [charge]
