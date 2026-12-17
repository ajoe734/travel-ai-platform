"""邊界僅替換資料列和 SDK，正式服務每次從目前交易重讀。"""
from datetime import datetime
from uuid import uuid4

import pytest

from connectors.types import AuthorizationState, MerchantConsentState, SupportLevel
from db.repository import approval_repository
from services.authorization.canonical_json import payload_hash
from services.publication.service import PublicationError, PublicationService
from tests.full_v1.publication.channel_resume_cases import NOW, TARGETS, TENANT
from tests.full_v1.publication.test_channel_resume import (
    authorized, connector_for, io_counts, persist_blocked, repo,
)

AT = datetime.fromisoformat(NOW)


@pytest.fixture
def blocked(repo, authorized, request):
    ctx, _ = authorized
    persist_blocked(repo)
    reader = connector_for(support=SupportLevel.UNSUPPORTED, **getattr(request, "param", {}))
    target = TARGETS[-1]
    intents, (result,) = PublicationService(ctx).prepare_publications(
        ctx.conn, tenant_id=TENANT, service_version_id="tour-v2", service_version=2,
        targets=[target], now=NOW, connectors={tuple(target.values()): reader})
    assert not intents and result["status"] == "BLOCKED"
    yield ctx, result
    assert io_counts(reader) == (0, 0)
    repo.observe_publication.assert_called_once()
    repo.claim_publication_dispatch.assert_not_called()


def restart(ctx, row):
    return PublicationService(ctx).channel_handoff(ctx.conn, tenant_id=TENANT, publication_id=row["id"])


@pytest.mark.parametrize("change", ["none", "version", "account_ref", "missing_ref", "channel",
                                     "not_live", "unverified", "manual", "wrong_publication"])
def test_independent_readback(blocked, change):
    ctx, row = blocked
    ctx.conn.evidence = [("report", "CHANNEL_PUBLICATION_MANUAL_REPORT", "merchant:done", AT, None, "v1", None)]
    ref = {"missing_ref": "", "account_ref": "another-offer"}.get(change, "offer-ota-4")
    data = dict(publication_id=str(uuid4()) if change == "wrong_publication" else row["id"],
                channel="ota-3" if change == "channel" else "ota-4", external_reference=ref,
                observed_sales_state="PENDING" if change == "not_live" else "LIVE_VERIFIED",
                source_revision="1" if change == "version" else "2")
    ctx.conn.evidence.append(("proof", "CHANNEL_PUBLICATION_READBACK", ref, AT,
        None if change == "unverified" else AT, "merchant" if change == "manual" else "publication-live-v1",
        payload_hash(data)))
    view = restart(ctx, row)
    assert view == restart(ctx, row)
    assert view["status"] == "BLOCKED" and view["report"]["id"] == "report"
    if change == "none":
        assert view["state"] == "VERIFIED" and view["readback"]["id"] == "proof"
    else:
        assert view["state"] == "AWAITING_VERIFICATION" and view["readback"] is None


@pytest.mark.parametrize("blocked", [{"authorization_state": AuthorizationState.REVOKED},
                                     {"merchant_consent": MerchantConsentState.WITHDRAWN}], indirect=True)
def test_revocation_is_not_read_only(blocked):
    ctx, row = blocked
    assert row["handoff"]["state"] == "RESTRICTED"
    assert restart(ctx, row)["source"] is None


@pytest.mark.parametrize("change", ["access", "approval", "newer", "source", "wrong_account"])
def test_recheck_before_showing_source(blocked, repo, change):
    ctx, row = blocked
    assert row["handoff"]["source"] == "offer-ota-4"
    if change == "access":
        repo.get_channel_access.return_value = {"publication_enabled": False}
    elif change == "approval":
        approval_repository.approval_is_effective.return_value = False
    elif change == "newer":
        repo.has_newer_live_publication.return_value = True
    else:
        execute = ctx.conn.execute.side_effect

        def changed(sql, params=()):
            result = execute(sql, params)
            if "FROM context_fact" in sql:
                fields = list(result.fetchall.return_value[0])
                fields[1 if change == "source" else 7] = 2 if change == "source" else "wrong"
                result.fetchall.return_value = [fields]
            return result

        ctx.conn.execute.side_effect = changed
    view = restart(ctx, row)
    assert view["source"] is None and view["reason"]
    assert view["state"] == ("SOURCE_REQUIRED" if change in ("source", "wrong_account") else "RESTRICTED")


@pytest.mark.parametrize("status", ["PENDING", "UNKNOWN", "LIVE"])
def test_existing_outcomes_are_not_redispatched(blocked, repo, status):
    ctx, row = blocked
    repo.get_publication_service_version.return_value = dict(row, status=status)
    assert restart(ctx, row)["state"] == status
    repo.claim_publication_reconciliation.assert_not_called()


def test_tenant_scope(blocked, repo):
    ctx, row = blocked
    with pytest.raises(PublicationError, match="SCOPE_MISMATCH"):
        PublicationService(ctx).channel_handoff(ctx.conn, tenant_id="other", publication_id=row["id"])
    repo.get_publication_service_version.return_value = dict(row, tenant_id="other")
    with pytest.raises(PublicationError, match="NOT_FOUND"):
        restart(ctx, row)


def test_newer_unconfirmed_readback_does_not_reuse_old_success(blocked):
    ctx, row = blocked
    ref = "offer-ota-4"
    digest = payload_hash(dict(publication_id=row["id"], channel="ota-4", external_reference=ref,
                               observed_sales_state="LIVE_VERIFIED", source_revision="2"))
    ctx.conn.evidence = [
        ("new", "CHANNEL_PUBLICATION_READBACK", ref, AT, None, "publication-live-v1", None),
        ("old", "CHANNEL_PUBLICATION_READBACK", ref, AT, AT, "publication-live-v1", digest),
    ]
    view = restart(ctx, row)
    assert view["state"] == "MANUAL_REQUIRED" and view["readback"] is None
