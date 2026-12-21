"""Unit tests for services.billing.results.record_thread_usage_cost.

Simulates only the DB cursor/SQL boundary and billing_repository persistence;
executes the real validation, attribution, UUID replay, finalization,
reconciliation and audit functions.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest

from db.repository import billing_repository
from db.repository.errors import IdempotencyConflict, RepositoryError
from services.billing import results as billing_results
from services.billing.audit import case_counts
from services.billing.reconciliation import reconcile

T0 = datetime(2026, 2, 1, 10, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 2, 1, 10, 5, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 2, 2, 10, 0, 0, tzinfo=timezone.utc)
T_EARLY = datetime(2026, 2, 1, 9, 59, 0, tzinfo=timezone.utc)


def _uid() -> str:
    return str(uuid4())


def _norm(val: Any) -> str | None:
    if val is None:
        return None
    return str(UUID(str(val)))


class _Cursor:
    def __init__(self, rows: list[tuple[Any, ...]]):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeThreadDB:
    def __init__(self, tenant_id: str, isolation: str = "read committed"):
        self.tenant_id = tenant_id
        self.isolation = isolation
        self.thread_cases: set[tuple[str, str, str]] = set()
        self.case_conversations: set[tuple[str, str, str]] = set()
        self.channel_sessions: dict[tuple[str, str], dict[str, Any]] = {}
        self.conversation_events: dict[tuple[str, str], dict[str, Any]] = {}
        self.outbox_events: dict[tuple[str, str], dict[str, Any]] = {}
        self.voice_sessions: dict[tuple[str, str], dict[str, Any]] = {}
        self.voice_transfers: dict[tuple[str, str], dict[str, Any]] = {}
        self.async_media: dict[tuple[str, str], dict[str, Any]] = {}
        self.orders: dict[tuple[str, str], dict[str, Any]] = {}
        self.payments: list[dict[str, Any]] = []
        self.works: dict[tuple[str, str], dict[str, Any]] = {}
        self.work_events: list[dict[str, Any]] = []
        self.completion_evidence: list[dict[str, Any]] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        q = " ".join(sql.split())
        if "current_setting('app.tenant_id', true)" in q:
            return _Cursor([(self.tenant_id, self.isolation)])
        if "FROM conversation_event e JOIN channel_session s" in q:
            tenant, thread, ev_id = params[:3]
            ev = self.conversation_events.get((_norm(tenant), _norm(ev_id)))
            if not ev or ev["thread_id"] != _norm(thread):
                return _Cursor([])
            sess = self.channel_sessions.get((_norm(tenant), ev["session_id"]))
            if not sess or sess["thread_id"] != _norm(thread) or sess["conversation_id"] != ev["conversation_id"]:
                return _Cursor([])
            if "e.event_type IN ('AI_RESPONSE', 'HUMAN_RESPONSE')" in q:
                if ev["event_type"] not in ("AI_RESPONSE", "HUMAN_RESPONSE"):
                    return _Cursor([])
                return _Cursor([(ev["session_id"], ev["conversation_id"], ev["case_id"], ev["work_id"], ev["event_type"], sess["channel"])])
            if "e.event_type='HUMAN_RESPONSE'" in q:
                if ev["event_type"] != "HUMAN_RESPONSE":
                    return _Cursor([])
                return _Cursor([(ev["id"], ev["session_id"], ev["conversation_id"], ev["case_id"], ev["work_id"], sess["channel"], ev["occurred_at"])])
            links = ev.get("evidence_links") or []
            if "jsonb_array_length(e.envelope->'evidence_links') > 0" in q:
                if not links:
                    return _Cursor([])
                return _Cursor([(ev["id"], ev["session_id"], ev["conversation_id"], ev["case_id"], ev["work_id"], sess["channel"], ev["occurred_at"], len(links))])
            return _Cursor([(ev["id"], ev["session_id"], ev["conversation_id"], ev["case_id"], ev["work_id"], ev.get("task_id"), ev["event_type"], sess["channel"], ev["occurred_at"], len(links))])
        if "aggregate_type='CustomerReplyDelivery'" in q:
            tenant, reply_id, attempt_id = params
            ev = self.outbox_events.get((_norm(tenant), _norm(attempt_id)))
            if (not ev or ev["aggregate_type"] != "CustomerReplyDelivery"
                    or ev["aggregate_id"] != _norm(reply_id)
                    or ev["event_type"] != "Conversation.DeliveryAttemptRecorded"):
                return _Cursor([])
            return _Cursor([(ev["occurred_at"], ev["payload"])])
        if "aggregate_type='CustomerReplyDispatch'" in q:
            tenant, attempt_id, reply_id = params
            matches = [
                ev for ev in self.outbox_events.values()
                if (ev["tenant_id"] == _norm(tenant)
                    and ev["aggregate_type"] == "CustomerReplyDispatch"
                    and ev["aggregate_id"] == _norm(attempt_id)
                    and ev["event_type"] == "Conversation.DeliveryAttemptStarted"
                    and ev.get("causation_id") == _norm(reply_id))
            ]
            if not matches:
                return _Cursor([])
            matches.sort(key=lambda ev: (ev["occurred_at"], ev["id"]))
            return _Cursor([(matches[0]["occurred_at"],)])
        if "FROM channel_session s JOIN voice_session v" in q:
            tenant, thread, sid = params
            sess = self.channel_sessions.get((_norm(tenant), _norm(sid)))
            vs = self.voice_sessions.get((_norm(tenant), _norm(sid)))
            if not sess or not vs or sess["thread_id"] != _norm(thread) or sess["channel"] != "VOICE":
                return _Cursor([])
            return _Cursor([(sess["id"], sess["conversation_id"], vs["case_id"], vs["created_at"])])
        if "aggregate_type='VoiceGateway'" in q:
            tenant, ev_id, sid = params
            ev = self.outbox_events.get((_norm(tenant), _norm(ev_id)))
            if (not ev or ev["aggregate_type"] != "VoiceGateway"
                    or ev["aggregate_id"] != _norm(sid)
                    or ev["event_type"] != "VoiceGateway.Media"):
                return _Cursor([])
            return _Cursor([(ev["occurred_at"], ev["payload"])])
        if "FROM asynchronous_media_intake m JOIN thread_case tc" in q:
            tenant, thread, media_id = params
            m = self.async_media.get((_norm(tenant), _norm(media_id)))
            if not m or (_norm(tenant), _norm(thread), m["case_id"]) not in self.thread_cases:
                return _Cursor([])
            return _Cursor([(m["id"], m["case_id"], m["media_kind"], m["status"], m["created_at"])])
        if "FROM channel_session cs JOIN case_conversation cc" in q:
            case_id, tenant, thread, sid, case_id_check = params
            assert _norm(case_id) == _norm(case_id_check)
            sess = self.channel_sessions.get((_norm(tenant), _norm(sid)))
            if not sess or sess["thread_id"] != _norm(thread):
                return _Cursor([])
            if (_norm(tenant), _norm(case_id), sess["conversation_id"]) not in self.case_conversations:
                return _Cursor([])
            if sess.get("case_id") is not None and sess.get("case_id") != _norm(case_id):
                return _Cursor([])
            return _Cursor([(sess["channel"],)])
        if "SELECT channel FROM channel_session" in q:
            tenant, thread, sid = params
            sess = self.channel_sessions.get((_norm(tenant), _norm(sid)))
            if not sess or sess["thread_id"] != _norm(thread):
                return _Cursor([])
            return _Cursor([(sess["channel"],)])
        if "aggregate_type='VoiceQuery'" in q:
            tenant, ev_id, thread = params
            ev = self.outbox_events.get((_norm(tenant), _norm(ev_id)))
            if not ev or ev["aggregate_type"] != "VoiceQuery" or not ev["event_type"].startswith("VoiceQuery"):
                return _Cursor([])
            vs = self.voice_sessions.get((_norm(tenant), ev.get("correlation_id")))
            sess = self.channel_sessions.get((_norm(tenant), ev.get("correlation_id")))
            if not vs or not sess or sess["thread_id"] != _norm(thread):
                return _Cursor([])
            return _Cursor([(ev["id"], sess["id"], sess["conversation_id"], vs["case_id"], ev["event_type"], ev["occurred_at"])])
        if "aggregate_type='Thread' AND aggregate_id=%s" in q:
            tenant, thread, ev_id = params
            ev = self.outbox_events.get((_norm(tenant), _norm(ev_id)))
            if (not ev or ev["aggregate_type"] != "Thread"
                    or ev["aggregate_id"] != _norm(thread)
                    or ev["event_type"] != "Thread.LeaseEvent"
                    or (ev["payload"] or {}).get("state") not in ("HUMAN_REQUESTED", "HUMAN_QUEUED", "HUMAN_ACTIVE", "AI_RESUME_PENDING")):
                return _Cursor([])
            return _Cursor([(ev["occurred_at"], ev["payload"].get("state"), str(ev["payload"].get("owner_epoch")))])
        if "FROM voice_transfer vt JOIN voice_session vs" in q:
            tenant, tid, thread = params
            vt = self.voice_transfers.get((_norm(tenant), _norm(tid)))
            if not vt:
                return _Cursor([])
            vs = self.voice_sessions.get((_norm(tenant), vt["session_id"]))
            sess = self.channel_sessions.get((_norm(tenant), vt["session_id"]))
            if not vs or not sess or sess["thread_id"] != _norm(thread):
                return _Cursor([])
            return _Cursor([(vt["id"], sess["id"], sess["conversation_id"], vs["case_id"], vt["status"], vt["created_at"])])
        if "aggregate_type='Case' AND oe.event_type='Conversation.TAKEOVER'" in q:
            tenant, ev_id, thread = params
            ev = self.outbox_events.get((_norm(tenant), _norm(ev_id)))
            if (not ev or ev["aggregate_type"] != "Case"
                    or ev["event_type"] != "Conversation.TAKEOVER"
                    or (_norm(tenant), _norm(thread), ev["aggregate_id"]) not in self.thread_cases):
                return _Cursor([])
            return _Cursor([(ev["aggregate_id"], ev["occurred_at"])])
        if "SELECT 1 FROM thread_case" in q:
            tenant, thread, case_id = params
            ok = (_norm(tenant), _norm(thread), _norm(case_id)) in self.thread_cases
            return _Cursor([(1,)]) if ok else _Cursor([])
        if "SELECT status FROM order_record" in q:
            tenant, order_id, case_id = params
            o = self.orders.get((_norm(tenant), _norm(order_id)))
            if not o or o["case_id"] != _norm(case_id):
                return _Cursor([])
            return _Cursor([(o["status"],)])
        if "SELECT w.status, EXISTS" in q:
            tenant, work_id, case_id = params
            w = self.works.get((_norm(tenant), _norm(work_id)))
            if not w or w["case_id"] != _norm(case_id):
                return _Cursor([])
            taken = any(
                e["tenant_id"] == _norm(tenant) and e["work_id"] == _norm(work_id) and e["event_type"] == "work.taken_over"
                for e in self.work_events
            )
            return _Cursor([(w["status"], taken)])
        if "JOIN completion_evidence e" in q:
            tenant, case_id = params
            for w in self.works.values():
                if w["tenant_id"] == _norm(tenant) and w["case_id"] == _norm(case_id) and w["status"] == "COMPLETED":
                    if any(
                        ce["tenant_id"] == _norm(tenant) and ce["work_id"] == w["id"] and ce["verified_at"] is not None
                        for ce in self.completion_evidence
                    ):
                        return _Cursor([(1,)])
            return _Cursor([])
        if "FROM payment WHERE tenant_id=%s AND order_id=%s" in q:
            tenant, order_id = params
            hit = any(
                p["tenant_id"] == _norm(tenant) and p["order_id"] == _norm(order_id) and p["captured"] > 0
                for p in self.payments
            )
            return _Cursor([(1,)]) if hit else _Cursor([])
        raise AssertionError(f"Unexpected SQL: {q}")


class _FakeCostRepo:
    def __init__(self):
        self.rows: list[dict[str, Any]] = []

    def record_operational_cost(self, conn, **kwargs):
        tenant_id = _norm(kwargs["tenant_id"])
        bkey = kwargs["business_key"]
        final_key = f"{bkey}:final"
        identity_fields = ("case_id", "order_id", "request_hash", "cost_kind", "outcome", "manual_remediation", "unit")
        existing = next((r for r in self.rows if r["tenant_id"] == tenant_id and r["business_key"] == bkey), None)
        incoming = {
            "tenant_id": tenant_id,
            "id": _norm(kwargs["cost_id"]),
            "case_id": _norm(kwargs["case_id"]),
            "order_id": _norm(kwargs["order_id"]),
            "business_key": bkey,
            "request_hash": kwargs["request_hash"],
            "cost_kind": kwargs["cost_kind"],
            "outcome": kwargs["outcome"],
            "cost_status": kwargs["cost_status"],
            "manual_remediation": kwargs["manual_remediation"],
            "quantity": Decimal(str(kwargs["quantity"])),
            "unit": kwargs["unit"],
            "amount_minor_units": kwargs["amount_minor_units"],
            "currency": kwargs["currency"],
            "currency_scale_ref": kwargs["currency_scale_ref"],
            "provider_usage_ref": kwargs["provider_usage_ref"],
            "occurred_at": kwargs["occurred_at"],
            "evidence": kwargs["evidence"],
            "supersedes_cost_id": None,
        }
        if existing is not None:
            same = all(existing[f] == incoming[f] for f in (*identity_fields, "quantity", "cost_status", "amount_minor_units", "currency", "currency_scale_ref", "provider_usage_ref"))
            if same:
                return dict(existing)
            if existing["cost_status"] == "INCOMPLETE" and incoming["cost_status"] == "ACTUAL":
                if any(existing[f] != incoming[f] for f in (*identity_fields, "quantity")):
                    raise IdempotencyConflict("identity mismatch on finalization")
                final = next((r for r in self.rows if r["tenant_id"] == tenant_id and r["business_key"] == final_key), None)
                if final is not None:
                    if all(final[f] == incoming[f] for f in (*identity_fields, "quantity", "amount_minor_units", "currency", "currency_scale_ref", "provider_usage_ref")):
                        return dict(final)
                    raise IdempotencyConflict("conflicting finalization")
                if datetime.fromisoformat(incoming["occurred_at"]) < datetime.fromisoformat(existing["occurred_at"]):
                    raise RepositoryError("correction precedes original")
                incoming["business_key"] = final_key
                incoming["supersedes_cost_id"] = existing["id"]
                self.rows.append(incoming)
                return dict(incoming)
            raise IdempotencyConflict("cost business key conflict")
        if incoming["provider_usage_ref"] is not None:
            if any(r["tenant_id"] == tenant_id and r["provider_usage_ref"] == incoming["provider_usage_ref"] for r in self.rows):
                raise IdempotencyConflict("duplicate provider usage ref")
        self.rows.append(incoming)
        return dict(incoming)


def _seed_thread(db: _FakeThreadDB):
    t = db.tenant_id
    thread = _uid()
    case = _uid()
    line_conv, line_sess = _uid(), _uid()
    voice_conv, voice_sess = _uid(), _uid()
    db.thread_cases.add((t, thread, case))
    db.case_conversations.add((t, case, line_conv))
    db.case_conversations.add((t, case, voice_conv))
    db.channel_sessions[(t, line_sess)] = {"id": line_sess, "thread_id": thread, "conversation_id": line_conv, "channel": "LINE", "case_id": None}
    db.channel_sessions[(t, voice_sess)] = {"id": voice_sess, "thread_id": thread, "conversation_id": voice_conv, "channel": "VOICE", "case_id": case}
    db.voice_sessions[(t, voice_sess)] = {"id": voice_sess, "case_id": case, "created_at": T0}
    return thread, case, line_conv, line_sess, voice_conv, voice_sess


def test_all_six_thread_usage_sources_and_reconcile(monkeypatch):
    tenant = _uid()
    db = _FakeThreadDB(tenant)
    repo = _FakeCostRepo()
    monkeypatch.setattr(billing_results, "repo", repo)

    thread, case, line_conv, line_sess, voice_conv, voice_sess = _seed_thread(db)

    ai_ev = _uid()
    db.conversation_events[(tenant, ai_ev)] = {
        "id": ai_ev, "thread_id": thread, "session_id": line_sess, "conversation_id": line_conv,
        "case_id": case, "work_id": None, "event_type": "AI_RESPONSE",
        "occurred_at": T0.isoformat(), "evidence_links": [{"evidence_ref": {"id": _uid()}}],
    }
    human_ev = _uid()
    db.conversation_events[(tenant, human_ev)] = {
        "id": human_ev, "thread_id": thread, "session_id": line_sess, "conversation_id": line_conv,
        "case_id": case, "work_id": None, "event_type": "HUMAN_RESPONSE",
        "occurred_at": T0.isoformat(), "evidence_links": [],
    }
    del_fail, del_ok = _uid(), _uid()
    db.outbox_events[(tenant, del_fail)] = {
        "id": del_fail, "tenant_id": tenant, "aggregate_type": "CustomerReplyDelivery",
        "aggregate_id": ai_ev, "event_type": "Conversation.DeliveryAttemptRecorded",
        "occurred_at": T0, "payload": {"status": "FAILED"},
    }
    db.outbox_events[(tenant, del_ok)] = {
        "id": del_ok, "tenant_id": tenant, "aggregate_type": "CustomerReplyDelivery",
        "aggregate_id": ai_ev, "event_type": "Conversation.DeliveryAttemptRecorded",
        "occurred_at": T1, "payload": {"status": "DELIVERED"},
    }
    media_gen1, media_gen2 = _uid(), _uid()
    for mid, gen in ((media_gen1, 1), (media_gen2, 2)):
        db.outbox_events[(tenant, mid)] = {
            "id": mid, "tenant_id": tenant, "aggregate_type": "VoiceGateway",
            "aggregate_id": voice_sess, "event_type": "VoiceGateway.Media",
            "occurred_at": T0, "payload": {"kind": "ended", "generation": gen, "call_id": "call-1"},
        }
    async_id = _uid()
    db.async_media[(tenant, async_id)] = {
        "id": async_id, "case_id": case, "media_kind": "AUDIO_MESSAGE", "status": "READY", "created_at": T0,
    }
    voice_query_id = _uid()
    db.outbox_events[(tenant, voice_query_id)] = {
        "id": voice_query_id, "tenant_id": tenant, "aggregate_type": "VoiceQuery",
        "aggregate_id": _uid(), "correlation_id": voice_sess, "event_type": "VoiceQueryCompleted",
        "occurred_at": T0, "payload": {},
    }
    lease_ev_id = _uid()
    db.outbox_events[(tenant, lease_ev_id)] = {
        "id": lease_ev_id, "tenant_id": tenant, "aggregate_type": "Thread",
        "aggregate_id": thread, "event_type": "Thread.LeaseEvent",
        "occurred_at": T0, "payload": {"state": "HUMAN_ACTIVE", "owner_epoch": 3},
    }
    transfer_id = _uid()
    db.voice_transfers[(tenant, transfer_id)] = {
        "id": transfer_id, "session_id": voice_sess, "status": "CONNECTED", "created_at": T0,
    }

    # 1. CONVERSATION_EVENT (MODEL) + replay with UUID alias
    model_usage = _uid()
    r1 = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev,
        usage_id=model_usage, cost_kind="MODEL", quantity=1200, unit="tokens",
        observed_at=T1, amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="llm-1",
    )
    r1_replay = billing_results.record_thread_usage_cost(
        db, thread_id=thread.upper(), source_kind="CONVERSATION_EVENT", source_ref_id=UUID(ai_ev).hex,
        usage_id=model_usage.upper(), cost_kind="MODEL", quantity=1200, unit="tokens",
        observed_at=T1, amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="llm-1",
    )
    assert r1["id"] == r1_replay["id"]
    assert r1["outcome"] == "UNCONVERTED"
    assert r1["evidence"]["channel"] == "LINE"

    # 2. REPLY_DELIVERY (failed attempt + resent delivered attempt)
    billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="REPLY_DELIVERY", source_ref_id=del_fail, reply_event_id=ai_ev,
        usage_id=_uid(), cost_kind="MESSAGE", quantity=1, unit="message",
        observed_at=T1, amount_minor_units=2, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="line-fail-1",
    )
    msg_ok = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="REPLY_DELIVERY", source_ref_id=del_ok, reply_event_id=ai_ev,
        usage_id=_uid(), cost_kind="MESSAGE", quantity=1, unit="message",
        observed_at=T1, amount_minor_units=2, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="line-ok-1",
    )
    assert msg_ok["evidence"]["delivery_status"] == "DELIVERED"

    # 3. VOICE_MEDIA across reconnect generations 1 -> 2
    v1 = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="VOICE_MEDIA", source_ref_id=media_gen1,
        session_id=voice_sess, usage_id=_uid(), cost_kind="VOICE", quantity=3, unit="minutes",
        observed_at=T1, amount_minor_units=45, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="sip-g1",
    )
    v2 = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="VOICE_MEDIA", source_ref_id=media_gen2,
        session_id=voice_sess, usage_id=_uid(), cost_kind="VOICE", quantity=2, unit="minutes",
        observed_at=T1, amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="sip-g2",
    )
    assert v1["evidence"]["generation"] == 1 and v2["evidence"]["generation"] == 2

    # 4. ASYNC_MEDIA
    a1 = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="ASYNC_MEDIA", source_ref_id=async_id,
        usage_id=_uid(), cost_kind="VOICE", quantity=1, unit="audio_file",
        observed_at=T1, amount_minor_units=10, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="stt-1",
    )
    assert a1["evidence"]["channel"] == "ASYNC_MEDIA" and a1["evidence"]["media_kind"] == "AUDIO_MESSAGE"

    # 5. KNOWLEDGE_RETRIEVAL (evidence_links + VoiceQuery)
    q_line = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="KNOWLEDGE_RETRIEVAL", source_ref_id=ai_ev,
        usage_id=_uid(), cost_kind="QUERY", quantity=1, unit="query",
        observed_at=T1, amount_minor_units=5, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="rag-line-1",
    )
    q_voice = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="KNOWLEDGE_RETRIEVAL", source_ref_id=voice_query_id,
        usage_id=_uid(), cost_kind="QUERY", quantity=1, unit="query",
        observed_at=T1, amount_minor_units=5, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="rag-voice-1",
    )
    assert q_line["evidence"]["channel"] == "LINE" and q_voice["evidence"]["channel"] == "VOICE"

    # 6. HUMAN_HANDOFF (Thread.LeaseEvent, voice_transfer, HUMAN_RESPONSE)
    h1 = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="HUMAN_HANDOFF", source_ref_id=lease_ev_id,
        case_id=case, usage_id=_uid(), cost_kind="HUMAN", quantity=10, unit="minutes",
        observed_at=T1, amount_minor_units=100, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="staff-lease-1",
    )
    h2 = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="HUMAN_HANDOFF", source_ref_id=transfer_id,
        usage_id=_uid(), cost_kind="HUMAN", quantity=5, unit="minutes",
        observed_at=T1, amount_minor_units=50, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="staff-tr-1",
    )
    h3 = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="HUMAN_HANDOFF", source_ref_id=human_ev,
        usage_id=_uid(), cost_kind="HUMAN", quantity=2, unit="minutes",
        observed_at=T1, amount_minor_units=20, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="staff-ev-1",
    )
    assert all(row["manual_remediation"] is True for row in (h1, h2, h3))

    assert len(repo.rows) == 11
    report = reconcile([], repo.rows)[tenant]
    assert report["missing_count"] == 0
    metrics = report["groups"][("TWD", "twd-v1")]
    assert metrics["AI_COST"]["amount_minor_units"] == 30
    assert metrics["MESSAGE"]["amount_minor_units"] == 4
    assert metrics["VOICE"]["amount_minor_units"] == 85
    assert metrics["QUERY"]["amount_minor_units"] == 10
    assert metrics["HUMAN"]["amount_minor_units"] == 170
    assert case_counts(repo.rows)["manual_case_count"] == 1
    assert case_counts(repo.rows)["automatic_success_case_count"] == 0


def test_incomplete_usage_finalizes_without_zero_fill_and_rejects_bad_attributions(monkeypatch):
    tenant = _uid()
    db = _FakeThreadDB(tenant)
    repo = _FakeCostRepo()
    monkeypatch.setattr(billing_results, "repo", repo)

    thread, case, line_conv, line_sess, voice_conv, voice_sess = _seed_thread(db)
    other_thread = _uid()
    other_case = _uid()
    db.thread_cases.add((tenant, other_thread, other_case))

    ai_ev = _uid()
    db.conversation_events[(tenant, ai_ev)] = {
        "id": ai_ev, "thread_id": thread, "session_id": line_sess, "conversation_id": line_conv,
        "case_id": case, "work_id": None, "event_type": "AI_RESPONSE",
        "occurred_at": T0.isoformat(), "evidence_links": [],
    }
    usage_id = _uid()
    inc = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev,
        usage_id=usage_id, cost_kind="MODEL", quantity=500, unit="tokens", observed_at=T1,
    )
    assert inc["cost_status"] == "INCOMPLETE" and inc["amount_minor_units"] is None and inc["currency"] is None
    report_inc = reconcile([], repo.rows)[tenant]
    assert report_inc["missing_count"] == 1

    # Finalize via same usage_id
    fin = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev,
        usage_id=usage_id, cost_kind="MODEL", quantity=500, unit="tokens", observed_at=T2,
        amount_minor_units=18, currency="TWD", currency_scale_ref="twd-v1", provider_usage_ref="llm-fin-1",
    )
    assert fin["supersedes_cost_id"] == inc["id"] and fin["cost_status"] == "ACTUAL"
    report_fin = reconcile([], repo.rows)[tenant]
    assert report_fin["missing_count"] == 0
    assert report_fin["groups"][("TWD", "twd-v1")]["AI_COST"]["amount_minor_units"] == 18
    assert report_fin["groups"][("TWD", "twd-v1")]["AI_COST"]["supersedes"][fin["id"]] == inc["id"]

    # Negative checks fail closed with zero additional rows
    before = len(repo.rows)
    with pytest.raises(RepositoryError):
        billing_results.record_thread_usage_cost(
            db, thread_id=other_thread, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev,
            usage_id=_uid(), cost_kind="MODEL", quantity=10, unit="tokens", observed_at=T1,
        )
    with pytest.raises(RepositoryError):
        billing_results.record_thread_usage_cost(
            db, thread_id=thread, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev,
            usage_id=_uid(), cost_kind="MODEL", quantity=10, unit="tokens", observed_at=T_EARLY,
        )
    with pytest.raises(ValueError):
        billing_results.record_thread_usage_cost(
            db, thread_id=thread, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev,
            usage_id=_uid(), cost_kind="VOICE", quantity=1, unit="minutes", observed_at=T1,
        )
    with pytest.raises(RepositoryError):
        billing_results.record_thread_usage_cost(
            db, thread_id=thread, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev,
            usage_id=_uid(), cost_kind="MODEL", quantity=10, unit="tokens", observed_at=T1,
            outcome="SUCCEEDED",
        )
    with pytest.raises(ValueError):
        billing_results.record_thread_usage_cost(
            db, thread_id=thread, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev,
            usage_id=_uid(), cost_kind="MODEL", quantity=10, unit="tokens", observed_at=T1,
            currency="TWD",
        )
    with pytest.raises(RepositoryError):
        billing_results.record_thread_usage_cost(
            db, thread_id=thread, source_kind="KNOWLEDGE_RETRIEVAL", source_ref_id=ai_ev,
            usage_id=_uid(), cost_kind="QUERY", quantity=1, unit="query", observed_at=T1,
        )
    assert len(repo.rows) == before


def test_reply_delivery_keeps_stable_start_time_across_receipt_replay_and_finalization(monkeypatch):
    tenant = _uid()
    db = _FakeThreadDB(tenant)
    repo = _FakeCostRepo()
    monkeypatch.setattr(billing_results, "repo", repo)

    thread, case, line_conv, line_sess, voice_conv, voice_sess = _seed_thread(db)
    ai_ev = _uid()
    db.conversation_events[(tenant, ai_ev)] = {
        "id": ai_ev, "thread_id": thread, "session_id": line_sess, "conversation_id": line_conv,
        "case_id": case, "work_id": None, "event_type": "AI_RESPONSE",
        "occurred_at": T0.isoformat(), "evidence_links": [],
    }
    attempt_id = _uid()
    started_id = _uid()
    db.outbox_events[(tenant, started_id)] = {
        "id": started_id, "tenant_id": tenant, "aggregate_type": "CustomerReplyDispatch",
        "aggregate_id": attempt_id, "event_type": "Conversation.DeliveryAttemptStarted",
        "causation_id": ai_ev, "occurred_at": T0, "payload": {},
    }
    usage_id = _uid()

    # Before start rejected with zero rows
    with pytest.raises(RepositoryError, match="耗用觀測時間早於回覆投遞嘗試時間"):
        billing_results.record_thread_usage_cost(
            db, thread_id=thread, source_kind="REPLY_DELIVERY", source_ref_id=attempt_id,
            reply_event_id=ai_ev, usage_id=usage_id, cost_kind="MESSAGE",
            quantity=1, unit="message", observed_at=T_EARLY,
        )
    assert len(repo.rows) == 0

    # Record INCOMPLETE at T0 before receipt arrives
    inc = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="REPLY_DELIVERY", source_ref_id=attempt_id,
        reply_event_id=ai_ev, usage_id=usage_id, cost_kind="MESSAGE",
        quantity=1, unit="message", observed_at=T0,
    )
    assert inc["cost_status"] == "INCOMPLETE" and len(repo.rows) == 1

    # Receipt arrives later at T1 (services/conversations/delivery.py writes two events at different times)
    db.outbox_events[(tenant, attempt_id)] = {
        "id": attempt_id, "tenant_id": tenant, "aggregate_type": "CustomerReplyDelivery",
        "aggregate_id": ai_ev, "event_type": "Conversation.DeliveryAttemptRecorded",
        "causation_id": ai_ev, "occurred_at": T1, "payload": {"status": "DELIVERED"},
    }

    # Exact same replay at T0 must succeed and return the same row
    replayed = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="REPLY_DELIVERY", source_ref_id=attempt_id,
        reply_event_id=ai_ev, usage_id=usage_id, cost_kind="MESSAGE",
        quantity=1, unit="message", observed_at=T0,
    )
    assert replayed["id"] == inc["id"] and len(repo.rows) == 1

    # Before start is still rejected after receipt arrives
    with pytest.raises(RepositoryError, match="耗用觀測時間早於回覆投遞嘗試時間"):
        billing_results.record_thread_usage_cost(
            db, thread_id=thread, source_kind="REPLY_DELIVERY", source_ref_id=attempt_id,
            reply_event_id=ai_ev, usage_id=_uid(), cost_kind="MESSAGE",
            quantity=1, unit="message", observed_at=T_EARLY,
        )
    assert len(repo.rows) == 1

    # Finalize with actual cost at T2 preserves supersedes chain and delivery_status
    fin = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="REPLY_DELIVERY", source_ref_id=attempt_id,
        reply_event_id=ai_ev, usage_id=usage_id, cost_kind="MESSAGE",
        quantity=1, unit="message", observed_at=T2,
        amount_minor_units=2, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="line-attempt-fin",
    )
    assert fin["cost_status"] == "ACTUAL"
    assert fin["supersedes_cost_id"] == inc["id"]
    assert fin["evidence"]["delivery_status"] == "DELIVERED"
    assert len(repo.rows) == 2

    fin_replay = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="REPLY_DELIVERY", source_ref_id=attempt_id,
        reply_event_id=ai_ev, usage_id=usage_id, cost_kind="MESSAGE",
        quantity=1, unit="message", observed_at=T2,
        amount_minor_units=2, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="line-attempt-fin",
    )
    assert fin_replay["id"] == fin["id"] and len(repo.rows) == 2


def test_session_case_attribution_blocks_cross_case_bleed_and_allows_shared_rooms(monkeypatch):
    tenant = _uid()
    db = _FakeThreadDB(tenant)
    repo = _FakeCostRepo()
    monkeypatch.setattr(billing_results, "repo", repo)

    thread, case_a, conv_line_a, sess_line_a, conv_voice_a, sess_voice_a = _seed_thread(db)
    case_b = _uid()
    conv_web_b, sess_web_b = _uid(), _uid()
    conv_shared, sess_shared_email, sess_pinned_shared = _uid(), _uid(), _uid()
    db.thread_cases.add((tenant, thread, case_b))
    db.case_conversations.update({
        (tenant, case_b, conv_web_b),
        (tenant, case_a, conv_shared),
        (tenant, case_b, conv_shared),
    })
    db.channel_sessions[(tenant, sess_web_b)] = {
        "id": sess_web_b, "thread_id": thread, "conversation_id": conv_web_b, "channel": "WEB", "case_id": None,
    }
    db.channel_sessions[(tenant, sess_shared_email)] = {
        "id": sess_shared_email, "thread_id": thread, "conversation_id": conv_shared, "channel": "EMAIL", "case_id": None,
    }
    db.channel_sessions[(tenant, sess_pinned_shared)] = {
        "id": sess_pinned_shared, "thread_id": thread, "conversation_id": conv_shared, "channel": "EMAIL", "case_id": case_a,
    }

    async_b = _uid()
    db.async_media[(tenant, async_b)] = {
        "id": async_b, "case_id": case_b, "media_kind": "AUDIO_MESSAGE", "status": "READY", "created_at": T0,
    }
    async_a = _uid()
    db.async_media[(tenant, async_a)] = {
        "id": async_a, "case_id": case_a, "media_kind": "AUDIO_MESSAGE", "status": "READY", "created_at": T0,
    }
    lease_ev = _uid()
    db.outbox_events[(tenant, lease_ev)] = {
        "id": lease_ev, "tenant_id": tenant, "aggregate_type": "Thread",
        "aggregate_id": thread, "event_type": "Thread.LeaseEvent",
        "occurred_at": T0, "payload": {"state": "HUMAN_ACTIVE", "owner_epoch": 2},
    }
    takeover_b = _uid()
    db.outbox_events[(tenant, takeover_b)] = {
        "id": takeover_b, "tenant_id": tenant, "aggregate_type": "Case",
        "aggregate_id": case_b, "event_type": "Conversation.TAKEOVER",
        "occurred_at": T0, "payload": {},
    }
    ev_line_a_null_case = _uid()
    db.conversation_events[(tenant, ev_line_a_null_case)] = {
        "id": ev_line_a_null_case, "thread_id": thread, "session_id": sess_line_a,
        "conversation_id": conv_line_a, "case_id": None, "work_id": None,
        "event_type": "AI_RESPONSE", "occurred_at": T0.isoformat(), "evidence_links": [],
    }

    # All cross-case session mismatches must fail closed with zero writes
    for bad_sess in (sess_voice_a, sess_line_a, sess_pinned_shared):
        with pytest.raises(RepositoryError):
            billing_results.record_thread_usage_cost(
                db, thread_id=thread, source_kind="ASYNC_MEDIA", source_ref_id=async_b,
                case_id=case_b, session_id=bad_sess, usage_id=_uid(), cost_kind="VOICE",
                quantity=1, unit="audio_file", observed_at=T1,
            )
        with pytest.raises(RepositoryError):
            billing_results.record_thread_usage_cost(
                db, thread_id=thread, source_kind="HUMAN_HANDOFF", source_ref_id=lease_ev,
                case_id=case_b, session_id=bad_sess, usage_id=_uid(), cost_kind="HUMAN",
                quantity=1, unit="minutes", observed_at=T1,
            )
        with pytest.raises(RepositoryError):
            billing_results.record_thread_usage_cost(
                db, thread_id=thread, source_kind="HUMAN_HANDOFF", source_ref_id=takeover_b,
                case_id=case_b, session_id=bad_sess, usage_id=_uid(), cost_kind="HUMAN",
                quantity=1, unit="minutes", observed_at=T1,
            )
    with pytest.raises(RepositoryError):
        billing_results.record_thread_usage_cost(
            db, thread_id=thread, source_kind="CONVERSATION_EVENT", source_ref_id=ev_line_a_null_case,
            case_id=case_b, usage_id=_uid(), cost_kind="MODEL",
            quantity=100, unit="tokens", observed_at=T1,
        )
    assert len(repo.rows) == 0

    # Valid own-room, shared-room, and pinned-own-case attributions succeed
    r_web = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="ASYNC_MEDIA", source_ref_id=async_b,
        case_id=case_b, session_id=sess_web_b, usage_id=_uid(), cost_kind="VOICE",
        quantity=1, unit="audio_file", observed_at=T1,
    )
    r_shared = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="ASYNC_MEDIA", source_ref_id=async_b,
        case_id=case_b, session_id=sess_shared_email, usage_id=_uid(), cost_kind="VOICE",
        quantity=1, unit="audio_file", observed_at=T1,
    )
    r_pinned = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="ASYNC_MEDIA", source_ref_id=async_a,
        case_id=case_a, session_id=sess_pinned_shared, usage_id=_uid(), cost_kind="VOICE",
        quantity=1, unit="audio_file", observed_at=T1,
    )
    r_lease = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="HUMAN_HANDOFF", source_ref_id=lease_ev,
        case_id=case_b, session_id=sess_shared_email, usage_id=_uid(), cost_kind="HUMAN",
        quantity=2, unit="minutes", observed_at=T1,
    )
    r_takeover = billing_results.record_thread_usage_cost(
        db, thread_id=thread, source_kind="HUMAN_HANDOFF", source_ref_id=takeover_b,
        case_id=case_b, session_id=sess_web_b, usage_id=_uid(), cost_kind="HUMAN",
        quantity=2, unit="minutes", observed_at=T1,
    )
    assert r_web["evidence"]["channel"] == "WEB" and r_web["case_id"] == case_b
    assert r_shared["evidence"]["channel"] == "EMAIL" and r_shared["case_id"] == case_b
    assert r_pinned["evidence"]["channel"] == "EMAIL" and r_pinned["case_id"] == case_a
    assert r_lease["evidence"]["channel"] == "EMAIL" and r_lease["case_id"] == case_b
    assert r_takeover["evidence"]["channel"] == "WEB" and r_takeover["case_id"] == case_b
    assert len(repo.rows) == 5


class _FakeCostSQLDB(_FakeThreadDB):
    """Simulates only SQL cursor reads/writes and advisory locks for operational_cost_record."""

    def __init__(self, tenant_id: str, isolation: str = "read committed"):
        super().__init__(tenant_id, isolation=isolation)
        self.cost_rows: list[dict[str, Any]] = []

    def _cost_tuple(self, row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row[col] for col in billing_repository._COST_COLUMNS)

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        q = " ".join(sql.split())
        if q == "SELECT %s::uuid::text, %s::uuid::text, %s::uuid::text":
            return _Cursor([tuple(_norm(p) for p in params)])
        if q.startswith("SELECT pg_advisory_xact_lock"):
            return _Cursor([(None,)])
        if q == "SELECT %s::timestamptz < %s::timestamptz":
            a = datetime.fromisoformat(str(params[0]).replace("Z", "+00:00"))
            b = datetime.fromisoformat(str(params[1]).replace("Z", "+00:00"))
            return _Cursor([(a < b,)])
        if "SELECT 1 FROM order_record WHERE tenant_id=%s AND id=%s AND case_id=%s" in q:
            tenant, order_id, case_id = _norm(params[0]), _norm(params[1]), _norm(params[2])
            o = self.orders.get((tenant, order_id))
            return _Cursor([(1,)]) if o and o["case_id"] == case_id else _Cursor([])
        if "FROM operational_cost_record WHERE tenant_id=%s AND business_key=%s" in q:
            tenant, bkey = _norm(params[0]), params[1]
            rows = [
                self._cost_tuple(r) for r in self.cost_rows
                if r["tenant_id"] == tenant and r["business_key"] == bkey
            ]
            return _Cursor(rows)
        if "FROM operational_cost_record WHERE tenant_id=%s AND provider_usage_ref=%s" in q:
            tenant, ref = _norm(params[0]), params[1]
            rows = [
                self._cost_tuple(r) for r in self.cost_rows
                if r["tenant_id"] == tenant and r["provider_usage_ref"] == ref
            ]
            return _Cursor(rows)
        if q.startswith("INSERT INTO operational_cost_record"):
            is_final = "ON CONFLICT DO NOTHING" in q
            row = {
                "tenant_id": _norm(params[0]),
                "id": _norm(params[1]),
                "case_id": _norm(params[2]),
                "order_id": _norm(params[3]),
                "business_key": params[4],
                "request_hash": params[5],
                "cost_kind": params[6],
                "outcome": params[7],
                "cost_status": params[8],
                "manual_remediation": params[9],
                "quantity": params[10],
                "unit": params[11],
                "amount_minor_units": params[12],
                "currency": params[13],
                "currency_scale_ref": params[14],
                "provider_usage_ref": params[15],
                "occurred_at": params[16],
                "evidence": json.loads(params[17]),
                "supersedes_cost_id": _norm(params[18]) if is_final else None,
                "created_at": T2.isoformat(),
            }
            conflict = any(
                r["tenant_id"] == row["tenant_id"] and (
                    r["business_key"] == row["business_key"]
                    or (
                        row["provider_usage_ref"] is not None
                        and row["cost_status"] != "INCOMPLETE"
                        and r["cost_status"] != "INCOMPLETE"
                        and r["provider_usage_ref"] == row["provider_usage_ref"]
                    )
                )
                for r in self.cost_rows
            )
            if conflict:
                if is_final:
                    return _Cursor([])
                raise AssertionError(f"Unexpected unique conflict on non-final insert: {row['business_key']}")
            self.cost_rows.append(row)
            return _Cursor([self._cost_tuple(row)])
        return super().execute(sql, params)


def test_same_channel_session_binding_replay_and_correction_via_real_repo():
    t, A, X, C, S1, S2, M, U = [str(UUID(int=i)) for i in range(1, 9)]
    L = _uid()
    TK = _uid()
    db = _FakeCostSQLDB(t)
    db.thread_cases.add((t, X, A))
    db.case_conversations.add((t, A, C))
    db.channel_sessions[(t, S1)] = {"id": S1, "thread_id": X, "conversation_id": C, "channel": "LINE", "case_id": None}
    db.channel_sessions[(t, S2)] = {"id": S2, "thread_id": X, "conversation_id": C, "channel": "LINE", "case_id": None}
    db.async_media[(t, M)] = {"id": M, "case_id": A, "media_kind": "AUDIO_MESSAGE", "status": "READY", "created_at": T0}
    db.outbox_events[(t, L)] = {
        "id": L, "tenant_id": t, "aggregate_type": "Thread",
        "aggregate_id": X, "event_type": "Thread.LeaseEvent",
        "occurred_at": T0, "payload": {"state": "HUMAN_ACTIVE", "owner_epoch": 1},
    }
    db.outbox_events[(t, TK)] = {
        "id": TK, "tenant_id": t, "aggregate_type": "Case",
        "aggregate_id": A, "event_type": "Conversation.TAKEOVER",
        "occurred_at": T0, "payload": {},
    }

    cases = [
        ("ASYNC_MEDIA", M, U, "MODEL", 1, "token", None, "p1"),
        ("HUMAN_HANDOFF", L, _uid(), "HUMAN", 5, "minutes", A, "p-lease"),
        ("HUMAN_HANDOFF", TK, _uid(), "HUMAN", 5, "minutes", A, "p-takeover"),
    ]
    for source_kind, ref_id, usage_id, cost_kind, qty, unit, case_id, prov_ref in cases:
        before = len(db.cost_rows)
        common = dict(
            thread_id=X, source_kind=source_kind, source_ref_id=ref_id,
            usage_id=usage_id, cost_kind=cost_kind, quantity=qty, unit=unit,
            case_id=case_id,
        )
        orig = billing_results.record_thread_usage_cost(
            db, **common, session_id=S1, observed_at=T1,
        )
        assert orig["evidence"]["channel"] == "LINE"
        assert orig["evidence"]["session_id"] == S1
        assert len(db.cost_rows) == before + 1

        # Same session UUID aliases replay the exact original row
        for alias in (S1.upper(), UUID(S1).hex):
            replayed = billing_results.record_thread_usage_cost(
                db, **common, session_id=alias, observed_at=T1,
            )
            assert replayed == orig
            assert len(db.cost_rows) == before + 1

        # Same-channel different session or omitted session rejected on replay & correction
        for bad_sess in (S2, None):
            with pytest.raises(IdempotencyConflict):
                billing_results.record_thread_usage_cost(
                    db, **common, session_id=bad_sess, observed_at=T1,
                )
            with pytest.raises(IdempotencyConflict):
                billing_results.record_thread_usage_cost(
                    db, **common, session_id=bad_sess, observed_at=T2,
                    amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                    provider_usage_ref=prov_ref,
                )
            assert len(db.cost_rows) == before + 1

        # Finalize with same session UUID alias succeeds and retains canonical session_id
        fin = billing_results.record_thread_usage_cost(
            db, **common, session_id=S1.upper(), observed_at=T2,
            amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
            provider_usage_ref=prov_ref,
        )
        assert fin["supersedes_cost_id"] == orig["id"]
        assert fin["evidence"]["session_id"] == S1
        assert fin["request_hash"] == orig["request_hash"]
        assert len(db.cost_rows) == before + 2

        # Final replay with compact UUID alias returns the same final row; S2 conflicts
        fin_replay = billing_results.record_thread_usage_cost(
            db, **common, session_id=UUID(S1).hex, observed_at=T2,
            amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
            provider_usage_ref=prov_ref,
        )
        assert fin_replay == fin
        with pytest.raises(IdempotencyConflict):
            billing_results.record_thread_usage_cost(
                db, **common, session_id=S2, observed_at=T2,
                amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                provider_usage_ref=prov_ref,
            )
        assert len(db.cost_rows) == before + 2

        # Separate usage recorded with session_id=None rejects finalizing with session_id=S1
        none_usage = _uid()
        none_common = {**common, "usage_id": none_usage}
        none_orig = billing_results.record_thread_usage_cost(
            db, **none_common, session_id=None, observed_at=T1,
        )
        assert "session_id" not in none_orig["evidence"]
        with pytest.raises(IdempotencyConflict):
            billing_results.record_thread_usage_cost(
                db, **none_common, session_id=S1, observed_at=T2,
                amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                provider_usage_ref=f"{prov_ref}-none",
            )
        assert len(db.cost_rows) == before + 3
        none_fin = billing_results.record_thread_usage_cost(
            db, **none_common, session_id=None, observed_at=T2,
            amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
            provider_usage_ref=f"{prov_ref}-none",
        )
        assert none_fin["supersedes_cost_id"] == none_orig["id"]
        assert "session_id" not in none_fin["evidence"]
        assert len(db.cost_rows) == before + 4


def test_billing_repository_enforces_normalized_evidence_session_identity():
    t, A, S1, S2 = [str(UUID(int=i)) for i in range(1, 5)]
    db = _FakeCostSQLDB(t)
    base = dict(
        tenant_id=t, case_id=A, order_id=None, business_key="usage:direct-session",
        request_hash="a" * 64, cost_kind="MODEL", outcome="UNCONVERTED",
        manual_remediation=False, quantity="1", unit="token",
    )
    orig = billing_repository.record_operational_cost(
        db, cost_id=_uid(), **base, cost_status="INCOMPLETE",
        amount_minor_units=None, currency=None, currency_scale_ref=None,
        provider_usage_ref=None, occurred_at=T1.isoformat(),
        evidence={"session_id": S1.upper(), "actual": False},
    )
    assert orig["evidence"]["session_id"] == S1
    assert len(db.cost_rows) == 1

    # UUID alias replays cleanly
    replay = billing_repository.record_operational_cost(
        db, cost_id=_uid(), **base, cost_status="INCOMPLETE",
        amount_minor_units=None, currency=None, currency_scale_ref=None,
        provider_usage_ref=None, occurred_at=T1.isoformat(),
        evidence={"session_id": UUID(S1).hex, "actual": False},
    )
    assert replay == orig

    # Different session or missing session conflicts on both replay and correction
    for bad_ev in ({"session_id": S2}, {}):
        with pytest.raises(IdempotencyConflict):
            billing_repository.record_operational_cost(
                db, cost_id=_uid(), **base, cost_status="INCOMPLETE",
                amount_minor_units=None, currency=None, currency_scale_ref=None,
                provider_usage_ref=None, occurred_at=T1.isoformat(),
                evidence=bad_ev,
            )
        with pytest.raises(IdempotencyConflict):
            billing_repository.record_operational_cost(
                db, cost_id=_uid(), **base, cost_status="ACTUAL",
                amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                provider_usage_ref="dir-p1", occurred_at=T2.isoformat(),
                evidence=bad_ev,
            )
        assert len(db.cost_rows) == 1

    # Finalize with compact UUID alias succeeds and stores canonical lowercase session_id
    fin = billing_repository.record_operational_cost(
        db, cost_id=_uid(), **base, cost_status="ACTUAL",
        amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="dir-p1", occurred_at=T2.isoformat(),
        evidence={"session_id": UUID(S1).hex, "actual": True},
    )
    assert fin["supersedes_cost_id"] == orig["id"]
    assert fin["evidence"]["session_id"] == S1
    assert len(db.cost_rows) == 2

    assert billing_repository.record_operational_cost(
        db, cost_id=_uid(), **base, cost_status="ACTUAL",
        amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="dir-p1", occurred_at=T2.isoformat(),
        evidence={"session_id": S1.upper(), "actual": True},
    ) == fin
    with pytest.raises(IdempotencyConflict):
        billing_repository.record_operational_cost(
            db, cost_id=_uid(), **base, cost_status="ACTUAL",
            amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
            provider_usage_ref="dir-p1", occurred_at=T2.isoformat(),
            evidence={"session_id": S2, "actual": True},
        )
    assert len(db.cost_rows) == 2

    # Separate key with no session_id stays backward compatible for evidence updates
    no_sess = {**base, "business_key": "usage:direct-no-session"}
    ns_orig = billing_repository.record_operational_cost(
        db, cost_id=_uid(), **no_sess, cost_status="INCOMPLETE",
        amount_minor_units=None, currency=None, currency_scale_ref=None,
        provider_usage_ref=None, occurred_at=T1.isoformat(),
        evidence={"actual": False},
    )
    with pytest.raises(IdempotencyConflict):
        billing_repository.record_operational_cost(
            db, cost_id=_uid(), **no_sess, cost_status="ACTUAL",
            amount_minor_units=10, currency="TWD", currency_scale_ref="twd-v1",
            provider_usage_ref="dir-ns1", occurred_at=T2.isoformat(),
            evidence={"session_id": S1, "actual": True},
        )
    ns_fin = billing_repository.record_operational_cost(
        db, cost_id=_uid(), **no_sess, cost_status="ACTUAL",
        amount_minor_units=10, currency="TWD", currency_scale_ref="twd-v1",
        provider_usage_ref="dir-ns1", occurred_at=T2.isoformat(),
        evidence={"actual": True},
    )
    assert ns_fin["supersedes_cost_id"] == ns_orig["id"]
    assert len(db.cost_rows) == 4
