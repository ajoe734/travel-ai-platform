"""依工作逐項計算可用性。此模組不送出操作，也不簽發執行授權。"""
from dataclasses import asdict
from datetime import datetime

from connectors.types import ConnectorMode, SideEffect
from .progress import CapabilityObservation, ReadState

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


def inspect_operation(progress, field, operation, connector, now):
    if field not in progress.work or operation not in OPERATIONS.get(field, ()):
        raise ValueError("操作不屬於此工作")
    ref = progress.operation_source(field)
    # `Scope.merchant_id` is the onboarding store boundary.  Keep it in the
    # inspected value rather than letting a same-tenant account be silently
    # reused for another store when an offline result is later replayed.
    result = dict(field=field, operation=operation, account=ref,
                  scope=dict(tenant_id=progress.scope.tenant_id,
                             store_id=progress.scope.merchant_id),
                  mode="SIMULATION", gaps=[], next_step="ENABLE")
    if not ref:
        result.update(gaps=["CONFLICT" if field in progress.conflicts else "NO_SOURCE"],
                      next_step="SELECT_SOURCE" if field in progress.conflicts else "CONNECT")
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
        result["next_step"] = "VERIFY_ACCOUNT"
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
