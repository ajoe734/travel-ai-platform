"""接上 AuthorizationService 的 confirmation 查詢，不代替商家授權。"""
from typing import Any

from db.repository import approval_repository, fulfillment_repository
from services.authorization.policy import target_hash
from services.authorization.repository import ref
from services.fulfillment.service import _booking_snapshot


def booking_confirmation(conn: Any, voice: Any, *, tenant_id: str, session_id: str,
                         decision_id: str, evidence_ref: str) -> dict[str, Any] | None:
    """evidence_ref 是伺服器已產生的 turn_id。每次授權查詢重新讀取決策與可信證詞。"""
    decision = approval_repository.get_decision_request(conn, tenant_id=tenant_id, decision_id=decision_id)
    if (not decision or decision["decision_type"] != "BOOKING_QUOTE_APPROVAL"
            or decision["status"] not in {"PENDING", "APPROVED"}):
        return None
    payload = decision["display_payload"]
    proof = voice.verify_consent(
        conn, tenant_id=tenant_id, session_id=session_id, turn_id=evidence_ref,
        case_id=payload["case_id"], current_quote_id=payload["quote_id"],
    )
    if not proof or proof.get("decision_id") != decision_id:
        return None
    quote = fulfillment_repository.get_quote_snapshot(conn, tenant_id=tenant_id, quote_id=proof["quote_id"])
    digest = target_hash(_booking_snapshot(payload, decision_id))
    if (not quote or payload["quote"] != quote["content"]
            or payload["owner_revision"] != proof["owner_revision"]
            or type(payload.get("demand_revision")) is not int
            or payload["demand_revision"] != proof["demand_revision"]
            or payload["target_revision"] != proof["quote_revision"]
            or payload["target_id"] != proof["quote_id"]
            or payload["tenant_id"] != tenant_id or payload["subject"].get("actor_kind") != "CUSTOMER"
            or digest != payload["confirmation_target_hash"] or digest != proof["readback_hash"]):
        return None
    return dict(
        tenant_id=tenant_id, case_id=ref(tenant_id, proof["case_id"]), subject=payload["subject"],
        target_type=payload["target_type"], target_id=proof["quote_id"], target_revision=proof["quote_revision"],
        target_hash=digest, readback_hash=digest, purpose=payload["purpose"], method="VOICE_CONFIRMATION",
        confirmation_nonce_id=evidence_ref, evidence_ref=evidence_ref, utterance_ref=proof.get("utterance_ref") or proof["transcript_ref"],
        issued_at=proof["issued_at"], expires_at=proof["expires_at"], response=proof["response"],
    )
