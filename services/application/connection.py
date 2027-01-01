"""商家查看連線能力。不呼叫外部系統，發布停寫使用原派送閘。"""
from datetime import datetime

from connectors.idempotency import request_hash
from connectors.types import CapabilityDescriptor, ConnectorMode, SideEffect, SupportLevel
from db.repository import ops_repository as ops, publication_repository as publications
from services.authorization.canonical_json import payload_hash
from services.execution.policy import SENT_OPEN
from services.execution.worker import _extract_connector_identity
from services.onboarding.progress import CapabilityObservation
from services.onboarding.readiness import OPERATIONS
from services.ops.recovery import OperationPolicy, operation_status
from services.workbench.errors import VersionConflictError
from services.workbench.repository import parse_managed_publication_item_id
from .http import InvalidApplicationRequest, _HttpError, require_store_session


_WRITE, _READ = "publication.update", "publication.read"
_PUBLICATION = {_WRITE: ("DISPATCH", SideEffect.WRITE), _READ: ("RECONCILE", SideEffect.READ)}
_KNOWN = {op for group in OPERATIONS.values() for op in group} | _PUBLICATION.keys()


def _verified(connector, proof, health, observation):
    if not health or not health["verified"] or not proof:
        return False
    identity = _extract_connector_identity(connector)
    try:
        checked = datetime.fromisoformat(proof.checked_at.replace("Z", "+00:00"))
        return (
            proof.account_id == identity["account_id"] and proof.environment.upper() == identity["environment"]
            and proof.api_product_version == identity["api_product_version"] == health["api"]
            and health["contract"] == identity["contract_version"]
            and checked == health["checked_at"] and proof.checked_at == connector.account.checked_at
            and health["production_enabled"] == proof.production_enabled
            and (proof.production_enabled if identity["environment"] == "PRODUCTION"
                 else bool((proof.sandbox_evidence or "").strip()))
            and health["support"] == observation.support.value
            and health["authorization"] == observation.authorization_state.value
            and health["consent"] == observation.merchant_consent.value
            and health["availability"] == observation.operational_availability.value)
    except (AttributeError, TypeError, ValueError):
        return False


def provider_binding_digest(provider_id: str, official_api_document_ref: str) -> str:
    if (not isinstance(provider_id, str) or not provider_id.strip()
            or not isinstance(official_api_document_ref, str) or not official_api_document_ref.strip()):
        raise ValueError("provider_id and official_api_document_ref are required")
    return request_hash({"provider_id": provider_id, "official_api_document_ref": official_api_document_ref})


def provider_binding_evidence_ref(provider_id: str, official_api_document_ref: str, *, proof_ref: str = "verified") -> str:
    if not isinstance(proof_ref, str) or not proof_ref.strip():
        raise ValueError("proof_ref is required")
    return f"provider-binding:{provider_binding_digest(provider_id, official_api_document_ref)}:{proof_ref.strip()}"


def _binding_evidence_matches(evidence_ref, provider):
    if (not isinstance(evidence_ref, str) or not provider or len(provider) != 2
            or not all(isinstance(v, str) and v.strip() for v in provider)):
        return False
    prefix = f"provider-binding:{provider_binding_digest(*provider)}:"
    return evidence_ref.startswith(prefix) and bool(evidence_ref[len(prefix):].strip())


def _evidence_ref(conn, *, tenant_id, account_id, environment, operation, contract_version, checked_at):
    row = conn.execute(
        """SELECT evidence_ref FROM capability_evidence
           WHERE tenant_id=%s AND account_id=%s AND environment=%s AND operation=%s
             AND contract_version=%s AND checked_at=%s""",
        (tenant_id, account_id, environment, operation, contract_version, checked_at),
    ).fetchone()
    return row[0] if row else None


def _operation(conn, ctx, store, account, channel, environment, connector, key, required,
               *, provider=None, require_provider_binding=False):
    try:
        descriptor = connector.describe_capability(key) if connector else None
    except (AttributeError, KeyError, ValueError):
        descriptor = None
    if not isinstance(descriptor, CapabilityDescriptor) or descriptor.capability_key != key:
        descriptor = None
    if not required and (not descriptor or descriptor.support == SupportLevel.UNSUPPORTED):
        return None
    # 即時狀態與正式證據都要核對。不得退回使用較舊版本，亦不把證據參照當成憑證回傳。
    health = ops.operation_health(conn, tenant_id=ctx.tenant, account_id=account, environment=environment, operation=key)
    result = dict(operation=key, actions=[], checked_at=health and health["checked_at"], gaps=[])
    gaps = result["gaps"]
    if descriptor is None:
        result.update(side_effect=None, support="UNVERIFIED", authorization_state=None,
                      merchant_consent=None, operational_availability=None)
        gaps.append("UNVERIFIED")
        return result
    observation = CapabilityObservation.observe(descriptor)
    result.update(side_effect=descriptor.side_effect.value, support=observation.support.value,
                  authorization_state=observation.authorization_state.value,
                  merchant_consent=observation.merchant_consent.value,
                  operational_availability=observation.operational_availability.value)
    gaps.extend(observation.gaps)
    if descriptor.mode == ConnectorMode.MANUAL:
        gaps.append("MANUAL")
    verified = _verified(connector, descriptor.verification, health, observation)
    if verified and require_provider_binding:
        ref = _evidence_ref(conn, tenant_id=ctx.tenant, account_id=account, environment=environment,
                            operation=key, contract_version=health["contract"], checked_at=health["checked_at"])
        if (not _binding_evidence_matches(ref, provider)
                or (environment != "PRODUCTION" and descriptor.verification.sandbox_evidence != ref)):
            verified = False
    if not verified:
        gaps.append("UNVERIFIED")
    if key in _PUBLICATION:
        kind, effect = _PUBLICATION[key]
        policy_key = ctx.tenant, account, environment, _WRITE, kind
        rule = store.operation_policies.get(policy_key)
        if not isinstance(rule, OperationPolicy) or rule.operation != key:
            gaps.append("MISSING_POLICY")
        else:
            status = operation_status(conn, tenant_id=ctx.tenant, connector=connector, rule=rule, effect=effect)
            # 配額鎖後的最新觀察也須對應剛核實的證據，不能以另一筆健康結果恢復發布。
            reason = status["reason"]
            if not reason and status["checked_at"] != result["checked_at"]:
                reason = "UNVERIFIED"
            if reason and reason not in gaps:
                gaps.append(reason)
            if channel.strip().upper() in rule.stopped_channels:
                gaps.append("DISPATCH_STOPPED")
            if store.operation_policies.get(policy_key) != rule:
                gaps.append("POLICY_CHANGED")
    return result


def _provider_binding(connector, tenant):
    """讀取受管 adapter 的本機設定。供應商與文件只綁定版本，不輸出到工作台。"""
    status = getattr(connector, "provider_status", None)
    if status is None:
        # 未宣告獨立供應商設定的連接器，仍須通過能力證據和部署端的逐操作判定。
        return None, True
    try:
        info = status(tenant, tenant)
        binding = info["provider_id"], info["official_api_document_ref"]
        ready = (info["selected"] is True and info["disabled_reason"] is None
                 and all(isinstance(value, str) and value.strip() for value in binding))
        return binding, ready
    except (KeyError, TypeError, ValueError, PermissionError):
        return None, False


def _account_identity(connector, tenant):
    identity = _extract_connector_identity(connector)
    identity["store_id"] = getattr(getattr(connector, "account", None), "store_id", tenant)
    return identity


def _workbench_publications(conn, tenant, account, channel, environment):
    """工作台的 GROUP 分項可能沒有 channel_publication，以原派送事件辨識在途責任。"""
    rows = conn.execute("""
        SELECT t.work_id::text,t.id::text,t.status,w.work_type,t.request_snapshot,t.request_hash,
               t.business_key,g.business_key
          FROM execution_task t
          JOIN work w ON (w.tenant_id,w.id)=(t.tenant_id,t.work_id)
          JOIN execution_task g ON (g.tenant_id,g.work_id,g.id)=(t.tenant_id,t.work_id,t.parent_task_id)
          JOIN authorization_use u ON (u.tenant_id,u.root_task_id,u.id)=(g.tenant_id,g.id,g.authorization_use_id)
         WHERE t.tenant_id=%(tenant)s AND t.operation='publication.update' AND t.kind='ACTION'
           AND t.status=ANY(%(statuses)s) AND w.work_type IN ('IMPROVEMENT','SERVICE_REVISION')
           AND t.postcondition_version='service-revision-publication-v1'
           AND g.kind='GROUP' AND g.parent_task_id IS NULL AND g.operation=t.operation
           AND g.business_key=u.root_business_key AND g.request_snapshot->'target_id'=t.request_snapshot->'resource_ref'
           AND g.request_hash=u.request_hash AND t.authorization_use_id=u.id
           AND t.manifest_item_id=t.request_snapshot->>'item_id'
           AND g.request_snapshot->'work_id'=jsonb_build_object('tenant_id',t.tenant_id,'id',t.work_id)
           AND EXISTS (
               SELECT FROM jsonb_array_elements(CASE WHEN jsonb_typeof(g.request_snapshot->'manifest_items')='array'
                   THEN g.request_snapshot->'manifest_items' END) AS approved(item)
               WHERE approved.item=t.request_snapshot)
           AND t.request_snapshot->>'operation'=t.operation AND NOT (t.request_snapshot ? 'publication_id')
           AND t.request_snapshot->>'account'=%(account)s AND t.request_snapshot->>'channel'=%(channel)s
           AND t.request_snapshot#>>'{resource_ref,tenant_id}'=t.tenant_id::text
           AND NOT EXISTS (SELECT FROM channel_publication p
                           WHERE p.tenant_id=t.tenant_id AND p.business_key=t.business_key)
           AND EXISTS (
               SELECT FROM execution_attempt AS a JOIN work_event e
                 ON (e.tenant_id,e.work_id)=(t.tenant_id,t.work_id)
                AND e.event_type='execution.dispatch_started' AND e.schema_version='1.0'
                AND e.payload->>'task_id'=t.id::text AND e.payload->>'attempt_id'=a.id::text
                AND e.payload->>'business_key'=t.business_key AND e.payload->>'bound_account_id'=%(account)s
                AND e.payload->>'bound_environment'=%(environment)s
                WHERE (a.tenant_id,a.task_id)=(t.tenant_id,t.id)
                  AND a.attempt_kind='DISPATCH' AND a.request_hash=t.request_hash)
         ORDER BY t.work_id,t.id""", dict(tenant=tenant, account=account, channel=channel,
                                           environment=environment, statuses=sorted(SENT_OPEN))).fetchall()
    for work, task, status, kind, item, digest, key, root in rows:
        if not isinstance(item, dict):
            continue
        try:
            if payload_hash(item) != digest:
                continue
            if kind == "IMPROVEMENT":
                parse_managed_publication_item_id(item.get("item_id"), channel=channel, account=account)
                expected = f"{root}:{item['item_id']}"
            else:
                expected = f"publication.update:{work}:{channel.lower()}"
        except (TypeError, ValueError):
            continue
        if key == expected:
            # 有原派送證據不代表已有渠道回報。
            yield dict(work_id=work, task_id=task, operation=_WRITE, task_status=status, source_status=None)


def _account(ctx, context, store, row, *, lock, managing):
    account, channel, source, recorded = row
    conn = ctx.conn
    environment = "TEST" if store.environment == "MOCK" else store.environment
    if lock:
        conn.execute("""SELECT 1 FROM channel_publication_access
            WHERE tenant_id=%s AND channel=%s AND connector_account_id=%s AND environment=%s FOR UPDATE""",
            (ctx.tenant, channel, account, store.environment))
    access = publications.get_channel_access(conn, tenant_id=ctx.tenant, channel=channel,
                                             connector_account_id=account, environment=store.environment)
    registered = store.onboarding.connectors.get(account)
    identity = _account_identity(registered, ctx.tenant)
    connector = registered
    if ((identity["tenant_id"], identity["account_id"], identity["environment"]) != (ctx.tenant, account, environment)
            or identity["store_id"] != ctx.tenant):
        connector = None
    provider, ready = _provider_binding(connector, ctx.tenant)
    has_provider = connector is not None and getattr(connector, "provider_status", None) is not None
    required = set(recorded or [])
    if access:
        required.update(_PUBLICATION)

    def inspect(key):
        item = _operation(conn, ctx, store, account, channel, environment, connector, key, key in required,
                          provider=provider, require_provider_binding=has_provider)
        if item is None:
            return None
        if not ready or store.onboarding.connectors.get(account) is not registered:
            item["gaps"].append("PROVIDER_UNAVAILABLE")
        elif managing and key in _PUBLICATION and not item["gaps"] and store.environment == "PRODUCTION":
            # 工作派送與原鍵查核另由 PublicationAuthority 只驗證當次操作。
            try:
                store.threads.require_provider(conn, context, key, connector)
            except (PermissionError, _HttpError):
                item["gaps"].append("PROVIDER_UNAVAILABLE")
        return item

    operations = {key: item for key in sorted(required | _KNOWN) if (item := inspect(key))}
    affected = ops.affected_operations(conn, tenant_id=ctx.tenant, source_account=account,
                                       environment=store.environment, source_kind="channel_publication", channel=channel)
    works = [{key: item[key] for key in ("work_id", "task_id", "operation", "task_status", "source_status")}
             for item in affected]
    if managing:
        seen = {w["task_id"] for w in works}
        for item in _workbench_publications(conn, ctx.tenant, account, channel, environment):
            if item["task_id"] not in seen:
                seen.add(item["task_id"])
                works.append(item)
    if access:
        # 保留同一渠道舊帳號的在途責任，即使已改綁或發布單尚未有可連結的 Work。
        pending = dict(conn.execute("""SELECT status,count(*) FROM channel_publication p
            WHERE tenant_id=%s AND channel=%s AND environment=%s
              AND status IN ('DISPATCHING','PENDING','UNKNOWN') GROUP BY status""",
            (ctx.tenant, channel, store.environment)).fetchall())
        writing = operations[_WRITE]
        if managing and ctx.role == "MANAGER" and "workbench:write" in context.capabilities:
            if access["publication_enabled"]:
                writing["actions"].append("pause")
            elif (access["reason"] == "MERCHANT_PAUSED" and not pending
                  and not any(w["task_status"] in ("EXECUTING", "UNKNOWN", "WAITING", "VERIFYING", "PARTIAL")
                              for w in works)
                  and not writing["gaps"] and not operations[_READ]["gaps"]):
                # 等候兩項配額鎖及在途查核後，同一個連接器的授權、政策或證據仍可能失效。
                if lock and any(inspect(key) != operations[key] for key in _PUBLICATION):
                    raise VersionConflictError("發布讀寫條件已變更，請重新核對")
                writing["actions"].append("renew")
        writing.update(publication_enabled=access["publication_enabled"], pending=pending)
    if lock and managing:
        require_store_session(conn, context, store.repository, store.environment, manager=True)
        if (store.onboarding.connectors.get(account) is not registered
                or _account_identity(registered, ctx.tenant) != identity
                or _provider_binding(connector, ctx.tenant) != (provider, ready)):
            raise VersionConflictError("連線綁定已變更，請重新核對")
    result = dict(account_id=account, channel=channel, environment=environment, operations=list(operations.values()),
                  affected_works=works)
    result["version"] = request_hash(dict(tenant=ctx.tenant, actor=ctx.actor, session=context.view_session,
                                          source=source, identity=identity if connector else None, provider=provider,
                                          revision=access and access["revision"], account=result))
    return result


def connections(ctx, context, store, *, target=None, for_change=False):
    """讀取管理清單或鎖定原帳號。執行端指定 target 查核時不產生管理動作。"""
    rows = ctx.conn.execute("""SELECT a.id::text,a.channel,a.source_id::text,array_agg(DISTINCT c.operation)
        FILTER (WHERE c.operation IS NOT NULL) FROM source_account a LEFT JOIN capability_evidence c
        ON (a.tenant_id,a.id)=(c.tenant_id,c.account_id) AND c.checked_at<=statement_timestamp()
        WHERE a.tenant_id=%s AND (%s::text IS NULL OR a.id::text=%s)
        GROUP BY a.tenant_id,a.id ORDER BY a.channel,a.id""", (ctx.tenant, target, target))
    managing = target is None or for_change
    return {"accounts": [_account(ctx, context, store, row, lock=target is not None, managing=managing) for row in rows]}


def connection_command(ctx, context, store, action, payload):
    if (payload.keys() != {"account_id", "operation", "expected_version"} or action not in ("pause", "renew")
            or not isinstance(payload["account_id"], str) or payload["operation"] != _WRITE):
        raise InvalidApplicationRequest("請指定要管理的發布帳號、操作與版本")
    accounts = connections(ctx, context, store, target=payload["account_id"], for_change=True)["accounts"]
    if len(accounts) != 1 or accounts[0]["account_id"] != payload["account_id"]:
        raise PermissionError
    account, = accounts
    if (account["version"] != payload["expected_version"]
            or not any(action in op["actions"] for op in account["operations"] if op["operation"] == _WRITE)):
        raise VersionConflictError("連線或在途結果需重新核對")
    enable = action == "renew"
    binding = dict(tenant_id=ctx.tenant, channel=account["channel"], connector_account_id=account["account_id"],
                   environment=store.environment)
    publications.set_channel_access(ctx.conn, **binding, publication_enabled=enable,
                                    reason=None if enable else "MERCHANT_PAUSED")
    access = publications.get_channel_access(ctx.conn, **binding)
    if access is None or access["publication_enabled"] != enable:
        raise VersionConflictError("無法確認渠道權限更新")
    revision = access["revision"]
    ctx.audit("RESUME_PUBLICATION" if enable else "PAUSE_PUBLICATION", account["account_id"],
              channel=account["channel"], revision=revision)
    return {"status": "RESUMED" if enable else "PAUSED", "revision": revision}
