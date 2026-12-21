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


class IdempotencyStore:
    def __init__(self) -> None:
        self._records: dict[tuple[str, str, str, str, str, str | None], DispatchRecord] = {}
        self._lock = RLock()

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
    ) -> DispatchRecord:
        """Overwrites only the stored OperationResult (e.g. PENDING/UNKNOWN
        resolving to a terminal SUCCEEDED/FAILED after reconciliation).
        A lookup may replace the correlation reference with the provider's
        authoritative external reference; created_count remains untouched
        because reconciliation never creates an external resource."""
        with self._lock:
            record = self.get(tenant_id, account_id, environment, capability_key, business_key, store_id)
            if record is None:
                raise KeyError(business_key)
            record.result = result
            reference = getattr(result, "external_reference", None)
            if isinstance(reference, str) and reference.strip():
                record.external_reference = reference
            return record
