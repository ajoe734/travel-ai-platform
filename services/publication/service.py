"""ENG-08 publication command boundaries.

``prepare_publications`` is called in the short command transaction; callers
must commit it before invoking a connector.  ``record_connector_result`` is a
separate short transaction afterwards.  This deliberately makes it impossible
for a website result to be inferred for an OTA publication.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:  # keep pure result-mapping tests dependency-light
    import psycopg

from connectors.types import Failed, OperationResult, Pending, Succeeded, Unknown
from connectors.types import SideEffect, SideEffectDisposition
from connectors.errors import CapabilityUnavailableError
from db.repository import publication_repository as publications
from services.authorization import canonical_json
from services.authorization.temporal import is_at_or_before, parse_timestamp


class PublicationError(ValueError):
    pass


_IN_FLIGHT_RECONCILIATION_REASONS = ("DISPATCH_RECOVERY_REQUIRED", "RECONCILIATION_IN_FLIGHT")
_RELIABLE_BUSINESS_KEY_LOOKUPS = frozenset({
    ("business_key", "one external submission per business_key"),
    ("business_key", "one external resource per business_key"),
    ("publication.update.lookup", "business_key"),
})
_LOCAL_RECONCILE_UNAVAILABLE_PREFIXES = (
    "publication:reconcile-unavailable:",
    "publication:lookup-unavailable:",
)


@dataclass(frozen=True)
class DispatchIntent:
    publication_id: str
    channel: str
    connector_account_id: str
    environment: str
    business_key: str
    service_version: int
    expected_revision: int
    purpose: str = "DISPATCH"
    tenant_id: str | None = None


def _resolved_row_tenant(row: dict[str, Any], tenant_id: str) -> str:
    """Validate that the requested tenant matches the persisted publication row."""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise PublicationError("PUBLICATION_TENANT_MISMATCH")
    row_tenant = row.get("tenant_id")
    if row_tenant is not None and row_tenant != tenant_id:
        raise PublicationError("PUBLICATION_TENANT_MISMATCH")
    return row_tenant or tenant_id


def _capability_reason(descriptor):
    return (f"CAPABILITY_UNAVAILABLE:{descriptor.support.value}:{descriptor.authorization_state.value}:"
            f"{descriptor.merchant_consent.value}:{descriptor.operational_availability.value}")


def _parse_instant(value: Any) -> datetime:
    """Normalize a timezone-aware datetime or ISO-8601 string to UTC."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("timestamp is missing a UTC offset")
        return value.astimezone(timezone.utc)
    if isinstance(value, str) and value.strip():
        return parse_timestamp(value)
    raise ValueError("invalid timestamp")


def _transaction_timestamp(conn: Any) -> datetime | None:
    """Read PostgreSQL's transaction_timestamp() when backed by a real DB connection."""
    execute = getattr(conn, "execute", None)
    if not callable(execute):
        return None
    try:
        row = execute("SELECT transaction_timestamp()").fetchone()
    except Exception:
        return None
    if not row or not isinstance(row[0], datetime):
        return None
    try:
        return _parse_instant(row[0])
    except ValueError:
        return None


def _has_reliable_business_key_lookup(connector: Any) -> tuple[bool, str | None]:
    """Verify read-only capability and deterministic business_key lookup contract."""
    try:
        connector.ensure_capability("publication.read", SideEffect.READ)
    except CapabilityUnavailableError as exc:
        return False, _capability_reason(exc.descriptor)
    describe = getattr(connector, "describe_capability", None)
    if not callable(describe):
        return False, "RECONCILIATION_LOOKUP_UNSUPPORTED"
    update_descriptor = describe("publication.update")
    lookup = getattr(update_descriptor, "lookup", None) if update_descriptor is not None else None
    if lookup is None:
        return False, "RECONCILIATION_LOOKUP_UNSUPPORTED"
    raw_method = getattr(lookup, "method", None)
    raw_uniqueness = getattr(lookup, "uniqueness", None)
    method = raw_method.strip() if isinstance(raw_method, str) else ""
    uniqueness = raw_uniqueness.strip() if isinstance(raw_uniqueness, str) else ""
    if (method, uniqueness) in _RELIABLE_BUSINESS_KEY_LOOKUPS:
        return True, None
    return False, "RECONCILIATION_LOOKUP_UNSUPPORTED"


def _release_in_flight_kwargs(current: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Release an in-flight reconciliation marker via CAS while preserving status and context."""
    kwargs: dict[str, Any] = {}
    if current["status"] == "UNKNOWN" and current.get("reconciliation_token") is None:
        kwargs["reconciliation_token"] = ""
    return current["status"], kwargs


def _is_verified_live_result(current: dict[str, Any], result: Succeeded, expected="LIVE_VERIFIED") -> bool:
    """Verify explicit LIVE_VERIFIED sales state and non-contradictory tenant/channel/version."""
    if not isinstance(result.data, dict):
        return False
    sales_state = result.data.get("observed_sales_state")
    if not isinstance(sales_state, str) or sales_state.strip() != expected:
        return False
    observed_tenant = result.data.get("tenant_id")
    if observed_tenant is not None:
        if not isinstance(observed_tenant, str) or not observed_tenant.strip():
            return False
        if current.get("tenant_id") is not None and observed_tenant != current["tenant_id"]:
            return False
    observed_channel = result.data.get("channel")
    if observed_channel is not None:
        if not isinstance(observed_channel, str) or not observed_channel.strip():
            return False
        if current.get("channel") is not None and observed_channel != current["channel"]:
            return False
    observed_version = result.data.get("observed_version")
    if observed_version is not None:
        if isinstance(observed_version, bool) or str(observed_version) != str(current["desired_version"]):
            return False
    return True


def _get_connector_method(connector: Any, name: str) -> Any | None:
    """Resolve an explicit method without letting Mock(wraps=...) synthesize missing ones."""
    wrapped = getattr(connector, "_mock_wraps", None)
    if wrapped is not None and not hasattr(wrapped, name):
        return None
    method = getattr(connector, name, None)
    return method if callable(method) else None


def _structured_diff(base: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    """Small, stable audit diff; the immutable full content remains authoritative."""
    base = base or {}
    keys = sorted(set(base) | set(current))
    changes = [{"field": key, "before": base.get(key), "after": current.get(key)}
               for key in keys if base.get(key) != current.get(key)]
    return {"format": "service-version-diff-v1", "changes": changes}


def _scope_matches(item: dict[str, Any], *, tenant_id: str, service_id: str, version: int,
                   now: str, channel: str | None = None, account: str | None = None) -> bool:
    # A manifest item can narrow an otherwise-effective approval further.  It
    # must not remain usable after its own expiry.
    if item.get("expires_at") is not None and is_at_or_before(str(item["expires_at"]), now):
        return False
    ref = item.get("resource_ref") or {}
    if (item.get("operation") != "publication.update" or ref.get("tenant_id") != tenant_id
            or str(ref.get("id")) != str(service_id) or str(item.get("resource_revision")) != str(version)):
        return False
    return ((channel is None or item.get("channel") == channel)
            and (account is None or item.get("account") == account))


def _assert_approval_integrity(conn: Any, *, tenant_id: str, approval_id: str, now: str,
                               service_id: str, version: int, content: dict[str, Any],
                               base_version: int | None = None, channel: str | None = None,
                               account: str | None = None) -> None:
    """Bind every publication command to the immutable approved content/scope."""
    # Resolve the persistence boundary at call time.  Besides avoiding a DB
    # import for pure result mapping, this ensures a test/adapter can replace
    # the repository module without a stale package attribute bypassing it.
    import importlib
    approval_repository = importlib.import_module("db.repository.approval_repository")
    approval = approval_repository.get_approval_record(conn, tenant_id=tenant_id, approval_id=approval_id)
    if approval is None or not approval_repository.approval_is_effective(
        conn, tenant_id=tenant_id, approval_id=approval_id, now=now
    ):
        raise PublicationError("APPROVAL_NOT_EFFECTIVE")
    if approval["canonicalization_version"] != canonical_json.CANONICALIZATION_VERSION:
        raise PublicationError("APPROVAL_CANONICALIZATION_MISMATCH")
    if canonical_json.payload_hash(approval["approved_payload"]) != approval["payload_hash"]:
        raise PublicationError("APPROVAL_PAYLOAD_HASH_MISMATCH")
    payload = approval["approved_payload"]
    try:
        content_matches = canonical_json.payload_hash(payload.get("content")) == canonical_json.payload_hash(content)
    except (TypeError, ValueError):
        content_matches = False
    if (str(payload.get("service_id")) != str(service_id) or str(payload.get("version")) != str(version)
            or not content_matches
            # Python considers ``True == 1``.  Base revisions are part of the
            # approved command payload, so retain canonical JSON's type-aware
            # comparison instead of accepting that coercion.
            or ("base_version" in payload and canonical_json.payload_hash(payload["base_version"])
                != canonical_json.payload_hash(base_version))):
        raise PublicationError("APPROVAL_CONTENT_MISMATCH")
    if not any(_scope_matches(item, tenant_id=tenant_id, service_id=service_id, version=version,
                              now=now, channel=channel, account=account) for item in approval["scope_manifest"]):
        raise PublicationError("APPROVAL_SCOPE_MISMATCH")


@dataclass
class PublicationService:
    context: Any = None
    schedule_task_id: str | None = None

    def _require_schedule(self, conn, tenant_id, row):
        if not row.get("conditional") and "channel_changes" not in (row.get("content") or {}):
            return
        if (not self.schedule_task_id or not self.context or self.context.conn is not conn
                or self.context.tenant != tenant_id):
            raise PublicationError("CONDITIONAL_DISPATCH_REQUIRED")
        from .schedule import load
        task, bound, *_ = load(self.context, self.schedule_task_id)
        if bound["id"] != row["id"] or task["operation"] != "publication.update":
            raise PublicationError("SCHEDULE_CONFLICT")

    def channel_handoff(self, conn, *, tenant_id: str, publication_id: str) -> dict[str, Any]:
        """Rebuild one channel view without dispatching or changing its durable status."""
        from .channel_handoff import READ_ONLY, describe

        ctx = self.context
        if ctx is None or ctx.tenant != tenant_id or ctx.conn is not conn:
            raise PublicationError("PUBLICATION_SCOPE_MISMATCH")
        ctx.require("MANAGER", "OPERATOR")
        row = publications.get_publication_service_version(conn, tenant_id=tenant_id,
                                                            publication_id=publication_id)
        if not row or row["tenant_id"] != tenant_id or row["id"] != publication_id:
            raise PublicationError("PUBLICATION_NOT_FOUND")
        access = publications.get_channel_access(conn, tenant_id=tenant_id, channel=row["channel"],
            connector_account_id=row["connector_account_id"], environment=row["environment"])
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
        if row["status"] == "BLOCKED" and row["failure_reason"] == READ_ONLY:
            try:
                _assert_approval_integrity(conn, tenant_id=tenant_id, approval_id=row["approval_id"],
                    now=now.isoformat(), service_id=row["service_id"], version=row["desired_version"],
                    content=row["content"], base_version=row["base_version"], channel=row["channel"],
                    account=row["connector_account_id"])
            except PublicationError as exc:
                row = dict(row, failure_reason=str(exc))
            if publications.has_newer_live_publication(conn, tenant_id=tenant_id, publication_id=publication_id):
                row = dict(row, failure_reason="NEWER_VERSION_LIVE")
        return describe(ctx, row, access, now)

    def approved_sources(self, conn, *, tenant_id, approval_id, service_id, proposal):
        """Only reuse the original approved references. Never refresh a stale draft."""
        from db.repository import approval_repository

        ctx = self.context
        if ctx is None or ctx.tenant != tenant_id or ctx.conn is not conn or proposal["tenant_id"] != tenant_id:
            raise PublicationError("DRAFT_SCOPE_MISMATCH")
        ctx.require("MANAGER", "OPERATOR")
        approval = approval_repository.get_approval_record(conn, tenant_id=tenant_id, approval_id=approval_id)
        if not approval:
            raise PublicationError("APPROVAL_NOT_EFFECTIVE")
        content = approval["approved_payload"].get("content")
        if not isinstance(content, dict):
            raise PublicationError("DRAFT_SCOPE_MISMATCH")
        binding = content.get("publication_sources")
        if (not isinstance(binding, dict) or binding.get("tenant_id") != tenant_id
                or binding.get("service_id") != service_id or binding.get("work_id") != proposal["work_id"]
                or binding.get("scope_revision") != str(ctx.scope.revision)):
            raise PublicationError("DRAFT_SCOPE_MISMATCH")
        return binding

    def _check_draft(self, conn, tenant_id, row, channel, *, preparing=False):
        if not isinstance(row["content"], dict) or not row["content"].get("publication_sources"):
            raise PublicationError("DRAFT_BINDING_REQUIRED")
        from .draft_guard import check_draft, DraftRejected
        try:
            check_draft(self.context, conn, tenant_id=tenant_id, row=row, channel=channel, preparing=preparing)
        except DraftRejected as exc:
            raise PublicationError(str(exc)) from exc

    def create_approved_version(self, conn: Any, *, tenant_id: str, service_id: str,
                                version: int, content: dict[str, Any], approval_id: str, now: str,
                                version_id: str | None = None, base_version: int | None = None,
                                base_content: dict[str, Any] | None = None) -> str:
        """Persist an immutable approved service version before any publish."""
        if not approval_id:
            raise PublicationError("APPROVAL_REQUIRED")
        _assert_approval_integrity(conn, tenant_id=tenant_id, approval_id=approval_id, now=now,
                                   service_id=service_id, version=version, content=content,
                                   base_version=base_version)
        version_id = version_id or str(uuid.uuid4())
        publications.create_service_version(
            conn, tenant_id=tenant_id, version_id=version_id, service_id=service_id, version=version,
            base_version=base_version, content=content, change_diff=_structured_diff(base_content, content),
            content_hash=canonical_json.payload_hash(content), approval_id=approval_id, approved_at=now,
        )
        return version_id

    def prepare_publications(self, conn: Any, *, tenant_id: str, service_version_id: str,
                             service_version: int, targets: list[dict[str, str]], now: str,
                             connectors: dict[tuple[str, str, str], Any] | None = None) -> tuple[list[DispatchIntent], list[dict[str, Any]]]:
        """Create one independent durable row per channel.

        Missing/disabled access becomes BLOCKED with a merchant-actionable
        reason, never an attempted connector call.  The caller commits before
        consuming returned intents outside the DB transaction.
        """
        intents: list[DispatchIntent] = []
        blocked: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for target in targets:
            channel, account, environment = target["channel"], target["connector_account_id"], target["environment"]
            key = (channel, account, environment)
            if key in seen:
                raise PublicationError("duplicate channel/account/environment target")
            seen.add(key)
            publication_id = str(uuid.uuid4())
            business_key = f"publication:{service_version_id}:{channel}:{account}:{environment}"
            publication = publications.create_publication(
                conn, tenant_id=tenant_id, publication_id=publication_id, service_version_id=service_version_id,
                channel=channel, connector_account_id=account, environment=environment,
                business_key=business_key, desired_version=service_version,
            )
            access = publications.get_channel_access(conn, tenant_id=tenant_id, channel=channel,
                                                     connector_account_id=account, environment=environment)
            connector = (connectors or {}).get(key)
            descriptor = connector.describe_capability("publication.update") if connector else None
            if access is None or not access["publication_enabled"] or (descriptor is not None and not descriptor.is_callable()):
                reason = (access or {}).get("reason") or "CHANNEL_PUBLICATION_ACCESS_UNAVAILABLE"
                if access and access["publication_enabled"] and descriptor is not None and not descriptor.is_callable():
                    reason = _capability_reason(descriptor)
                row = publications.observe_publication(conn, tenant_id=tenant_id, publication_id=publication_id,
                    expected_revision=publication["revision"], status="BLOCKED", failure_reason=reason)
                if row and self.context is not None and descriptor is not None and not descriptor.is_callable():
                    row = dict(row, handoff=self.channel_handoff(conn, tenant_id=tenant_id,
                                                                publication_id=publication_id))
                blocked.append(row or publication)
                continue
            version_row = publications.get_service_version(conn, tenant_id=tenant_id, service_version_id=service_version_id)
            if version_row is None or int(version_row["version"]) != int(service_version):
                raise PublicationError("SERVICE_VERSION_NOT_FOUND")
            try:
                _assert_approval_integrity(conn, tenant_id=tenant_id, approval_id=version_row["approval_id"],
                                           now=now, service_id=version_row["service_id"],
                                           version=service_version, content=version_row["content"],
                                           base_version=version_row["base_version"], channel=channel, account=account)
                self._check_draft(conn, tenant_id, version_row, channel, preparing=True)
            except PublicationError as exc:
                row = publications.observe_publication(conn, tenant_id=tenant_id, publication_id=publication_id,
                    expected_revision=publication["revision"], status="BLOCKED", failure_reason=str(exc))
                blocked.append(row or publication)
                continue
            intents.append(DispatchIntent(
                publication_id,
                channel,
                account,
                environment,
                business_key,
                service_version,
                publication["revision"],
                tenant_id=_resolved_row_tenant(publication, tenant_id),
            ))
        return intents, blocked

    def _check_dispatch(self, conn, tenant_id, current, now):
        _assert_approval_integrity(conn, tenant_id=tenant_id, approval_id=current["approval_id"], now=now,
                                   service_id=current["service_id"], version=current["desired_version"], content=current["content"],
                                   base_version=current["base_version"], channel=current["channel"],
                                   account=current["connector_account_id"])
        access = publications.get_channel_access(conn, tenant_id=tenant_id, channel=current["channel"],
                                                 connector_account_id=current["connector_account_id"], environment=current["environment"])
        if access is None or not access["publication_enabled"]:
            raise PublicationError((access or {}).get("reason") or "CHANNEL_PUBLICATION_ACCESS_UNAVAILABLE")
        self._check_draft(conn, tenant_id, current, current["channel"])

    def claim_dispatch(self, conn: Any, *, tenant_id: str, intent: DispatchIntent, connector: Any,
                       now: str) -> DispatchIntent | None:
        """TX1: recheck access/approval and durably claim before any connector I/O."""
        if intent.tenant_id is not None and intent.tenant_id != tenant_id:
            raise PublicationError("PUBLICATION_TENANT_MISMATCH")
        current = publications.get_publication_service_version(conn, tenant_id=tenant_id, publication_id=intent.publication_id)
        if current is None or current["revision"] != intent.expected_revision or current["status"] != "NOT_STARTED":
            raise PublicationError("PUBLICATION_VERSION_CONFLICT")
        _resolved_row_tenant(current, tenant_id)
        self._require_schedule(conn, tenant_id, current)
        if intent.purpose != "DISPATCH":
            raise PublicationError("RECONCILIATION_INTENT_CANNOT_DISPATCH")
        try:
            self._check_dispatch(conn, tenant_id, current, now)
            connector.ensure_capability("publication.update", SideEffect.WRITE)
        except (PublicationError, CapabilityUnavailableError) as exc:
            row = publications.observe_publication(conn, tenant_id=tenant_id, publication_id=intent.publication_id,
                expected_revision=intent.expected_revision, status="BLOCKED",
                failure_reason=_capability_reason(exc.descriptor) if isinstance(exc, CapabilityUnavailableError) else str(exc))
            if row is None:
                raise PublicationError("PUBLICATION_VERSION_CONFLICT")
            return None
        claimed = publications.claim_publication_dispatch(conn, tenant_id=tenant_id, publication_id=intent.publication_id,
                                                           expected_revision=intent.expected_revision)
        if claimed is None:
            raise PublicationError("PUBLICATION_VERSION_CONFLICT")
        claimed_tenant = _resolved_row_tenant(claimed, tenant_id)
        return DispatchIntent(
            claimed["id"],
            claimed["channel"],
            claimed["connector_account_id"],
            claimed["environment"],
            claimed["business_key"],
            claimed["desired_version"],
            claimed["revision"],
            tenant_id=claimed_tenant,
        )

    def dispatch_publication(self, *, tenant_id: str, intent: DispatchIntent, connector: Any, now: str,
                             simulate_response_lost: bool = False, session=None, scope=None) -> OperationResult:
        """Recheck the committed claim in a short command. Close it before connector I/O."""
        try:
            if intent.purpose != "DISPATCH":
                raise PublicationError("RECONCILIATION_INTENT_CANNOT_DISPATCH")
            if (not isinstance(tenant_id, str) or not tenant_id.strip()
                    or not isinstance(intent.tenant_id, str) or not intent.tenant_id.strip()
                    or intent.tenant_id != tenant_id):
                raise PublicationError("PUBLICATION_TENANT_MISMATCH")
            if session is None or scope is None:
                raise PublicationError("DRAFT_CONTEXT_REQUIRED")
            with session.command(scope) as ctx:
                if ctx.tenant != tenant_id:
                    raise PublicationError("DRAFT_SCOPE_MISMATCH")
                conn = ctx.conn
                current = publications.get_publication_service_version(
                    conn, tenant_id=tenant_id, publication_id=intent.publication_id)
                if (not current or current["status"] != "DISPATCHING"
                        or intent != DispatchIntent(current["id"], current["channel"], current["connector_account_id"],
                                                    current["environment"], current["business_key"],
                                                    current["desired_version"], current["revision"],
                                                    tenant_id=_resolved_row_tenant(current, tenant_id))):
                    raise PublicationError("PUBLICATION_VERSION_CONFLICT")
                if "channel_changes" in current["content"]:
                    raise PublicationError("CONDITIONAL_DISPATCH_REQUIRED")
                checked_at = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
                PublicationService(ctx)._check_dispatch(conn, tenant_id, current, checked_at)
            connector.ensure_capability("publication.update", SideEffect.WRITE)
        except (PermissionError, PublicationError) as exc:
            return Failed(code="PUBLICATION_GUARD_REJECTED", message=str(exc), retryable=False,
                          side_effect_disposition=SideEffectDisposition.NOT_APPLIED,
                          evidence_refs=(), observed_at=now)
        except CapabilityUnavailableError as exc:
            return Failed(code="CAPABILITY_UNAVAILABLE", message=_capability_reason(exc.descriptor), retryable=False,
                side_effect_disposition=SideEffectDisposition.NOT_APPLIED,
                evidence_refs=(), observed_at=now)
        return connector.submit_publication(tenant_id, intent.business_key, intent.channel, str(intent.service_version), now,
                                            simulate_response_lost=simulate_response_lost)

    def claim_reconciliation(
        self,
        conn: Any,
        *,
        tenant_id: str,
        publication_id: str,
        expected_revision: int,
        dispatch_stale_before: str | None = None,
        now: str | None = None,
    ) -> DispatchIntent:
        """TX1: reserve a PENDING/UNKNOWN row or transition an expired DISPATCHING row to UNKNOWN."""
        cutoff: datetime | None = None
        if dispatch_stale_before is not None:
            try:
                cutoff = _parse_instant(dispatch_stale_before)
                if now is not None and cutoff >= _parse_instant(now):
                    raise PublicationError("DISPATCH_STALE_BEFORE_INVALID")
            except ValueError as exc:
                raise PublicationError("DISPATCH_STALE_BEFORE_INVALID") from exc

        current = publications.get_publication(conn, tenant_id=tenant_id, publication_id=publication_id)
        if current is None:
            raise PublicationError("PUBLICATION_NOT_FOUND")
        _resolved_row_tenant(current, tenant_id)
        self._require_schedule(conn, tenant_id, current)
        if current["revision"] != expected_revision:
            raise PublicationError("PUBLICATION_VERSION_CONFLICT")
        status = current["status"]
        is_in_flight = current.get("failure_reason") in _IN_FLIGHT_RECONCILIATION_REASONS
        if status == "PENDING":
            if not (current.get("reconciliation_token") or "").strip() or not (current.get("external_reference") or "").strip():
                raise PublicationError("RECONCILIATION_CONTEXT_REQUIRED")
            if is_in_flight and cutoff is None:
                raise PublicationError("RECONCILIATION_IN_FLIGHT")
            if cutoff is not None:
                try:
                    updated_at = _parse_instant(current.get("updated_at"))
                except ValueError as exc:
                    raise PublicationError("RECONCILIATION_IN_FLIGHT") from exc
                if updated_at > cutoff:
                    raise PublicationError("RECONCILIATION_IN_FLIGHT")
        elif status == "UNKNOWN":
            if is_in_flight and cutoff is None:
                raise PublicationError("RECONCILIATION_IN_FLIGHT")
            if cutoff is not None:
                try:
                    updated_at = _parse_instant(current.get("updated_at"))
                except ValueError as exc:
                    raise PublicationError("RECONCILIATION_IN_FLIGHT") from exc
                if updated_at > cutoff:
                    raise PublicationError("RECONCILIATION_IN_FLIGHT")
        elif status == "DISPATCHING":
            if cutoff is None:
                raise PublicationError("DISPATCH_IN_FLIGHT")
            try:
                updated_at = _parse_instant(current.get("updated_at"))
            except ValueError as exc:
                raise PublicationError("DISPATCH_IN_FLIGHT") from exc
            if updated_at > cutoff:
                raise PublicationError("DISPATCH_IN_FLIGHT")
        else:
            raise PublicationError("PUBLICATION_RECONCILIATION_NOT_ALLOWED")

        claim_kwargs: dict[str, Any] = {
            "tenant_id": tenant_id,
            "publication_id": publication_id,
            "expected_revision": expected_revision,
        }
        if cutoff is not None:
            claim_kwargs["dispatch_stale_before"] = cutoff.isoformat()
        claimed = publications.claim_publication_reconciliation(conn, **claim_kwargs)
        if claimed is None:
            if cutoff is not None:
                tx_now = _transaction_timestamp(conn)
                if tx_now is not None and cutoff >= tx_now:
                    raise PublicationError("DISPATCH_STALE_BEFORE_INVALID")
            raise PublicationError("PUBLICATION_VERSION_CONFLICT")
        claimed_tenant = _resolved_row_tenant(claimed, tenant_id)
        return DispatchIntent(
            claimed["id"],
            claimed["channel"],
            claimed["connector_account_id"],
            claimed["environment"],
            claimed["business_key"],
            claimed["desired_version"],
            claimed["revision"],
            purpose="RECONCILIATION",
            tenant_id=claimed_tenant,
        )

    def reconcile_publication(
        self,
        *,
        tenant_id: str,
        intent: DispatchIntent,
        reconciliation_token: str | None = None,
        connector: Any,
        now: str,
    ) -> OperationResult:
        """Transaction-free connector readback; caller records in TX2."""
        if (not isinstance(tenant_id, str) or not tenant_id.strip()
                or not isinstance(intent.tenant_id, str) or not intent.tenant_id.strip()
                or intent.tenant_id != tenant_id):
            raise PublicationError("PUBLICATION_TENANT_MISMATCH")
        has_provider_token = (
            isinstance(reconciliation_token, str)
            and bool(reconciliation_token.strip())
            and reconciliation_token != intent.business_key
        )
        if has_provider_token:
            try:
                connector.ensure_capability("publication.read", SideEffect.READ)
                return connector.reconcile(tenant_id, intent.business_key, reconciliation_token, now)
            except CapabilityUnavailableError as exc:
                return Failed(
                    code="CAPABILITY_UNAVAILABLE",
                    message=_capability_reason(exc.descriptor),
                    retryable=False,
                    side_effect_disposition=SideEffectDisposition.NOT_APPLIED,
                    evidence_refs=(),
                    observed_at=now,
                )

        lookup_token = (
            intent.business_key
            if isinstance(intent.business_key, str) and intent.business_key.strip()
            else f"publication:{intent.publication_id}"
        )

        supported, reason = _has_reliable_business_key_lookup(connector)
        if not supported:
            return Unknown(
                reconciliation_token=lookup_token,
                reason_code=reason or "RECONCILIATION_LOOKUP_UNSUPPORTED",
                dispatch_evidence_ref=f"publication:lookup-unavailable:{intent.business_key}",
                observed_at=now,
            )

        lookup_pub = _get_connector_method(connector, "lookup_publication")
        if lookup_pub is not None:
            try:
                return lookup_pub(tenant_id, intent.business_key, now)
            except CapabilityUnavailableError as exc:
                return Unknown(
                    reconciliation_token=lookup_token,
                    reason_code=_capability_reason(exc.descriptor),
                    dispatch_evidence_ref=f"publication:lookup-unavailable:{intent.business_key}",
                    observed_at=now,
                )

        generic_lookup = _get_connector_method(connector, "lookup")
        if generic_lookup is not None:
            try:
                return generic_lookup(tenant_id, "publication.update", intent.business_key)
            except KeyError:
                return Unknown(
                    reconciliation_token=lookup_token,
                    reason_code="NOT_FOUND_RETRY",
                    dispatch_evidence_ref=f"publication:lookup-miss:{intent.business_key}",
                    observed_at=now,
                )
            except CapabilityUnavailableError as exc:
                return Unknown(
                    reconciliation_token=lookup_token,
                    reason_code=_capability_reason(exc.descriptor),
                    dispatch_evidence_ref=f"publication:lookup-unavailable:{intent.business_key}",
                    observed_at=now,
                )

        return Unknown(
            reconciliation_token=lookup_token,
            reason_code="RECONCILIATION_LOOKUP_UNAVAILABLE",
            dispatch_evidence_ref=f"publication:lookup-unavailable:{intent.business_key}",
            observed_at=now,
        )

    def record_connector_result(self, conn: Any, *, tenant_id: str, publication_id: str,
                                expected_revision: int, result: OperationResult, now: str) -> dict[str, Any]:
        """Save a provider response/readback for exactly one publication row.

        A `Succeeded` response only turns LIVE when its source revision equals
        this row's desired version.  Stale events are retained as evidence
        without overwriting or terminally failing the newer desired version.
        """
        current = publications.get_publication(conn, tenant_id=tenant_id, publication_id=publication_id)
        if current is None:
            raise PublicationError("publication not found for tenant")
        _resolved_row_tenant(current, tenant_id)
        self._require_schedule(conn, tenant_id, current)
        if current["revision"] != expected_revision:
            raise PublicationError("PUBLICATION_VERSION_CONFLICT")
        if current["status"] in ("LIVE", "BLOCKED", "FAILED"):
            return current
        is_in_flight_reconciliation = (
            current["status"] in ("PENDING", "UNKNOWN")
            and current.get("failure_reason") in _IN_FLIGHT_RECONCILIATION_REASONS
        )
        if isinstance(result, Pending):
            if current.get("external_reference") is not None and result.external_reference != current["external_reference"]:
                raise PublicationError("EXTERNAL_REFERENCE_MISMATCH")
            has_pending_evidence = (
                isinstance(result.external_reference, str) and bool(result.external_reference.strip())
                and isinstance(result.reconciliation_token, str) and bool(result.reconciliation_token.strip())
                and isinstance(result.observed_at, str) and bool(result.observed_at.strip())
                and isinstance(result.evidence_refs, tuple) and bool(result.evidence_refs)
                and all(isinstance(ref, str) and ref.strip() for ref in result.evidence_refs)
            )
            if not has_pending_evidence:
                token_to_save = "" if current.get("reconciliation_token") is None else None
                status, kwargs = "UNKNOWN", {
                    "submitted_version": current["desired_version"],
                    "reconciliation_token": token_to_save,
                    "failure_reason": "INCOMPLETE_PENDING_CONTEXT",
                }
            else:
                status, kwargs = "PENDING", {
                    "submitted_version": current["desired_version"],
                    "external_reference": result.external_reference,
                    "reconciliation_token": result.reconciliation_token,
                }
        elif isinstance(result, Unknown):
            if (current.get("external_reference") is not None and result.external_reference is not None
                    and result.external_reference != current["external_reference"]):
                raise PublicationError("EXTERNAL_REFERENCE_MISMATCH")
            if (current["status"] == "PENDING"
                    and isinstance(result.dispatch_evidence_ref, str)
                    and result.dispatch_evidence_ref.startswith(_LOCAL_RECONCILE_UNAVAILABLE_PREFIXES)):
                if is_in_flight_reconciliation:
                    status, kwargs = _release_in_flight_kwargs(current)
                else:
                    return current
            else:
                business_key = current.get("business_key")
                has_provider_token = (
                    isinstance(result.reconciliation_token, str)
                    and bool(result.reconciliation_token.strip())
                    and result.reconciliation_token != business_key
                )
                token_to_save = (
                    result.reconciliation_token
                    if has_provider_token
                    else ("" if current.get("reconciliation_token") is None else None)
                )
                reason_code = result.reason_code.strip() if isinstance(result.reason_code, str) else ""
                if not reason_code or reason_code in _IN_FLIGHT_RECONCILIATION_REASONS:
                    reason_code = "UNKNOWN_RECONCILIATION_RESULT"
                status, kwargs = "UNKNOWN", {
                    "submitted_version": current["desired_version"],
                    "reconciliation_token": token_to_save,
                    "external_reference": result.external_reference,
                    "failure_reason": reason_code,
                }
        elif isinstance(result, Failed):
            if result.code in ("CAPABILITY_UNAVAILABLE", "PUBLICATION_GUARD_REJECTED"):
                if current["status"] in ("PENDING", "UNKNOWN"):
                    if is_in_flight_reconciliation:
                        status, kwargs = _release_in_flight_kwargs(current)
                    else:
                        return current
                else:
                    status, kwargs = "BLOCKED", {"failure_reason": result.message}
            else:
                has_evidence = (isinstance(result.side_effect_disposition, SideEffectDisposition)
                                and isinstance(result.evidence_refs, tuple)
                                and bool(result.evidence_refs)
                                and all(isinstance(ref, str) and ref.strip() for ref in result.evidence_refs))
                if has_evidence:
                    status, kwargs = "FAILED", {"failure_reason": result.message}
                    if current.get("conditional"):
                        kwargs["submitted_version"] = current["desired_version"]
                else:
                    token_to_save = "" if current.get("reconciliation_token") is None else None
                    fail_reason = result.code.strip() if isinstance(result.code, str) and result.code.strip() else "UNVERIFIED_FAILURE"
                    if fail_reason in _IN_FLIGHT_RECONCILIATION_REASONS:
                        fail_reason = "UNVERIFIED_FAILURE"
                    status, kwargs = "UNKNOWN", {
                        "submitted_version": current["desired_version"],
                        "reconciliation_token": token_to_save,
                        "failure_reason": fail_reason,
                    }
        elif isinstance(result, Succeeded):
            if current.get("external_reference") is not None and result.external_reference != current["external_reference"]:
                raise PublicationError("EXTERNAL_REFERENCE_MISMATCH")
            has_evidence = (isinstance(result.external_reference, str) and bool(result.external_reference.strip())
                            and isinstance(result.observed_at, str) and bool(result.observed_at.strip())
                            and isinstance(result.evidence_refs, tuple)
                            and bool(result.evidence_refs)
                            and all(isinstance(ref, str) and ref.strip() for ref in result.evidence_refs))
            expected = "LIVE_VERIFIED"
            if current.get("conditional"):
                from .plan import matches, target
                version = publications.get_publication_service_version(conn, tenant_id=tenant_id,
                                                                        publication_id=publication_id)
                if not version or not matches(result, target(version), tenant_id):
                    has_evidence = False
                else:
                    expected = result.data["observed_sales_state"]
            if not has_evidence or not _is_verified_live_result(current, result, expected):
                if current["status"] == "DISPATCHING":
                    token_to_save = "" if current.get("reconciliation_token") is None else None
                    status, kwargs = "UNKNOWN", {
                        "submitted_version": current["desired_version"],
                        "reconciliation_token": token_to_save,
                        "failure_reason": "UNVERIFIED_LIVE_STATE",
                    }
                elif is_in_flight_reconciliation:
                    status, kwargs = _release_in_flight_kwargs(current)
                else:
                    return current
            elif str(result.source_revision) != str(current["desired_version"]):
                # Older readback is evidence about an obsolete desired revision, not a failure of this one.
                if is_in_flight_reconciliation:
                    status, kwargs = _release_in_flight_kwargs(current)
                else:
                    return current
            elif publications.has_newer_live_publication(conn, tenant_id=tenant_id, publication_id=publication_id):
                if is_in_flight_reconciliation:
                    status, kwargs = _release_in_flight_kwargs(current)
                else:
                    return current
            else:
                status, kwargs = "LIVE", {
                    "submitted_version": current["desired_version"],
                    "observed_version": current["desired_version"],
                    "external_reference": result.external_reference,
                    "observed_at": result.observed_at,
                    "evidence_refs": result.evidence_refs,
                }
        else:
            raise TypeError(f"unsupported connector result: {type(result)!r}")
        row = publications.observe_publication(conn, tenant_id=tenant_id, publication_id=publication_id,
            expected_revision=expected_revision, status=status, **kwargs)
        if row is None:
            raise PublicationError("PUBLICATION_VERSION_CONFLICT")
        return row

    def list_publication_evidence(
        self,
        conn: Any,
        *,
        tenant_id: str,
        publication_id: str,
    ) -> list[dict[str, Any]]:
        """Return persisted LIVE verification evidence records for one tenant-owned publication."""
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise PublicationError("PUBLICATION_TENANT_MISMATCH")
        return publications.list_publication_evidence(
            conn,
            tenant_id=tenant_id,
            publication_id=publication_id,
        )

    def retry_failed_publication(self, conn: Any, *, tenant_id: str, publication_id: str,
                                 expected_revision: int, connector: Any, now: str) -> DispatchIntent | None:
        """Reopen only FAILED then run the same approval/access/claim gate as first dispatch."""
        reopened = publications.retry_failed_publication(conn, tenant_id=tenant_id, publication_id=publication_id,
                                                          expected_revision=expected_revision)
        if reopened is None:
            raise PublicationError("PUBLICATION_RETRY_NOT_ALLOWED")
        intent = DispatchIntent(
            reopened["id"],
            reopened["channel"],
            reopened["connector_account_id"],
            reopened["environment"],
            reopened["business_key"],
            reopened["desired_version"],
            reopened["revision"],
            tenant_id=_resolved_row_tenant(reopened, tenant_id),
        )
        return self.claim_dispatch(conn, tenant_id=tenant_id, intent=intent, connector=connector, now=now)
