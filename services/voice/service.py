"""Commands implementing the durable boundaries of SA UC-03/UC-04.

All methods are called inside the caller's tenant transaction.  Provider I/O
is outside this module. Native telephone transports require a trusted Thread
binding. Transport identifiers alone never establish a carrier connection.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Callable

from db.repository import case_repository, fulfillment_repository, outbox_inbox_repository, voice_repository
from db.repository.voice_repository import playback_allowed

from .continuation import continuation
from .consent import Verifier, consent_evidence
from .errors import (PaymentHandoffOwnershipRejected, ResumeChallengeRejected,
                     TransferDestinationRejected, UnsafePaymentHandoff,
                     VoiceSessionNotFound, VoiceStateConflict)
from .media import TEXT, MediaPolicy, PolicyLookup, policy_for
from .query_progress import apply_progress
from .transfer_followup import GrantLookup, retain_followup, utc_now
from .validation import confirmed_fields_are_valid, payment_link_is_safe
from .thread_binding import TrustedVoiceBinding, bind_voice_session
from .gateway_receipt import (OperationReceiptReader, TrustedGatewayReceiptBinding,
                              project_gateway_receipt)


def _id() -> str:
    return str(uuid.uuid4())


class VoiceService:
    def __init__(self, *, clock: Callable[[], datetime] | None = None,
                 transfer_destinations: set[str] | None = None,
                 on_duty: Callable[[str, str], bool] | None = None,
                 contact_grant_lookup: GrantLookup | None = None,
                 media_policy_lookup: PolicyLookup | None = None,
                 consent_verifier: Verifier | None = None, minimum_confidence: float = 1.0) -> None:
        if type(minimum_confidence) not in (int, float) or not 0 < minimum_confidence <= 1:
            raise ValueError("invalid confidence threshold")
        self._clock = clock if clock is not None else utc_now
        self._media_policy = media_policy_lookup
        self._on_duty = on_duty
        self._contact_grant_lookup = contact_grant_lookup
        self._verifier = consent_verifier
        self._minimum_confidence = minimum_confidence
        self.transfer_destinations = transfer_destinations or set()

    def create_session(self, conn: Any, *, tenant_id: str, case_id: str, transport: str, provider_session_ref: str, recording_policy: dict[str, Any], recording_notice_given: bool) -> dict[str, Any]:
        self._validate_transport(transport)
        return self._create_session(
            conn, tenant_id=tenant_id, case_id=case_id, transport=transport,
            provider_session_ref=provider_session_ref, recording_policy=recording_policy,
            recording_notice_given=recording_notice_given,
        )

    def _create_session(
            self, conn: Any, *, tenant_id: str, case_id: str, transport: str,
            provider_session_ref: str, recording_policy: dict[str, Any],
            recording_notice_given: bool,
    ) -> dict[str, Any]:
        """共用已驗證傳輸類型的寫入路徑，保留案件和即時媒體政策檢查。"""
        case = case_repository.get_case(conn, tenant_id=tenant_id, case_id=case_id)
        if not case:
            raise VoiceSessionNotFound("case not found")
        self._require_live(tenant_id, case["id"])
        return voice_repository.create_session(conn, tenant_id=tenant_id, session_id=_id(), case_id=case_id, transport=transport, provider_session_ref=provider_session_ref, recording_policy=recording_policy, recording_status="NOTICE_GIVEN" if recording_notice_given is True else "NOT_REQUESTED", case_owner_revision=case["owner_revision"])

    @staticmethod
    def _validate_transport(transport: str, *, thread_bound: bool = False) -> None:
        if thread_bound and transport in {"SIP_TRUNK", "PBX_ARI_EXTERNAL_MEDIA"}:
            return
        if transport not in {"WEBRTC", "SIP_TEST"}:
            raise ValueError("expected WEBRTC, SIP_TEST or a Thread-bound SIP_TRUNK or PBX_ARI_EXTERNAL_MEDIA")

    def create_thread_bound_session(
            self, conn: Any, *, binding: TrustedVoiceBinding, transport: str,
            provider_session_ref: str, recording_policy: dict[str, Any],
            recording_notice_given: bool,
    ) -> dict[str, Any]:
        """建立或重播可信 Voice gateway 已解析的 Thread/Case 綁定。

        Gateway 必須先完成渠道帳號與路由解析，才可組出 ``binding``；這裡不
        接受電話號碼、顯示名稱或模型輸出的 tenant/case。先取得既有 Thread
        advisory lock，再在同一 PostgreSQL transaction 依序建立 VoiceSession 和
        ChannelSession。重送回傳原 VoiceSession，不會建立第二筆 Case 或交易。
        """
        with conn.transaction():
            return bind_voice_session(
                conn, voice_service=self, binding=binding, transport=transport,
                provider_session_ref=provider_session_ref,
                recording_policy=recording_policy,
                recording_notice_given=recording_notice_given,
            )

    def project_gateway_receipt(
            self, conn: Any, *, gateway: OperationReceiptReader,
            binding: TrustedGatewayReceiptBinding, operation_ref: str, task_id: str,
    ) -> dict[str, Any]:
        """將 gateway 已驗證的原操作收據投影回既有 Thread，不派送交易。"""
        return project_gateway_receipt(
            conn, gateway=gateway, binding=binding, operation_ref=operation_ref,
            task_id=task_id,
        )

    def _require_live(self, tenant_id: str, case_id: str) -> MediaPolicy:
        policy = policy_for(self._media_policy, tenant_id, case_id)
        if not policy.live:
            raise VoiceStateConflict("live voice disabled")
        return policy

    def media_events(self, conn: Any, *, tenant_id: str, session_id: str) -> list[dict[str, Any]]:
        """供已授權的商家工作區讀取原案合成媒體狀態。"""
        session = voice_repository.get_session(conn, tenant_id=tenant_id, session_id=session_id)
        if not session:
            raise VoiceSessionNotFound("voice session not found")
        events = voice_repository.media_events(
            conn, tenant_id=tenant_id, case_id=session["case_id"], session_id=session_id,
        )
        events.append(dict(kind="recording", id=session["id"], status=session["recording_status"]))
        events.append(dict(kind="session", id=session["id"], status=session["status"]))
        return [dict(event, text=TEXT[event["status"]]) for event in events]

    def _check_live_session(self, conn: Any, tenant_id: str, session_id: str) -> None:
        if self._media_policy is not None:
            locked = voice_repository.lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
            if not locked:
                raise VoiceSessionNotFound("voice session not found")
            self._require_live(tenant_id, locked[1]["id"])

    def start_session(self, conn: Any, *, tenant_id: str, session_id: str) -> dict[str, Any]:
        try:
            self._check_live_session(conn, tenant_id, session_id)
            return voice_repository.apply_session_command(conn, tenant_id=tenant_id, session_id=session_id, command="start")
        except LookupError as exc:
            raise VoiceSessionNotFound(str(exc)) from exc
        except RuntimeError as exc:
            raise VoiceStateConflict(str(exc)) from exc

    def set_recording_status(self, conn: Any, *, tenant_id: str, session_id: str, status: str) -> None:
        try:
            if status == "RECORDING":
                self._check_live_session(conn, tenant_id, session_id)
            voice_repository.set_recording_status(conn, tenant_id=tenant_id, session_id=session_id, status=status)
        except LookupError as exc:
            raise VoiceSessionNotFound(str(exc)) from exc
        except RuntimeError as exc:
            raise VoiceStateConflict(str(exc)) from exc

    def record_turn(self, conn: Any, *, tenant_id: str, session_id: str, status: str,
                    expected_demand_revision: int, expected_owner_revision: int,
                    transcript_ref: str | None = None, confirmed_fields: dict[str, Any] | None = None,
                    quote_id: str | None = None, confirmation_ref: str | None = None) -> str:
        """回傳回合 ID。即使成功記錄覆誦，也須另查同意證據。"""
        if type(expected_demand_revision) is not int or type(expected_owner_revision) is not int:
            raise VoiceStateConflict("invalid voice revision")
        if status == "CONFIRMED" and not confirmed_fields_are_valid(confirmed_fields):
            raise VoiceStateConflict("CONFIRMED voice turn requires date, IANA timezone, party size, and amount replay")
        if status != "CONFIRMED" and confirmed_fields is not None:
            raise VoiceStateConflict("only CONFIRMED voice turns may carry confirmed_fields")
        locked = voice_repository.lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
        if not locked:
            raise VoiceSessionNotFound("voice session not found")
        session, case = locked
        if session["status"] != "ACTIVE" or case is None or case["demand_revision"] != expected_demand_revision or case["owner_revision"] != expected_owner_revision or session["case_owner_revision"] != expected_owner_revision:
            raise VoiceStateConflict("stale demand/owner revision or inactive voice session")
        policy = self._require_live(tenant_id, case["id"])
        if not voice_repository.ai_owns_case(case):
            raise VoiceStateConflict("AI no longer owns this case")
        turn_id = _id()
        evidence = None
        response_ref = confirmation_ref or transcript_ref
        if quote_id and status == "CONFIRMED" and response_ref and self._verifier:
            prior = voice_repository.latest_turn(conn, tenant_id=tenant_id, session_id=session_id)
            turn = dict(tenant_id=tenant_id, session_id=session_id, id=turn_id,
                        turn_no=prior["turn_no"] + 1 if prior else 1, status=status,
                        demand_revision=expected_demand_revision, transcript_ref=response_ref,
                        confirmed_fields=confirmed_fields)
            evidence = self._verify(conn, session, case, turn, quote_id)
        # 可信證詞只保留驗證事件識別。一般辨識參照必須另有保存授權。
        if not policy.retain_transcript:
            transcript_ref = None
            if self._media_policy is not None and not confirmation_ref:
                evidence = None
        if evidence and (confirmation_ref or not policy.retain_transcript):
            evidence["utterance_ref"] = evidence.pop("transcript_ref")
        voice_repository.append_turn(
            conn, tenant_id=tenant_id, turn_id=turn_id, session_id=session_id,
            demand_revision=expected_demand_revision, status=status, transcript_ref=transcript_ref,
            confirmed_fields=confirmed_fields, consent=evidence,
        )
        return turn_id

    def _verify(self, conn: Any, session: dict[str, Any], case: dict[str, Any],
                turn: dict[str, Any], quote_id: str) -> dict[str, Any] | None:
        if not self._verifier or not turn["transcript_ref"]:
            return None
        tenant_id = session["tenant_id"]
        proof = self._verifier(tenant_id, turn["transcript_ref"])
        quote = fulfillment_repository.get_quote_snapshot(conn, tenant_id=tenant_id, quote_id=quote_id)
        return consent_evidence(proof=proof, quote=quote, session=session, case=case, turn=turn,
                                now=self._clock(), minimum_confidence=self._minimum_confidence)

    def verify_consent(self, conn: Any, *, tenant_id: str, case_id: str, session_id: str,
                       turn_id: str, current_quote_id: str) -> dict[str, Any] | None:
        """執行層在同一交易內提供當前報價。回傳證據，不能替代授權。"""
        locked = voice_repository.lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id, shared=True)
        if not locked or locked[1]["id"] != case_id:
            return None
        session, case = locked
        if not voice_repository.ai_owns_case(case):
            return None
        policy = policy_for(self._media_policy, tenant_id, case_id)
        if not policy.live:
            return None
        # 訂位執行層先取得 EXECUTING 租約才重驗同意。只有同筆、未送出的首次派送可通過。
        if any(a["status"] in {"WAITING", "UNKNOWN", "VERIFYING"} or (
                   a["status"] == "EXECUTING" and (
                       a["dispatched"] or a["operation"] != "booking.create"
                       or a["business_key"] != f"booking.create:{current_quote_id}"))
               for a in voice_repository.case_actions(conn, tenant_id=tenant_id, case_id=case_id)):
            return None
        turn = voice_repository.latest_turn(conn, tenant_id=tenant_id, session_id=session_id, shared=True)
        if not turn or turn["id"] != turn_id or not isinstance(turn["confirmed_fields"], dict):
            return None
        # 查核只使用本次的副本，保留儲存的同意及原逐字稿欄位供原鍵重讀。
        turn = dict(turn, confirmed_fields=turn["confirmed_fields"].copy())
        stored = turn["confirmed_fields"].pop("consent", None)
        if not isinstance(stored, dict) or stored.get("quote_id") != current_quote_id:
            return None
        if "utterance_ref" in stored:
            turn["transcript_ref"] = stored["utterance_ref"]
        elif self._media_policy is not None and not policy.retain_transcript:
            return None
        evidence = self._verify(conn, session, case, turn, current_quote_id)
        if evidence and "utterance_ref" in stored:
            evidence["utterance_ref"] = evidence.pop("transcript_ref")
        return evidence if evidence == stored else None

    def interrupt_for_correction(self, conn: Any, *, tenant_id: str, session_id: str,
                                 expected_demand_revision: int, expected_resume_count: int) -> int:
        """改口只適用於事件產生時的需求版本與通話續接代次。"""
        if type(expected_resume_count) is not int or expected_resume_count < 0:
            raise VoiceStateConflict("invalid resume count")
        if type(expected_demand_revision) is not int:
            raise VoiceStateConflict("invalid voice revision")
        locked = voice_repository.lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
        if not locked:
            raise VoiceSessionNotFound("voice session not found")
        session, case = locked
        if (session["status"] != "ACTIVE" or session["case_owner_revision"] != case["owner_revision"]
                or not voice_repository.ai_owns_case(case)):
            raise VoiceStateConflict("only an ACTIVE session with current ownership may interrupt")
        if case["demand_revision"] != expected_demand_revision:
            raise VoiceStateConflict("stale demand revision")
        if voice_repository.resume_count(conn, tenant_id=tenant_id, session_id=session_id) != expected_resume_count:
            raise VoiceStateConflict("stale resume count")
        # 呼叫端即使在租戶交易內接住續接錯誤，也不能只提交需求改版或中斷播放。
        with conn.transaction():
            prior, next_revision = case_repository.revise_demand_with_prior(
                conn, tenant_id=tenant_id, case_id=case["id"],
            )
            voice_repository.interrupt_for_new_demand(
                conn, tenant_id=tenant_id, case_id=case["id"], prior_demand_revision=prior,
            )
            continuation(conn, session, "CORRECTED", None, clock=self._clock)
            return next_revision

    def issue_resume_challenge(self, conn: Any, *, tenant_id: str, session_id: str, proof: str, expires_at: str) -> str:
        locked = voice_repository.lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
        if not locked:
            raise VoiceSessionNotFound("voice session not found")
        session, _case = locked
        if session["status"] != "DISCONNECTED" or not voice_repository.resume_challenge_can_issue(conn, tenant_id=tenant_id, session_id=session_id):
            raise ResumeChallengeRejected("resume challenge requires disconnected, unlocked session")
        challenge_id = _id()
        try:
            voice_repository.create_resume_challenge(
                conn, tenant_id=tenant_id, challenge_id=challenge_id,
                session_id=session_id, proof=proof, expires_at=expires_at,
            )
        except voice_repository.InvalidResumeProof as exc:
            raise ResumeChallengeRejected("invalid resume proof") from exc
        return challenge_id

    def resume_session(self, conn: Any, *, tenant_id: str, session_id: str, challenge_id: str, proof: str) -> dict[str, Any] | None:
        """成功續接時取消原會話未起播音訊。TRANSFERRING 沿用原轉接查核。"""
        try:
            with conn.transaction():
                self._check_live_session(conn, tenant_id, session_id)
                session = voice_repository.resume_with_challenge(
                    conn, tenant_id=tenant_id, session_id=session_id,
                    challenge_id=challenge_id, proof=proof,
                )
                if not session:
                    return None
                return dict(session, continuation=continuation(
                    conn, session, "RESUMED", self._contact_grant_lookup, clock=self._clock,
                ))
        except LookupError as exc:
            raise VoiceSessionNotFound(str(exc)) from exc
        except RuntimeError as exc:
            raise VoiceStateConflict(str(exc)) from exc

    def disconnect_session(self, conn: Any, *, tenant_id: str, session_id: str) -> dict[str, Any]:
        try:
            with conn.transaction():
                session = voice_repository.apply_session_command(
                    conn, tenant_id=tenant_id, session_id=session_id, command="disconnect",
                )
                return dict(session, continuation=continuation(
                    conn, session, "DISCONNECTED", self._contact_grant_lookup, clock=self._clock,
                ))
        except LookupError as exc: raise VoiceSessionNotFound(str(exc)) from exc
        except RuntimeError as exc: raise VoiceStateConflict(str(exc)) from exc

    def close_session(self, conn: Any, *, tenant_id: str, session_id: str) -> dict[str, Any]:
        try: return voice_repository.apply_session_command(conn, tenant_id=tenant_id, session_id=session_id, command="close")
        except LookupError as exc: raise VoiceSessionNotFound(str(exc)) from exc
        except RuntimeError as exc: raise VoiceStateConflict(str(exc)) from exc

    def request_transfer(self, conn: Any, *, tenant_id: str, session_id: str, destination_ref: str,
                         transfer_id: str | None = None) -> str:
        """transfer_id 由發起端指定時即為這次轉接的鍵，重複使用是狀態衝突。"""
        if destination_ref not in self.transfer_destinations:
            raise TransferDestinationRejected("transfer requires ACTIVE session and configured destination")
        self._check_live_session(conn, tenant_id, session_id)
        transfer_id = transfer_id or _id()
        with conn.transaction():
            try:
                created = voice_repository.create_transfer_from_active(conn, tenant_id=tenant_id, transfer_id=transfer_id, session_id=session_id, destination_ref=destination_ref)
            except RuntimeError as exc:
                if voice_repository.get_session(conn, tenant_id=tenant_id, session_id=session_id) is None:
                    raise VoiceSessionNotFound("voice session not found") from exc
                raise TransferDestinationRejected(str(exc)) from exc
            if not created:
                raise VoiceStateConflict("voice transfer already requested")
            if self._on_duty is not None and self._on_duty(tenant_id, destination_ref) is not True:
                self._transfer_result(conn, tenant_id, transfer_id, "FAILED", None, "NO_ON_DUTY")
        return transfer_id

    def apply_transfer_result(self, conn: Any, *, tenant_id: str, transfer_id: str, status: str, provider_result_ref: str | None = None) -> dict[str, Any]:
        if status not in {"RINGING", "CONNECTED", "FAILED"}:
            raise VoiceStateConflict("invalid transfer result")
        with conn.transaction():
            return self._transfer_result(conn, tenant_id, transfer_id, status, provider_result_ref, "TRANSFER_FAILED")

    def _transfer_result(self, conn: Any, tenant_id: str, transfer_id: str, status: str,
                         provider_result_ref: str | None, reason: str) -> dict[str, Any]:
        try:
            outcome = voice_repository.set_transfer_status(conn, tenant_id=tenant_id, transfer_id=transfer_id, status=status, provider_result_ref=provider_result_ref)
        except RuntimeError as exc:
            raise VoiceStateConflict(str(exc)) from exc
        result = {"status": outcome["status"], "provider_result_ref": outcome["provider_result_ref"]}
        if not outcome["changed"]:
            return result
        if status == "FAILED":
            retain_followup(
                conn, tenant_id=tenant_id, case_id=outcome["case_id"], session_id=outcome["session_id"],
                transfer_id=transfer_id, reason=reason, provider_result_ref=outcome["provider_result_ref"],
                lookup=self._contact_grant_lookup, clock=self._clock,
            )
        elif status == "CONNECTED":
            # 保留鎖內判定，後續人工接手不能改寫這次接通的權屬證據。
            transferred = outcome["can_transfer_case"]
            if transferred:
                case_repository.take_over_ownership(
                    conn, tenant_id=tenant_id, case_id=outcome["case_id"],
                    new_owner={"actor_kind": "HUMAN_MERCHANT", "actor_id": "transfer:" + transfer_id},
                )
            outbox_inbox_repository.append_outbox_event(
                conn, tenant_id=tenant_id, event_id=_id(), aggregate_type="VoiceTransfer",
                aggregate_id=transfer_id, sequence=1, event_type="VoiceTransferConnected",
                schema_version="1", correlation_id=outcome["session_id"],
                occurred_at=self._clock().isoformat(),
                payload={
                    "case_id": outcome["case_id"], "session_id": outcome["session_id"],
                    "case_owner_revision": outcome["case_owner_revision"],
                    "owner_revision": outcome["owner_revision"],
                    "ownership": "TRANSFERRED" if transferred else "SKIPPED_OWNER_CHANGED",
                },
            )
        return result

    def receive_asynchronous_media(self, conn: Any, *, tenant_id: str, case_id: str, producer_ref: str, source_event_id: str, media_kind: str, asset_ref: str) -> bool:
        if media_kind not in {"AUDIO_MESSAGE", "IMAGE", "VIDEO", "DOCUMENT"}:
            raise VoiceStateConflict("unsupported asynchronous media kind")
        if media_kind == "AUDIO_MESSAGE" and not policy_for(
            self._media_policy, tenant_id, str(uuid.UUID(case_id)),
        ).audio_message:
            raise VoiceStateConflict("audio message disabled")
        return voice_repository.receive_asynchronous_media(conn, tenant_id=tenant_id, intake_id=_id(), case_id=case_id, producer_ref=producer_ref, source_event_id=source_event_id, media_kind=media_kind, asset_ref=asset_ref)

    def set_media_status(self, conn: Any, *, tenant_id: str, intake_id: str, status: str) -> None:
        try:
            voice_repository.set_media_status(conn, tenant_id=tenant_id, intake_id=intake_id, status=status)
        except RuntimeError as exc:
            raise VoiceStateConflict(str(exc)) from exc

    def _lock_playback(self, conn: Any, tenant_id: str, session_id: str, revision: int,
                       *, completing: bool = False) -> bool:
        locked = voice_repository.lock_session_and_case(conn, tenant_id=tenant_id, session_id=session_id)
        if not locked:
            raise VoiceSessionNotFound("voice session not found")
        session, case = locked
        if not completing and self._media_policy is not None:
            self._require_live(tenant_id, case["id"])
        return playback_allowed(
            session, case, revision, ai_owned=voice_repository.ai_owns_case(case), completing=completing,
        )

    def _enqueue_locked(self, conn: Any, tenant_id: str, session_id: str, revision: int) -> str:
        playback_id = _id()
        voice_repository.create_playback(conn, tenant_id=tenant_id, playback_id=playback_id,
                                         session_id=session_id, demand_revision=revision)
        return playback_id

    def create_playback(self, conn: Any, *, tenant_id: str, session_id: str, demand_revision: int) -> str:
        if not self._lock_playback(conn, tenant_id, session_id, demand_revision):
            raise VoiceStateConflict("stale demand/owner revision or inactive voice session")
        return self._enqueue_locked(conn, tenant_id, session_id, demand_revision)

    def query_progress(self, conn: Any, *, tenant_id: str, session_id: str, demand_revision: int,
                       query_id: str, event: str, audio_available: bool = True,
                       topic: str = "GENERAL") -> dict[str, Any] | None:
        """只有首次到期的等待事件回傳即時提示，舊事件靜默丟棄。"""
        if not self._lock_playback(conn, tenant_id, session_id, demand_revision,
                                   completing=event == "COMPLETED"):
            return None
        resumes = voice_repository.resume_count(
            conn, tenant_id=tenant_id, session_id=session_id,
        ) if event in {"STARTED", "WAITING"} else None
        return apply_progress(
            conn, tenant_id=tenant_id, session_id=session_id, demand_revision=demand_revision,
            query_id=query_id, event=event, topic=topic, now=self._clock(), audio_available=audio_available,
            resume_count=resumes, enqueue=lambda: self._enqueue_locked(conn, tenant_id, session_id, demand_revision),
        )

    def set_playback_status(self, conn: Any, *, tenant_id: str, playback_id: str, status: str) -> None:
        try:
            if status == "PLAYING":
                voice_repository.start_playback(conn, tenant_id=tenant_id, playback_id=playback_id,
                                                check_live=self._require_live)
            else:
                voice_repository.set_playback_status(
                    conn, tenant_id=tenant_id, playback_id=playback_id, status=status,
                )
        except RuntimeError as exc:
            raise VoiceStateConflict(str(exc)) from exc

    def create_payment_link_handoff(self, conn: Any, *, tenant_id: str, session_id: str, payment_link_ref: str, order_id: str | None = None) -> str:
        if not payment_link_is_safe(payment_link_ref):
            raise UnsafePaymentHandoff("voice flow may hand off a payment link, never card data")
        self._check_live_session(conn, tenant_id, session_id)
        handoff_id = _id()
        if not voice_repository.create_payment_handoff_from_active(
            conn, tenant_id=tenant_id, handoff_id=handoff_id, session_id=session_id,
            order_id=order_id, payment_link_ref=payment_link_ref,
        ):
            raise PaymentHandoffOwnershipRejected("active AI session and matching case order required")
        return handoff_id
