"""只替代資料庫讀取和登入來源，走 WSGI、旅客投影及既有授權判定。"""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from db.repository import work_repository
from services.application.http import AuthenticatedContext
from services.application.threads import ThreadRuntime, create_application
from services.workbench.repository import PostgresWorkbenchRepository
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.authorization.test_identity_link import (
    Authority, END, NOW, OTHER_TENANT, TENANT, binding, identity_link, ref,
)


@pytest.fixture
def read(monkeypatch):
    purpose = "traveler:work:read"
    grant = Authority(dict(identity_link(), purpose=purpose))
    current = dict(binding(), purpose=purpose, environment="PRODUCTION")
    actor = dict(actor_kind="CUSTOMER", actor_id=current["subject"]["id"])
    session = AuthenticatedContext(TENANT, actor, "TRAVELER", frozenset({purpose}), END, current["session"]["id"])
    work = dict(tenant_id=TENANT, id=current["work"]["id"], case_id=current["case"]["id"], work_type="BOOKING",
                principal=actor, status="WAITING_EXTERNAL", revision=3, objective="內部資料")
    conn = Mock()
    orders = [(current["resource"]["id"], "PENDING", "UNKNOWN", "PENDING", False)]
    revisions = (2, 1, 1, 3)

    def sql(query, *params):
        result = Mock()
        if "FROM work_context" in query:
            result.fetchall.return_value = orders
        elif "JOIN refund r" in query:
            assert params[0] == (TENANT, work["case_id"], current["resource"]["id"])
            assert "n.evidence" in query and "n.business_key='result:'||r.remedy_action_id::text" in query
            result.fetchall.return_value = [
                ("UNKNOWN", "21", "EUR", "iso4217-EUR", None, None),
                ("PENDING", "93", "EUR", "iso4217-EUR", None, None),
                ("SUCCEEDED", "47", "EUR", "iso4217-EUR", "FAILED", None),
                ("SUCCEEDED", "51", "EUR", "iso4217-EUR", "DELIVERED", {}),
                ("SUCCEEDED", "61", "EUR", "iso4217-EUR", "DELIVERED", {"receipt": "private-proof"}),
            ]
        elif "FROM work_event" in query:
            result.fetchall.return_value = []
        elif "FROM tenant" in query:
            result.fetchone.return_value = TENANT, "PRODUCTION"
        elif "FROM case_record" in query:
            result.fetchone.return_value = revisions
        else:
            pytest.fail(query)
        return result

    conn.execute.side_effect = sql
    monkeypatch.setattr(work_repository, "get_work", Mock(return_value=work))
    monkeypatch.setattr(PostgresIdentityLinkReader, "read", lambda self: grant.read())
    # 以目前連結的授權時間驗證登入效期，測試時鐘與執行日無關。
    clock = Mock()
    clock.now.return_value = datetime.fromisoformat(NOW.replace("Z", "+00:00"))
    monkeypatch.setattr("services.application.threads.datetime", clock)
    repo = PostgresWorkbenchRepository(lambda: nullcontext(conn), actor_id=ref(50)["id"])
    monkeypatch.setattr(repo, "short_tx", lambda tenant: nullcontext(conn))
    sessions = SimpleNamespace(resolve=lambda token: session)
    app = create_application(
        sessions=sessions, repository=repo, traveler_binding=lambda *_, purpose: current if purpose == "traveler:work:read" else None,
        connector=SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")),
        threads=ThreadRuntime(lambda: nullcontext(conn), lambda *_: False, "PRODUCTION",
                              provider_allowed=lambda *_: False),
    )

    def request(**changes):
        nonlocal session
        session = replace(session, **changes)
        return call(app, "GET", "/v1/traveler/works/" + ref(14)["id"], token="traveler")[:2]

    return request, current, grant, orders


def test_managed_factory_does_not_accept_offline_authorization_or_an_unbound_traveler():
    def no_io():
        pytest.fail("缺少有效授權時不可進入工作交易")

    customer = AuthenticatedContext(TENANT, dict(actor_kind="CUSTOMER", actor_id=ref(6)["id"]),
                                    "TRAVELER", frozenset({"traveler:work:read"}), session_id=ref(8)["id"])
    config = dict(
        sessions=SimpleNamespace(resolve=lambda _: customer),
        repository=PostgresWorkbenchRepository(no_io, actor_id=ref(50)["id"]),
        connector=SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")),
        threads=ThreadRuntime(no_io, lambda *_: False, "PRODUCTION", provider_allowed=lambda *_: False),
    )
    with pytest.raises(ValueError):
        create_application(**config, mock_traveler_authorization=lambda *_: True)
    with pytest.raises(ValueError):
        create_application(**config, traveler_binding={})
    target = create_application(**config)
    assert call(target, "GET", "/v1/traveler/works/" + ref(14)["id"])[0] == 403


def test_one_directory_receives_only_the_purpose_selected_by_the_service():
    no_io = Mock(side_effect=AssertionError("未授權或尚未組裝不應存取資料"))
    session = AuthenticatedContext(TENANT, dict(actor_kind="EMPLOYEE", actor_id=ref(50)["id"]),
        "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}), session_id=ref(8)["id"])
    config = dict(
        sessions=SimpleNamespace(resolve=lambda _: session),
        repository=PostgresWorkbenchRepository(no_io, actor_id=session.actor["actor_id"]),
        connector=SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")),
        threads=ThreadRuntime(no_io, lambda *_: False, "PRODUCTION", provider_allowed=lambda *_: False),
    )
    directory = Mock(side_effect=lambda *_, purpose: purpose)
    for source in ("booking_source", "refund_source"):
        with pytest.raises(ValueError):
            create_application(**config, **{source: no_io})
        with pytest.raises(ValueError):
            create_application(**config, traveler_binding=directory, **{source: {}})
    read_only = create_application(**config, traveler_binding=directory)
    for path in ("journeys/w/book", "journeys/w/inquire", "journeys/w/refund",
                 "bookings/w/challenge", "refunds/p/challenge", "decisions"):
        status, body, _ = call(read_only, "GET" if path == "decisions" else "POST", "/v1/" + path)
        assert status == 422 and body["code"] == "CAPABILITY_UNAVAILABLE"
    session = AuthenticatedContext(TENANT, dict(actor_kind="CUSTOMER", actor_id=ref(6)["id"]), "TRAVELER",
        frozenset({"traveler:work:read", "traveler:booking:confirm", "traveler:refund:confirm"}),
        session_id=ref(8)["id"])
    for sources in ({}, {"booking_source": no_io}, {"refund_source": no_io}):
        app = create_application(**config, traveler_binding=directory, **sources)
        assert call(app, "GET", "/v1/context")[0] == 403
    app = create_application(**config, traveler_binding=directory, booking_source=no_io, refund_source=no_io)
    assert call(app, "GET", "/v1/context")[0] == 200
    conn, work = object(), ref(14)["id"]
    assert app._booking.binding(conn, session, work) == "BOOK"
    assert app._refunds.binding(conn, session, work) == "REFUND"
    session = replace(session, capabilities=session.capabilities | {"workbench:read"})
    assert call(app, "GET", "/v1/context")[0] == 403
    no_io.assert_not_called()


@pytest.mark.parametrize("change", [dict(revoked_at=NOW), dict(expires_at=NOW)])
def test_order_is_bound_to_the_work_and_rechecked_on_every_read(read, change):
    request, _, grant, _ = read
    assert request() == (200, dict(status="WAITING_EXTERNAL", work_id=ref(14)["id"], order_ref=ref(9)["id"],
        next_step="請依通知接續", order=dict(status="PENDING", supplier_booking_status="UNKNOWN",
                                            payment_status="PENDING", refunds=[])))
    grant.link.update(change)
    assert request()[0] == 403
    assert grant.reads == 2


def test_missing_and_ambiguous_order_links(read):
    request, current, grant, orders = read
    orders.clear()
    assert request()[0] == 403
    grant.link["resource"] = current["resource"] = current["work"]
    status, view = request()
    assert status == 200 and view["order_ref"] is None and "order" not in view and "booking" not in view
    orders.append((None,))
    assert request()[0] == 403
    orders[:] = [(ref(9)["id"],), (ref(15)["id"],)]
    assert request()[0] == 403


def test_refunds_show_pending_unknown_and_failed_notification_independently(read):
    request, _, grant, orders = read
    orders[:] = [(ref(9)["id"], "CONFIRMED", "CONFIRMED", "CAPTURED", False)]
    status, view = request()
    assert status == 200
    assert view["order"] == dict(status="CONFIRMED", supplier_booking_status="CONFIRMED", payment_status="CAPTURED",
        refunds=[dict(state=state, amount_minor_units=amount, currency="EUR", currency_scale_ref="iso4217-EUR",
                      notification=notification) for state, amount, notification in (
            ("UNKNOWN", "21", None), ("PENDING", "93", None), ("SUCCEEDED", "47", "FAILED"),
            ("SUCCEEDED", "51", None), ("SUCCEEDED", "61", "DELIVERED"))])
    grant.link.update(revoked_at=NOW)
    assert request()[0] == 403


@pytest.mark.parametrize("changed", [
    dict(purpose="BOOK"), dict(subject=ref(60)), dict(environment="MOCK"),
    dict(case=ref(61)), dict(work=ref(62)), dict(resource=ref(63)),
    dict(session=ref(64)), dict(demand_revision=2), dict(work_revision=2), dict(link_revision=2),
])
def test_grant_must_cover_this_exact_request(read, changed):
    request, current, _, _ = read
    current.update(changed)
    assert request()[0] == 403


@pytest.mark.parametrize("changed, expected", [
    (dict(actor=dict(actor_kind="CUSTOMER", actor_id=ref(65)["id"])), 404),
    (dict(tenant_id=OTHER_TENANT), 404), (dict(actor=dict(actor_kind="EMPLOYEE", actor_id=ref(4)["id"])), 403),
    (dict(subject_kind="MERCHANT_USER"), 403), (dict(capabilities=frozenset()), 403),
    (dict(session_id=None), 403), (dict(expires_at=NOW), 401),
    (dict(capabilities=frozenset({"traveler:work:read", "workbench:read"})), 403),
    (dict(capabilities=frozenset({"traveler:work:read", "journeys:offline"})), 403),
])
def test_traveler_must_have_current_access(read, changed, expected):
    request, *_ = read
    assert request(**changed)[0] == expected
