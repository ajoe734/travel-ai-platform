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
        if purpose == "VERIFY_ORDER_PROJECTION":
            return actor == self.actor and resource == getattr(self, "projection", None)
        if purpose == "retain_approval":
            return (actor, resource) == getattr(self, "merchant", None)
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


def _open_complaint_credit(conn, tenant_a, setup):
    source, service, args, case = setup
    complaints = Complaints(source)
    cid = uid()
    base = dict(actor=source.actor, complaint_id=cid)
    with db.tenant_transaction(conn, tenant_a):
        intake = dict(**base, case_id=case, claim="未接送", category="交通",
                      expectation="補救", source="VOICE", attachments=[uid()])
        assert complaints.intake(conn, **intake) == complaints.intake(conn, **intake) == cid
        first_fact = uid()
        assert complaints.investigate(conn, **base, expected_revision=1, order_id=args["order_id"],
            merchant_statement="已派車", facts=[first_fact], evidence="行車紀錄") == 2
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
    return complaints, cid, base, result, close, due, first_fact, args


def _open_complaint_settled_refund(conn, tenant_a, setup):
    from db.repository import billing_repository as billing
    from services.aftercare.service import settle
    from services.billing.results import digest
    from services.billing.settlement import settle_capture

    source, service, args, case = setup
    complaints = Complaints(source)
    cid = uid()
    base = dict(actor=source.actor, complaint_id=cid)
    terms = {"settlement_bps": {"CHANNEL_CUSTOMER": {"PLATFORM_REVENUE": 1200, "CHANNEL_COMMISSION": 700}}}
    with db.tenant_transaction(conn, tenant_a):
        complaints.intake(conn, **base, case_id=case, claim="退款通知", category="退款",
                          expectation="退款並通知", source="TEXT")
        assert complaints.investigate(conn, **base, expected_revision=1, order_id=args["order_id"],
            merchant_statement="查核", facts=[], evidence="紀錄") == 2
        billing.create_contract_version(conn, tenant_id=tenant_a, contract_version_id=uid(),
            contract_id="original", version=1, terms=terms, terms_hash=digest(terms), currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2", effective_at="2000-01-01T00:00:00Z")
        billing.record_order_attribution(conn, tenant_id=tenant_a, order_id=args["order_id"],
            attribution_kind="CHANNEL_CUSTOMER", source_channel="partner", source_customer_ref=None,
            evidence={"source": "booking"}, attributed_at="2020-01-01T00:00:00Z")
        settle_capture(conn, payment_id=args["payment_id"], contract_id="original")
    args.update(complaint_id=cid)
    request = approve(conn, tenant_a, setup)
    source.replies = ["SUCCEEDED"]
    result = service.execute(conn, **request)
    assert result["state"] == "SUCCEEDED" and balance(conn, tenant_a, args) == (0, 60)
    assert len(source.calls) == 1
    due = datetime.now(timezone.utc) + timedelta(days=1)
    with db.tenant_transaction(conn, tenant_a):
        settle(conn, result["id"])
        assert complaints.transition(conn, **base, operation="FOLLOW_UP", expected_revision=2,
            unresolved_items=["尚未送達"], customer_responded=False, due_at=due) == 3
    close = dict(**base, operation="RESOLVE", expected_revision=3, resolution_reason="旅客確認",
                 unresolved_items=[], customer_responded=True)
    return complaints, cid, base, request, result, close, due


def test_complaint_credit_waits_for_delivery(conn, tenant_a, setup):
    source, service, _, _ = setup
    complaints, cid, base, result, close, due, first_fact, args = _open_complaint_credit(conn, tenant_a, setup)
    with db.tenant_transaction(conn, tenant_a):
        target = delivery_target(conn, source, source.actor, result["id"])
        for state in ["FAILED", "DELIVERED"]:
            delivery_receipt(conn, result["id"], dict(key=target["key"], tenant_id=tenant_a,
                evidence="channel", verified=True, state=state))
            if state == "FAILED":
                with pytest.raises(ValueError, match="active remedies"):
                    complaints.transition(conn, **close)
        assert service.progress(conn, actor=source.actor, action=result["id"])["complete"]
        assert complaints.transition(conn, **close) == 4
        assert complaints.transition(conn, **base, operation="REOPEN", expected_revision=4,
            reason="另有費用", evidence="收據", request_id=uid(), unresolved_items=["查核"], due_at=due) == 5
        from db.repository.remedy_repository import due_complaints

        second_fact = uid()
        for revision, facts in [(5, [first_fact, second_fact]), (6, [])]:
            assert complaints.investigate(conn, actor=source.actor, complaint_id=cid.upper(),
                order_id=args["order_id"].upper(), expected_revision=revision,
                merchant_statement="補查", facts=facts, evidence="新收據") == revision + 1
        due_items = due_complaints(conn, tenant_id=tenant_a, as_of=due)
        assert [(item["complaint_id"], item["revision"], item["unresolved_items"])
                for item in due_items] == [(cid, 7, ["查核"])]
        assert conn.execute("SELECT confirmed_facts FROM complaint WHERE id=%s", (cid,)).fetchone()[0] == [
            dict(tenant_id=tenant_a, id=f) for f in (first_fact, second_fact)]
        assert conn.execute("""SELECT payload->>'order_id' FROM outbox_event
            WHERE aggregate_id=%s AND sequence=7""", (cid,)).fetchone()[0] == args["order_id"]


@pytest.mark.parametrize("bad_evidence", [None, {}, True, "receipt", ["receipt"]])
def test_record_remedy_notification_rejects_invalid_delivery_evidence(conn, tenant_a, setup, bad_evidence):
    from db.repository import remedy_repository

    source, _, _, _ = setup
    _, _, _, result, _, _, _, _ = _open_complaint_credit(conn, tenant_a, setup)
    with db.tenant_transaction(conn, tenant_a):
        target = delivery_target(conn, source, source.actor, result["id"])
        with pytest.raises(ValueError, match="evidence"):
            remedy_repository.record_remedy_notification(
                conn, tenant_id=tenant_a, notification_id=uid(), remedy_action_id=result["id"],
                business_key=target["key"], state="DELIVERED", evidence=bad_evidence,
            )


def test_wrong_key_result_notification_blocks_progress_and_resolution(conn, tenant_a, setup):
    from db.repository import remedy_repository

    source, service, _, _ = setup
    complaints, cid, _, result, close, _, _, _ = _open_complaint_credit(conn, tenant_a, setup)
    with db.tenant_transaction(conn, tenant_a):
        target = delivery_target(conn, source, source.actor, result["id"])
        assert conn.execute("""UPDATE remedy_notification SET business_key=%s, state='DELIVERED', evidence=%s
            WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
            ("other:" + result["id"], '{"receipt":"unrelated"}', tenant_a, result["id"], target["key"])).rowcount == 1
        progress = service.progress(conn, actor=source.actor, action=result["id"])
        assert progress["state"] == "SUCCEEDED" and progress["delivery"] is None and not progress["complete"]
        with pytest.raises(ValueError, match="active remedies"):
            complaints.transition(conn, **close)
        assert conn.execute("""SELECT status,revision,resolution FROM complaint
            WHERE tenant_id=%s AND id=%s""", (tenant_a, cid)).fetchone() == ("WAITING_CUSTOMER", 3, None)
        assert remedy_repository.resolution_blockers(
            conn, tenant_id=tenant_a, complaint_id=cid, expected_revision=3,
        ) == [result["id"]]
        with pytest.raises(ValueError, match="通知不存在"):
            delivery_receipt(conn, result["id"], dict(
                key=target["key"], tenant_id=tenant_a, evidence="channel", verified=True, state="DELIVERED",
            ))


@pytest.mark.parametrize("bad_json", [None, "{}", "true", '"receipt"', '["receipt"]'])
def test_invalid_delivery_evidence_hides_delivery_in_progress(conn, tenant_a, setup, bad_json):
    source, service, _, _ = setup
    _, _, _, result, _, _, _, _ = _open_complaint_credit(conn, tenant_a, setup)
    with db.tenant_transaction(conn, tenant_a):
        target = delivery_target(conn, source, source.actor, result["id"])
        assert conn.execute("""UPDATE remedy_notification SET state='DELIVERED', evidence=%s
            WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
            (bad_json, tenant_a, result["id"], target["key"])).rowcount == 1
        progress = service.progress(conn, actor=source.actor, action=result["id"])
        assert progress["state"] == "SUCCEEDED" and progress["delivery"] is None and not progress["complete"]


@pytest.mark.parametrize("bad_json", [None, "{}", "true", '"receipt"', '["receipt"]'])
def test_invalid_delivery_evidence_blocks_resolution_and_repairs_via_receipt(conn, tenant_a, setup, bad_json):
    from db.repository import remedy_repository

    source, service, args, _ = setup
    complaints, cid, base, request, result, close, due = _open_complaint_settled_refund(conn, tenant_a, setup)
    key = "result:" + result["id"]
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("""UPDATE remedy_notification SET state='DELIVERED', evidence=%s
            WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
            (bad_json, tenant_a, result["id"], key)).rowcount == 1
        original_row = conn.execute(
            "SELECT state, evidence FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, key),
        ).fetchone()
    with db.tenant_transaction(conn, tenant_a):
        # 先呼叫舊版也存在的 complaints.transition 與 service.progress，避免新函式遮蔽舊版缺陷。
        with pytest.raises(ValueError, match="active remedies"):
            complaints.transition(conn, **close)
        assert conn.execute("""SELECT status,revision,resolution FROM complaint
            WHERE tenant_id=%s AND id=%s""", (tenant_a, cid)).fetchone() == ("WAITING_CUSTOMER", 3, None)
        progress = service.progress(conn, actor=source.actor, action=result["id"])
        assert progress["state"] == "SUCCEEDED" and progress["delivery"] is None and progress["complete"] is False
        assert remedy_repository.resolution_blockers(
            conn, tenant_id=tenant_a, complaint_id=cid, expected_revision=3,
        ) == [result["id"]]
        with pytest.raises(ValueError, match="通知不存在"):
            delivery_receipt(conn, result["id"], dict(
                key=target["key"], tenant_id=tenant_a, evidence="channel", verified=True, state="DELIVERED",
            ))
        for late_state in ("FAILED", "PENDING"):
            delivery_receipt(conn, result["id"], dict(
                key=key, tenant_id=tenant_a, evidence="late", verified=True, state=late_state,
            ))
        assert conn.execute(
            "SELECT state, evidence FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, key),
        ).fetchone() == original_row
        with pytest.raises(ValueError, match="active remedies"):
            complaints.transition(conn, **close)
        delivery_receipt(conn, result["id"], dict(
            key=key, tenant_id=tenant_a, evidence="channel-repair", verified=True, state="DELIVERED",
        ))
        repaired_row = conn.execute(
            "SELECT state, evidence FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, key),
        ).fetchone()
        assert repaired_row[0] == "DELIVERED" and repaired_row[1]["evidence"] == "channel-repair"
        for subsequent in ("DELIVERED", "FAILED", "PENDING"):
            delivery_receipt(conn, result["id"], dict(
                key=key, tenant_id=tenant_a, evidence="channel-second", verified=True, state=subsequent,
            ))
        assert conn.execute(
            "SELECT state, evidence FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, key),
        ).fetchone() == repaired_row
        progress = service.progress(conn, actor=source.actor, action=result["id"])
        assert progress["state"] == "SUCCEEDED" and progress["delivery"] == "DELIVERED"
        assert progress["complete"] is True
        assert remedy_repository.resolution_blockers(
            conn, tenant_id=tenant_a, complaint_id=cid, expected_revision=3,
        ) == []
        assert complaints.transition(conn, **close) == 4
        assert complaints.transition(conn, **base, operation="REOPEN", expected_revision=4,
            reason="另有費用", evidence="收據", request_id=uid(), unresolved_items=["複查"], due_at=due) == 5
    assert service.execute(conn, **request)["id"] == result["id"]
    assert len(source.calls) == 1 and balance(conn, tenant_a, args) == (0, 60)


def test_valid_delivery_evidence_allows_progress_and_resolution(conn, tenant_a, setup):
    source, service, args, _ = setup
    complaints, _, base, request, result, close, due = _open_complaint_settled_refund(conn, tenant_a, setup)
    with db.tenant_transaction(conn, tenant_a):
        target = delivery_target(conn, source, source.actor, result["id"])
        delivery_receipt(conn, result["id"], dict(
            key=target["key"], tenant_id=tenant_a, evidence="channel-verified", verified=True, state="DELIVERED",
        ))
        progress = service.progress(conn, actor=source.actor, action=result["id"])
        assert progress["state"] == "SUCCEEDED" and progress["delivery"] == "DELIVERED"
        assert progress["complete"] is True
        assert complaints.transition(conn, **close) == 4
        assert complaints.transition(conn, **base, operation="REOPEN", expected_revision=4,
            reason="旅客補件", evidence="收據", request_id=uid(), unresolved_items=["複查"], due_at=due) == 5
    assert service.execute(conn, **request)["id"] == result["id"]
    assert len(source.calls) == 1 and balance(conn, tenant_a, args) == (0, 60)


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


@pytest.mark.parametrize("invalid", [None, "revoke", "role", "actor", "proof", "scope", "permission",
                                     "work", "target"])
def test_exception_requires_current_approval(conn, tenant_a, setup, invalid, work_factory):
    from db.repository import approval_repository as approvals

    source, service, args, _ = setup
    source.changes["limit"] = 50
    request = approve(conn, tenant_a, setup)
    preview = source.approved
    assert preview["plan"]["decision"]["discretionary"] == "10"
    with pytest.raises(ValueError, match="例外"):
        service.execute(conn, **request)
    with db.tenant_transaction(conn, tenant_a):
        revision = 1
        if invalid in ("work", "target"):
            revision = 2
            approvals.reject_decision(conn, tenant_id=tenant_a, decision_id=preview["id"],
                                      reviewed_revision=1, selected_option_id="KEEP_ORIGINAL")
            approvals.create_decision_request(conn, tenant_id=tenant_a, decision_id=preview["id"],
                revision=revision, decision_type="AFTERCARE_EXCEPTION",
                work_id=work_factory(tenant_a, preview["plan"]["order"]["case_id"]) if invalid == "work" else args["work_id"],
                options=[dict(option_id="APPROVE_EXCEPTION", description="同意本次例外")],
                payload_hash=preview["hash"], target_revision=2 if invalid == "target" else 1,
                expires_at="2100-01-01T00:00:00Z", requested_role="MERCHANT", display_payload=preview["plan"])
        approval_id = uid()
        by = dict(actor_kind="CUSTOMER" if invalid == "role" else "EMPLOYEE",
                  actor_id=" " if invalid == "actor" else uid())
        ref = " " if invalid == "proof" else "verified"
        if invalid != "permission":
            source.merchant = (by, (ref, preview["id"], source.item))
        approvals.approve_decision(conn, tenant_id=tenant_a, decision_id=preview["id"], reviewed_revision=revision,
            selected_option_id="APPROVE_EXCEPTION", approval_id=approval_id, approved_by=by,
            verified_actor_ref=ref, approved_payload=preview["plan"], policy_version="v1",
            payload_hash=preview["hash"], scope_manifest=[{"item_id": uid() if invalid == "scope" else source.item}],
            approved_at="2020-01-01T00:00:00Z", expires_at="2100-01-01T00:00:00Z")
        if invalid == "revoke":
            approvals.revoke_approval(conn, tenant_id=tenant_a, revocation_id=uid(), approval_id=approval_id,
                revoked_by=by, reason="商家撤回", effective_at="2021-01-01T00:00:00Z")
    source.replies = ["SUCCEEDED"]
    if invalid:
        with pytest.raises(ValueError, match="例外"):
            service.execute(conn, **request)
        assert not source.calls and balance(conn, tenant_a, args) == (0, 0)
    else:
        assert service.execute(conn, **request)["state"] == "SUCCEEDED"
        assert balance(conn, tenant_a, args) == (0, 60)


def test_budget_race_timeout_and_exception(conn, tenant_a, setup, app_database_url,
                                           case_factory, work_factory, payment_chain_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from db.repository import approval_repository as approvals

    case = case_factory(tenant_a)
    chain = payment_chain_factory(tenant_a, case, 100)
    with db.tenant_transaction(conn, tenant_a):
        conn.execute("UPDATE payment SET external_transaction_id='second' WHERE id=%s", (chain["payment_id"],))
    other = Source(uid(), conn)
    args = dict(setup[2], actor=other.actor, order_id=chain["order_id"],
                payment_id=chain["payment_id"], work_id=work_factory(tenant_a, case))
    channels = [setup, (other, Aftercare(other, other), args, case)]
    requests = [approve(conn, tenant_a, channel) for channel in channels]
    gate = Barrier(2)

    def worker(i):
        source, service, _, _ = channels[i]
        with db.connect(app_database_url) as connection:
            source.conn = connection
            source.replies = ["TIMEOUT"]
            gate.wait(timeout=10)
            try:
                return service.execute(connection, **requests[i])["state"]
            except ValueError as exc:
                assert "預算" in str(exc) or "試算" in str(exc)
                return "DENIED"

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(worker, range(2)))
    assert sorted(results) == ["DENIED", "UNKNOWN"]
    assert balance(conn, tenant_a, channels[results.index("UNKNOWN")][2]) == (60, 0)
    loser = channels[results.index("DENIED")]
    source, service, args, _ = loser
    source.conn = conn
    assert not source.calls and balance(conn, tenant_a, args) == (0, 0)
    request = approve(conn, tenant_a, loser)
    preview = source.approved
    assert preview["plan"]["decision"]["discretionary"] == "20"
    by = dict(actor_kind="EMPLOYEE", actor_id=uid())
    source.merchant = (by, ("verified", preview["id"], source.item))
    with db.tenant_transaction(conn, tenant_a):
        approvals.approve_decision(conn, tenant_id=tenant_a, decision_id=preview["id"], reviewed_revision=1,
            selected_option_id="APPROVE_EXCEPTION", approval_id=uid(), approved_by=by,
            verified_actor_ref="verified", approved_payload=preview["plan"], policy_version="v1",
            payload_hash=preview["hash"], scope_manifest=[{"item_id": source.item}],
            approved_at="2020-01-01T00:00:00Z", expires_at="2100-01-01T00:00:00Z")
    source.replies = ["SUCCEEDED"]
    assert service.execute(conn, **request)["state"] == "SUCCEEDED"
    assert balance(conn, tenant_a, args) == (0, 60)


def test_surcharge_not_spent(conn, tenant_a, setup):
    source, service, args, _ = setup
    args.update(operation="RESCHEDULE", payment_id=None)
    source.changes.update(available=True, new_slot="later", original_price=100, new_price=160,
                          budget_limit=-1)
    with pytest.raises(ValueError):
        approve(conn, tenant_a, setup)
    source.changes.update(budget_limit=0)
    source.replies = ["SUCCEEDED"]
    assert service.execute(conn, **approve(conn, tenant_a, setup))["state"] == "SUCCEEDED"
    source.item = uid()
    source.changes.update(original_price=160, new_price=100, budget_limit=60)
    approve(conn, tenant_a, setup)
    assert source.approved["plan"]["decision"] is None


@pytest.mark.parametrize("state", ["TIMEOUT", "SUCCEEDED"])
def test_cross_channel_item(conn, tenant_a, setup, state):
    source, service, args, _ = setup
    source.changes.update(amount=30)
    source.replies = [state]
    action = service.execute(conn, **approve(conn, tenant_a, setup))
    source.actor = uid()
    args.update(actor=source.actor, option="phone")
    source.changes.update(available_balance=70)
    replay = service.execute(conn, **approve(conn, tenant_a, setup))
    assert replay["id"] == action["id"] and replay["state"] == action["state"]
    source.changes.update(amount=29)
    with pytest.raises(ValueError, match="內容不同"):
        service.execute(conn, **approve(conn, tenant_a, setup))
    assert len(source.calls) == 1


@pytest.mark.parametrize("operation", ["CANCEL", "RESCHEDULE"])
def test_success_after_order_change(conn, tenant_a, setup, operation):
    source, service, args, _ = setup
    args.update(operation=operation, payment_id=None)
    source.changes.update(amount=0, available=True, new_slot="later", original_price=100, new_price=100)
    source.replies = ["SUCCEEDED"]

    def submit(command):
        with db.tenant_transaction(conn, tenant_a):
            conn.execute("UPDATE order_record SET revision=revision+1 WHERE id=%s", (args["order_id"],))
        return source.reply(command, "submit")

    source.submit = submit
    result = service.execute(conn, **approve(conn, tenant_a, setup))
    action = result["id"]
    assert result["state"] == "PENDING" and result["next_run_at"] is None
    assert service.reconcile(conn, tenant_id=tenant_a, action=action)["state"] == "PENDING"
    assert len(source.calls) == 1
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("SELECT revision,status FROM order_record WHERE id=%s",
                            (args["order_id"],)).fetchone() == (2, "CONFIRMED")
        payload = conn.execute("""SELECT payload FROM outbox_event WHERE aggregate_id=%s
            AND event_type='Aftercare.ORDER_REVISION_CONFLICT'""", (action,)).fetchone()[0]
        assert payload["receipt"]["verified"] and payload["receipt"]["state"] == "SUCCEEDED"
        assert not payload["notify"] and payload["owner"] == "support"
        assert not service.progress(conn, actor=source.actor, action=action)["complete"]

        assert conn.execute("""SELECT obs.outcome FROM execution_attempt_observation obs
            JOIN execution_attempt a ON a.tenant_id=obs.tenant_id AND a.id=obs.attempt_id
            WHERE a.task_id=%s""", (action,)).fetchall() == [("SUCCEEDED",)]
        proof = dict(actor=source.actor, action=action, evidence_ref="merged")
        with pytest.raises(ValueError, match="未驗證"):
            service.confirm_projection(conn, **proof)
        if operation == "CANCEL":
            conn.execute("""UPDATE order_record SET revision=3,status='CANCELLED',
                supplier_booking_status='CANCELLED' WHERE id=%s""", (args["order_id"],))
        source.projection = (action, args["order_id"], 3 if operation == "CANCEL" else 2,
                             payload["receipt"]["provider_id"], source.approved["hash"], "merged")
        assert service.confirm_projection(conn, **proof)["state"] == "SUCCEEDED"
        with pytest.raises(ValueError, match="無待核對"):
            service.confirm_projection(conn, **proof)
    assert len(source.calls) == 1


def test_replay_when_remaining_is_insufficient(conn, tenant_a, setup):
    source, service, args, _ = setup
    source.replies = ["TIMEOUT"]
    action = service.execute(conn, **approve(conn, tenant_a, setup))
    source.actor = uid()
    args.update(actor=source.actor, option="phone")
    source.changes.update(available_balance=40)
    assert service.execute(conn, **approve(conn, tenant_a, setup))["id"] == action["id"]
    assert not source.approved["plan"]["decision"]
    source.item = uid()
    with pytest.raises(ValueError, match="可退餘額不足"):
        approve(conn, tenant_a, setup)
    assert balance(conn, tenant_a, args) == (60, 0) and len(source.calls) == 1


@pytest.mark.parametrize("operation, action_state", [
    ("aftercare.credit_grant", "SUCCEEDED"),
    ("aftercare.refund", "FAILED"),
])
def test_missing_result_notification_row_blocks_progress_and_resolution(
    conn, tenant_a, tenant_b, setup, operation, action_state,
):
    from psycopg.types.json import Jsonb
    from db.repository import execution_repository, remedy_repository
    from db.repository.errors import VersionConflict

    source, service, args, case = setup
    complaints = Complaints(source)
    cid, preview_id, action_id = uid(), uid(), uid()
    with db.tenant_transaction(conn, tenant_a):
        complaints.intake(conn, actor=source.actor, case_id=case, complaint_id=cid, claim="缺通知列",
                          category="退款", expectation="補救並通知", source="TEXT")
        assert complaints.investigate(conn, actor=source.actor, complaint_id=cid, expected_revision=1,
            order_id=args["order_id"], merchant_statement="查核中", facts=[], evidence="紀錄") == 2
        plan = dict(operation="CREDIT_GRANT" if operation.endswith("credit_grant") else "REFUND",
                    source=dict(owner="support"))
        conn.execute("""INSERT INTO remedy_preview (tenant_id,id,case_id,complaint_id,order_id,work_id,
            order_revision,policy_version,payload_hash,preview_payload,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,1,'v1',repeat('b',64),%s,'2100-01-01T00:00:00Z')""",
            (tenant_a, preview_id, case, cid, args["order_id"], args["work_id"], Jsonb(plan)))
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_a, task_id=action_id, work_id=args["work_id"],
            kind="ACTION", operation=operation, business_key="missing-notice:" + action_id,
            request_hash="b" * 64, request_snapshot={}, postcondition_version="1",
            postcondition={"verified": True},
        )
        conn.execute("""INSERT INTO remedy_action (tenant_id,id,preview_id,complaint_id,work_id,
            root_task_id,selected_item_id,action_type,business_key,authorization_ref,state)
            VALUES (%s,%s,%s,%s,%s,%s,'item',%s,%s,'{}',%s)""",
            (tenant_a, action_id, preview_id, cid, args["work_id"], action_id,
             "CREDIT_GRANT" if operation.endswith("credit_grant") else "REFUND",
             "missing-notice:" + action_id, action_state))
        assert conn.execute(
            "SELECT count(*) FROM remedy_notification WHERE tenant_id=%s AND remedy_action_id=%s",
            (tenant_a, action_id),
        ).fetchone()[0] == 0
        progress = service.progress(conn, actor=source.actor, action=action_id)
        assert progress["state"] == action_state and progress["delivery"] is None and not progress["complete"]
        close = dict(actor=source.actor, complaint_id=cid, operation="RESOLVE", expected_revision=2,
                     resolution_reason="已完成", unresolved_items=[], customer_responded=True)
        # 先直接呼叫舊版也存在的 complaints.transition，避免缺少新函式遮蔽舊版錯誤結案反例。
        with pytest.raises(ValueError, match="active remedies"):
            complaints.transition(conn, **close)
        assert conn.execute("SELECT status,revision FROM complaint WHERE tenant_id=%s AND id=%s",
                            (tenant_a, cid)).fetchone() == ("CHECKING", 2)
        assert remedy_repository.resolution_blockers(
            conn, tenant_id=tenant_a, complaint_id=cid, expected_revision=2,
        ) == [action_id]
        with pytest.raises(VersionConflict):
            remedy_repository.resolution_blockers(
                conn, tenant_id=tenant_a, complaint_id=cid, expected_revision=1,
            )
    with db.tenant_transaction(conn, tenant_b), pytest.raises(VersionConflict):
        remedy_repository.resolution_blockers(
            conn, tenant_id=tenant_b, complaint_id=cid, expected_revision=2,
        )
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(ValueError, match="通知不存在"):
            delivery_receipt(conn, action_id, dict(
                key="result:" + action_id, tenant_id=tenant_a, evidence="channel", verified=True, state="DELIVERED",
            ))
        assert conn.execute(
            "SELECT count(*) FROM remedy_notification WHERE tenant_id=%s AND remedy_action_id=%s",
            (tenant_a, action_id),
        ).fetchone()[0] == 0
        remedy_repository.record_remedy_notification(
            conn, tenant_id=tenant_a, notification_id=uid(), remedy_action_id=action_id,
            business_key="result:" + action_id, state="DELIVERED", evidence={"receipt": "delivered"},
        )
        assert remedy_repository.resolution_blockers(
            conn, tenant_id=tenant_a, complaint_id=cid, expected_revision=2,
        ) == []
        assert complaints.transition(conn, **close) == 3


def test_failed_complaint_refund_still_waits_for_result_delivery(conn, tenant_a, setup):
    source, service, args, case = setup
    complaints = Complaints(source)
    cid = uid()
    base = dict(actor=source.actor, complaint_id=cid)
    with db.tenant_transaction(conn, tenant_a):
        complaints.intake(conn, **base, case_id=case, claim="退款失敗", category="退款",
                          expectation="通知結果", source="TEXT")
        assert complaints.investigate(conn, **base, expected_revision=1, order_id=args["order_id"],
            merchant_statement="查核", facts=[], evidence="紀錄") == 2
    args.update(complaint_id=cid)
    request = approve(conn, tenant_a, setup)
    source.replies = ["FAILED"]
    result = service.execute(conn, **request)
    assert result["state"] == "FAILED" and balance(conn, tenant_a, args) == (0, 0)
    assert service.execute(conn, **request)["id"] == result["id"] and len(source.calls) == 1
    due = datetime.now(timezone.utc) + timedelta(days=1)
    with db.tenant_transaction(conn, tenant_a):
        close = dict(**base, operation="RESOLVE", expected_revision=2, resolution_reason="已通知失敗原因",
                     unresolved_items=[], customer_responded=True)
        with pytest.raises(ValueError, match="active remedies"):
            complaints.transition(conn, **close)
        target = delivery_target(conn, source, source.actor, result["id"])
        delivery_receipt(conn, result["id"], dict(key=target["key"], tenant_id=tenant_a,
            evidence="channel", verified=True, state="FAILED"))
        with pytest.raises(ValueError, match="active remedies"):
            complaints.transition(conn, **close)
        delivery_receipt(conn, result["id"], dict(key=target["key"], tenant_id=tenant_a,
            evidence="channel", verified=True, state="DELIVERED"))
        progress = service.progress(conn, actor=source.actor, action=result["id"])
        assert progress["state"] == "FAILED" and progress["delivery"] == "DELIVERED"
        assert progress["complete"] is False
        assert complaints.transition(conn, **close) == 3
        assert complaints.transition(conn, **base, operation="REOPEN", expected_revision=3,
            reason="旅客補件", evidence="新憑證", request_id=uid(), unresolved_items=["複查"], due_at=due) == 4


def test_missing_decision_confirmation_or_lease_rejects_without_provider_writes(
    conn, tenant_a, tenant_b, setup, monkeypatch,
):
    from psycopg.types.json import Jsonb
    from db.repository import execution_repository
    from services.aftercare.decision import apply_policy, evaluate
    from services.aftercare.service import operation_key
    from services.authorization.canonical_json import payload_hash
    from services.authorization.errors import AuthorizationError

    source, service, args, case = setup

    def tenant_counts():
        with db.tenant_transaction(conn, tenant_a):
            return conn.execute("""SELECT
                (SELECT count(*) FROM remedy_action WHERE tenant_id=%(store)s),
                (SELECT count(*) FROM customer_consent WHERE tenant_id=%(store)s),
                (SELECT count(*) FROM refund WHERE tenant_id=%(store)s),
                (SELECT count(*) FROM outbox_event WHERE tenant_id=%(store)s),
                (SELECT count(*) FROM execution_attempt WHERE tenant_id=%(store)s),
                (SELECT count(*) FROM credit_ledger_entry WHERE tenant_id=%(store)s)""",
                dict(store=tenant_a)).fetchone()

    baseline_counts = tenant_counts()

    # 1. 缺少 decision_request 列
    with db.tenant_transaction(conn, tenant_a):
        source.changes["limit"] = 50
        row = conn.execute("""SELECT o.revision,o.status,o.total_currency,o.total_currency_scale_ref,
                q.content_hash,q.content,c.current_owner,c.owner_revision,o.total_amount_minor_units,
                p.collector_account,p.environment,p.external_transaction_id,
                p.captured_amount_minor_units,p.refunded_amount_minor_units,p.reserved_amount_minor_units,
                clock_timestamp()
            FROM order_record o JOIN quote_snapshot q ON (q.tenant_id,q.case_id,q.id)=(o.tenant_id,o.case_id,o.quote_id)
            JOIN case_record c ON (c.tenant_id,c.id)=(o.tenant_id,o.case_id)
            JOIN payment p ON (p.tenant_id,p.order_id)=(o.tenant_id,o.id)
            WHERE o.tenant_id=%s AND o.id=%s AND p.id=%s""",
            (tenant_a, args["order_id"], args["payment_id"])).fetchone()
        order = dict(tenant_id=tenant_a, order_id=args["order_id"], work_id=args["work_id"],
                     case_id=case, complaint_id=None, revision=row[0], status=row[1], currency=row[2],
                     scale=row[3], quote_hash=row[4], promise=row[5], owner=row[6], owner_revision=row[7],
                     total=row[8], payment=dict(id=args["payment_id"], collector=row[9], environment=row[10],
                     transaction=row[11], captured=row[12], refunded=row[13], reserved=row[14]))
        cur = source.current(conn, source.actor, order, "REFUND", "standard")
        plan = dict(apply_policy(evaluate(order, "REFUND", cur, row[15]), 100),
                    actor=source.actor, option="standard")
        missing_preview, digest = uid(), payload_hash(plan)
        conn.execute("""INSERT INTO remedy_preview (tenant_id,id,case_id,order_id,payment_id,work_id,
            order_revision,policy_version,payload_hash,preview_payload,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,1,'v1',%s,%s,'2100-01-01T00:00:00Z')""",
            (tenant_a, missing_preview, case, args["order_id"], args["payment_id"],
             args["work_id"], digest, Jsonb(plan)))
    source.approved = dict(id=missing_preview, hash=digest, plan=plan)
    with pytest.raises(ValueError, match="例外決策不符或尚未批准"):
        service.execute(conn, tenant_id=tenant_a, actor=source.actor, preview=missing_preview)
    assert not source.calls and balance(conn, tenant_a, args) == (0, 0)
    assert tenant_counts() == baseline_counts

    # 2. 缺少確認證據
    source.changes.pop("limit", None)
    request = approve(conn, tenant_a, setup)
    orig_confirmation = source.confirmation
    source.confirmation = lambda tenant, evidence_ref: None
    with pytest.raises(AuthorizationError):
        service.execute(conn, **request)
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("SELECT count(*) FROM remedy_action WHERE tenant_id=%s", (tenant_a,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM customer_consent WHERE tenant_id=%s", (tenant_a,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM refund WHERE tenant_id=%s", (tenant_a,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM credit_ledger_entry WHERE tenant_id=%s", (tenant_a,)).fetchone()[0] == 0
    assert not source.calls and balance(conn, tenant_a, args) == (0, 0)
    source.confirmation = orig_confirmation

    # 3. 另一位有訂單權限的操作人仍須重新試算，原操作人失去權限及跨店執行皆須拒絕。
    with monkeypatch.context() as changed:
        other = uid()
        changed.setattr(source, "actor", other)
        assert source.permits(conn, other, "REFUND", args["order_id"])
        with pytest.raises(ValueError, match="無權操作"):
            service.execute(conn, **dict(request, actor=other))
    with monkeypatch.context() as denied:
        denied.setattr(source, "permits", lambda *args: False)
        with pytest.raises(ValueError, match="無權操作"):
            service.execute(conn, **request)
    with pytest.raises(ValueError, match="無試算"):
        service.execute(conn, **dict(request, tenant_id=tenant_b))
    assert not source.calls and balance(conn, tenant_a, args) == (0, 0)
    assert tenant_counts() == baseline_counts

    # 4. 派送租約不可用：整筆交易回滾，無供應商寫入
    preview = source.approved
    key = operation_key(preview["plan"]["order"], "REFUND", preview["plan"]["source"])
    with db.tenant_transaction(conn, tenant_a):
        busy_task = uid()
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_a, task_id=busy_task, work_id=args["work_id"],
            kind="ACTION", operation="aftercare.refund", business_key=key,
            request_hash=preview["hash"], request_snapshot=dict(plan=preview["plan"], key=key, hash=preview["hash"], id=busy_task, operation="REFUND"),
            postcondition_version="1", postcondition={"verified": True},
        )
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
        held = execution_repository.claim_new_task_for_dispatch(
            conn, tenant_id=tenant_a, task_id=busy_task, holder="other-worker",
            now=now.isoformat(), lease_until=(now + timedelta(minutes=5)).isoformat(),
        )
        assert held and held["lease_holder"] == "other-worker"
    with monkeypatch.context() as occupied:
        occupied.setattr(service, "_action_id", lambda: busy_task)
        with pytest.raises(ValueError, match="操作已被領取或內容不符"):
            service.execute(conn, **request)
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("""SELECT status,lease_holder,lease_fence_token,lease_until
            FROM execution_task WHERE tenant_id=%s AND id=%s""", (tenant_a, busy_task)).fetchone() == (
                "EXECUTING", "other-worker", held["lease_fence_token"], held["lease_until"])
        assert conn.execute("""SELECT
            (SELECT count(*) FROM remedy_action WHERE tenant_id=%(store)s AND id=%(task)s),
            (SELECT count(*) FROM customer_consent WHERE tenant_id=%(store)s AND target_id=%(preview)s),
            (SELECT count(*) FROM refund WHERE tenant_id=%(store)s AND remedy_action_id=%(task)s),
            (SELECT count(*) FROM outbox_event WHERE tenant_id=%(store)s AND aggregate_id=%(task)s),
            (SELECT count(*) FROM execution_attempt WHERE tenant_id=%(store)s AND task_id=%(task)s)""",
            dict(store=tenant_a, task=busy_task, preview=request["preview"])).fetchone() == (0, 0, 0, 0, 0)
    assert not source.calls and balance(conn, tenant_a, args) == (0, 0)

    # 5. 查核租約不可用：不呼叫 lookup 也不新增 attempt
    source.item = uid()
    fresh = approve(conn, tenant_a, setup)
    source.replies = ["TIMEOUT", "SUCCEEDED"]
    action = service.execute(conn, **fresh)["id"]
    with db.tenant_transaction(conn, tenant_a):
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
        leased = execution_repository.acquire_lease(
            conn, tenant_id=tenant_a, task_id=action, holder="other-reconciler",
            now=now.isoformat(), lease_until=(now + timedelta(minutes=5)).isoformat(),
            allowed_statuses=("UNKNOWN",),
        )
        before_attempts = conn.execute(
            "SELECT count(*) FROM execution_attempt WHERE tenant_id=%s AND task_id=%s", (tenant_a, action),
        ).fetchone()[0]
    with pytest.raises(ValueError, match="操作已被領取或內容不符"):
        service.reconcile(conn, tenant_id=tenant_a, action=action)
    assert len(source.calls) == 1
    with db.tenant_transaction(conn, tenant_a):
        after_attempts = conn.execute(
            "SELECT count(*) FROM execution_attempt WHERE tenant_id=%s AND task_id=%s", (tenant_a, action),
        ).fetchone()[0]
        assert after_attempts == before_attempts
        execution_repository.release_lease(
            conn, tenant_id=tenant_a, task_id=action, fence_token=leased["lease_fence_token"],
        )
    assert service.reconcile(conn, tenant_id=tenant_a, action=action)["state"] == "SUCCEEDED"
    assert [m for m, _ in source.calls] == ["submit", "lookup"]

    # 6. 過期原單版本：拒絕執行，無新增供應商呼叫或帳本寫入
    source.item = uid()
    stale_request = approve(conn, tenant_a, setup)
    with db.tenant_transaction(conn, tenant_a):
        conn.execute(
            "UPDATE order_record SET revision=revision+1 WHERE tenant_id=%s AND id=%s",
            (tenant_a, args["order_id"]),
        )
    with pytest.raises(ValueError, match="試算已變，需重新確認"):
        service.execute(conn, **stale_request)
    assert len(source.calls) == 2 and balance(conn, tenant_a, args) == (0, 60)
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            "SELECT count(*) FROM remedy_action WHERE tenant_id=%s AND preview_id=%s",
            (tenant_a, stale_request["preview"]),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM refund WHERE tenant_id=%s", (tenant_a,),
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM credit_ledger_entry WHERE tenant_id=%s", (tenant_a,),
        ).fetchone()[0] == 0
