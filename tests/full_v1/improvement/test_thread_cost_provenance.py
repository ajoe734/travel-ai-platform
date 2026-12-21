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
    from uuid import uuid4
    from services.insights import InsightService

    tenant_a = str(uuid4())
    tenant_b = str(uuid4())
    case_a = str(uuid4())
    work_a = str(uuid4())
    svc_id = str(uuid4())
    fake_tid = str(uuid4())

    def launch_kwargs(evidence_refs, conn=None):
        return dict(
            conn=conn,
            tenant_id=tenant_a,
            case_id=case_a,
            business_key="imp:bk-1",
            objective="Improve FAQ",
            insight_id=str(uuid4()),
            evidence_refs=evidence_refs,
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
            target_id={"tenant_id": tenant_a, "id": svc_id},
            target_revision=1,
            service_or_policy_version="v1",
            manifest_items=[{
                "item_id": "i1",
                "resource_ref": {"tenant_id": tenant_a, "id": svc_id},
                "resource_revision": 1,
                "operation": "publication.update",
                "purpose": "improve",
                "expires_at": "2026-12-31T00:00:00Z",
            }],
            expires_at="2026-12-31T00:00:00Z",
            now="2026-02-01T00:00:00Z",
            customer_impact="low",
        )

    # Cross-tenant tenant_id rejected (including nested claim)
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
        launch_improvement_work(**launch_kwargs([{"tenant_id": tenant_b, "thread_id": "t-b"}]))
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
        launch_improvement_work(**launch_kwargs([{"source": {"tenant_id": tenant_b}}]))

    # Non-dict / malformed thread_id rejected
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_INVALID"):
        launch_improvement_work(**launch_kwargs(["not-a-dict"]))
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_INVALID"):
        launch_improvement_work(**launch_kwargs([{"tenant_id": tenant_a, "thread_id": "not-a-uuid"}]))

    # Spoofed same-tenant + nonexistent thread_id rejected on launch_improvement_work AND propose_change
    class _EmptyThreadCursor:
        def fetchall(self):
            return []

        def fetchone(self):
            return None

    class _FakeLaunchDB:
        def __init__(self, valid_threads=None):
            self.valid_threads = set(valid_threads or ())
            self.inserts = 0

        def transaction(self):
            class _Tx:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, exc_type, exc, tb):
                    return False

            return _Tx()

        def execute(self, sql, params=()):
            q = " ".join(sql.split())
            if "pg_advisory_xact_lock" in q or "FROM idempotency_key_record" in q:
                return _EmptyThreadCursor()
            if "SELECT owner_revision FROM case_record" in q:
                class _Row:
                    def fetchone(self_inner):
                        return (1,)

                return _Row()
            if "SELECT thread_id::text FROM thread_case" in q:
                _, _, tids = params
                rows = [(t,) for t in tids if t in self.valid_threads]

                class _Rows:
                    def fetchall(self_inner):
                        return rows

                return _Rows()
            if "INSERT INTO" in q:
                self.inserts += 1
            raise AssertionError(f"Unexpected SQL: {q}")

    fake_db = _FakeLaunchDB(valid_threads=())
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
        launch_improvement_work(**launch_kwargs([{"tenant_id": tenant_a, "thread_id": fake_tid}], conn=fake_db))
    assert fake_db.inserts == 0

    svc = InsightService()
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
        svc.propose_change(
            None, tenant_id=tenant_a, case_id=case_a, work_id=work_a, insight_id=None,
            evidence_refs=[{"tenant_id": tenant_a, "thread_id": fake_tid}],
            hypothesis_refs=[], content_diff={"faq": "updated"},
            cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
            required_material=[],
        )
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
        svc.propose_change(
            fake_db, tenant_id=tenant_a, case_id=case_a, work_id=work_a, insight_id=None,
            evidence_refs=[{"tenant_id": tenant_a, "thread_id": fake_tid}],
            hypothesis_refs=[], content_diff={"faq": "updated"},
            cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
            required_material=[],
        )
    assert fake_db.inserts == 0
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
        svc.propose_change(
            fake_db, tenant_id=tenant_a, case_id=case_a, work_id=work_a, insight_id=None,
            evidence_refs=[{"tenant_id": tenant_b, "thread_id": fake_tid}],
            hypothesis_refs=[], content_diff={"faq": "updated"},
            cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
            required_material=[],
        )
    with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_INVALID"):
        svc.propose_change(
            fake_db, tenant_id=tenant_a, case_id=case_a, work_id=work_a, insight_id=None,
            evidence_refs=[{"tenant_id": tenant_a, "thread_id": "bad-uuid"}],
            hypothesis_refs=[], content_diff={"faq": "updated"},
            cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
            required_material=[],
        )

    # Without DB verification, build_effect_review must NOT echo raw refs as verified
    unverified_review = build_effect_review(
        proposal={"id": "p1", "revision": 1, "status": "APPROVED", "evidence_refs": [{"tenant_id": tenant_b, "thread_id": "fake"}]},
        work={"id": "w1", "status": "COMPLETED", "revision": 2},
        tasks=[],
        evidence=[],
        publications=[],
        decisions=[],
        authorizations=[],
        observation_view=None,
    )
    assert unverified_review["execution"]["proposal_evidence_refs"] == []
    assert unverified_review["execution"]["unverified_proposal_evidence_refs"] == [{"tenant_id": tenant_b, "thread_id": "fake"}]

    # With explicit verified/unverified partitions, review separates them cleanly
    review = build_effect_review(
        proposal={
            "id": "p1", "revision": 1, "status": "APPROVED",
            "evidence_refs": [{"thread_id": "t-1", "cost_id": "c-1"}, {"ref": "opaque"}],
        },
        work={"id": "w1", "status": "COMPLETED", "revision": 2},
        tasks=[],
        evidence=[],
        publications=[],
        decisions=[],
        authorizations=[],
        observation_view=None,
        source_channels=[{"thread_id": "t-1", "channel": "LINE", "session_id": "s-1"}],
        verified_proposal_evidence_refs=[{"thread_id": "t-1", "cost_id": "c-1"}],
        unverified_proposal_evidence_refs=[{"ref": "opaque"}],
    )
    assert review["execution"]["proposal_evidence_refs"] == [{"thread_id": "t-1", "cost_id": "c-1"}]
    assert review["execution"]["unverified_proposal_evidence_refs"] == [{"ref": "opaque"}]
    assert review["execution"]["source_channels"] == [{"thread_id": "t-1", "channel": "LINE", "session_id": "s-1"}]
    assert review["causality"] == "not_established"


def test_evidence_ref_alias_normalization_rejection_and_review_quarantine():
    from uuid import UUID, uuid4
    from db.repository import insight_repository
    from services.insights import InsightService

    tenant_a = str(UUID(int=1))
    tenant_b = str(UUID(int=99))
    case_a = str(UUID(int=2))
    work_a = str(UUID(int=10))
    svc_id = str(UUID(int=11))
    tid_a = str(UUID(int=3))
    tid_b = str(UUID(int=4))
    sid_a = str(UUID(int=5))
    sid_b = str(UUID(int=6))
    cid_a = str(UUID(int=7))
    cid_b = str(UUID(int=8))
    stid_a = str(UUID(int=9))
    stid_b = str(UUID(int=12))
    iid_a = str(UUID(int=13))
    iid_b = str(UUID(int=14))
    hash_a = "a" * 64
    hash_b = "b" * 64

    class _EmptyCursor:
        def fetchall(self):
            return []

        def fetchone(self):
            return None

    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _AliasDB:
        def __init__(self, valid_threads=()):
            self.valid_threads = set(valid_threads)
            self.valid_sessions = {sid_a: tid_a, sid_b: tid_b}
            self.valid_costs = {cid_a, cid_b}
            self.valid_settlements = {stid_a, stid_b}
            self.valid_insights = {iid_a: hash_a, iid_b: hash_b}
            self.inserts = 0

        def transaction(self):
            class _Tx:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, exc_type, exc, tb):
                    return False

            return _Tx()

        def execute(self, sql, params=()):
            q = " ".join(sql.split())
            if "pg_advisory_xact_lock" in q or "FROM idempotency_key_record" in q:
                return _EmptyCursor()
            if "SELECT owner_revision FROM case_record" in q:
                class _Row:
                    def fetchone(self_inner):
                        return (1,)

                return _Row()
            if "SELECT thread_id::text FROM thread_case" in q:
                _, _, tids = params
                return _Rows([(t,) for t in tids if t in self.valid_threads])
            if "FROM channel_session cs" in q:
                _, _, sids = params
                return _Rows([(s, self.valid_sessions[s]) for s in sids if s in self.valid_sessions])
            if "FROM operational_cost_record" in q:
                _, cids = params
                return _Rows([(c,) for c in cids if c in self.valid_costs])
            if "FROM settlement_entry" in q:
                _, stids = params
                return _Rows([(s,) for s in stids if s in self.valid_settlements])
            if "FROM operating_insight" in q:
                _, iids = params
                return _Rows([(i, self.valid_insights[i]) for i in iids if i in self.valid_insights])
            if "INSERT INTO" in q:
                self.inserts += 1
            raise AssertionError(f"Unexpected SQL: {q}")

    def launch_kwargs(evidence_refs, conn):
        return dict(
            conn=conn,
            tenant_id=tenant_a,
            case_id=case_a,
            business_key="imp:bk-alias",
            objective="Alias check",
            insight_id=iid_a,
            evidence_refs=evidence_refs,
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
            target_id={"tenant_id": tenant_a, "id": svc_id},
            target_revision=1,
            service_or_policy_version="v1",
            manifest_items=[{
                "item_id": "i1",
                "resource_ref": {"tenant_id": tenant_a, "id": svc_id},
                "resource_revision": 1,
                "operation": "publication.update",
                "purpose": "improve",
                "expires_at": "2026-12-31T00:00:00Z",
            }],
            expires_at="2026-12-31T00:00:00Z",
            now="2026-02-01T00:00:00Z",
            customer_impact="low",
        )

    # Positive: equivalent normalized aliases pass verify and classify as verified.
    positive_refs = [
        {"thread_id": tid_a, "thread": {"id": tid_a.upper()}},
        {"thread_id": UUID(tid_a).hex, "thread": {"id": tid_a}},
        {"thread_id": tid_a, "session_id": sid_a, "session": {"id": UUID(sid_a).hex}},
        {"kind": "operating_insight", "insight_id": iid_a, "id": iid_a.upper(), "result_hash": hash_a},
        {"insight_id": iid_a, "operating_insight": {"id": UUID(iid_a).hex}, "result_hash": hash_a},
        {"kind": "operational_cost_record", "cost_id": cid_a, "id": cid_a.upper()},
        {"kind": "settlement_entry", "settlement_id": stid_a, "id": UUID(stid_a).hex},
    ]
    db_only_a = _AliasDB(valid_threads=(tid_a,))
    insight_repository.verify_proposal_evidence_refs(
        db_only_a, tenant_id=tenant_a, case_id=case_a, evidence_refs=positive_refs,
    )
    verified, unverified = insight_repository.classify_proposal_evidence_refs(
        db_only_a, tenant_id=tenant_a, case_id=case_a, evidence_refs=positive_refs,
    )
    assert verified == positive_refs
    assert unverified == []

    # Negative: conflicting aliases (even when both exist in DB) & malformed aliases fail closed with zero writes.
    invalid_refs = [
        {"thread_id": tid_a, "thread": {"id": tid_b}},
        {"session_id": sid_a, "session": {"id": sid_b}},
        {"kind": "operating_insight", "insight_id": iid_a, "id": iid_b},
        {"insight_id": iid_a, "operating_insight": {"id": iid_b}},
        {"kind": "operational_cost_record", "cost_id": cid_a, "id": cid_b},
        {"kind": "settlement_entry", "settlement_id": stid_a, "id": stid_b},
        {"thread": "bad"},
        {"thread": {}},
        {"thread": {"id": None}},
        {"thread": {"id": "bad"}},
        {"session": "bad"},
        {"session": {"id": "bad"}},
        {"operating_insight": "bad"},
        {"operating_insight": {"id": "bad"}},
        {"kind": "operating_insight", "insight_id": iid_a, "id": "bad"},
        {"kind": "operating_insight"},
    ]
    db_both = _AliasDB(valid_threads=(tid_a, tid_b))
    svc = InsightService()
    for bad_ref in invalid_refs:
        with pytest.raises(ValueError, match="IMPROVEMENT_EVIDENCE_INVALID"):
            insight_repository.verify_proposal_evidence_refs(
                db_both, tenant_id=tenant_a, case_id=case_a, evidence_refs=[bad_ref],
            )
        with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_INVALID"):
            launch_improvement_work(**launch_kwargs([bad_ref], conn=db_both))
        with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_INVALID"):
            svc.propose_change(
                db_both, tenant_id=tenant_a, case_id=case_a, work_id=work_a, insight_id=iid_a,
                evidence_refs=[bad_ref], hypothesis_refs=[], content_diff={"faq": "x"},
                cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
                required_material=[],
            )
        with pytest.raises(ValueError, match="IMPROVEMENT_EVIDENCE_INVALID"):
            insight_repository.create_proposal(
                db_both, tenant_id=tenant_a, proposal_id=str(uuid4()), case_id=case_a, work_id=work_a,
                insight_id=iid_a, evidence_refs=[bad_ref], hypothesis_refs=[], content_diff={"faq": "x"},
                cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
                required_material=[],
            )
        with pytest.raises(ValueError, match="IMPROVEMENT_EVIDENCE_INVALID"):
            insight_repository.create_insight(
                db_both, tenant_id=tenant_a, insight_id=str(uuid4()), case_id=case_a,
                query_version="v1", metric_key="m", period_start="2026-02-01T00:00:00Z",
                period_end="2026-02-02T00:00:00Z", numerator={"value": 1}, denominator={"value": 1},
                coverage={"axis": "Profit"}, case_dedupe_version="v1", observed_facts=[{"source_ref": "x"}],
                hypotheses=[], evidence_refs=[bad_ref], result_hash="0" * 64,
            )
    assert db_both.inserts == 0

    # Nested foreign tenant claim inside matching alias triggers scope mismatch before syntax check.
    foreign_alias = [{"thread_id": tid_a, "thread": {"tenant_id": tenant_b, "id": tid_a}}]
    with pytest.raises(ValueError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
        insight_repository.verify_proposal_evidence_refs(
            db_both, tenant_id=tenant_a, case_id=case_a, evidence_refs=foreign_alias,
        )
    assert db_both.inserts == 0

    # Exact Codex probe: [{"thread_id": A, "thread": {"id": B}}] with only A in thread_case is quarantined whole.
    probe_ref = {"thread_id": tid_a, "thread": {"id": tid_b}}
    with pytest.raises(ValueError, match="IMPROVEMENT_EVIDENCE_INVALID"):
        insight_repository.verify_proposal_evidence_refs(
            db_only_a, tenant_id=tenant_a, case_id=case_a, evidence_refs=[probe_ref],
        )
    mixed_refs = [positive_refs[0], probe_ref, *invalid_refs]
    v_mixed, u_mixed = insight_repository.classify_proposal_evidence_refs(
        db_only_a, tenant_id=tenant_a, case_id=case_a, evidence_refs=mixed_refs,
    )
    assert v_mixed == [positive_refs[0]]
    assert u_mixed == [probe_ref, *invalid_refs]

    review = build_effect_review(
        proposal={"id": "p-mixed", "revision": 1, "status": "DISCUSSING", "evidence_refs": mixed_refs},
        work={"id": "w1", "status": "COMPLETED", "revision": 1},
        tasks=[],
        evidence=[],
        publications=[],
        decisions=[],
        authorizations=[],
        observation_view=None,
        source_channels=[{"thread_id": tid_a, "channel": "LINE", "session_id": sid_a}],
        verified_proposal_evidence_refs=v_mixed,
        unverified_proposal_evidence_refs=u_mixed,
    )
    assert review["execution"]["proposal_evidence_refs"] == [positive_refs[0]]
    assert review["execution"]["unverified_proposal_evidence_refs"] == [probe_ref, *invalid_refs]


def test_summarize_cost_provenance_separates_unconverted_failed_cancelled_and_unlinked_order():
    order_data = {
        "settlements": [],
        "costs": [
            {
                "id": "FAILED",
                "case_id": "c-1",
                "order_id": "ord-1",
                "cost_kind": "MESSAGE",
                "cost_status": "INCOMPLETE",
                "outcome": "FAILED",
                "manual_remediation": False,
                "amount_minor_units": None,
                "currency": None,
                "currency_scale_ref": None,
                "occurred_at": "2026-12-20T00:00:00Z",
                "supersedes_cost_id": None,
                "evidence": {"channel": "LINE"},
            },
            {
                "id": "SUCCEEDED",
                "case_id": "c-1",
                "order_id": None,
                "cost_kind": "MESSAGE",
                "cost_status": "INCOMPLETE",
                "outcome": "SUCCEEDED",
                "manual_remediation": False,
                "amount_minor_units": None,
                "currency": None,
                "currency_scale_ref": None,
                "occurred_at": "2026-12-20T00:00:00Z",
                "supersedes_cost_id": None,
                "evidence": {"channel": "LINE"},
            },
            {
                "id": "UNCONVERTED",
                "case_id": "c-2",
                "order_id": None,
                "cost_kind": "MESSAGE",
                "cost_status": "INCOMPLETE",
                "outcome": "UNCONVERTED",
                "manual_remediation": False,
                "amount_minor_units": None,
                "currency": None,
                "currency_scale_ref": None,
                "occurred_at": "2026-12-20T00:00:00Z",
                "supersedes_cost_id": None,
                "evidence": {"channel": "LINE"},
            },
            {
                "id": "CANCELLED",
                "case_id": "c-1",
                "order_id": "ord-1",
                "cost_kind": "MESSAGE",
                "cost_status": "ACTUAL",
                "outcome": "CANCELLED",
                "manual_remediation": False,
                "amount_minor_units": 3,
                "currency": "TWD",
                "currency_scale_ref": "twd-v1",
                "occurred_at": "2026-12-20T00:00:00Z",
                "supersedes_cost_id": None,
                "evidence": {"channel": "LINE"},
            },
            {
                "id": "SUCCEEDED_ACTUAL",
                "case_id": "c-1",
                "order_id": "ord-1",
                "cost_kind": "MESSAGE",
                "cost_status": "ACTUAL",
                "outcome": "SUCCEEDED",
                "manual_remediation": False,
                "amount_minor_units": 5,
                "currency": "TWD",
                "currency_scale_ref": "twd-v1",
                "occurred_at": "2026-12-20T00:00:00Z",
                "supersedes_cost_id": None,
                "evidence": {"channel": "LINE"},
            },
        ],
    }

    res = summarize_cost_provenance(order_data)
    assert res["unconverted_cost_ids"] == ["UNCONVERTED"]
    assert res["failed_cost_ids"] == ["FAILED"]
    assert res["cancelled_cost_ids"] == ["CANCELLED"]
    assert res["unlinked_order_cost_ids"] == ["SUCCEEDED", "UNCONVERTED"]
    assert res["missing_cost_ids"] == ["FAILED", "SUCCEEDED", "UNCONVERTED"]
    assert res["cost_ids_by_outcome"] == {
        "CANCELLED": ["CANCELLED"],
        "FAILED": ["FAILED"],
        "SUCCEEDED": ["SUCCEEDED", "SUCCEEDED_ACTUAL"],
        "UNCONVERTED": ["UNCONVERTED"],
    }
    assert res["costs_by_kind"]["MESSAGE"]["by_outcome"] == {
        "CANCELLED": 1,
        "FAILED": 1,
        "SUCCEEDED": 2,
        "UNCONVERTED": 1,
    }
    assert res["costs_by_kind"]["MESSAGE"]["actual_by_unit"] == {"TWD:twd-v1": 8}
    assert res["costs_by_kind"]["MESSAGE"]["incomplete_count"] == 3
    assert res["missing_cost_is_not_zero"] is True


def test_nested_case_and_session_thread_claims_verified_and_quarantined():
    from uuid import UUID, uuid4
    from db.repository import insight_repository
    from services.insights import InsightService

    tenant_a = str(UUID(int=1))
    case_a = str(UUID(int=2))
    case_b = str(UUID(int=3))
    session_s = str(UUID(int=4))
    thread_x = str(UUID(int=5))
    thread_y = str(UUID(int=6))
    cost_c = str(UUID(int=7))
    settlement_st = str(UUID(int=8))
    insight_i = str(UUID(int=9))
    work_a = str(UUID(int=10))
    svc_id = str(UUID(int=11))
    hash_i = "c" * 64
    hash_wrong = "d" * 64

    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _EmptyCursor:
        def fetchall(self):
            return []

        def fetchone(self):
            return None

    class _SessionOnlyDB:
        """Simulates Codex minimal repro: only channel_session query (t, A, [S]) -> [(S, X)]."""
        def execute(self, sql, params=()):
            q = " ".join(sql.split())
            if "FROM channel_session cs" in q:
                assert params == (tenant_a, case_a, [session_s])
                return _Rows([(session_s, thread_x)])
            raise AssertionError(f"Unexpected SQL: {q} {params}")

    repro_db = _SessionOnlyDB()
    repro_case_mismatch = {"case_id": case_a, "session": {"id": session_s, "case_id": case_b}}
    repro_thread_mismatch = {"case_id": case_a, "session": {"id": session_s, "thread_id": thread_y}}
    repro_positive = {"case_id": case_a, "session": {"id": session_s, "case_id": case_a, "thread_id": thread_x}}

    for bad_ref in (repro_case_mismatch, repro_thread_mismatch):
        with pytest.raises(ValueError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
            insight_repository.verify_proposal_evidence_refs(
                repro_db, tenant_id=tenant_a, case_id=case_a, evidence_refs=[bad_ref],
            )
        assert insight_repository.classify_proposal_evidence_refs(
            repro_db, tenant_id=tenant_a, case_id=case_a, evidence_refs=[bad_ref],
        ) == ([], [bad_ref])

    insight_repository.verify_proposal_evidence_refs(
        repro_db, tenant_id=tenant_a, case_id=case_a, evidence_refs=[repro_positive],
    )
    assert insight_repository.classify_proposal_evidence_refs(
        repro_db, tenant_id=tenant_a, case_id=case_a, evidence_refs=[repro_positive],
    ) == ([repro_positive], [])

    class _NestedDB:
        def __init__(self):
            self.inserts = 0

        def transaction(self):
            class _Tx:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, exc_type, exc, tb):
                    return False

            return _Tx()

        def execute(self, sql, params=()):
            q = " ".join(sql.split())
            if "pg_advisory_xact_lock" in q or "FROM idempotency_key_record" in q:
                return _EmptyCursor()
            if "SELECT owner_revision FROM case_record" in q:
                class _Row:
                    def fetchone(self_inner):
                        return (1,)

                return _Row()
            if "SELECT thread_id::text FROM thread_case" in q:
                _, cid, tids = params
                if cid == case_a:
                    return _Rows([(t,) for t in tids if t == thread_x])
                return _Rows([])
            if "FROM channel_session cs" in q:
                _, cid, sids = params
                if cid == case_a:
                    return _Rows([(s, thread_x) for s in sids if s == session_s])
                return _Rows([])
            if "FROM operational_cost_record" in q:
                _, cids = params
                return _Rows([(c,) for c in cids if c == cost_c])
            if "FROM settlement_entry" in q:
                _, stids = params
                return _Rows([(s,) for s in stids if s == settlement_st])
            if "FROM operating_insight" in q:
                _, iids = params
                return _Rows([(i, hash_i) for i in iids if i == insight_i])
            if "INSERT INTO" in q:
                self.inserts += 1
            raise AssertionError(f"Unexpected SQL: {q} {params}")

    def launch_kwargs(evidence_refs, conn):
        return dict(
            conn=conn,
            tenant_id=tenant_a,
            case_id=case_a,
            business_key="imp:bk-nested",
            objective="Nested claim check",
            insight_id=insight_i,
            evidence_refs=evidence_refs,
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
            target_id={"tenant_id": tenant_a, "id": svc_id},
            target_revision=1,
            service_or_policy_version="v1",
            manifest_items=[{
                "item_id": "i1",
                "resource_ref": {"tenant_id": tenant_a, "id": svc_id},
                "resource_revision": 1,
                "operation": "publication.update",
                "purpose": "improve",
                "expires_at": "2026-12-31T00:00:00Z",
            }],
            expires_at="2026-12-31T00:00:00Z",
            now="2026-02-01T00:00:00Z",
            customer_impact="low",
        )

    db = _NestedDB()
    svc = InsightService()

    positive_refs = [
        repro_positive,
        {
            "case_id": case_a.upper(),
            "session": {
                "id": UUID(session_s).hex,
                "case": {"id": UUID(case_a).hex},
                "thread": {"id": thread_x.upper()},
            },
        },
        {
            "kind": "operating_insight",
            "insight_id": insight_i,
            "result_hash": hash_i,
            "sources": [{"ref": "platform:order", "version": "v1", "status": "VERIFIED", "promotion": False}],
        },
        {"kind": "operational_cost_record", "id": cost_c},
        {"kind": "settlement_entry", "id": settlement_st},
    ]
    insight_repository.verify_proposal_evidence_refs(
        db, tenant_id=tenant_a, case_id=case_a, evidence_refs=positive_refs,
    )
    v_pos, u_pos = insight_repository.classify_proposal_evidence_refs(
        db, tenant_id=tenant_a, case_id=case_a, evidence_refs=positive_refs,
    )
    assert v_pos == positive_refs
    assert u_pos == []

    # Pure opaque summary ref stays valid on write and lands in unverified on classification.
    opaque_ref = {"ref": "query-run:7"}
    insight_repository.verify_proposal_evidence_refs(
        db, tenant_id=tenant_a, case_id=case_a, evidence_refs=[opaque_ref],
    )
    assert insight_repository.classify_proposal_evidence_refs(
        db, tenant_id=tenant_a, case_id=case_a, evidence_refs=[opaque_ref],
    ) == ([], [opaque_ref])

    negative_cases = [
        (repro_case_mismatch, "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
        (repro_thread_mismatch, "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
        ({"case_id": case_a, "session": {"id": session_s, "case": {"id": case_b}}}, "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
        ({"case_id": case_a, "session": {"id": session_s, "thread": {"id": thread_y}}}, "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
        ({"case_id": case_a, "thread": {"id": thread_x, "case_id": case_b}}, "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
        ({"case_id": case_a, "operating_insight": {"id": insight_i, "case_id": case_b}}, "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
        ({"case_id": case_a, "operating_insight": {"id": insight_i, "result_hash": hash_wrong}}, "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
        ({"case_id": case_a, "thread_id": thread_x, "session": {"id": session_s, "thread_id": thread_y}}, "IMPROVEMENT_EVIDENCE_INVALID"),
        ({"case_id": case_a, "session": {"id": session_s, "thread_id": thread_x, "thread": {"id": thread_y}}}, "IMPROVEMENT_EVIDENCE_INVALID"),
        ({"case_id": case_a, "session": {"id": session_s, "thread_id": "bad"}}, "IMPROVEMENT_EVIDENCE_INVALID"),
        ({"case_id": case_a, "session": {"id": session_s, "case": "bad"}}, "IMPROVEMENT_EVIDENCE_INVALID"),
        ({"case_id": case_a, "insight_id": insight_i, "result_hash": hash_i, "operating_insight": {"id": insight_i, "result_hash": hash_wrong}}, "IMPROVEMENT_EVIDENCE_INVALID"),
    ]
    for bad_ref, err_code in negative_cases:
        with pytest.raises(ValueError, match=err_code):
            insight_repository.verify_proposal_evidence_refs(
                db, tenant_id=tenant_a, case_id=case_a, evidence_refs=[bad_ref],
            )
        with pytest.raises(InsightError, match=err_code):
            launch_improvement_work(**launch_kwargs([bad_ref], conn=db))
        with pytest.raises(InsightError, match=err_code):
            svc.propose_change(
                db, tenant_id=tenant_a, case_id=case_a, work_id=work_a, insight_id=insight_i,
                evidence_refs=[bad_ref], hypothesis_refs=[], content_diff={"faq": "x"},
                cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
                required_material=[],
            )
        with pytest.raises(InsightError, match=err_code):
            svc.record_observation(
                db, tenant_id=tenant_a, case_id=case_a, query_version="v1", metric_key="m",
                period_start="2026-02-01T00:00:00Z", period_end="2026-02-02T00:00:00Z",
                numerator={"value": 1}, denominator={"value": 1}, coverage={"axis": "Profit"},
                case_dedupe_version="v1", observed_facts=[{"source_ref": "x"}], hypotheses=[],
                evidence_refs=[bad_ref],
            )
        with pytest.raises(ValueError, match=err_code):
            insight_repository.create_proposal(
                db, tenant_id=tenant_a, proposal_id=str(uuid4()), case_id=case_a, work_id=work_a,
                insight_id=insight_i, evidence_refs=[bad_ref], hypothesis_refs=[], content_diff={"faq": "x"},
                cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
                required_material=[],
            )
        with pytest.raises(ValueError, match=err_code):
            insight_repository.create_insight(
                db, tenant_id=tenant_a, insight_id=str(uuid4()), case_id=case_a,
                query_version="v1", metric_key="m", period_start="2026-02-01T00:00:00Z",
                period_end="2026-02-02T00:00:00Z", numerator={"value": 1}, denominator={"value": 1},
                coverage={"axis": "Profit"}, case_dedupe_version="v1", observed_facts=[{"source_ref": "x"}],
                hypotheses=[], evidence_refs=[bad_ref], result_hash="0" * 64,
            )
    assert db.inserts == 0

    mixed_refs = [repro_positive, *(r for r, _ in negative_cases), opaque_ref]
    verified, unverified = insight_repository.classify_proposal_evidence_refs(
        db, tenant_id=tenant_a, case_id=case_a, evidence_refs=mixed_refs,
    )
    assert verified == [repro_positive]
    assert unverified == [*(r for r, _ in negative_cases), opaque_ref]

    review = build_effect_review(
        proposal={"id": "p-nested", "revision": 1, "status": "DISCUSSING", "evidence_refs": mixed_refs},
        work={"id": "w1", "status": "COMPLETED", "revision": 1},
        tasks=[],
        evidence=[],
        publications=[],
        decisions=[],
        authorizations=[],
        observation_view=None,
        source_channels=[{"thread_id": thread_x, "channel": "LINE", "session_id": session_s}],
        verified_proposal_evidence_refs=verified,
        unverified_proposal_evidence_refs=unverified,
    )
    assert review["execution"]["proposal_evidence_refs"] == [repro_positive]
    assert review["execution"]["unverified_proposal_evidence_refs"] == [*(r for r, _ in negative_cases), opaque_ref]
