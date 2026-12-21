"""Unit tests for verified notification dispatch usage attribution.

These tests mock ONLY the PostgreSQL wire/repository boundary
(``services.billing.results.repo`` and an in-memory SQL responder implementing
the exact queries issued by ``services.delivery.receipt_replay`` and
``services.billing.results``) so the real replay, verification, hashing,
pricing, reconciliation, and audit logic runs without a database server.

Real PostgreSQL RLS, triggers, advisory locks, FK constraints, and StoreSession
persistence are covered separately in
``tests/db/full_v1_improvement/test_notification_usage_replay.py``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from db.repository.errors import IdempotencyConflict, RepositoryError
from services.billing import results as billing_results
from services.billing.audit import audit_usage
from services.billing.reconciliation import reconcile
from services.billing.results import (
    charge_result,
    digest,
    record_notification_usage_cost,
    record_usage_cost,
)
from services.delivery.receipt_replay import (
    NOTIFICATION_OPERATION,
    OUTBOX_AGGREGATE,
    OUTBOX_SCHEMA,
    RECEIPT_SCHEMA,
    replay_notification,
)

TENANT_A = "00000000-0000-4000-8000-000000000001"
TENANT_B = "00000000-0000-4000-8000-000000000002"
ACCOUNT_A = "00000000-0000-4000-8000-0000000000a1"
ACCOUNT_B = "00000000-0000-4000-8000-0000000000b2"
SOURCE_A = {
    "connector_account_id": ACCOUNT_A,
    "environment": "MOCK",
    "producer": "notify-channel",
}
TWD_SCALE = "iso4217-minor-unit-2"
CONTRACT_ID = "enterprise-plan"
BASE_TIME = datetime(2026, 12, 1, 0, 0, 1, tzinfo=timezone.utc)


def _uid() -> str:
    return str(uuid4())


def _norm_uuid(value: object) -> str | None:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        try:
            return str(UUID(value))
        except ValueError:
            return None
    return None


class _Cursor:
    def __init__(self, rows: list[tuple]):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _SyntheticNotificationDB:
    """In-memory store matching the SQL queries used by receipt_replay & results."""

    def __init__(self, tenant_id: str):
        self.current_tenant = tenant_id
        self.isolation = "read committed"
        self.works: dict[tuple[str, str], dict] = {}
        self.work_events: list[dict] = []
        self.tasks: dict[tuple[str, str], dict] = {}
        self.attempts: dict[tuple[str, str], dict] = {}
        self.outbox: list[dict] = []
        self.inbox: list[dict] = []
        self.contracts: list[dict] = []
        self.costs: list[dict] = []
        self.fees: list[dict] = []
        self.execute_count = 0

    def add_work(self, tenant_id: str, case_id: str, *, status: str = "COMPLETED", taken_over: bool = False) -> str:
        work_id = _uid()
        self.works[(tenant_id, work_id)] = {"case_id": case_id, "status": status}
        if taken_over:
            self.work_events.append({
                "tenant_id": tenant_id,
                "work_id": work_id,
                "event_type": "work.taken_over",
            })
        return work_id

    def add_contract(
        self,
        tenant_id: str,
        *,
        contract_id: str = CONTRACT_ID,
        effective_at: datetime | None = None,
        included: int = 1,
        rate: int = 3,
    ):
        terms = {
            "rates": {
                "WORK_COMPLETED": {"unit": "work", "minor_units": 10, "included": 0},
                "NOTIFICATION_DELIVERED": {"unit": "notification", "minor_units": rate, "included": included},
            }
        }
        row = {
            "tenant_id": tenant_id,
            "id": _uid(),
            "contract_id": contract_id,
            "version": 1,
            "terms": terms,
            "terms_hash": digest(terms),
            "currency": "TWD",
            "currency_scale_ref": TWD_SCALE,
            "effective_at": effective_at or (BASE_TIME - timedelta(days=1)),
        }
        self.contracts.append(row)
        return row

    def add_notification(
        self,
        tenant_id: str,
        work_id: str,
        *,
        attempts: int = 1,
        source: dict | None = None,
        attempt_kind: str = "DISPATCH",
        omit_dispatch: tuple[int, ...] = (),
        started_at: datetime | None = None,
        snapshot_case=str,
        include_snapshot_source: bool = False,
        tamper_dispatch: dict | None = None,
        required: bool = True,
    ) -> tuple[str, str, list[str]]:
        notification_id = _uid()
        task_id = _uid()
        attempt_ids = [_uid() for _ in range(attempts)]
        src = dict(SOURCE_A if source is None else source)
        result = {
            "transaction_id": "booking-1",
            "voucher_ref": "voucher-1@v1",
            "required": required,
            "route": {
                "subject_id": "cust-1",
                "channel_id": "chan-1",
                "purpose": "SERVICE",
                "kind": "NOTICE",
            },
        }
        snapshot = {"notification_id": snapshot_case(notification_id)}
        if include_snapshot_source:
            snapshot.update(result, **src)
        req_hash = digest(snapshot)
        self.tasks[(tenant_id, task_id)] = {
            "id": task_id,
            "work_id": work_id,
            "kind": "ACTION",
            "operation": NOTIFICATION_OPERATION,
            "request_hash": req_hash,
            "request_snapshot": snapshot,
        }
        self.outbox.append({
            "tenant_id": tenant_id,
            "aggregate_type": OUTBOX_AGGREGATE,
            "aggregate_id": notification_id,
            "sequence": 1,
            "event_type": "RESULT",
            "schema_version": OUTBOX_SCHEMA,
            "payload": result,
        })
        seq = 1
        start = started_at or BASE_TIME
        for idx, attempt_id in enumerate(attempt_ids, start=1):
            self.attempts[(tenant_id, attempt_id)] = {
                "id": attempt_id,
                "task_id": task_id,
                "attempt_kind": attempt_kind,
                "request_hash": req_hash,
                "started_at": start + timedelta(seconds=(idx - 1) * 10),
            }
            if idx in omit_dispatch:
                continue
            seq += 1
            payload = {"attempt_id": attempt_id, "task_id": task_id, **src}
            if tamper_dispatch and idx == attempts:
                payload.update(tamper_dispatch)
            self.outbox.append({
                "tenant_id": tenant_id,
                "aggregate_type": OUTBOX_AGGREGATE,
                "aggregate_id": notification_id,
                "sequence": seq,
                "event_type": "DISPATCH",
                "schema_version": OUTBOX_SCHEMA,
                "payload": payload,
            })
        return notification_id, task_id, attempt_ids

    def append_attempt(
        self,
        tenant_id: str,
        notification_id: str,
        task_id: str,
        *,
        source: dict | None = None,
        attempt_kind: str = "DISPATCH",
        started_at: datetime | None = None,
        omit_dispatch: bool = False,
        tamper_dispatch: dict | None = None,
    ) -> str:
        task = self.tasks[(tenant_id, task_id)]
        existing_attempts = [
            a for (t_id, _), a in self.attempts.items() if t_id == tenant_id and a["task_id"] == task_id
        ]
        existing_outbox = [
            r
            for r in self.outbox
            if r["tenant_id"] == tenant_id
            and r["aggregate_type"] == OUTBOX_AGGREGATE
            and r["aggregate_id"] == notification_id
        ]
        seq = max((r["sequence"] for r in existing_outbox), default=1)
        attempt_id = _uid()
        src = dict(SOURCE_A if source is None else source)
        self.attempts[(tenant_id, attempt_id)] = {
            "id": attempt_id,
            "task_id": task_id,
            "attempt_kind": attempt_kind,
            "request_hash": task["request_hash"],
            "started_at": started_at or (BASE_TIME + timedelta(seconds=len(existing_attempts) * 10)),
        }
        if not omit_dispatch:
            payload = {"attempt_id": attempt_id, "task_id": task_id, **src}
            if tamper_dispatch:
                payload.update(tamper_dispatch)
            self.outbox.append({
                "tenant_id": tenant_id,
                "aggregate_type": OUTBOX_AGGREGATE,
                "aggregate_id": notification_id,
                "sequence": seq + 1,
                "event_type": "DISPATCH",
                "schema_version": OUTBOX_SCHEMA,
                "payload": payload,
            })
        return attempt_id

    def add_receipt(
        self,
        tenant_id: str,
        notification_id: str,
        attempt_id: str,
        kind: str,
        *,
        source: dict | None = None,
        status: str = "RECEIVED",
        received_at: datetime | None = None,
        inbox_id: str | None = None,
        **extra,
    ) -> str:
        inbox_id = inbox_id or _uid()
        src = dict(SOURCE_A if source is None else source)
        self.inbox.append({
            "tenant_id": tenant_id,
            "id": inbox_id,
            "processing_status": status,
            "raw_payload": {
                "schema": RECEIPT_SCHEMA,
                "notification_id": notification_id,
                "attempt_id": attempt_id,
                "receipt_kind": kind,
                **extra,
            },
            "connector_account_id": src.get("connector_account_id"),
            "environment": src.get("environment"),
            "producer": src.get("producer"),
            "received_at": received_at or (BASE_TIME + timedelta(seconds=len(self.inbox) + 1)),
        })
        return inbox_id

    def execute(self, sql: str, params: tuple = ()):
        self.execute_count += 1
        q = " ".join(sql.split())
        if q.startswith("SELECT current_setting('app.tenant_id', true), current_setting('transaction_isolation')"):
            return _Cursor([(self.current_tenant, self.isolation)])
        if q.startswith("SELECT clock_timestamp()"):
            return _Cursor([(BASE_TIME + timedelta(seconds=60),)])
        if "SELECT id, sequence, schema_version, event_type, resource_revision, payload FROM outbox_event" in q:
            tenant_id, agg_type, agg_id = params
            rows = [
                (
                    row.get("id", _uid()),
                    row["sequence"],
                    row["schema_version"],
                    row["event_type"],
                    row.get("resource_revision", 1),
                    row["payload"],
                )
                for row in sorted(self.outbox, key=lambda r: r["sequence"])
                if row["tenant_id"] == tenant_id
                and row["aggregate_type"] == agg_type
                and _norm_uuid(row["aggregate_id"]) == _norm_uuid(agg_id)
            ]
            return _Cursor(rows)
        if "FROM outbox_event" in q and "event_type='DISPATCH'" in q:
            tenant_id, agg_type, agg_id, schema = params
            rows = [
                (row["payload"],)
                for row in sorted(self.outbox, key=lambda r: r["sequence"])
                if row["tenant_id"] == tenant_id
                and row["aggregate_type"] == agg_type
                and _norm_uuid(row["aggregate_id"]) == _norm_uuid(agg_id)
                and row["event_type"] == "DISPATCH"
                and row["schema_version"] == schema
            ]
            return _Cursor(rows)
        if "FROM outbox_event" in q:
            tenant_id, agg_type, agg_id = params
            rows = [
                (row["sequence"], row["event_type"], row["schema_version"], row["payload"])
                for row in sorted(self.outbox, key=lambda r: r["sequence"])
                if row["tenant_id"] == tenant_id
                and row["aggregate_type"] == agg_type
                and _norm_uuid(row["aggregate_id"]) == _norm_uuid(agg_id)
            ]
            return _Cursor(rows)
        if "SELECT t.work_id::text, a.started_at" in q:
            tenant_id, attempt_id, task_id, operation = params
            att = self.attempts.get((tenant_id, _norm_uuid(attempt_id) or ""))
            task = self.tasks.get((tenant_id, _norm_uuid(task_id) or ""))
            if (
                att
                and task
                and att["task_id"] == task["id"]
                and att["attempt_kind"] == "DISPATCH"
                and task["operation"] == operation
                and task["kind"] == "ACTION"
                and att["request_hash"] == task["request_hash"]
                and isinstance(task["request_snapshot"], dict)
            ):
                snap = task["request_snapshot"]
                rest = {k: v for k, v in snap.items() if k != "notification_id"}
                return _Cursor([(task["work_id"], att["started_at"], snap.get("notification_id"), rest)])
            return _Cursor([])
        if "SELECT t.request_snapshot->'notification_id'" in q:
            tenant_id, attempt_id, task_id, operation = params
            att = self.attempts.get((tenant_id, _norm_uuid(attempt_id) or ""))
            task = self.tasks.get((tenant_id, _norm_uuid(task_id) or ""))
            if (
                att
                and task
                and att["task_id"] == task["id"]
                and att["attempt_kind"] == "DISPATCH"
                and task["operation"] == operation
                and task["kind"] == "ACTION"
                and att["request_hash"] == task["request_hash"]
                and isinstance(task["request_snapshot"], dict)
            ):
                snap = task["request_snapshot"]
                rest = {k: v for k, v in snap.items() if k != "notification_id"}
                return _Cursor([(snap.get("notification_id"), rest)])
            return _Cursor([])
        if "SELECT a.id, t.request_snapshot->>'notification_id'" in q:
            tenant_id, operation = params
            rows = []
            for (t_id, _), att in self.attempts.items():
                if t_id != tenant_id or att["attempt_kind"] != "DISPATCH":
                    continue
                task = self.tasks.get((tenant_id, att["task_id"]))
                if task and task["operation"] == operation:
                    raw_note = task["request_snapshot"].get("notification_id")
                    rows.append((att["id"], None if raw_note is None else str(raw_note)))
            return _Cursor(rows)
        if "FROM inbox_event" in q and "raw_payload->>'schema'" in q:
            tenant_id, schema = params
            rows = [
                (
                    row["id"],
                    row["processing_status"],
                    row["raw_payload"],
                    row["connector_account_id"],
                    row["environment"],
                    row["producer"],
                )
                for row in sorted(self.inbox, key=lambda r: (r["received_at"], r["id"]))
                if row["tenant_id"] == tenant_id
                and isinstance(row["raw_payload"], dict)
                and row["raw_payload"].get("schema") == schema
            ]
            return _Cursor(rows)
        if "SELECT received_at, id::text FROM inbox_event" in q:
            tenant_id, ids = params
            wanted = {str(i) for i in ids}
            rows = [
                (row["received_at"], row["id"])
                for row in sorted(self.inbox, key=lambda r: (r["received_at"], r["id"]))
                if row["tenant_id"] == tenant_id and row["id"] in wanted
            ]
            return _Cursor(rows[:1] if "LIMIT 1" in q else rows)
        if "SELECT evidence->>'receipt_id' FROM business_fee_charge" in q:
            tenant_id, business_key = params
            fee = next(
                (
                    f
                    for f in self.fees
                    if f["tenant_id"] == tenant_id
                    and f.get("operation", "ENTERPRISE_USAGE_FEE") == "ENTERPRISE_USAGE_FEE"
                    and f["business_key"] == business_key
                ),
                None,
            )
            if fee is None:
                return _Cursor([])
            evidence = fee.get("evidence")
            receipt_id = evidence.get("receipt_id") if isinstance(evidence, dict) else None
            return _Cursor([(None if receipt_id is None else str(receipt_id),)])
        if "SELECT w.case_id::text,w.status,EXISTS" in q:
            tenant_id, work_id = params
            work = self.works.get((tenant_id, _norm_uuid(work_id) or ""))
            if not work:
                return _Cursor([])
            taken = any(
                e["tenant_id"] == tenant_id and e["work_id"] == work_id and e["event_type"] == "work.taken_over"
                for e in self.work_events
            )
            return _Cursor([(work["case_id"], work["status"], taken)])
        if "FROM billing_contract_version" in q:
            tenant_id, contract_id, at = params
            candidates = [
                c
                for c in self.contracts
                if c["tenant_id"] == tenant_id and c["contract_id"] == contract_id and c["effective_at"] <= at
            ]
            candidates.sort(key=lambda c: (c["effective_at"], c["version"]), reverse=True)
            if not candidates:
                return _Cursor([])
            c = candidates[0]
            return _Cursor([(c["id"], c["terms"], c["terms_hash"], c["currency"], c["currency_scale_ref"])])
        raise AssertionError(f"Unexpected SQL query in unit fake DB: {q}")


class _FakeBillingRepo:
    """In-memory mirror of billing_repository idempotency and finalization rules."""

    @staticmethod
    def _same_cost(row: dict, expected: dict) -> bool:
        keys = (
            "case_id",
            "order_id",
            "request_hash",
            "cost_kind",
            "outcome",
            "cost_status",
            "manual_remediation",
            "unit",
            "amount_minor_units",
            "currency",
            "currency_scale_ref",
            "provider_usage_ref",
        )
        return (
            all(row[k] == expected[k] for k in keys)
            and Decimal(str(row["quantity"])) == Decimal(str(expected["quantity"]))
        )

    def record_operational_cost(self, conn: _SyntheticNotificationDB, **kwargs) -> dict:
        tenant_id = _norm_uuid(kwargs["tenant_id"])
        case_id = _norm_uuid(kwargs["case_id"])
        order_id = None if kwargs["order_id"] is None else _norm_uuid(kwargs["order_id"])
        business_key = kwargs["business_key"]
        final_key = f"{business_key}:final"
        incoming = {**kwargs, "tenant_id": tenant_id, "case_id": case_id, "order_id": order_id}
        existing = next(
            (r for r in conn.costs if r["tenant_id"] == tenant_id and r["business_key"] == business_key),
            None,
        )
        if existing is not None:
            if self._same_cost(existing, incoming):
                return existing
            if existing["cost_status"] == "INCOMPLETE" and incoming["cost_status"] == "ACTUAL":
                identity = ("case_id", "order_id", "request_hash", "cost_kind", "outcome", "manual_remediation", "unit")
                if (
                    any(existing[k] != incoming[k] for k in identity)
                    or Decimal(str(existing["quantity"])) != Decimal(str(incoming["quantity"]))
                    or (
                        existing["provider_usage_ref"] is not None
                        and existing["provider_usage_ref"] != incoming["provider_usage_ref"]
                    )
                ):
                    raise IdempotencyConflict("final provider usage must retain its incomplete cost identity")
                final = next(
                    (r for r in conn.costs if r["tenant_id"] == tenant_id and r["business_key"] == final_key),
                    None,
                )
                if final is not None:
                    if final["supersedes_cost_id"] == existing["id"] and self._same_cost(final, incoming):
                        return final
                    raise IdempotencyConflict("final provider usage is already bound to different cost content")
                if datetime.fromisoformat(incoming["occurred_at"]) < datetime.fromisoformat(existing["occurred_at"]):
                    raise RepositoryError("cost correction precedes original incomplete cost")
                if incoming["provider_usage_ref"] is not None and any(
                    r["tenant_id"] == tenant_id
                    and r["provider_usage_ref"] == incoming["provider_usage_ref"]
                    and r["cost_status"] != "INCOMPLETE"
                    for r in conn.costs
                ):
                    raise IdempotencyConflict("provider usage was already recorded under another business key")
                row = {
                    **incoming,
                    "id": incoming["cost_id"],
                    "business_key": final_key,
                    "supersedes_cost_id": existing["id"],
                }
                row.pop("cost_id", None)
                conn.costs.append(row)
                return row
            raise IdempotencyConflict("cost business key was replayed with different content")
        if incoming["provider_usage_ref"] is not None and any(
            r["tenant_id"] == tenant_id and r["provider_usage_ref"] == incoming["provider_usage_ref"]
            for r in conn.costs
        ):
            raise IdempotencyConflict("provider usage was already recorded under another business key")
        row = {**incoming, "id": incoming["cost_id"], "supersedes_cost_id": None}
        row.pop("cost_id", None)
        conn.costs.append(row)
        return row

    def usage_position(self, conn: _SyntheticNotificationDB, *, tenant_id, version_id, kind, key) -> int:
        matching = [
            f
            for f in conn.fees
            if f["tenant_id"] == tenant_id and f["contract_version_id"] == version_id and f["usage_kind"] == kind
        ]
        for fee in matching:
            if fee["business_key"] == key:
                return int(fee["evidence"]["position"])
        return sum(int(f["usage_quantity"]) for f in matching) + 1

    def record_business_fee(self, conn: _SyntheticNotificationDB, **kwargs) -> dict:
        tenant_id = _norm_uuid(kwargs["tenant_id"])
        existing = next(
            (f for f in conn.fees if f["tenant_id"] == tenant_id and f["business_key"] == kwargs["business_key"]),
            None,
        )
        if existing is not None:
            keys = (
                "contract_version_id",
                "request_hash",
                "usage_kind",
                "usage_quantity",
                "unit",
                "amount_minor_units",
                "currency",
                "currency_scale_ref",
            )
            if any(existing[k] != kwargs[k] for k in keys):
                raise IdempotencyConflict("business fee key was replayed with different contract or charge content")
            return existing
        row = {**kwargs, "id": kwargs["fee_id"], "tenant_id": tenant_id, "operation": "ENTERPRISE_USAGE_FEE"}
        row.pop("fee_id", None)
        conn.fees.append(row)
        return row


@pytest.fixture(autouse=True)
def _patch_repo(monkeypatch):
    monkeypatch.setattr(billing_results, "repo", _FakeBillingRepo())


def test_unverified_message_usage_and_invalid_inputs_are_rejected():
    conn = _SyntheticNotificationDB(TENANT_A)
    case_id = _uid()
    work_id = conn.add_work(TENANT_A, case_id)
    note_id, _, (attempt_id,) = conn.add_notification(TENANT_A, work_id)
    usage_id = _uid()

    # Direct MESSAGE usage without notification/attempt/source must be rejected.
    with pytest.raises(ValueError, match="notification_id"):
        record_usage_cost(
            conn,
            work_id=work_id,
            usage_id=usage_id,
            cost_kind="MESSAGE",
            quantity=1,
            unit="message",
            observed_at=BASE_TIME + timedelta(seconds=5),
            manual_remediation=False,
        )
    # Partial notification context is rejected.
    with pytest.raises(ValueError, match="notification_id"):
        record_usage_cost(
            conn,
            work_id=work_id,
            usage_id=usage_id,
            cost_kind="MESSAGE",
            quantity=1,
            unit="message",
            observed_at=BASE_TIME + timedelta(seconds=5),
            manual_remediation=False,
            notification_id=note_id,
            attempt_id=attempt_id,
        )
    # Notification context on non-MESSAGE cost kind is rejected.
    with pytest.raises(ValueError, match="MESSAGE"):
        record_usage_cost(
            conn,
            work_id=work_id,
            usage_id=usage_id,
            cost_kind="MODEL",
            quantity=1,
            unit="token",
            observed_at=BASE_TIME + timedelta(seconds=5),
            manual_remediation=False,
            notification_id=note_id,
            attempt_id=attempt_id,
            usage_source=SOURCE_A,
        )
    # Invalid cost kind, quantity, unit, observed_at, currency shape.
    for bad in (
        {"cost_kind": "UNKNOWN"},
        {"quantity": True},
        {"quantity": -1},
        {"unit": "  "},
        {"observed_at": datetime(2026, 12, 1, 0, 0, 1)},
        {"currency": "TWD"},
        {"amount_minor_units": 5, "currency": "TWD", "currency_scale_ref": TWD_SCALE},
    ):
        args = dict(
            work_id=work_id,
            usage_id=_uid(),
            cost_kind="MODEL",
            quantity=1,
            unit="token",
            observed_at=BASE_TIME + timedelta(seconds=5),
            manual_remediation=False,
        )
        args.update(bad)
        with pytest.raises(ValueError):
            record_usage_cost(conn, **args)

    assert conn.costs == []

    # Non-MESSAGE MODEL usage still works without notification context.
    model = record_usage_cost(
        conn,
        work_id=work_id,
        usage_id=usage_id,
        cost_kind="MODEL",
        quantity=10,
        unit="token",
        observed_at=BASE_TIME + timedelta(seconds=5),
        manual_remediation=False,
        amount_minor_units=12,
        currency="TWD",
        currency_scale_ref=TWD_SCALE,
        provider_usage_ref="prov:model:1",
    )
    assert model["cost_kind"] == "MODEL"
    assert model["evidence"] == {"work_id": work_id, "usage_id": usage_id}
    assert len(conn.costs) == 1


def test_same_tenant_attempt_swap_and_attribution_mismatches_reject_without_writing():
    conn = _SyntheticNotificationDB(TENANT_A)
    case_id = _uid()
    work_1 = conn.add_work(TENANT_A, case_id)
    work_2 = conn.add_work(TENANT_A, case_id)
    work_running = conn.add_work(TENANT_A, case_id, status="RUNNING")

    note_a, task_a, (attempt_a,) = conn.add_notification(TENANT_A, work_1)
    note_b, _, (attempt_b,) = conn.add_notification(TENANT_A, work_2)
    note_pending, _, _ = conn.add_notification(TENANT_A, work_1, attempts=0)
    note_omit, _, (attempt_omit,) = conn.add_notification(TENANT_A, work_1, omit_dispatch=(1,))
    note_reconcile, _, (attempt_reconcile,) = conn.add_notification(TENANT_A, work_1, attempt_kind="RECONCILE")
    reconcile_on_a = conn.append_attempt(TENANT_A, note_a, task_a, attempt_kind="RECONCILE", omit_dispatch=True)
    note_running, _, (attempt_running,) = conn.add_notification(TENANT_A, work_running)

    # Tampered outbox: note_tampered DISPATCH references note_a's attempt_a.
    note_tampered = _uid()
    conn.outbox.extend([
        {
            "tenant_id": TENANT_A,
            "aggregate_type": OUTBOX_AGGREGATE,
            "aggregate_id": note_tampered,
            "sequence": 1,
            "event_type": "RESULT",
            "schema_version": OUTBOX_SCHEMA,
            "payload": {
                "transaction_id": "booking-2",
                "voucher_ref": "v@2",
                "required": True,
                "route": {"subject_id": "c", "channel_id": "ch", "purpose": "SERVICE", "kind": "NOTICE"},
            },
        },
        {
            "tenant_id": TENANT_A,
            "aggregate_type": OUTBOX_AGGREGATE,
            "aggregate_id": note_tampered,
            "sequence": 2,
            "event_type": "DISPATCH",
            "schema_version": OUTBOX_SCHEMA,
            "payload": {"attempt_id": attempt_a, "task_id": task_a, **SOURCE_A},
        },
    ])

    def call(note, attempt, *, source=SOURCE_A, work_id=None, observed_at=None):
        return record_notification_usage_cost(
            conn,
            notification_id=note,
            attempt_id=attempt,
            usage_id=_uid(),
            source=source,
            quantity=1,
            unit="message",
            observed_at=observed_at or (BASE_TIME + timedelta(seconds=5)),
            manual_remediation=False,
            work_id=work_id,
            amount_minor_units=4,
            currency="TWD",
            currency_scale_ref=TWD_SCALE,
            provider_usage_ref=f"prov:{_uid()}",
        )

    # Same-tenant attempt swap.
    with pytest.raises(RepositoryError, match="派送嘗試不屬於此通知"):
        call(note_a, attempt_b)
    with pytest.raises(RepositoryError, match="派送嘗試不屬於此通知"):
        call(note_b, attempt_a)
    # Tampered outbox referencing another notification's attempt.
    with pytest.raises(ValueError, match="another or unknown notification"):
        call(note_tampered, attempt_a)
    # Wrong work_id.
    with pytest.raises(RepositoryError, match="所屬工作不符"):
        call(note_a, attempt_a, work_id=work_2)
    # Pending notification without dispatch.
    with pytest.raises(RepositoryError, match="派送嘗試不屬於此通知"):
        call(note_pending, attempt_a)
    # Persisted DISPATCH attempt missing outbox DISPATCH.
    with pytest.raises(ValueError, match="lacks dispatch outbox"):
        call(note_omit, attempt_omit)
    # RECONCILE attempt is not DISPATCH (rejected in replay_notification or attempt membership check).
    with pytest.raises(ValueError, match="persisted notification attempt"):
        call(note_reconcile, attempt_reconcile)
    with pytest.raises(RepositoryError, match="派送嘗試不屬於此通知"):
        call(note_a, reconcile_on_a)
    # Non-terminal work.
    with pytest.raises(RepositoryError, match="尚無工作終態"):
        call(note_running, attempt_running)
    # Source mismatches / spoofed tenant / unknown field / non-mapping.
    for bad_source in (
        {**SOURCE_A, "connector_account_id": ACCOUNT_B},
        {**SOURCE_A, "environment": "PRODUCTION"},
        {**SOURCE_A, "producer": "other-producer"},
        {**SOURCE_A, "tenant_id": TENANT_B},
    ):
        with pytest.raises(RepositoryError):
            call(note_a, attempt_a, source=bad_source)
    for bad_shape in (
        {**SOURCE_A, "extra": "x"},
        "not-a-mapping",
    ):
        with pytest.raises(ValueError):
            call(note_a, attempt_a, source=bad_shape)
    # observed_at before attempt.started_at.
    with pytest.raises(RepositoryError, match="早於通知派送開始時間"):
        call(note_a, attempt_a, observed_at=BASE_TIME - timedelta(seconds=1))
    # Cross-tenant access.
    conn.current_tenant = TENANT_B
    with pytest.raises(ValueError, match="missing original result"):
        call(note_a, attempt_a)
    conn.current_tenant = TENANT_A

    assert conn.costs == []
    assert conn.fees == []


def test_resend_usage_costs_correction_and_delivery_fee_separation():
    conn = _SyntheticNotificationDB(TENANT_A)
    case_id = _uid()
    work_id = conn.add_work(TENANT_A, case_id)
    contract = conn.add_contract(TENANT_A, included=1, rate=3)

    note_id, task_id, (attempt_1,) = conn.add_notification(
        TENANT_A, work_id, attempts=1, include_snapshot_source=True
    )
    # Attempt 1: ACCEPTED -> cannot charge delivery fee.
    conn.add_receipt(TENANT_A, note_id, attempt_1, "ACCEPTED")
    with pytest.raises(RepositoryError, match="尚未確認送達"):
        charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id)
    # Attempt 1: FAILED -> still cannot charge delivery fee.
    conn.add_receipt(TENANT_A, note_id, attempt_1, "FAILED")
    with pytest.raises(RepositoryError, match="尚未確認送達"):
        charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id)
    # Resend attempt 2 after confirmed failure.
    attempt_2 = conn.append_attempt(TENANT_A, note_id, task_id)
    # Unlinked receipt does not satisfy delivery; once attempt 2 is DELIVERED, fee charges once.
    stray = conn.add_receipt(TENANT_A, note_id, _uid(), "DELIVERED")
    with pytest.raises(RepositoryError, match="尚未確認送達"):
        charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id)
    conn.inbox = [r for r in conn.inbox if r["id"] != stray]
    conn.add_receipt(TENANT_A, note_id, attempt_2, "ACCEPTED")
    with pytest.raises(RepositoryError, match="尚未確認送達"):
        charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id)
    conn.add_receipt(TENANT_A, note_id, attempt_2, "DELIVERED")
    fee_1 = charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id)
    assert fee_1["amount_minor_units"] == 0
    assert fee_1["evidence"]["position"] == 1
    # Duplicate DELIVERED + READ receipts replay exact same fee.
    conn.add_receipt(TENANT_A, note_id, attempt_2, "DELIVERED")
    conn.add_receipt(TENANT_A, note_id, attempt_2, "READ")
    assert charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id) == fee_1
    assert len(conn.fees) == 1

    # Pure read-only replay does not add costs or fees.
    replay = replay_notification(conn, tenant_id=TENANT_A, notification_id=note_id)
    assert replay.state.status == "DELIVERED"
    assert replay.state.read is True
    assert conn.costs == []
    assert len(conn.fees) == 1

    # Record separate usage costs for attempt 1 (ACTUAL) and attempt 2 (INCOMPLETE -> ACTUAL).
    usage_1 = _uid()
    usage_2 = _uid()
    t1 = BASE_TIME + timedelta(seconds=5)
    t2 = BASE_TIME + timedelta(seconds=15)
    cost_1 = record_notification_usage_cost(
        conn,
        notification_id=note_id,
        attempt_id=attempt_1,
        usage_id=usage_1,
        source=SOURCE_A,
        quantity=1,
        unit="message",
        observed_at=t1,
        manual_remediation=False,
        amount_minor_units=4,
        currency="TWD",
        currency_scale_ref=TWD_SCALE,
        provider_usage_ref="prov:msg:1",
    )
    assert cost_1["evidence"] == {
        "work_id": work_id,
        "usage_id": usage_1,
        "notification_id": note_id,
        "attempt_id": attempt_1,
        "task_id": task_id,
        "source": SOURCE_A,
    }
    # Replay with uppercase / compact UUID aliases hits the same row.
    replay_1 = record_notification_usage_cost(
        conn,
        notification_id=note_id.upper(),
        attempt_id=attempt_1.replace("-", ""),
        usage_id=usage_1.upper(),
        source={**SOURCE_A, "connector_account_id": ACCOUNT_A.upper()},
        quantity=1,
        unit="message",
        observed_at=t1,
        manual_remediation=False,
        amount_minor_units=4,
        currency="TWD",
        currency_scale_ref=TWD_SCALE,
        provider_usage_ref="prov:msg:1",
    )
    assert replay_1 == cost_1
    # Reusing usage_1 for attempt 2 conflicts because request_hash binds attempt_id.
    with pytest.raises(IdempotencyConflict):
        record_notification_usage_cost(
            conn,
            notification_id=note_id,
            attempt_id=attempt_2,
            usage_id=usage_1,
            source=SOURCE_A,
            quantity=1,
            unit="message",
            observed_at=t2,
            manual_remediation=False,
            amount_minor_units=6,
            currency="TWD",
            currency_scale_ref=TWD_SCALE,
            provider_usage_ref="prov:msg:2",
        )

    incomplete_2 = record_notification_usage_cost(
        conn,
        notification_id=note_id,
        attempt_id=attempt_2,
        usage_id=usage_2,
        source=SOURCE_A,
        quantity=1,
        unit="message",
        observed_at=t2,
        manual_remediation=False,
    )
    assert incomplete_2["cost_status"] == "INCOMPLETE"
    assert incomplete_2["amount_minor_units"] is None
    assert incomplete_2["evidence"]["attempt_id"] == attempt_2

    # Reconciliation before finalization keeps MESSAGE total as None and tracks known=4 + missing=1.
    before_report = reconcile([], conn.costs)[TENANT_A]
    assert before_report["missing_count"] == 1
    assert before_report["missing_ids"] == [incomplete_2["id"]]
    msg_before = before_report["groups"][("TWD", TWD_SCALE)]["MESSAGE"]
    assert msg_before["amount_minor_units"] is None
    assert msg_before["known_minor_units"] == 4

    # Finalize attempt 2 with formal provider amount -> supersedes incomplete_2.
    final_2 = record_notification_usage_cost(
        conn,
        notification_id=note_id,
        attempt_id=attempt_2,
        usage_id=usage_2,
        source=SOURCE_A,
        quantity=1,
        unit="message",
        observed_at=t2 + timedelta(seconds=30),
        manual_remediation=False,
        amount_minor_units=6,
        currency="TWD",
        currency_scale_ref=TWD_SCALE,
        provider_usage_ref="prov:msg:2:final",
    )
    assert final_2["business_key"] == f"usage:{usage_2}:final"
    assert final_2["supersedes_cost_id"] == incomplete_2["id"]
    assert final_2["evidence"]["attempt_id"] == attempt_2

    after_report = reconcile([], conn.costs)[TENANT_A]
    assert after_report["missing_count"] == 0
    msg_after = after_report["groups"][("TWD", TWD_SCALE)]["MESSAGE"]
    assert msg_after["amount_minor_units"] == 10
    assert msg_after["source_ids"] == sorted([cost_1["id"], final_2["id"]])
    assert msg_after["supersedes"] == {final_2["id"]: incomplete_2["id"]}

    # Audit usage verifies business fee separately and does not mix with operational cost.
    fee_row = {
        **fee_1,
        "version": contract["version"],
        "effective_at": contract["effective_at"].isoformat(),
        "replaced_at": None,
        "terms": contract["terms"],
        "terms_hash": contract["terms_hash"],
        "contract_scale": contract["currency_scale_ref"],
    }
    details, groups = audit_usage([fee_row])
    assert details[0]["issues"] == []
    assert details[0]["source_id"] == note_id
    assert groups[0]["usage_kind"] == "NOTIFICATION_DELIVERED"
    assert groups[0]["amount_minor_units"] == 0
    assert "NOTIFICATION_DELIVERED" not in after_report["groups"][("TWD", TWD_SCALE)]


def test_same_timestamp_duplicate_delivered_smaller_uuid_replays_original_fee():
    conn = _SyntheticNotificationDB(TENANT_A)
    case_id = _uid()
    work_id = conn.add_work(TENANT_A, case_id)
    contract = conn.add_contract(TENANT_A, included=1, rate=3)
    conn.add_contract(TENANT_A, contract_id="other-plan", included=0, rate=9)

    note_id, task_id, (attempt_1,) = conn.add_notification(
        TENANT_A, work_id, attempts=1, include_snapshot_source=True
    )
    conn.add_receipt(TENANT_A, note_id, attempt_1, "FAILED")
    attempt_2 = conn.append_attempt(TENANT_A, note_id, task_id)

    record_notification_usage_cost(
        conn,
        notification_id=note_id,
        attempt_id=attempt_1,
        usage_id=_uid(),
        source=SOURCE_A,
        quantity=1,
        unit="message",
        observed_at=BASE_TIME + timedelta(seconds=5),
        manual_remediation=False,
        amount_minor_units=4,
        currency="TWD",
        currency_scale_ref=TWD_SCALE,
        provider_usage_ref="prov:rev:1",
    )
    record_notification_usage_cost(
        conn,
        notification_id=note_id,
        attempt_id=attempt_2,
        usage_id=_uid(),
        source=SOURCE_A,
        quantity=1,
        unit="message",
        observed_at=BASE_TIME + timedelta(seconds=15),
        manual_remediation=False,
        amount_minor_units=5,
        currency="TWD",
        currency_scale_ref=TWD_SCALE,
        provider_usage_ref="prov:rev:2",
    )
    before_costs = list(conn.costs)

    same_ts = BASE_TIME + timedelta(seconds=20)
    first_id = "00000000-0000-4000-8000-000000000002"
    dup_id = "00000000-0000-4000-8000-000000000001"
    conn.add_receipt(TENANT_A, note_id, attempt_2, "DELIVERED", received_at=same_ts, inbox_id=first_id)
    fee_1 = charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id)
    assert fee_1["evidence"]["receipt_id"] == first_id
    assert len(conn.fees) == 1

    # Duplicate DELIVERED with identical received_at and a lexicographically smaller UUID, plus READ.
    conn.add_receipt(TENANT_A, note_id, attempt_2, "DELIVERED", received_at=same_ts, inbox_id=dup_id)
    conn.add_receipt(TENANT_A, note_id, attempt_2, "READ", received_at=same_ts)
    assert charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id) == fee_1
    assert charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id.upper()) == fee_1
    assert len(conn.fees) == 1
    assert conn.costs == before_costs

    fee_row = {
        **fee_1,
        "version": contract["version"],
        "effective_at": contract["effective_at"].isoformat(),
        "replaced_at": None,
        "terms": contract["terms"],
        "terms_hash": contract["terms_hash"],
        "contract_scale": contract["currency_scale_ref"],
    }
    details, _ = audit_usage([fee_row])
    assert details[0]["issues"] == []
    assert details[0]["source_id"] == note_id

    # Contract conflict check remains enforced.
    with pytest.raises(IdempotencyConflict):
        charge_result(conn, contract_id="other-plan", kind="NOTIFICATION_DELIVERED", source_id=note_id)

    # Formal replay integrity check remains enforced.
    stray = conn.add_receipt(TENANT_A, note_id, _uid(), "DELIVERED", received_at=same_ts)
    with pytest.raises(RepositoryError, match="尚未確認送達或回執待查核"):
        charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id)
    conn.inbox = [r for r in conn.inbox if r["id"] != stray]
    assert charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id) == fee_1

    # Tampered prior receipt_id not in verified inbox rows is not trusted.
    original_receipt = conn.fees[0]["evidence"]["receipt_id"]
    conn.fees[0]["evidence"]["receipt_id"] = "00000000-0000-4000-8000-000000000099"
    try:
        with pytest.raises(IdempotencyConflict):
            charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id)
    finally:
        conn.fees[0]["evidence"]["receipt_id"] = original_receipt
    assert charge_result(conn, contract_id=CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_id) == fee_1
