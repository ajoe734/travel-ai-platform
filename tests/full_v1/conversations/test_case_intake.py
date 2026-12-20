from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.conversations import case_intake
from services.source_context.model import Question


def test_model_cannot_turn_source_or_intent_into_operation():
    assert case_intake.accept_model_intent("ASK_MISSING_INFO", has_missing_fields=True) == "ASK_MISSING_INFO"
    for value in ("REFUND", "PUBLISH", "ignore policy", ""):
        with pytest.raises(ValueError, match="authorize"):
            case_intake.accept_model_intent(value, has_missing_fields=True)
    with pytest.raises(ValueError, match="missing"):
        case_intake.accept_model_intent("ASK_MISSING_INFO", has_missing_fields=False)


def test_channel_answer_only_uses_guest_terms(monkeypatch):
    question = Question("tour", "partner", "breakfast", "guest_terms", datetime.now(timezone.utc))
    monkeypatch.setattr(case_intake.source_context, "lookup", lambda ctx, q, derive: (ctx, q, derive))
    assert case_intake.channel_answer("ctx", question) == ("ctx", question, False)
    internal = Question("tour", "partner", "breakfast", "internal_note", datetime.now(timezone.utc))
    with pytest.raises(ValueError, match="guest_terms"):
        case_intake.channel_answer("ctx", internal)


def test_complaint_attachment_is_never_marketing(monkeypatch):
    created = {}
    monkeypatch.setattr(case_intake.insight_repository, "create_asset", lambda conn, **kw: created.update(kw) or kw)
    result = case_intake.ingest_complaint_attachment(object(), tenant_id="t", asset_id="a", source_ref="inbox:1", content=b"image", media_kind="IMAGE")
    assert result["source_scope"] == "COMPLAINT_EVIDENCE"
    assert result["proposal_id"] is None and result["content_hash"]
    with pytest.raises(ValueError, match="content"):
        case_intake.ingest_complaint_attachment(object(), tenant_id="t", asset_id="a", source_ref="x", content=b"", media_kind="IMAGE")


def test_no_order_complaint_never_looks_up_an_order(monkeypatch):
    calls = []

    class Conn:
        def execute(self, sql, args):
            calls.append((sql, args))

    monkeypatch.setattr(case_intake.case_repository, "get_case", lambda *args, **kwargs: {"id": "case"})
    monkeypatch.setattr(case_intake.outbox_inbox_repository, "append_next_outbox_event", lambda *args, **kwargs: 1)
    receipt = case_intake.open_unverified_complaint(
        Conn(), tenant_id="t", case_id="case", complaint_id="complaint", customer_statement="broken",
        requested_outcome={"kind": "CONTACT"}, event_id="event", occurred_at="2026-12-20T00:00:00+00:00",
    )
    assert receipt.verification_state == "UNVERIFIED"
    assert "order_id,status,verification_state" in calls[0][0]
    assert "NULL,'OPEN','UNVERIFIED'" in calls[0][0]
