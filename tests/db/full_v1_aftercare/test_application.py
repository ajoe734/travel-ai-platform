"""正式交易與 repository。只模擬可信來源、身分證據及外部回執。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from psycopg.pq import TransactionStatus

from db.repository import db
from services.aftercare.complaints import Complaints
from services.aftercare.service import Aftercare, delivery_receipt, delivery_target
from tests.db.test_credit_remedy import _account


def uid():
    return str(uuid4())


class Source:
    def __init__(self, actor, conn):
        self.actor, self.conn = actor, conn
        self.connector, self.item = uid(), uid()
        self.calls = []
        self.replies = []
        self.changes = {}
        self.subject = dict(actor_kind="CUSTOMER", actor_id=uid())
        self.approved = None

    def permits(self, conn, actor, purpose, resource):
        return actor == self.actor

    def current(self, conn, actor, order, operation, option):
        source = dict(subject=self.subject, order_revision=order["revision"], quote_hash=order["quote_hash"],
            order_id=order["order_id"], tenant_id=order["tenant_id"], operation=operation,
            segment="A", segments=["A"], impacts={}, owner="support", account="mock-collector",
            policy_version="v1", evidence="verified-source", enabled=True, conflict=False,
            budget="2026-Q4", budget_limit=100, limit=60, amount=60, fee=0,
            ticket=dict(state="PARTIAL", issuer_evidence="issued", allowed=[operation], refundable=60),
            item=self.item, route=order.get("payment"), available_balance=100, balance_reconciled=True, cap_enforced=True,
            connector=self.connector, expires_at="2100-01-01T00:00:00Z")
        return dict(source, **self.changes)

    def consent_ref(self, conn, actor, digest):
        return self.approved["id"]

    def confirmation(self, tenant, evidence_ref):
        plan = self.approved["plan"]
        return dict(tenant_id=tenant, case_id=dict(tenant_id=tenant, id=plan["order"]["case_id"]),
            subject=self.subject, target_type="RemedyPreview", target_id=self.approved["id"],
            target_revision=plan["order"]["revision"], target_hash=self.approved["hash"],
            purpose=plan["operation"], confirmation_nonce_id=evidence_ref, evidence_ref=evidence_ref,
            method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT", issued_at="2020-01-01T00:00:00Z",
            expires_at="2100-01-01T00:00:00Z")

    def reply(self, cmd, method):
        assert self.conn.info.transaction_status == TransactionStatus.IDLE
        self.calls.append((method, cmd["key"]))
        state = self.replies.pop(0)
        if state == "TIMEOUT":
            raise TimeoutError
        order, source = cmd["plan"]["order"], cmd["plan"]["source"]
        return dict(payment=order.get("payment"), connector=self.connector, amount=str(source["amount"]),
                    currency=order["currency"], scale=order["scale"], state=state, key=cmd["key"], hash=cmd["hash"], evidence="psp",
                    provider_id=uid(), revision="1", verified=True, delivered=True,
                    occurred_at="2026-12-19T00:00:00Z", no_effect=state == "FAILED")

    def submit(self, cmd):
        return self.reply(cmd, "submit")

    def lookup(self, cmd):
        return self.reply(cmd, "lookup")


@pytest.fixture
def setup(conn, tenant_a, case_factory, work_factory, payment_chain_factory):
    case = case_factory(tenant_a)
    work = work_factory(tenant_a, case)
    chain = payment_chain_factory(tenant_a, case, 100)
    with db.tenant_transaction(conn, tenant_a):
        actor = conn.execute("SELECT current_owner->>'actor_id' FROM case_record WHERE id=%s", (case,)).fetchone()[0]
        conn.execute("UPDATE payment SET external_transaction_id='original' WHERE id=%s", (chain["payment_id"],))
    source = Source(actor, conn)
    args = dict(actor=actor, order_id=chain["order_id"], work_id=work,
                payment_id=chain["payment_id"], operation="REFUND", option="standard")
    return source, Aftercare(source, source), args, case


def approve(conn, tenant, setup):
    source, service, args, _ = setup
    with db.tenant_transaction(conn, tenant):
        preview = service.preview(conn, **args)
    source.approved = preview
    return dict(tenant_id=tenant, actor=source.actor, preview=preview["id"])


def balance(conn, tenant, args):
    with db.tenant_transaction(conn, tenant):
        return conn.execute("""SELECT reserved_amount_minor_units,refunded_amount_minor_units
            FROM payment WHERE id=%s""", (args["payment_id"],)).fetchone()


@pytest.mark.parametrize("final", ["SUCCEEDED", "FAILED"])
def test_receipt_replay_and_lookup(conn, tenant_a, tenant_b, setup, final):
    source, service, args, _ = setup
    request = approve(conn, tenant_a, setup)
    source.replies = ["ACCEPTED", "TIMEOUT", final]
    with pytest.raises(ValueError):
        service.execute(conn, **dict(request, tenant_id=tenant_b))
    result = service.execute(conn, **request)
    assert result["state"] == "PENDING" and result["next_run_at"]
    action = result["id"]
    with db.tenant_transaction(conn, tenant_a):
        progress = service.progress(conn, actor=source.actor, action=action)
        assert progress["refund"] == "PENDING" and not progress["complete"] and progress["next_run_at"]
        with pytest.raises(ValueError):
            service.progress(conn, actor=uid(), action=action)
    assert service.execute(conn, **request)["id"] == action
    assert service.reconcile(conn, tenant_id=tenant_a, action=action)["state"] == "UNKNOWN"
    assert balance(conn, tenant_a, args) == (60, 0)
    assert service.reconcile(conn, tenant_id=tenant_a, action=action)["state"] == final
    assert service.reconcile(conn, tenant_id=tenant_a, action=action)["state"] == final
    assert balance(conn, tenant_a, args) == (0, 60 if final == "SUCCEEDED" else 0)
    assert [method for method, key in source.calls] == ["submit", "lookup", "lookup"]
    assert len({key for method, key in source.calls}) == 1


def test_changed_preview(conn, tenant_a, setup):
    source, service, args, _ = setup
    request = approve(conn, tenant_a, setup)
    source.changes["policy_version"] = "v2"
    with pytest.raises(ValueError, match="試算"):
        service.execute(conn, **request)
    assert balance(conn, tenant_a, args) == (0, 0)
    assert not source.calls


def test_complaint_credit_waits_for_delivery(conn, tenant_a, setup):
    source, service, args, case = setup
    complaints = Complaints(source)
    cid = uid()
    base = dict(actor=source.actor, complaint_id=cid)
    with db.tenant_transaction(conn, tenant_a):
        intake = dict(**base, case_id=case, claim="未接送", category="交通",
                      expectation="補救", source="VOICE", attachments=[uid()])
        assert complaints.intake(conn, **intake) == complaints.intake(conn, **intake) == cid
        assert complaints.investigate(conn, **base, expected_revision=1, order_id=args["order_id"],
            merchant_statement="已派車", facts=[uid()], evidence="行車紀錄") == 2
    payment = args.pop("payment_id")
    args.update(complaint_id=cid, operation="CREDIT_GRANT")
    source.changes["credit"] = dict(terms_version="v1", issuer="merchant-credit-mock",
        account_id=_account(conn, tenant_a), beneficiary={"subject": "customer-1"}, payer="merchant",
        scope={"channel": "DIRECT"}, valid_from="2020-01-01T00:00:00Z", expires_at="2100-01-01T00:00:00Z")
    request = approve(conn, tenant_a, setup)
    result = service.execute(conn, **request)
    assert service.execute(conn, **request)["id"] == result["id"]
    assert result["state"] == "SUCCEEDED" and not source.calls
    assert balance(conn, tenant_a, {"payment_id": payment}) == (0, 0)
    due = datetime.now(timezone.utc) + timedelta(days=1)
    with db.tenant_transaction(conn, tenant_a):
        assert complaints.transition(conn, **base, operation="FOLLOW_UP", expected_revision=2,
            unresolved_items=["尚未送達"], customer_responded=False, due_at=due) == 3
        close = dict(**base, operation="RESOLVE", expected_revision=3, resolution_reason="旅客確認",
                     unresolved_items=[], customer_responded=True)
        target = delivery_target(conn, source, source.actor, result["id"])
        for state in ["FAILED", "DELIVERED"]:
            delivery_receipt(conn, result["id"], dict(key=target["key"], tenant_id=tenant_a,
                evidence="channel", verified=True, state=state))
            if state == "FAILED":
                with pytest.raises(ValueError):
                    complaints.transition(conn, **close)
        assert service.progress(conn, actor=source.actor, action=result["id"])["complete"]
        assert complaints.transition(conn, **close) == 4
        assert complaints.transition(conn, **base, operation="REOPEN", expected_revision=4,
            reason="另有費用", evidence="收據", request_id=uid(), unresolved_items=["查核"], due_at=due) == 5


@pytest.mark.parametrize("operation", ["RESCHEDULE", "CANCEL", "REMINDER", "IN_TRIP", "RESEND"])
def test_trip_services(conn, tenant_a, setup, operation):
    source, service, args, _ = setup
    args.update(payment_id=None, operation=operation)
    source.changes.update(amount=0, available=True, new_slot="later", original_price=100, new_price=100,
        due_at="2020-01-01T00:00:00Z", purpose="SERVICE", channel="direct", content_ref="existing",
        ticket=dict(issued=True, voucher_ref="existing", allowed=[operation], state="UNUSED", issuer_evidence="v1"))
    source.replies = ["SUCCEEDED"]
    request = approve(conn, tenant_a, setup)
    assert service.execute(conn, **request)["state"] == "SUCCEEDED"
    assert service.execute(conn, **request)["state"] == "SUCCEEDED"
    assert len(source.calls) == 1
    with db.tenant_transaction(conn, tenant_a):
        row = conn.execute("SELECT revision,status FROM order_record WHERE id=%s", (args["order_id"],)).fetchone()
        assert row == (2 if operation in ("CANCEL", "RESCHEDULE") else 1,
                       "CANCELLED" if operation == "CANCEL" else "CONFIRMED")


def test_two_channels_cannot_overdraw(conn, tenant_a, setup, app_database_url):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    first, _, args, case = setup
    second = Source(first.actor, None)
    second.connector = first.connector
    channels = [setup, (second, Aftercare(second, second), dict(args, option="phone"), case)]
    requests = [approve(conn, tenant_a, channel) for channel in channels]
    gate = Barrier(2)

    def worker(i):
        source, service, _, _ = channels[i]
        with db.connect(app_database_url) as other:
            source.conn = other
            source.replies = ["TIMEOUT"]
            gate.wait(timeout=10)
            try:
                return service.execute(other, **requests[i])["state"]
            except ValueError as exc:
                assert "可退餘額不足" in str(exc)
                return "DENIED"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(worker, range(2))) == ["DENIED", "UNKNOWN"]
    assert balance(conn, tenant_a, args) == (60, 0)
    assert len(first.calls + second.calls) == 1


def test_refund_reversal_and_reply_owner(conn, tenant_a, setup):
    from db.repository import billing_repository as billing
    from services.billing.results import digest
    from services.billing.settlement import settle_capture
    from services.aftercare.service import settle

    source, service, args, case = setup
    request = approve(conn, tenant_a, setup)
    terms = {"settlement_bps": {"CHANNEL_CUSTOMER": {"PLATFORM_REVENUE": 1200, "CHANNEL_COMMISSION": 700}}}
    with db.tenant_transaction(conn, tenant_a):
        billing.create_contract_version(conn, tenant_id=tenant_a, contract_version_id=uid(),
            contract_id="original", version=1, terms=terms, terms_hash=digest(terms), currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2", effective_at="2000-01-01T00:00:00Z")
        billing.record_order_attribution(conn, tenant_id=tenant_a, order_id=args["order_id"],
            attribution_kind="CHANNEL_CUSTOMER", source_channel="partner", source_customer_ref=None,
            evidence={"source": "booking"}, attributed_at="2020-01-01T00:00:00Z")
        originals = settle_capture(conn, payment_id=args["payment_id"], contract_id="original")
    source.replies = ["SUCCEEDED"]
    action = service.execute(conn, **request)["id"]
    with db.tenant_transaction(conn, tenant_a):
        assert not service.progress(conn, actor=source.actor, action=action)["complete"]
        reversals = settle(conn, action)
        assert reversals == settle(conn, action)
        assert {r["reversal_of"] for r in reversals} <= {r["id"] for r in originals}
        assert sum(r["amount_minor_units"] for r in reversals) == -120
        conn.execute("""UPDATE case_record SET owner_revision=owner_revision+1,
            current_owner='{"actor_kind":"HUMAN"}' WHERE id=%s""", (case,))
        with pytest.raises(ValueError, match="回覆權"):
            delivery_target(conn, source, source.actor, action)
    assert len(source.calls) == 1


@pytest.mark.parametrize("revoked", [False, True])
def test_exception_requires_current_approval(conn, tenant_a, setup, revoked):
    from db.repository import approval_repository as approvals

    source, service, args, _ = setup
    source.changes["limit"] = 50
    request = approve(conn, tenant_a, setup)
    preview = source.approved
    assert preview["plan"]["decision"]["discretionary"] == "10"
    with pytest.raises(ValueError, match="例外"):
        service.execute(conn, **request)
    with db.tenant_transaction(conn, tenant_a):
        approval_id = uid()
        by = dict(actor_kind="EMPLOYEE", actor_id=uid())
        approvals.approve_decision(conn, tenant_id=tenant_a, decision_id=preview["id"], reviewed_revision=1,
            selected_option_id="APPROVE_EXCEPTION", approval_id=approval_id, approved_by=by,
            verified_actor_ref="verified", approved_payload=preview["plan"], policy_version="v1",
            payload_hash=preview["hash"], scope_manifest=[{"item_id": source.item}],
            approved_at="2020-01-01T00:00:00Z", expires_at="2100-01-01T00:00:00Z")
        if revoked:
            approvals.revoke_approval(conn, tenant_id=tenant_a, revocation_id=uid(), approval_id=approval_id,
                revoked_by=by, reason="商家撤回", effective_at="2021-01-01T00:00:00Z")
    source.replies = ["SUCCEEDED"]
    if revoked:
        with pytest.raises(ValueError, match="撤回"):
            service.execute(conn, **request)
        assert not source.calls and balance(conn, tenant_a, args) == (0, 0)
    else:
        assert service.execute(conn, **request)["state"] == "SUCCEEDED"
        assert balance(conn, tenant_a, args) == (0, 60)
