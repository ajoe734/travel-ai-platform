"""改善工作只在既有工作台主管決策流程處理。外部渠道和交易使用替身。"""
from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from db.repository import execution_repository, insight_repository, work_repository
from services.authorization import canonical_json
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.insights import workflow
from services.insights.service import InsightService
from services.workbench.errors import AuthorizationStaleError, DecisionNotPendingError
from services.workbench.repository import PostgresWorkbenchRepository, WorkbenchAuthority
from services.workbench.schema_validation import validate_work
from tests.full_v1.application.test_http_entrypoint import ACTOR, NOW, TENANT, app, call, proposal
from tests.full_v1.improvement.test_improvement_workflow import (
    _mk_readback_evidence,
    _run_aggregate_with_stub_repos,
)
from tests.full_v1.improvement.test_planning_and_review import _pair_results
from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult


def _awaiting_review():
    target = app()
    _, work, _ = call(target, "POST", "/v1/workbench/works", body=proposal())
    path = f"/v1/workbench/works/{work['id']}"
    assert call(target, "POST", path + "/input", body={"asset_waived": True})[0] == 200
    status, card, _ = call(target, "POST", path + "/request-decision", body={"expires_at": "2026-12-21T02:00:00Z"})
    assert status == 200
    decision = card["decision"]
    binding = dict(
        expires_at=decision["expires_at"],
        decision_id=decision["id"],
        if_match_revision=decision["revision"],
        if_match_payload_hash=decision["payload_hash"],
    )
    return target, path, card, binding


def _make_managed_improvement_fixture():
    target_app, _, original, binding = _awaiting_review()
    service = target_app._workbench
    repo = service._repo
    wid, did = original["work"]["id"], binding["decision_id"]
    work = repo._works[TENANT, wid]
    work["work_type"] = "IMPROVEMENT"
    decision = repo._decisions[TENANT, did]
    decision["decision_type"] = "IMPROVEMENT_COMMERCIAL_DECISION"
    target_ref = dict(tenant_id=TENANT, id=str(uuid4()))
    version_id, account_id = str(uuid4()), str(uuid4())
    display = decision["display_payload"]
    item = dict(
        display["manifest_items"][0],
        item_id=f"publish:{version_id}:OTA:{account_id}:1",
        account=account_id,
        channel="OTA",
        resource_ref=target_ref,
        resource_revision=1,
        purpose="CONTENT_UPDATE",
    )
    display.update(
        target_type="SERVICE",
        purpose="CONTENT_UPDATE",
        target_id=target_ref,
        target_revision=decision["target_revision"],
        root_business_key="improvement:managed-test",
        manifest_items=[item],
    )
    decision["payload_hash"] = binding["if_match_payload_hash"] = payload_hash(display)
    context = replace(target_app._sessions.resolve("Bearer merchant"), session_id=str(uuid4()))
    command = SimpleNamespace(role="OPERATOR", actor=ACTOR["actor_id"], tenant=TENANT, conn=None)
    session = SimpleNamespace(command=lambda _: nullcontext(command))
    service._store_session = lambda _: nullcontext((session, object()))
    return target_app, service, repo, wid, did, work, decision, binding, context, command


@pytest.mark.parametrize("selected,expected", [("approve", "RUNNING"), ("defer", "CANCELLED")])
def test_improvement_uses_existing_workbench_confirmation(selected, expected):
    (_, service, repo, wid, did, work, decision, binding, context, command) = (
        _make_managed_improvement_fixture()
    )

    def refresh(ctx=context, actor=ACTOR):
        return service.request_decision_with_nonce(
            TENANT, wid, NOW, binding["expires_at"], actor=actor, binding=binding, context=ctx
        )

    # OPERATOR and missing/untrusted contexts cannot read decision_card or re-issue nonce.
    assert "decision_card" not in service.get_work_status(TENANT, wid, context=context)
    assert "can_review_improvement" not in service.get_work_status(TENANT, wid, context=context)
    with pytest.raises(PermissionError):
        refresh()
    with pytest.raises(PermissionError):
        refresh(ctx=None)

    command.role = "MANAGER"
    bad_contexts = [
        replace(context, expires_at="2026-12-19T00:00:00Z"),
        replace(context, capabilities=frozenset({"workbench:read", "workbench:write", "journeys:offline"})),
        replace(context, capabilities=frozenset({"workbench:read"})),
        replace(context, tenant_id=str(uuid4())),
        replace(context, session_id=None),
    ]
    for bad_ctx in bad_contexts:
        if bad_ctx.tenant_id != TENANT:
            with pytest.raises(PermissionError):
                service.get_work_status(TENANT, wid, context=bad_ctx)
        else:
            assert "decision_card" not in service.get_work_status(TENANT, wid, context=bad_ctx)
        with pytest.raises(PermissionError):
            refresh(ctx=bad_ctx)
    with pytest.raises(PermissionError):
        refresh(actor={"actor_kind": "EMPLOYEE", "actor_id": str(uuid4())})

    # Authorized MANAGER sees decision card (both normal and read_trace paths).
    status = service.get_work_status(TENANT, wid, context=context)
    assert status["can_review_improvement"] and status["decision_card"]["decision_id"] == did
    trace_status = service.get_work_status(
        TENANT, wid, context=context,
        read_trace=lambda _ctx, w: {"work_id": w, "tenant_id": TENANT, "work_status": "WAITING_DECISION"},
    )
    assert trace_status["can_review_improvement"] and trace_status["decision_card"]["decision_id"] == did

    # read_trace denial must not leak decision card.
    with pytest.raises(PermissionError):
        service.get_work_status(
            TENANT, wid, context=context,
            read_trace=lambda _ctx, _w: (_ for _ in ()).throw(PermissionError("denied")),
        )

    # OPERATOR with read_trace authorized still does not get decision_card.
    command.role = "OPERATOR"
    op_trace = service.get_work_status(
        TENANT, wid, context=context,
        read_trace=lambda _ctx, w: {"work_id": w, "tenant_id": TENANT, "work_status": "WAITING_DECISION"},
    )
    assert "decision_card" not in op_trace and "can_review_improvement" not in op_trace
    command.role = "MANAGER"

    # Cross-paired decision_type rejected.
    decision["decision_type"] = "SERVICE_REVISION_APPROVAL"
    with pytest.raises(AuthorizationStaleError):
        refresh()
    decision["decision_type"] = "IMPROVEMENT_COMMERCIAL_DECISION"

    _, _, nonce = refresh()

    def submit(**overrides):
        kwargs = dict(
            approved_by=ACTOR,
            verified_actor_ref="login",
            nonce_id=nonce,
            idempotency_key="decision",
            context=context,
        )
        kwargs.update(overrides)
        return service.submit_decision(
            TENANT, did, NOW, selected,
            binding["if_match_revision"], binding["if_match_payload_hash"],
            **kwargs,
        )

    # Missing trusted nonce / idempotency_key / verified_actor_ref (on approve) rejected.
    with pytest.raises(AuthorizationError):
        submit(nonce_id=None)
    with pytest.raises(AuthorizationError):
        submit(idempotency_key=None)
    if selected == "approve":
        with pytest.raises(AuthorizationError):
            submit(verified_actor_ref=None)

    # OPERATOR and invalid contexts rejected with zero task creation.
    command.role = "OPERATOR"
    with pytest.raises(PermissionError):
        submit()
    assert not repo.list_tasks_for_work(TENANT, wid)
    command.role = "MANAGER"
    with pytest.raises(PermissionError):
        submit(context=None)
    with pytest.raises(PermissionError):
        submit(approved_by={"actor_kind": "EMPLOYEE", "actor_id": str(uuid4())})
    assert not repo.list_tasks_for_work(TENANT, wid)

    # Valid MANAGER submission executes or cancels.
    result = submit()
    assert result["status"] == expected
    tasks = repo.list_tasks_for_work(TENANT, wid)
    assert len(tasks) == (2 if selected == "approve" else 0)
    if selected == "approve":
        group = next(t for t in tasks if t["kind"] == "GROUP")
        child = next(t for t in tasks if t["kind"] == "ACTION")
        assert group["business_key"] == "improvement:managed-test"
        assert child["business_key"] == f"improvement:managed-test:{child['postcondition']['item_id']}"
        assert child["request_snapshot"] == group["request_snapshot"]["manifest_items"][0]

    # Replay fails closed with no duplicate tasks.
    with pytest.raises(DecisionNotPendingError):
        submit()
    assert len(repo.list_tasks_for_work(TENANT, wid)) == (2 if selected == "approve" else 0)


@pytest.mark.parametrize("mutation", [
    "non_publication_op",
    "non_content_purpose",
    "non_service_target",
    "bad_options",
    "empty_manifest",
    "missing_channel",
    "missing_account",
    "cross_tenant_resource",
    "unsorted_items",
    "duplicate_items",
    "legacy_item_id_format",
    "mismatched_item_id_channel",
    "mismatched_item_id_account",
    "duplicate_channel_account",
])
def test_general_improvement_not_treated_as_managed_publication(mutation):
    (_, service, repo, wid, did, _work, decision, binding, context, command) = (
        _make_managed_improvement_fixture()
    )
    command.role = "MANAGER"
    display = decision["display_payload"]
    item = dict(display["manifest_items"][0])
    _, ver_id, _ch, acc_id, _rev = item["item_id"].split(":")
    other_acc = str(uuid4())

    if mutation == "non_publication_op":
        display["operation"] = "booking.update"
        item["operation"] = "booking.update"
        display["manifest_items"] = [item]
    elif mutation == "non_content_purpose":
        display["purpose"] = "DISCOUNT"
        item["purpose"] = "DISCOUNT"
        display["manifest_items"] = [item]
    elif mutation == "non_service_target":
        display["target_type"] = "ORDER"
    elif mutation == "bad_options":
        decision["options"] = [
            {"option_id": "approve_improvement", "description": "approve"},
            {"option_id": "defer_improvement", "description": "defer"},
        ]
    elif mutation == "empty_manifest":
        display["manifest_items"] = []
    elif mutation == "missing_channel":
        item.pop("channel")
        display["manifest_items"] = [item]
    elif mutation == "missing_account":
        item.pop("account")
        display["manifest_items"] = [item]
    elif mutation == "cross_tenant_resource":
        item["resource_ref"] = {"tenant_id": str(uuid4()), "id": item["resource_ref"]["id"]}
        display["manifest_items"] = [item]
    elif mutation == "unsorted_items":
        display["manifest_items"] = [
            dict(item, channel="OTA", account=acc_id, item_id=f"publish:ffffffff-ffff-4fff-8fff-ffffffffffff:OTA:{acc_id}:1"),
            dict(item, channel="DIRECT", account=other_acc, item_id=f"publish:00000000-0000-4000-8000-000000000001:DIRECT:{other_acc}:1"),
        ]
    elif mutation == "duplicate_items":
        display["manifest_items"] = [dict(item), dict(item)]
    elif mutation == "legacy_item_id_format":
        display["manifest_items"] = [dict(item, item_id=f"publish:{ver_id}:1")]
    elif mutation == "mismatched_item_id_channel":
        display["manifest_items"] = [dict(item, item_id=f"publish:{ver_id}:DIRECT:{acc_id}:1")]
    elif mutation == "mismatched_item_id_account":
        display["manifest_items"] = [dict(item, item_id=f"publish:{ver_id}:OTA:{other_acc}:1")]
    elif mutation == "duplicate_channel_account":
        display["manifest_items"] = [
            dict(item),
            dict(item, item_id=f"publish:{ver_id}:OTA:{acc_id}:2"),
        ]

    decision["payload_hash"] = binding["if_match_payload_hash"] = payload_hash(display)

    status = service.get_work_status(TENANT, wid, context=context)
    assert "decision_card" not in status and "can_review_improvement" not in status
    with pytest.raises(AuthorizationStaleError):
        service.request_decision_with_nonce(
            TENANT, wid, NOW, binding["expires_at"], actor=ACTOR, binding=binding, context=context
        )
    with pytest.raises(AuthorizationStaleError):
        service.submit_decision(
            TENANT, did, NOW, "approve",
            binding["if_match_revision"], binding["if_match_payload_hash"],
            approved_by=ACTOR, verified_actor_ref="login", nonce_id="n1", idempotency_key="k1", context=context,
        )
    assert not repo.list_tasks_for_work(TENANT, wid)


@pytest.mark.parametrize("policy", (False, True))
def test_review_requires_a_live_service_account_and_matching_original_proposal(policy):
    work, case, decision, service_id, account, version = (str(uuid4()) for _ in range(6))
    if policy:
        decision = None
    principal = dict(actor_kind="AI_AGENT", actor_id=str(uuid4()))
    target = dict(tenant_id=TENANT, id=service_id)
    item = dict(
        item_id=f"publish:{version}:OTA:{account}:8", account=account, channel="OTA",
        resource_ref=target, resource_revision=4,
    )
    original = dict(description="集合處"), dict(estimate="待查"), dict(guide="共享")
    root = "improvement:original"
    payload = dict(
        root_business_key=root, work_revision=3, owner_revision=5, manifest_items=[item],
        content_diff=original[0], cost_impact=original[1], shared_resource_impact=original[2],
        target_id=target, target_revision=4,
    )
    conn = Mock()
    access, source, revision, retained, digest = 8, original, 4, True, payload_hash(payload)
    active_store = TENANT
    has_group_task = True
    work_status = "RUNNING"
    work_rev = 3
    executed_sqls: list[str] = []

    def query(sql, params=()):
        executed_sqls.append(sql)
        if "SELECT work_type, case_id::text, principal, revision, status FROM work" in sql:
            return _FakeResult(("IMPROVEMENT", case, principal, work_rev, work_status))
        if "SELECT t.request_snapshot" in sql:
            assert params == (TENANT, work, root)
            assert "approval_manager_retained(a.id)" in sql
            assert "store_membership" not in sql
            assert "AUTHORITY_GRANT" in sql and "IMPROVEMENT_COMMERCIAL_DECISION" in sql
            assert "execution_authorization_id'->>'tenant_id'" in sql
            return _FakeResult((payload, digest, case, principal, work_rev, decision, retained) if has_group_task else None)
        if "SELECT id::text, display_payload" in sql:
            return _FakeResult((decision, payload) if decision else None)
        if "FROM idempotency_key_record" in sql:
            assert "store.metrics.plan" not in sql
            assert "publication_batch" in sql
            assert params == (TENANT, root, decision, case, work)
            return _FakeResult(source)
        if "SELECT id::text,CASE environment" in sql:
            return _FakeResult((active_store, "MOCK"))
        assert "FROM service_version" in sql and params == (account, "OTA", case, TENANT, version, "MOCK")
        return _FakeResult((service_id, revision, access, principal, 5) if access else None)

    conn.execute.side_effect = query

    def review(*, lock_rows=True):
        PostgresWorkbenchRepository._review_improvement(
            conn, TENANT, work, 3, decision, payload, case, principal, lock_rows=lock_rows
        )

    executed_sqls.clear()
    review()
    assert any("FOR SHARE OF p" in s for s in executed_sqls)
    assert any("FOR SHARE OF c,p" in s for s in executed_sqls)

    authority = WorkbenchAuthority(conn, TENANT)
    assert authority.supports_readonly_current is True
    executed_sqls.clear()
    assert authority.current(TENANT, work, root, readonly=True) == payload
    assert all("FOR SHARE" not in s for s in executed_sqls)

    executed_sqls.clear()
    assert authority.current(TENANT, work, root) == payload
    assert any("FOR SHARE OF p" in s for s in executed_sqls)
    assert any("FOR SHARE OF c,p" in s for s in executed_sqls)
    assert authority.current(str(uuid4()), work, root) == {}

    # Legacy 3-part item_id must fail closed.
    legacy_payload = {**payload, "manifest_items": [{**item, "item_id": f"publish:{version}:8"}]}
    with pytest.raises(AuthorizationStaleError):
        PostgresWorkbenchRepository._review_improvement(
            conn, TENANT, work, 3, decision, legacy_payload, case, principal
        )

    # Pre-task approval / authorization issuance path for WAITING_DECISION (rev 2 -> expected 3) & RUNNING (rev 3).
    if not policy:
        has_group_task = False
        work_status, work_rev = "WAITING_DECISION", 2
        executed_sqls.clear()
        assert authority.current(TENANT, work, root, readonly=True) == payload
        assert all("FOR SHARE" not in s for s in executed_sqls)
        work_status, work_rev = "RUNNING", 3
        assert authority.current(TENANT, work, root) == payload
        has_group_task = True

    retained = False
    assert authority.current(TENANT, work, root) == {}
    retained, digest = True, "changed"
    assert authority.current(TENANT, work, root) == {}
    digest = payload_hash(payload)

    for source, revision, access in ((None, 4, 8), (original, 4, None), (original, 4, 9), (original, 5, 8)):
        with pytest.raises(AuthorizationStaleError):
            review()
        assert authority.current(TENANT, work, root) == {}

    source, revision, access = original, 4, 8
    active_store = str(uuid4())
    with pytest.raises(PermissionError):
        review()
    assert authority.current(TENANT, work, root) == {}


def test_pg_review_digest_enforces_pair_role_and_expiry(monkeypatch):
    tenant, wid, did, case, service_id, account, version = (str(uuid4()) for _ in range(7))
    manager_id = str(uuid4())
    manager = {"actor_kind": "EMPLOYEE", "actor_id": manager_id}
    principal = {"actor_kind": "AI_AGENT", "actor_id": str(uuid4())}
    target = {"tenant_id": tenant, "id": service_id}
    item = {
        "item_id": f"publish:{version}:OTA:{account}:3", "account": account, "channel": "OTA",
        "resource_ref": target, "resource_revision": 2,
    }
    original = ({"description": "A"}, {"labor": "1"}, {"desk": "shared"})
    payload = {
        "root_business_key": "improvement:digest-test",
        "work_revision": 3,
        "owner_revision": 4,
        "manifest_items": [item],
        "content_diff": original[0],
        "cost_impact": original[1],
        "shared_resource_impact": original[2],
        "target_id": target,
        "target_revision": 2,
    }
    digest = payload_hash(payload)
    state = {"role": "MANAGER", "work_type": "IMPROVEMENT", "decision_type": "IMPROVEMENT_COMMERCIAL_DECISION", "unexpired": True, "launched": original}

    def query(sql, params=()):
        if "store_membership" in sql:
            return _FakeResult((state["role"],) if state["role"] else None)
        if "FROM work w JOIN decision_request d" in sql:
            allowed = (state["work_type"], state["decision_type"]) in {
                ("SERVICE_REVISION", "SERVICE_REVISION_APPROVAL"),
                ("IMPROVEMENT", "IMPROVEMENT_COMMERCIAL_DECISION"),
            }
            if not allowed:
                return _FakeResult(None)
            return _FakeResult((2, {"decision_ref": {"tenant_id": tenant, "id": did}}, 1, "PENDING", digest, state["unexpired"], state["work_type"], payload, case, principal))
        if "FROM idempotency_key_record" in sql:
            return _FakeResult(state["launched"])
        if "SELECT id::text,CASE environment" in sql:
            return _FakeResult((tenant, "MOCK"))
        if "FROM service_version" in sql:
            return _FakeResult((service_id, 2, 3, principal, 4))
        raise AssertionError(sql)

    conn = Mock()
    conn.execute.side_effect = query
    monkeypatch.setattr(work_repository, "check_work_fence", lambda *a, **kw: None)
    repo = PostgresWorkbenchRepository(lambda: None, actor_id=manager_id)

    # MANAGER + valid managed improvement succeeds.
    assert repo._review_digest(conn, tenant, wid, 2, did, 1, manager) == digest

    # OPERATOR cannot review IMPROVEMENT.
    state["role"] = "OPERATOR"
    with pytest.raises(PermissionError):
        repo._review_digest(conn, tenant, wid, 2, did, 1, manager)

    # OPERATOR CAN still review SERVICE_REVISION.
    state["work_type"], state["decision_type"] = "SERVICE_REVISION", "SERVICE_REVISION_APPROVAL"
    assert repo._review_digest(conn, tenant, wid, 2, did, 1, manager) == digest

    # Cross-paired types rejected.
    state["work_type"], state["decision_type"] = "IMPROVEMENT", "SERVICE_REVISION_APPROVAL"
    state["role"] = "MANAGER"
    with pytest.raises(AuthorizationStaleError):
        repo._review_digest(conn, tenant, wid, 2, did, 1, manager)

    # Expired or unmanaged/missing launch record rejected.
    state["work_type"], state["decision_type"] = "IMPROVEMENT", "IMPROVEMENT_COMMERCIAL_DECISION"
    state["unexpired"] = False
    with pytest.raises(AuthorizationStaleError):
        repo._review_digest(conn, tenant, wid, 2, did, 1, manager)
    state["unexpired"], state["launched"] = True, None
    with pytest.raises(AuthorizationStaleError):
        repo._review_digest(conn, tenant, wid, 2, did, 1, manager)


@pytest.mark.parametrize("selected,expected", [("approve", "RUNNING"), ("defer", "CANCELLED")])
def test_service_revision_regression_and_pair_isolation(selected, expected):
    _, service, repo, wid, did, _work, decision, binding, context, command = _make_managed_improvement_fixture()
    # Restore as SERVICE_REVISION pair.
    work = repo._works[TENANT, wid]
    work["work_type"] = "SERVICE_REVISION"
    decision["decision_type"] = "SERVICE_REVISION_APPROVAL"
    display = decision["display_payload"]
    display["target_type"] = "SERVICE_VERSION"
    display["purpose"] = "SERVICE_REVISION_PUBLICATION"
    display["target_id"] = decision["work_id"]
    decision["payload_hash"] = binding["if_match_payload_hash"] = payload_hash(display)

    # Cross-pair rejection: SERVICE_REVISION must not accept IMPROVEMENT_COMMERCIAL_DECISION.
    decision["decision_type"] = "IMPROVEMENT_COMMERCIAL_DECISION"
    assert "decision_card" not in service.get_work_status(TENANT, wid, context=context)
    with pytest.raises(AuthorizationStaleError):
        service.submit_decision(
            TENANT, did, NOW, selected,
            binding["if_match_revision"], binding["if_match_payload_hash"],
            approved_by=ACTOR, nonce_id="n1", context=context,
        )
    decision["decision_type"] = "SERVICE_REVISION_APPROVAL"

    # OPERATOR still works for SERVICE_REVISION.
    command.role = "OPERATOR"
    assert service.get_work_status(TENANT, wid, context=context)["decision_card"]["decision_id"] == did
    _, _, nonce = service.request_decision_with_nonce(
        TENANT, wid, NOW, binding["expires_at"], actor=ACTOR, binding=binding, context=context
    )
    out = service.submit_decision(
        TENANT, did, NOW, selected,
        binding["if_match_revision"], binding["if_match_payload_hash"],
        approved_by=ACTOR, verified_actor_ref="login", nonce_id=nonce, idempotency_key="sr-1", context=context,
    )
    assert out["status"] == expected


def _approved_batch(monkeypatch, second_channel=None):
    target_app, _, _, _ = _awaiting_review()
    service = target_app._workbench
    repo = service._repo
    case_id = str(uuid4())
    service_id = str(uuid4())
    version_id = str(uuid4())
    direct_account, ota_account = sorted((str(uuid4()), str(uuid4())))
    ai_principal = {"actor_kind": "AI_AGENT", "actor_id": str(uuid4())}
    expiry = "2026-12-21T02:00:00+00:00"
    created_works: dict[str, dict] = {}
    created_decisions: dict[str, dict] = {}

    class _StubConn:
        def transaction(self):
            return nullcontext()

        def execute(self, sql, params=()):
            if "SELECT owner_revision FROM case_record" in sql:
                return _FakeResult((5,))
            raise AssertionError(sql)

    class _StubAuthSvc:
        def create_decision(self, **kw):
            did = str(uuid4())
            dec = {
                "tenant_id": kw["tenant_id"],
                "id": did,
                "work_id": kw["work_id"],
                "decision_type": kw["decision_type"],
                "revision": 1,
                "status": "PENDING",
                "options": kw["options"],
                "display_payload": kw["display_payload"],
                "payload_hash": canonical_json.payload_hash(kw["display_payload"]),
                "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
                "target_revision": kw["target_revision"],
                "expires_at": kw["expires_at"],
                "requested_role": kw["requested_role"],
                "created_at": kw["created_at"],
            }
            created_decisions[did] = dec
            return dec, "init-nonce"

    def _mk_work(_conn, **kw):
        w = {
            "tenant_id": kw["tenant_id"], "id": kw["work_id"], "case_id": kw["case_id"],
            "work_type": kw["work_type"], "objective": kw["objective"],
            "completion_contract_version": kw["completion_contract_version"],
            "completion_conditions": kw["completion_conditions"],
            "principal": kw["principal"], "status": kw["status"],
            "revision": 1, "created_at": NOW, "updated_at": NOW,
        }
        created_works[w["id"]] = w
        return dict(w)

    def _upd_work(_conn, *, tenant_id, work_id, expected_revision, new_status, waiting_decision=None, **kw):
        w = created_works[work_id]
        assert w["revision"] == expected_revision
        w["status"] = new_status
        w["revision"] += 1
        if waiting_decision is not None:
            w["waiting_decision"] = waiting_decision
        return dict(w)

    monkeypatch.setattr(insight_repository, "lock_launch_idempotency", lambda *a, **kw: None)
    monkeypatch.setattr(insight_repository, "record_launch_idempotency", lambda *a, **kw: None)
    monkeypatch.setattr(insight_repository, "verify_proposal_evidence_refs", lambda *a, **kw: None)
    monkeypatch.setattr(work_repository, "create_work", _mk_work)
    monkeypatch.setattr(work_repository, "create_work_plan", lambda *a, **kw: None)
    monkeypatch.setattr(work_repository, "create_work_context", lambda *a, **kw: None)
    monkeypatch.setattr(work_repository, "update_work_status", _upd_work)
    monkeypatch.setattr(work_repository, "append_work_event", lambda *a, **kw: 1)

    ins = InsightService()
    monkeypatch.setattr(
        ins, "propose_change",
        lambda _conn, **kw: {
            "id": str(uuid4()), "revision": 1, "work_id": kw["work_id"],
            "content_diff": kw["content_diff"], "cost_impact": kw["cost_impact"],
            "shared_resource_impact": kw["shared_resource_impact"],
        },
    )
    target_ref = {"tenant_id": TENANT, "id": service_id}
    item_a = {
        "item_id": f"publish:{version_id}:DIRECT:{direct_account}:1", "operation": "publication.update",
        "purpose": "CONTENT_UPDATE", "account": direct_account, "channel": "DIRECT",
        "resource_ref": target_ref, "resource_revision": 1, "expires_at": expiry,
    }
    item_b = {
        "item_id": f"publish:{version_id}:{second_channel}:{ota_account}:1", "operation": "publication.update",
        "purpose": "CONTENT_UPDATE", "account": ota_account, "channel": second_channel,
        "resource_ref": target_ref, "resource_revision": 1, "expires_at": expiry,
    }
    items = [item_a, item_b] if second_channel else [item_a]
    launched = workflow.launch_improvement_work(
        _StubConn(), tenant_id=TENANT, case_id=case_id,
        business_key="improvement:two-item-wb", objective="雙渠道集合處說明更新",
        insight_id=None, evidence_refs=[{"ref": "insight:1"}], hypothesis_refs=[],
        content_diff={"description": "北門集合"}, cost_impact={"labor": "5"},
        shared_resource_impact={"desk": "shared"}, required_material=[],
        principal=ai_principal, operation="publication.update", purpose="CONTENT_UPDATE",
        data_purpose="channel_update", target_type="SERVICE", target_id=target_ref,
        target_revision=1, service_or_policy_version="content-v1",
        manifest_items=items, expires_at=expiry, now=NOW,
        customer_impact="說明集合處", commercial_commitment_change=True,
        publication_batch=True, authorization_service=_StubAuthSvc(),
        decision_options=[{"option_id": "approve", "description": "核准"}, {"option_id": "defer", "description": "暫不採用"}],
        service=ins,
    )
    w, dec = launched["work"], launched["decision"]
    wid, did = w["id"], dec["id"]
    repo._works[TENANT, wid] = {**w, "case_id": {"tenant_id": TENANT, "id": case_id}, "execution_task_refs": []}
    repo._decisions[TENANT, did] = dec

    # Verify same-version two-channel manifest (both access_revision=1) passes _review_improvement.
    review_conn = Mock()
    seen_review_targets = []

    def _review_query(sql, params=()):
        if "FROM idempotency_key_record" in sql:
            return _FakeResult(({"description": "北門集合"}, {"labor": "5"}, {"desk": "shared"}))
        if "SELECT id::text,CASE environment" in sql:
            return _FakeResult((TENANT, "MOCK"))
        if "FROM service_version" in sql:
            seen_review_targets.append((params[0], params[1], params[4]))
            return _FakeResult((service_id, 1, 1, ai_principal, 5))
        raise AssertionError(sql)

    review_conn.execute.side_effect = _review_query
    PostgresWorkbenchRepository._review_improvement(
        review_conn, TENANT, wid, 3, did, dec["display_payload"], case_id, ai_principal
    )
    assert seen_review_targets == [(item["account"], item["channel"], version_id) for item in items]

    context = replace(target_app._sessions.resolve("Bearer merchant"), session_id=str(uuid4()))
    cmd = SimpleNamespace(role="MANAGER", actor=ACTOR["actor_id"], tenant=TENANT, conn=None)
    service._store_session = lambda _: nullcontext((SimpleNamespace(command=lambda _: nullcontext(cmd)), object()))

    binding = {"decision_id": did, "if_match_revision": dec["revision"], "if_match_payload_hash": dec["payload_hash"]}
    _, _, nonce = service.request_decision_with_nonce(TENANT, wid, NOW, expiry, actor=ACTOR, binding=binding, context=context)
    running = service.submit_decision(
        TENANT, did, NOW, "approve", dec["revision"], dec["payload_hash"],
        approved_by=ACTOR, verified_actor_ref="login", nonce_id=nonce, idempotency_key="multi-wb-1", context=context,
    )
    assert running["status"] == "RUNNING" and running["revision"] == 3
    validate_work(running)
    tasks = repo.list_tasks_for_work(TENANT, wid)
    actions = [t for t in tasks if t["kind"] == "ACTION"]
    assert len(actions) == len(items)
    by_item = {t["postcondition"]["item_id"]: t for t in actions}
    for item in items:
        assert by_item[item["item_id"]]["business_key"] == f"improvement:two-item-wb:{item['item_id']}"

    # UI-15 以同一批次的執行快照及實際聚合所得的完成條件查回分項。
    proposal = dict(launched["proposal"], tenant_id=TENANT, case_id=case_id, status="DISCUSSING")
    binding = {"tenant_id": TENANT, "case_id": case_id, "work_id": wid, "proposal_id": proposal["id"], "revision": 1}
    monkeypatch.setattr(insight_repository, "lock_observation_binding", Mock(return_value=binding))
    monkeypatch.setattr(insight_repository, "observation_event", Mock(return_value=None))

    group, = [t for t in tasks if t["kind"] == "GROUP"]
    approved = repo.get_decision(TENANT, did)
    assert approved["status"] == "APPROVED" and approved["payload_hash"] == group["request_hash"]
    authority = running["authority_context"]["execution_authorization_id"]
    authorization = dict(
        authority, work_id=wid, root_business_key=group["business_key"],
        manifest_hash=payload_hash(approved["display_payload"]["manifest_items"]),
        policy_versions=[approved["display_payload"]["service_or_policy_version"]],
        capabilities=["publication.update"], approval_refs=[{"tenant_id": TENANT, "id": str(uuid4())}],
    )
    original = {
        "proposal_id": proposal["id"], "proposal_revision": 1, "authorization_id": authority["id"],
        "use_id": str(uuid4()), "root_task_id": group["id"], "request_hash": approved["payload_hash"],
        "environment": "TEST", "items": {
            key: {"task": {"tenant_id": TENANT, "id": t["id"]}, "request_hash": t["request_hash"]}
            for key, t in by_item.items()
        },
    }

    stored = [
        dict(t, work_id=wid, parent_task_id=t.get("parent_task_id", {}).get("id"),
             authorization_use_id=original["use_id"], manifest_item_id=t["postcondition"].get("item_id"))
        for t in tasks
    ]
    return {
        "work": dict(running, case_id=case_id), "tasks": stored, "proposal": proposal, "publications": [],
        "evidence": [], "decisions": [approved], "authorizations": [authorization], "publication_binding": original,
    }


def _effect(monkeypatch, state, revision=1):
    monkeypatch.setattr(insight_repository, "read_proposal_execution_state", Mock(return_value=state))
    effect = workflow.review_improvement_effect(
        SimpleNamespace(transaction=nullcontext), tenant_id=TENANT, proposal_id=state["proposal"]["id"],
        revision=revision, now=NOW,
    )
    assert effect["causality"] == "not_established"
    assert effect["proposal_id"] == state["proposal"]["id"]
    result = effect["execution"]
    assert result["work_id"] == state["work"]["id"] and result["work_status"] == state["work"]["status"]
    assert [e["id"] for e in result["evidence_refs"]] == [e["id"] for e in state["evidence"]]
    return effect


@pytest.fixture
def readback_batch(monkeypatch):
    state = _approved_batch(monkeypatch)
    work = state["work"]
    action, = [t for t in state["tasks"] if t["kind"] == "ACTION"]
    action["status"] = "DONE"
    proof = _mk_readback_evidence(str(uuid4()), action["id"], action["request_snapshot"]["account"], "ext-a", NOW)
    state["evidence"] = [dict(proof, tenant_id=TENANT, work_id=work["id"])]
    state["publication_binding"]["trusted_refs"] = {action["id"]: ["ext-a"]}
    state["work"] = _run_aggregate_with_stub_repos(
        tenant_id=TENANT, case_id=work["case_id"], work_state={"work": work},
        tasks_state=state["tasks"], evidence_state=state["evidence"], now=NOW,
    )
    assert state["work"]["status"] == "COMPLETED"
    return state


def test_single_channel_original_key_readback(monkeypatch, readback_batch):
    effect = _effect(monkeypatch, readback_batch)
    assert effect["summary_state"] == "UPDATED_AWAITING_OBSERVATION"
    execution = effect["execution"]
    assert execution["channels"] == []
    assert (execution["live_channels"], execution["unfinished_channels"]) == (["DIRECT"], [])


def test_policy_batch_requires_proposal_on_both_group_and_action(monkeypatch, readback_batch):
    state = readback_batch
    group, action = sorted(state["tasks"], key=lambda t: t["kind"] == "ACTION")
    auth, = state["authorizations"]
    auth["grant_refs"] = auth.pop("approval_refs")
    state["decisions"] = []
    group["request_snapshot"]["work_revision"] = 1
    group["request_hash"] = state["publication_binding"]["request_hash"] = payload_hash(group["request_snapshot"])
    group["postcondition"] = {"proposal_id": state["proposal"]["id"], "item_count": 1}
    action["postcondition"]["proposal_id"] = state["proposal"]["id"]
    view = _effect(monkeypatch, state)["execution"]
    assert view["authorization_mode"] == "STANDING_POLICY" and view["live_channels"] == ["DIRECT"]
    for task in (group, action):
        with monkeypatch.context() as patch:
            patch.setitem(task["postcondition"], "proposal_id", str(uuid4()))
            assert _effect(patch, state)["execution"]["live_channels"] == []


def test_original_authority_wins_in_both_orders_and_fails_closed(monkeypatch, readback_batch):
    state = readback_batch
    original, = state["authorizations"]
    other = dict(original, id=str(uuid4()), approval_refs=[], grant_refs=[{"tenant_id": TENANT, "id": str(uuid4())}])
    for rows in ([other, original], [original, other]):
        view = _effect(monkeypatch, dict(state, authorizations=rows))["execution"]
        assert view["authorization_mode"] == "COMMERCIAL_DECISION" and view["live_channels"] == ["DIRECT"]
    for rows in ([], [other], [dict(original, approval_refs=[])], [dict(original, work_id=str(uuid4()))],
                 [dict(original, tenant_id=str(uuid4()))], [original, original]):
        view = _effect(monkeypatch, dict(state, authorizations=rows))["execution"]
        assert view["authorization_mode"] == "NONE" and view["live_channels"] == []


def test_readback_requires_original_batch_proposal_and_tasks(monkeypatch, readback_batch):
    state = readback_batch
    other = str(uuid4())
    binding, work, proposal = state["publication_binding"], state["work"], state["proposal"]
    auth, = state["authorizations"]
    group, action = sorted(state["tasks"], key=lambda t: t["kind"] == "ACTION")
    for change in (
        {"publication_binding": None},
        *({"publication_binding": dict(binding, **{field: value})} for field, value in (
            ("proposal_id", other), ("proposal_revision", 2), ("authorization_id", other), ("use_id", other),
            ("root_task_id", other), ("request_hash", "0" * 64), ("environment", None),
        )),
        {"work": dict(work, authority_context=None)},
        {"work": dict(work, authority_context={"execution_authorization_id": {"tenant_id": other, "id": auth["id"]}})},
        {"work": dict(work, case_id=other)},
        {"proposal": dict(proposal, tenant_id=other)},
        {"proposal": dict(proposal, work_id=other)},
        {"proposal": dict(proposal, content_diff={"description": "另一份內容"})},
        {"authorizations": [dict(auth, capabilities=["publication.read"])]},
        {"authorizations": [dict(auth, policy_versions=["other"])]},
        {"authorizations": [dict(auth, approval_refs=[{"tenant_id": other, "id": str(uuid4())}])]},
        {"authorizations": [dict(auth, manifest_hash="0" * 64)]},
        {"tasks": [dict(group, authorization_use_id=other), action]},
        {"tasks": [dict(group, request_snapshot=dict(group["request_snapshot"], purpose="OTHER")), action]},
        {"tasks": [group, action, action]},
        {"tasks": [group]},
        *({"tasks": [group, dict(action, **{field: value})]} for field, value in (
            ("tenant_id", other), ("work_id", other), ("parent_task_id", other), ("business_key", other),
            ("postcondition_version", "improvement-v1"), ("request_hash", "0" * 64), ("kind", "GROUP"),
            ("postcondition", dict(action["postcondition"], channel="OTA")),
            ("request_snapshot", dict(action["request_snapshot"], resource_revision=2)),
        )),
    ):
        execution = _effect(monkeypatch, state | change)["execution"]
        assert (execution["live_channels"], execution["unfinished_channels"]) == ([], []), change

    # 觀察期仍可查歷史版次；不能把最新提案改標為舊版來取得發布進度。
    proposal["revision"] = 2
    insight_repository.lock_observation_binding.return_value["revision"] = 2
    for revision in (1, 2):
        effect = _effect(monkeypatch, state, revision)
        assert effect["proposal_revision"] == revision and effect["execution"]["live_channels"] == []


def test_done_cannot_replace_an_item_receipt_or_readback(monkeypatch, readback_batch):
    state = readback_batch
    other = str(uuid4())
    binding, work = state["publication_binding"], state["work"]
    condition, = work["completion_conditions"]
    proof, = state["evidence"]
    group, action = sorted(state["tasks"], key=lambda t: t["kind"] == "ACTION")
    for change in (
        {"evidence": []},
        *({"evidence": [dict(proof, **{field: value})]} for field, value in (
            ("tenant_id", other), ("work_id", other), ("task_id", other), ("id", other),
            ("source_account", other), ("environment", "PRODUCTION"), ("source_revision", "2"),
            ("verified_at", None), ("external_ref", "ext-b"), ("payload_hash", None),
            ("verifier_version", ""), ("evidence_type", "CHANNEL_PUBLICATION_MANUAL_REPORT"),
        )),
        {"publication_binding": dict(binding, items={})},
        {"publication_binding": dict(binding, environment="PRODUCTION")},
        {"publication_binding": dict(binding, events=[{"event_type": "execution.dispatch_started",
            "payload": {"task_id": action["id"], "bound_account_id": other}}])},
        {"work": dict(work, completion_conditions=[dict(condition, evidence_ref=other)])},
        {"work": dict(work, completion_conditions=[dict(condition, satisfied=False)])},
        {"work": dict(work, completion_record={"evidence_refs": [{"tenant_id": TENANT, "id": other}]})},
        *({"tasks": [group, dict(action, **{field: value})]} for field, value in (
            ("manifest_item_id", other), ("authorization_use_id", other), ("status", "FAILED"),
            ("status", "UNKNOWN"), ("status", "WAITING"), ("status", "VERIFYING"),
        )),
    ):
        execution = _effect(monkeypatch, state | change)["execution"]
        assert (execution["live_channels"], execution["unfinished_channels"]) == ([], ["DIRECT"]), change


def test_official_publications_keep_their_own_progress_and_time(monkeypatch, readback_batch):
    pending = {"id": str(uuid4()), "channel": "DIRECT", "status": "PENDING",
               "desired_version": "2", "observed_version": "1", "failure_reason": None}
    live = dict(pending, id=str(uuid4()), channel="OTA", status="LIVE", observed_version="2")
    state = dict(readback_batch, publications=[pending, live])
    effect = _effect(monkeypatch, state)
    assert effect == _effect(monkeypatch, dict(state, publication_binding=None))
    execution = effect["execution"]
    assert (execution["live_channels"], execution["unfinished_channels"]) == (["OTA"], ["DIRECT"])
    assert execution["partial_execution"] is True and execution["effective_at"] == NOW
    assert [p["publication_id"] for p in execution["channels"]] == [pending["id"], live["id"]]


@pytest.mark.parametrize("second_channel", ["OTA", "DIRECT"])
def test_multi_item_managed_improvement_approval_and_partial_completion(monkeypatch, second_channel):
    state = _approved_batch(monkeypatch, second_channel)
    running, tasks = state["work"], state["tasks"]
    case_id = running["case_id"]
    by_item = {t["postcondition"]["item_id"]: t for t in tasks if t["kind"] == "ACTION"}
    item_a, item_b = [by_item[k]["request_snapshot"] for k in sorted(by_item)]
    direct_account, ota_account = item_a["account"], item_b["account"]
    # Aggregate: DONE+NEW preserves RUNNING rev 3; DONE+FAILED -> PARTIAL without borrowing proof; both DONE -> COMPLETED.
    ev_a_id, ev_b_id = str(uuid4()), str(uuid4())
    ev_a = _mk_readback_evidence(ev_a_id, by_item[item_a["item_id"]]["id"], direct_account, "ext-a", NOW)
    ev_b = _mk_readback_evidence(ev_b_id, by_item[item_b["item_id"]]["id"], ota_account, "ext-b", NOW)

    t_list = deepcopy(tasks)
    next(t for t in t_list if t["id"] == by_item[item_a["item_id"]]["id"])["status"] = "DONE"
    work_holder = {"work": deepcopy(running)}
    still_run = _run_aggregate_with_stub_repos(
        tenant_id=TENANT, case_id=case_id, work_state=work_holder, tasks_state=t_list, evidence_state=[ev_a], now=NOW,
    )
    assert still_run["status"] == "RUNNING" and still_run["revision"] == 3

    p_tasks = deepcopy(t_list)
    next(t for t in p_tasks if t["id"] == by_item[item_b["item_id"]]["id"])["status"] = "FAILED"
    partial = _run_aggregate_with_stub_repos(
        tenant_id=TENANT, case_id=case_id, work_state={"work": deepcopy(running)}, tasks_state=p_tasks, evidence_state=[ev_a], now=NOW,
    )
    assert partial["status"] == "PARTIAL"
    assert partial["completion_conditions"] == [
        {"condition_id": f"item:{item_a['item_id']}", "description": f"分項 {item_a['item_id']} 具有已驗證的執行證據", "satisfied": True, "evidence_ref": ev_a_id},
        {"condition_id": f"item:{item_b['item_id']}", "description": f"分項 {item_b['item_id']} 具有已驗證的執行證據", "satisfied": False},
    ]

    next(t for t in t_list if t["id"] == by_item[item_b["item_id"]]["id"])["status"] = "DONE"
    done = _run_aggregate_with_stub_repos(
        tenant_id=TENANT, case_id=case_id, work_state=work_holder, tasks_state=t_list, evidence_state=[ev_a, ev_b], now=NOW,
    )
    assert done["status"] == "COMPLETED"
    assert {c["evidence_ref"] for c in done["completion_conditions"]} == {ev_a_id, ev_b_id}

    def channels(work, executed, evidence):
        proofs = [dict(e, tenant_id=TENANT, work_id=work["id"]) for e in evidence]
        view = dict(state, work=work, tasks=executed, evidence=proofs)
        result = _effect(monkeypatch, view)["execution"]
        return result["live_channels"], result["unfinished_channels"], result["partial_execution"]

    if second_channel == "OTA":
        assert channels(partial, p_tasks, [ev_a]) == (["DIRECT"], ["OTA"], True)
        assert channels(done, t_list, [ev_a, ev_b]) == (["DIRECT", "OTA"], [], False)
        assert channels(done, t_list[::-1], [ev_b, ev_a]) == (["DIRECT", "OTA"], [], False)
        assert channels(done, t_list, [ev_a, dict(ev_b, source_revision="9")]) == (["DIRECT"], ["OTA"], True)
    else:
        assert channels(partial, p_tasks, [ev_a]) == ([], ["DIRECT"], True)
        assert channels(done, t_list, [ev_a, ev_b]) == (["DIRECT"], [], False)
        assert channels(done, t_list, [ev_a, dict(ev_b, task_id=ev_a["task_id"])]) == ([], ["DIRECT"], True)
        assert channels(done, t_list, [dict(ev_b, source_account=direct_account), ev_a]) == ([], ["DIRECT"], True)

    # 觀察已記錄時仍可能有分項待審，跨渠道和同渠道都須標記部分執行。
    waiting = deepcopy(p_tasks)
    next(t for t in waiting if t["id"] == ev_b["task_id"])["status"] = "WAITING"
    pending = _run_aggregate_with_stub_repos(
        tenant_id=TENANT, case_id=case_id, work_state={"work": deepcopy(running)},
        tasks_state=waiting, evidence_state=[ev_a], now=NOW,
    )
    assert pending["status"] == "WAITING_EXTERNAL"
    monkeypatch.setattr(InsightService, "get_observation_window", Mock(return_value={
        "state": "RECORDED", "results": _pair_results(3, 7),
    }))
    effect = _effect(monkeypatch, dict(
        state, work=pending, tasks=waiting, evidence=[dict(ev_a, tenant_id=TENANT, work_id=running["id"])],
    ))
    assert effect["execution"]["partial_execution"] is True
    assert effect["execution"]["live_channels"] == (["DIRECT"] if second_channel == "OTA" else [])
    assert effect["execution"]["unfinished_channels"] == [second_channel]
    assert effect["execution"]["effective_at"] is None
    assert effect["summary_state"] == "EXECUTING_NOT_EFFECTIVE"
    comparison, = effect["observation"]["comparisons"]
    assert comparison["comparable"] is True and comparison["delta"] == 40
    assert comparison["caveats"] == ["partial_execution"]


@pytest.mark.parametrize("reversed_rows", [False, True])
def test_review_reads_only_the_original_work_authorization(monkeypatch, reversed_rows):
    wid, pid, active, other = (str(uuid4()) for _ in range(4))
    proposal = {"id": pid, "work_id": wid, "case_id": str(uuid4()), "revision": 1,
                "tenant_id": TENANT, "status": "DISCUSSING"}
    work = {"work_type": "IMPROVEMENT", "authority_context": {
        "execution_authorization_id": {"tenant_id": TENANT, "id": active}}}
    group = {"kind": "GROUP", "postcondition_version": "service-revision-publication-v1"}
    monkeypatch.setattr(insight_repository, "get_proposal", Mock(return_value=proposal))
    monkeypatch.setattr(insight_repository, "classify_proposal_evidence_refs", Mock(return_value=([], [])))
    monkeypatch.setattr(work_repository, "get_work", Mock(return_value=work))
    monkeypatch.setattr(work_repository, "list_completion_evidence", Mock(return_value=[]))
    monkeypatch.setattr(execution_repository, "list_tasks_for_work", Mock(return_value=[group]))
    lookups = []

    def execute(query, args):
        if "FROM execution_authorization" not in query:
            return _FakeResult(rows=[])
        assert args[-2:] == (TENANT, wid)
        selected = args[0] if len(args) == 4 else None
        if selected:
            assert args[1] == pid
        lookups.append(selected)
        rows = [(TENANT, key, wid, "improvement:batch", ["publication.update"], [], [], [], [],
                 "0" * 64, None, NOW, {"authorization_id": key} if key == selected else None)
                for key in (active, other)]
        return _FakeResult(rows=rows[::-1] if reversed_rows else rows)

    def read():
        return insight_repository.read_proposal_execution_state(
            SimpleNamespace(execute=execute), tenant_id=TENANT, proposal_id=pid)

    state = read()
    assert state["publication_binding"] == {"authorization_id": active}
    assert {a["id"] for a in state["authorizations"]} == {active, other}
    assert all(a["issued_at"] == NOW and "publication_binding" not in a for a in state["authorizations"])
    proposal["revision"] = 2
    assert read()["publication_binding"] is None
    proposal["revision"] = 1
    group.pop("postcondition_version")
    assert read()["publication_binding"] is None
    assert lookups == [active, None, None]


def test_unmanaged_improvement_without_channel_safe_read():
    target_app, _, original, binding = _awaiting_review()
    service = target_app._workbench
    repo = service._repo
    wid = original["work"]["id"]
    work = repo._works[TENANT, wid]
    work["work_type"] = "IMPROVEMENT"
    work["status"] = "RUNNING"
    work.pop("waiting_decision", None)

    # Single-item root ACTION without channel & multi-item child ACTION without channel both read safely.
    single_task = {
        "tenant_id": TENANT, "id": str(uuid4()), "work_id": {"tenant_id": TENANT, "id": wid},
        "kind": "ACTION", "operation": "publication.update", "business_key": "imp:nochan-1",
        "request_hash": "a" * 64,
        "request_snapshot": {"manifest_items": [{"item_id": "nochan"}]},
        "status": "NEW", "revision": 1, "owner_revision": 0,
        "postcondition_version": "improvement-v1", "postcondition": {},
        "created_at": NOW, "updated_at": NOW,
    }
    child_task = {
        "tenant_id": TENANT, "id": str(uuid4()), "work_id": {"tenant_id": TENANT, "id": wid},
        "kind": "ACTION", "operation": "publication.update", "business_key": "imp:nochan-2",
        "request_hash": "b" * 64,
        "request_snapshot": {"item_id": "nochan-b"},
        "status": "WAITING", "revision": 1, "owner_revision": 0,
        "postcondition_version": "improvement-v1", "postcondition": {},
        "created_at": NOW, "updated_at": NOW,
    }
    repo._tasks[TENANT, single_task["id"]] = single_task
    repo._tasks[TENANT, child_task["id"]] = child_task

    status = service.get_work_status(TENANT, wid)
    assert status["channels"] == {}
    assert [t["channel"] for t in status["publication_tasks"]] == [None, None]
    assert {t["status"] for t in status["publication_tasks"]} == {"NEW", "WAITING"}

    # Malformed SERVICE_REVISION task missing channel still fails closed with KeyError.
    work["work_type"] = "SERVICE_REVISION"
    with pytest.raises(KeyError, match="channel"):
        service.get_work_status(TENANT, wid)


@pytest.mark.parametrize("statuses,expected_channel_state", [
    (("FAILED", "DONE"), "rejected"),
    (("DONE", "FAILED"), "rejected"),
    (("WAITING", "DONE"), "pending"),
    (("DONE", "WAITING"), "pending"),
    (("NEW", "DONE"), "not_started"),
    (("DONE", "NEW"), "not_started"),
    (("CANCELLED", "DONE"), "cancelled"),
    (("DONE", "CANCELLED"), "cancelled"),
    (("DONE", "DONE"), "live"),
])
def test_get_work_status_multi_account_same_channel_preserves_unfinished_and_rejected(
    statuses, expected_channel_state
):
    target_app, _, original, _binding = _awaiting_review()
    service = target_app._workbench
    repo = service._repo
    wid = original["work"]["id"]
    work = repo._works[TENANT, wid]
    work["work_type"] = "IMPROVEMENT"
    work["status"] = "RUNNING"
    work.pop("waiting_decision", None)
    ver_id = str(uuid4())
    acc_1, acc_2 = str(uuid4()), str(uuid4())

    for idx, (acc, st) in enumerate(zip((acc_1, acc_2), statuses), start=1):
        tid = str(uuid4())
        repo._tasks[TENANT, tid] = {
            "tenant_id": TENANT, "id": tid, "work_id": {"tenant_id": TENANT, "id": wid},
            "kind": "ACTION", "operation": "publication.update",
            "business_key": f"imp:multi-ota:{idx}",
            "request_hash": f"{idx}" * 64,
            "request_snapshot": {
                "item_id": f"publish:{ver_id}:OTA:{acc}:1",
                "channel": "OTA",
                "account": acc,
            },
            "status": st, "revision": 1, "owner_revision": 0,
            "postcondition_version": "service-revision-publication-v1",
            "postcondition": {"channel": "OTA"},
            "created_at": NOW, "updated_at": NOW,
        }

    detail = service.get_work_status(TENANT, wid)
    assert detail["channels"] == {"OTA": expected_channel_state}
    assert sorted(t["status"] for t in detail["publication_tasks"]) == sorted(statuses)
    assert all(t["channel"] == "OTA" for t in detail["publication_tasks"])


def test_organization_install_uninstall_approval_manager_retained_contract():
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    install_sql = (root / "services/organization/install.sql").read_text(encoding="utf-8")
    uninstall_sql = (root / "services/organization/uninstall.sql").read_text(encoding="utf-8")

    marker = "CREATE FUNCTION approval_manager_retained(approval_key uuid)"
    assert marker in install_sql
    fn_block = install_sql[install_sql.index(marker):]
    assert "RETURNS boolean" in fn_block
    assert "SECURITY DEFINER" in fn_block
    assert "SET search_path=pg_catalog,public,pg_temp" in fn_block
    assert "REVOKE ALL ON FUNCTION approval_manager_retained(uuid) FROM PUBLIC;" in fn_block
    assert "GRANT EXECUTE ON FUNCTION approval_manager_retained(uuid) TO app_role;" in fn_block

    for expected_clause in (
        "caller.tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid",
        "caller.actor_id = nullif(current_setting('app.actor_id', true), '')::uuid",
        "caller.login_role = session_user",
        "caller.store_role IN ('MANAGER', 'OPERATOR')",
        "caller.revoked_at IS NULL",
        "caller.expires_at IS NULL OR caller.expires_at > clock_timestamp()",
        "a.tenant_id = caller.tenant_id",
        "a.approved_by->>'actor_kind' = 'EMPLOYEE'",
        "d.status = 'APPROVED'",
        "FROM decision_request n",
        "FROM approval_revocation r",
        "approver.store_role = 'MANAGER'",
        "approver.granted_at <= a.approved_at",
        "approver.revoked_at IS NULL",
        "approver.expires_at IS NULL OR approver.expires_at > clock_timestamp()",
    ):
        assert expected_clause in fn_block, f"missing clause: {expected_clause}"

    assert "approval_manager_retained(uuid)" in uninstall_sql
    for line in install_sql.splitlines():
        if "POLICY" in line and "store_membership" in line:
            raise AssertionError(f"install.sql must not alter store_membership RLS policies: {line}")


def test_authorization_repository_readonly_forwarding_and_authority_contracts():
    from services.authorization import repository as auth_repo_module
    from services.authorization.repository import PostgresAuthorizationRepository
    from services.authorization.service import AuthorizationService

    # Preserve PR #606 removal of test-double fallback.
    assert not hasattr(auth_repo_module, "InMemoryAuthorizationRepository")

    tenant, work, case, decision, service_id, account, version = (str(uuid4()) for _ in range(7))
    auth_id, use_id, root_task_id, child_task_id = (str(uuid4()) for _ in range(4))
    approval_id = str(uuid4())
    root = "improvement:readonly-preview-dispatch"
    now = "2026-12-20T00:00:00+00:00"
    expiry = "2026-12-21T02:00:00+00:00"
    principal = {"actor_kind": "AI_AGENT", "actor_id": str(uuid4())}
    manager = {"actor_kind": "EMPLOYEE", "actor_id": str(uuid4())}
    target = {"tenant_id": tenant, "id": service_id}
    item = {
        "item_id": f"publish:{version}:OTA:{account}:1",
        "operation": "publication.update",
        "purpose": "CONTENT_UPDATE",
        "account": account,
        "channel": "OTA",
        "resource_ref": target,
        "resource_revision": 1,
        "expires_at": expiry,
    }
    original = ({"description": "A"}, {"labor": "1"}, {"desk": "shared"})
    payload = {
        "schema_version": "1.0",
        "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
        "tenant_id": tenant,
        "purpose": "CONTENT_UPDATE",
        "target_type": "SERVICE",
        "target_id": target,
        "target_revision": 1,
        "work_id": {"tenant_id": tenant, "id": work},
        "work_revision": 3,
        "owner_revision": 5,
        "root_business_key": root,
        "operation": "publication.update",
        "service_or_policy_version": "service-revision-publication-v1",
        "expires_at": expiry,
        "data_purpose": "channel_update",
        "manifest_items": [item],
        "customer_impact": "update",
        "required_consent_refs": [],
        "approval_option_id": "approve",
        "content_diff": original[0],
        "cost_impact": original[1],
        "shared_resource_impact": original[2],
    }
    digest = payload_hash(payload)
    item_digest = payload_hash(item)
    auth_row = {
        "tenant_id": tenant,
        "id": auth_id,
        "work_id": work,
        "root_business_key": root,
        "capabilities": ["publication.update"],
        "resource_refs": [target],
        "grant_refs": [],
        "consent_refs": [],
        "approval_refs": [{"tenant_id": tenant, "id": approval_id}],
        "policy_versions": ["service-revision-publication-v1"],
        "manifest_hash": payload_hash([item]),
        "expiry": expiry,
        "issued_at": now,
    }
    use_row = {
        "tenant_id": tenant,
        "id": use_id,
        "authorization_id": auth_id,
        "root_task_id": root_task_id,
        "root_business_key": root,
        "request_hash": digest,
        "used_at": now,
    }
    approval_row = {
        "tenant_id": tenant,
        "id": approval_id,
        "decision_id": decision,
        "reviewed_revision": 1,
        "approved_by": manager,
        "verified_actor_ref": "session:mgr",
        "approved_payload": payload,
        "policy_version": "service-revision-publication-v1",
        "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
        "payload_hash": digest,
        "scope_manifest": [item],
        "approved_at": now,
        "expires_at": expiry,
        "created_at": now,
    }
    decision_row = {
        "tenant_id": tenant,
        "id": decision,
        "work_id": work,
        "decision_type": "IMPROVEMENT_COMMERCIAL_DECISION",
        "revision": 1,
        "status": "APPROVED",
        "options": [{"option_id": "approve", "description": "ok"}],
        "selected_option_id": "approve",
        "display_payload": payload,
        "payload_hash": digest,
        "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
        "target_revision": 1,
        "expires_at": expiry,
        "requested_role": "EMPLOYEE",
        "created_at": now,
    }

    from db.repository import approval_repository

    approval_tuple = tuple(approval_row.get(col) for col in approval_repository._APPROVAL_COLUMNS)
    decision_tuple = tuple(decision_row.get(col) for col in approval_repository._DECISION_COLUMNS)
    executed_sqls: list[str] = []
    written_bindings: list[tuple[str, tuple]] = []

    def _query(sql, params=()):
        norm = " ".join(sql.split())
        executed_sqls.append(norm)
        if norm.startswith("INSERT INTO") or norm.startswith("UPDATE "):
            written_bindings.append((norm, params))
            return _FakeResult(None)
        if "SELECT clock_timestamp()" in norm:
            return _FakeResult((datetime.fromisoformat(now),))
        if "pg_advisory_xact_lock" in norm or "set_config" in norm:
            return _FakeResult(None)
        if "FROM execution_task t JOIN work w" in norm:
            return _FakeResult((payload, digest, case, principal, 3, decision, True))
        if "FROM idempotency_key_record i JOIN change_proposal p" in norm:
            return _FakeResult(original)
        if "SELECT id::text,CASE environment" in norm:
            return _FakeResult((tenant, "MOCK"))
        if "FROM service_version" in norm:
            return _FakeResult((service_id, 1, 1, principal, 5))
        if "FROM work w JOIN case_record c" in norm:
            return _FakeResult((case, principal, 3, 5))
        if "SELECT work_type, case_id::text" in norm:
            return _FakeResult(("IMPROVEMENT", case, principal, 3, "RUNNING"))
        if "FROM execution_authorization a" in norm:
            return _FakeResult((dict(auth_row),))
        if "FROM authorization_use u" in norm:
            return _FakeResult((dict(use_row),))
        if "FROM approval_revocation" in norm:
            return _FakeResult(None)
        if "FROM approval_record WHERE tenant_id = %s AND id = %s" in norm:
            return _FakeResult(approval_tuple)
        if "FROM decision_request WHERE tenant_id = %s AND id = %s" in norm:
            return _FakeResult(decision_tuple)
        if "FROM idempotency_key_record WHERE tenant_id=" in norm and "operation='authorization.standing_rule_control'" in norm:
            return _FakeResult(None)
        if "SELECT request_hash,response_snapshot FROM idempotency_key_record" in norm:
            op = params[2]
            if op == "authorization.issue":
                return _FakeResult((digest, {"id": auth_id}))
            if op == "authorization.verified":
                return _FakeResult((digest, {"id": approval_id}))
            if op == "authorization.item":
                return _FakeResult(None)
            return _FakeResult(None)
        if "FROM execution_task WHERE tenant_id=" in norm and "AND parent_task_id IS NULL" in norm:
            return _FakeResult(("publication.update", payload, "GROUP", use_id, None, 5))
        if "FROM execution_task WHERE tenant_id=" in norm and "AND kind='ACTION'" in norm:
            return _FakeResult(("publication.update", item, item_digest, None, None, 5))
        raise AssertionError(f"unexpected SQL: {norm} params={params}")

    conn = Mock()
    conn.transaction.return_value = nullcontext()
    conn.execute.side_effect = _query
    authority = WorkbenchAuthority(conn, tenant, permits_cb=lambda *a: True)
    auth_repo = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority)
    auth_svc = AuthorizationService(auth_repo)
    child_ref = {"tenant_id": tenant, "id": child_task_id}

    # 1) Preview via _current(readonly=True): zero row locks.
    executed_sqls.clear()
    cur_ro, _, _ = auth_repo._current({"tenant_id": tenant, "id": work}, root, readonly=True)
    assert cur_ro == payload
    assert all("FOR SHARE" not in s and "FOR UPDATE" not in s for s in executed_sqls)

    # 2) Dispatch via _current(readonly=False): locks work/case, proposal, and service/channel.
    executed_sqls.clear()
    cur_rw, _, _ = auth_repo._current({"tenant_id": tenant, "id": work}, root, readonly=False)
    assert cur_rw == payload
    assert any("FOR SHARE OF w,c" in s for s in executed_sqls)
    assert any("FOR SHARE OF p" in s for s in executed_sqls)
    assert any("FOR SHARE OF c,p" in s for s in executed_sqls)

    # 3) Official preview entry: zero locks, zero writes, no child binding.
    executed_sqls.clear()
    written_bindings.clear()
    assert auth_svc.is_execution_authorization_effective(
        tenant_id=tenant, authorization_id=auth_id, now=now, child_task_id=child_ref,
    ) is True
    assert all("FOR SHARE" not in s and "FOR UPDATE" not in s for s in executed_sqls)
    assert written_bindings == []

    # 4) Official dispatch entry: acquires row locks and persists child binding.
    executed_sqls.clear()
    written_bindings.clear()
    auth_svc.precheck_before_dispatch(
        tenant_id=tenant, authorization_id=auth_id, now=now, child_task_id=child_ref,
    )
    assert any("FOR SHARE OF w,c" in s for s in executed_sqls)
    assert any("FOR SHARE OF p" in s for s in executed_sqls)
    assert any("FOR SHARE OF c,p" in s for s in executed_sqls)
    assert any("FOR UPDATE" in s for s in executed_sqls)
    assert any(s.startswith("INSERT INTO idempotency_key_record") for s, _ in written_bindings)
    assert any(s.startswith("UPDATE execution_task SET authorization_use_id=") for s, _ in written_bindings)

    # 5) Other authorities without supports_readonly_current is True keep 3-arg call contract.
    def _assert_3arg(auth_obj):
        def _check_conn(sql, params=()):
            norm = " ".join(sql.split())
            if "FROM work w JOIN case_record c" in norm:
                return _FakeResult((case, principal, 3, 5))
            raise AssertionError(norm)

        c = Mock()
        c.execute.side_effect = _check_conn
        r = PostgresAuthorizationRepository(c, tenant_id=tenant, authority=auth_obj)
        for ro in (True, False):
            res, _, _ = r._current({"tenant_id": tenant, "id": work}, root, readonly=ro)
            assert res == payload
        assert auth_obj.calls == [(tenant, work, root), (tenant, work, root)]

    class _ThreeArgAuthority:
        def __init__(self):
            self.calls = []

        def permits(self, *args):
            return True

        def current(self, t, w, r):
            self.calls.append((t, w, r))
            return payload

    class _OptOutAuthority(_ThreeArgAuthority):
        supports_readonly_current = False

    _assert_3arg(_ThreeArgAuthority())
    _assert_3arg(_OptOutAuthority())

    mock_authority = Mock()
    mock_authority.permits.return_value = True
    mock_authority.current.return_value = payload
    c_mock = Mock()
    c_mock.execute.side_effect = lambda sql, params=(): _FakeResult((case, principal, 3, 5))
    r_mock = PostgresAuthorizationRepository(c_mock, tenant_id=tenant, authority=mock_authority)
    assert r_mock._current({"tenant_id": tenant, "id": work}, root, readonly=True)[0] == payload
    mock_authority.current.assert_called_once_with(tenant, work, root)

    # 6) Misconfigured supports_readonly_current = True must NOT swallow TypeError.
    class _BrokenOptInAuthority(_ThreeArgAuthority):
        supports_readonly_current = True

    c_broken = Mock()
    c_broken.execute.side_effect = lambda sql, params=(): _FakeResult((case, principal, 3, 5))
    r_broken = PostgresAuthorizationRepository(c_broken, tenant_id=tenant, authority=_BrokenOptInAuthority())
    with pytest.raises(TypeError):
        r_broken._current({"tenant_id": tenant, "id": work}, root, readonly=True)
