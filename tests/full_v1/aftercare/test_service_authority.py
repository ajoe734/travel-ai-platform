"""以合成決策和回執核對售後的批准、旅客同意及執行租約。"""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, create_autospec
from uuid import uuid4

import pytest
from psycopg.pq import TransactionStatus

from services.aftercare import service
from services.aftercare.decision import authorize
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError


NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)
TENANT, WORK, PREVIEW, CASE, ACTOR = (str(uuid4()) for _ in range(5))


@pytest.mark.parametrize("problem", [
    None, "missing_decision", "changed", "missing_approval", "revoked", "denied",
    "no_consent", "blank_consent_ref",
])
def test_exception_requires_current_approval_and_scoped_customer_confirmation(monkeypatch, problem):
    conn, source = Mock(), create_autospec(service.Authority, instance=True, spec_set=True)
    provider = Mock()
    repo = Mock(wraps=service.PostgresAuthorizationRepository)
    monkeypatch.setattr(service, "PostgresAuthorizationRepository", repo)
    subject = dict(actor_kind="CUSTOMER", actor_id=str(uuid4()))
    plan = dict(operation="REFUND", decision={"reason": "OVER_LIMIT"},
                order=dict(case_id=CASE, revision=2, work_id=WORK),
                source=dict(policy_version="v1", item="refund", subject=subject))
    digest = payload_hash(plan)
    decision = dict(work_id=WORK, target_revision=3 if problem == "changed" else 2,
                    revision=3, decision_type="AFTERCARE_EXCEPTION",
                    payload_hash=digest, display_payload=plan, selected_option_id="APPROVE_EXCEPTION")
    monkeypatch.setattr(service.approvals, "get_decision_request",
                        Mock(return_value=None if problem == "missing_decision" else decision))
    monkeypatch.setattr(service.approvals, "approval_is_effective", Mock(return_value=problem != "revoked"))
    issued, expires = NOW - timedelta(minutes=5), NOW + timedelta(minutes=5)
    merchant = dict(actor_kind="EMPLOYEE", actor_id=ACTOR)
    approval = (str(uuid4()), issued, expires, merchant, "merchant-proof", [{"item_id": "refund"}])
    source.permits.return_value = problem != "denied"
    source.consent_ref.return_value = " " if problem == "blank_consent_ref" else "customer-proof"
    consent = dict(tenant_id=TENANT, case_id=dict(tenant_id=TENANT, id=CASE), subject=subject,
                   target_type="RemedyPreview", target_id=PREVIEW, target_revision=2, target_hash=digest,
                   purpose="REFUND", confirmation_nonce_id="nonce", evidence_ref="customer-proof",
                   issued_at=issued.isoformat(), expires_at=expires.isoformat())
    source.confirmation.return_value = None if problem == "no_consent" else dict(
        consent, method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT")
    stored = dict(consent, case_id=CASE, id=str(uuid4()))
    conn.execute.return_value.fetchone.side_effect = [
        (TENANT, "read committed"), (NOW,), None if problem == "missing_approval" else approval, (stored,),
    ]
    aftercare = service.Aftercare(source, provider)
    if problem:
        with pytest.raises(AuthorizationError if problem in ("no_consent", "blank_consent_ref") else ValueError):
            aftercare._proofs(conn, ACTOR, PREVIEW, plan, digest)
        assert not any("INSERT" in query.args[0] for query in conn.execute.call_args_list)
        assert not provider.mock_calls
        if problem not in ("no_consent", "blank_consent_ref"):
            source.consent_ref.assert_not_called()
        return

    proofs = aftercare._proofs(conn, ACTOR, PREVIEW, plan, digest)
    assert authorize(plan, *proofs, NOW) == digest
    source.permits.assert_called_once_with(conn, merchant, "retain_approval", ("merchant-proof", PREVIEW, "refund"))
    # 交給共用同意儲存層的權限只限此次確認，不能借用售後操作權。
    authority = repo.call_args.kwargs["authority"]
    assert authority.permits(TENANT, merchant, "approve", "proof", PREVIEW) is False
    assert authority.current(TENANT, WORK, "other") is None
    assert authority.confirmation(str(uuid4()), "customer-proof") is None
    assert authority.confirmation(TENANT, "other") is None
    assert authority.confirmation(TENANT, "") is None
    source.confirmation.assert_called_once_with(TENANT, "customer-proof")
    assert not provider.mock_calls


@pytest.mark.parametrize("lookup", [False, True])
@pytest.mark.parametrize("problem", [None, "unavailable", "changed"])
def test_aftercare_only_records_an_attempt_for_the_claimed_plan(monkeypatch, lookup, problem):
    conn, tasks = Mock(), Mock()
    monkeypatch.setattr(service, "tasks", tasks)
    conn.execute.return_value.fetchone.side_effect = [(NOW,), (TENANT, "read committed"), (TENANT, "read committed")]
    plan = dict(operation="REFUND", amount=10)
    command = dict(id=str(uuid4()), plan=plan, hash=payload_hash(plan))
    claim = tasks.acquire_lease if lookup else tasks.claim_new_task_for_dispatch
    claim.return_value = None if problem == "unavailable" else dict(
        request_hash=command["hash"], revision=2, lease_fence_token=7)
    if problem == "changed":
        plan["amount"] = 11
    if problem:
        with pytest.raises(ValueError, match="操作已被領取或內容不符"):
            service.claim_attempt(conn, command, lookup)
        tasks.record_attempt.assert_not_called()
        return
    attempt, fence, revision = service.claim_attempt(conn, command, lookup)
    assert (fence, revision) == (7, 2)
    claim.assert_called_once()
    tasks.record_attempt.assert_called_once_with(conn, tenant_id=TENANT, task_id=command["id"], attempt_id=attempt,
        attempt_no=tasks.next_attempt_no.return_value, attempt_kind="RECONCILE" if lookup else "DISPATCH",
        fence_token=7, request_hash=command["hash"], started_at=NOW.isoformat())


@pytest.mark.parametrize("scenario", ["missing_decision", "missing_confirmation", "unavailable_lease"])
def test_execute_rejects_missing_decision_consent_or_lease_without_calling_provider(monkeypatch, scenario):
    conn = Mock()
    conn.info.transaction_status = TransactionStatus.IDLE
    provider = Mock()
    source = create_autospec(service.Authority, instance=True, spec_set=True)
    subject = dict(actor_kind="CUSTOMER", actor_id=str(uuid4()))
    expires = (NOW + timedelta(minutes=10)).isoformat()
    order_id = str(uuid4())
    payment = dict(id=str(uuid4()), collector="mock-collector", environment="MOCK",
                   transaction="tx-1", captured=100, refunded=0, reserved=0)
    order = dict(tenant_id=TENANT, order_id=order_id, work_id=WORK, case_id=CASE, complaint_id=None,
                 revision=1, status="CONFIRMED", currency="TWD", scale="iso4217-minor-unit-2",
                 quote_hash="a" * 64, promise={}, owner=dict(actor_kind="AI_AGENT", actor_id=ACTOR),
                 owner_revision=1, total="100", payment=payment)
    raw_source = dict(subject=subject, order_revision=1, quote_hash="a" * 64, order_id=order_id,
                      tenant_id=TENANT, operation="REFUND", segment="A", segments=["A"], impacts={},
                      owner="support", account="mock-collector", policy_version="v1", evidence="ev",
                      enabled=True, conflict=False, budget="2026-Q4", budget_limit=100,
                      limit=50 if scenario == "missing_decision" else 60, amount=60, fee=0,
                      ticket=dict(state="PARTIAL", issuer_evidence="issued", allowed=["REFUND"], refundable=60),
                      item=str(uuid4()), route=payment, available_balance=100,
                      balance_reconciled=True, cap_enforced=True, connector=str(uuid4()),
                      expires_at=expires)
    plan = service.apply_policy(service.evaluate(order, "REFUND", raw_source, NOW), 100)
    plan.update(actor=ACTOR, option="standard")
    digest = payload_hash(plan)

    def fetchone_for_sql():
        sql_results = {
            "preview_payload": (plan, digest),
            "remedy_action": None,
            "current_setting": (TENANT, "read committed"),
            "clock_timestamp": (NOW,),
        }
        last = {"row": None}

        def execute(sql, params=None):
            cursor = Mock()
            if "FROM remedy_action" in sql:
                last["row"] = sql_results["remedy_action"]
            elif "FROM remedy_preview" in sql:
                last["row"] = sql_results["preview_payload"]
            elif "current_setting" in sql:
                last["row"] = sql_results["current_setting"]
            elif "clock_timestamp" in sql:
                last["row"] = sql_results["clock_timestamp"]
            else:
                last["row"] = (1,)
            cursor.fetchone.return_value = last["row"]
            return cursor

        return execute

    conn.execute.side_effect = fetchone_for_sql()
    source.permits.return_value = True
    source.current.return_value = raw_source
    source.consent_ref.return_value = "customer-proof"
    issued = (NOW - timedelta(minutes=5)).isoformat()
    consent = dict(tenant_id=TENANT, case_id=dict(tenant_id=TENANT, id=CASE), subject=subject,
                   target_type="RemedyPreview", target_id=PREVIEW, target_revision=1, target_hash=digest,
                   purpose="REFUND", confirmation_nonce_id="nonce", evidence_ref="customer-proof",
                   issued_at=issued, expires_at=expires)
    source.confirmation.return_value = None if scenario == "missing_confirmation" else dict(
        consent, method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT")
    stored = dict(consent, case_id=CASE, id=str(uuid4()))

    orig_execute = conn.execute.side_effect

    def execute_with_consent(sql, params=None):
        if "FROM customer_consent" in sql:
            cursor = Mock()
            cursor.fetchone.return_value = (stored,)
            return cursor
        return orig_execute(sql, params)

    conn.execute.side_effect = execute_with_consent
    monkeypatch.setattr(service, "original", lambda *args: order)
    monkeypatch.setattr(service, "budget", lambda *args: 100)
    monkeypatch.setattr(service.approvals, "lock_authority", Mock())
    monkeypatch.setattr(service.approvals, "get_decision_request", Mock(return_value=None))
    tasks = Mock()
    tasks.claim_new_task_for_dispatch.return_value = None
    monkeypatch.setattr(service, "tasks", tasks)

    aftercare = service.Aftercare(source, provider)
    monkeypatch.setattr(aftercare, "_transaction", lambda *args: nullcontext())
    expected_exc = AuthorizationError if scenario == "missing_confirmation" else ValueError
    with pytest.raises(expected_exc):
        aftercare.execute(conn, tenant_id=TENANT, actor=ACTOR, preview=PREVIEW)
    provider.submit.assert_not_called()
    provider.lookup.assert_not_called()
    tasks.record_attempt.assert_not_called()
