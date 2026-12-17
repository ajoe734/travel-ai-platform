"""使用既有組織與來源安裝 fixture、真實批准、提案、素材與渠道資料表。"""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import Failed, SideEffectDisposition
from db.repository import publication_repository as publications
from db.seeds import full_v1 as seed
from services.insights import InsightService
from services.publication import PublicationService
from services.publication.draft_guard import capture_sources
from services.source_context import service as sources
from services.source_context.model import Fact
from tests.db.full_v1_source_context.test_context import install, permit, stores
from tests.db.test_insight_workflow import _approval


def record(ctx, store, service_id, key, revision):
    now = datetime.now(timezone.utc)
    source = dict(seed.source(store), purpose="guest_terms", external_ref=key,
                  source_revision=str(revision), observed_at=(now-timedelta(minutes=5-revision)).isoformat())
    fact = Fact(service_id, "website", "description", "導覽", "導覽", now-timedelta(days=1), now+timedelta(days=1))
    sources.record(ctx, source, source_id=key, expected_revision=revision-1, fragment_ref="line:1",
                   confirmed=True, kind="WEB", facts=[fact])
    permit(ctx, key, revision)


@pytest.mark.parametrize("change", ["none", "source", "revoke", "retry_source", "retry_ok", "after_claim"])
def test_persisted_draft(stores, change):
    session, store, _ = stores
    tenant, work = store["store"], store["work"]
    scope = session.switch(tenant)
    service_id, key = str(uuid4()), str(uuid4())
    insights = InsightService()
    ota = Mock(wraps=OtaDelayedPublicationMock())
    target = dict(channel="website", connector_account_id="web", environment="MOCK")
    with session.command(scope) as ctx:
        conn = ctx.conn
        record(ctx, store, service_id, key, 1)
        base = {"publication_sources": capture_sources(ctx, service_id=service_id, work_id=work,
                                                       channels={"website": ["description"]})}
        usage = dict(channel="website", language="zh", purpose="MARKETING")
        proposal = insights.propose_change(conn, tenant_id=tenant, case_id=store["case"], work_id=work,
            insight_id=None, evidence_refs=[{"ref": key}], hypothesis_refs=[], content_diff={"title": "導覽"},
            cost_impact={"labor": "10"}, shared_resource_impact={"guide": "shared"},
            required_material=[dict(usage, requirement_id="hero")])
        asset = insights.ingest_asset(conn, tenant_id=tenant, proposal_id=proposal["id"],
            source_scope="MERCHANT_SUBMITTED", media_kind="IMAGE", source_ref="merchant:hero",
            content_hash="a"*64, metadata={})
        insights.record_scan(conn, tenant_id=tenant, asset_id=asset["id"], accepted=True)
        now = datetime.now(timezone.utc)
        grant = insights.approve_rights(conn, tenant_id=tenant, asset_id=asset["id"], rights_holder_ref="merchant",
            purposes=["MARKETING"], channels=["website"], languages=["zh"],
            effective_at=(now-timedelta(days=1)).isoformat(), expires_at=None, approval_ref="merchant:rights")
        insights.bind_asset_to_proposal(conn, tenant_id=tenant, proposal_id=proposal["id"], asset_id=asset["id"],
                                        rights_grant_id=grant["id"], **usage)
        content = insights.approve_proposal_for_service_version(conn, tenant_id=tenant, proposal_id=proposal["id"],
            expected_revision=1, now=now.isoformat(), base_content=base)
        approval, when = _approval(conn, tenant, work, service_id, 2, content, [("website", "web")])
        publications.set_channel_access(conn, tenant_id=tenant, **target, publication_enabled=True, reason=None)
        outcome = insights.create_and_prepare_publications(conn, tenant_id=tenant, proposal_id=proposal["id"],
            expected_revision=2, now=when, base_content=base, service_id=service_id, version=2,
            approval_id=approval, targets=[target], publication_service=PublicationService(ctx))
        assert not outcome["blocked_publications"]
        intent, = outcome["publication_intents"]

    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        if change.startswith("retry"):
            first = svc.claim_dispatch(ctx.conn, tenant_id=tenant, intent=intent, connector=ota, now=when)
            failed = svc.record_connector_result(ctx.conn, tenant_id=tenant, publication_id=intent.publication_id,
                expected_revision=first.expected_revision, result=Failed("BUSY", "稍後", True,
                SideEffectDisposition.NOT_APPLIED, ("mock:busy",), when), now=when)
        if change in ("source", "retry_source"):
            record(ctx, store, service_id, key, 2)
        if change == "revoke":
            insights.revoke_rights(ctx.conn, tenant_id=tenant, rights_grant_id=grant["id"])
        if change.startswith("retry"):
            claimed = svc.retry_failed_publication(ctx.conn, tenant_id=tenant, publication_id=intent.publication_id,
                expected_revision=failed["revision"], connector=ota, now=when)
        else:
            claimed = svc.claim_dispatch(ctx.conn, tenant_id=tenant, intent=intent, connector=ota, now=when)
        if change in ("source", "retry_source", "revoke"):
            assert claimed is None
            row = publications.get_publication(ctx.conn, tenant_id=tenant, publication_id=intent.publication_id)
            assert row["status"] == "BLOCKED"
            assert row["failure_reason"] == ("DRAFT_ASSET_CHANGED" if change == "revoke" else "DRAFT_SOURCE_CHANGED")
            ota.submit_publication.assert_not_called()
            return
    if change == "after_claim":
        with session.command(scope) as ctx:
            record(ctx, store, service_id, key, 2)
    assert claimed.business_key == intent.business_key
    result = PublicationService().dispatch_publication(tenant_id=tenant, intent=claimed, connector=ota,
                                                        now=when, session=session, scope=scope)
    if change == "after_claim":
        assert result.message == "DRAFT_SOURCE_CHANGED"
        ota.submit_publication.assert_not_called()
    else:
        assert result.status == "PENDING"
        ota.submit_publication.assert_called_once()
