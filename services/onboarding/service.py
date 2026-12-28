"""StoreSession.command 內的導入命令。connectors 與 authority 只由服務端注入。"""
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from datetime import datetime

from psycopg.types.json import Jsonb

from connectors.types import SupportLevel
from services.authorization.repository import PostgresAuthorizationRepository
from services.organization.effective_scope import ResourceKind
from services.source_context.model import Question, STATIC
from services.source_context.service import lookup
from .progress import Milestone, Progress, ReadState, Scope, Source, _names, _text
from .readiness import (
    OPERATIONS,
    evaluate,
    inspect_operation,
    inspect_unmapped_live_field,
    is_shared_cs_item,
    is_valid_shared_vertical_scope,
    resolve_operation_vertical,
    resolve_operation_vertical_scope,
)
from .verticals import (
    BUILTIN_VERTICALS,
    COMMON_FIELDS,
    COMMON_LIVE_FIELDS,
    TRANSACTION_FIELDS,
    _VERTICAL_CONFIG_KEYS,
    BasisSourceKind,
    VerticalConfig,
    VerticalStatus,
    build_platform_promotion_proposal,
    draft_vertical_config,
    incorporate_source_into_draft,
    incorporate_sources_into_draft,
    normalize_supplied_vertical_draft,
)


_OP_TO_FIELD = {op_key: field for field, op_keys in OPERATIONS.items() for op_key in op_keys}


_PREDICATES = {
    "collection": "collector", "fulfillment": "fulfiller", "notification": "notifier",
    "transfer": "transfer", "meeting": "meeting",
}
_REVERSE_PREDICATES = {v: k for k, v in _PREDICATES.items()}
_REVERSE_PREDICATES.update({"description": "faq", "breakfast": "faq"})


def _load_tenant_vertical(ctx, vertical_key):
    row = ctx.conn.execute("""SELECT version,config FROM onboarding_vertical_config
        WHERE tenant_id=%s AND vertical_key=%s ORDER BY version DESC LIMIT 1""",
        (ctx.tenant, vertical_key)).fetchone()
    if not row:
        return 0, None
    version_no, raw = row
    config = VerticalConfig.from_dict(raw)
    if config.owner_scope != Scope(ctx.tenant, ctx.tenant):
        raise PermissionError("業態設定歸屬不符")
    return version_no, config


def _save_tenant_vertical(ctx, version_no, config):
    expected = Scope(ctx.tenant, ctx.tenant)
    if config.is_builtin or config.owner_scope != expected:
        raise PermissionError("業態設定歸屬不符")
    ctx.conn.execute("""INSERT INTO onboarding_vertical_config
        (tenant_id,vertical_key,version,status,actor_id,config)
        VALUES (%s,%s,%s,%s,%s,%s)""",
        (ctx.tenant, config.name, version_no, config.status.value, ctx.actor, Jsonb(config.to_dict())))


def _load(ctx, channel):
    ctx.require("MANAGER")
    _text(channel)
    if channel == "*":
        raise ValueError("請選擇實際渠道")
    row = ctx.conn.execute("""SELECT revision,snapshot FROM onboarding_revision
        WHERE tenant_id=%s AND channel=%s ORDER BY revision DESC LIMIT 1""",
        (ctx.tenant, channel)).fetchone()
    if not row:
        return 0, None, {}
    revision, data = row
    progress = Progress.restore(data.pop("progress"), Scope(ctx.tenant, ctx.tenant))
    if progress.applies_to != channel:
        raise PermissionError("導入渠道不符")
    return revision, progress, data


def _account(ctx, channel, ref):
    resource = ctx.bind(ResourceKind.TOOL_ACCOUNT, ref)
    if resource.resource_id != ref or not ctx.conn.execute(
            "SELECT 1 FROM source_account WHERE tenant_id=%s AND id=%s AND channel=%s",
            (ctx.tenant, ref, channel)).fetchone():
        raise PermissionError("操作帳號與渠道不符")


def _query_registered_context_sources(ctx, channel, now):
    rows = ctx.conn.execute("""SELECT v.id,v.source_revision,v.revision,v.observed_at,f.predicate
        FROM context_fact f JOIN source_version v
          ON (f.tenant_id,f.source_id,f.revision)=(v.tenant_id,v.id,v.revision)
        JOIN source_account a
          ON (a.tenant_id,a.id)=(v.tenant_id,v.account_id)
        WHERE f.tenant_id=%s AND f.channel IN ('*',%s) AND a.channel IN ('*',%s)
        AND f.case_id IS NULL AND v.purpose='guest_terms'
        AND v.confirmed AND v.usage='ACTIVE'
        AND f.valid_from<=%s AND %s<f.valid_to""",
        (ctx.tenant, channel, channel, now, now)).fetchall()
    grouped = {}
    for source_id, source_revision, revision, observed_at, predicate in rows:
        ref = str(source_id)
        obs = observed_at if isinstance(observed_at, datetime) else datetime.fromisoformat(str(observed_at))
        if obs.tzinfo is None:
            continue
        ver = str(source_revision) if source_revision else f"r{revision}"
        field = _REVERSE_PREDICATES.get(predicate, predicate)
        entry = grouped.get(ref)
        if entry is None or (revision, obs) > (entry["revision"], entry["observed_at"]):
            grouped[ref] = {"version": ver, "revision": revision, "observed_at": obs, "fields": set()}
        elif (revision, obs) < (entry["revision"], entry["observed_at"]):
            continue
        if isinstance(field, str) and field.strip() and field.strip() != "*":
            grouped[ref]["fields"].add(field.strip())
    scope = Scope(ctx.tenant, ctx.tenant)
    result = {}
    for ref, entry in sorted(grouped.items()):
        result[ref] = Source(
            scope=scope,
            ref=ref,
            version=entry["version"],
            observed_at=entry["observed_at"].isoformat(),
            applies_to=channel,
            state=ReadState.READ,
            fields=tuple(sorted(entry["fields"])),
            operations=(),
        )
    return result


def _resolve_connector_source(ctx, channel, connectors, ref):
    connector = connectors.get(ref)
    if connector is None:
        return None
    _account(ctx, channel, ref)
    account = getattr(connector, "account", None)
    if not account or (account.tenant_id, account.account_id) != (ctx.tenant, ref):
        raise PermissionError("帳號歸屬不符")
    supported_ops = []
    for field, op_keys in OPERATIONS.items():
        for op_key in op_keys:
            try:
                desc = connector.describe_capability(op_key)
            except (KeyError, ValueError, AttributeError):
                continue
            if desc is not None and desc.support != SupportLevel.UNSUPPORTED:
                supported_ops.append(field)
                break
    return Source(
        scope=Scope(ctx.tenant, ctx.tenant),
        ref=ref,
        version=account.contract_version,
        observed_at=account.checked_at,
        applies_to=channel,
        state=ReadState.READ,
        fields=(),
        operations=tuple(dict.fromkeys(supported_ops)),
    )


def _load_registered_sources(ctx, channel, connectors, source_resolver, now):
    registry = _query_registered_context_sources(ctx, channel, now)
    if source_resolver is not None:
        scope = Scope(ctx.tenant, ctx.tenant)
        for src in source_resolver(ctx, channel):
            if not isinstance(src, Source):
                raise ValueError("來源格式錯誤")
            if src.scope != scope or src.applies_to != channel:
                continue
            if src.operations:
                _account(ctx, channel, src.ref)
            registry[src.ref] = src
    return registry


def _resolve_source_input(ctx, channel, raw, *, registry, connectors, allowed_services=None):
    scope = Scope(ctx.tenant, ctx.tenant)
    if isinstance(raw, Source):
        if raw.scope != scope or raw.applies_to != channel:
            raise ValueError("來源不適用於目前商家或工作範圍")
        if allowed_services is not None and raw.vertical is not None and raw.vertical not in allowed_services:
            raise ValueError("來源業態不適用於目前服務")
        if raw.operations:
            _account(ctx, channel, raw.ref)
        return raw

    requested_vertical = None
    if isinstance(raw, str):
        ref = raw.strip()
        if not ref:
            raise ValueError("來源格式錯誤")
    elif isinstance(raw, Mapping):
        raw_ref = raw.get("ref")
        if not isinstance(raw_ref, str) or not raw_ref.strip():
            raise ValueError("來源格式錯誤")
        ref = raw_ref.strip()
        raw_scope = raw.get("scope")
        if raw_scope is not None:
            if (not isinstance(raw_scope, Mapping)
                    or raw_scope.get("tenant_id") != ctx.tenant
                    or raw_scope.get("merchant_id") != ctx.tenant):
                raise ValueError("來源不適用於目前商家或工作範圍")
        raw_channel = raw.get("applies_to")
        if raw_channel is not None and raw_channel != channel:
            raise ValueError("來源不適用於目前商家或工作範圍")
        raw_vertical = raw.get("vertical")
        if raw_vertical is not None:
            if (not isinstance(raw_vertical, str) or not raw_vertical.strip()
                    or raw_vertical.strip() != raw_vertical or raw_vertical == "*"):
                raise ValueError("來源業態名稱不合法")
            if allowed_services is not None and raw_vertical not in allowed_services:
                raise ValueError("來源業態不適用於目前服務")
            requested_vertical = raw_vertical
    else:
        raise ValueError("來源格式錯誤")

    authoritative = registry.get(ref)
    if authoritative is None:
        authoritative = _resolve_connector_source(ctx, channel, connectors, ref)
    if authoritative is None:
        raise ValueError("找不到已登記且適用於目前商家與渠道的來源")
    if requested_vertical is not None:
        if authoritative.vertical is not None and authoritative.vertical != requested_vertical:
            raise ValueError("來源業態與已登記設定不符")
        if authoritative.vertical is None:
            authoritative = replace(authoritative, vertical=requested_vertical)
    if (allowed_services is not None
            and authoritative.vertical is not None
            and authoritative.vertical not in allowed_services):
        raise ValueError("來源業態不適用於目前服務")
    return authoritative


def _answers(ctx, progress, questions, now):
    # 每次恢復重新套用用途、期間、同意和來源版本，快照不保存答案副本。
    wanted = {tuple(q) for q in questions}
    if "faq" in progress.work or "agency" in progress.services or _PREDICATES.keys() & set(progress.work):
        # 僅列舉當前可見的服務鍵，答案仍經 lookup 做優先序與治理查核。
        for service, predicate in ctx.conn.execute("""SELECT DISTINCT f.service,f.predicate
            FROM context_fact f JOIN source_version v
              ON (f.tenant_id,f.source_id,f.revision)=(v.tenant_id,v.id,v.revision)
            WHERE f.tenant_id=%s AND f.channel IN ('*',%s) AND f.case_id IS NULL
            AND f.service <> '*' AND v.purpose='guest_terms'
            AND f.valid_from<=%s AND %s<f.valid_to""", (ctx.tenant, progress.applies_to, now, now)):
            if predicate in STATIC:
                for field in progress.work:
                    if _PREDICATES.get(field) == predicate:
                        wanted.add((field, service, predicate))
                if "faq" in progress.work:
                    wanted.add(("faq", service, predicate))
                elif ("agency" in progress.services
                      and predicate in ("seller", "fulfiller", "collector", "issuer", "notifier")
                      and not any(_PREDICATES.get(f) == predicate for f in progress.work)):
                    wanted.add(("relationship", service, predicate))
    rows = []
    for field, service, predicate in sorted(wanted):
        answer = lookup(ctx, Question(service, progress.applies_to, predicate, "guest_terms", now))
        rows.append(dict(field=field, service=service, predicate=predicate, state=answer.state,
                         value=answer.value, sources=[
                             dict(ref=c.source_id, version=c.revision, external_ref=c.external_ref,
                                  account=c.account_id, fragment=c.fragment_ref, kind=c.kind,
                                  observed_at=c.observed_at.isoformat(), purpose=c.purpose)
                             for c in answer.citations]))
    return rows


def _extract_grant_vertical_binding(payload, limits):
    """核對 AUTHORITY_GRANT 所涵蓋的業態與版本綁定（或共用客服 vertical_scope）。

    回傳 (status, vertical, vertical_version, vertical_scope)，status 為
    BOUND / BOUND_SCOPE / UNBOUND / INVALID。
    approved_payload（display_payload）為正式 schema 允許的綁定載體；
    若 manifest_items 亦夾帶業態欄位，須完整且一致，否則 fail closed。
    """
    if not isinstance(payload, Mapping):
        return "INVALID", None, None, None
    p_has_v = "vertical" in payload
    p_has_vv = "vertical_version" in payload
    p_has_vs = "vertical_scope" in payload
    if p_has_vs and (p_has_v or p_has_vv):
        return "INVALID", None, None, None
    if p_has_v != p_has_vv:
        return "INVALID", None, None, None
    payload_single = None
    payload_scope = None
    if p_has_vs:
        raw_vs = payload.get("vertical_scope")
        if not is_valid_shared_vertical_scope(raw_vs):
            return "INVALID", None, None, None
        payload_scope = dict(raw_vs)
    elif p_has_v:
        p_v = payload.get("vertical")
        p_vv = payload.get("vertical_version")
        if (not isinstance(p_v, str) or not p_v.strip()
                or not isinstance(p_vv, str) or not p_vv.strip()):
            return "INVALID", None, None, None
        payload_single = (p_v, p_vv)

    manifest_single = None
    manifest_scope = None
    if any(
        isinstance(m, Mapping) and ("vertical" in m or "vertical_version" in m or "vertical_scope" in m)
        for m in limits
    ):
        seen_single = set()
        seen_scope = set()
        for m in limits:
            if not isinstance(m, Mapping):
                return "INVALID", None, None, None
            m_has_v = "vertical" in m
            m_has_vv = "vertical_version" in m
            m_has_vs = "vertical_scope" in m
            if m_has_vs and (m_has_v or m_has_vv):
                return "INVALID", None, None, None
            if m_has_vs:
                raw_m_vs = m.get("vertical_scope")
                if not is_valid_shared_vertical_scope(raw_m_vs):
                    return "INVALID", None, None, None
                seen_scope.add(tuple(sorted(raw_m_vs.items())))
            else:
                m_v = m.get("vertical")
                m_vv = m.get("vertical_version")
                if (not m_has_v or not m_has_vv
                        or not isinstance(m_v, str) or not m_v.strip()
                        or not isinstance(m_vv, str) or not m_vv.strip()):
                    return "INVALID", None, None, None
                seen_single.add((m_v, m_vv))
        if seen_single and seen_scope:
            return "INVALID", None, None, None
        if seen_scope:
            if len(seen_scope) != 1:
                return "INVALID", None, None, None
            manifest_scope = dict(next(iter(seen_scope)))
        elif seen_single:
            if len(seen_single) != 1:
                return "INVALID", None, None, None
            manifest_single = next(iter(seen_single))

    if ((payload_single is not None and manifest_scope is not None)
            or (payload_scope is not None and manifest_single is not None)):
        return "INVALID", None, None, None
    if payload_single is not None and manifest_single is not None and payload_single != manifest_single:
        return "INVALID", None, None, None
    if payload_scope is not None and manifest_scope is not None and payload_scope != manifest_scope:
        return "INVALID", None, None, None

    final_single = payload_single if payload_single is not None else manifest_single
    final_scope = payload_scope if payload_scope is not None else manifest_scope
    if final_single is not None:
        return "BOUND", final_single[0], final_single[1], None
    if final_scope is not None:
        return "BOUND_SCOPE", None, None, dict(final_scope)
    return "UNBOUND", None, None, None


def _grant(ctx, authority, channel, item, *, progress=None):
    if authority is None or not item["account"]:
        return None
    has_item_vertical = (
        "vertical" in item or "vertical_version" in item or "vertical_scope" in item
    )
    target_vertical = item.get("vertical")
    target_version = item.get("vertical_version")
    target_scope = item.get("vertical_scope")
    repo = PostgresAuthorizationRepository(ctx.conn, tenant_id=ctx.tenant, authority=authority)
    matches = []
    for key, in ctx.conn.execute("""SELECT a.id FROM approval_record a JOIN decision_request d
        ON (a.tenant_id,a.decision_id,a.reviewed_revision)=(d.tenant_id,d.id,d.revision)
        WHERE a.tenant_id=%s AND d.decision_type='AUTHORITY_GRANT'
        AND a.approved_payload->>'operation'=%s""", (ctx.tenant, item["operation"])).fetchall():
        grant = repo.get_grant(ctx.tenant, str(key))
        if grant and grant["budget_remaining"] > 0:
            payload = grant["payload"]
            if (payload.get("principal_kind") != "AI_AGENT"
                    or payload.get("resource_scope") != "TENANT_TARGET_TYPE"):
                continue
            limits = payload["manifest_items"]
            if not (limits and all(isinstance(m, Mapping) and (m.get("account"), m.get("channel"), m.get("operation")) ==
                                   (item["account"], channel, item["operation"]) for m in limits)):
                continue
            binding_status, g_v, g_vv, g_vs = _extract_grant_vertical_binding(payload, limits)
            if binding_status == "INVALID":
                continue
            if binding_status == "BOUND":
                if (target_scope is not None
                        or not isinstance(target_vertical, str) or not target_vertical.strip()
                        or not isinstance(target_version, str) or not target_version.strip()
                        or (g_v, g_vv) != (target_vertical, target_version)):
                    continue
                matches.append(dict(
                    grant=str(key),
                    version=payload["service_or_policy_version"],
                    expires_at=grant["expiry"],
                    remaining=grant["budget_remaining"],
                    limits=limits,
                    purpose=payload["purpose"],
                    vertical=g_v,
                    vertical_version=g_vv,
                ))
            elif binding_status == "BOUND_SCOPE":
                field = item.get("field") or _OP_TO_FIELD.get(item["operation"])
                if (not is_shared_cs_item(item)
                        or dict(target_scope) != g_vs
                        or (progress is not None and field in progress.custom_live_fields)):
                    continue
                matches.append(dict(
                    grant=str(key),
                    version=payload["service_or_policy_version"],
                    expires_at=grant["expiry"],
                    remaining=grant["budget_remaining"],
                    limits=limits,
                    purpose=payload["purpose"],
                    vertical_scope=dict(g_vs),
                ))
            else:
                if target_scope is not None:
                    continue
                if progress is not None:
                    field = item.get("field") or _OP_TO_FIELD.get(item["operation"])
                    legacy = _legacy_builtin_vertical_binding(progress, field) if field else None
                    allowed_unbound = legacy is not None and (target_vertical, target_version) == legacy
                elif has_item_vertical:
                    allowed_unbound = (
                        isinstance(target_vertical, str)
                        and target_vertical in BUILTIN_VERTICALS
                        and target_version == BUILTIN_VERTICALS[target_vertical].version
                    )
                else:
                    allowed_unbound = True
                if not allowed_unbound:
                    continue
                # 不得用當前業態或版本補簽未綁定的舊 grant。
                matches.append(dict(
                    grant=str(key),
                    version=payload["service_or_policy_version"],
                    expires_at=grant["expiry"],
                    remaining=grant["budget_remaining"],
                    limits=limits,
                    purpose=payload["purpose"],
                ))
    return matches[0] if len(matches) == 1 else None


def _parse_supplied_vertical_config(raw_cfg, scope: Scope) -> VerticalConfig:
    if isinstance(raw_cfg, VerticalConfig):
        if raw_cfg.is_builtin or raw_cfg.owner_scope != scope:
            raise PermissionError("業態設定歸屬不符")
        if raw_cfg.status != VerticalStatus.DRAFT:
            raise ValueError("不可由外部直接建立已確認的業態設定，請先建立草案再執行 CONFIRM_VERTICAL")
        return raw_cfg
    if isinstance(raw_cfg, Mapping):
        if set(raw_cfg.keys()) - _VERTICAL_CONFIG_KEYS:
            raise ValueError("業態設定結構錯誤")
        owner_raw = raw_cfg.get("owner_scope")
        if owner_raw is not None:
            if (not isinstance(owner_raw, Mapping)
                    or set(owner_raw.keys()) != {"tenant_id", "merchant_id"}
                    or owner_raw["tenant_id"] != scope.tenant_id
                    or owner_raw["merchant_id"] != scope.merchant_id):
                raise PermissionError("業態設定歸屬不符")
        raw_status = raw_cfg.get("status", VerticalStatus.DRAFT.value)
        if raw_status == VerticalStatus.BUILTIN.value:
            raise PermissionError("業態設定歸屬不符")
        if raw_status != VerticalStatus.DRAFT.value:
            raise ValueError("不可由外部直接建立已確認的業態設定，請先建立草案再執行 CONFIRM_VERTICAL")
        normalized = {
            "name": raw_cfg.get("name"),
            "version": raw_cfg.get("version") or "v1",
            "clarification_fields": raw_cfg.get("clarification_fields"),
            "document_fields": raw_cfg.get("document_fields"),
            "live_fields": raw_cfg.get("live_fields"),
            "owner_scope": {"tenant_id": scope.tenant_id, "merchant_id": scope.merchant_id},
            "status": VerticalStatus.DRAFT.value,
            "capacity_model": raw_cfg.get("capacity_model", None),
            "basis": raw_cfg.get("basis"),
            "conflicts": raw_cfg.get("conflicts", []),
            "promotion_requires_review": raw_cfg.get("promotion_requires_review", True),
        }
        return VerticalConfig.from_dict(normalized)
    raise ValueError("業態設定結構錯誤")


def _load_vertical_authority(ctx, progress: Progress):
    authoritative_verticals = {}
    stale_verticals = {}
    for vc in progress.vertical_configs:
        _, latest_cfg = _load_tenant_vertical(ctx, vc.name)
        if latest_cfg is None:
            continue
        authoritative_verticals[vc.name] = latest_cfg
        if latest_cfg.version != vc.version or latest_cfg != vc:
            stale_verticals[vc.name] = dict(
                channel_version=vc.version,
                latest_version=latest_cfg.version,
                latest_status=latest_cfg.status.value,
                next_step="SYNC_VERTICAL",
            )
    return authoritative_verticals, stale_verticals


def _legacy_builtin_vertical_binding(progress: Progress, field: str) -> tuple[str, str] | None:
    """僅對純內建且可無歧義歸屬單一內建業態的歷史快照允許還原缺漏鍵。"""
    if progress.vertical_configs or not all(svc in BUILTIN_VERTICALS for svc in progress.services):
        return None
    target, version = resolve_operation_vertical(progress, field)
    if target in BUILTIN_VERTICALS and version == BUILTIN_VERTICALS[target].version:
        return target, version
    return None


def _legacy_builtin_shared_cs_scope(progress: Progress, field: str) -> dict[str, str] | None:
    """僅對純內建多業態共用非交易客服的歷史快照允許還原缺漏的 vertical_scope。"""
    if progress.vertical_configs or not all(svc in BUILTIN_VERTICALS for svc in progress.services):
        return None
    target_v, target_vv, shared_scope = resolve_operation_vertical_scope(progress, field)
    if (target_v is None and target_vv is None
            and is_valid_shared_vertical_scope(shared_scope)
            and all(svc in BUILTIN_VERTICALS and ver == BUILTIN_VERTICALS[svc].version
                    for svc, ver in shared_scope.items())):
        return dict(shared_scope)
    return None


def _is_legacy_key_absent(mapping) -> bool:
    return (
        isinstance(mapping, Mapping)
        and "vertical" not in mapping
        and "vertical_version" not in mapping
        and "vertical_scope" not in mapping
    )


def _normalize_legacy_policy(
    progress: Progress, field: str, raw_policy, target_vertical, target_version, target_scope=None
):
    if not isinstance(raw_policy, Mapping) or not raw_policy or "grant" in raw_policy:
        return raw_policy
    if not _is_legacy_key_absent(raw_policy):
        return raw_policy
    legacy = _legacy_builtin_vertical_binding(progress, field)
    if legacy is not None and target_scope is None and (target_vertical, target_version) == legacy:
        return dict(raw_policy, vertical=legacy[0], vertical_version=legacy[1])
    if (target_vertical is None and target_version is None
            and is_valid_shared_vertical_scope(target_scope)):
        legacy_scope = _legacy_builtin_shared_cs_scope(progress, field)
        if legacy_scope is not None and legacy_scope == dict(target_scope):
            return dict(raw_policy, vertical_scope=dict(legacy_scope))
    return raw_policy


def _normalize_legacy_activation(
    progress: Progress, field: str, raw_activation, target_vertical, target_version, target_scope=None
):
    if not isinstance(raw_activation, Mapping) or not isinstance(raw_activation.get("item"), Mapping):
        return raw_activation
    legacy = _legacy_builtin_vertical_binding(progress, field)
    if legacy is not None and target_scope is None and (target_vertical, target_version) == legacy:
        act_item = raw_activation["item"]
        act_policy = raw_activation.get("policy")
        new_item = (
            dict(act_item, vertical=legacy[0], vertical_version=legacy[1])
            if _is_legacy_key_absent(act_item)
            else act_item
        )
        new_policy = (
            dict(act_policy, vertical=legacy[0], vertical_version=legacy[1])
            if (isinstance(act_policy, Mapping) and act_policy and "grant" not in act_policy
                and _is_legacy_key_absent(act_policy))
            else act_policy
        )
        if new_item is act_item and new_policy is act_policy:
            return raw_activation
        return dict(raw_activation, item=new_item, policy=new_policy)
    if (target_vertical is None and target_version is None
            and is_valid_shared_vertical_scope(target_scope)):
        legacy_scope = _legacy_builtin_shared_cs_scope(progress, field)
        if legacy_scope is not None and legacy_scope == dict(target_scope):
            act_item = raw_activation["item"]
            act_policy = raw_activation.get("policy")
            new_item = (
                dict(act_item, vertical=None, vertical_version=None, vertical_scope=dict(legacy_scope))
                if _is_legacy_key_absent(act_item)
                else act_item
            )
            new_policy = (
                dict(act_policy, vertical_scope=dict(legacy_scope))
                if (isinstance(act_policy, Mapping) and act_policy and "grant" not in act_policy
                    and _is_legacy_key_absent(act_policy))
                else act_policy
            )
            if new_item is act_item and new_policy is act_policy:
                return raw_activation
            return dict(raw_activation, item=new_item, policy=new_policy)
    return raw_activation


def _scope_is_stale(target_vertical, target_scope, stale) -> bool:
    if not stale:
        return False
    if target_vertical in stale:
        return True
    return isinstance(target_scope, Mapping) and any(svc in stale for svc in target_scope)


def _policy_matches_target(
    norm_policy,
    target_vertical,
    target_version,
    target_scope,
    *,
    progress=None,
    field=None,
    allow_unbound_grant: bool = False,
) -> bool:
    if not isinstance(norm_policy, Mapping) or not norm_policy:
        return False
    has_v = "vertical" in norm_policy
    has_vv = "vertical_version" in norm_policy
    has_vs = "vertical_scope" in norm_policy
    if has_vs and (has_v or has_vv):
        return False
    if has_vs:
        policy_vs = norm_policy.get("vertical_scope")
        return (
            target_vertical is None
            and target_version is None
            and is_valid_shared_vertical_scope(target_scope)
            and is_valid_shared_vertical_scope(policy_vs)
            and dict(policy_vs) == dict(target_scope)
        )
    if has_v or has_vv:
        return (
            has_v
            and has_vv
            and target_scope is None
            and isinstance(target_vertical, str)
            and bool(target_vertical.strip())
            and isinstance(target_version, str)
            and bool(target_version.strip())
            and norm_policy.get("vertical") == target_vertical
            and norm_policy.get("vertical_version") == target_version
        )
    if allow_unbound_grant and "grant" in norm_policy:
        if target_scope is not None or progress is None or field is None:
            return False
        legacy = _legacy_builtin_vertical_binding(progress, field)
        return legacy is not None and (target_vertical, target_version) == legacy
    return False


def _item_matches_target(norm_item, target_vertical, target_version, target_scope) -> bool:
    if not isinstance(norm_item, Mapping):
        return False
    if (is_valid_shared_vertical_scope(target_scope)
            and target_vertical is None
            and target_version is None):
        item_vs = norm_item.get("vertical_scope")
        return (
            norm_item.get("vertical") is None
            and norm_item.get("vertical_version") is None
            and is_valid_shared_vertical_scope(item_vs)
            and dict(item_vs) == dict(target_scope)
        )
    if (isinstance(target_vertical, str) and bool(target_vertical.strip())
            and isinstance(target_version, str) and bool(target_version.strip())):
        return (
            "vertical" in norm_item
            and "vertical_version" in norm_item
            and norm_item.get("vertical_scope") is None
            and norm_item.get("vertical") == target_vertical
            and norm_item.get("vertical_version") == target_version
        )
    return False


def _prune_stale_bindings(
    progress: Progress,
    data: dict,
    *,
    authoritative_verticals=None,
    stale_verticals=None,
) -> None:
    """來源、帳號、有效業態或設定版本變更（或過期）時清除舊的政策與啟用綁定。"""
    stale = stale_verticals or {}
    source_by_ref = {s.ref: s for s in progress.sources}
    for key, binding in list(data["activations"].items()):
        if binding == "PAUSED":
            continue
        item = binding["item"]
        field = item["field"]
        ref = progress.operation_source(field)
        source = source_by_ref.get(ref) if ref else None
        target_vertical, target_version, target_scope = resolve_operation_vertical_scope(
            progress, field, source=source, authoritative_verticals=authoritative_verticals
        )
        norm_binding = _normalize_legacy_activation(
            progress, field, binding, target_vertical, target_version, target_scope
        )
        norm_item = norm_binding["item"] if isinstance(norm_binding, Mapping) else item
        norm_policy = norm_binding.get("policy") if isinstance(norm_binding, Mapping) else None
        policy_mismatch = isinstance(norm_policy, Mapping) and not _policy_matches_target(
            norm_policy,
            target_vertical,
            target_version,
            target_scope,
            progress=progress,
            field=field,
            allow_unbound_grant=True,
        )
        if (_scope_is_stale(target_vertical, target_scope, stale)
                or ref != norm_item["account"]
                or source is None
                or source.version != norm_item["source_version"]
                or not _item_matches_target(norm_item, target_vertical, target_version, target_scope)
                or policy_mismatch):
            del data["activations"][key]
    for key, policy in list(data["policies"].items()):
        if not policy:
            continue
        field = _OP_TO_FIELD.get(key)
        if field is None:
            continue
        ref = progress.operation_source(field)
        source = source_by_ref.get(ref) if ref else None
        target_vertical, target_version, target_scope = resolve_operation_vertical_scope(
            progress, field, source=source, authoritative_verticals=authoritative_verticals
        )
        norm_policy = _normalize_legacy_policy(
            progress, field, policy, target_vertical, target_version, target_scope
        )
        if (_scope_is_stale(target_vertical, target_scope, stale)
                or not isinstance(norm_policy, Mapping)
                or norm_policy.get("account") != ref
                or not _policy_matches_target(
                    norm_policy,
                    target_vertical,
                    target_version,
                    target_scope,
                    progress=progress,
                    field=field,
                    allow_unbound_grant=False,
                )):
            del data["policies"][key]


def _view(ctx, progress, data, connectors, authority):
    now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
    authoritative_verticals, stale_verticals = _load_vertical_authority(ctx, progress)
    answers = _answers(ctx, progress, data["questions"], now)
    operations = {}
    missing = []
    missing_verticals = {}
    # 店家設定可由適用業態的已讀取欄位帶入。對客內容始終以當次 lookup 的結果為準。
    non_setting_fields = frozenset(
        {"faq", "collection", "fulfillment", "notification", "transfer", "meeting"}
    ) | progress.live_fields
    for field in progress.work:
        if field not in OPERATIONS:
            if field in progress.custom_live_fields:
                operations[field] = inspect_unmapped_live_field(
                    progress, field,
                    authoritative_verticals=authoritative_verticals,
                    stale_verticals=stale_verticals,
                )
                continue
            related = [a for a in answers if a["field"] == field]
            uncovered = progress.uncovered_document_verticals(
                field, non_setting_fields=non_setting_fields
            )
            if not related and uncovered:
                missing.append(field)
                missing_verticals[field] = uncovered
            continue
        ref = progress.operation_source(field)
        if ref:
            _account(ctx, progress.applies_to, ref)
        for key in OPERATIONS[field]:
            item = inspect_operation(
                progress, field, key, connectors.get(ref), now,
                authoritative_verticals=authoritative_verticals,
                stale_verticals=stale_verticals,
            )
            is_stale = (
                _scope_is_stale(item.get("vertical"), item.get("vertical_scope"), stale_verticals)
                or "STALE_VERTICAL_CONFIG" in item["gaps"]
            )
            raw_policy = data["policies"].get(key)
            if is_stale:
                policy = None
            elif raw_policy is None:
                policy = _grant(ctx, authority, progress.applies_to, item, progress=progress)
            else:
                candidate = _normalize_legacy_policy(
                    progress, field, raw_policy,
                    item.get("vertical"), item.get("vertical_version"), item.get("vertical_scope"),
                )
                if (not isinstance(candidate, Mapping)
                        or not candidate
                        or candidate.get("account") != ref
                        or not _policy_matches_target(
                            candidate,
                            item.get("vertical"),
                            item.get("vertical_version"),
                            item.get("vertical_scope"),
                            progress=progress,
                            field=field,
                            allow_unbound_grant=False,
                        )
                        or not candidate.get("expires_at")
                        or datetime.fromisoformat(candidate["expires_at"]) <= now):
                    policy = None
                else:
                    policy = candidate
            activation = _normalize_legacy_activation(
                progress, field, data["activations"].get(key),
                item.get("vertical"), item.get("vertical_version"), item.get("vertical_scope"),
            )
            operations[key] = evaluate(item, policy, activation)
    sources = [dict(asdict(s), next_step={
        ReadState.READING: "WAIT", ReadState.READ_FAILED: "RETRY",
        ReadState.MISSING_AUTHORIZATION: "AUTHORIZE", ReadState.PARTIAL: "RETRY_MISSING",
        ReadState.READ: None,
    }[s.state]) for s in progress.sources]
    draft_conflicts = progress.draft_conflicts
    ready = [k for k, v in operations.items() if v["state"] == "READY"]
    active = [k for k, v in operations.items() if v["state"] == "ACTIVE_SIMULATION"]
    differences = [a for a in answers if a["state"] in ("CLARIFY", "MISSING")]
    understood = [f for f in progress.work if f not in OPERATIONS and f not in progress.custom_live_fields
                  and f not in missing and f not in draft_conflicts
                  and not any(a["field"] == f for a in differences)]
    questions_to_ask = []
    seen_questions = set()
    for field in missing:
        if field not in draft_conflicts and field not in seen_questions:
            seen_questions.add(field)
            uncovered = missing_verticals.get(field, ())
            detail_msg = "尚未從已登記來源或商家說明取得此項目"
            if uncovered and len(progress.services) > 1:
                detail_msg = f"尚未從適用業態（{'、'.join(uncovered)}）的已登記來源或商家說明取得此項目"
            entry = dict(field=field, reason="MISSING", evidence_refs=[], detail=detail_msg)
            if uncovered and len(progress.services) > 1:
                entry["verticals"] = list(uncovered)
            questions_to_ask.append(entry)
    for field, refs in progress.conflicts.items():
        if field not in seen_questions:
            seen_questions.add(field)
            questions_to_ask.append(dict(field=field, reason="CONFLICT", evidence_refs=list(refs),
                                         detail="多個已登記來源同時宣告此操作責任，請指定唯一來源"))
    for field, items in draft_conflicts.items():
        if field not in seen_questions:
            seen_questions.add(field)
            ev_refs = sorted({r for c in items for r in c.evidence_refs})
            questions_to_ask.append(dict(field=field, reason="CONFLICT", evidence_refs=ev_refs,
                                         detail="；".join(c.detail for c in items)))
    for a in differences:
        key = (a["field"], a["service"], a["predicate"])
        if key not in seen_questions:
            seen_questions.add(key)
            questions_to_ask.append(dict(
                field=a["field"], service=a["service"], predicate=a["predicate"],
                reason="CONFLICT" if a["state"] == "CLARIFY" else "MISSING",
                evidence_refs=[c["ref"] for c in a["sources"]],
                detail="來源內容互相衝突，請確認" if a["state"] == "CLARIFY" else "尚無有效來源回答",
            ))
    for op_key, op_row in operations.items():
        field = op_row["field"]
        if field in seen_questions:
            continue
        if "NO_SOURCE" in op_row["gaps"]:
            seen_questions.add(field)
            questions_to_ask.append(dict(field=field, reason="MISSING_LIVE_SOURCE", evidence_refs=[],
                                         detail="尚未登記可負責此即時／交易項目的來源"))
    cited = {c["ref"] for a in answers for c in a["sources"]}
    steps = {
        Milestone.SCOPE: (list(progress.work), []),
        Milestone.SOURCES: (sorted(cited | {s.ref for s in progress.sources if s.state == ReadState.READ}),
                            [s.ref for s in progress.sources if s.state != ReadState.READ]),
        Milestone.DIFFERENCES: (understood, missing + list(progress.conflicts) + list(draft_conflicts)
                                + [(a["service"], a["predicate"]) for a in differences]),
        Milestone.POLICY: ([k for k, v in operations.items() if v["policy"]],
                           [k for k, v in operations.items() if not v["policy"]]),
        Milestone.REHEARSAL: (active, [k for k, v in operations.items() if v["gaps"]]),
    }
    work_basis = {}
    for field in progress.work:
        entries = []
        seen_entry = set()
        for vc in progress.vertical_configs:
            for b in vc.basis:
                if b.field == field:
                    key = (b.field, b.category, b.source_kind.value, b.evidence_ref, b.rationale)
                    if key not in seen_entry:
                        seen_entry.add(key)
                        entries.append(b.to_dict())
        for svc in progress.services:
            builtin = BUILTIN_VERTICALS.get(svc)
            if builtin:
                for b in builtin.basis:
                    if b.field == field:
                        key = (b.field, b.category, b.source_kind.value, b.evidence_ref, b.rationale)
                        if key not in seen_entry:
                            seen_entry.add(key)
                            entries.append(b.to_dict())
        if not entries and field in COMMON_FIELDS:
            entries.append(dict(
                field=field,
                category="live" if field in COMMON_LIVE_FIELDS else "document",
                source_kind=BasisSourceKind.COMMON_DEFAULT.value,
                evidence_ref="common:v1",
                rationale="平台共通導入項目",
            ))
        work_basis[field] = entries
    return dict(scope=asdict(progress.scope), organization=ctx.scope.principal.org_id,
                services=progress.services, work=progress.work,
                channel=progress.applies_to, milestone=progress.milestone, sources=sources,
                answers=answers, missing=missing, conflicts=progress.conflicts, operations=operations,
                confirmations=dict(progress.confirmations), rehearsals=progress.rehearsals,
                responsibilities={k: progress.operation_source(k) for k in progress.work
                                  if k in OPERATIONS or k in progress.custom_live_fields},
                verticals={vc.name: vc.to_dict() for vc in progress.vertical_configs},
                stale_verticals=stale_verticals,
                work_basis=work_basis,
                draft_conflicts={k: [c.to_dict() for c in v] for k, v in draft_conflicts.items()},
                questions_to_ask=questions_to_ask,
                available=active, ready=ready, visited=data["visited"],
                milestones={k.value: dict(completed=done, missing=gaps) for k, (done, gaps) in steps.items()})


class Onboarding:
    def __init__(
        self,
        connectors,
        authority=None,
        *,
        vertical_drafter=None,
        source_resolver=None,
        question_bank=None,
        source_dispatcher=None,
    ):
        from services.source_context.ragflow_sync import SourceIngestionDispatcher
        from .question_bank import OnboardingQuestionBank

        if question_bank is not None and not isinstance(question_bank, OnboardingQuestionBank):
            raise ValueError("question_bank 必須為 OnboardingQuestionBank 實例")
        if source_dispatcher is not None:
            if not isinstance(source_dispatcher, SourceIngestionDispatcher):
                raise ValueError("source_dispatcher 必須為 SourceIngestionDispatcher 實例")
            if question_bank is None:
                raise ValueError("設定 source_dispatcher 時必須同時提供 question_bank")
            if source_dispatcher.index_change_coordinator is not question_bank:
                raise ValueError("source_dispatcher 必須綁定至同一 OnboardingQuestionBank")
            resolved_dispatcher = source_dispatcher
        elif question_bank is not None:
            resolved_dispatcher = question_bank.build_source_dispatcher()
        else:
            resolved_dispatcher = None
        self.connectors = connectors
        self.authority = authority
        self.vertical_drafter = vertical_drafter
        self.source_resolver = source_resolver
        self.question_bank = question_bank
        self.source_dispatcher = resolved_dispatcher

    @classmethod
    def compose_managed(
        cls,
        connectors,
        *,
        question_bank,
        authority=None,
        vertical_drafter=None,
        source_resolver=None,
    ):
        """建立常駐綁定 ``OnboardingQuestionBank`` 與 ``SourceIngestionDispatcher`` 的受管 ``Onboarding``。"""
        from .question_bank import compose_onboarding_runtime

        runtime = compose_onboarding_runtime(
            connectors=connectors,
            question_bank=question_bank,
            authority=authority,
            vertical_drafter=vertical_drafter,
            source_resolver=source_resolver,
        )
        return runtime.onboarding

    def _require_question_bank(self):
        if self.question_bank is None:
            raise ValueError("尚未設定 question_bank")
        return self.question_bank

    def _require_source_dispatcher(self):
        if self.source_dispatcher is None:
            raise ValueError("尚未設定 source_dispatcher")
        return self.source_dispatcher

    def reconcile_source_index(
        self,
        session,
        scope,
        *,
        channel,
        source_id,
        revision,
        ingestion_connector,
        vertical_key=None,
        now=None,
        run_id=None,
    ):
        return self._require_question_bank().reconcile_source(
            session,
            scope,
            channel=channel,
            source_id=source_id,
            revision=revision,
            ingestion_connector=ingestion_connector,
            vertical_key=vertical_key,
            now=now,
            run_id=run_id,
        )

    def withdraw_source_index(
        self,
        session,
        scope,
        *,
        channel,
        source_id,
        revision,
        purpose,
        reason,
        ingestion_connector,
        vertical_key=None,
        withdraw_governance=True,
        run_id=None,
    ):
        return self._require_question_bank().withdraw_source(
            session,
            scope,
            channel=channel,
            source_id=source_id,
            revision=revision,
            purpose=purpose,
            reason=reason,
            ingestion_connector=ingestion_connector,
            vertical_key=vertical_key,
            withdraw_governance=withdraw_governance,
            run_id=run_id,
        )

    def replay_question_bank(
        self,
        session,
        scope,
        *,
        channel,
        source_id,
        revision,
        vertical_key=None,
        run_id=None,
    ):
        return self._require_question_bank().replay_source_change(
            session,
            scope,
            channel=channel,
            source_id=source_id,
            revision=revision,
            vertical_key=vertical_key,
            run_id=run_id,
        )

    def change_with_question_bank(
        self,
        session,
        scope,
        channel,
        expected_revision,
        action,
        *,
        vertical_key=None,
        run_id=None,
        **args,
    ):
        """在交易內完成導入命令，於交易外自動刷新該渠道既有題庫。"""
        from services.source_context import ragflow_sync as sync

        question_bank = self._require_question_bank()
        dispatcher = self._require_source_dispatcher()
        sync._require_session_command(session)
        sync._assert_session_connection_idle(session)
        with session.command(scope) as ctx:
            result = self.change(ctx, channel, expected_revision, action, **args)
        sync._assert_session_connection_idle(session)
        if action not in (
            "START", "SOURCE", "CONFIRM_VERTICAL", "SYNC_VERTICAL",
        ):
            return result
        targets = []
        seen_scopes = set()
        with session.command(scope) as ctx:
            ctx.require("MANAGER")
            rows = ctx.conn.execute(
                """SELECT source_id, revision, service_id, language, purpose, visibility
                   FROM ragflow_document_sync
                   WHERE tenant_id = %s AND channel = %s
                     AND (index_state IN ('INDEXED', 'WITHDRAW_PENDING', 'DELETED')
                          OR revoked_at IS NOT NULL)
                   ORDER BY revision DESC, source_id ASC""",
                (ctx.tenant, channel),
            ).fetchall()
            for row_source_id, row_revision, service_id, language, purpose, visibility in rows:
                scope_key = (service_id, language, purpose, visibility)
                if scope_key in seen_scopes:
                    continue
                seen_scopes.add(scope_key)
                targets.append((str(row_source_id), int(row_revision)))
        sync._assert_session_connection_idle(session)
        if vertical_key is None and run_id is None:
            refreshes = [
                dispatcher.replay_document_index_change(
                    session,
                    scope,
                    source_id=sid,
                    revision=rev,
                )
                for sid, rev in targets
            ]
        else:
            refreshes = [
                question_bank.replay_source_change(
                    session,
                    scope,
                    channel=channel,
                    source_id=sid,
                    revision=rev,
                    vertical_key=vertical_key,
                    run_id=run_id,
                )
                for sid, rev in targets
            ]
        return {**result, "question_bank_refresh": refreshes}

    def export_platform_promotion_proposal(self, ctx, channel, vertical_key):
        revision, progress, _ = _load(ctx, channel)
        if not revision or progress is None:
            raise ValueError("尚未建立導入紀錄")
        config = next((vc for vc in progress.vertical_configs if vc.name == vertical_key), None)
        if config is None:
            raise ValueError("找不到指定的自訂業態設定")
        return build_platform_promotion_proposal(config)

    def question_bank_projection(
        self,
        ctx,
        channel,
        *,
        service_id,
        language,
        vertical_key=None,
        purpose="POLICY",
        visibility="traveler_visible",
        thresholds=None,
        telemetry=None,
        instance_id=None,
        clock=None,
        topic_labels=None,
    ):
        from connectors.ragflow import SUPPORTED_CHANNELS
        from services.source_context import question_bank as qb
        from .question_bank import load_vertical_business

        if not isinstance(channel, str) or channel not in SUPPORTED_CHANNELS:
            raise ValueError(f"不支援的檢索渠道：{channel}")
        _text(service_id, language)
        business = load_vertical_business(
            ctx, channel=channel, vertical_key=vertical_key, topic_labels=topic_labels
        )
        bank_scope = qb.BankScope(
            channel=channel,
            service_id=service_id,
            language=language,
            purpose=purpose,
            visibility=visibility,
        )
        return qb.merchant_projection(
            ctx,
            bank_scope,
            thresholds=thresholds,
            telemetry=telemetry,
            instance_id=instance_id,
            clock=clock,
            business=business,
        )

    def resume(self, ctx, channel):
        revision, progress, data = _load(ctx, channel)
        if not revision:
            return dict(revision=0, milestone=Milestone.SCOPE, state="EMPTY")
        history = [dict(revision=rev, recorded_at=at.isoformat(), **detail)
                   for rev, at, detail in ctx.conn.execute("""SELECT revision,recorded_at,detail
                       FROM onboarding_revision WHERE tenant_id=%s AND channel=%s
                       AND action='REHEARSE' ORDER BY revision""", (ctx.tenant, channel))]
        return dict(revision=revision, rehearsal_history=history,
                    **_view(ctx, progress, data, self.connectors, self.authority))

    def change(self, ctx, channel, expected_revision, action, **args):
        revision, p, data = _load(ctx, channel)
        if type(expected_revision) is not int or expected_revision != revision:
            raise ValueError("導入版本已變更，請重新載入")
        detail = {}
        if action == "START" and not revision:
            services = tuple(args["services"])
            _names(services)
            unknown = [s for s in services if s not in BUILTIN_VERTICALS]
            if not unknown:
                p = Progress(Scope(ctx.tenant, ctx.tenant), services, tuple(args["work"]), channel)
            else:
                scope = Scope(ctx.tenant, ctx.tenant)
                description = args.get("description", "")
                if not isinstance(description, str):
                    raise ValueError("商家說明必須為文字")
                supplied_raw = args.get("vertical_configs", ())
                now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
                registry = _load_registered_sources(ctx, channel, self.connectors, self.source_resolver, now)
                if "sources" in args and args["sources"] is not None:
                    raw_sources = args["sources"]
                    if not isinstance(raw_sources, Sequence) or isinstance(raw_sources, (str, bytes, Mapping)):
                        raise ValueError("來源格式錯誤")
                    initial_sources = tuple(
                        _resolve_source_input(
                            ctx, channel, raw, registry=registry,
                            connectors=self.connectors, allowed_services=services,
                        )
                        for raw in raw_sources
                    )
                else:
                    initial_sources = tuple(
                        src for src in registry.values()
                        if src.vertical is None or src.vertical in services
                    )
                supplied_map = {}
                for raw_cfg in supplied_raw:
                    cfg = _parse_supplied_vertical_config(raw_cfg, scope)
                    if cfg.name in supplied_map:
                        raise ValueError("重複的業態設定")
                    if cfg.name not in unknown:
                        raise ValueError("業態設定未包含於服務範圍")
                    supplied_map[cfg.name] = cfg
                requested_work = tuple(args["work"]) if "work" in args and args["work"] is not None else None
                common_work = (
                    tuple(dict.fromkeys(f for f in requested_work if f in COMMON_FIELDS))
                    if requested_work is not None
                    else ("faq", "policy", "booking", "payment", "refund")
                )
                pending_saves = []
                custom_configs = []
                drafted_work = []
                for svc in unknown:
                    latest_ver, existing = _load_tenant_vertical(ctx, svc)
                    svc_sources = tuple(
                        src for src in initial_sources
                        if src.vertical is None or src.vertical == svc
                    )
                    if svc in supplied_map:
                        if existing is not None and existing.status == VerticalStatus.CONFIRMED:
                            raise ValueError("業態設定已確認，須從權威紀錄取回")
                        version_no = latest_ver + 1
                        cfg = normalize_supplied_vertical_draft(
                            supplied_map[svc],
                            scope=scope,
                            server_version=f"v{version_no}",
                            sources=svc_sources,
                            common_work=common_work,
                            existing=existing,
                            description=description,
                            drafter=self.vertical_drafter,
                        )
                        if existing is None or cfg != existing:
                            pending_saves.append((version_no, cfg))
                        custom_configs.append(cfg)
                        drafted_work.extend(cfg.clarification_fields)
                    elif existing is not None:
                        merged = (
                            incorporate_sources_into_draft(
                                existing,
                                svc_sources,
                                new_version=f"v{latest_ver + 1}",
                                description=description,
                                drafter=self.vertical_drafter,
                            )
                            if existing.status == VerticalStatus.DRAFT and (svc_sources or description.strip())
                            else None
                        )
                        if merged is not None:
                            pending_saves.append((latest_ver + 1, merged))
                            custom_configs.append(merged)
                            drafted_work.extend(merged.clarification_fields)
                        else:
                            custom_configs.append(existing)
                            drafted_work.extend(existing.clarification_fields)
                    else:
                        draft = draft_vertical_config(
                            scope=scope,
                            vertical_key=svc,
                            description=description,
                            sources=svc_sources,
                            version="v1",
                            drafter=self.vertical_drafter,
                            common_work=common_work,
                        )
                        pending_saves.append((1, draft.config))
                        custom_configs.append(draft.config)
                        drafted_work.extend(draft.merged_work)
                if requested_work is not None:
                    work = requested_work
                else:
                    work = tuple(dict.fromkeys(("faq", "policy", "booking", "payment", "refund", *drafted_work)))
                p = Progress(scope, services, work, channel, vertical_configs=tuple(custom_configs))
                for src in initial_sources:
                    if src.operations and not set(src.operations) <= (OPERATIONS.keys() | p.custom_live_fields):
                        raise ValueError("未知操作責任")
                    p = p.add_source(src)
                for version_no, cfg in pending_saves:
                    _save_tenant_vertical(ctx, version_no, cfg)
                detail = {
                    "vertical_drafts": {
                        vc.name: {
                            "version": vc.version,
                            "status": vc.status.value,
                            "capacity_model": vc.capacity_model,
                            "conflicts": [c.to_dict() for c in vc.conflicts],
                        }
                        for vc in custom_configs
                    }
                }
            data = dict(questions=[], policies={}, activations={}, visited=[])
        elif not p:
            raise ValueError("尚未選擇工作")
        elif action == "CONFIRM_VERTICAL":
            vertical_key = args["vertical"]
            current = next((vc for vc in p.vertical_configs if vc.name == vertical_key), None)
            if current is None:
                raise ValueError("找不到指定的自訂業態設定")
            latest_ver, latest_cfg = _load_tenant_vertical(ctx, vertical_key)
            if latest_cfg is None:
                raise ValueError("找不到指定的自訂業態設定")
            expected_vertical_version = args.get("expected_vertical_version")
            if expected_vertical_version is not None and (
                not isinstance(expected_vertical_version, str)
                or expected_vertical_version != current.version
                or expected_vertical_version != latest_cfg.version
            ):
                raise ValueError("業態設定版本已變更，請先同步最新業態設定")
            if current.version != latest_cfg.version or current != latest_cfg:
                raise ValueError("業態設定版本已變更，請先同步最新業態設定")
            next_ver = latest_ver + 1
            updated = current.confirm(
                f"v{next_ver}",
                capacity_model=args.get("capacity_model"),
                resolved_conflicts=args.get("resolved_conflicts", ()),
            )
            _save_tenant_vertical(ctx, next_ver, updated)
            p = p.update_vertical(updated)
            detail = dict(
                vertical=vertical_key,
                version=updated.version,
                status=updated.status.value,
                capacity_model=updated.capacity_model,
            )
        elif action == "SYNC_VERTICAL":
            vertical_key = args.get("vertical")
            if vertical_key is not None:
                target = next((vc for vc in p.vertical_configs if vc.name == vertical_key), None)
                if target is None:
                    raise ValueError("找不到指定的自訂業態設定")
                targets = [target]
            else:
                targets = list(p.vertical_configs)
            synced = {}
            for vc in targets:
                _, latest_cfg = _load_tenant_vertical(ctx, vc.name)
                if latest_cfg is None:
                    raise ValueError("找不到指定的自訂業態設定")
                if latest_cfg != vc:
                    p = p.update_vertical(latest_cfg, add_work=latest_cfg.clarification_fields)
                    synced[vc.name] = dict(
                        from_version=vc.version,
                        to_version=latest_cfg.version,
                        status=latest_cfg.status.value,
                    )
            detail = dict(synced=synced)
        elif action == "ADVANCE":
            data["visited"].append(p.milestone.value)
            p = p.advance()
        elif action == "SOURCE":
            now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
            registry = _load_registered_sources(ctx, channel, self.connectors, self.source_resolver, now)
            source = _resolve_source_input(
                ctx, channel, args["source"], registry=registry,
                connectors=self.connectors, allowed_services=p.services,
            )
            authoritative_drafts = []
            for vc in p.vertical_configs:
                latest_ver, latest_cfg = _load_tenant_vertical(ctx, vc.name)
                if latest_cfg is not None and latest_cfg.status == VerticalStatus.DRAFT:
                    authoritative_drafts.append((vc, latest_ver, latest_cfg))
            if source.vertical is not None:
                target_drafts = [item for item in authoritative_drafts if item[0].name == source.vertical]
            else:
                target_drafts = authoritative_drafts
            if source.operations:
                _account(ctx, channel, source.ref)
            old = next((s for s in p.sources if s.ref == source.ref), None)
            if old and source.state != ReadState.READ and old.operations:
                # 重試失敗不能移除既有責任，否則可能錯切至同步帳號。
                source = replace(source, operations=old.operations)
            pending_vertical_saves = []
            for vc, latest_ver, latest_cfg in target_drafts:
                updated = incorporate_source_into_draft(
                    latest_cfg, source, new_version=f"v{latest_ver + 1}"
                )
                if updated is not None:
                    pending_vertical_saves.append((latest_ver + 1, updated))
                    p = p.update_vertical(updated, add_work=updated.clarification_fields)
            if source.operations and not set(source.operations) <= (OPERATIONS.keys() | p.custom_live_fields):
                raise ValueError("未知操作責任")
            p = p.add_source(source)
            for version_no, updated in pending_vertical_saves:
                _save_tenant_vertical(ctx, version_no, updated)
            detail = dict(ref=source.ref, state=source.state)
        elif action == "UNDERSTAND":
            for field, service, predicate in args["questions"]:
                _text(service)
                if (service.strip() == "*" or field not in p.work or field in OPERATIONS
                        or field in p.custom_live_fields or predicate not in STATIC
                        or (field != "faq" and _PREDICATES.get(field) != predicate)):
                    raise ValueError("不適用的來源問題")
                question = [field, service, predicate]
                if question not in data["questions"]:
                    data["questions"].append(question)
        elif action == "SELECT":
            p = p.select_source(args["field"], args["account"])
            detail = dict(field=args["field"], account=args["account"])
        elif action == "CONFIRM":
            if args["field"] in OPERATIONS or args["field"] in p.live_fields:
                raise ValueError("操作能力不可由文字確認")
            p = p.confirm(args["field"], args["answer_ref"])
        elif action == "REHEARSE" and args.get("operation") == "faq":
            if "faq" not in p.work or args["predicate"] not in STATIC:
                raise ValueError("未選擇一般詢問或需即時查詢")
            now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
            question = Question(args["service"], channel, args["predicate"], "guest_terms", now)
            answer = lookup(ctx, question)
            p = p.rehearse(args["input_ref"])
            detail = dict(operation="faq", input_ref=args["input_ref"], mode="SIMULATION",
                          expected=answer.state, service=question.service, predicate=question.predicate,
                          references=[[c.source_id, c.revision] for c in answer.citations])
        elif action in ("POLICY", "WITHDRAW", "REHEARSE", "ENABLE", "PAUSE"):
            key = args["operation"]
            view = _view(ctx, p, data, self.connectors, self.authority)
            if key not in view["operations"]:
                raise ValueError("未選取此操作")
            row = view["operations"][key]
            detail = dict(operation=key, account=row["account"], mode="SIMULATION")
            if action == "POLICY":
                if "STALE_VERTICAL_CONFIG" in row.get("gaps", ()):
                    raise ValueError("業態設定版本已變更，請先同步最新業態設定")
                if "UNMAPPED_OPERATION" in row.get("gaps", ()):
                    raise ValueError("此操作尚未對應正式操作契約")
                if ("MISSING_VERTICAL_BINDING" in row.get("gaps", ())
                        or "WRONG_VERTICAL_BINDING" in row.get("gaps", ())):
                    raise ValueError("操作尚未明確綁定適用業態，請先指定來源業態")
                expiry = datetime.fromisoformat(args["expires_at"])
                if expiry.utcoffset() is None:
                    raise ValueError("政策期限須含時區")
                if not row["account"] or expiry <= ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]:
                    raise ValueError("缺少指定來源或政策已過期")
                row_v = row.get("vertical")
                row_vv = row.get("vertical_version")
                row_vs = row.get("vertical_scope")
                if (isinstance(row_v, str) and row_v.strip()
                        and isinstance(row_vv, str) and row_vv.strip()
                        and row_vs is None):
                    policy_binding = dict(vertical=row_v, vertical_version=row_vv)
                elif (row_v is None and row_vv is None
                      and is_valid_shared_vertical_scope(row_vs)
                      and row.get("field") in OPERATIONS
                      and row.get("field") not in TRANSACTION_FIELDS
                      and row.get("field") not in p.custom_live_fields):
                    policy_binding = dict(vertical_scope=dict(row_vs))
                else:
                    raise ValueError("操作缺少可驗證的業態適用範圍")
                data["policies"][key] = dict(
                    detail,
                    **policy_binding,
                    version=revision+1,
                    expires_at=expiry.isoformat(),
                )
                data["activations"].pop(key, None)
            elif action == "WITHDRAW":
                data["policies"][key] = {}
                data["activations"][key] = "PAUSED"
            elif action == "REHEARSE":
                p = p.rehearse(args["input_ref"])
                detail.update(input_ref=args["input_ref"], expected=row["next_step"] if row["gaps"] or row["state"] == "PAUSED"
                              else "SIMULATED_" + row["side_effect"], gaps=row["gaps"])
            elif action == "PAUSE":
                data["activations"][key] = "PAUSED"
            else:
                if row["gaps"]:
                    raise PermissionError(row["gaps"])
                item = {k: v for k, v in row.items() if k not in ("policy", "state")}
                item["next_step"] = "ENABLE"
                data["activations"][key] = dict(item=item, policy=row["policy"])
                detail.update(verification=row["verification"], policy=row["policy"])
        else:
            raise ValueError("未知導入命令或已建立")
        if action in ("SOURCE", "SELECT", "CONFIRM_VERTICAL", "SYNC_VERTICAL"):
            auth_verticals, stale_verticals = _load_vertical_authority(ctx, p)
            _prune_stale_bindings(
                p, data,
                authoritative_verticals=auth_verticals,
                stale_verticals=stale_verticals,
            )
        snapshot = dict(data, progress=p.snapshot())
        ctx.conn.execute("""INSERT INTO onboarding_revision
            (tenant_id,channel,revision,actor_id,action,detail,snapshot)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (ctx.tenant, channel, revision+1, ctx.actor, action, Jsonb(detail), Jsonb(snapshot)))
        return dict(revision=revision+1, detail=detail)
