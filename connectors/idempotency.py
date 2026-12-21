"""In-memory dispatch ledger shared by the mock connectors.

Source: docs/sd/connector-result-and-reconciliation.md §5/§6. A write is
looked up by (tenant_id, connector_account_id, environment, capability_key,
business_key) before any external create; a retry carrying the SAME
request_hash returns the already-created external resource instead of
creating a new one (backlog ENG-04 acceptance: 同 key 不重複建立外部資源).
A different request_hash under the same business_key is a new business
request and is rejected, never silently merged (SD §6.1).

This ledger is this SDK's in-process stand-in for the persisted
task/business_key row ENG-02 owns; it is not a database and is not durable
across process restarts.
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from threading import RLock

from .errors import BusinessKeyConflictError
from .types import Failed, OperationResult, SideEffectDisposition, Unknown


def request_hash(payload: dict) -> str:
    """64 lowercase-hex chars, matching specs/domain's request_hash pattern
    (execution-task.schema.json, execution-attempt.schema.json)."""
    # DB drivers return UUID values for uuid columns.  Callers use this hash
    # for durable snapshots and inbox payloads, so accepting those values here
    # is part of the repository/connector boundary rather than leaving each
    # worker to remember an ad-hoc conversion.
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class DispatchRecord:
    request_hash: str
    external_reference: str
    result: OperationResult
    created_count: int = 1
    call_count: int = 1


@dataclass(frozen=True)
class IdempotencySnapshot:
    """Pickle-safe ledger state for a process handoff or recovery rehearsal.

    A snapshot deliberately contains records only.  ``RLock`` is a local
    concurrency primitive, not ledger state: transferring it to a spawned
    process both fails to serialize and would incorrectly imply that a lock
    can coordinate two independent processes.  Durable deployments must use
    their ENG-02 store; this value is the explicit process-boundary handoff
    for this in-memory SDK fixture.
    """

    records: tuple[tuple[tuple[str, str, str, str, str, str | None], DispatchRecord], ...]


class IdempotencyStore:
    def __init__(self) -> None:
        self._records: dict[tuple[str, str, str, str, str, str | None], DispatchRecord] = {}
        self._lock = RLock()

    def snapshot(self) -> IdempotencySnapshot:
        """Capture an independent, consistent record image under the lock.

        Callers may pass the returned image to a spawned process.  The image
        never exposes this store's lock or mutable record instances.
        """
        with self._lock:
            return IdempotencySnapshot(tuple(
                (key, deepcopy(record)) for key, record in self._records.items()
            ))

    def restore(self, snapshot: IdempotencySnapshot) -> None:
        """Replace records from a snapshot while retaining this process's lock."""
        if not isinstance(snapshot, IdempotencySnapshot):
            raise TypeError("snapshot must be an IdempotencySnapshot")
        restored: dict[tuple[str, str, str, str, str, str | None], DispatchRecord] = {}
        for key, record in snapshot.records:
            if (not isinstance(key, tuple) or len(key) != 6
                    or not all(isinstance(value, str) for value in key[:5])
                    or (key[5] is not None and not isinstance(key[5], str))):
                raise ValueError("snapshot contains an invalid idempotency key")
            if not isinstance(record, DispatchRecord):
                raise TypeError("snapshot contains an invalid dispatch record")
            restored[key] = deepcopy(record)
        with self._lock:
            self._records = restored

    @classmethod
    def from_snapshot(cls, snapshot: IdempotencySnapshot) -> "IdempotencyStore":
        """Restore records into a new store with a new process-local lock."""
        store = cls()
        store.restore(snapshot)
        return store

    def __reduce__(self):
        """Serialize records, never the process-local ``RLock``.

        Recovery rehearsal passes mock ``._store`` instances through a
        ``spawn`` process boundary.  A snapshot remains useful for explicit
        handoffs, but the store itself must also reconstruct a fresh lock
        when Python's process machinery pickles that mock state.
        """
        return (self.from_snapshot, (self.snapshot(),))

    @staticmethod
    def _key(
        tenant_id: str, account_id: str, environment: str, capability_key: str, business_key: str,
        store_id: str | None = None,
    ) -> tuple[str, str, str, str, str, str | None]:
        return (tenant_id, account_id, environment, capability_key, business_key, store_id)

    def get(
        self, tenant_id: str, account_id: str, environment: str, capability_key: str, business_key: str,
        store_id: str | None = None,
    ) -> DispatchRecord | None:
        with self._lock:
            return self._records.get(self._key(tenant_id, account_id, environment, capability_key, business_key, store_id))

    def begin_dispatch(
        self,
        tenant_id: str,
        account_id: str,
        environment: str,
        capability_key: str,
        business_key: str,
        req_hash: str,
        intent: Unknown,
        store_id: str | None = None,
    ) -> tuple[DispatchRecord, bool]:
        """Persist an UNKNOWN intent before I/O and atomically decide retry.

        ``should_dispatch`` is true only for a new key, or a definite
        ``FAILED/NOT_APPLIED`` result which the provider explicitly made
        retryable.  Every other result, notably UNKNOWN and REVERSED, is
        returned to the caller without another outbound call.
        """
        key = self._key(tenant_id, account_id, environment, capability_key, business_key, store_id)
        with self._lock:
            record = self._records.get(key)
            if record is None:
                record = DispatchRecord(req_hash, intent.external_reference or f"correlation:{business_key}", intent)
                self._records[key] = record
                return record, True
            if record.request_hash != req_hash:
                raise BusinessKeyConflictError(business_key)
            prior = record.result
            if (isinstance(prior, Failed) and prior.retryable
                    and prior.side_effect_disposition is SideEffectDisposition.NOT_APPLIED):
                record.result = intent
                record.call_count += 1
                return record, True
            record.call_count += 1
            return record, False

    def record_dispatch(
        self,
        tenant_id: str,
        account_id: str,
        environment: str,
        capability_key: str,
        business_key: str,
        req_hash: str,
        external_reference: str,
        result: OperationResult,
        store_id: str | None = None,
    ) -> DispatchRecord:
        """Called exactly once per business_key, the first time it is seen,
        before the external side effect (SD §6: 'dispatch intent 在發送前記錄
        穩定 reference'). A later retry must go through reuse(), never this
        method again, so created_count never exceeds 1 for one business_key.
        """
        key = self._key(tenant_id, account_id, environment, capability_key, business_key, store_id)
        with self._lock:
            if key in self._records:
                raise BusinessKeyConflictError(business_key)
            record = DispatchRecord(request_hash=req_hash, external_reference=external_reference, result=result)
            self._records[key] = record
            return record

    def reuse(
        self,
        tenant_id: str,
        account_id: str,
        environment: str,
        capability_key: str,
        business_key: str,
        req_hash: str,
        store_id: str | None = None,
    ) -> DispatchRecord:
        """Looks up an existing dispatch for a retry. Raises
        BusinessKeyConflictError if the retry's payload hash differs from
        the original (SD §6.1)."""
        with self._lock:
            record = self.get(tenant_id, account_id, environment, capability_key, business_key, store_id)
            if record is None:
                raise KeyError(business_key)
            if record.request_hash != req_hash:
                raise BusinessKeyConflictError(business_key)
            record.call_count += 1
            return record

    def update_result(
        self,
        tenant_id: str,
        account_id: str,
        environment: str,
        capability_key: str,
        business_key: str,
        result: OperationResult,
        store_id: str | None = None,
        *,
        update_external_reference: bool = False,
    ) -> DispatchRecord:
        """Overwrites the stored OperationResult (e.g. PENDING/UNKNOWN
        resolving to a terminal SUCCEEDED/FAILED after reconciliation).
        ``external_reference`` and ``created_count`` remain untouched by
        default so callers keyed on the dispatch reference (such as the
        voice gateway receipt cache) keep their original binding; callers
        whose pre-dispatch record held a placeholder correlation reference
        may opt in with ``update_external_reference=True``."""
        with self._lock:
            record = self.get(tenant_id, account_id, environment, capability_key, business_key, store_id)
            if record is None:
                raise KeyError(business_key)
            record.result = result
            if update_external_reference:
                reference = getattr(result, "external_reference", None)
                if isinstance(reference, str) and reference.strip():
                    record.external_reference = reference
            return record
