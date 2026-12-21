"""Unit tests for thread handoff, channel counts, cost provenance and review linkage."""
from __future__ import annotations

import pytest

from services.insights import (
    InsightError,
    build_effect_review,
    summarize_cost_provenance,
    summarize_customer_breakdown,
    summarize_operations_breakdown,
)
from services.insights.sources import _build_work_rows
from services.insights.workflow import launch_improvement_work


def test_thread_handoff_human_reply_and_voice_transfer_exclude_from_full_automation():
    work_rows = [
        {
            "id": "w-auto",
            "status": "COMPLETED",
            "principal": {"actor_kind": "AI_AGENT"},
            "completion_record": {"evidence_refs": [{"id": "e1"}]},
            "created_at": "2026-02-01T10:00:00Z",
            "has_verified_evidence": True,
            "has_human_ownership": False,
            "has_escalation": False,
            "has_human_cost": False,
            "has_manual_publication": False,
            "has_thread_handoff": False,
            "has_human_reply": False,
            "has_voice_transfer": False,
            "timing_payload": {"released_minutes": 10},
        },
        {
            "id": "w-handoff",
            "status": "COMPLETED",
            "principal": {"actor_kind": "AI_AGENT"},
            "completion_record": {"evidence_refs": [{"id": "e2"}]},
            "created_at": "2026-02-01T10:05:00Z",
            "has_verified_evidence": True,
            "has_human_ownership": False,
            "has_escalation": False,
            "has_human_cost": False,
            "has_manual_publication": False,
            "has_thread_handoff": True,
            "has_human_reply": True,
            "has_voice_transfer": False,
            "timing_payload": {"human_handling_minutes": 7},
        },
        {
            "id": "w-transfer",
            "status": "COMPLETED",
            "principal": {"actor_kind": "AI_AGENT"},
            "completion_record": {"evidence_refs": [{"id": "e3"}]},
            "created_at": "2026-02-01T10:10:00Z",
            "has_verified_evidence": True,
            "has_human_ownership": False,
            "has_escalation": False,
            "has_human_cost": False,
            "has_manual_publication": False,
            "has_thread_handoff": False,
            "has_human_reply": False,
            "has_voice_transfer": True,
            "timing_payload": None,
        },
    ]
    built = _build_work_rows(work_rows)
    assert built[0].manual_recovery is False
    assert built[1].manual_recovery is True
    assert built[2].manual_recovery is True

    ops = summarize_operations_breakdown(work_rows)
    assert ops["eligible_count"] == 3
    assert ops["automated_verified_count"] == 1
    assert ops["manual_recovery_excluded_count"] == 2
    assert ops["manual_recovery_reasons"] == {
        "human_reply": 1,
        "thread_handoff": 1,
        "voice_transfer": 1,
    }


def test_customer_breakdown_reports_channels_and_preserves_unknown_silence():
    cases = [
        {"id": "c1", "case_type": "BOOKING", "status": "ARCHIVED", "has_verified_completed_work": True,
         "complaints": [], "next_step": {"topic": "stay"}, "channels": ["LINE", "VOICE"]},
        {"id": "c2", "case_type": "INQUIRY", "status": "OPEN", "has_verified_completed_work": False,
         "complaints": [], "next_step": {"topic": "stay"}, "channels": ["WEB"]},
    ]
    cust = summarize_customer_breakdown(cases)
    assert cust["case_denominator"] == 2
    assert cust["known_resolution_denominator"] == 1
    assert cust["resolved_count"] == 1
    assert cust["unknown_outcome_count"] == 1
    assert cust["channel_counts"] == {"LINE": 1, "VOICE": 1, "WEB": 1}
    assert cust["not_counted_as_satisfied"] is True


def test_summarize_cost_provenance_separates_settlement_costs_channels_and_cutoffs():
    order_data = {
        "settlements": [
            {"id": "s1", "entry_kind": "GMV", "amount_minor_units": 1000, "currency": "TWD",
             "currency_scale_ref": "twd-v1", "occurred_at": "2026-02-01T10:00:00Z"},
            {"id": "s2", "entry_kind": "PLATFORM_REVENUE", "amount_minor_units": 150, "currency": "TWD",
             "currency_scale_ref": "twd-v1", "occurred_at": "2026-02-01T10:00:00Z"},
            {"id": "s3", "entry_kind": "CHANNEL_COMMISSION", "amount_minor_units": 50, "currency": "TWD",
             "currency_scale_ref": "twd-v1", "occurred_at": "2026-02-01T10:00:00Z"},
            {"id": "s4", "entry_kind": "SUPPLIER_PAYABLE", "amount_minor_units": 800, "currency": "TWD",
             "currency_scale_ref": "twd-v1", "occurred_at": "2026-02-01T10:00:00Z"},
            {"id": "s1r", "entry_kind": "GMV", "amount_minor_units": -200, "currency": "TWD",
             "currency_scale_ref": "twd-v1", "occurred_at": "2026-02-02T10:00:00Z"},
        ],
        "costs": [
            {"id": "c-inc", "case_id": "case-1", "order_id": None, "cost_kind": "QUERY", "cost_status": "INCOMPLETE",
             "outcome": "UNCONVERTED", "manual_remediation": False, "amount_minor_units": None, "currency": None,
             "currency_scale_ref": None, "occurred_at": "2026-02-01T11:00:00Z", "supersedes_cost_id": None,
             "evidence": {"channel": "LINE", "thread_id": "t-1"}},
            {"id": "c-fin", "case_id": "case-1", "order_id": None, "cost_kind": "QUERY", "cost_status": "ACTUAL",
             "outcome": "UNCONVERTED", "manual_remediation": False, "amount_minor_units": 8, "currency": "TWD",
             "currency_scale_ref": "twd-v1", "occurred_at": "2026-02-02T11:00:00Z", "supersedes_cost_id": "c-inc",
             "evidence": {"channel": "LINE", "thread_id": "t-1"}},
            {"id": "c-voice", "case_id": "case-2", "order_id": "o-1", "cost_kind": "VOICE", "cost_status": "ACTUAL",
             "outcome": "SUCCEEDED", "manual_remediation": False, "amount_minor_units": 40, "currency": "TWD",
             "currency_scale_ref": "twd-v1", "occurred_at": "2026-02-01T12:00:00Z", "supersedes_cost_id": None,
             "evidence": {"channel": "VOICE", "thread_id": "t-2"}},
            {"id": "c-human", "case_id": "case-2", "order_id": "o-1", "cost_kind": "HUMAN", "cost_status": "ESTIMATED",
             "outcome": "SUCCEEDED", "manual_remediation": True, "amount_minor_units": 60, "currency": "TWD",
             "currency_scale_ref": "twd-v1", "occurred_at": "2026-02-01T13:00:00Z", "supersedes_cost_id": None,
             "evidence": {"channel": "VOICE", "thread_id": "t-2"}},
        ],
    }

    p1 = summarize_cost_provenance(order_data, period_start="2026-02-01T00:00:00Z", period_end="2026-02-02T00:00:00Z")
    assert p1["settlement_by_unit"]["TWD:twd-v1"] == {
        "CHANNEL_COMMISSION": 50, "GMV": 1000, "PLATFORM_REVENUE": 150, "SUPPLIER_PAYABLE": 800,
    }
    assert p1["missing_cost_ids"] == ["c-inc"]
    assert p1["unconverted_cost_ids"] == ["c-inc"]
    assert p1["costs_by_kind"]["QUERY"]["incomplete_count"] == 1
    assert p1["costs_by_kind"]["QUERY"]["actual_by_unit"] == {}
    assert p1["costs_by_kind"]["HUMAN"]["estimated_by_unit"] == {"TWD:twd-v1": 60}
    assert p1["gmv_is_not_revenue"] is True
    assert p1["missing_cost_is_not_zero"] is True

    full = summarize_cost_provenance(order_data, period_start="2026-02-01T00:00:00Z", period_end="2026-02-03T00:00:00Z")
    assert full["settlement_by_unit"]["TWD:twd-v1"]["GMV"] == 800
    assert full["missing_cost_ids"] == []
    assert full["costs_by_kind"]["QUERY"]["actual_by_unit"] == {"TWD:twd-v1": 8}
    assert full["costs_by_kind"]["QUERY"]["corrections"] == [{"id": "c-fin", "supersedes_cost_id": "c-inc"}]
    assert full["costs_by_channel"]["LINE"]["thread_ids"] == ["t-1"]
    assert full["costs_by_channel"]["VOICE"]["actual_by_unit"] == {"TWD:twd-v1": 40}


def test_launch_improvement_work_rejects_cross_tenant_evidence_and_review_exposes_channels():
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
        launch_improvement_work(
            conn=None,
            tenant_id="tenant-a",
            case_id="case-a",
            business_key="bk-1",
            objective="Improve FAQ",
            insight_id="ins-1",
            evidence_refs=[{"tenant_id": "tenant-b", "thread_id": "t-b"}],
            hypothesis_refs=[],
            content_diff={"faq": "updated"},
            cost_impact={"estimated_minor_units": 0},
            shared_resource_impact={"channels": ["LINE"]},
            required_material=[],
            principal={"actor_kind": "AI_AGENT"},
            operation="publication.update",
            purpose="improve",
            data_purpose="operations",
            target_type="SERVICE",
            target_id={"tenant_id": "tenant-a", "id": "svc-1"},
            target_revision=1,
            service_or_policy_version="v1",
            manifest_items=[{
                "item_id": "i1",
                "resource_ref": {"tenant_id": "tenant-a", "id": "svc-1"},
                "resource_revision": 1,
                "operation": "publication.update",
                "purpose": "improve",
                "expires_at": "2026-12-31T00:00:00Z",
            }],
            expires_at="2026-12-31T00:00:00Z",
            now="2026-02-01T00:00:00Z",
            customer_impact="low",
        )

    review = build_effect_review(
        proposal={"id": "p1", "revision": 1, "status": "APPROVED", "evidence_refs": [{"thread_id": "t-1", "cost_id": "c-1"}]},
        work={"id": "w1", "status": "COMPLETED", "revision": 2},
        tasks=[],
        evidence=[],
        publications=[],
        decisions=[],
        authorizations=[],
        observation_view=None,
        source_channels=[{"thread_id": "t-1", "channel": "LINE", "session_id": "s-1"}],
    )
    assert review["execution"]["proposal_evidence_refs"] == [{"thread_id": "t-1", "cost_id": "c-1"}]
    assert review["execution"]["source_channels"] == [{"thread_id": "t-1", "channel": "LINE", "session_id": "s-1"}]
    assert review["causality"] == "not_established"
