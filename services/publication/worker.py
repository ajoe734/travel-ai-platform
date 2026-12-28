"""短交易領取、交易外條件寫入或查回、以原 fence 保存結果。"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from connectors.errors import CapabilityUnavailableError
from connectors.types import Failed, SideEffect, SideEffectDisposition, Succeeded, Unknown
from db.repository import execution_repository as tasks, publication_repository as repo, work_repository as works
from services.authorization.canonical_json import payload_hash
from services.execution import engine, policy
from services.execution.worker import _validate_connector_binding
from .channel_handoff import READ_ONLY
from .plan import matches, next_action, observed, requested, result_state
from .schedule import current_work, detail, event, load, require_work, summary
from .service import DispatchIntent, PublicationError, PublicationService, _parse_instant, _capability_reason, _scope_matches

LEASE = timedelta(minutes=5)


@dataclass(frozen=True)
class Claim:
    task_id: str
    attempt: str
    fence: int
    action: str
    intent: DispatchIntent | None
    token: str | None


def _authorization_task(ctx, work, task, row, now):
    """執行快照含事後分配的 publication_id，批准雜湊則以原渠道項目為準。"""
    tenant = ctx.tenant
    ref = work["authority_context"]["execution_authorization_id"]
    auth_id = engine._extract_scoped_ref_id(ref, tenant_id=tenant)
    basis = ctx.conn.execute("""SELECT a.approval_refs, p.scope_manifest, a.manifest_hash
        FROM execution_authorization a JOIN approval_record p ON p.tenant_id=a.tenant_id
        WHERE a.tenant_id=%s AND a.work_id=%s AND a.id=%s AND p.id=%s""",
        (tenant, work["id"], auth_id, row["approval_id"])).fetchone()
    if not basis:
        raise PublicationError("EXECUTION_AUTHORIZATION_INVALID")
    refs, manifest, digest = basis
    if not refs:
        return task  # grant 仍用原執行快照
    if not any(engine._extract_scoped_ref_id(r, tenant_id=tenant) == row["approval_id"] for r in refs):
        raise PublicationError("EXECUTION_AUTHORIZATION_INVALID")
    # 只接受完整批准清單或本渠道單項。其他子集無法由雜湊證明包含本項。
    if not isinstance(manifest, list) or not all(
            isinstance(item, dict) and isinstance(item.get("item_id"), str) for item in manifest):
        raise PublicationError("EXECUTION_AUTHORIZATION_INVALID")
    full_digest = payload_hash(sorted(manifest, key=lambda item: item["item_id"]))
    for item in manifest:
        if digest not in (full_digest, payload_hash([item])):
            continue
        if _scope_matches(item, tenant_id=tenant, service_id=row["service_id"], version=row["desired_version"],
                          now=now.isoformat(), channel=row["channel"], account=row["connector_account_id"]):
            return dict(task, request_snapshot=item, request_hash=payload_hash(item))
    raise PublicationError("EXECUTION_AUTHORIZATION_INVALID")


def _gate(ctx, task, row, now, connector, action, authorize):
    plan = task["request_snapshot"]
    work = current_work(ctx, task["work_id"])
    reasons, _ = _validate_connector_binding(connector, tenant_id=ctx.tenant, task=task,
        reconcile_ctx={"bound_contract_version": plan["contract_version"]})
    if reasons or str(getattr(getattr(connector, "account", None), "tenant_id", None)) != ctx.tenant:
        raise PublicationError("CONNECTOR_BINDING_MISMATCH")
    writing = action == "DISPATCH"
    operation = "publication.update" if writing else "publication.read"
    connector.ensure_capability(operation, SideEffect.WRITE if writing else SideEffect.READ)
    if not engine._default_capability_check(ctx.conn, tenant_id=ctx.tenant, work=work,
            task=dict(task, operation=operation), as_of=now.isoformat()):
        raise PublicationError("CAPABILITY_EVIDENCE_REQUIRED")
    if writing and not callable(getattr(connector, "submit_conditional", None)):
        raise PublicationError("CONDITIONAL_WRITE_REQUIRED")
    if action == "CHECK" and not callable(getattr(connector, "read_channel", None)):
        raise PublicationError("CHANNEL_READ_REQUIRED")
    if authorize(ctx, work, task, operation, now) is not True:
        raise PublicationError("POLICY_DENIED")
    if action == "RECONCILE":
        return work
    if writing and (work.get("authority_context") or {}).get("execution_authorization_id"):
        authorized, hash_ok = engine._default_schedule_auth_check(ctx.conn, tenant_id=ctx.tenant,
            work=work, task=_authorization_task(ctx, work, task, row, now), as_of=now.isoformat())
        if not authorized or not hash_ok:
            raise PublicationError("EXECUTION_AUTHORIZATION_INVALID")
    if (now >= _parse_instant(plan["expires_at"]) or now < _parse_instant(plan["due_at"])
            or work["status"] in ("CANCELLED", "FAILED") or writing and work["status"] == "COMPLETED"):
        raise PublicationError("SCHEDULE_INACTIVE")
    PublicationService(ctx)._check_dispatch(ctx.conn, ctx.tenant, row, now.isoformat())
    if repo.has_newer_live_publication(ctx.conn, tenant_id=ctx.tenant, publication_id=row["id"]):
        raise PublicationError("NEWER_VERSION_LIVE")
    owner = ctx.conn.execute("SELECT owner_revision FROM case_record WHERE tenant_id=%s AND id=%s FOR SHARE",
                             (ctx.tenant, work["case_id"])).fetchone()
    if not owner or owner[0] != task["owner_revision"]:
        raise PublicationError("OWNER_REVISION_STALE")
    return work


def _claim(ctx, task_id, connector, authorize):
    task, row, control, state, due, now = load(ctx, task_id)
    plan = task["request_snapshot"]
    action = next_action(row, plan["mode"], control, now, due, _parse_instant(plan["expires_at"]),
                         task["status"] == "READY")
    if action == "WAIT" or (task["lease_until"] and task["lease_until"] > now):
        return None
    if action == "HANDOFF":
        action = "CHECK" if row["failure_reason"] == READ_ONLY else "DISPATCH"
    conn, tenant = ctx.conn, ctx.tenant
    svc = PublicationService(ctx, task_id)
    key = dict(tenant_id=tenant, task_id=task_id)
    lease = dict(key, holder=str(uuid4()), now=now.isoformat(), lease_until=(now+LEASE).isoformat())
    intent = None
    try:
        work = _gate(ctx, task, row, now, connector, action, authorize)
    except (PublicationError, CapabilityUnavailableError) as exc:
        reason = _capability_reason(exc.descriptor) if isinstance(exc, CapabilityUnavailableError) else str(exc)
        if reason == "SCHEDULE_CONFLICT":
            # 原 Work 無法確認時不可把衝突誤記為渠道拒絕或延後下一次查核。
            raise
        if action == "DISPATCH" and row["status"] == "NOT_STARTED":
            repo.observe_publication(conn, tenant_id=tenant, publication_id=row["id"],
                expected_revision=row["revision"], status="BLOCKED", failure_reason=reason)
        event(ctx, task, "publication.result", now, reason=reason, action=action)
        repo.advance_schedule(conn, tenant, task_id, state, now+timedelta(seconds=plan["interval_seconds"]))
        return None
    if action == "DISPATCH":
        # ENG-08 批准的是完整 ServiceVersion。重讀同一交易驗過的批准與請求綁定。
        def approved(current, parent):
            require_work(ctx, task["work_id"], parent)
            if current["work_id"] != task["work_id"]:
                raise PublicationError("SCHEDULE_CONFLICT")
            return current["revision"] == task["revision"], current["request_hash"] == payload_hash(plan)
        decision = engine.validate_dispatch_preconditions(conn, tenant_id=tenant, task=task, work=work,
            now=now.isoformat(), auth_checker=approved)
        # 統一執行層找不到 Work 時會在呼叫 approved 前返回。
        if decision.get("outcome") == "WORK_NOT_FOUND":
            raise PublicationError("SCHEDULE_CONFLICT")
        if decision["action"] != "DISPATCH":
            return None
        if row["status"] == "BLOCKED":
            reopened = repo.reopen_restricted(conn, tenant, row)
            if not reopened:
                return None
            row["revision"] = reopened[0]
        if row["status"] == "FAILED":
            intent = svc.retry_failed_publication(conn, tenant_id=tenant, publication_id=row["id"],
                expected_revision=row["revision"], connector=connector, now=now.isoformat())
        else:
            initial = DispatchIntent(row["id"], row["channel"], row["connector_account_id"],
                row["environment"], row["business_key"], row["desired_version"], row["revision"], tenant_id=tenant)
            intent = svc.claim_dispatch(conn, tenant_id=tenant, intent=initial, connector=connector, now=now.isoformat())
        if not intent:
            return None
        leased = tasks.claim_unsent_task_for_dispatch(conn, **lease, expected_owner_revision=task["owner_revision"])
        if not leased:
            raise PublicationError("SCHEDULE_CONFLICT")
        repo.advance_schedule(conn, tenant, task_id, "SENT", now+LEASE)
    else:
        if action == "RECONCILE":
            if task["status"] not in policy.SENT_OPEN:
                raise PublicationError("SCHEDULE_CONFLICT")
            stale = row["status"] == "DISPATCHING" or row["failure_reason"] in repo.IN_FLIGHT_RECONCILIATION_REASONS
            if stale and row["updated_at"] > now-LEASE:
                return None
            intent = svc.claim_reconciliation(conn, tenant_id=tenant, publication_id=row["id"],
                expected_revision=row["revision"], now=now.isoformat(),
                dispatch_stale_before=(now-LEASE).isoformat() if stale else None)
        leased = tasks.acquire_lease(conn, **lease, allowed_statuses=(task["status"],))
        if not leased:
            raise PublicationError("SCHEDULE_CONFLICT")
    attempt = str(uuid4())
    tasks.record_attempt(conn, **key, attempt_id=attempt, attempt_no=tasks.next_attempt_no(conn, **key),
        attempt_kind="VERIFY" if action == "CHECK" else action, fence_token=leased["lease_fence_token"],
        request_hash=task["request_hash"], started_at=now.isoformat())
    return Claim(task_id, attempt, leased["lease_fence_token"], action, intent, row["reconciliation_token"])


def _owned(ctx, claim):
    task, row, control, state, due, now = load(ctx, claim.task_id)
    if (task["lease_fence_token"] != claim.fence or not task["lease_holder"]
            or claim.intent and claim.intent.expected_revision != row["revision"]):
        raise PublicationError("STALE_ATTEMPT")
    return task, row, control, state, now


def _perform(session, scope, claim, connector, authorize):
    with session.command(scope) as ctx:
        # _owned reloads through schedule.load.  A Work can disappear or no
        # longer match after TX1 claimed the lease, so this reload belongs in
        # the same guard boundary as the later capability/policy checks.
        # Otherwise the exception escapes before tick reaches _save and the
        # claimed lease remains held until expiry.
        now = datetime.now(timezone.utc)
        try:
            task, row, control, state, now = _owned(ctx, claim)
        except PublicationError as exc:
            # A Work may disappear after TX1.  Return this one conflict to
            # tick so it can durably release the already-claimed fence.  Do
            # not turn any other ownership failure into a normal guard result.
            if str(exc) != "SCHEDULE_CONFLICT":
                raise
            return Failed("PUBLICATION_GUARD_REJECTED", str(exc), False,
                          SideEffectDisposition.NOT_APPLIED, (), now.isoformat())
        tenant, plan = ctx.tenant, task["request_snapshot"]
        # A fence is an ownership boundary, not a policy rejection.  In
        # particular, an expired dispatch lease must not write BLOCKED or
        # advance a schedule before the next owner reconciles it.
        if task["lease_until"] <= now:
            raise PublicationError("STALE_ATTEMPT")
        try:
            if claim.action != "RECONCILE" and control != "ACTIVE":
                raise PublicationError("SCHEDULE_INACTIVE")
            _gate(ctx, task, row, now, connector, claim.action, authorize)
        except (PublicationError, CapabilityUnavailableError) as exc:
            return Failed("PUBLICATION_GUARD_REJECTED", str(exc), False,
                          SideEffectDisposition.NOT_APPLIED, (), now.isoformat())
    try:
        if claim.action == "DISPATCH":
            return connector.submit_conditional(tenant, task["business_key"], plan["channel"],
                plan["external_ref"], plan["if_match"], requested(plan), str(plan["resource_revision"]), now.isoformat())
        if claim.action == "CHECK":
            return connector.read_channel(tenant, plan["channel"], plan["external_ref"], now.isoformat())
        return PublicationService().reconcile_publication(tenant_id=tenant, intent=claim.intent,
            connector=connector, reconciliation_token=claim.token, now=now.isoformat())
    except (TimeoutError, ConnectionError):
        return Unknown(claim.token or task["business_key"], "TRANSPORT_UNKNOWN", claim.attempt, now.isoformat())


def _save(ctx, claim, result):
    try:
        task, row, control, state, now = _owned(ctx, claim)
    except PublicationError as exc:
        if str(exc) != "SCHEDULE_CONFLICT":
            raise
        # TX2 must not turn an unverified Work into a channel observation,
        # event or schedule transition.  The stable task/fence is sufficient
        # to release only this claimant.  If the connector replied before
        # this reload found the conflict, the persisted DISPATCHING/SENT
        # state remains: after the Work is restored it is reconciled with the
        # original business key rather than replaying the write.
        tasks.release_lease(ctx.conn, tenant_id=ctx.tenant, task_id=claim.task_id,
                            fence_token=claim.fence)
        return "SCHEDULE_CONFLICT"
    plan, tenant, conn = task["request_snapshot"], ctx.tenant, ctx.conn
    key = dict(tenant_id=tenant, task_id=task["id"], fence_token=claim.fence)
    if (isinstance(result, Failed) and result.code == "PUBLICATION_GUARD_REJECTED"
            and result.message == "SCHEDULE_CONFLICT"):
        # 領取後才發現原 Work 不存在或不相符時，只解除本次 lease。不得將其
        # 寫成渠道結果、觀測或排程推進，否則會掩蓋資料歸屬衝突。
        tasks.release_lease(conn, **key)
        return "SCHEDULE_CONFLICT"
    if (claim.action == "CHECK" and isinstance(result, Failed)
            and result.code == "PUBLICATION_GUARD_REJECTED"):
        # 閘門在渠道 I/O 前拒絕，不建立渠道觀測或異常通知。
        event(ctx, task, "publication.result", now, action=claim.action, attempt=claim.attempt,
              reason=result.message, guard_rejected=True, status=row["status"])
        tasks.release_lease(conn, **key)
        repo.advance_schedule(conn, tenant, task["id"], state, now+timedelta(seconds=plan["interval_seconds"]))
        return None
    original = result
    data = observed(result, plan, tenant)
    stale = data is not None and not row["created_at"] <= _parse_instant(result.observed_at) <= now
    if stale:
        data = None
    valid = data is not None and matches(result, plan, tenant)
    check = None
    if claim.action == "CHECK":
        check = "MATCH" if valid else "DIFFERENT" if data is not None else "UNVERIFIED"
        due = now + timedelta(seconds=plan["interval_seconds"])
        status = task["status"]
        if valid and state != "CANCELLED" and (row["status"] == "BLOCKED" or plan["mode"] == "CHECK"):
            status, state = "DONE", "DONE"
    else:
        if stale:
            # 讓原服務釋放查核中的標誌，保留既有 PENDING／UNKNOWN 與原查核鍵。
            result = replace(result, data={})
        row = PublicationService(ctx, claim.task_id).record_connector_result(conn, tenant_id=tenant, publication_id=row["id"],
            expected_revision=claim.intent.expected_revision, result=result, now=now.isoformat())
        (status, state), due = result_state(result, row, now, plan["interval_seconds"])
        valid = valid and row["status"] == "LIVE"
        if control == "STOPPED" and status == "READY":
            status, state = "CANCELLED", "CANCELLED"
    refs = getattr(result, "evidence_refs", ())
    if isinstance(result, Succeeded) and data is None:
        refs = ()
    if isinstance(result, Unknown):
        refs = (result.dispatch_evidence_ref,)
    tasks.append_observation(conn, tenant_id=tenant, attempt_id=claim.attempt, sequence=1,
        observed_at=now.isoformat(), evidence_ref=refs[0] if refs else None,
        outcome="UNKNOWN" if isinstance(result, Succeeded) and not valid else result.status,
        transport_result="TIMEOUT" if getattr(result, "reason_code", None) == "TRANSPORT_UNKNOWN" else "RESPONSE_RECEIVED",
        external_ref=getattr(result, "external_reference", None) if valid else None)
    if valid and task["status"] not in ("DONE", "CANCELLED"):
        works.create_completion_evidence(conn, tenant_id=tenant, work_id=task["work_id"], task_id=task["id"],
            evidence_id=str(uuid4()), evidence_type="CHANNEL_PUBLICATION_READBACK",
            source_account=plan["account"], environment=plan["environment"], external_ref=result.external_reference,
            observed_at=result.observed_at, verified_at=now.isoformat(), verifier_version="publication-live-v1",
            source_revision=str(result.source_revision), payload_ref=task["business_key"],
            payload_hash=payload_hash(dict(publication_id=row["id"], channel=row["channel"],
                external_reference=result.external_reference, observed_sales_state=result.data["observed_sales_state"],
                source_revision=str(result.source_revision))))
    event(ctx, task, "publication.result", now, action=claim.action, attempt=claim.attempt,
          check=check, status=row["status"], observed=data, source_revision=getattr(original, "source_revision", None),
          evidence=list(refs), submitted_version=row["submitted_version"], reason=row["failure_reason"])
    tasks.update_task_status(conn, **key, expected_revision=task["revision"], new_status=status,
        next_run_at=due.isoformat() if status not in policy.TERMINAL else None)
    tasks.release_lease(conn, **key)
    repo.advance_schedule(conn, tenant, task["id"], state, due)
    engine.aggregate_work(conn, tenant_id=tenant, work_id=task["work_id"], now=now.isoformat())
    return None


def tick(session, scope, task_id, connector, *, authorize):
    with session.command(scope) as ctx:
        claim = _claim(ctx, task_id, connector, authorize)
        if not claim:
            return detail(ctx, task_id)
    result = _perform(session, scope, claim, connector, authorize)
    with session.command(scope) as ctx:
        conflict = _save(ctx, claim, result)
    # The release transaction must commit before surfacing the conflict.  Do
    # not call detail in that transaction: detail reloads the original Work
    # and would roll the release back when that Work is gone.
    if conflict == "SCHEDULE_CONFLICT":
        raise PublicationError(conflict)
    with session.command(scope) as ctx:
        return detail(ctx, task_id)


def run_due(session, scope, work_id, resolve, *, authorize):
    with session.command(scope) as ctx:
        ctx.require("MANAGER", "OPERATOR")
        ids = repo.due_channels(ctx.conn, ctx.tenant, work_id)
    for task_id in ids:
        with session.command(scope) as ctx:
            task, row, *_ = load(ctx, task_id)
            if task["work_id"] != work_id:
                raise PublicationError("SCHEDULE_CONFLICT")
            binding = (ctx.tenant, row["channel"], row["connector_account_id"], row["environment"])
        tick(session, scope, task_id, resolve(*binding), authorize=authorize)
    with session.command(scope) as ctx:
        return summary(ctx, work_id)
