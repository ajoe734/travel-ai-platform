"""可離線重跑的逐帳號能力檢查收據。

此模組只包裝 onboarding 的 ``inspect_operation``，不呼叫 connector 的
``ensure_capability`` 或任何業務操作；因此不能作為執行授權或正式環境啟用
入口。收據只保留穩定的去識別化 binding，供演練重跑與交回原能力清冊使用。
"""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json

from services.onboarding.readiness import inspect_operation


RECEIPT_VERSION = "capability-receipt/v1"


def _digest(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("receipt binding requires a nonblank identifier")
    return sha256(("travel-ai-capability-receipt/v1:" + value).encode()).hexdigest()


def _canonical(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _receipt_hash(receipt: dict) -> str:
    body = dict(receipt)
    body.pop("receipt_sha256", None)
    return sha256(_canonical(body).encode()).hexdigest()


def issue_capability_receipt(progress, field, operation, connector, now) -> dict:
    """Inspect once and serialize a deterministic, deidentified rehearsal result.

    ``inspect_operation`` remains the sole capability decision.  This function
    intentionally records all four independent gates even when one rejects.
    """
    item = inspect_operation(progress, field, operation, connector, now)
    scope = item["scope"]
    receipt = {
        "receipt_version": RECEIPT_VERSION,
        "mode": "SIMULATION",
        "binding": {
            "tenant": _digest(scope["tenant_id"]),
            "store": _digest(scope["store_id"]),
            "source_account": _digest(item["account"]) if item["account"] else None,
            "source_version": item.get("source_version"),
            "operation": item["operation"],
            "environment": item.get("environment"),
        },
        "field": item["field"],
        "contract_version": item.get("contract_version"),
        "side_effect": item.get("side_effect"),
        "capability": item.get("capability"),
        "gaps": list(item["gaps"]),
        "next_step": item["next_step"],
        "evidence": None,
    }
    verification = item.get("verification")
    if verification:
        receipt["evidence"] = {
            "source": _digest(verification["sandbox_evidence"]),
            "checked_at": verification["checked_at"],
            "api_product_version": verification["api_product_version"],
        }
    receipt["receipt_sha256"] = _receipt_hash(receipt)
    return receipt


def replay_capability_receipt(receipt, progress, field, operation, connector, now) -> dict:
    """Repeat the same offline inspection and reject a changed binding/result."""
    if not isinstance(receipt, dict) or receipt.get("receipt_version") != RECEIPT_VERSION:
        raise ValueError("unknown capability receipt")
    if receipt.get("mode") != "SIMULATION" or receipt.get("receipt_sha256") != _receipt_hash(receipt):
        raise ValueError("invalid simulation receipt")
    replay = issue_capability_receipt(progress, field, operation, connector, now)
    if replay["binding"] != receipt.get("binding"):
        raise PermissionError("capability receipt scope binding changed")
    if replay != receipt:
        raise ValueError("capability receipt is no longer current")
    return deepcopy(replay)
