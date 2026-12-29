"""商家與旅客經原 HTTP 入口，付款與權威來源使用售後測試替身，資料列及交易使用 PostgreSQL。"""
from dataclasses import replace

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock

from db.repository import case_repository, db, full_v1
from services.aftercare.service import operation_key
from services.application.http import AuthenticatedContext, StaticSessionResolver, _HttpError
from services.application.refunds import RefundRoute
from services.application.threads import ThreadRuntime, create_application
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_aftercare.test_thread_tools_pg import prepare
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_organization.test_lifecycle import install, stores  # noqa: F401
from tests.db.full_v1_schema.test_thread import uid


def accept_full_refund(app, merchant, source, work, original, amount, *, traveler="traveler", key="test",
                       traveler_work=None):
    """同一份試算先由店長核准例外，再由已驗證的原旅客確認。"""
    def post(path, body=None, token="merchant", req_key=key, nonce=None):
        headers = {"HTTP_IDEMPOTENCY_KEY": req_key}
        if nonce:
            headers["HTTP_X_APPROVAL_NONCE"] = nonce
        return _call(app, "/v1/" + path, token, method="POST", body=body or {}, headers=headers)

    intake = f"journeys/{work}/refund"
    status, preview = post(intake, original)
    assert status == 200 and preview["status"] == "WAITING_DECISION" and preview["amount"] == amount
    assert post(intake, original) == (status, preview)
    assert post(intake, dict(original, payment_id=uid()))[0] == 400
    pid = preview["preview_id"]
    status, pending = _call(app, "/v1/decisions", "merchant")
    assert status == 200 and [entry["id"] for entry in pending["items"]] == [pid]
    base = f"refunds/{pid}/"
    assert post(base + "challenge", token="foreign")[0] == 404
    assert post(base + "challenge", token="wrong-session")[0] == 403
    assert post(base + "challenge", token=traveler)[0] == 409
    if traveler_work:
        path = "/v1/traveler/works/" + traveler_work
        assert "refund_preview" not in _call(app, path, traveler)[1]
    status, shown = post(base + "challenge")
    assert status == 200 and shown["status"] == "PENDING" and shown["can_decide"]
    decision = {k: shown[k] for k in ("id", "revision", "payload_hash")}
    body = dict(decision, option="APPROVE_EXCEPTION")
    accepted = post(base + "decide", body, nonce=shown["nonce"])
    assert accepted[0] == 200 and accepted[1]["status"] == "WAITING_CONSENT"
    assert post(base + "decide", body, nonce=shown["nonce"]) == accepted
    source.merchant = (merchant.actor, ("session:" + merchant.session_id, pid, source.item))
    status, card = post(base + "challenge", token=traveler)
    assert status == 200 and card["order_id"] == original["order_id"] and card["amount"] == amount
    if traveler_work:
        status, before = _call(app, path, traveler)
        assert status == 200 and before["refund_preview"] == {k: v for k, v in card.items() if k != "nonce"}
        assert card["route"] == "original" and card["consent_status"] == "PENDING"
    consent = dict({k: card[k] for k in ("id", "revision", "payload_hash")}, option="accept")
    for _ in range(2):
        assert post(base + "confirm", consent, traveler, nonce=card["nonce"]) == (
            200, {"preview_id": pid, "status": "ACCEPTED"})
    if traveler_work:
        status, after = _call(app, path, traveler)
        assert status == 200 and after["refund_preview"] == dict(before["refund_preview"], consent_status="ACCEPTED")
        assert not after["order"]["refunds"]
    assert not source.calls
    return pid


def test_managed_refund_uses_one_payment_and_recovers_the_original_key(conn, stores, app_database_url):  # noqa: F811
    manager, north, south, _ = stores
    actor, tenant, work = manager.actor, north["store"], north["work"]
    source, selection, _, _ = prepare(conn, (actor, north, south), purpose="REFUND")
    payment = source.approved["plan"]["order"]["payment"]
    source.actor = actor
    source.changes.update(amount=1800, available_balance=1800, budget_limit=1800,
                          ticket=dict(state="UNUSED", issuer_evidence="original", allowed=["REFUND"], refundable=1800))
    original = dict(order_id=north["order"], payment_id=payment["id"])
    route = RefundRoute(source, source, "MOCK", payment["collector"], source.connector)
    link = selection.binding
    merchant = AuthenticatedContext(tenant, dict(actor_kind="EMPLOYEE", actor_id=actor), "MERCHANT_USER",
                                    frozenset({"workbench:read", "workbench:write"}), session_id=uid())
    traveler = AuthenticatedContext(tenant, source.subject, "TRAVELER", frozenset({"traveler:refund:confirm"}),
                                    session_id=link["session"]["id"])
    sessions = StaticSessionResolver({
        "merchant": merchant, "traveler": traveler, "wrong-session": replace(traveler, session_id=uid()),
        "foreign": replace(merchant, tenant_id=south["store"]),
    })
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    threads = ThreadRuntime(repo._connection_factory, lambda c, ctx, wid, action: wid == work, "MOCK")

    def resolve(c, scope, wid, order, pay):
        assert (scope, wid, order, pay) == (tenant, work, north["order"], payment["id"])
        return route

    def rebuild():
        return create_application(
            sessions=sessions, repository=repo, threads=threads,
            environment="MOCK", connector=OtaDelayedPublicationMock(), refund_source=resolve,
            traveler_binding=lambda *_, purpose: link if purpose == "REFUND" else None)

    app = rebuild()

    # 售後服務本身的另一份試算並未由此應用接受，不得借用它的旅客或原付款。
    assert _call(app, f"/v1/refunds/{selection.preview}/challenge", "traveler", method="POST", body={})[0] == 404
    # 原單只記 CAPTURED 仍不足以證明這是指定的付款。補齊原交易對應後才可試算。
    assert _call(app, f"/v1/journeys/{work}/refund", "merchant", method="POST", body=original,
                 headers={"HTTP_IDEMPOTENCY_KEY": "missing-payment-link"})[0] == 403
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        conn.execute("""UPDATE order_record SET payment_collector_account=%s,payment_external_transaction_id=%s,
            payment_captured_amount_minor_units=%s,payment_captured_currency=total_currency
            WHERE tenant_id=%s AND id=%s""", (payment["collector"], payment["transaction"],
                                              str(payment["captured"]), tenant, north["order"]))
    accept_full_refund(app, merchant, source, work, original, 1800)
    source.replies = ["TIMEOUT", "PENDING", "SUCCEEDED"]
    assert rebuild().run_worker("Bearer merchant", "refund") == 1
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("""SELECT state,payment_id::text,amount_minor_units FROM refund
            WHERE tenant_id=%s""", (tenant,)).fetchall() == [("UNKNOWN", payment["id"], 1800)]
    # 同意或批准失效只禁止新送件，原鍵查核不需重建旅客會話或重新核准。
    source.merchant, link = None, None
    assert [rebuild().run_worker("Bearer merchant", "refund") for _ in range(3)] == [1, 1, 0]
    assert [name for name, _ in source.calls] == ["submit", "lookup", "lookup"]
    assert len({key for _, key in source.calls}) == 1
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("""SELECT refunded_amount_minor_units,reserved_amount_minor_units FROM payment
            WHERE tenant_id=%s AND id=%s""", (tenant, payment["id"])).fetchone() == (1800, 0)
    with pytest.raises(PermissionError):
        rebuild()._refunds.consume(tenant, context=replace(merchant, tenant_id=south["store"]))


def _setup_second_case_in_store(conn, actor, north):
    """在同一個據點建立第二筆獨立的案件、工作、報價與已收款訂單。"""
    tenant = north["store"]
    case_id, work_id, quote_id, order_id, conversation_id = (uid() for _ in range(5))
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        case_repository.create_case(
            conn, tenant_id=tenant, case_id=case_id, case_type="BOOKING", demand_revision=1,
            current_owner=dict(actor_kind="EMPLOYEE", actor_id=actor), next_step={"summary": "同店第二案"},
        )
        conn.execute(
            "INSERT INTO case_conversation (tenant_id,case_id,conversation_id) VALUES (%s,%s,%s)",
            (tenant, case_id, conversation_id),
        )
        conn.execute(
            """INSERT INTO work (tenant_id,id,case_id,work_type,objective,
               completion_contract_version,completion_conditions,principal,status)
               VALUES (%s,%s,%s,'BOOKING','同店第二筆退款','v1','{}','{}','RUNNING')""",
            (tenant, work_id, case_id),
        )
        conn.execute(
            """INSERT INTO quote_snapshot (tenant_id,id,case_id,content,content_hash,
               total_amount_minor_units,total_currency,total_currency_scale_ref)
               VALUES (%s,%s,%s,'{"promise":"原條件"}',repeat('b',64),'1800','TWD','iso4217-TWD')""",
            (tenant, quote_id, case_id),
        )
        conn.execute(
            """INSERT INTO order_record (tenant_id,id,case_id,quote_id,status,
               total_amount_minor_units,total_currency,total_currency_scale_ref,
               supplier_booking_status,payment_status)
               VALUES (%s,%s,%s,%s,'CONFIRMED','1800','TWD','iso4217-TWD','CONFIRMED','CAPTURED')""",
            (tenant, order_id, case_id, quote_id),
        )
    return dict(north, case=case_id, work=work_id, quote=quote_id, order=order_id, conversation=conversation_id)


def _setup_two_refund_cases(conn, manager, north, south, app_database_url):
    actor, tenant = manager.actor, north["store"]
    second = _setup_second_case_in_store(conn, actor, north)
    merchant = AuthenticatedContext(
        tenant, dict(actor_kind="EMPLOYEE", actor_id=actor), "MERCHANT_USER",
        frozenset({"workbench:read", "workbench:write"}), session_id=uid(),
    )
    sessions_map = {
        "merchant": merchant,
        "wrong-session": replace(merchant, session_id=uid()),
        "foreign": replace(merchant, tenant_id=south["store"]),
    }
    cases = []
    for idx, loc in enumerate((north, second), 1):
        source, selection, _, _ = prepare(conn, (actor, loc, south), purpose="REFUND")
        payment = source.approved["plan"]["order"]["payment"]
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            conn.execute(
                """UPDATE order_record SET payment_collector_account=%s,payment_external_transaction_id=%s,
                   payment_captured_amount_minor_units=%s,payment_captured_currency=total_currency
                   WHERE tenant_id=%s AND id=%s""",
                (payment["collector"], payment["transaction"], str(payment["captured"]), tenant, loc["order"]),
            )
        source.actor = actor
        source.changes.update(
            budget="original:" + payment["id"],
            amount=1800,
            available_balance=1800,
            budget_limit=1800,
            limit=60,
            ticket=dict(state="UNUSED", issuer_evidence="original", allowed=["REFUND"], refundable=1800),
        )
        link = selection.binding
        token = f"traveler-{idx}"
        sessions_map[token] = AuthenticatedContext(
            tenant, source.subject, "TRAVELER", frozenset({"traveler:refund:confirm"}),
            session_id=link["session"]["id"],
        )
        cases.append(dict(
            loc=loc, source=source, payment=payment, link=link,
            original=dict(order_id=loc["order"], payment_id=payment["id"]),
            route=RefundRoute(source, source, "MOCK", payment["collector"], source.connector),
            traveler=token, key=f"case-{idx}",
        ))
    sessions_map["wrong-session"] = replace(sessions_map["traveler-1"], session_id=uid())
    sessions = StaticSessionResolver(sessions_map)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    revoked_works = set()
    paused_works = set()
    by_work = {item["loc"]["work"]: item for item in cases}

    def auth_fn(_c, _ctx, wid, _action):
        return wid in by_work and wid not in revoked_works

    def resolve(_c, scope, wid, order, pay):
        item = by_work.get(wid)
        if not item or wid in paused_works:
            return None
        assert (scope, order, pay) == (tenant, item["loc"]["order"], item["payment"]["id"])
        return item["route"]

    def bind_fn(_c, _ctx, wid, *, purpose):
        item = by_work.get(wid)
        return item["link"] if item and purpose == "REFUND" else None

    threads = ThreadRuntime(repo._connection_factory, auth_fn, "MOCK")

    def rebuild():
        return create_application(
            sessions=sessions, repository=repo, threads=threads, environment="MOCK",
            connector=OtaDelayedPublicationMock(), refund_source=resolve, traveler_binding=bind_fn,
        )

    app = rebuild()
    for item in cases:
        item["pid"] = accept_full_refund(
            app, merchant, item["source"], item["loc"]["work"], item["original"], 1800,
            traveler=item["traveler"], key=item["key"],
        )
    cases.sort(key=lambda item: item["pid"])
    bad, good = cases[0], cases[1]
    assert bad["pid"] < good["pid"]
    return tenant, actor, bad, good, revoked_works, paused_works, rebuild


@pytest.mark.parametrize("failure,expected_exc", [
    ("revoked_work", PermissionError),
    ("paused_source", _HttpError),
])
def test_managed_refund_dispatch_isolates_blocked_case_and_resumes_with_same_key(
        conn, stores, app_database_url, failure, expected_exc):  # noqa: F811
    manager, north, south, _ = stores
    tenant, actor, bad, good, revoked_works, paused_works, rebuild = _setup_two_refund_cases(
        conn, manager, north, south, app_database_url
    )
    (revoked_works if failure == "revoked_work" else paused_works).add(bad["loc"]["work"])
    good["source"].replies = ["SUCCEEDED"]
    bad["source"].replies = ["SUCCEEDED"]

    for _ in range(2):
        with pytest.raises(expected_exc):
            rebuild().run_worker("Bearer merchant", "refund")
    assert [op for op, _ in good["source"].calls] == ["submit"]
    assert bad["source"].calls == []
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute(
            "SELECT state FROM refund WHERE tenant_id=%s AND payment_id=%s",
            (tenant, good["payment"]["id"]),
        ).fetchall() == [("SUCCEEDED",)]
        assert conn.execute(
            "SELECT refunded_amount_minor_units,reserved_amount_minor_units FROM payment WHERE tenant_id=%s AND id=%s",
            (tenant, good["payment"]["id"]),
        ).fetchone() == (1800, 0)
        assert conn.execute(
            "SELECT count(*) FROM remedy_action WHERE tenant_id=%s AND preview_id=%s",
            (tenant, bad["pid"]),
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM refund WHERE tenant_id=%s AND payment_id=%s",
            (tenant, bad["payment"]["id"]),
        ).fetchone() == (0,)

    revoked_works.clear()
    paused_works.clear()
    assert rebuild().run_worker("Bearer merchant", "refund") == 1
    assert rebuild().run_worker("Bearer merchant", "refund") == 0
    assert [op for op, _ in bad["source"].calls] == ["submit"]
    assert [op for op, _ in good["source"].calls] == ["submit"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        plan_bad, = conn.execute(
            "SELECT preview_payload FROM remedy_preview WHERE tenant_id=%s AND id=%s",
            (tenant, bad["pid"]),
        ).fetchone()
        expected_key = operation_key(plan_bad["order"], "REFUND", plan_bad["source"])
        assert bad["source"].calls[0][1] == expected_key
        assert conn.execute(
            "SELECT state,business_key FROM refund WHERE tenant_id=%s AND payment_id=%s",
            (tenant, bad["payment"]["id"]),
        ).fetchall() == [("SUCCEEDED", expected_key)]


@pytest.mark.parametrize("failure,expected_exc", [
    ("revoked_work", PermissionError),
    ("paused_source", _HttpError),
])
def test_managed_refund_reconcile_isolates_blocked_case_and_resumes_with_original_key(
        conn, stores, app_database_url, failure, expected_exc):  # noqa: F811
    manager, north, south, _ = stores
    tenant, actor, bad, good, revoked_works, paused_works, rebuild = _setup_two_refund_cases(
        conn, manager, north, south, app_database_url
    )
    bad["source"].replies = ["TIMEOUT", "SUCCEEDED"]
    good["source"].replies = ["TIMEOUT", "SUCCEEDED"]
    assert rebuild().run_worker("Bearer merchant", "refund") == 2
    bad_key = bad["source"].calls[0][1]
    good_key = good["source"].calls[0][1]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        for item in (bad, good):
            assert conn.execute(
                "SELECT state FROM refund WHERE tenant_id=%s AND payment_id=%s",
                (tenant, item["payment"]["id"]),
            ).fetchall() == [("UNKNOWN",)]

    (revoked_works if failure == "revoked_work" else paused_works).add(bad["loc"]["work"])
    for _ in range(2):
        with pytest.raises(expected_exc):
            rebuild().run_worker("Bearer merchant", "refund")
    assert good["source"].calls == [("submit", good_key), ("lookup", good_key)]
    assert bad["source"].calls == [("submit", bad_key)]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute(
            "SELECT state FROM refund WHERE tenant_id=%s AND payment_id=%s",
            (tenant, good["payment"]["id"]),
        ).fetchall() == [("SUCCEEDED",)]
        assert conn.execute(
            "SELECT state FROM refund WHERE tenant_id=%s AND payment_id=%s",
            (tenant, bad["payment"]["id"]),
        ).fetchall() == [("UNKNOWN",)]

    revoked_works.clear()
    paused_works.clear()
    assert rebuild().run_worker("Bearer merchant", "refund") == 1
    assert rebuild().run_worker("Bearer merchant", "refund") == 0
    assert bad["source"].calls == [("submit", bad_key), ("lookup", bad_key)]
    assert good["source"].calls == [("submit", good_key), ("lookup", good_key)]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute(
            "SELECT state,business_key FROM refund WHERE tenant_id=%s AND payment_id=%s",
            (tenant, bad["payment"]["id"]),
        ).fetchall() == [("SUCCEEDED", bad_key)]
