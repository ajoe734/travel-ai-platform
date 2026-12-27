"""商家與旅客經原 HTTP 入口，付款與權威來源使用售後測試替身，資料列及交易使用 PostgreSQL。"""
from dataclasses import replace

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock

from db.repository import db, full_v1
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.refunds import RefundRoute
from services.application.threads import ThreadRuntime, create_application
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_aftercare.test_thread_tools_pg import prepare
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_organization.test_lifecycle import install, stores  # noqa: F401
from tests.db.full_v1_schema.test_thread import uid


def accept_full_refund(app, merchant, source, work, original, amount):
    """同一份試算先由店長核准例外，再由已驗證的原旅客確認。"""
    def post(path, body=None, token="merchant", key="test", nonce=None):
        headers = {"HTTP_IDEMPOTENCY_KEY": key}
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
    assert post(base + "challenge", token="traveler")[0] == 409
    status, shown = post(base + "challenge")
    assert status == 200 and shown["status"] == "PENDING" and shown["can_decide"]
    decision = {k: shown[k] for k in ("id", "revision", "payload_hash")}
    body = dict(decision, option="APPROVE_EXCEPTION")
    accepted = post(base + "decide", body, nonce=shown["nonce"])
    assert accepted[0] == 200 and accepted[1]["status"] == "WAITING_CONSENT"
    assert post(base + "decide", body, nonce=shown["nonce"]) == accepted
    source.merchant = (merchant.actor, ("session:" + merchant.session_id, pid, source.item))
    status, card = post(base + "challenge", token="traveler")
    assert status == 200 and card["order_id"] == original["order_id"] and card["amount"] == amount
    consent = dict({k: card[k] for k in ("id", "revision", "payload_hash")}, option="accept")
    for _ in range(2):
        assert post(base + "confirm", consent, "traveler", nonce=card["nonce"]) == (
            200, {"preview_id": pid, "status": "ACCEPTED"})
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
