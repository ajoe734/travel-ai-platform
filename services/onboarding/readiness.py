"""依工作逐項計算可用性。此模組不送出操作，也不簽發執行授權。"""
from dataclasses import asdict
from datetime import datetime

from connectors.types import ConnectorMode, SideEffect
from .progress import CapabilityObservation, ReadState
from .verticals import (
    BUILTIN_VERTICALS,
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


def _vertical_transaction_gaps(progress, field, descriptor=None):
    """自訂業態未完成容量模型對應、確認或衝突解決時，封鎖交易相關操作。"""
    custom = getattr(progress, "vertical_configs", ())
    if not custom:
        return []
    custom_live = getattr(progress, "custom_live_fields", frozenset())
    if field not in TRANSACTION_FIELDS and field not in custom_live:
        return []
    gaps = []
    for vc in custom:
        if vc.capacity_model not in SUPPORTED_CAPACITY_MODELS and "MISSING_CAPACITY_MODEL" not in gaps:
            gaps.append("MISSING_CAPACITY_MODEL")
        if vc.status != VerticalStatus.CONFIRMED and "UNCONFIRMED_VERTICAL_CONFIG" not in gaps:
            gaps.append("UNCONFIRMED_VERTICAL_CONFIG")
        if vc.conflicts and "UNRESOLVED_VERTICAL_CONFLICT" not in gaps:
            gaps.append("UNRESOLVED_VERTICAL_CONFLICT")
    if descriptor is not None and "MISSING_CAPACITY_MODEL" not in gaps:
        if field in ("payment", "refund"):
            if descriptor.inventory_model != "PAYMENT":
                gaps.append("WRONG_INVENTORY")
        else:
            allowed_models = set()
            for vc in custom:
                if vc.capacity_model in SUPPORTED_CAPACITY_MODELS:
                    allowed_models.add(vc.capacity_model)
                    if vc.capacity_model == "TICKET_RESERVATION" and field in ("issuance", "redemption"):
                        allowed_models.add("TICKET_USE")
            for service_name in progress.services:
                builtin = BUILTIN_VERTICALS.get(service_name)
                if builtin and builtin.capacity_model:
                    allowed_models.add(builtin.capacity_model)
                    if service_name == "lodging":
                        allowed_models.add("MULTI_ROOM_NIGHT")
                    elif service_name == "experience":
                        allowed_models.add("TIMESLOT_SHARED")
                    elif service_name == "ticket" and field in ("issuance", "redemption"):
                        allowed_models.add("TICKET_USE")
            if descriptor.inventory_model not in allowed_models:
                gaps.append("WRONG_INVENTORY")
    return gaps


def _vertical_next_step(vertical_gaps):
    if "MISSING_CAPACITY_MODEL" in vertical_gaps:
        return "MAP_CAPACITY_MODEL"
    if "UNRESOLVED_VERTICAL_CONFLICT" in vertical_gaps:
        return "RESOLVE_VERTICAL_CONFLICTS"
    if "UNCONFIRMED_VERTICAL_CONFIG" in vertical_gaps:
        return "CONFIRM_VERTICAL_CONFIG"
    return None


def _extend_unique(target, extra):
    for item in extra:
        if item not in target:
            target.append(item)


def inspect_unmapped_live_field(progress, field):
    """自訂即時／交易欄位尚未對應正式操作契約時，維持封鎖並列出缺件。"""
    if field not in progress.work or field in OPERATIONS:
        raise ValueError("此欄位不屬於未對應的即時操作")
    ref = progress.operation_source(field)
    gaps = list(_vertical_transaction_gaps(progress, field, None))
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
        scope=dict(tenant_id=progress.scope.tenant_id, store_id=progress.scope.merchant_id),
        mode="SIMULATION",
        gaps=gaps,
        next_step=next_step,
        policy=None,
        state="BLOCKED",
    )


def inspect_operation(progress, field, operation, connector, now):
    if field not in progress.work or operation not in OPERATIONS.get(field, ()):
        raise ValueError("操作不屬於此工作")
    ref = progress.operation_source(field)
    vertical_gaps = _vertical_transaction_gaps(progress, field, None)
    v_next_step = _vertical_next_step(vertical_gaps)
    # `Scope.merchant_id` is the onboarding store boundary.  Keep it in the
    # inspected value rather than letting a same-tenant account be silently
    # reused for another store when an offline result is later replayed.
    result = dict(field=field, operation=operation, account=ref,
                  scope=dict(tenant_id=progress.scope.tenant_id,
                             store_id=progress.scope.merchant_id),
                  mode="SIMULATION", gaps=[], next_step="ENABLE")
    if not ref:
        gaps = ["CONFLICT" if field in progress.conflicts else "NO_SOURCE"]
        _extend_unique(gaps, vertical_gaps)
        result.update(gaps=gaps,
                      next_step=v_next_step or ("SELECT_SOURCE" if field in progress.conflicts else "CONNECT"))
        return result
    source = next(s for s in progress.sources if s.ref == ref)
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
    _extend_unique(gaps, _vertical_transaction_gaps(progress, field, descriptor))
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
    """只在版本、帳號、證據和政策均相符時保留啟用狀態。"""
    row = dict(item, policy=policy, gaps=list(item["gaps"]))
    # Onboarding is an offline rehearsal only.  A receipt from it must never
    # become an activation token for a production account.
    if item.get("mode") != "SIMULATION" or item.get("environment") not in ("test", "sandbox"):
        row["gaps"].append("SIMULATION_ONLY")
    if not policy:
        row["gaps"].append("MISSING_POLICY")
        if not item["gaps"]:
            row["next_step"] = "SET_POLICY"
    if row["gaps"]:
        row["state"] = "BLOCKED"
    elif activation == "PAUSED":
        row.update(state="PAUSED", next_step="RESUME")
    elif activation == dict(item=item, policy=policy):
        row.update(state="ACTIVE_SIMULATION", next_step="PAUSE")
    else:
        row["state"] = "READY"
    return row
