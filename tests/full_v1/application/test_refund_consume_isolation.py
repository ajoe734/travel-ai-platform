"""FV1-APP-SINGLE-ENTRY F1 快速回歸：Refunds.consume 逐案隔離、原鍵查核與錯誤透傳。

走正式 Refunds.consume、_Dispatch、Aftercare.reconcile／execute、Refunds.authorize、
Refunds._route；只替換 DB 連線、交易、require_store_session、_check、_claim、
claim_attempt 與 _call 等邊界，不 mock 掉逐案迴圈或 _Dispatch._prepare。
"""
from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import psycopg
import pytest

from db.repository.errors import (
    IdempotencyConflict,
    InsufficientRefundBalance,
    RefundRouteMismatch,
    VersionConflict,
)
from services.aftercare.service import operation_key
from services.application import refunds as refunds_mod
from services.application.http import AuthenticatedContext, _HttpError
from services.application.refunds import RefundRoute, Refunds, _Withdrawn
from services.application.runtime import ACTOR as OFFLINE_ACTOR
from services.application.threads import ThreadRuntime
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import authorization_revoked

TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ACTOR = "00000000-0000-4000-8000-000000000002"
CUST = "00000000-0000-4000-8000-000000000003"
SESSION_ID = "77777777-7777-4777-8777-111111111111"
CONN_ID = "66666666-6666-4666-8666-111111111111"

CASES = {
    "A": (
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-111111111111",
        "33333333-3333-4333-8333-111111111111",
        "44444444-4444-4444-8444-111111111111",
        "55555555-5555-4555-8555-111111111111",
    ),
    "B": (
        "11111111-1111-4111-8111-222222222222",
        "22222222-2222-4222-8222-222222222222",
        "33333333-3333-4333-8333-222222222222",
        "44444444-4444-4444-8444-222222222222",
        "55555555-5555-4555-8555-222222222222",
    ),
    "C": (
        "11111111-1111-4111-8111-333333333333",
        "22222222-2222-4222-8222-333333333333",
        "33333333-3333-4333-8333-333333333333",
        "44444444-4444-4444-8444-333333333333",
        "55555555-5555-4555-8555-333333333333",
    ),
}


def test_offline_viewer_skips_pending_and_refund_io():
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [("VIEWER",)]
    repo = SimpleNamespace(
        _actor_id=OFFLINE_ACTOR, short_tx=lambda tenant: nullcontext(conn), _connection_factory=Mock(),
    )
    service = Refunds.development(repo, None, {"store": TENANT})
    service._pending = Mock(return_value=[])
    assert service.consume(TENANT) == 0
    assert conn.execute.call_args.args[1] == (TENANT, OFFLINE_ACTOR)
    service._pending.assert_not_called()
    repo._connection_factory.assert_not_called()


def _merchant_ctx():
    return AuthenticatedContext(
        TENANT,
        {"actor_kind": "EMPLOYEE", "actor_id": ACTOR},
        "MERCHANT_USER",
        frozenset({"workbench:read", "workbench:write"}),
        session_id=SESSION_ID,
    )


def _plan(label):
    work, order, payment, _, _ = CASES[label]
    pay = {"id": payment, "collector": CONN_ID, "environment": "MOCK", "captured": 100}
    return {
        "actor": ACTOR,
        "operation": "REFUND",
        "option": "FULL",
        "decision": None,
        "order": {
            "tenant_id": TENANT,
            "work_id": work,
            "order_id": order,
            "case_id": f"case-{label}",
            "currency": "TWD",
            "scale": "iso4217-TWD",
            "payment": pay,
        },
        "source": {
            "tenant_id": TENANT,
            "order_id": order,
            "operation": "REFUND",
            "connector": CONN_ID,
            "account": CONN_ID,
            "amount": 100,
            "item": payment,
            "policy_version": "v1",
            "subject": {"actor_kind": "CUSTOMER", "actor_id": CUST},
            "expires_at": "2099-01-01T00:00:00+00:00",
            "route": pay,
        },
    }


def _label_for_work(work_id):
    return next(label for label, values in CASES.items() if values[0] == work_id)


def _run_harness(labels, *, mode, failures=None, claim_attempt_err=None, claim_err=None, check_err=None, binding_err=None):
    """以正式 Refunds.consume 驅動指定案件集合，回傳 (service, ctx, calls, state)。"""
    failures = failures or {}
    plans = {label: _plan(label) for label in labels}
    action_ids = {label: CASES[label][4] for label in labels}
    action_to_label = {aid: label for label, aid in action_ids.items()}
    done = set()
    calls = []

    class FakeResult:
        def __init__(self, one=None, all_=None):
            self._one, self._all = one, all_

        def fetchone(self):
            return self._one

        def fetchall(self):
            return self._all

    class FakeConn:
        info = SimpleNamespace(transaction_status=0)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=()):
            if "FROM remedy_preview p" in sql:
                rows = []
                for label in labels:
                    if label in done:
                        continue
                    _, _, _, pid, aid = CASES[label]
                    rows.append((
                        pid,
                        {"evidence_ref": f"e-{label}", "target_hash": payload_hash(plans[label]), "binding_hash": None},
                        aid if mode == "reconcile" else None,
                        plans[label],
                    ))
                return FakeResult(all_=rows)
            if "FROM remedy_action a" in sql:
                aid = params[1]
                label = action_to_label[aid]
                plan = plans[label]
                cmd = {
                    "id": aid,
                    "operation": "REFUND",
                    "plan": plan,
                    "hash": payload_hash(plan),
                    "key": operation_key(plan["order"], "REFUND", plan["source"]),
                }
                return FakeResult(one=("UNKNOWN", cmd, "UNKNOWN"))
            return FakeResult(one=(1,), all_=[])

    class FakeProvider:
        def permits(self, *args):
            return True

        def current(self, *args):
            return {}

        def submit(self, cmd):
            raise AssertionError("provider must be invoked via _call boundary")

        def lookup(self, cmd):
            raise AssertionError("provider must be invoked via _call boundary")

    def authorize_fn(_conn, _ctx, work, _action):
        label = _label_for_work(work)
        return failures.get(label) != "revoke"

    def source_fn(_conn, _tenant, work, _order, _payment):
        label = _label_for_work(work)
        if failures.get(label) == "pause":
            return None
        provider = FakeProvider()
        return RefundRoute(provider, provider, "MOCK", CONN_ID, CONN_ID)

    def binding_fn(_conn, _ctx, work):
        label = _label_for_work(work)
        if binding_err and label in binding_err:
            raise binding_err[label]
        return {"work_id": work}

    repo = SimpleNamespace(
        _actor_id=ACTOR,
        _connection_factory=lambda: FakeConn(),
        short_tx=lambda _tenant: nullcontext(FakeConn()),
    )
    threads = ThreadRuntime(connect=lambda: FakeConn(), authorize=authorize_fn, environment="MOCK")
    svc = Refunds(repo, threads, source_fn, binding_fn)

    def fake_claim_attempt(conn, cmd, lookup):
        label = action_to_label[cmd["id"]]
        if claim_attempt_err and label in claim_attempt_err:
            raise claim_attempt_err[label]
        return ("att-" + label, 1, 1)

    def fake_claim(self, conn, actor, preview):
        label = _label_for_work(self.plan["order"]["work_id"])
        self._prepare(conn, "dispatch")
        self.refunds._check(conn, self.context, self.route, self.plan)
        if claim_err and label in claim_err:
            raise claim_err[label]
        cmd = {
            "id": action_ids[label],
            "operation": "REFUND",
            "plan": self.plan,
            "hash": payload_hash(self.plan),
            "key": operation_key(self.plan["order"], "REFUND", self.plan["source"]),
        }
        return cmd, ("att-" + label, 1, 1)

    def fake_call(self, conn, cmd, attempt, lookup):
        label = _label_for_work(self.plan["order"]["work_id"])
        calls.append((label, "lookup" if lookup else "submit", cmd["key"]))
        done.add(label)
        return {"id": cmd["id"], "state": "SUCCEEDED"}

    def fake_check(self, conn, context, route, plan, *, lookup=False):
        label = _label_for_work(plan["order"]["work_id"])
        if check_err and label in check_err:
            raise check_err[label]
        if not lookup and binding_err and label in binding_err:
            # 模擬 check_traveler_binding 於旅客綁定撤回時拋出 PermissionError
            self.binding(conn, context, plan["order"]["work_id"])
        return None

    patches = (
        patch.object(refunds_mod, "require_store_session", lambda *a, **kw: None),
        patch.object(refunds_mod.full_v1, "store_transaction", lambda *a, **kw: nullcontext()),
        patch.object(refunds_mod.Refunds, "_check", fake_check),
        patch("services.aftercare.service.claim_attempt", fake_claim_attempt),
        patch.object(refunds_mod._Dispatch, "_claim", fake_claim),
        patch.object(refunds_mod._Dispatch, "_call", fake_call),
    )

    def invoke():
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            return svc.consume(TENANT, context=_merchant_ctx())

    return invoke, failures, calls, plans


@pytest.mark.parametrize("failure,expected_exc", [
    ("revoke", PermissionError),
    ("pause", _HttpError),
    ("claim_attempt", ValueError),
])
def test_reconcile_isolates_failed_case_and_resumes_with_original_key(failure, expected_exc):
    failures = {"A": failure} if failure in ("revoke", "pause") else {}
    claim_attempt_err = {"A": ValueError("租約仍被占用")} if failure == "claim_attempt" else {}
    invoke, mut_failures, calls, plans = _run_harness(
        ("A", "B"), mode="reconcile", failures=failures, claim_attempt_err=claim_attempt_err
    )
    with pytest.raises(expected_exc):
        invoke()
    expected_key_b = operation_key(plans["B"]["order"], "REFUND", plans["B"]["source"])
    assert calls == [("B", "lookup", expected_key_b)]

    # 恢復 A 後以原鍵接續查核，B 不重複呼叫
    mut_failures.clear()
    claim_attempt_err.clear()
    assert invoke() == 1
    expected_key_a = operation_key(plans["A"]["order"], "REFUND", plans["A"]["source"])
    assert calls == [("B", "lookup", expected_key_b), ("A", "lookup", expected_key_a)]
    assert invoke() == 0


@pytest.mark.parametrize("failure,expected_exc", [
    ("revoke", PermissionError),
    ("pause", _HttpError),
    ("binding_revoked", PermissionError),
    ("preview_changed", ValueError),
    ("auth_error", type(authorization_revoked("撤回"))),
])
def test_execute_isolates_failed_case_and_resumes_with_original_key(failure, expected_exc):
    failures = {"A": failure} if failure in ("revoke", "pause") else {}
    binding_err = {"A": PermissionError("binding revoked")} if failure == "binding_revoked" else {}
    claim_err = {}
    if failure == "preview_changed":
        claim_err["A"] = ValueError("試算已變，需重新確認")
    elif failure == "auth_error":
        claim_err["A"] = authorization_revoked("撤回")
    invoke, mut_failures, calls, plans = _run_harness(
        ("A", "B"), mode="execute", failures=failures, binding_err=binding_err, claim_err=claim_err
    )
    with pytest.raises(expected_exc):
        invoke()
    expected_key_b = operation_key(plans["B"]["order"], "REFUND", plans["B"]["source"])
    assert calls == [("B", "submit", expected_key_b)]

    # 恢復 A 後以原鍵送出 1 次，B 不重複送出
    mut_failures.clear()
    binding_err.clear()
    claim_err.clear()
    assert invoke() == 1
    expected_key_a = operation_key(plans["A"]["order"], "REFUND", plans["A"]["source"])
    assert calls == [("B", "submit", expected_key_b), ("A", "submit", expected_key_a)]
    assert invoke() == 0


def test_withdrawn_stays_silent_and_does_not_block_other_case():
    invoke, _, calls, plans = _run_harness(("A", "B"), mode="execute", claim_err={"A": _Withdrawn()})
    assert invoke() == 1
    expected_key_b = operation_key(plans["B"]["order"], "REFUND", plans["B"]["source"])
    assert calls == [("B", "submit", expected_key_b)]

    invoke_only_a, _, calls_only_a, _ = _run_harness(("A",), mode="execute", claim_err={"A": _Withdrawn()})
    assert invoke_only_a() == 0
    assert calls_only_a == []


def test_reports_first_error_when_multiple_cases_fail():
    invoke, _, calls, plans = _run_harness(
        ("A", "B", "C"), mode="reconcile", failures={"A": "revoke", "B": "pause"}
    )
    with pytest.raises(PermissionError):
        invoke()
    expected_key_c = operation_key(plans["C"]["order"], "REFUND", plans["C"]["source"])
    assert calls == [("C", "lookup", expected_key_c)]


@pytest.mark.parametrize("repo_err", [
    VersionConflict("conflict"),
    InsufficientRefundBalance("insufficient"),
    RefundRouteMismatch("mismatch"),
    IdempotencyConflict("duplicate"),
])
def test_repository_rejection_errors_are_isolated(repo_err):
    invoke, _, calls, plans = _run_harness(("A", "B"), mode="execute", claim_err={"A": repo_err})
    with pytest.raises(type(repo_err)):
        invoke()
    expected_key_b = operation_key(plans["B"]["order"], "REFUND", plans["B"]["source"])
    assert calls == [("B", "submit", expected_key_b)]


@pytest.mark.parametrize("mode", ["reconcile", "execute"])
@pytest.mark.parametrize("fatal", [
    RuntimeError("bug"),
    TypeError("bad type"),
    KeyError("missing"),
    psycopg.OperationalError("db lost"),
])
def test_database_and_programming_errors_are_not_swallowed(mode, fatal):
    invoke, _, calls, _ = _run_harness(("A", "B"), mode=mode, check_err={"A": fatal})
    with pytest.raises(type(fatal)):
        invoke()
    assert calls == []
