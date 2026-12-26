"""依工作逐項計算可用性。此模組不送出操作，也不簽發執行授權。"""
from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime

from connectors.types import ConnectorMode, SideEffect
from .progress import CapabilityObservation, ReadState
from .verticals import (
    BUILTIN_VERTICALS,
    COMMON_FIELDS,
    SUPPORTED_CAPACITY_MODELS,
    TRANSACTION_FIELDS,
    VerticalStatus,
)

# 工作欄位決定唯一操作路徑，同一路徑的讀、寫、查核仍分開驗證。
OPERATIONS = {
    "room_availability": ("availability.read",),
    "booking": ("booking.create", "booking.lookup"),
    "payment": ("payment.capture", "payment.capture.lookup"),
    "refund": ("refund.create", "refund.create.lookup"),
    "quote": ("quote.read",),
    "supplier_confirmation": ("supplier.request", "supplier.request.lookup"),
    "issuance": ("ticket.issue", "ticket.issue.lookup"),
    "redemption": ("ticket.redeem", "ticket.redeem.lookup"),
    "dispatch": ("transport.reserve", "transport.reserve.lookup"),
    "phone": tuple(f"{medium}.{action}" for medium in ("telephone", "web_voice", "audio_message")
                   for action in ("read", "send", "send.lookup", "transfer", "transfer.lookup")),
    "channel": tuple("text_message." + action for action in ("read", "send", "send.lookup")),
}


# Attribute absence is the sole legacy connector shape: it means the account
# contract predates an independently verified store binding.  ``None``, empty
# text, and values of another type instead mean a connector did provide the
# field but failed to provide a usable binding, so they must fail closed.
_NO_STORE_BINDING_ATTRIBUTE = object()


def _vertical_allowed_models(service_name, config_by_name, field):
    allowed = set()
    cfg = config_by_name.get(service_name)
    if cfg is None or cfg.capacity_model not in SUPPORTED_CAPACITY_MODELS:
        return allowed
    allowed.add(cfg.capacity_model)
    if service_name == "lodging":
        allowed.add("MULTI_ROOM_NIGHT")
    elif service_name == "experience":
        allowed.add("TIMESLOT_SHARED")
    elif cfg.capacity_model == "TICKET_RESERVATION" and field in ("issuance", "redemption"):
        allowed.add("TICKET_USE")
    return allowed


def _resolve_target_vertical(progress, field, *, source=None, vertical=None, authoritative_verticals=None):
    if vertical is not None and (not isinstance(vertical, str) or vertical not in progress.services):
        raise ValueError("指定業態不屬於此工作")
    config_by_name = {
        svc: BUILTIN_VERTICALS[svc] for svc in progress.services if svc in BUILTIN_VERTICALS
    }
    for vc in getattr(progress, "vertical_configs", ()):
        config_by_name[vc.name] = vc
    if authoritative_verticals:
        for svc, vc in authoritative_verticals.items():
            if svc in progress.services:
                config_by_name[svc] = vc
    if field in COMMON_FIELDS:
        candidates = tuple(progress.services)
    else:
        matched = tuple(
            svc for svc in progress.services
            if svc in config_by_name and field in config_by_name[svc].clarification_fields
        )
        candidates = matched if matched else tuple(progress.services)
    source_vertical = getattr(source, "vertical", None)
    if source_vertical is not None and vertical is not None and source_vertical != vertical:
        return None, candidates, ["WRONG_VERTICAL_BINDING"], config_by_name
    explicit = vertical if vertical is not None else source_vertical
    if explicit is not None:
        if explicit not in candidates:
            return None, candidates, ["WRONG_VERTICAL_BINDING"], config_by_name
        return explicit, (explicit,), [], config_by_name
    if len(candidates) == 1:
        return candidates[0], candidates, [], config_by_name
    return None, candidates, [], config_by_name


def is_valid_shared_vertical_scope(scope) -> bool:
    """驗證多業態共用客服的適用範圍映射（至少兩個有效業態及對應版本）。"""
    if not isinstance(scope, Mapping) or len(scope) < 2:
        return False
    for svc, ver in scope.items():
        if (not isinstance(svc, str) or not svc.strip() or svc.strip() != svc or svc == "*"
                or not isinstance(ver, str) or not ver.strip() or ver.strip() != ver):
            return False
    return True


def is_shared_cs_item(item) -> bool:
    """判斷操作檢核項目是否為合法的多業態共用非交易客服操作。"""
    return (
        isinstance(item, Mapping)
        and item.get("field") in OPERATIONS
        and item.get("field") not in TRANSACTION_FIELDS
        and item.get("vertical") is None
        and item.get("vertical_version") is None
        and is_valid_shared_vertical_scope(item.get("vertical_scope"))
    )


def resolve_operation_vertical_scope(
    progress, field, *, source=None, vertical=None, authoritative_verticals=None
):
    """回傳 (vertical, vertical_version, vertical_scope)。

    單一業態操作回傳 (v, vv, None)；多業態共用的非交易客服操作回傳
    (None, None, {svc: version, ...})；歧義交易操作或綁定衝突回傳 (None, None, None)。
    """
    target, candidates, binding_gaps, config_by_name = _resolve_target_vertical(
        progress, field, source=source, vertical=vertical,
        authoritative_verticals=authoritative_verticals,
    )
    if binding_gaps:
        return None, None, None
    if target is not None:
        cfg = config_by_name.get(target)
        return target, (cfg.version if cfg is not None else None), None
    custom_live = set(getattr(progress, "custom_live_fields", frozenset()))
    if authoritative_verticals:
        for svc, vc in authoritative_verticals.items():
            if svc in progress.services:
                custom_live.update(vc.live_fields)
    if (field in OPERATIONS and field not in TRANSACTION_FIELDS
            and field not in custom_live and len(candidates) >= 2):
        scope = {}
        for svc in sorted(candidates):
            cfg = config_by_name.get(svc)
            if (cfg is None or not isinstance(cfg.version, str)
                    or not cfg.version.strip() or cfg.version.strip() != cfg.version):
                return None, None, None
            scope[svc] = cfg.version
        return None, None, scope
    return None, None, None


def resolve_operation_vertical(progress, field, *, source=None, vertical=None, authoritative_verticals=None):
    """回傳操作目前唯一對應的業態與設定版本；未唯一對應時回傳 (None, None)。"""
    target, _, _, config_by_name = _resolve_target_vertical(
        progress, field, source=source, vertical=vertical,
        authoritative_verticals=authoritative_verticals,
    )
    if target is None:
        return None, None
    cfg = config_by_name.get(target)
    return target, (cfg.version if cfg is not None else None)


def _vertical_transaction_gaps(
    progress,
    field,
    descriptor=None,
    *,
    source=None,
    vertical=None,
    authoritative_verticals=None,
    stale_verticals=None,
):
    """自訂業態未完成容量模型對應、確認、衝突解決、過期未同步或混合業態綁定時，封鎖交易相關操作。"""
    target, candidates, binding_gaps, config_by_name = _resolve_target_vertical(
        progress, field, source=source, vertical=vertical,
        authoritative_verticals=authoritative_verticals,
    )
    stale_gaps = (
        ["STALE_VERTICAL_CONFIG"]
        if (stale_verticals and any(svc in stale_verticals for svc in candidates))
        else []
    )
    custom_live = set(getattr(progress, "custom_live_fields", frozenset()))
    if authoritative_verticals:
        for svc, vc in authoritative_verticals.items():
            if svc in progress.services:
                custom_live.update(vc.live_fields)
    if field not in TRANSACTION_FIELDS and field not in custom_live:
        gaps = []
        _extend_unique(gaps, stale_gaps)
        _extend_unique(gaps, binding_gaps)
        return gaps
    custom = getattr(progress, "vertical_configs", ())
    if (not custom and not authoritative_verticals and not stale_verticals
            and vertical is None and getattr(source, "vertical", None) is None
            and target is not None):
        return []
    gaps = []
    _extend_unique(gaps, stale_gaps)
    _extend_unique(gaps, binding_gaps)
    for svc in candidates:
        vc = config_by_name.get(svc)
        if vc is None or vc.is_builtin:
            continue
        if vc.capacity_model not in SUPPORTED_CAPACITY_MODELS and "MISSING_CAPACITY_MODEL" not in gaps:
            gaps.append("MISSING_CAPACITY_MODEL")
        if vc.status != VerticalStatus.CONFIRMED and "UNCONFIRMED_VERTICAL_CONFIG" not in gaps:
            gaps.append("UNCONFIRMED_VERTICAL_CONFIG")
        if vc.conflicts and "UNRESOLVED_VERTICAL_CONFLICT" not in gaps:
            gaps.append("UNRESOLVED_VERTICAL_CONFLICT")
    if target is None and "WRONG_VERTICAL_BINDING" not in gaps:
        gaps.append("MISSING_VERTICAL_BINDING")
    if descriptor is not None:
        if field in ("payment", "refund"):
            if "MISSING_CAPACITY_MODEL" not in gaps and descriptor.inventory_model != "PAYMENT":
                gaps.append("WRONG_INVENTORY")
        elif target is not None:
            if "MISSING_CAPACITY_MODEL" not in gaps:
                allowed = _vertical_allowed_models(target, config_by_name, field)
                if descriptor.inventory_model not in allowed:
                    gaps.append("WRONG_INVENTORY")
        elif "MISSING_CAPACITY_MODEL" not in gaps:
            union_allowed = set().union(*(_vertical_allowed_models(svc, config_by_name, field) for svc in candidates))
            if descriptor.inventory_model not in union_allowed:
                gaps.append("WRONG_INVENTORY")
    return gaps


def _vertical_next_step(vertical_gaps):
    if "STALE_VERTICAL_CONFIG" in vertical_gaps:
        return "SYNC_VERTICAL"
    if "MISSING_CAPACITY_MODEL" in vertical_gaps:
        return "MAP_CAPACITY_MODEL"
    if "UNRESOLVED_VERTICAL_CONFLICT" in vertical_gaps:
        return "RESOLVE_VERTICAL_CONFLICTS"
    if "UNCONFIRMED_VERTICAL_CONFIG" in vertical_gaps:
        return "CONFIRM_VERTICAL_CONFIG"
    if "WRONG_VERTICAL_BINDING" in vertical_gaps or "MISSING_VERTICAL_BINDING" in vertical_gaps:
        return "BIND_VERTICAL_SERVICE"
    return None


def _extend_unique(target, extra):
    for item in extra:
        if item not in target:
            target.append(item)


def inspect_unmapped_live_field(
    progress,
    field,
    *,
    vertical=None,
    authoritative_verticals=None,
    stale_verticals=None,
):
    """自訂即時／交易欄位尚未對應正式操作契約時，維持封鎖並列出缺件。"""
    if field not in progress.work or field in OPERATIONS:
        raise ValueError("此欄位不屬於未對應的即時操作")
    ref = progress.operation_source(field)
    source = next((s for s in progress.sources if s.ref == ref), None) if ref else None
    target_vertical, target_vertical_version = resolve_operation_vertical(
        progress, field, source=source, vertical=vertical,
        authoritative_verticals=authoritative_verticals,
    )
    gaps = list(_vertical_transaction_gaps(
        progress, field, None, source=source, vertical=vertical,
        authoritative_verticals=authoritative_verticals,
        stale_verticals=stale_verticals,
    ))
    _extend_unique(gaps, ["UNMAPPED_OPERATION"])
    if not ref:
        _extend_unique(gaps, ["CONFLICT" if field in progress.conflicts else "NO_SOURCE"])
    next_step = _vertical_next_step(gaps) or (
        "SELECT_SOURCE" if field in progress.conflicts else "MAP_OPERATION_CONTRACT"
    )
    return dict(
        field=field,
        operation=field,
        account=ref,
        vertical=target_vertical,
        vertical_version=target_vertical_version,
        scope=dict(tenant_id=progress.scope.tenant_id, store_id=progress.scope.merchant_id),
        mode="SIMULATION",
        gaps=gaps,
        next_step=next_step,
        policy=None,
        state="BLOCKED",
    )


def inspect_operation(
    progress,
    field,
    operation,
    connector,
    now,
    *,
    vertical=None,
    authoritative_verticals=None,
    stale_verticals=None,
):
    if field not in progress.work or operation not in OPERATIONS.get(field, ()):
        raise ValueError("操作不屬於此工作")
    ref = progress.operation_source(field)
    source = next((s for s in progress.sources if s.ref == ref), None) if ref else None
    target_vertical, target_vertical_version, shared_vertical_scope = resolve_operation_vertical_scope(
        progress, field, source=source, vertical=vertical,
        authoritative_verticals=authoritative_verticals,
    )
    vertical_gaps = _vertical_transaction_gaps(
        progress, field, None, source=source, vertical=vertical,
        authoritative_verticals=authoritative_verticals,
        stale_verticals=stale_verticals,
    )
    v_next_step = _vertical_next_step(vertical_gaps)
    # `Scope.merchant_id` is the onboarding store boundary.  Keep it in the
    # inspected value rather than letting a same-tenant account be silently
    # reused for another store when an offline result is later replayed.
    result = dict(field=field, operation=operation, account=ref,
                  vertical=target_vertical, vertical_version=target_vertical_version,
                  scope=dict(tenant_id=progress.scope.tenant_id,
                             store_id=progress.scope.merchant_id),
                  mode="SIMULATION", gaps=[], next_step="ENABLE")
    if shared_vertical_scope is not None:
        result["vertical_scope"] = dict(shared_vertical_scope)
    if not ref:
        gaps = ["CONFLICT" if field in progress.conflicts else "NO_SOURCE"]
        _extend_unique(gaps, vertical_gaps)
        result.update(gaps=gaps,
                      next_step=v_next_step or ("SELECT_SOURCE" if field in progress.conflicts else "CONNECT"))
        return result
    result["source_version"] = source.version
    gaps = result["gaps"]
    provider_status = getattr(connector, "provider_status", None)
    provider_disabled_reason = None
    if callable(provider_status):
        status = provider_status(progress.scope.tenant_id, progress.scope.merchant_id)
        result["provider"] = {
            "provider_id": status["provider_id"],
            "selected": status["selected"],
            "disabled_reason": status["disabled_reason"],
        }
        provider_disabled_reason = status["disabled_reason"]
        if provider_disabled_reason:
            gaps.append(provider_disabled_reason)
    if source.state != ReadState.READ:
        gaps.append(source.state.value)
    account = getattr(connector, "account", None)
    if not account:
        gaps.append("UNVERIFIED")
        _extend_unique(gaps, vertical_gaps)
        result["next_step"] = v_next_step or "VERIFY_ACCOUNT"
        return result
    if (account.tenant_id, account.account_id) != (progress.scope.tenant_id, ref):
        raise PermissionError("帳號歸屬不符")
    # Source.scope only identifies the onboarding snapshot and is constrained
    # to progress.scope; it cannot prove this external account was connected
    # for that store.  A connector must expose an independently verified
    # account store binding.  Do not manufacture it from tenant/account:
    # 0014 has no provider-account store field.  The legacy tenant-as-store
    # shape remains compatible only while the connector has no independent
    # store binding.  Once it supplies one, it is authoritative even when the
    # requested store happens to have the same identifier as the tenant.
    store_binding_gap = False
    account_store_id = getattr(account, "store_id", _NO_STORE_BINDING_ATTRIBUTE)
    if account_store_id is _NO_STORE_BINDING_ATTRIBUTE:
        # An old account shape without this field can only use the historic
        # tenant-as-store compatibility path.  Multi-store scope still needs
        # an independently verified binding.
        if progress.scope.merchant_id != progress.scope.tenant_id:
            gaps.append("MISSING_STORE_BINDING")
            store_binding_gap = True
    elif not isinstance(account_store_id, str) or not account_store_id.strip():
        gaps.append("MISSING_STORE_BINDING")
        store_binding_gap = True
    elif account_store_id != progress.scope.merchant_id:
        gaps.append("WRONG_STORE_BINDING")
        store_binding_gap = True
    descriptor = connector.describe_capability(operation)
    observation = CapabilityObservation.observe(descriptor)
    result.update(capability=asdict(observation), contract_version=account.contract_version,
                  environment=account.environment, side_effect=descriptor.side_effect.value)
    gaps.extend(observation.gaps)
    expected = SideEffect.READ if operation.endswith((".read", ".lookup")) else SideEffect.WRITE
    if (descriptor.capability_key != operation or descriptor.side_effect != expected
            or descriptor.mode == ConnectorMode.MANUAL):
        gaps.append("WRONG_OPERATION")
    if field == "room_availability" and descriptor.inventory_model != "ROOM_NIGHT":
        gaps.append("WRONG_INVENTORY")
    _extend_unique(
        gaps,
        _vertical_transaction_gaps(
            progress, field, descriptor, source=source, vertical=vertical,
            authoritative_verticals=authoritative_verticals,
            stale_verticals=stale_verticals,
        ),
    )
    v_next_step = _vertical_next_step(gaps)
    proof = descriptor.verification
    if (not proof or account.environment not in ("test", "sandbox")
            or proof.production_enabled or not (proof.sandbox_evidence or "").strip()
            or (proof.account_id, proof.environment, proof.api_product_version, proof.checked_at)
            != (ref, account.environment, account.api_product_version, account.checked_at)
            or datetime.fromisoformat(proof.checked_at) > now):
        gaps.append("UNVERIFIED")
    else:
        result["verification"] = asdict(proof)
    if store_binding_gap:
        result["next_step"] = "VERIFY_STORE"
    elif provider_disabled_reason:
        result["next_step"] = ("SELECT_PROVIDER" if not result["provider"]["selected"]
                               else "INJECT_OFFICIAL_ADAPTER")
    elif v_next_step:
        result["next_step"] = v_next_step
    elif gaps:
        result["next_step"] = ("AUTHORIZE" if any(g.startswith(("AUTHORIZATION_", "CONSENT_"))
                               or g == "MISSING_AUTHORIZATION" for g in gaps) else "USE_DESIGNATED_SOURCE")
    return result


def evaluate(item, policy, activation):
    """只在版本、帳號、業態、證據和政策均相符時保留啟用狀態。"""
    effective_policy = policy
    if isinstance(policy, Mapping):
        has_v = "vertical" in policy
        has_vv = "vertical_version" in policy
        has_vs = "vertical_scope" in policy
        item_v = item.get("vertical")
        item_vv = item.get("vertical_version")
        item_vs = item.get("vertical_scope")
        if has_vs and (has_v or has_vv):
            effective_policy = None
        elif has_vs:
            policy_vs = policy.get("vertical_scope")
            if (not is_shared_cs_item(item)
                    or not is_valid_shared_vertical_scope(policy_vs)
                    or dict(policy_vs) != dict(item_vs)):
                effective_policy = None
        elif has_v or has_vv:
            if (not has_v or not has_vv
                    or item_vs is not None
                    or not isinstance(item_v, str) or not item_v.strip()
                    or not isinstance(item_vv, str) or not item_vv.strip()
                    or policy.get("vertical") != item_v
                    or policy.get("vertical_version") != item_vv):
                effective_policy = None
        elif "grant" in policy:
            is_builtin_target = (
                item_vs is None
                and isinstance(item_v, str)
                and item_v in BUILTIN_VERTICALS
                and item_vv == BUILTIN_VERTICALS[item_v].version
            )
            if not is_builtin_target:
                effective_policy = None
    row = dict(item, policy=effective_policy, gaps=list(item["gaps"]))
    # Onboarding is an offline rehearsal only.  A receipt from it must never
    # become an activation token for a production account.
    if item.get("mode") != "SIMULATION" or item.get("environment") not in ("test", "sandbox"):
        row["gaps"].append("SIMULATION_ONLY")
    if not effective_policy:
        row["gaps"].append("MISSING_POLICY")
        if not item["gaps"]:
            row["next_step"] = "SET_POLICY"
    if row["gaps"]:
        row["state"] = "BLOCKED"
    elif activation == "PAUSED":
        row.update(state="PAUSED", next_step="RESUME")
    elif activation == dict(item=item, policy=effective_policy):
        row.update(state="ACTIVE_SIMULATION", next_step="PAUSE")
    else:
        row["state"] = "READY"
    return row
