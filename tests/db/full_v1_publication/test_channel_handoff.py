"""正式 migration、受控來源、批准與不可變證據，僅渠道 SDK 為模擬。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from connectors.types import SupportLevel
from db.repository import publication_repository as publications, work_repository
from services.authorization.canonical_json import payload_hash
from services.data_governance.access import withdraw
from services.publication.draft_guard import capture_sources
from services.publication.service import PublicationError, PublicationService
from tests.db.full_v1_source_context.test_context import fact, install, put, stores
from tests.db.test_insight_workflow import _approval
from tests.full_v1.publication.test_channel_resume import connector_for, io_counts


@pytest.mark.parametrize("change", ["none", "account", "environment", "version", "key", "withdraw"])
def test_durable_handoff(stores, change):
    session, store, other = stores
    tenant, account, work = store["store"], store["account"], store["work"]
    scope = session.switch(tenant)
    target = dict(channel="OTA", connector_account_id=account, environment="MOCK")
    reader = connector_for(support=SupportLevel.UNSUPPORTED)
    service_id = str(uuid4())
    with session.command(scope) as ctx:
        now = datetime.now(timezone.utc)
        source = put(ctx, store, [fact("導覽", service=service_id, channel="OTA", predicate="description",
            valid_from=now-timedelta(days=1), valid_to=now+timedelta(days=1))], kind="SYSTEM")
        content = dict(title="導覽", publication_sources=capture_sources(ctx, service_id=service_id,
            work_id=work, channels={"OTA": ["description"]}))
        approval, when = _approval(ctx.conn, tenant, work, service_id, 2, content, [("OTA", account)])
        svc = PublicationService(ctx)
        version = svc.create_approved_version(ctx.conn, tenant_id=tenant, service_id=service_id,
            version=2, content=content, approval_id=approval, now=when)
        publications.set_channel_access(ctx.conn, tenant_id=tenant, **target, publication_enabled=True, reason=None)
        intents, (blocked,) = svc.prepare_publications(ctx.conn, tenant_id=tenant, service_version_id=version,
            service_version=2, targets=[target], now=when, connectors={("OTA", account, "MOCK"): reader})
        assert not intents and blocked["handoff"]["source"] == source
        assert blocked["handoff"]["state"] == "MANUAL_REQUIRED"
        pid = blocked["id"]
        evidence = dict(tenant_id=tenant, work_id=work, source_account=account, environment="MOCK",
                        payload_ref=blocked["business_key"], source_revision="2")
        work_repository.create_completion_evidence(ctx.conn, **evidence, evidence_id=str(uuid4()),
            evidence_type="CHANNEL_PUBLICATION_MANUAL_REPORT", external_ref="merchant:done",
            observed_at=datetime.now(timezone.utc).isoformat(), verifier_version="manual-v1")

    with session.command(session.switch(other["store"])) as ctx:
        with pytest.raises(PublicationError, match="NOT_FOUND"):
            PublicationService(ctx).channel_handoff(ctx.conn, tenant_id=ctx.tenant, publication_id=pid)

    scope = session.switch(tenant)
    with session.command(scope) as ctx:
        view = PublicationService(ctx).channel_handoff(ctx.conn, tenant_id=tenant, publication_id=pid)
        assert view["state"] == "AWAITING_VERIFICATION" and view["readback"] is None
        assert view["report"]["ref"] == "merchant:done"
        evidence.update({"account": {"source_account": other["account"]}, "environment": {"environment": "SANDBOX"},
                         "version": {"source_revision": "1"}, "key": {"payload_ref": "other"}}.get(change, {}))
        at = datetime.now(timezone.utc).isoformat()
        work_repository.create_completion_evidence(ctx.conn, **evidence, evidence_id=str(uuid4()),
            evidence_type="CHANNEL_PUBLICATION_READBACK", external_ref=source, observed_at=at, verified_at=at,
            verifier_version="publication-live-v1", payload_hash=payload_hash(dict(publication_id=pid,
                channel="OTA", external_reference=source, observed_sales_state="LIVE_VERIFIED", source_revision="2")))
        if change == "withdraw":
            withdraw(ctx, source, "guest_terms", revision=1, reason="停止使用")

    for _ in range(2):
        with session.command(scope) as ctx:
            view = PublicationService(ctx).channel_handoff(ctx.conn, tenant_id=tenant, publication_id=pid)
            assert view["state"] == ("VERIFIED" if change == "none" else "AWAITING_VERIFICATION")
            assert bool(view["readback"]) == (change == "none")
            assert (view["source"] is None) == (change == "withdraw")
            persisted = publications.get_publication(ctx.conn, tenant_id=tenant, publication_id=pid)
            assert persisted["status"] == "BLOCKED" and persisted["revision"] == blocked["revision"]
    assert io_counts(reader) == (0, 0)
