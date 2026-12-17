"""可信確認服務的證詞與電話同意判定。一般覆誦不會產生證詞。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from connectors.idempotency import request_hash

from .validation import confirmed_fields_are_valid


@dataclass(frozen=True)
class Attestation:
    """由受信任的本地驗證器查回，禁止從工具參數直接反序列化。"""

    tenant_id: str
    case_id: str
    session_id: str
    turn_no: int
    demand_revision: int
    owner_revision: int
    target_hash: str
    replay_ref: str
    transcript_ref: str
    response: str
    confidence: float
    expires_at: datetime


# 以租戶及回應事件查驗既有證詞，不能用待驗報價生成證詞。
Verifier = Callable[[str, str], Attestation | None]


def quote_target(quote: dict[str, Any]) -> str:
    """涵蓋不可變快照的內容、來源、版本、金額單位及截止時間。"""
    return request_hash({
        "tenant_id": quote["tenant_id"], "case_id": quote["case_id"],
        "quote_id": quote["id"], "content_hash": request_hash(quote["content"]),
        "amount": quote["total_amount_minor_units"], "currency": quote["total_currency"],
        "scale": quote["total_currency_scale_ref"],
        "expires_at": quote["expires_at"].astimezone(timezone.utc).isoformat(),
    })


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _future(value: object, now: datetime) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None and now < value


def consent_evidence(
    *, proof: Attestation | None, quote: dict[str, Any] | None,
    session: dict[str, Any], case: dict[str, Any], turn: dict[str, Any],
    now: datetime, minimum_confidence: float,
) -> dict[str, Any] | None:
    """寫入與執行前重驗共用，缺少任一必要事實即無同意。"""
    if not isinstance(proof, Attestation) or not quote:
        return None
    fields = turn["confirmed_fields"]
    content = quote["content"]
    if (
        session["status"] != "ACTIVE" or turn["status"] != "CONFIRMED"
        or not confirmed_fields_are_valid(fields) or not isinstance(content, dict)
        or not _text(proof.replay_ref) or not _text(proof.transcript_ref)
        or proof.transcript_ref != turn["transcript_ref"]
        or proof.response != "EXPLICIT_ACCEPT"
        or type(proof.confidence) not in (float, int)
        or not 0 < minimum_confidence <= proof.confidence <= 1
        or not _future(proof.expires_at, now) or not _future(quote["expires_at"], now)
    ):
        return None
    if not (
        proof.tenant_id == session["tenant_id"] == case["tenant_id"] == turn["tenant_id"] == quote["tenant_id"]
        and proof.case_id == session["case_id"] == case["id"] == quote["case_id"]
        and proof.session_id == session["id"] == turn["session_id"]
        and proof.turn_no == turn["turn_no"]
        and proof.demand_revision == turn["demand_revision"] == case["demand_revision"]
        == content.get("demand_revision")
        and proof.owner_revision == case["owner_revision"] == session["case_owner_revision"]
    ):
        return None
    if (
        any(type(n) is not int for n in (proof.turn_no, proof.demand_revision, proof.owner_revision,
                                         content.get("demand_revision"), content.get("party_size")))
        or type(content.get("quote_revision")) is not int or content["quote_revision"] < 1
        or not all(_text(content.get(k)) for k in ("offer", "service_version", "source_ref", "terms"))
        or not _text(quote["total_currency_scale_ref"])
        or any(content.get(k) != fields[k] for k in ("service_date", "timezone", "party_size"))
        or str(fields["amount_minor_units"]) != quote["total_amount_minor_units"]
        or fields["currency"] != quote["total_currency"]
        or quote["content_hash"] != request_hash(content)
        or proof.target_hash != quote_target(quote)
    ):
        return None
    return {
        "tenant_id": proof.tenant_id, "case_id": proof.case_id, "session_id": proof.session_id,
        "turn_id": turn["id"], "turn_no": proof.turn_no, "demand_revision": proof.demand_revision,
        "owner_revision": proof.owner_revision, "quote_id": quote["id"],
        "quote_revision": content["quote_revision"], "target_hash": proof.target_hash,
        "replay_ref": proof.replay_ref, "transcript_ref": proof.transcript_ref,
        "confidence": proof.confidence, "response": proof.response,
        "expires_at": min(proof.expires_at, quote["expires_at"]).astimezone(timezone.utc).isoformat(),
    }
