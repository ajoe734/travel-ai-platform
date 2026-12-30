"""正式受管 WSGI。合成登入、DB 連線及來源，跨交易結果另由 PostgreSQL 案例核對。"""
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

from services.application.http import AuthenticatedContext, _HttpError
from services.application.threads import create_application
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


def test_support_login_cannot_borrow_merchant_authority(merchant, monkeypatch):
    config, db, users = merchant
    support = AuthenticatedContext(TENANT, ACTOR, "SUPPORT", frozenset({"support.inspect"}), session_id=str(uuid4()))
    for override in (dict(session_id=None), dict(capabilities={"support.inspect", "workbench:read"}),
                     dict(actor=dict(ACTOR, actor_kind="CUSTOMER"))):
        with pytest.raises(ValueError):
            replace(support, **override)
    users["Bearer agent"] = support
    app = create_application(**config)
    for method, path in (("GET", "/v1/support"), ("GET", "/v1/settings"), ("POST", "/v1/support/resend"),
                         ("POST", "/v1/support/reconcile"), ("POST", "/v1/settings/permissions")):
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
