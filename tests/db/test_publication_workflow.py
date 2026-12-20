"""PostgreSQL acceptance coverage for ENG-08's publication projection.

This suite deliberately uses the ENG-08 0007/0008 migrations and production repositories; it
does not recreate publication tables in test SQL.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.types import Succeeded, Unknown
from db.repository import approval_repository, db as repo_db, publication_repository
from services.authorization import canonical_json
from services.publication.service import PublicationError, PublicationService
from services.insights import InsightService
from db.repository import insight_repository
from tests.db.full_v1_source_context.test_context import install, stores
from tests.db.test_insight_workflow import publication_fields


def _draft(ctx, store, service_id, channels, title):
    fields = publication_fields(ctx, store, service_id, channels)
    svc = InsightService()
    proposal = svc.propose_change(ctx.conn, tenant_id=ctx.tenant, case_id=store["case"], work_id=store["work"],
        insight_id=None, evidence_refs=[{"ref": "merchant:brief"}], hypothesis_refs=[], content_diff={"title": title},
        cost_impact={"labor": "10"}, shared_resource_impact={"guide": "shared"}, required_material=[])
    return svc.approve_proposal_for_service_version(ctx.conn, tenant_id=ctx.tenant, proposal_id=proposal["id"],
        expected_revision=1, now=datetime.now(timezone.utc).isoformat(), base_content={}, ctx=ctx,
        service_id=service_id, channels=fields)


def _approve_prepared(ctx, content):
    snapshot = content["eng11_proposal"]
    assert insight_repository.update_proposal_status(ctx.conn, tenant_id=ctx.tenant,
        proposal_id=snapshot["proposal_id"], expected_revision=snapshot["proposal_revision"],
        status="APPROVED", allowed_statuses=("AWAITING_APPROVAL",))


def _approval(conn, tenant_id, work_id, service_id, version, content, targets=None, *, base_version=None,
              expires_at=None, scope_tenant_id=None):
    now = datetime.now(timezone.utc)
    decision_id, approval_id = str(uuid.uuid4()), str(uuid.uuid4())
    with repo_db.tenant_transaction(conn, tenant_id):
        approval_repository.create_decision_request(
            conn, tenant_id=tenant_id, decision_id=decision_id, revision=1, work_id=work_id,
            decision_type="SERVICE_VERSION_APPROVAL", options=[{"id": "approve"}],
            payload_hash="0" * 64, target_revision=version,
            expires_at=(now + timedelta(hours=1)).isoformat(), requested_role="MERCHANT_ADMIN",
        )
        payload = {"purpose": "publish service", "service_id": service_id, "version": version, "content": content}
        if base_version is not None:
            payload["base_version"] = base_version
        approval_repository.approve_decision(
            conn, tenant_id=tenant_id, decision_id=decision_id, reviewed_revision=1,
            selected_option_id="approve", approval_id=approval_id,
            approved_by={"actor_kind": "HUMAN_MERCHANT", "actor_id": "merchant"},
            verified_actor_ref="merchant", approved_payload=payload,
            payload_hash=canonical_json.payload_hash(payload),
            scope_manifest=[{"item_id": f"publish-{channel}-{account}", "operation": "publication.update",
                             "resource_ref": {"tenant_id": scope_tenant_id or tenant_id, "id": service_id},
                             "resource_revision": version, "channel": channel, "account": account}
                            for channel, account in (targets or [("ota", "ota-a")])],
            approved_at=now.isoformat(), expires_at=expires_at or (now + timedelta(hours=1)).isoformat(),
        )
    return approval_id, now.isoformat()


def test_approved_version_is_immutable_and_keeps_old_order_untouched(conn, admin_database_url, tenant_a, case_factory, work_factory, payment_chain_factory):
    case_id = case_factory(tenant_a)
    work_id = work_factory(tenant_a, case_id)
    service_id, version_id = str(uuid.uuid4()), str(uuid.uuid4())
    order = payment_chain_factory(tenant_a, case_id, captured_amount=1000)
    content = {"title": "new title", "price": "1000"}
    approval_id, now = _approval(conn, tenant_a, work_id, service_id, 2, content, base_version=1)
    with repo_db.tenant_transaction(conn, tenant_a):
        PublicationService().create_approved_version(conn, tenant_id=tenant_a, service_id=service_id, version=2,
            content=content, approval_id=approval_id, now=now,
            version_id=version_id, base_version=1, base_content={"title": "old title", "price": "900"})
        saved = publication_repository.get_service_version(conn, tenant_id=tenant_a, service_version_id=version_id)
    assert saved["base_version"] == 1
    assert saved["change_diff"]["changes"]
    with repo_db.tenant_transaction(conn, tenant_a):
        assert conn.execute("SELECT total_amount_minor_units FROM order_record WHERE tenant_id=%s AND id=%s", (tenant_a, order["order_id"])).fetchone()[0] == "1000"
    with psycopg.connect(admin_database_url, autocommit=True) as admin_conn:
        with pytest.raises(psycopg.Error):
            admin_conn.execute("UPDATE service_version SET content='{}'::jsonb WHERE tenant_id=%s AND id=%s", (tenant_a, version_id))


def test_multi_channel_partial_publication_retry_and_summary(conn, stores):
    """Production repository path: each channel keeps its own outcome/retry boundary."""
    session, store, _ = stores
    tenant_a, work_id = store["store"], store["work"]
    scope = session.switch(tenant_a)
    service_id, version_id = str(uuid.uuid4()), str(uuid.uuid4())
    with session.command(scope) as ctx:
        content = _draft(ctx, store, service_id, ["website", "ota-1", "ota-2"], "v2")
        # This is the full production boundary regression: approval binds base v1;
        # create -> prepare -> claim must all preserve that value during rechecks.
        approval_id, now = _approval(conn, tenant_a, work_id, service_id, 2, content,
            targets=[("website", "web"), ("ota-1", "ota-a"), ("ota-2", "ota-b")], base_version=1)
    ota = OtaDelayedPublicationMock()
    pms = PmsNightlyMock({})
    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        svc.create_approved_version(conn, tenant_id=tenant_a, service_id=service_id, version=2, content=content,
            approval_id=approval_id, now=now, version_id=version_id, base_version=1)
        for channel, account in (("website", "web"), ("ota-1", "ota-a"), ("ota-2", "ota-b"), ("pms", "pms")):
            publication_repository.set_channel_access(conn, tenant_id=tenant_a, channel=channel, connector_account_id=account, environment="MOCK", publication_enabled=True, reason=None)
        intents, blocked = svc.prepare_publications(conn, tenant_id=tenant_a, service_version_id=version_id, service_version=2,
            targets=[
                {"channel": "website", "connector_account_id": "web", "environment": "MOCK"},
                {"channel": "ota-1", "connector_account_id": "ota-a", "environment": "MOCK"},
                {"channel": "ota-2", "connector_account_id": "ota-b", "environment": "MOCK"},
                {"channel": "pms", "connector_account_id": "pms", "environment": "MOCK"},
            ], now=now, connectors={("pms", "pms", "MOCK"): pms})
        _approve_prepared(ctx, content)
    assert blocked[0]["status"] == "BLOCKED"
    assert pms.publication_call_count == 0
    by_channel = {intent.channel: intent for intent in intents}
    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        claimed = {channel: svc.claim_dispatch(conn, tenant_id=tenant_a, intent=intent, connector=ota, now=now)
                   for channel, intent in by_channel.items()}
    assert all(claimed.values())
    dispatched = {channel: PublicationService().dispatch_publication(session=session, scope=scope, tenant_id=tenant_a, intent=intent, connector=ota, now=now)
                  for channel, intent in claimed.items()}
    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        rows = {channel: svc.record_connector_result(conn, tenant_id=tenant_a, publication_id=intent.publication_id,
                 expected_revision=intent.expected_revision, result=dispatched[channel], now=now)
                for channel, intent in claimed.items()}
    assert rows["website"]["status"] == rows["ota-1"]["status"] == rows["ota-2"]["status"] == "PENDING"
    ota.advance_review(tenant_a, by_channel["website"].business_key, "LIVE_VERIFIED")
    ota.advance_review(tenant_a, by_channel["ota-2"].business_key, "REJECTED")
    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        reconciliations = {channel: svc.claim_reconciliation(conn, tenant_id=tenant_a, publication_id=by_channel[channel].publication_id,
            expected_revision=rows[channel]["revision"]) for channel in ("website", "ota-2")}
        tokens = {channel: publication_repository.get_publication(conn, tenant_id=tenant_a, publication_id=by_channel[channel].publication_id)["reconciliation_token"]
                  for channel in reconciliations}
    readbacks = {channel: svc.reconcile_publication(tenant_id=tenant_a, intent=reconciliations[channel], reconciliation_token=tokens[channel], connector=ota, now=now)
                 for channel in reconciliations}
    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        live = svc.record_connector_result(conn, tenant_id=tenant_a, publication_id=by_channel["website"].publication_id,
                                           expected_revision=reconciliations["website"].expected_revision, result=readbacks["website"], now=now)
        failed = svc.record_connector_result(conn, tenant_id=tenant_a, publication_id=by_channel["ota-2"].publication_id,
                                             expected_revision=reconciliations["ota-2"].expected_revision, result=readbacks["ota-2"], now=now)
        summary = publication_repository.publication_summary(conn, tenant_id=tenant_a, service_version_id=version_id)
    assert live["status"] == "LIVE"
    assert failed["status"] == "FAILED"
    assert summary == {"LIVE": 1, "PENDING": 1, "FAILED": 1, "BLOCKED": 1}
    with session.command(scope) as ctx:
        live_evidence = publication_repository.list_publication_evidence(
            conn, tenant_id=tenant_a, publication_id=by_channel["website"].publication_id,
        )
    assert len(live_evidence) == 1
    assert live_evidence[0]["evidence_refs"] == readbacks["website"].evidence_refs
    assert live_evidence[0]["external_reference"] == live["external_reference"]
    assert live_evidence[0]["publication_revision"] == live["revision"]
    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        pending = publication_repository.get_publication(conn, tenant_id=tenant_a, publication_id=by_channel["ota-1"].publication_id)
        unknown = svc.record_connector_result(conn, tenant_id=tenant_a, publication_id=pending["id"], expected_revision=pending["revision"],
            result=Unknown("retry-token", "LOOKUP_DELAY", "test", now), now=now)
        retry = svc.retry_failed_publication(conn, tenant_id=tenant_a, publication_id=failed["id"],
                                             expected_revision=failed["revision"], connector=ota, now=now)
        assert retry is not None
        for channel in ("website",):
            current = publication_repository.get_publication(conn, tenant_id=tenant_a, publication_id=by_channel[channel].publication_id)
            with pytest.raises(PublicationError, match="PUBLICATION_RETRY_NOT_ALLOWED"):
                svc.retry_failed_publication(conn, tenant_id=tenant_a, publication_id=current["id"], expected_revision=current["revision"], connector=ota, now=now)
        with pytest.raises(PublicationError, match="PUBLICATION_RETRY_NOT_ALLOWED"):
            svc.retry_failed_publication(conn, tenant_id=tenant_a, publication_id=unknown["id"], expected_revision=unknown["revision"], connector=ota, now=now)
        blocked_row = blocked[0]
        with pytest.raises(PublicationError, match="PUBLICATION_RETRY_NOT_ALLOWED"):
            svc.retry_failed_publication(conn, tenant_id=tenant_a, publication_id=blocked_row["id"], expected_revision=blocked_row["revision"], connector=pms, now=now)
    assert retry.channel == "ota-2"


def test_publication_rls_and_pending_constraints(conn, tenant_a, tenant_b, case_factory, work_factory):
    case_id = case_factory(tenant_a)
    work_id = work_factory(tenant_a, case_id)
    service_id, version_id = str(uuid.uuid4()), str(uuid.uuid4())
    content = {"title": "v1"}
    approval_id, now = _approval(conn, tenant_a, work_id, service_id, 1, content)
    with repo_db.tenant_transaction(conn, tenant_a):
        PublicationService().create_approved_version(conn, tenant_id=tenant_a, service_id=service_id, version=1,
            content=content, approval_id=approval_id, now=now, version_id=version_id)
        row = publication_repository.create_publication(conn, tenant_id=tenant_a, publication_id=str(uuid.uuid4()), service_version_id=version_id,
            channel="website", connector_account_id="web", environment="MOCK", business_key="publication:test", desired_version=1)
        with pytest.raises(psycopg.Error):
            publication_repository.observe_publication(conn, tenant_id=tenant_a, publication_id=row["id"], expected_revision=1,
                status="PENDING", submitted_version=1, external_reference="only-reference")
    with repo_db.tenant_transaction(conn, tenant_b):
        assert publication_repository.get_publication(conn, tenant_id=tenant_b, publication_id=row["id"]) is None


def test_late_v1_readback_cannot_overwrite_real_newer_live_publication(conn, tenant_a, case_factory, work_factory):
    """Exercise the has_newer_live_publication SQL join, not a patched substitute."""
    case_id, work_id, service_id = case_factory(tenant_a), None, str(uuid.uuid4())
    work_id, content = work_factory(tenant_a, case_id), {"title": "versioned"}
    svc = PublicationService()
    approval_v1, now = _approval(conn, tenant_a, work_id, service_id, 1, content, targets=[("ota", "ota-a")])
    approval_v2, _ = _approval(conn, tenant_a, work_id, service_id, 2, content, targets=[("ota", "ota-a")])
    v1, v2 = str(uuid.uuid4()), str(uuid.uuid4())
    p1, p2 = str(uuid.uuid4()), str(uuid.uuid4())
    with repo_db.tenant_transaction(conn, tenant_a):
        svc.create_approved_version(conn, tenant_id=tenant_a, service_id=service_id, version=1, content=content,
            approval_id=approval_v1, now=now, version_id=v1)
        svc.create_approved_version(conn, tenant_id=tenant_a, service_id=service_id, version=2, content=content,
            approval_id=approval_v2, now=now, version_id=v2)
        old = publication_repository.create_publication(conn, tenant_id=tenant_a, publication_id=p1, service_version_id=v1,
            channel="ota", connector_account_id="ota-a", environment="MOCK", business_key="publication:old", desired_version=1)
        new = publication_repository.create_publication(conn, tenant_id=tenant_a, publication_id=p2, service_version_id=v2,
            channel="ota", connector_account_id="ota-a", environment="MOCK", business_key="publication:new", desired_version=2)
        old = publication_repository.observe_publication(conn, tenant_id=tenant_a, publication_id=p1, expected_revision=old["revision"],
            status="PENDING", submitted_version=1, external_reference="old-ref", reconciliation_token="old-token")
        publication_repository.observe_publication(conn, tenant_id=tenant_a, publication_id=p2, expected_revision=new["revision"],
            status="LIVE", submitted_version=2, observed_version=2, external_reference="new-ref", observed_at=now,
            evidence_refs=("test:new-live-evidence",))
        assert publication_repository.has_newer_live_publication(conn, tenant_id=tenant_a, publication_id=p1)
        saved = svc.record_connector_result(conn, tenant_id=tenant_a, publication_id=p1, expected_revision=old["revision"],
            result=Succeeded("old-ref", {"observed_sales_state": "LIVE_VERIFIED"}, ("evidence",), now, source_revision="1"), now=now)
    assert saved["status"] == "PENDING"
    assert saved["revision"] == old["revision"]


def test_approval_content_tenant_expiry_and_revocation_are_rechecked(conn, tenant_a, tenant_b, case_factory, work_factory):
    case_id, service_id = case_factory(tenant_a), str(uuid.uuid4())
    work_id, content = work_factory(tenant_a, case_id), {"title": "approved", "price": "10000"}
    svc = PublicationService()
    approval_id, now = _approval(conn, tenant_a, work_id, service_id, 1, content)
    with repo_db.tenant_transaction(conn, tenant_a):
        with pytest.raises(PublicationError, match="APPROVAL_CONTENT_MISMATCH"):
            svc.create_approved_version(conn, tenant_id=tenant_a, service_id=service_id, version=1,
                content={"title": "tampered", "price": "1"}, approval_id=approval_id, now=now)
    wrong_id, _ = _approval(conn, tenant_a, work_id, service_id, 2, content, scope_tenant_id=tenant_b)
    with repo_db.tenant_transaction(conn, tenant_a):
        with pytest.raises(PublicationError, match="APPROVAL_SCOPE_MISMATCH"):
            svc.create_approved_version(conn, tenant_id=tenant_a, service_id=service_id, version=2,
                content=content, approval_id=wrong_id, now=now)
    expired_id, _ = _approval(conn, tenant_a, work_id, service_id, 3, content, expires_at="2020-01-01T00:00:00+00:00")
    with repo_db.tenant_transaction(conn, tenant_a):
        with pytest.raises(PublicationError, match="APPROVAL_NOT_EFFECTIVE"):
            svc.create_approved_version(conn, tenant_id=tenant_a, service_id=service_id, version=3,
                content=content, approval_id=expired_id, now=now)


def test_unapproved_target_and_revocation_block_before_connector_write(conn, stores):
    session, store, _ = stores
    tenant_a, work_id = store["store"], store["work"]
    scope = session.switch(tenant_a)
    service_id, version_id = str(uuid.uuid4()), str(uuid.uuid4())
    with session.command(scope) as ctx:
        content = _draft(ctx, store, service_id, ["ota"], "v1")
        approval_id, now = _approval(conn, tenant_a, work_id, service_id, 1, content, targets=[("ota", "ota-a")])
    ota = OtaDelayedPublicationMock()
    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        svc.create_approved_version(conn, tenant_id=tenant_a, service_id=service_id, version=1, content=content,
            approval_id=approval_id, now=now, version_id=version_id)
        publication_repository.set_channel_access(conn, tenant_id=tenant_a, channel="website", connector_account_id="web", environment="MOCK", publication_enabled=True, reason=None)
        _, blocked = svc.prepare_publications(conn, tenant_id=tenant_a, service_version_id=version_id, service_version=1,
            targets=[{"channel": "website", "connector_account_id": "web", "environment": "MOCK"}], now=now)
    assert blocked[0]["status"] == "BLOCKED"
    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        publication_repository.set_channel_access(conn, tenant_id=tenant_a, channel="ota", connector_account_id="ota-a", environment="MOCK", publication_enabled=True, reason=None)
        intents, blocked = svc.prepare_publications(conn, tenant_id=tenant_a, service_version_id=version_id, service_version=1,
            targets=[{"channel": "ota", "connector_account_id": "ota-a", "environment": "MOCK"}], now=now)
        assert not blocked
        _approve_prepared(ctx, content)
        approval_repository.revoke_approval(conn, tenant_id=tenant_a, revocation_id=str(uuid.uuid4()), approval_id=approval_id,
            revoked_by={"actor_kind": "HUMAN_MERCHANT", "actor_id": "merchant"}, reason="withdrawn", effective_at=now)
        assert svc.claim_dispatch(conn, tenant_id=tenant_a, intent=intents[0], connector=ota, now=now) is None
    assert ota._backend == {}
