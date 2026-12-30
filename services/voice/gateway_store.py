"""Postgres port. Transactions are tenant-scoped and never surround provider I/O."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from uuid import UUID, uuid5

from connectors.voice_gateway.types import VerificationTier
from db.repository import case_repository, conversation_repository, outbox_inbox_repository, voice_repository
from services.conversations import lease_operation_evidence, ownership
from services.conversations.transfer_evidence import read_transfer_attempt_evidence, read_unlinked_dispatch
from services.ops.canary import CanaryClosed, canary_open
from services.voice.booking import booking_confirmation
from services.voice.gateway import NativeTurn
from services.voice.thread_binding import _existing_session


@dataclass(frozen=True)
class Segment:
    language: str
    confidence: float
    status: str
    transcript_ref: str | None = None
    confirmed_fields: dict | None = None
    quote_id: str | None = None
    confirmation_ref: str | None = None
    decision_id: str | None = None
    business_key: str | None = None

    def __post_init__(self):
        if (not isinstance(self.language, str) or not self.language.strip() or len(self.language) > 35
                or type(self.confidence) not in (int, float) or not 0 <= self.confidence <= 1
                or self.status not in ("PARTIAL", "FINAL", "CONFIRMED")):
            raise ValueError("invalid trusted transcript segment")


class GatewayStore:
    def __init__(self, *, voice, transaction, agent_options, segment, resume_reader=None, canary=None):
        self.voice, self.transaction = voice, transaction
        # 與 ThreadRuntime.canary 使用同一登錄表。每次判定都重讀，未設定時只有 MOCK 不設限。
        self.canary = canary
        self.resume_reader = resume_reader
        # Both callbacks are server lookups. Neither deserializes provider/model authority.
        self.agent_options, self.segment = agent_options, segment

    def _lock(self, conn, route):
        b = route.binding
        tenant, environment = conversation_repository.lock_thread(conn, b.thread_id)
        if tenant != b.tenant_id:
            raise PermissionError("foreign thread")
        if environment == "PRODUCTION" and route.tier is not VerificationTier.REAL_MEDIA_CARRIER:
            raise PermissionError("production voice requires a real media carrier")
        session = _existing_session(conn, b, b.provider_ref)
        if not session or session["id"] != route.session_id or session["transport"] != route.transport.value:
            raise PermissionError("foreign channel session")
        if not conn.execute(
                """SELECT 1 FROM session_grant g JOIN identity_link l
                   ON (l.tenant_id,l.id,l.revision)=(g.tenant_id,g.link_id,g.revision)
                   WHERE g.tenant_id=%s AND g.session_id=%s AND g.case_id=%s AND g.id=%s
                     AND g.subject_id=%s AND g.conversation_id=%s AND l.status='VERIFIED'
                     AND l.proof_id=g.proof_id AND g.verified_at<=clock_timestamp()
                     AND g.verified_at<g.challenge_expiry AND g.expires_at>clock_timestamp()
                     AND NOT EXISTS (SELECT 1 FROM identity_link n WHERE n.tenant_id=l.tenant_id
                                     AND n.id=l.id AND n.revision>l.revision)""",
                (b.tenant_id, route.session_id, b.case_id, route.identity_grant_id,
                 route.subject_id, b.conversation_id)).fetchone():
            raise PermissionError("expired or revoked voice identity")
        return voice_repository.lock_session_and_case(conn, **route.local())

    def validate(self, route):
        with self.transaction(route) as conn:
            session, case = self._lock(conn, route)
            self.voice._require_live(route.binding.tenant_id, case["id"])
            if session["status"] != "ACTIVE":
                raise PermissionError("inactive voice session")

    @contextmanager
    def control(self, route):
        with self.transaction(route) as conn:
            self._lock(conn, route)
            yield conn, self.voice

    def prepare_transfer(self, conn, route, destination, attempt_id=None):
        """外呼前先保存完整操作，須由呼叫端提交後才可呼叫供應商。無人值班時沒有外呼，回傳 None。"""
        local = self.voice.request_transfer(conn, **route.local(), destination_ref=destination,
                                            transfer_id=attempt_id)
        b = route.binding
        status, = conn.execute("SELECT status FROM voice_transfer WHERE tenant_id=%s AND session_id=%s AND id=%s",
                               (b.tenant_id, route.session_id, local)).fetchone()
        if status == "FAILED":  # VoiceService has already retained the off-duty followup.
            return None
        operation = dict(route.gateway(), local=local, destination=destination, target_queue="travel:" + destination,
                         owner_epoch=route.owner_epoch, admission_epoch=route.admission_epoch,
                         identity_grant_id=route.identity_grant_id)
        outbox_inbox_repository.append_next_outbox_event(
            conn, tenant_id=b.tenant_id, event_id=str(uuid5(UUID(route.session_id), "dispatch:" + local)),
            aggregate_type="VoiceGatewayTransfer", aggregate_id=route.session_id,
            event_type="VoiceGateway.TransferDispatching", schema_version="1.0", payload=operation,
            occurred_at=ownership.database_now(conn), correlation_id=b.thread_id)
        return operation

    def unlinked_transfer(self, conn, route, attempt_id=None):
        return read_unlinked_dispatch(conn, **route.local(), transfer_id=attempt_id)

    def link_transfer(self, conn, route, operation, remote):
        """記錄供應商對這筆操作的受理編號。重複落帳不再寫入，內容不符或已有其他對應時拒絕。"""
        b = route.binding
        if (any(getattr(remote, k) != v for k, v in route.gateway().items())
                or remote.target_queue != operation["target_queue"]):
            raise PermissionError("foreign transfer result")
        payload = dict(local=operation["local"], transfer_id=remote.transfer_id)
        known = conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s
               AND aggregate_type='VoiceGatewayTransfer' AND event_type='VoiceGateway.TransferRequested'
               AND (payload->>'local'=%s OR payload->>'transfer_id'=%s)""",
            (b.tenant_id, route.session_id, *payload.values())).fetchall()
        if known == [(payload,)]:
            return
        if known or self.unlinked_transfer(conn, route, operation["local"]) != operation:
            raise PermissionError("ambiguous transfer mapping")
        outbox_inbox_repository.append_next_outbox_event(
            conn, tenant_id=b.tenant_id, event_id=str(uuid5(UUID(route.session_id), remote.transfer_id)),
            aggregate_type="VoiceGatewayTransfer", aggregate_id=route.session_id,
            event_type="VoiceGateway.TransferRequested", schema_version="1.0",
            payload=payload, occurred_at=remote.occurred_at, correlation_id=b.thread_id)

    def attempt_evidence(self, conn, route, transfer_id):
        """唯讀解析遠端 transfer_id 並回傳該筆本地轉接的完整持久化狀態
        （``TransferAttemptEvidence``）。只信任同一筆完整核對過的本地轉接；
        回傳的狀態與接通證據不代表呼叫端已自行判斷目前狀態。``transfer_id()``
        委派本方法取得 local 字串，供既有呼叫端沿用；需要完整狀態／接通證據
        的呼叫端（含測試）應改走本方法，不得另外重查以繞過同一套核對。"""
        b = route.binding
        row = conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s
               AND aggregate_type='VoiceGatewayTransfer' AND event_type='VoiceGateway.TransferRequested'
               AND schema_version='1.0' AND correlation_id=%s AND id=%s""",
            (b.tenant_id, route.session_id, b.thread_id,
             str(uuid5(UUID(route.session_id), transfer_id)))).fetchone()
        payload = row[0] if row else None
        local = payload.get("local") if isinstance(payload, dict) else None
        if not isinstance(payload, dict) or payload.get("transfer_id") != transfer_id or not isinstance(local, str):
            raise PermissionError("unknown transfer")
        # 事件 id 雖以 uuid5(session, transfer_id) 產生，但偽造事件可另取一個
        # event_key_transfer_id 當 id、payload.transfer_id 仍寫成這個 transfer_id，
        # 繞過上面以 id 查詢的單列比對；因此兩側都要用 payload 內容重新掃描同一
        # session 範圍：
        # - local_claims：同一個 local 若被兩個不同遠端 transfer_id 的事件聲稱擁有
        # - remote_claims：同一個遠端 transfer_id 若被兩個不同 local 的事件聲稱擁有
        # migration 0005 的唯一鍵只限制 (aggregate, sequence)，兩種矛盾都不受其保護。
        local_claims, remote_claims = conn.execute(
            """SELECT count(*) FILTER (WHERE payload->>'local'=%s),
                      count(DISTINCT payload->>'local') FILTER (WHERE payload->>'transfer_id'=%s)
               FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s
               AND aggregate_type='VoiceGatewayTransfer' AND event_type='VoiceGateway.TransferRequested'
               AND schema_version='1.0' AND correlation_id=%s""",
            (local, transfer_id, b.tenant_id, route.session_id, b.thread_id)).fetchone()
        if local_claims != 1 or remote_claims != 1:
            raise PermissionError("ambiguous transfer mapping")
        evidence = read_transfer_attempt_evidence(
            conn, tenant_id=b.tenant_id, thread_id=b.thread_id, case_id=b.case_id,
            session_id=route.session_id, transfer_id=local)
        if not evidence:
            raise PermissionError("unverified transfer")
        return evidence

    def transfer_id(self, conn, route, transfer_id):
        """唯讀解析遠端 transfer_id。只信任同一筆完整核對過的本地轉接，
        不代表任何接通結果，呼叫端仍須自行判斷目前狀態。委派 ``attempt_evidence``
        取得驗證結果，維持既有字串契約供 gateway.py 與 handback 共用。"""
        return self.attempt_evidence(conn, route, transfer_id).transfer_id

    def handback(self, conn, route, transfer_id, *, replay=None):
        # 統一經由 attempt_evidence 核對原轉接與可信接通證據，移除重複的 voice_transfer 查詢。
        transfer = self.attempt_evidence(conn, route, transfer_id)
        if transfer.status != "CONNECTED" or not transfer.connection or not transfer.connection.verified:
            raise PermissionError("unverified transfer connection")
        local = transfer.transfer_id
        b = route.binding
        current = ownership.locked_lease(conn, b.thread_id)
        locked = voice_repository.lock_session_and_case(conn, **route.local())
        if locked is None:
            raise PermissionError("missing transfer session")
        session, case = locked
        committed = replay is not None and current["state"] == "AI_ACTIVE"
        if not self.resume_reader:
            raise PermissionError("unverified transfer handback")
        if not committed and (current["state"] != "HUMAN_ACTIVE"
                or current["handoff_attempt"] != dict(tenant_id=b.tenant_id, id=local)
                or session["status"] != "CLOSED"
                or case["current_owner"] != dict(actor_kind="HUMAN_MERCHANT", actor_id="transfer:" + local)
                or not current["connected_evidence"]
                or transfer.connection.provider_result_ref != current["connected_evidence"]["id"]):
            raise PermissionError("unverified transfer handback")
        prior = conn.execute("""SELECT owner_id::text FROM reply_lease WHERE tenant_id=%s AND thread_id=%s
                                AND owner_epoch=%s AND state='AI_ACTIVE'""",
                             (b.tenant_id, b.thread_id, route.thread_epoch or route.owner_epoch - 1)).fetchone()
        if not prior:
            raise PermissionError("missing prior assistant")
        # 同一轉接只交還一次。即使交易回滾，閘道保存的 RESUME 識別也能比對原本的交還。
        human_epoch = current["owner_epoch"] - 2 if committed else current["owner_epoch"]
        if human_epoch < 1:
            raise PermissionError("unverified transfer handback")
        evidence = str(uuid5(UUID(local), f"resume:{route.session_id}:{route.admission_epoch}:"
                                          f"{route.owner_epoch}:{human_epoch}"))
        return_id = str(uuid5(UUID(evidence), "return"))
        if committed:
            attempt = dict(tenant_id=b.tenant_id, id=local)
            returned = lease_operation_evidence.read_lease_operation_evidence(
                conn, tenant_id=b.tenant_id, thread_id=b.thread_id, event_id=return_id,
                kind="RETURN", attempt=attempt, expected_epoch=human_epoch)
            if (not returned.verified or not returned.actor or returned.resulting_epoch != human_epoch + 1
                    or replay != (returned.actor["id"], evidence)
                    or session["status"] != "ACTIVE" or session["case_owner_revision"] != case["owner_revision"]
                    or case["current_owner"] != dict(actor_kind="AI_AGENT", actor_id=prior[0])):
                raise PermissionError("unverified transfer handback")
            event = ownership.LeaseEvent(
                thread=current["thread"], attempt=attempt, event_id=evidence, kind="RESUME",
                actor=dict(tenant_id=b.tenant_id, id=prior[0]), expected_epoch=human_epoch + 1)
            self._verify_resume(conn, current, event)
            return returned.actor["id"], evidence, current["owner_epoch"]
        if replay is not None and replay != (current["owner"]["id"], evidence):
            raise PermissionError("unverified transfer handback")
        common = dict(thread=current["thread"], attempt=current["handoff_attempt"])
        pending = ownership.apply_thread_event(conn, ownership.LeaseEvent(
            **common, event_id=return_id, kind="RETURN", actor=current["owner"],
            expected_epoch=current["owner_epoch"]))
        resumed = ownership.apply_thread_event(conn, ownership.LeaseEvent(
            **common, event_id=evidence, kind="RESUME", actor=dict(tenant_id=b.tenant_id, id=prior[0]),
            expected_epoch=pending["owner_epoch"]), resume_reader=self.resume_reader)
        revision = case_repository.take_over_ownership(
            conn, tenant_id=b.tenant_id, case_id=b.case_id, expected_owner_revision=case["owner_revision"],
            new_owner=dict(actor_kind="AI_AGENT", actor_id=prior[0]))
        updated = conn.execute("""UPDATE voice_session SET status='ACTIVE',case_owner_revision=%s
                                  WHERE tenant_id=%s AND id=%s AND status='CLOSED'""",
                               (revision, b.tenant_id, route.session_id))
        if updated.rowcount != 1:
            raise PermissionError("unverified transfer handback")
        return current["owner"]["id"], evidence, resumed["owner_epoch"]

    def _verify_resume(self, conn, current, event):
        """已提交的交還僅核對歷史及當次授權，不重建租約或增加案件版本。"""
        tenant = event.thread["tenant_id"]
        rows = conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id=%s AND aggregate_type='Thread'
               AND aggregate_id=%s AND event_type='Thread.LeaseEvent' AND schema_version='1.1'
               AND (payload->>'event_id'=%s OR (payload->>'kind' NOT IN ('BUSY', 'NO_ANSWER', 'DISCONNECT')
                    AND payload->'owner_epoch'=to_jsonb(%s::numeric))) LIMIT 2""",
            (tenant, event.thread["id"], event.event_id, event.expected_epoch + 1)).fetchall()
        payload = rows[0][0] if len(rows) == 1 else None
        if (not isinstance(payload, dict) or payload.get("event_id") != event.event_id or payload.get("kind") != event.kind
                or payload.get("actor") != event.actor or payload.get("attempt") != event.attempt
                or payload.get("accepted") is not None or payload.get("connected") is not None
                or payload.get("state") != "AI_ACTIVE" or type(payload.get("owner_epoch")) is not int
                or payload["owner_epoch"] != event.expected_epoch + 1
                or not isinstance(payload.get("reads"), dict)
                or set(payload["reads"]) != {"updates", "sources", "authorization", "work", "receipts"}):
            raise PermissionError("unverified transfer resume")
        # 舊參照只證明當時讀過。五項現在仍須用當次可信讀取器分別查證。
        def historical(name, *_):
            ref = payload["reads"].get(name)
            if not isinstance(ref, dict):
                raise PermissionError("missing handback evidence")
            return ref

        ownership.read_resume_evidence(event, historical)
        ownership.read_resume_evidence(event, self.resume_reader)
        ownership.check_ai_reply(current, tenant_id=tenant, now=ownership.database_now(conn),
                                 thread=event.thread, owner=event.actor, expected_epoch=event.expected_epoch + 1)

    def record(self, route, event, result, *, retain):
        key = str(uuid5(UUID(route.session_id), f"{event.connection_generation}:{event.source_event_id}"))
        with self.transaction(route) as conn:
            session, case = self._lock(conn, route)
            old = conn.execute("SELECT payload FROM outbox_event WHERE tenant_id=%s AND id=%s",
                               (event.tenant_id, key)).fetchone()
            if old:
                if old[0]["payload_hash"] != event.payload_hash or old[0]["kind"] != event.kind:
                    raise ValueError("conflicting media event")
                return
            local = route.local()
            metadata = dict(kind=event.kind, event_id=event.event_id, source_event_id=event.source_event_id,
                            case_id=case["id"], thread_id=route.binding.thread_id, owner_epoch=event.owner_epoch,
                            generation=event.connection_generation, sequence=event.sequence, item_id=event.item_id,
                            playback_generation=event.playback_generation, response_id=event.response_id,
                            call_id=event.call_id, payload_hash=event.payload_hash, tier=route.tier.value,
                            transport=route.transport.value, admission_epoch=route.admission_epoch,
                            identity_grant_id=route.identity_grant_id, subject_id=route.subject_id)
            if event.kind == "input_transcript":
                segment = self.segment(conn, route, event.source_event_id)
                if not isinstance(segment, Segment) or not event.item_id:
                    raise ValueError("missing trusted segment")
                turn_id = self.voice.record_turn(
                    conn, **local, status=segment.status, expected_demand_revision=case["demand_revision"],
                    expected_owner_revision=case["owner_revision"], transcript_ref=segment.transcript_ref if retain else None,
                    confirmed_fields=segment.confirmed_fields, quote_id=segment.quote_id,
                    confirmation_ref=segment.confirmation_ref)
                metadata.update(language=segment.language, confidence=segment.confidence, turn_id=turn_id,
                                demand_revision=case["demand_revision"], owner_revision=case["owner_revision"],
                                decision_id=segment.decision_id, business_key=segment.business_key)
            elif event.kind in ("barge_in_truncated", "playback_flushed", "response_cancelled") and "flush" in result:
                conn.execute("""UPDATE voice_playback SET status='INTERRUPTED'
                                WHERE tenant_id=%s AND session_id=%s AND status IN ('QUEUED','PLAYING')""",
                             (event.tenant_id, route.session_id))
            # 人工接通已關閉 AI 通話，後續媒體事件仍須寫入 outbox。
            elif event.kind in ("disconnected", "reconnecting") and session["status"] != "CLOSED":
                self.voice.disconnect_session(conn, **local)
            elif event.kind == "ended" and session["status"] != "CLOSED":
                self.voice.close_session(conn, **local)
            elif event.kind == "tool_proposal":
                outcome = result["result"]
                metadata.update(tool=outcome["tool_name"], outcome=outcome["outcome"],
                                operation_ref=outcome.get("operation_ref"), evidence=outcome["evidence_refs"],
                                receipt_id=outcome["data"].get("receipt_id"))
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=event.tenant_id, event_id=key, aggregate_type="VoiceGateway",
                aggregate_id=session["id"], event_type="VoiceGateway.Media", schema_version="1.0",
                payload=metadata, occurred_at=event.occurred_at, correlation_id=route.binding.thread_id)

    def _turn(self, conn, route, item, generation, key, tool):
        session, case = self._lock(conn, route)
        row = conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id=%s AND aggregate_type='VoiceGateway'
               AND aggregate_id=%s AND payload->>'kind' IN
                 ('input_transcript','input_speech_started','barge_in_truncated','playback_flushed','response_cancelled','disconnected','reconnecting')
               ORDER BY sequence DESC LIMIT 1""", (route.binding.tenant_id, route.session_id)).fetchone()
        latest = voice_repository.latest_turn(conn, **route.local())
        p = row[0] if row else {}
        if (not latest or session["status"] != "ACTIVE" or latest["status"] not in ("FINAL", "CONFIRMED")
                or p.get("turn_id") != latest["id"] or p["item_id"] != item or p["generation"] != generation
                or p["subject_id"] != route.subject_id or p["identity_grant_id"] != route.identity_grant_id
                or p["owner_epoch"] != route.owner_epoch or p["admission_epoch"] != route.admission_epoch
                or p["demand_revision"] != case["demand_revision"] or p["owner_revision"] != case["owner_revision"]
                or not voice_repository.ai_owns_case(case)):
            raise PermissionError("stale voice turn")
        if not isinstance(tool, str):
            raise ValueError("missing tool name")
        if tool.endswith(".propose"):
            if not key or key != p["business_key"] or p["confidence"] < self.voice._minimum_confidence:
                raise PermissionError("unverified proposal")
            if tool == "booking.propose":
                proof = p["decision_id"] and booking_confirmation(
                    conn, self.voice, **route.local(), decision_id=p["decision_id"], evidence_ref=latest["id"])
                if not proof or proof["subject"]["actor_id"] != route.subject_id:
                    raise PermissionError("unverified booking confirmation")
        elif key is not None:
            raise PermissionError("read must not reserve operation")
        return NativeTurn(latest["id"], item, generation, p["demand_revision"], p["owner_revision"],
                          key, p["decision_id"])

    def _canary_open(self, conn, route):
        b = route.binding
        tenant, environment = conversation_repository.scope(conn)
        return canary_open(conn, self.canary, tenant_id=tenant, environment=environment, thread_id=b.thread_id,
                           session_id=route.session_id, case_id=b.case_id,
                           owner_epoch=route.thread_epoch or route.owner_epoch)

    def turn(self, route, item, generation, key, tool, *, admit=True):
        """admit 是 Gateway 保留業務鍵前的檢查，停寫時只放行原鍵查核。

        保留後不再於此拒絕，由 execution 對照原鍵收據，分辨未送出與先前已受理。
        """
        with self.transaction(route) as conn:
            turn = self._turn(conn, route, item, generation, key, tool)
            if admit and tool != "receipt.lookup" and not self._canary_open(conn, route):
                raise CanaryClosed
            return turn

    def execution(self, route, turn, tool, *, deadline):
        """deadline 只交給唯讀工具。交易與收據查核沿用各自的逾時語意。"""
        options = self.agent_options(route)
        if options.get("read_tool") is not None:
            options = dict(options, read_tool=partial(options["read_tool"], deadline=deadline))

        def read(conn):
            if self._turn(conn, route, turn.item_id, turn.generation, turn.business_key, tool) != turn:
                raise PermissionError("turn replaced")
            view = options["read"](conn)
            route.check_view(view.binding)
            if (view.binding["demand_revision"] != turn.demand_revision
                    or view.binding["owner_revision"] != turn.owner_revision
                    or turn.business_key and (not view.operation or view.operation["business_key"] != turn.business_key)):
                raise PermissionError("stale operation")
            if tool == "receipt.lookup":
                # 查核用不到提案。一律移除，查核途中停寫才不會被當成內容已變。
                return replace(view, proposals=[])
            if self._canary_open(conn, route):
                return view
            # run_turn 只在送出前重讀。原鍵已有收據時讀回原結果，否則本次確定未送出。
            if not any(r.read_binding == view.binding and r.result["business_key"] == turn.business_key
                       for r in view.receipts):
                raise CanaryClosed
            return replace(view, proposals=[])
        return dict(options, read=read, transaction=lambda: self.transaction(route))

    def resume(self, route, challenge_id, proof):
        with self.transaction(route) as conn:
            self._lock(conn, route)
            return self.voice.resume_session(conn, **route.local(), challenge_id=challenge_id, proof=proof)


def playback_reference(*, route, access, now=None):
    """access is the current server ACL and manifest lookup, never provider request data."""
    grant = access(route)
    now = now or datetime.now(timezone.utc)
    if (not grant or grant["tenant_id"] != route.binding.tenant_id or grant["case_id"] != route.binding.case_id
            or grant["session_id"] != route.session_id or grant["recording_status"] != "RECORDING"
            or grant["role"] not in ("CASE_AGENT", "SUPERVISOR") or grant["purpose"] != "CASE_REVIEW"
            or grant["expires_at"] <= now or not grant["audio_ref"]):
        raise PermissionError("recording access denied")
    return grant["audio_ref"]
