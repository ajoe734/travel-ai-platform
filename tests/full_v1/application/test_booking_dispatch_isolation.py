"""FV1-APP-SINGLE-ENTRY F4 快速回歸：Booking.dispatch 與 reconcile_payments 逐案隔離。

走正式 Booking.dispatch、Booking._dispatch_task、Booking.reconcile_payments、
Booking._payment、mark_booking_dispatched -> AuthorizationService.mark_dispatched，
以及 booking_provider.check_writer；只替換 DB 連線、登入檢查、報價讀取與外部 I/O 邊界，
不 mock 掉逐案迴圈。
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
import pytest

from connectors.errors import CapabilityUnavailableError
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.types import AuthorizationState
from services.application import booking as booking_mod
from services.application import refunds as refunds_mod, runtime
from services.application.booking import Booking
from services.application.http import AuthenticatedContext, _HttpError
from services.authorization.errors import AuthorizationError
from services.authorization.repository import ref
from services.authorization.service import AuthorizationService
from services.fulfillment import booking_provider
from services.fulfillment.booking_authority import mark_booking_dispatched
from services.fulfillment.errors import TaskLeaseContendedError, WorkPhaseMismatchError
from services.fulfillment.quote_availability import Unavailable
from services.workbench.errors import VersionConflictError

TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ME = "00000000-0000-4000-8000-000000000002"
SESSION_ID = "77777777-7777-4777-8777-111111111111"
NOW = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)



SOUTH = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


@pytest.mark.parametrize("module", [booking_mod, refunds_mod], ids=["dispatch", "consume"])
@pytest.mark.parametrize("tenant,other", [(TENANT, SOUTH), (SOUTH, TENANT)], ids=["north", "south"])
def test_offline_background_identity_and_revocation(module, tenant, other):
    """兩個入口共用同一組據點檢查，保留正式 session 與即時在職判斷。"""
    role = "OPERATOR"

    def execute(sql, params=()):
        if "FROM tenant" in sql:
            return SimpleNamespace(fetchone=lambda: (tenant, "MOCK"))
        assert "FROM store_membership" in sql
        assert params[:2] == (tenant, runtime.ACTOR)
        if "SELECT store_role" in sql:
            return SimpleNamespace(fetchall=lambda: [(role,)] if role else [])
        return SimpleNamespace(fetchone=lambda: (1,) if role in params[2] else None)

    conn = SimpleNamespace(execute=execute)
    repo = SimpleNamespace(
        _actor_id=runtime.ACTOR, short_tx=Mock(return_value=nullcontext(conn)),
        _connection_factory=Mock(side_effect=AssertionError("不得開啟退款連線")),
    )
    store = {"store": tenant}
    if module is booking_mod:
        service = Booking.development(repo, None, store, "TWD")
        invoke = service.dispatch
        service._dispatch_task = Mock(side_effect=AssertionError("不得派送訂位"))
    else:
        service = refunds_mod.Refunds.development(repo, None, store)
        invoke = service.consume
    service._pending = Mock(return_value=[])

    with pytest.raises(PermissionError):
        invoke(other)
    repo.short_tx.assert_not_called()
    service._pending.assert_not_called()

    with patch.object(module, "require_store_session", wraps=module.require_store_session) as check:
        assert invoke(tenant) == 0
        first = check.call_args.args[1]
        expected = AuthenticatedContext(
            tenant, {"actor_kind": "EMPLOYEE", "actor_id": runtime.ACTOR}, "MERCHANT_USER",
            frozenset({"workbench:read", "workbench:write", "journeys:offline"}),
        )
        assert first == expected
        assert first.actor is not runtime.EMPLOYEE
        first.actor["actor_id"] = "changed"
        assert invoke(tenant) == 0
        second = check.call_args.args[1]
        assert second == expected
        assert second.actor is not first.actor
        assert runtime.EMPLOYEE == expected.actor
        assert service._pending.call_count == 2
        service._pending.reset_mock()
        role = None
        with pytest.raises(PermissionError):
            invoke(tenant)
        service._pending.assert_not_called()
        assert check.call_count == 3


def _merchant_ctx():
    return AuthenticatedContext(
        TENANT,
        {"actor_kind": "EMPLOYEE", "actor_id": ME},
        "MERCHANT_USER",
        frozenset({"workbench:read", "workbench:write"}),
        session_id=SESSION_ID,
    )


def _make_cases(labels):
    return {
        label: {
            "task_id": str(uuid4()),
            "work_id": str(uuid4()),
            "quote_id": f"quote-{label}",
            "order_id": f"order-{label}",
            "business_key": f"booking.create:quote-{label}",
            "payment_key": f"payment.capture:order-{label}",
        }
        for label in labels
    }


def _suspended_connector():
    connector = ExperienceReservationMock({"p": 2})
    cap = connector._capabilities["booking.create"]
    connector._capabilities["booking.create"] = replace(
        cap, authorization_state=AuthorizationState.REVOKED
    )
    return connector


def _run_dispatch_harness(labels, *, status="NEW", failures=None):
    failures = dict(failures or {})
    cases = _make_cases(labels)
    by_work = {info["work_id"]: (label, info) for label, info in cases.items()}
    done = set()
    calls = []

    class FakeConn:
        def execute(self, sql, params=()):
            return SimpleNamespace(fetchone=lambda: (NOW,), fetchall=lambda: [])

    target = {
        "expires_at": "2099-01-01T00:00:00+00:00",
        "quote": {"kind": "experience", "product_id": "p", "terms": {"shared": []}},
        "party_size": 1,
    }

    def service_for(label):
        info = cases[label]
        task = {
            "id": info["task_id"],
            "work_id": info["work_id"],
            "business_key": info["business_key"],
            "request_hash": f"hash-{label}",
            "authorization_use_id": f"use-{label}",
            "manifest_item_id": "booking",
            "request_snapshot": {"approval_id": f"customer-{label}"},
        }

        class AuthRepo:
            conn = FakeConn()
            tenant = TENANT

            def command(self, *args):
                return nullcontext()

            def lock_for(self, *args):
                return nullcontext()

            def is_approval_effective(self, tenant, approval_id, at):
                return not (approval_id == "merchant" and failures.get(label) == "merchant_revoked")

            def get_idempotency(self, *args):
                return {"request_hash": task["request_hash"], "result_ref": {"id": f"auth-{label}"}}

            def get_authorization_use(self, *args):
                return {
                    "id": task["authorization_use_id"],
                    "root_task_id": ref(TENANT, info["task_id"]),
                    "root_business_key": info["business_key"],
                    "request_hash": task["request_hash"],
                }

            def get_authorization(self, *args):
                return {"id": f"auth-{label}", "approval_refs": [ref(TENANT, "merchant")]}

            def recheck(self, *args, **kwargs):
                pass

            def mark_dispatched(self, *args):
                pass

        def run_op(conn, **kwargs):
            fault = failures.get(label)
            if isinstance(fault, BaseException):
                raise fault
            if fault == "phase_mismatch":
                raise WorkPhaseMismatchError("phase changed")
            if fault == "lease_contended":
                raise TaskLeaseContendedError("held by another worker")
            if fault == "capability_unavailable":
                booking_provider.check_writer(
                    _suspended_connector(),
                    target["quote"],
                    lambda _q: None,
                )
            if status == "NEW":
                mark_booking_dispatched(AuthorizationService(AuthRepo()), TENANT, task, NOW.isoformat())
            calls.append((label, "dispatch" if status == "NEW" else "reconcile", info["business_key"]))
            done.add(label)

        return SimpleNamespace(dispatch_booking=run_op, reconcile_booking=run_op)

    svc = object.__new__(Booking)
    svc.store = None
    svc.environment = "MOCK"
    svc.repository = SimpleNamespace(_actor_id=ME, short_tx=lambda _t: nullcontext(FakeConn()))
    svc._pending = lambda _c, _t: [
        (cases[label]["task_id"], cases[label]["work_id"], status, target)
        for label in labels
        if label not in done
    ]

    def authorize_fn(_conn, _ctx, work, _action):
        label, _ = by_work[work]
        if failures.get(label) == "work_revoked":
            raise PermissionError("work revoked")

    def route_fn(_conn, _ctx, work, _action, _product_id, _party, *, target=None):
        label, _ = by_work[work]
        if failures.get(label) == "source_paused":
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未指派訂位來源")
        return SimpleNamespace(label=label, snapshot=lambda _t: 1)

    def fake_authority(_conn, _booking, _ctx, work):
        label, _ = by_work[work]
        if failures.get(label) == "version_conflict":
            raise VersionConflictError("報價內容已變更")
        return SimpleNamespace(target=target, check_subject=lambda _a: None)

    def fake_refresh(_repo, _tenant, route, _verify):
        if failures.get(route.label) == "quote_unavailable":
            raise Unavailable("source down")
        return None, 1

    svc.authorize = authorize_fn
    svc.route = route_fn
    svc._service = lambda _ctx, _tgt, _cat, route, _act: service_for(route.label)
    ctx = _merchant_ctx()

    def invoke():
        with (
            patch.object(booking_mod, "require_store_session", lambda *a, **kw: None),
            patch.object(booking_mod, "booking_demand_is_current", lambda *a: True),
            patch.object(booking_mod, "BookingAuthority", fake_authority),
            patch.object(booking_mod, "refresh", fake_refresh),
        ):
            return svc.dispatch(TENANT, context=ctx)

    return invoke, failures, calls, cases


@pytest.mark.parametrize("fault,expected_exc", [
    ("merchant_revoked", AuthorizationError),
    ("work_revoked", PermissionError),
    ("source_paused", _HttpError),
    ("quote_unavailable", Unavailable),
    ("version_conflict", VersionConflictError),
    ("phase_mismatch", WorkPhaseMismatchError),
    ("lease_contended", TaskLeaseContendedError),
    ("capability_unavailable", CapabilityUnavailableError),
])
def test_dispatch_new_isolates_single_case_and_resumes_with_original_key(fault, expected_exc):
    invoke, failures, calls, cases = _run_dispatch_harness(("A", "B"), status="NEW", failures={"A": fault})
    for _ in range(3):
        with pytest.raises(expected_exc):
            invoke()
    assert calls == [("B", "dispatch", cases["B"]["business_key"])]

    failures.clear()
    assert invoke() == 1
    assert calls == [
        ("B", "dispatch", cases["B"]["business_key"]),
        ("A", "dispatch", cases["A"]["business_key"]),
    ]
    assert invoke() == 0


@pytest.mark.parametrize("fault,expected_exc", [
    ("lease_contended", TaskLeaseContendedError),
    ("work_revoked", PermissionError),
    ("source_paused", _HttpError),
    ("capability_unavailable", CapabilityUnavailableError),
])
def test_dispatch_unknown_isolates_single_case_and_resumes_with_original_key(fault, expected_exc):
    invoke, failures, calls, cases = _run_dispatch_harness(("A", "B"), status="UNKNOWN", failures={"A": fault})
    for _ in range(2):
        with pytest.raises(expected_exc):
            invoke()
    assert calls == [("B", "reconcile", cases["B"]["business_key"])]

    failures.clear()
    assert invoke() == 1
    assert calls == [
        ("B", "reconcile", cases["B"]["business_key"]),
        ("A", "reconcile", cases["A"]["business_key"]),
    ]
    assert invoke() == 0


def test_dispatch_reports_first_error_when_multiple_cases_fail():
    invoke, _, calls, cases = _run_dispatch_harness(
        ("A", "B", "C"),
        status="NEW",
        failures={"A": "merchant_revoked", "B": "capability_unavailable"},
    )
    with pytest.raises(AuthorizationError):
        invoke()
    assert calls == [("C", "dispatch", cases["C"]["business_key"])]


@pytest.mark.parametrize("status", ["NEW", "UNKNOWN"])
@pytest.mark.parametrize("fatal", [
    RuntimeError("bug"),
    TypeError("bad type"),
    KeyError("missing"),
    psycopg.OperationalError("db lost"),
])
def test_dispatch_does_not_swallow_database_and_programming_errors(status, fatal):
    invoke, _, calls, _ = _run_dispatch_harness(("A", "B"), status=status, failures={"A": fatal})
    with pytest.raises(type(fatal)):
        invoke()
    assert calls == []


def _run_payment_harness(labels, *, failures=None):
    failures = dict(failures or {})
    cases = _make_cases(labels)
    by_work = {info["work_id"]: (label, info) for label, info in cases.items()}
    done = set()
    calls = []

    class FakeConn:
        def execute(self, sql, params=()):
            if "FROM execution_task t" in sql:
                rows = [(cases[label]["work_id"],) for label in labels if label not in done]
                return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: None)
            return SimpleNamespace(fetchone=lambda: (NOW,), fetchall=lambda: [])

    def fake_payment_request(auth):
        label, info = by_work[auth.work]
        fault = failures.get(label)
        if fault == "source_paused":
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未指派原收款來源")
        if fault == "version_conflict":
            raise VersionConflictError("訂位尚未由供應方受理")
        if fault == "phase_mismatch":
            raise WorkPhaseMismatchError("payment account mismatch")

        def process_return(*, tenant_id, task_id, now):
            active_fault = failures.get(label)
            if isinstance(active_fault, BaseException):
                raise active_fault
            if active_fault == "payment_already_attributed":
                raise ValueError("payment already attributed")
            if active_fault == "payment_state_changed":
                raise ValueError("payment route or state changed")
            calls.append((label, "lookup", info["payment_key"]))
            done.add(label)
            return {
                "id": info["order_id"],
                "payment_status": "CAPTURED",
                "supplier_booking_status": "CONFIRMED",
            }

        return SimpleNamespace(process_payment_return=process_return), info["task_id"], "PENDING", True

    def fake_authority(_conn, _ctx, work, _action):
        label, _ = by_work[work]
        if failures.get(label) == "work_revoked":
            raise PermissionError("work revoked")
        return SimpleNamespace(work=work)

    svc = object.__new__(Booking)
    svc.store = None
    svc.environment = "MOCK"
    svc.repository = SimpleNamespace(_actor_id=ME, short_tx=lambda _t: nullcontext(FakeConn()))
    svc._authority = fake_authority
    svc._payment_request = fake_payment_request
    ctx = _merchant_ctx()

    def invoke():
        with patch.object(booking_mod, "require_store_session", lambda *a, **kw: None):
            return svc.reconcile_payments(TENANT, context=ctx)

    return invoke, failures, calls, cases


@pytest.mark.parametrize("fault,expected_exc", [
    ("payment_already_attributed", ValueError),
    ("payment_state_changed", ValueError),
    ("work_revoked", PermissionError),
    ("source_paused", _HttpError),
    ("version_conflict", VersionConflictError),
    ("phase_mismatch", WorkPhaseMismatchError),
])
def test_reconcile_payments_isolates_single_case_and_resumes_with_original_key(fault, expected_exc):
    invoke, failures, calls, cases = _run_payment_harness(("A", "B"), failures={"A": fault})
    for _ in range(2):
        with pytest.raises(expected_exc):
            invoke()
    assert calls == [("B", "lookup", cases["B"]["payment_key"])]

    failures.clear()
    assert invoke() == 1
    assert calls == [
        ("B", "lookup", cases["B"]["payment_key"]),
        ("A", "lookup", cases["A"]["payment_key"]),
    ]
    assert invoke() == 0


def test_reconcile_payments_reports_first_error_when_multiple_cases_fail():
    invoke, _, calls, cases = _run_payment_harness(
        ("A", "B", "C"),
        failures={"A": "payment_already_attributed", "B": "work_revoked"},
    )
    with pytest.raises(ValueError, match="payment already attributed"):
        invoke()
    assert calls == [("C", "lookup", cases["C"]["payment_key"])]


@pytest.mark.parametrize("fatal", [
    RuntimeError("bug"),
    TypeError("bad type"),
    KeyError("missing"),
    psycopg.OperationalError("db lost"),
])
def test_reconcile_payments_does_not_swallow_database_and_programming_errors(fatal):
    invoke, _, calls, _ = _run_payment_harness(("A", "B"), failures={"A": fatal})
    with pytest.raises(type(fatal)):
        invoke()
    assert calls == []
