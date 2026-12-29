"""Travel adapter for the pinned native Gateway. Only trusted ingress constructs routes."""
from dataclasses import dataclass, replace
import time
from typing import Callable

from connectors.voice_gateway.errors import HandoffIsolationError
from connectors.voice_gateway.types import (
    CallbackRecord, CatalogRegistration, ControlOwner, SessionState, ToolExecutionResult, ToolOutcome,
    TransportKind, VerificationTier, TransferRecord, TransferState, RecordingDecision, RecordingProofKind,
    VoiceSessionRecord, media_event_payload_hash,
)
from services.conversations.agent import run_turn
from services.execution.travel_tools import gateway_tools
from services.ops.canary import CanaryClosed
from .errors import VoiceStateConflict
from .thread_binding import TrustedVoiceBinding


@dataclass(frozen=True)
class VoiceRoute:
    binding: TrustedVoiceBinding
    session_id: str
    subject_id: str
    identity_grant_id: str
    owner_epoch: int
    admission_epoch: int
    transport: TransportKind
    tier: VerificationTier
    thread_epoch: int | None = None

    def __post_init__(self):
        if not all(isinstance(x, str) and x.strip() for x in (
                *vars(self.binding).values(), self.session_id, self.subject_id, self.identity_grant_id)):
            raise ValueError("missing verified route")
        if not all(type(x) is int and x > 0 for x in (self.owner_epoch, self.admission_epoch)):
            raise ValueError("invalid epoch")
        if self.thread_epoch is not None and (type(self.thread_epoch) is not int or self.thread_epoch < 1):
            raise ValueError("invalid thread epoch")
        if not isinstance(self.transport, TransportKind) or not isinstance(self.tier, VerificationTier):
            raise ValueError("native transport and tier required")

    def local(self):
        return dict(tenant_id=self.binding.tenant_id, session_id=self.session_id)

    def gateway(self):
        return dict(tenant_id=self.binding.tenant_id, catalog_id="travel",
                    voice_session_id=self.binding.provider_ref)

    def check_view(self, b):
        refs = dict(session=self.session_id, subject=self.subject_id, identity_grant=self.identity_grant_id,
                    case=self.binding.case_id, thread=self.binding.thread_id,
                    conversation=self.binding.conversation_id)
        if (b["tenant_id"] != self.binding.tenant_id or b["owner_epoch"] != (self.thread_epoch or self.owner_epoch)
                or any(b[k] != dict(tenant_id=self.binding.tenant_id, id=v) for k, v in refs.items())):
            raise PermissionError("voice authority changed")


@dataclass(frozen=True)
class NativeTurn:
    """Issued by Travel after recording a final turn. Never decoded from tool arguments."""
    turn_id: str
    item_id: str
    generation: int
    demand_revision: int
    owner_revision: int
    business_key: str | None = None
    decision_id: str | None = None


class TravelGateway:
    def __init__(self, boundary, *, tenants, resolve: Callable, store):
        # resolve rechecks authenticated identity, route and active grant on each call.
        self.boundary, self.resolve, self.store = boundary, resolve, store
        self._routes = {}
        self._pending = {}
        boundary.register_catalog(CatalogRegistration(
            catalog_id="travel", domain_namespace="travel", allowed_tenant_ids=tuple(tenants),
            callback_endpoint_ref="travel://voice", recording_policy_namespace="travel",
            transfer_queue_namespace="travel", tools=gateway_tools(), executor=self._execute))

    def connect(self, tenant_id, provider_ref, start):
        route = self._resolve(tenant_id, provider_ref)
        self.store.validate(route)
        grant = self.boundary.admit_session(
            **route.gateway(), conversation_thread_id=route.binding.thread_id,
            case_id=route.binding.case_id, transport=route.transport, admission_epoch=route.admission_epoch,
            owner_epoch=route.owner_epoch, verification_tier=route.tier)
        record = self.boundary.connect_media(**route.gateway(), grant_token=grant.grant_token,
                                           media_start_payload=start)

        self._routes[tenant_id, provider_ref] = route
        return record

    def _resolve(self, tenant_id, provider_ref):
        route = self.resolve(tenant_id, provider_ref)
        if (not isinstance(route, VoiceRoute) or route.binding.tenant_id != tenant_id
                or route.binding.provider_ref != provider_ref):
            raise PermissionError("unverified voice session")
        return route

    def _current(self, tenant_id, provider_ref):
        route = self._resolve(tenant_id, provider_ref)
        if self._routes.get((tenant_id, provider_ref)) != route:
            raise PermissionError("admission identity changed")
        return route, self._verified_session(route)

    def _verified_session(self, route: VoiceRoute) -> VoiceSessionRecord:
        return self._check_session(route, self.boundary.get_session(**route.gateway()))

    @staticmethod
    def _check_session(route: VoiceRoute, record) -> VoiceSessionRecord:
        scope = route.gateway()
        if (not isinstance(record, VoiceSessionRecord)
                or any(getattr(record, key) != value for key, value in scope.items())
                or record.conversation_thread_id != route.binding.thread_id or record.case_id != route.binding.case_id
                or record.transport is not route.transport or record.verification_tier is not route.tier
                or record.owner_epoch != route.owner_epoch or record.admission_epoch != route.admission_epoch):
            raise PermissionError("stale gateway binding")
        return record

    def ingest(self, event):
        route, record = self._current(event.tenant_id, event.voice_session_id)
        if (event.catalog_id != record.catalog_id or event.transport is not route.transport
                or event.verification_tier is not route.tier or event.owner_epoch != route.owner_epoch
                or event.connection_generation != record.connection_generation):
            raise PermissionError("foreign media scope")
        # The boundary consumes its replay key before the PG projection commits.
        # Keep only the envelope metadata and outcome until the same event commits.
        key = event.tenant_id, event.voice_session_id
        envelope = replace(event, payload={})
        if key in self._pending:
            expected, result, retain = self._pending[key]
            if expected != envelope or media_event_payload_hash(event.payload) != event.payload_hash:
                raise PermissionError("pending media projection requires exact replay")
            consent = self.boundary.get_recording_state(**route.gateway())
            self.store.record(route, event, result, retain=retain and consent.transcript_retention_allowed)
            del self._pending[key]
            return result
        if event.kind == "tool_proposal":
            if (not event.call_id or not event.response_id or not event.item_id
                    or record.state is not SessionState.ACTIVE or record.control_owner is not ControlOwner.AI):
                raise PermissionError("unbound tool call")
            self.store.turn(route, event.item_id, event.connection_generation,
                            event.payload.get("business_operation_key"), event.payload.get("tool_name"))
        result = self.boundary.ingest_media_event(event)
        if result["status"] in ("ok", "reused", "in_flight", "error_recorded"):
            consent = self.boundary.get_recording_state(**route.gateway())
            self._pending[key] = envelope, result, consent.transcript_retention_allowed
            self.store.record(route, event, result, retain=consent.transcript_retention_allowed)
            del self._pending[key]
        return result

    def _execute(self, request):
        deadline = time.monotonic() + request.deadline_ms / 1000
        ctx = request.trusted_context
        route, record = self._current(ctx.tenant_id, ctx.voice_session_id)
        if (ctx.control_owner is not ControlOwner.AI or record.state is not SessionState.ACTIVE
                or ctx.principal_grant_ref != record.principal_grant_ref or ctx.owner_epoch != route.owner_epoch
                or ctx.connection_generation != record.connection_generation
                or ctx.conversation_thread_id != route.binding.thread_id or ctx.case_id != route.binding.case_id
                or not ctx.source_utterance_refs):
            raise PermissionError("unbound gateway turn")
        turn = self.store.turn(route, ctx.source_utterance_refs[-1], ctx.connection_generation,
                               ctx.business_operation_key, request.tool_name, admit=False)
        output = dict(tool=request.tool_name, **request.arguments)
        try:
            result = run_turn(model=lambda _: output, **self.store.execution(
                route, turn, request.tool_name, deadline=deadline))
        except CanaryClosed as exc:
            # 前置檢查後才停寫，且確定未送出。其他例外與逾時仍由 boundary 記為 UNKNOWN。
            return ToolExecutionResult(
                tool_name=request.tool_name, outcome=ToolOutcome.REJECTED, correlation_ref=ctx.provider_call_id,
                operation_ref=None, business_operation_key=ctx.business_operation_key, reconciliation_token=None,
                data={}, error_code=exc.code, error_message=str(exc), retryable=False,
                evidence_refs=(turn.turn_id,), source_connection_generation=ctx.connection_generation)
        receipt = result.get("receipt")
        if receipt:
            if ctx.business_operation_key and result["business_key"] != ctx.business_operation_key:
                raise PermissionError("unexpected operation receipt")
            outcome = {"UNKNOWN": ToolOutcome.UNKNOWN, "ACCEPTED": ToolOutcome.PENDING,
                       "PENDING": ToolOutcome.PENDING, "SUCCEEDED": ToolOutcome.OK,
                       "FAILED": ToolOutcome.REJECTED}[result["status"]]
            data = dict(receipt_id=receipt["id"], status=result["status"])
        else:
            route.check_view(result["binding"])
            outcome, data = ToolOutcome.OK, dict(result=result["result"])
        return ToolExecutionResult(
            tool_name=request.tool_name, outcome=outcome, correlation_ref=ctx.provider_call_id,
            operation_ref=receipt["id"] if receipt and ctx.business_operation_key else None,
            business_operation_key=ctx.business_operation_key, reconciliation_token=None,
            data=data, error_code=None, error_message=None, retryable=False,
            evidence_refs=(turn.turn_id,), source_connection_generation=ctx.connection_generation)

    def _require_projected(self, tenant_id, provider_ref):
        # 補寫必須沿用原連線、控制權和需求版本。
        if (tenant_id, provider_ref) in self._pending:
            raise PermissionError("pending media projection")

    def reconnect(self, tenant_id, provider_ref, *, challenge_id, proof):
        route, record = self._current(tenant_id, provider_ref)
        self._require_projected(tenant_id, provider_ref)
        if record.state is not SessionState.DISCONNECTED:
            raise PermissionError("not disconnected")
        continuation = self.store.resume(route, challenge_id, proof)
        if not continuation:
            raise PermissionError("resume proof rejected")
        return self.boundary.reconnect_session(**route.gateway()), continuation

    def notice(self, tenant_id, provider_ref, *, notice_ref, played_ref):
        route, _ = self._current(tenant_id, provider_ref)
        with self.store.control(route) as (conn, voice):
            voice.set_recording_status(conn, **route.local(), status="NOTICE_GIVEN")
            return self.boundary.record_recording_notice(
                **route.gateway(), notice_ref=notice_ref, notice_played_evidence_ref=played_ref)

    def recording(self, tenant_id, provider_ref, *, decision, proof, retain_transcript=False):
        route, _ = self._current(tenant_id, provider_ref)
        if type(retain_transcript) is not bool or not isinstance(proof, RecordingProofKind):
            raise ValueError("invalid recording proof")
        status = {RecordingDecision.GRANTED: "RECORDING", RecordingDecision.DECLINED: "DECLINED",
                  RecordingDecision.REVOKED: "REDACTED"}[decision]
        applied = None
        try:
            with self.store.control(route) as (conn, voice):
                # 拒錄時沒有音檔可遮蔽，僅撤回已開啟的逐字稿保存。
                if decision is RecordingDecision.REVOKED and not retain_transcript:
                    prior = self.boundary.get_recording_state(**route.gateway())
                    if prior.decision is RecordingDecision.DECLINED and prior.transcript_retention_allowed:
                        status = None
                if status is not None:
                    voice.set_recording_status(conn, **route.local(), status=status)
                applied = self.boundary.apply_recording_consent(
                    **route.gateway(), decision=decision, channel_proof=proof,
                    transcript_retention_allowed=retain_transcript)
        except Exception:
            # The gateway is outside the PG transaction. An uncertain commit
            # cannot authorize capture or retention, even with live voice enabled.
            # 撤回可能在取得資料庫連線前失敗，仍須停止先前已啟用的保存。
            if applied is None and decision is RecordingDecision.REVOKED:
                applied = self.boundary.get_recording_state(**route.gateway())
            if applied is not None and (applied.recording_active or applied.transcript_retention_allowed):
                self.boundary.apply_recording_consent(
                    **route.gateway(), decision=RecordingDecision.REVOKED,
                    channel_proof=RecordingProofKind.POLICY_DISABLED,
                    transcript_retention_allowed=False)
            raise
        return applied

    def request_transfer(self, tenant_id, provider_ref, destination, *, attempt_id=None):
        """attempt_id 是發起端的鍵，直接成為本地轉接的識別值。用過的鍵在呼叫供應商前就被拒絕。

        先提交完整操作，再於交易外呼叫供應商，最後另開交易落帳。每把鍵只有提交它的這一次會外呼。
        """
        route, record = self._current(tenant_id, provider_ref)
        self._require_projected(tenant_id, provider_ref)
        if record.state is not SessionState.ACTIVE:
            raise VoiceStateConflict("gateway session is not active")
        with self.store.control(route) as (conn, _):
            operation = self.store.prepare_transfer(conn, route, destination, attempt_id)
        if operation is None:
            return None
        try:
            try:
                remote = self.boundary.request_transfer(
                    **route.gateway(), target_queue=operation["target_queue"], operation_key=operation["local"])
            except HandoffIsolationError as exc:
                if exc.code not in ("SESSION_CLOSED", "SESSION_DISCONNECTED"):
                    raise
                # 已受理的鍵會先回原紀錄，所以這兩種拒絕代表沒有受理。保留跟催，不留下未決轉接。
                with self.store.control(route) as (conn, voice):
                    voice.apply_transfer_result(conn, tenant_id=tenant_id, transfer_id=operation["local"],
                                                status="FAILED")
                return None
            with self.store.control(route) as (conn, _):
                self.store.link_transfer(conn, route, operation, remote)
        except Exception as exc:
            # 供應商可能已受理，不能當成確定未送出，也不能再送。以 reconcile_transfer 查核。
            raise ConnectionError("transfer outcome unknown") from exc
        return remote

    def reconcile_transfer(self, tenant_id, provider_ref, attempt_id=None):
        """以原鍵向供應商查核沒有落帳的轉接，查到才補記，絕不重送。回傳是否補記。

        沒有查到不代表沒有受理，轉接維持不明。省略 attempt_id 時查核這通電話唯一未決的那一筆。
        """
        route = self._resolve(tenant_id, provider_ref)
        with self.store.control(route) as (conn, _):
            operation = self.store.unlinked_transfer(conn, route, attempt_id)
        if operation is None:
            return False
        # 掛斷或程序重啟後仍可查原鍵。核對閘道保留的會話，不依賴本機路由快取或通話狀態。
        self._verified_session(route)
        remote = self.boundary.get_transfer_by_operation(**route.gateway(), operation_key=operation["local"])
        if remote is None:
            return False
        with self.store.control(route) as (conn, _):
            self.store.link_transfer(conn, route, operation, remote)
        return True

    def _handoff_session(self, admitted: VoiceRoute, route: VoiceRoute, owner: ControlOwner):
        """只有接通及交還收據查核可比對向前一代的閘道狀態，仍需逐筆核對原操作。"""
        advanced = replace(admitted, owner_epoch=admitted.owner_epoch + 1)
        if owner is ControlOwner.AI:
            # 交還另會推進 Thread 租約。交易內以 RETURN、RESUME 原紀錄核對確切的版本。
            advanced = replace(advanced, thread_epoch=route.thread_epoch)
        if route not in (admitted, advanced):
            raise PermissionError("admission identity changed")
        session = self.boundary.get_session(**route.gateway())
        if route == admitted and isinstance(session, VoiceSessionRecord) and session.owner_epoch == route.owner_epoch:
            return self._check_session(route, session), None
        self._check_session(advanced, session)
        if session.control_owner is not owner:
            raise PermissionError("unverified handoff owner")
        return session, advanced

    def _bridge_receipt(self, admitted: VoiceRoute, route: VoiceRoute, transfer_id: str, connected_ref: str):
        """僅處理閘道已移交、接通交易可能未提交的重播。不得讓其他操作沿用此狀態。"""
        session, advanced = self._handoff_session(admitted, route, ControlOwner.HUMAN)
        if advanced is None:
            return None, None
        # 閘道回覆發生於已查明受理之後。必須能由原會話及遠端轉接識別查回同一筆本地操作。
        with self.store.control(route) as (conn, _):
            local = self.store.transfer_id(conn, route, transfer_id)
        receipt = self.boundary.get_transfer_by_operation(**route.gateway(), operation_key=local)
        if (not isinstance(receipt, TransferRecord)
                or any(getattr(receipt, k) != v for k, v in route.gateway().items())
                or receipt.transfer_id != transfer_id or receipt.state is not TransferState.BRIDGED_CONNECTED
                or receipt.connected_evidence_ref != connected_ref
                or receipt.owner_epoch_before != admitted.owner_epoch
                or receipt.owner_epoch_after != advanced.owner_epoch):
            raise PermissionError("unverified transfer receipt")
        if (self._resolve(route.binding.tenant_id, route.binding.provider_ref) != route
                or self._verified_session(advanced) != session):
            raise PermissionError("transfer binding changed")
        return local, receipt

    def transfer_result(self, tenant_id, provider_ref, transfer_id, state, *, connected_ref=None):
        key = tenant_id, provider_ref
        admitted = self._routes.get(key)
        if admitted is None:
            raise PermissionError("admission identity changed")
        self._require_projected(*key)
        status = {TransferState.RINGING: "RINGING", TransferState.BRIDGED_CONNECTED: "CONNECTED",
                  TransferState.FAILED_NO_AGENT: "FAILED", TransferState.CANCELLED: "FAILED"}[state]
        expected_local = record = None
        if state is TransferState.BRIDGED_CONNECTED:
            if not isinstance(connected_ref, str) or not connected_ref.strip():
                raise ValueError("connected evidence mismatch")
            route = self._resolve(*key)
            expected_local, record = self._bridge_receipt(admitted, route, transfer_id, connected_ref)
        else:
            if connected_ref is not None:
                raise ValueError("connected evidence mismatch")
            route, _ = self._current(*key)
        if record is None:
            # 供應商的回報可能早於受理結果落帳。
            self.reconcile_transfer(*key)
        with self.store.control(route) as (conn, voice):
            local = self.store.transfer_id(conn, route, transfer_id)
            if record is not None and (local != expected_local or self._routes.get(key) != admitted):
                raise PermissionError("transfer binding changed")
            voice.apply_transfer_result(conn, tenant_id=tenant_id, transfer_id=local, status=status,
                                        provider_result_ref=connected_ref or transfer_id)
            if record is None:
                record = self.boundary.apply_transfer_result(
                    **route.gateway(), transfer_id=transfer_id, state=state, connected_evidence_ref=connected_ref)
        # 交還後仍可能收到舊轉接的相同終態。回原收據，但不可覆蓋已更新的通話及 Thread 權屬。
        if record.owner_epoch_after == admitted.owner_epoch + 1 and self._routes.get(key) == admitted:
            self._routes[key] = replace(admitted, owner_epoch=record.owner_epoch_after)
        return record

    def _handback_receipt(self, route, session, advanced):
        scope = route.gateway()
        correlation = f"session:{route.binding.provider_ref}:epoch:{advanced.owner_epoch}"
        matches = [cb for cb in self.boundary.list_callbacks(**scope)
                   if isinstance(cb, CallbackRecord) and cb.event_type == "human_owner_released"
                   and cb.correlation_ref == correlation]
        if len(matches) != 1 or any(getattr(matches[0], k) != v for k, v in scope.items()):
            raise PermissionError("unverified handback receipt")
        payload = matches[0].payload
        actor = payload.get("human_actor_ref") if isinstance(payload, dict) else None
        refreshed = payload.get("refreshed_state_ref") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict)
                or type(payload.get("owner_epoch")) is not int
                or payload.get("owner_epoch") != advanced.owner_epoch
                or not isinstance(actor, str) or not actor.strip()
                or not isinstance(refreshed, str) or not refreshed.strip()
                or self._resolve(route.binding.tenant_id, route.binding.provider_ref) != route
                or self._verified_session(advanced) != session):
            raise PermissionError("unverified handback receipt")
        return actor, refreshed

    def release(self, tenant_id, provider_ref, transfer_id):
        """Thread RETURN authenticates the merchant. RESUME re-reads all five evidence groups."""
        key = tenant_id, provider_ref
        admitted = self._routes.get(key)
        if admitted is None:
            raise PermissionError("admission identity changed")
        self._require_projected(*key)
        route = self._resolve(*key)
        current, advanced = self._handoff_session(admitted, route, ControlOwner.AI)
        if advanced is not None:
            if current.state is not SessionState.ACTIVE:
                raise PermissionError("inactive handback session")
            replay = self._handback_receipt(route, current, advanced)
            with self.store.control(route) as (conn, _):
                _, _, epoch = self.store.handback(conn, admitted, transfer_id, replay=replay)
                confirmed = replace(advanced, thread_epoch=epoch)
                if route not in (admitted, confirmed) or self._routes.get(key) != admitted:
                    raise PermissionError("handback binding changed")
            self._routes[key] = confirmed
            return current
        if current.state is not SessionState.HUMAN_CONTROLLED or current.control_owner is not ControlOwner.HUMAN:
            raise PermissionError("not a connected human transfer")
        with self.store.control(route) as (conn, _):
            actor, evidence, epoch = self.store.handback(conn, route, transfer_id)
            record = self.boundary.release_human_owner(**route.gateway(), human_actor_ref=actor,
                                                       refreshed_state_ref=evidence)
        self._routes[tenant_id, provider_ref] = replace(route, owner_epoch=record.owner_epoch, thread_epoch=epoch)
        return record

    def query_progress(self, tenant_id, provider_ref, *, generation, demand_revision, query_id, event, topic,
                       audio_available: bool):
        """可信媒體端明示當下能否播報；錄音同意與工具參數均不可推定此能力。"""
        route, record = self._current(tenant_id, provider_ref)
        if type(audio_available) is not bool:
            raise ValueError("audio_available must be a boolean")
        if (generation != record.connection_generation or record.state is not SessionState.ACTIVE
                or record.control_owner is not ControlOwner.AI):
            return None
        self._require_projected(tenant_id, provider_ref)
        with self.store.control(route) as (conn, voice):
            return voice.query_progress(conn, **route.local(), demand_revision=demand_revision,
                                        query_id=query_id, event=event, topic=topic,
                                        audio_available=audio_available)

    def correct(self, tenant_id, provider_ref, *, generation, demand_revision, resume_count):
        """Only a trusted change of intent revises demand. A playback flush alone cannot."""
        route, record = self._current(tenant_id, provider_ref)
        self._require_projected(tenant_id, provider_ref)
        if generation != record.connection_generation or record.state is not SessionState.ACTIVE:
            raise PermissionError("stale correction")
        with self.store.control(route) as (conn, voice):
            return voice.interrupt_for_correction(conn, **route.local(), expected_demand_revision=demand_revision,
                                                  expected_resume_count=resume_count)
