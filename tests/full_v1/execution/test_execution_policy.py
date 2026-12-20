"""FV1-EXECUTION 純規則：呼叫 services.execution.policy 的正式函式（不涉資料庫）。"""
import pytest

from services.execution import policy


def child(i, status, **extra):
    return {"id": i, "status": status, **extra}


def test_all_required_done_completes_but_missing_notification_does_not():
    ok = [child("book", "DONE"), child("notify", "DONE", required=True)]
    assert policy.aggregate_children(ok).work_status == "COMPLETED"
    for pending in ("NEW", "EXECUTING", "FAILED"):
        agg = policy.aggregate_children([child("book", "DONE"), child("notify", pending)])
        assert agg.work_status != "COMPLETED" and not agg.can_complete
    optional = [child("book", "DONE"), child("n", "FAILED", required=False)]
    assert policy.aggregate_children(optional).work_status == "COMPLETED"


def test_partial_is_not_closed_and_waiting_wins_over_partial():
    mix = policy.aggregate_children([child("A", "DONE"), child("B", "WAITING"), child("C", "FAILED")])
    assert mix.work_status == "WAITING_EXTERNAL" and mix.waiting_reason == "KNOWN_PENDING"
    assert mix.waiting_task_ids == ("B",)
    unknown = policy.aggregate_children([child("A", "DONE"), child("B", "UNKNOWN")])
    assert unknown.waiting_reason == "RESULT_UNKNOWN"
    final = policy.aggregate_children([child("A", "DONE"), child("C", "FAILED", reason="rejected")])
    assert final.work_status == "PARTIAL" and final.completed == ("A",)
    assert final.incomplete == (("C", "rejected"),)


def test_failed_and_cancelled_only_without_done():
    assert policy.aggregate_children([child("A", "FAILED"), child("B", "FAILED")]).work_status == "FAILED"
    assert policy.aggregate_children([child("A", "CANCELLED")]).work_status == "CANCELLED"


def test_outstanding_obligations_block_completion():
    done = [child("WEB", "DONE")]
    pending_notif = [{"id": "n1", "status": "ACCEPTED", "label": "notification:ticket"}]
    agg_wait = policy.aggregate_children(done, outstanding_obligations=pending_notif)
    assert agg_wait.work_status == "WAITING_EXTERNAL"
    assert agg_wait.waiting_reason == "KNOWN_PENDING"
    assert not agg_wait.can_complete

    unknown_notif = [{"id": "n2", "status": "UNKNOWN", "label": "notification:ticket"}]
    agg_unk = policy.aggregate_children(done, outstanding_obligations=unknown_notif)
    assert agg_unk.work_status == "WAITING_EXTERNAL"
    assert agg_unk.waiting_reason == "RESULT_UNKNOWN"

    failed_notif = [{"id": "n3", "status": "FAILED", "label": "notification:ticket", "reason": "bounce"}]
    agg_part = policy.aggregate_children(done, outstanding_obligations=failed_notif)
    assert agg_part.work_status == "PARTIAL"
    assert not agg_part.can_complete


def test_stop_cancels_only_unsent_and_keeps_sent_for_reconcile():
    tasks = [
        {"id": "g", "kind": "GROUP", "status": "EXECUTING"},
        {"id": "a", "kind": "ACTION", "status": "NEW"},
        {"id": "b", "kind": "ACTION", "status": "READY"},
        {"id": "c", "kind": "ACTION", "status": "EXECUTING"},
        {"id": "d", "kind": "ACTION", "status": "UNKNOWN"},
        {"id": "e", "kind": "ACTION", "status": "DONE"},
    ]
    plan = policy.plan_stop(tasks)
    assert plan.cancel == ("a", "b")
    assert plan.reconcile == ("c", "d")
    assert plan.untouched == ("e",)
    # 已送出者仍未定，Work 不可直接 CANCELLED
    after = [dict(t, status="CANCELLED") if t["id"] in plan.cancel else t for t in tasks]
    assert policy.work_status_after_stop(after) == "WAITING_EXTERNAL"
    only_executing = [
        {"id": "a", "kind": "ACTION", "status": "CANCELLED"},
        {"id": "c", "kind": "ACTION", "status": "EXECUTING"},
    ]
    assert policy.work_status_after_stop(only_executing) == "WAITING_EXTERNAL"
    only_unsent = [{"id": "a", "kind": "ACTION", "status": "CANCELLED"}]
    assert policy.work_status_after_stop(only_unsent) == "CANCELLED"


@pytest.mark.parametrize(("status", "step"), [
    ("UNKNOWN", "RECONCILE"), ("WAITING", "RECONCILE"), ("EXECUTING", "RECONCILE"),
    ("NEW", "DISPATCH"), ("READY", "DISPATCH"), ("DONE", "NONE"), ("FAILED", "NONE"),
])
def test_unknown_and_pending_never_redispatch(status, step):
    assert policy.next_step(status) == step


def test_duplicate_stale_and_out_of_order_events():
    f = policy.classify_event
    assert f("WAITING", event_outcome="SUCCEEDED", event_sequence=5, last_sequence=4) == "APPLY"
    assert f("WAITING", event_outcome="SUCCEEDED", event_sequence=4, last_sequence=4) == "STALE"
    assert f("WAITING", event_outcome="PENDING", event_sequence=3, last_sequence=4) == "STALE"
    assert f("DONE", event_outcome="PENDING", event_sequence=None, last_sequence=None) == "STALE"
    assert f("DONE", event_outcome="SUCCEEDED", event_sequence=9, last_sequence=4) == "STALE"
    assert f("DONE", event_outcome="FAILED", event_sequence=9, last_sequence=4) == "CONTRADICTION"


BASE = dict(
    task_status="NEW", schedule_state="SCHEDULED", authorization_valid=True,
    approval_hash_matches=True, source_revision_current=True, owner_revision_matches=True,
)


@pytest.mark.parametrize(("override", "action", "reasons"), [
    ({}, "DISPATCH", ()),
    ({"authorization_valid": False}, "BLOCK", ("AUTHORIZATION_INVALID",)),
    ({"approval_hash_matches": False}, "BLOCK", ("APPROVAL_CONTENT_CHANGED",)),
    ({"owner_revision_matches": False}, "BLOCK", ("OWNER_REVISION_STALE",)),
    ({"source_revision_current": False}, "REASSESS", ("SOURCE_VERSION_CHANGED",)),
    ({"capability_available": False}, "BLOCK", ("CAPABILITY_UNAVAILABLE",)),
    ({"task_status": "UNKNOWN", "authorization_valid": False, "capability_available": False}, "RECONCILE", ()),
    ({"schedule_state": "SENT"}, "RECONCILE", ()),
    ({"task_status": "DONE"}, "NONE", ()),
])
def test_schedule_revalidates_authorization_and_versions(override, action, reasons):
    decision = policy.revalidate_schedule(**{**BASE, **override})
    assert (decision.action, decision.reasons) == (action, reasons)


def test_return_keeps_human_work_and_reports_conflicts():
    at_takeover = {"price": 100, "note": "a", "title": "t"}
    human = {"price": 120, "note": "a", "title": "t"}
    plan = policy.plan_return_to_ai(
        at_takeover=at_takeover, human_current=human, ai_proposal={"price": 100, "note": "b"},
    )
    assert plan.merged == {"price": 120, "note": "b", "title": "t"}
    assert plan.conflicts == ("price",)
    assert plan.reread_required
    untouched = policy.plan_return_to_ai(at_takeover=at_takeover, human_current=at_takeover, ai_proposal={"price": 90})
    assert untouched.merged["price"] == 90 and not untouched.reread_required and not untouched.conflicts


def test_stale_ai_reply_rejected_after_takeover():
    assert policy.may_emit_reply(case_owner_revision=3, request_owner_revision=3)
    assert not policy.may_emit_reply(case_owner_revision=4, request_owner_revision=3)


def test_aggregate_children_reports_verifying_when_only_verifying_left():
    agg = policy.aggregate_children([child("WEB", "DONE"), child("PARTNER", "VERIFYING")])
    assert agg.work_status == "VERIFYING" and agg.group_status == "VERIFYING"
    assert not agg.can_complete
    stopped = policy.aggregate_children([child("WEB", "CANCELLED"), child("PARTNER", "VERIFYING")], stopped=True)
    assert stopped.work_status == "WAITING_EXTERNAL"


def test_verify_completion_postcondition_and_stored_evidence_rules():
    snap = {"channel": "WEB", "account": "acct-a", "resource_revision": 1}
    pc = {"channel_live_with_evidence": True}
    ok = policy.verify_completion_postcondition(
        operation="publication.update",
        postcondition=pc,
        request_snapshot=snap,
        source_account="acct-a",
        environment="SANDBOX",
        external_ref="ota-listing-1",
        source_revision="1",
        observed_sales_state="LIVE_VERIFIED",
        channel="WEB",
        expected_account_id="acct-a",
        expected_environment="SANDBOX",
    )
    assert ok.valid and ok.evidence_type == "CHANNEL_PUBLICATION_READBACK"
    assert ok.external_ref == "ota-listing-1"

    bad_cases = [
        ({"external_ref": None}, "MISSING_EXTERNAL_REF"),
        ({"external_ref": "inbox:123"}, "MISSING_EXTERNAL_REF"),
        ({"source_account": None}, "MISSING_SOURCE_ACCOUNT"),
        ({"source_account": "acct-b"}, "SOURCE_ACCOUNT_MISMATCH"),
        ({"environment": "MOCK"}, "ENVIRONMENT_MISMATCH"),
        ({"source_revision": None}, "MISSING_SOURCE_REVISION"),
        ({"source_revision": "2"}, "SOURCE_REVISION_MISMATCH"),
        ({"observed_sales_state": None}, "MISSING_OR_INVALID_SALES_STATE"),
        ({"observed_sales_state": "SUBMITTED"}, "MISSING_OR_INVALID_SALES_STATE"),
        ({"channel": "PARTNER"}, "CHANNEL_MISMATCH"),
        ({"listing_id": "other-listing"}, "LISTING_ID_MISMATCH"),
    ]
    base = dict(
        operation="publication.update",
        postcondition=pc,
        request_snapshot=snap,
        source_account="acct-a",
        environment="SANDBOX",
        external_ref="ota-listing-1",
        source_revision="1",
        observed_sales_state="LIVE_VERIFIED",
        channel="WEB",
        expected_account_id="acct-a",
        expected_environment="SANDBOX",
    )
    for override, expected_reason in bad_cases:
        res = policy.verify_completion_postcondition(**{**base, **override})
        assert not res.valid and expected_reason in res.reasons, (override, res)

    task = {"operation": "publication.update", "postcondition": pc, "request_snapshot": snap}
    good_ev = {
        "evidence_type": "CHANNEL_PUBLICATION_READBACK",
        "source_account": "acct-a",
        "environment": "SANDBOX",
        "external_ref": "ota-listing-1",
        "source_revision": "1",
        "verified_at": "2026-12-17T01:05:00Z",
        "payload_hash": "a" * 64,
        "verifier_version": "v1",
    }
    assert policy.verify_stored_completion_evidence(
        task=task, evidence=good_ev, expected_account_id="acct-a", expected_environment="SANDBOX"
    ) == (True, ())
    for patch, reason in [
        ({"external_ref": "inbox:1"}, "MISSING_EXTERNAL_REF"),
        ({"external_ref": "{}"}, "MISSING_EXTERNAL_REF"),
        ({"external_ref": "[]"}, "MISSING_EXTERNAL_REF"),
        ({"external_ref": "True"}, "MISSING_EXTERNAL_REF"),
        ({"external_ref": "False"}, "MISSING_EXTERNAL_REF"),
        ({"external_ref": {}}, "MISSING_EXTERNAL_REF"),
        ({"external_ref": []}, "MISSING_EXTERNAL_REF"),
        ({"external_ref": True}, "MISSING_EXTERNAL_REF"),
        ({"source_account": "acct-b"}, "SOURCE_ACCOUNT_MISMATCH"),
        ({"source_revision": "9"}, "SOURCE_REVISION_MISMATCH"),
        ({"environment": "MOCK"}, "ENVIRONMENT_MISMATCH"),
    ]:
        ok_ev, reasons = policy.verify_stored_completion_evidence(
            task=task, evidence={**good_ev, **patch}, expected_account_id="acct-a", expected_environment="SANDBOX"
        )
        assert not ok_ev and reason in reasons, (patch, reasons)

    from datetime import datetime, timezone

    assert policy.verify_stored_completion_evidence(
        task=task,
        evidence={**good_ev, "verified_at": datetime(2026, 12, 17, 1, 5, tzinfo=timezone.utc)},
        expected_account_id="acct-a",
        expected_environment="SANDBOX",
    ) == (True, ())

    # Strict ID validation on external_ref, listing_id, and observed_payload.listing_id
    invalid_ids = [{}, [], True, False, 123, "", "   ", "{}", "[]", "null", "true", "false", "inbox:1", "bad id"]
    for bad_id in invalid_ids:
        r_ext = policy.verify_completion_postcondition(**{**base, "external_ref": bad_id})
        assert not r_ext.valid and r_ext.external_ref is None, (bad_id, r_ext)
        r_lst = policy.verify_completion_postcondition(**{**base, "external_ref": None, "listing_id": bad_id})
        assert not r_lst.valid and r_lst.external_ref is None, (bad_id, r_lst)
        r_pay = policy.verify_completion_postcondition(
            **{**base, "external_ref": None, "observed_payload": {"listing_id": bad_id}}
        )
        assert not r_pay.valid and r_pay.external_ref is None, (bad_id, r_pay)

    # Valid listing_id in observed_payload passes; valid external_ref + invalid payload listing_id fails
    r_valid_payload_id = policy.verify_completion_postcondition(
        **{**base, "external_ref": None, "observed_payload": {"listing_id": "ota-listing-1"}}
    )
    assert r_valid_payload_id.valid and r_valid_payload_id.external_ref == "ota-listing-1"

    r_mixed_invalid = policy.verify_completion_postcondition(
        **{**base, "external_ref": "ota-listing-1", "observed_payload": {"listing_id": {}}}
    )
    assert not r_mixed_invalid.valid and "INVALID_LISTING_ID" in r_mixed_invalid.reasons
    assert r_mixed_invalid.external_ref is None


def test_notification_postcondition_requires_positive_delivery_or_acceptance():
    common = dict(
        operation="notification.send",
        source_account="acct-a",
        environment="MOCK",
        external_ref="msg-1",
        source_revision="1",
    )
    for pc in ({"delivery_requirement": "DELIVERED"}, {}):
        for bad_payload in (
            None,
            {},
            {"delivery_status": "UNDELIVERED"},
            {"delivery_status": "ACCEPTED"},
            {"delivery_status": "QUEUED"},
            {"delivery_status": "PENDING"},
            {"delivery_status": "FAILED"},
            {"delivery_status": "UNKNOWN_CUSTOM"},
            {"delivery_status": {}},
            {"delivery_status": []},
            {"delivery_status": True},
        ):
            res = policy.verify_completion_postcondition(**common, postcondition=pc, observed_payload=bad_payload)
            assert not res.valid and "NOTIFICATION_NOT_DELIVERED" in res.reasons, (pc, bad_payload, res)
        ok_deliv = policy.verify_completion_postcondition(
            **common, postcondition=pc, observed_payload={"delivery_status": "DELIVERED"}
        )
        assert ok_deliv.valid and ok_deliv.evidence_type == "NOTIFICATION_DELIVERED"
        wrong_ev = policy.verify_completion_postcondition(
            **common,
            postcondition=pc,
            evidence_type="NOTIFICATION_ACCEPTED",
            observed_payload={"delivery_status": "DELIVERED"},
        )
        assert not wrong_ev.valid and "EVIDENCE_TYPE_MISMATCH" in wrong_ev.reasons

    acc_pc = {"delivery_requirement": "ACCEPTED"}
    for bad_payload in (
        None,
        {},
        {"delivery_status": "QUEUED"},
        {"delivery_status": "PENDING"},
        {"delivery_status": "UNDELIVERED"},
        {"delivery_status": "FAILED"},
        {"delivery_status": "UNKNOWN_CUSTOM"},
        {"delivery_status": {}},
        {"delivery_status": True},
    ):
        res = policy.verify_completion_postcondition(**common, postcondition=acc_pc, observed_payload=bad_payload)
        assert not res.valid and "NOTIFICATION_NOT_ACCEPTED" in res.reasons, (bad_payload, res)
    for good_status in ("ACCEPTED", "DELIVERED"):
        ok_acc = policy.verify_completion_postcondition(
            **common, postcondition=acc_pc, observed_payload={"delivery_status": good_status}
        )
        assert ok_acc.valid and ok_acc.evidence_type == "NOTIFICATION_ACCEPTED"
    wrong_acc_ev = policy.verify_completion_postcondition(
        **common,
        postcondition=acc_pc,
        evidence_type="NOTIFICATION_DELIVERED",
        observed_payload={"delivery_status": "ACCEPTED"},
    )
    assert not wrong_acc_ev.valid and "EVIDENCE_TYPE_MISMATCH" in wrong_acc_ev.reasons

    for bad_req in ("BOGUS", {}):
        r_bad_req = policy.verify_completion_postcondition(
            **common,
            postcondition={"delivery_requirement": bad_req},
            observed_payload={"delivery_status": "DELIVERED"},
        )
        assert not r_bad_req.valid and "UNKNOWN_POSTCONDITION_EVIDENCE_TYPE" in r_bad_req.reasons


def test_postcondition_evidence_type_cannot_downgrade_or_bypass_requirements():
    """Finding 3 回歸：operation 與 delivery_requirement 決定必要證據，衝突的 postcondition.evidence_type 必拒。"""
    common = dict(
        operation="notification.send",
        source_account="acct-a",
        environment="SANDBOX",
        external_ref="msg-1",
        source_revision="1",
    )
    for bad_pc, ev_type in (
        ({"delivery_requirement": "DELIVERED", "evidence_type": "NOTIFICATION_ACCEPTED"}, "NOTIFICATION_ACCEPTED"),
        ({"delivery_requirement": "DELIVERED", "evidence_type": "CHANNEL_PUBLICATION_READBACK"}, "CHANNEL_PUBLICATION_READBACK"),
        ({"delivery_requirement": "ACCEPTED", "evidence_type": "NOTIFICATION_DELIVERED"}, "NOTIFICATION_DELIVERED"),
        ({"delivery_requirement": "DELIVERED", "evidence_type": ""}, "NOTIFICATION_DELIVERED"),
        ({"delivery_requirement": "DELIVERED", "evidence_type": {}}, "NOTIFICATION_DELIVERED"),
    ):
        assert policy.expected_evidence_type("notification.send", bad_pc) is None
        for status in ("ACCEPTED", "DELIVERED"):
            res = policy.verify_completion_postcondition(
                **common, postcondition=bad_pc, observed_payload={"delivery_status": status}
            )
            assert not res.valid and "POSTCONDITION_EVIDENCE_TYPE_CONFLICT" in res.reasons, (bad_pc, status, res)
        stored_ok, stored_reasons = policy.verify_stored_completion_evidence(
            task={"operation": "notification.send", "postcondition": bad_pc, "request_snapshot": {}},
            evidence={
                "evidence_type": ev_type,
                "source_account": "acct-a",
                "environment": "SANDBOX",
                "external_ref": "msg-1",
                "source_revision": "1",
                "verified_at": "2026-12-17T01:05:00Z",
                "payload_hash": "a" * 64,
                "verifier_version": "v1",
            },
            expected_account_id="acct-a",
            expected_environment="SANDBOX",
        )
        assert not stored_ok and "POSTCONDITION_EVIDENCE_TYPE_CONFLICT" in stored_reasons, (bad_pc, stored_reasons)

    # Matching explicit evidence_type remains valid when delivery status satisfies requirement
    ok_deliv_pc = {"delivery_requirement": "DELIVERED", "evidence_type": "NOTIFICATION_DELIVERED"}
    assert policy.expected_evidence_type("notification.send", ok_deliv_pc) == "NOTIFICATION_DELIVERED"
    assert policy.verify_completion_postcondition(
        **common, postcondition=ok_deliv_pc, observed_payload={"delivery_status": "DELIVERED"}
    ).valid
    assert not policy.verify_completion_postcondition(
        **common, postcondition=ok_deliv_pc, observed_payload={"delivery_status": "ACCEPTED"}
    ).valid

    ok_acc_pc = {"delivery_requirement": "ACCEPTED", "evidence_type": "NOTIFICATION_ACCEPTED"}
    assert policy.expected_evidence_type("notification.send", ok_acc_pc) == "NOTIFICATION_ACCEPTED"
    assert policy.verify_completion_postcondition(
        **common, postcondition=ok_acc_pc, observed_payload={"delivery_status": "ACCEPTED"}
    ).valid

    # publication.* also rejects conflicting postcondition.evidence_type
    pub_conflict_pc = {"channel_live_with_evidence": True, "evidence_type": "NOTIFICATION_ACCEPTED"}
    assert policy.expected_evidence_type("publication.update", pub_conflict_pc) is None
    r_pub = policy.verify_completion_postcondition(
        operation="publication.update",
        postcondition=pub_conflict_pc,
        request_snapshot={"channel": "WEB", "account": "acct-a", "resource_revision": 1},
        source_account="acct-a",
        environment="SANDBOX",
        external_ref="ota-1",
        source_revision="1",
        observed_sales_state="LIVE_VERIFIED",
        channel="WEB",
    )
    assert not r_pub.valid and "POSTCONDITION_EVIDENCE_TYPE_CONFLICT" in r_pub.reasons


def test_channel_correlation_and_submission_to_listing_mapping():
    """Finding 1 回歸：外層 channel 不得遮蔽內層、缺渠道拒收、擋跨任務 ref、保留合法 submission->listing 映射。"""
    snap = {"channel": "PARTNER", "account": "acct-a", "resource_revision": 1}
    pc = {"channel_live_with_evidence": True, "channel": "PARTNER"}
    base = dict(
        operation="publication.update",
        postcondition=pc,
        request_snapshot=snap,
        source_account="acct-a",
        environment="SANDBOX",
        source_revision="1",
        observed_sales_state="LIVE_VERIFIED",
        expected_account_id="acct-a",
        expected_environment="SANDBOX",
        expected_external_ref="sub-partner-1",
        expected_reconciliation_token="recon-partner-1",
        expected_business_key="pub:w:partner",
        other_task_external_refs=("sub-web-1",),
    )

    # Outer channel must not mask inner payload channel mismatch
    r_masked = policy.verify_completion_postcondition(
        **base, external_ref="sub-partner-1", channel="PARTNER",
        observed_payload={"channel": "WEB", "observed_sales_state": "LIVE_VERIFIED"},
    )
    assert not r_masked.valid and "CHANNEL_MISMATCH" in r_masked.reasons

    # Missing both channel and payload.channel rejected
    r_missing_ch = policy.verify_completion_postcondition(**base, external_ref="sub-partner-1")
    assert not r_missing_ch.valid and "MISSING_CHANNEL" in r_missing_ch.reasons

    # Outer LIVE_VERIFIED cannot mask inner SUBMITTED
    r_masked_sales = policy.verify_completion_postcondition(
        **base, external_ref="sub-partner-1", channel="PARTNER",
        observed_payload={"channel": "PARTNER", "observed_sales_state": "SUBMITTED"},
    )
    assert not r_masked_sales.valid and "MISSING_OR_INVALID_SALES_STATE" in r_masked_sales.reasons

    # Cross-task ref and unrelated ref rejected
    r_cross = policy.verify_completion_postcondition(
        **base, external_ref="sub-web-1", channel="PARTNER",
        observed_payload={"channel": "PARTNER"},
    )
    assert not r_cross.valid
    assert "EXTERNAL_REF_MISMATCH" in r_cross.reasons
    assert "OPERATION_CORRELATION_MISMATCH" in r_cross.reasons

    r_unrel = policy.verify_completion_postcondition(
        **base, external_ref="unrelated-ref-9", channel="PARTNER",
        observed_payload={"channel": "PARTNER"},
    )
    assert not r_unrel.valid and "OPERATION_CORRELATION_MISMATCH" in r_unrel.reasons

    # Legal submission -> listing mapping (3 forms)
    r_map1 = policy.verify_completion_postcondition(
        **base, external_ref="sub-partner-1", channel="PARTNER",
        observed_payload={"channel": "PARTNER", "listing_id": "listing-partner-1"},
    )
    assert r_map1.valid and r_map1.external_ref == "listing-partner-1"

    r_map2 = policy.verify_completion_postcondition(
        **base, external_ref="listing-partner-2", channel="PARTNER",
        observed_payload={"channel": "PARTNER", "submission_ref": "sub-partner-1"},
    )
    assert r_map2.valid and r_map2.external_ref == "listing-partner-2"

    r_map3 = policy.verify_completion_postcondition(
        **base, external_ref="listing-partner-3", channel="PARTNER",
        reconciliation_token="recon-partner-1",
        observed_payload={"channel": "PARTNER"},
    )
    assert r_map3.valid and r_map3.external_ref == "listing-partner-3"

    # Stored evidence blocks cross-task ref and unmapped mismatch, allows recorded mapping
    ev = {
        "evidence_type": "CHANNEL_PUBLICATION_READBACK",
        "source_account": "acct-a",
        "environment": "SANDBOX",
        "external_ref": "sub-web-1",
        "source_revision": "1",
        "verified_at": "2026-12-17T01:05:00Z",
        "payload_hash": "a" * 64,
        "verifier_version": "v1",
    }
    task = {"operation": "publication.update", "postcondition": pc, "request_snapshot": snap}
    ok_cross, reasons_cross = policy.verify_stored_completion_evidence(
        task=task, evidence=ev, expected_account_id="acct-a", expected_environment="SANDBOX",
        expected_external_ref="sub-partner-1", other_task_external_refs=("sub-web-1",),
    )
    assert not ok_cross and "EXTERNAL_REF_MISMATCH" in reasons_cross

    ok_mapped, reasons_mapped = policy.verify_stored_completion_evidence(
        task=task, evidence={**ev, "external_ref": "listing-partner-1"},
        expected_account_id="acct-a", expected_environment="SANDBOX",
        expected_external_ref="sub-partner-1", other_task_external_refs=("sub-web-1",),
        allowed_mapped_external_refs=("listing-partner-1",),
    )
    assert ok_mapped and reasons_mapped == ()


def test_inbound_source_and_correlation_for_non_succeeded_events():
    """Finding 2 回歸：非成功事件（FAILED/CANCELLED/PENDING/UNKNOWN）必驗來源與操作關聯。"""
    snap = {"channel": "WEB", "account": "acct-a", "resource_revision": 1}
    pc = {"channel_live_with_evidence": True, "channel": "WEB"}
    common = dict(
        operation="publication.update",
        postcondition=pc,
        request_snapshot=snap,
        expected_account_id="acct-a",
        expected_environment="SANDBOX",
        expected_external_ref="sub-web-1",
        expected_reconciliation_token="recon-web-1",
        expected_business_key="pub:w:web",
        other_task_external_refs=("sub-partner-1",),
    )

    assert "MISSING_SOURCE_ACCOUNT" in policy.verify_inbound_source_and_correlation(
        **common, environment="SANDBOX", external_ref="sub-web-1"
    )
    assert "SOURCE_ACCOUNT_MISMATCH" in policy.verify_inbound_source_and_correlation(
        **common, source_account="acct-b", environment="SANDBOX", external_ref="sub-web-1"
    )
    assert "ENVIRONMENT_MISMATCH" in policy.verify_inbound_source_and_correlation(
        **common, source_account="acct-a", environment="PRODUCTION", external_ref="sub-web-1"
    )
    assert "MISSING_OPERATION_CORRELATION" in policy.verify_inbound_source_and_correlation(
        **common, source_account="acct-a", environment="SANDBOX"
    )
    assert "OPERATION_CORRELATION_MISMATCH" in policy.verify_inbound_source_and_correlation(
        **common, source_account="acct-a", environment="SANDBOX", external_ref="sub-partner-1"
    )
    assert "CHANNEL_MISMATCH" in policy.verify_inbound_source_and_correlation(
        **common, source_account="acct-a", environment="SANDBOX", external_ref="sub-web-1",
        channel="WEB", observed_payload={"channel": "PARTNER"},
    )
    assert policy.verify_inbound_source_and_correlation(
        **common, source_account="acct-a", environment="SANDBOX", external_ref="sub-web-1"
    ) == ()
    assert policy.verify_inbound_source_and_correlation(
        **common, source_account="acct-a", environment="SANDBOX", reconciliation_token="recon-web-1"
    ) == ()


def test_overlapping_expected_and_other_task_external_ref_still_rejected():
    """d0fac7a5 回歸：即使 expected_external_ref 與其他任務 ref 重疊，也不可將該 ref 從 other_refs 丟棄。"""
    snap = {"channel": "WEB", "account": "acct-a", "resource_revision": 1}
    pc = {"channel_live_with_evidence": True, "channel": "WEB"}
    ver = policy.verify_completion_postcondition(
        operation="publication.update",
        postcondition=pc,
        request_snapshot=snap,
        source_account="acct-a",
        environment="SANDBOX",
        external_ref="shared-ref-1",
        source_revision="1",
        observed_payload={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
        expected_account_id="acct-a",
        expected_environment="SANDBOX",
        expected_external_ref="shared-ref-1",
        other_task_external_refs=("shared-ref-1",),
    )
    assert not ver.valid
    assert "EXTERNAL_REF_MISMATCH" in ver.reasons
    assert "OPERATION_CORRELATION_MISMATCH" in ver.reasons

    ev = {
        "evidence_type": "CHANNEL_PUBLICATION_READBACK",
        "source_account": "acct-a",
        "environment": "SANDBOX",
        "external_ref": "shared-ref-1",
        "source_revision": "1",
        "verified_at": "2026-12-17T01:05:00Z",
        "payload_hash": "a" * 64,
        "verifier_version": "v1",
    }
    task = {"operation": "publication.update", "postcondition": pc, "request_snapshot": snap}
    ok, reasons = policy.verify_stored_completion_evidence(
        task=task,
        evidence=ev,
        expected_account_id="acct-a",
        expected_environment="SANDBOX",
        expected_external_ref="shared-ref-1",
        other_task_external_refs=("shared-ref-1",),
    )
    assert not ok
    assert "EXTERNAL_REF_MISMATCH" in reasons


def test_extract_task_correlation_context_ignores_polluted_cross_task_token_events():
    """e67bd591 回歸：舊版污染之 waiting_external/result_unknown 跨任務 token 不得改綁或污染兄弟任務。"""
    events = [
        {
            "event_type": "execution.waiting_external",
            "payload": {
                "task_id": "t-web",
                "external_reference": "ref-web",
                "reconciliation_token": "tok-web",
                "waiting_on": "WAITING_CHANNEL_REVIEW",
                "bound_account_id": "acct-a",
                "bound_environment": "SANDBOX",
            },
        },
        {
            "event_type": "execution.waiting_external",
            "payload": {
                "task_id": "t-partner",
                "external_reference": "ref-partner",
                "reconciliation_token": "tok-partner",
                "waiting_on": "WAITING_CHANNEL_REVIEW",
            },
        },
        # Legacy polluted waiting_external on WEB carrying PARTNER's token
        {
            "event_type": "execution.waiting_external",
            "payload": {
                "task_id": "t-web",
                "external_reference": "ref-web",
                "reconciliation_token": "tok-partner",
                "waiting_on": "POISONED_WAIT",
            },
        },
        # Legacy polluted result_unknown on WEB carrying PARTNER's token and ref
        {
            "event_type": "execution.result_unknown",
            "payload": {
                "task_id": "t-web",
                "external_reference": "ref-partner",
                "reconciliation_token": "tok-partner",
                "waiting_on": "TIMEOUT",
            },
        },
        # Unanchored task trying to claim PARTNER's token after PARTNER anchored it
        {
            "event_type": "execution.result_unknown",
            "payload": {
                "task_id": "t-other",
                "external_reference": "ref-other",
                "reconciliation_token": "tok-partner",
                "waiting_on": "TIMEOUT",
            },
        },
    ]

    web_ctx = policy.extract_task_correlation_context(
        target_task_id="t-web", events=events, trusted_obs_refs={"t-web": ["ref-web"], "t-partner": ["ref-partner"]}
    )
    assert web_ctx["external_reference"] == "ref-web"
    assert web_ctx["reconciliation_token"] == "tok-web"
    assert web_ctx["waiting_on"] == "WAITING_CHANNEL_REVIEW"
    assert "ref-partner" in web_ctx["other_task_external_refs"]
    assert "tok-partner" in web_ctx["other_task_reconciliation_tokens"]

    partner_ctx = policy.extract_task_correlation_context(
        target_task_id="t-partner", events=events, trusted_obs_refs={"t-web": ["ref-web"], "t-partner": ["ref-partner"]}
    )
    assert partner_ctx["external_reference"] == "ref-partner"
    assert partner_ctx["reconciliation_token"] == "tok-partner"
    assert "tok-partner" not in partner_ctx["other_task_reconciliation_tokens"]
    assert "ref-partner" not in partner_ctx["other_task_external_refs"]

    other_ctx = policy.extract_task_correlation_context(
        target_task_id="t-other",
        events=events,
        trusted_obs_refs={"t-other": ["ref-other"]},
    )
    assert other_ctx["external_reference"] is None
    assert other_ctx["reconciliation_token"] is None
    assert "tok-partner" in other_ctx["other_task_reconciliation_tokens"]

    # Legal submission -> listing mapping via execution.verified remains allowed
    mapped_events = events + [
        {
            "event_type": "execution.verified",
            "payload": {
                "task_id": "t-web",
                "external_reference": "listing-web-1",
                "submission_ref": "ref-web",
            },
        }
    ]
    mapped_ctx = policy.extract_task_correlation_context(target_task_id="t-web", events=mapped_events)
    assert mapped_ctx["external_reference"] == "ref-web"
    assert "listing-web-1" in mapped_ctx["allowed_mapped_external_refs"]


def test_other_task_reconciliation_token_rejected_even_without_expected_token():
    """e67bd591 回歸：即使 expected_reconciliation_token 為 None 且 external_ref 相符，跨任務 token 仍必須拒收。"""
    snap = {"channel": "WEB", "account": "acct-a", "resource_revision": 1}
    pc = {"channel_live_with_evidence": True, "channel": "WEB"}

    reasons = policy.verify_inbound_source_and_correlation(
        operation="publication.update",
        postcondition=pc,
        request_snapshot=snap,
        source_account="acct-a",
        environment="SANDBOX",
        external_ref="sub-web-1",
        reconciliation_token="tok-partner-1",
        expected_account_id="acct-a",
        expected_environment="SANDBOX",
        expected_external_ref="sub-web-1",
        expected_reconciliation_token=None,
        other_task_reconciliation_tokens=("tok-partner-1",),
    )
    assert "RECONCILIATION_TOKEN_MISMATCH" in reasons
    assert "OPERATION_CORRELATION_MISMATCH" in reasons

    ver = policy.verify_completion_postcondition(
        operation="publication.update",
        postcondition=pc,
        request_snapshot=snap,
        source_account="acct-a",
        environment="SANDBOX",
        external_ref="sub-web-1",
        source_revision="1",
        observed_payload={
            "observed_sales_state": "LIVE_VERIFIED",
            "channel": "WEB",
            "reconciliation_token": "tok-partner-1",
        },
        expected_account_id="acct-a",
        expected_environment="SANDBOX",
        expected_external_ref="sub-web-1",
        expected_reconciliation_token=None,
        other_task_reconciliation_tokens=("tok-partner-1",),
    )
    assert not ver.valid
    assert "RECONCILIATION_TOKEN_MISMATCH" in ver.reasons
    assert "OPERATION_CORRELATION_MISMATCH" in ver.reasons


def test_extract_task_correlation_context_anchors_dispatch_started_token_before_polluted_first_response():
    """c3601e6e 回歸：dispatch_started 先錨定任務 token，後續錯配初次回應不得改綁或占用兄弟 token。"""
    events = [
        {
            "event_type": "execution.dispatch_started",
            "payload": {
                "task_id": "t-web",
                "business_key": "pub:web",
                "reconciliation_token": "tok-web",
            },
        },
        {
            "event_type": "execution.waiting_external",
            "payload": {
                "task_id": "t-web",
                "external_reference": "ref-web",
                "reconciliation_token": "tok-partner",
                "waiting_on": "POISONED_WAIT",
            },
        },
        {
            "event_type": "execution.result_unknown",
            "payload": {
                "task_id": "t-web",
                "reconciliation_token": "tok-partner",
                "waiting_on": "RESPONSE_LOST",
            },
        },
        {
            "event_type": "execution.dispatch_started",
            "payload": {
                "task_id": "t-partner",
                "business_key": "pub:partner",
                "reconciliation_token": "tok-partner",
            },
        },
        {
            "event_type": "execution.waiting_external",
            "payload": {
                "task_id": "t-partner",
                "external_reference": "ref-partner",
                "reconciliation_token": "tok-partner",
                "waiting_on": "WAITING_CHANNEL_REVIEW",
            },
        },
    ]

    web_ctx = policy.extract_task_correlation_context(target_task_id="t-web", events=events)
    assert web_ctx["reconciliation_token"] == "tok-web"
    assert web_ctx["external_reference"] is None
    assert "tok-partner" in web_ctx["other_task_reconciliation_tokens"]

    partner_ctx = policy.extract_task_correlation_context(target_task_id="t-partner", events=events)
    assert partner_ctx["reconciliation_token"] == "tok-partner"
    assert partner_ctx["external_reference"] == "ref-partner"
    assert "tok-partner" not in partner_ctx["other_task_reconciliation_tokens"]
    assert "tok-web" in partner_ctx["other_task_reconciliation_tokens"]


def test_extract_task_correlation_context_authoritative_repair_releases_legacy_polluted_token():
    """P1-A 回歸：舊版無 dispatch_started token 之污染 waiting_external 不得阻止權威修復與兄弟歸屬。"""
    legacy_events = [
        {
            "event_type": "execution.dispatch_started",
            "payload": {"task_id": "t-web", "business_key": "pub:web"},
        },
        {
            "event_type": "execution.waiting_external",
            "payload": {
                "task_id": "t-web",
                "external_reference": "ref-web",
                "reconciliation_token": "tok-partner",
                "waiting_on": "WAITING_CHANNEL_REVIEW",
            },
        },
        {
            "event_type": "execution.verified",
            "payload": {
                "task_id": "t-web",
                "external_reference": "ref-web",
                "reconciliation_token": "tok-web",
            },
        },
        {
            "event_type": "execution.dispatch_started",
            "payload": {
                "task_id": "t-partner",
                "business_key": "pub:partner",
                "reconciliation_token": "tok-partner",
            },
        },
    ]

    web_ctx = policy.extract_task_correlation_context(target_task_id="t-web", events=legacy_events)
    assert web_ctx["reconciliation_token"] == "tok-web"
    assert web_ctx["reconciliation_token_verified"] is True
    assert web_ctx["external_reference"] == "ref-web"
    assert web_ctx["external_reference_verified"] is True
    assert "tok-partner" in web_ctx["other_task_reconciliation_tokens"]

    partner_ctx = policy.extract_task_correlation_context(target_task_id="t-partner", events=legacy_events)
    assert partner_ctx["reconciliation_token"] == "tok-partner"
    assert partner_ctx["reconciliation_token_verified"] is True
    assert "tok-partner" not in partner_ctx["other_task_reconciliation_tokens"]
    assert "tok-web" in partner_ctx["other_task_reconciliation_tokens"]

    # Forged later correlation_verified / waiting_external cannot hijack an existing dispatch_started anchor.
    hijack_events = legacy_events + [
        {
            "event_type": "execution.correlation_verified",
            "payload": {
                "task_id": "t-web",
                "reconciliation_token": "tok-partner",
                "external_reference": "ref-forged",
            },
        },
        {
            "event_type": "execution.waiting_external",
            "payload": {
                "task_id": "t-partner",
                "reconciliation_token": "tok-web",
                "external_reference": "ref-web",
                "ref_verified": True,
                "reconciliation_token_verified": True,
            },
        },
    ]
    web_after = policy.extract_task_correlation_context(target_task_id="t-web", events=hijack_events)
    assert web_after["reconciliation_token"] == "tok-web"
    assert web_after["external_reference"] == "ref-web"
    partner_after = policy.extract_task_correlation_context(target_task_id="t-partner", events=hijack_events)
    assert partner_after["reconciliation_token"] == "tok-partner"
    assert partner_after["external_reference"] is None


def test_extract_task_correlation_context_distinguishes_initial_clue_and_superseded_ref():
    """P1-B 回歸：區分初次線索與已核實歸屬，superseded_external_reference 排除舊觀察且保留合法映射。"""
    initial_events = [
        {
            "event_type": "execution.dispatch_started",
            "payload": {"task_id": "t-partner", "reconciliation_token": "tok-partner"},
        },
        {
            "event_type": "execution.result_unknown",
            "payload": {"task_id": "t-partner", "reconciliation_token": "tok-partner"},
        },
        {
            "event_type": "execution.dispatch_started",
            "payload": {"task_id": "t-web", "reconciliation_token": "tok-web"},
        },
        {
            "event_type": "execution.waiting_external",
            "payload": {
                "task_id": "t-web",
                "external_reference": "ref-partner",
                "reconciliation_token": "tok-web",
                "ref_verified": False,
            },
        },
    ]
    obs_refs = {"t-web": ["ref-partner"]}
    w_init = policy.extract_task_correlation_context(
        target_task_id="t-web", events=initial_events, trusted_obs_refs=obs_refs
    )
    assert w_init["external_reference"] == "ref-partner"
    assert w_init["external_reference_verified"] is False
    assert w_init["external_ref_owners"]["ref-partner"] == "t-web"
    assert w_init["verified_external_ref_tasks"] == ()

    repaired_events = initial_events + [
        {
            "event_type": "execution.correlation_verified",
            "payload": {
                "task_id": "t-web",
                "reconciliation_token": "tok-web",
                "external_reference": "ref-web",
                "superseded_external_reference": "ref-partner",
            },
        },
        {
            "event_type": "execution.correlation_verified",
            "payload": {
                "task_id": "t-partner",
                "reconciliation_token": "tok-partner",
                "external_reference": "ref-partner",
            },
        },
        {
            "event_type": "execution.verified",
            "payload": {
                "task_id": "t-web",
                "external_reference": "listing-web-99",
                "submission_ref": "ref-web",
                "reconciliation_token": "tok-web",
            },
        },
    ]
    w_rep = policy.extract_task_correlation_context(
        target_task_id="t-web", events=repaired_events, trusted_obs_refs=obs_refs
    )
    assert w_rep["external_reference"] == "ref-web"
    assert w_rep["external_reference_verified"] is True
    assert "ref-partner" in w_rep["other_task_external_refs"]
    assert "listing-web-99" in w_rep["allowed_mapped_external_refs"]

    p_rep = policy.extract_task_correlation_context(
        target_task_id="t-partner", events=repaired_events, trusted_obs_refs=obs_refs
    )
    assert p_rep["external_reference"] == "ref-partner"
    assert p_rep["external_reference_verified"] is True
    assert "ref-partner" not in p_rep["other_task_external_refs"]
    assert "ref-web" in p_rep["other_task_external_refs"]
    assert "listing-web-99" in p_rep["other_task_external_refs"]


def test_extract_submission_ref_and_mapped_correlation_ownership():
    assert policy.extract_submission_ref({"submission_ref": "sub-1"}) == "sub-1"
    assert policy.extract_submission_ref({"operation_ref": "op-1"}) == "op-1"
    assert policy.extract_submission_ref({"dispatch_ref": "disp-1"}) == "disp-1"
    assert policy.extract_submission_ref({"submission_ref": "same-1", "operation_ref": "same-1"}) == "same-1"
    assert policy.extract_submission_ref({"submission_ref": "sub-1", "operation_ref": "op-2"}) is None
    assert policy.extract_submission_ref({"operation_ref": "   "}) is None
    assert policy.extract_submission_ref({"dispatch_ref": {}}) is None
    assert policy.extract_submission_ref({"operation_ref": "op-1"}, submission_ref="sub-2") is None
    assert policy.extract_submission_ref({"operation_ref": "op-1"}, submission_ref="op-1") == "op-1"
    assert policy.extract_submission_ref(None, submission_ref="sub-only") == "sub-only"

    events = [
        {
            "event_type": "execution.dispatch_started",
            "payload": {"task_id": "t-web", "reconciliation_token": "tok-web"},
        },
        {
            "event_type": "execution.dispatch_started",
            "payload": {"task_id": "t-partner", "reconciliation_token": "tok-partner"},
        },
        {
            "event_type": "execution.correlation_verified",
            "payload": {
                "task_id": "t-partner",
                "reconciliation_token": "tok-partner",
                "external_reference": "sub-partner-1",
                "mapped_external_references": ["listing-partner-123"],
            },
        },
        {
            "event_type": "execution.inbound_event_applied",
            "payload": {
                "task_id": "t-web",
                "outcome": "SUCCEEDED",
                "external_ref": "listing-web-456",
                "submission_ref": "sub-web-1",
            },
        },
        # Forged sibling claim reusing PARTNER's mapped listing must be ignored.
        {
            "event_type": "execution.correlation_verified",
            "payload": {
                "task_id": "t-web",
                "reconciliation_token": "tok-web",
                "external_reference": "sub-web-1",
                "mapped_external_references": ["listing-partner-123"],
            },
        },
    ]

    w_ctx = policy.extract_task_correlation_context(target_task_id="t-web", events=events)
    assert w_ctx["external_reference"] == "sub-web-1"
    assert w_ctx["external_reference_verified"] is True
    assert "sub-partner-1" in w_ctx["other_task_external_refs"]
    assert "listing-partner-123" in w_ctx["other_task_external_refs"]
    assert w_ctx["external_ref_owners"]["listing-partner-123"] == "t-partner"
    assert w_ctx["external_ref_owners"]["sub-partner-1"] == "t-partner"
    assert "t-web" in w_ctx["verified_external_ref_tasks"]
    assert "t-partner" in w_ctx["verified_external_ref_tasks"]

    p_ctx = policy.extract_task_correlation_context(target_task_id="t-partner", events=events)
    assert p_ctx["external_reference"] == "sub-partner-1"
    assert p_ctx["external_reference_verified"] is True
    assert "sub-web-1" in p_ctx["other_task_external_refs"]
    assert "listing-web-456" in p_ctx["other_task_external_refs"]
    assert p_ctx["external_ref_owners"]["sub-web-1"] == "t-web"
    assert p_ctx["external_ref_owners"]["listing-web-456"] == "t-web"
