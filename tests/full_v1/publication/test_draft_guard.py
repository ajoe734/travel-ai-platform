"""只替換 SQL 結果、repository 與外部渠道。保留正式引用解析、同意與素材判定。"""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from db.repository import approval_repository, full_v1, insight_repository as insights
from services.authorization.canonical_json import payload_hash
from services.organization.context import ExecutionContext
from services.organization.effective_scope import Principal, Scope
from services.publication.draft_guard import capture_sources
from services.publication.service import PublicationError, PublicationService
from tests.full_v1.publication.test_channel_resume import connector_for, record, repo
from tests.full_v1.publication.channel_resume_cases import NOW, TARGETS, TENANT

AT = datetime.fromisoformat(NOW)
SOURCE, PROPOSAL, WORK, ASSET, GRANT = (str(uuid4()) for _ in range(5))


@pytest.fixture
def draft(repo, monkeypatch):
    conn = Mock()
    ctx = ExecutionContext(conn, Scope(Principal(TENANT, "org", "actor"), 1, frozenset({TENANT})), "MANAGER")
    state = {"revision": 1, "sources": {"website": SOURCE}, "revisions": {}}

    def execute(sql, params=()):
        result = Mock()
        result.fetchone.return_value = (True,)
        if "clock_timestamp()" in sql:
            result.fetchone.return_value = (AT,)
        if "FROM context_fact" in sql:
            channel = params[4]
            key = state["sources"][channel]
            rev = state["revisions"].get(key, state["revision"])
            result.fetchall.return_value = [(key, rev, str(rev), "line", AT, "guest_terms",
                "WEB", "account", "origin", "ref", "tour", channel, "description",
                "導覽", "導覽", AT - timedelta(days=1), AT + timedelta(days=1), None)]
        return result

    conn.execute.side_effect = execute
    monkeypatch.setattr(full_v1, "current_source", lambda conn, key, purpose: dict(tenant_id=TENANT, id=key,
        revision=state["revisions"].get(key, state["revision"]), purpose="guest_terms", source_revision="web", fragment_ref="line"))
    use = dict(asset_id=ASSET, rights_grant_id=GRANT, purpose="MARKETING",
               channel="website", language="zh", content_hash="a"*64)
    grant = dict(asset_id=ASSET, status="APPROVED", approval_ref="approval", rights_holder_ref="merchant",
                 effective_at=AT-timedelta(days=1), expires_at=None, permitted_purposes=["MARKETING"],
                 permitted_channels=["website"], permitted_languages=["zh"])
    proposal = dict(tenant_id=TENANT, id=PROPOSAL, work_id=WORK, revision=2, status="AWAITING_APPROVAL",
                    content_diff={"title": "導覽"}, required_material=[use])
    monkeypatch.setattr(insights, "get_proposal", Mock(return_value=proposal))
    monkeypatch.setattr(insights, "get_asset", Mock(return_value=dict(source_ref="file", scan_status="CHECKED",
                        lifecycle_status="AVAILABLE", content_hash=use["content_hash"])))
    monkeypatch.setattr(insights, "get_rights_grant", Mock(return_value=grant))
    monkeypatch.setattr(insights, "asset_has_invalid_ancestor", Mock(return_value=False))
    monkeypatch.setattr(insights, "usable_asset_uses", Mock(return_value=[use.copy()]))
    binding = capture_sources(ctx, service_id="tour", work_id=WORK, channels={"website": ["description"]})
    content = dict(title="導覽", publication_sources=binding, eng11_proposal=dict(
        proposal_id=PROPOSAL, proposal_revision=2, asset_uses=[use]))
    row = repo.get_service_version.return_value
    row.update(content=content, tenant_id=TENANT)
    approval = approval_repository.get_approval_record.return_value
    approval.update(decision_id="decision", reviewed_revision=1)
    monkeypatch.setattr(approval_repository, "get_decision_request", Mock(return_value={"work_id": WORK}))
    approval["approved_payload"]["content"] = content
    approval["payload_hash"] = payload_hash(approval["approved_payload"])
    repo.observe_publication.side_effect = lambda conn, **kw: kw
    svc = PublicationService(ctx)
    return svc, conn, state, proposal, grant, binding


def prepare(svc, conn):
    return svc.prepare_publications(conn, tenant_id=TENANT, service_version_id="tour-v2",
                                    service_version=2, targets=[TARGETS[0]], now=NOW)


def ready(repo, draft):
    svc, conn, state, proposal, grant, binding = draft
    (intent,), blocked = prepare(svc, conn)
    assert not blocked
    proposal.update(status="APPROVED", revision=3)
    row = dict(repo.get_service_version.return_value, id=intent.publication_id, **TARGETS[0],
               desired_version=2, business_key=intent.business_key, status="NOT_STARTED", revision=1)
    repo.get_publication_service_version.return_value = row
    repo.claim_publication_dispatch.return_value = dict(row, status="DISPATCHING", revision=2)
    repo.retry_failed_publication.return_value = dict(row, revision=4)
    return intent


def test_source_changed_after_prepare(repo, draft):
    svc, conn, state, *_ = draft
    intent = ready(repo, draft)
    state["revision"] = 2
    ota = connector_for()
    claimed = svc.claim_dispatch(conn, tenant_id=TENANT, intent=intent, connector=ota, now=NOW)
    if claimed:
        svc.dispatch_publication(tenant_id=TENANT, intent=claimed, connector=ota, now=NOW)
    ota.submit_publication.assert_not_called()
    assert claimed is None
    assert repo.observe_publication.call_args.kwargs["failure_reason"] == "DRAFT_SOURCE_CHANGED"


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("change,reason", [
    ("revision", "DRAFT_SOURCE_CHANGED"), ("edit", "DRAFT_PROPOSAL_CHANGED"),
    ("decision", "DRAFT_DECISION_MISMATCH"), ("content", "DRAFT_PROPOSAL_CHANGED"),
    ("revoke", "DRAFT_ASSET_RIGHTS_INVALID"), ("expiry", "DRAFT_ASSET_RIGHTS_INVALID"),
    ("scope", "DRAFT_SCOPE_MISMATCH"), ("unchanged", None),
])
def test_claim_and_retry(repo, draft, change, reason, retry):
    from contextlib import nullcontext

    svc, conn, state, proposal, grant, binding = draft
    intent = ready(repo, draft)
    ota = connector_for()
    if change == "revision":
        state["revision"] += 1
    elif change == "decision":
        approval_repository.get_decision_request.return_value["work_id"] = str(uuid4())
    elif change == "content":
        proposal["content_diff"]["title"] = "人工修訂"
    elif change == "edit":
        proposal["revision"] += 1
    elif change == "revoke":
        grant["status"] = "REVOKED"
    elif change == "expiry":
        grant["expires_at"] = AT
    elif change == "scope":
        svc.context = ExecutionContext(conn, Scope(Principal("other", "org", "actor"), 1,
                                                   frozenset({"other"})), "MANAGER")
    if retry:
        repo.get_publication_service_version.return_value = repo.retry_failed_publication.return_value
        repo.claim_publication_dispatch.return_value["revision"] = 5
        claimed = svc.retry_failed_publication(conn, tenant_id=TENANT, publication_id=intent.publication_id,
                                               expected_revision=3, connector=ota, now=NOW)
    else:
        claimed = svc.claim_dispatch(conn, tenant_id=TENANT, intent=intent, connector=ota, now=NOW)
    if reason:
        assert claimed is None
        assert repo.observe_publication.call_args.kwargs["failure_reason"] == reason
        repo.claim_publication_dispatch.assert_not_called()
        ota.submit_publication.assert_not_called()
        return
    assert claimed.business_key == intent.business_key
    repo.get_publication_service_version.return_value = repo.claim_publication_dispatch.return_value
    session = Mock()
    session.command.return_value = nullcontext(svc.context)
    result = svc.dispatch_publication(tenant_id=TENANT, intent=claimed, connector=ota, now=NOW,
                                      session=session, scope=svc.context.scope)
    assert result.status == "PENDING"
    ota.submit_publication.assert_called_once_with(TENANT, intent.business_key, "website", "2", NOW,
                                                   simulate_response_lost=False)


@pytest.mark.parametrize("change", ["missing", "channel", "tenant", "service", "boolean"])
def test_invalid_approved_binding(repo, draft, change):
    svc, conn, *_, binding = draft
    if change == "missing":
        binding.clear()
    elif change == "channel":
        binding["channels"] = {"other": binding["channels"]["website"]}
    elif change == "boolean":
        binding["channels"]["website"]["description"][0][1] = True
    else:
        binding[change + "_id"] = "other"
    approval = approval_repository.get_approval_record.return_value
    approval["payload_hash"] = payload_hash(approval["approved_payload"])
    intents, blocked = prepare(svc, conn)
    assert not intents
    assert blocked[0]["failure_reason"].startswith("DRAFT_")


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("change, reason", [
    ("revision", "DRAFT_SOURCE_CHANGED"),
    ("edit", "DRAFT_PROPOSAL_CHANGED"),
    ("revoke", "DRAFT_ASSET_RIGHTS_INVALID"),
    ("expiry", "DRAFT_ASSET_RIGHTS_INVALID"),
])
def test_change_after_claim(repo, draft, retry, change, reason):
    from contextlib import nullcontext

    svc, conn, state, proposal, grant, _ = draft
    intent = ready(repo, draft)
    ota = connector_for()
    if retry:
        repo.get_publication_service_version.return_value = repo.retry_failed_publication.return_value
        repo.claim_publication_dispatch.return_value["revision"] = 5
        claimed = svc.retry_failed_publication(conn, tenant_id=TENANT, publication_id=intent.publication_id,
                                               expected_revision=3, connector=ota, now=NOW)
    else:
        claimed = svc.claim_dispatch(conn, tenant_id=TENANT, intent=intent, connector=ota, now=NOW)
    assert claimed.business_key == intent.business_key
    row = repo.claim_publication_dispatch.return_value
    repo.get_publication_service_version.return_value = row
    if change == "revision":
        state["revision"] += 1
    elif change == "edit":
        proposal.update(status="DISCUSSING", revision=4)
    elif change == "revoke":
        grant["status"] = "REVOKED"
    elif change == "expiry":
        grant["expires_at"] = AT
    session = Mock()
    session.command.return_value = nullcontext(svc.context)
    result = PublicationService().dispatch_publication(tenant_id=TENANT, intent=claimed, connector=ota,
                                                        now=NOW, session=session, scope=svc.context.scope)
    session.command.assert_called_once_with(svc.context.scope)
    assert result.message == reason
    assert not result.retryable
    ota.submit_publication.assert_not_called()
    saved = record(repo, svc, row, result)
    assert saved["status"] == "BLOCKED"
    assert saved["failure_reason"] == reason


@pytest.mark.parametrize("field", ["publication_sources", "eng11_proposal"])
def test_proposal_cannot_supply_reserved_fields(repo, draft, field):
    svc, conn, _, proposal, *_ = draft
    # 即使合併後與已批准的欄位完全相符，也不能由提案提供可信引用。
    proposal["content_diff"][field] = repo.get_service_version.return_value["content"][field]
    intents, blocked = prepare(svc, conn)
    assert not intents
    assert blocked[0]["failure_reason"] == "DRAFT_RESERVED_FIELD"


def test_resume_only_blocks_channel_with_changed_source(repo, draft):
    from contextlib import nullcontext

    svc, conn, state, proposal, grant, binding = draft
    channels = [target["channel"] for target in TARGETS]
    state["sources"].update({name: str(uuid4()) for name in channels[1:]})
    binding.update(capture_sources(svc.context, service_id="tour", work_id=WORK,
                                   channels={name: ["description"] for name in channels}))
    grant["permitted_channels"] = channels
    uses = [dict(proposal["required_material"][0], channel=name) for name in channels]
    proposal["required_material"] = uses
    insights.usable_asset_uses.return_value = uses
    approval = approval_repository.get_approval_record.return_value
    approval["approved_payload"]["content"]["eng11_proposal"]["asset_uses"] = uses
    approval["payload_hash"] = payload_hash(approval["approved_payload"])
    intents, blocked = svc.prepare_publications(conn, tenant_id=TENANT, service_version_id="tour-v2",
                                                service_version=2, targets=list(TARGETS), now=NOW)
    assert not blocked
    assert [intent.channel for intent in intents] == channels
    proposal.update(status="APPROVED", revision=3)
    state["revisions"][state["sources"]["ota-4"]] = 2
    resumed = PublicationService(svc.context)
    session = Mock()
    session.command.side_effect = lambda scope: nullcontext(svc.context)
    for target, intent in zip(TARGETS, intents, strict=True):
        ota = connector_for()
        row = dict(repo.get_service_version.return_value, id=intent.publication_id, **target,
                   desired_version=2, business_key=intent.business_key, status="NOT_STARTED", revision=4)
        repo.retry_failed_publication.return_value = row
        repo.get_publication_service_version.return_value = row
        claimed_row = dict(row, status="DISPATCHING", revision=5)
        repo.claim_publication_dispatch.return_value = claimed_row
        claimed = resumed.retry_failed_publication(conn, tenant_id=TENANT, publication_id=intent.publication_id,
                                                    expected_revision=3, connector=ota, now=NOW)
        if intent.channel == "ota-4":
            assert claimed is None
            rejection = repo.observe_publication.call_args.kwargs
            assert rejection["publication_id"] == intent.publication_id
            assert rejection["status"] == "BLOCKED"
            assert rejection["failure_reason"] == "DRAFT_SOURCE_CHANGED"
            ota.submit_publication.assert_not_called()
            continue
        repo.get_publication_service_version.return_value = claimed_row
        result = resumed.dispatch_publication(tenant_id=TENANT, intent=claimed, connector=ota, now=NOW,
                                              session=session, scope=svc.context.scope)
        assert result.status == "PENDING"
        ota.submit_publication.assert_called_once_with(TENANT, intent.business_key, intent.channel, "2", NOW,
                                                       simulate_response_lost=False)


@pytest.mark.parametrize("field", ["publication_sources", "eng11_proposal"])
@pytest.mark.parametrize("origin", ["base", "diff"])
@pytest.mark.parametrize("creating", [False, True])
def test_reserved_before_merge(draft, monkeypatch, field, origin, creating):
    from services.insights import InsightError, InsightService

    svc, conn, _, proposal, _, _ = draft
    proposal.update(cost_impact={}, shared_resource_impact={})
    base = {}
    (base if origin == "base" else proposal["content_diff"])[field] = {}
    update = Mock(return_value={"revision": 3})
    monkeypatch.setattr(insights, "update_proposal_status", update)
    kwargs = dict(tenant_id=TENANT, proposal_id=PROPOSAL, expected_revision=2, now=NOW, base_content=base)
    publication = Mock(wraps=svc)
    with pytest.raises(InsightError, match="DRAFT_RESERVED_FIELD"):
        if creating:
            InsightService().create_and_prepare_publications(conn, **kwargs, service_id="tour", version=2,
                approval_id="a", targets=list(TARGETS), publication_service=publication)
        else:
            proposal["status"] = "DISCUSSING"
            InsightService().approve_proposal_for_service_version(conn, **kwargs)
    update.assert_not_called()
    publication.create_approved_version.assert_not_called()
    publication.prepare_publications.assert_not_called()


def test_unbound_preview_does_not_advance_proposal(draft, monkeypatch):
    from services.insights import InsightService

    _, conn, _, proposal, *_ = draft
    proposal.update(status="DISCUSSING", cost_impact={}, shared_resource_impact={})
    update = Mock(return_value={"revision": 3})
    monkeypatch.setattr(insights, "update_proposal_status", update)
    preview = InsightService().approve_proposal_for_service_version(
        conn, tenant_id=TENANT, proposal_id=PROPOSAL, expected_revision=2, now=NOW, base_content={})
    assert "publication_sources" not in preview
    update.assert_not_called()


@pytest.mark.parametrize("change, rejected", [
    ("unchanged", None), ("revoke", "website"), ("add", "ota-1"), ("required", "ota-1"),
])
def test_partial_channel_assets(repo, draft, change, rejected):
    from contextlib import nullcontext

    svc, conn, state, proposal, grant, binding = draft
    state["sources"]["ota-1"] = str(uuid4())
    binding.update(capture_sources(svc.context, service_id="tour", work_id=WORK,
                                   channels={name: ["description"] for name in state["sources"]}))
    approval = approval_repository.get_approval_record.return_value
    approval["payload_hash"] = payload_hash(approval["approved_payload"])
    intents, blocked = svc.prepare_publications(conn, tenant_id=TENANT, service_version_id="tour-v2",
                                                service_version=2, targets=list(TARGETS[:2]), now=NOW)
    assert not blocked
    assert [intent.channel for intent in intents] == ["website", "ota-1"]
    proposal.update(status="APPROVED", revision=3)
    session = Mock()
    session.command.side_effect = lambda scope: nullcontext(svc.context)
    for target, intent in zip(TARGETS[:2], intents, strict=True):
        ota = connector_for()
        row = dict(repo.get_service_version.return_value, id=intent.publication_id, **target,
                   desired_version=2, business_key=intent.business_key, status="NOT_STARTED", revision=1)
        repo.get_publication_service_version.return_value = row
        claimed_row = dict(row, status="DISPATCHING", revision=2)
        repo.claim_publication_dispatch.return_value = claimed_row
        claimed = svc.claim_dispatch(conn, tenant_id=TENANT, intent=intent, connector=ota, now=NOW)
        assert claimed.business_key == intent.business_key
        repo.get_publication_service_version.return_value = claimed_row
        if intent.channel == rejected:
            if change == "revoke":
                grant["status"] = "REVOKED"
                insights.usable_asset_uses.return_value = []
            elif change == "add":
                grant["permitted_channels"].append("ota-1")
                insights.usable_asset_uses.return_value.append(dict(proposal["required_material"][0], channel="ota-1"))
            else:
                proposal["required_material"].append(dict(proposal["required_material"][0], channel="ota-1"))
        result = svc.dispatch_publication(tenant_id=TENANT, intent=claimed, connector=ota, now=NOW,
                                          session=session, scope=svc.context.scope)
        if intent.channel == rejected:
            saved = record(repo, svc, claimed_row, result)
            assert saved["status"] == "BLOCKED"
            assert saved["failure_reason"] == ("DRAFT_ASSET_REQUIRED" if change == "required" else "DRAFT_ASSET_CHANGED")
            ota.submit_publication.assert_not_called()
        else:
            assert result.status == "PENDING"
            ota.submit_publication.assert_called_once_with(TENANT, intent.business_key, intent.channel, "2", NOW,
                                                           simulate_response_lost=False)


@pytest.mark.parametrize("content", [None, [], "invalid", 1])
def test_invalid_approved_content(draft, content):
    svc, conn, _, proposal, *_ = draft
    approval = approval_repository.get_approval_record.return_value
    approval["approved_payload"]["content"] = content
    approval["payload_hash"] = payload_hash(approval["approved_payload"])
    with pytest.raises(PublicationError, match="^DRAFT_SCOPE_MISMATCH$"):
        svc.approved_sources(conn, tenant_id=TENANT, approval_id="a", service_id="tour", proposal=proposal)
