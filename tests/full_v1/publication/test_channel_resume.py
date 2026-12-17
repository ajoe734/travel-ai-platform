"""FV1-PUBLISH-DEV 分項回歸。僅替換 repository 回傳快照與外部供應商。

以新 PublicationService 重播合成排程事件。正式排程、跨程序 PG 復原、來源與
授權變動整合留給 FV1-PUBLISH。對照 tests/db/test_publication_workflow.py。
"""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import uuid4
from unittest.mock import Mock, create_autospec

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import Failed, SideEffect, SideEffectDisposition, SupportLevel
from db.repository import approval_repository, publication_repository
from services.authorization import canonical_json
from services.publication import service
from services.publication.service import DispatchIntent, PublicationError, PublicationService
from tests.full_v1.publication.channel_resume_cases import (
    CHANNELS, GATES, LOST, NOW, READ_ONLY,
    SCENARIOS, TARGETS, TENANT, TRANSIENT,
)


@pytest.fixture
def repo(monkeypatch):
    return make_repo(monkeypatch)


def make_repo(monkeypatch):
    boundary = create_autospec(publication_repository)
    monkeypatch.setattr(service, "publications", boundary)
    boundary.create_publication.return_value = {"revision": 1}
    boundary.get_channel_access.return_value = {"publication_enabled": True}
    boundary.has_newer_live_publication.return_value = False
    payload = {"service_id": "tour", "version": 2, "content": {"title": "海岸導覽"}}
    boundary.get_service_version.return_value = dict(payload, base_version=None, approval_id="a")
    approval = {
        "approved_payload": payload,
        "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
        "payload_hash": canonical_json.payload_hash(payload),
        "scope_manifest": [
            {"operation": "publication.update", "resource_ref": {"tenant_id": TENANT, "id": "tour"},
             "resource_revision": 2, "channel": t["channel"], "account": t["connector_account_id"]}
            for t in TARGETS
        ],
    }
    monkeypatch.setattr(approval_repository, "get_approval_record", Mock(return_value=approval))
    monkeypatch.setattr(approval_repository, "approval_is_effective", Mock(return_value=True))
    return boundary


def bound_channels(monkeypatch, boundary):
    from db.repository import full_v1, insight_repository
    from services.organization.context import ExecutionContext
    from services.organization.effective_scope import Principal, Scope
    from services.publication.draft_guard import capture_sources

    at = datetime.fromisoformat(NOW)
    conn = Mock()
    ctx = ExecutionContext(conn, Scope(Principal(TENANT, "org", "actor"), 1, frozenset({TENANT})), "MANAGER")
    keys = {channel: str(uuid4()) for channel in CHANNELS}

    conn.evidence = []
    def execute(sql, params=()):
        result = Mock()
        result.fetchone.return_value = (at,) if "clock_timestamp()" in sql else (True,)
        if "FROM completion_evidence" in sql:
            result.fetchall.return_value = conn.evidence
        if "FROM context_fact" in sql:
            channel = params[4]
            result.fetchall.return_value = [(keys[channel], 1, "1", "line", at, "guest_terms",
                "SYSTEM", f"account-{channel}", "origin", f"offer-{channel}", "tour", channel, "description",
                "導覽", "導覽", at - timedelta(days=1), at + timedelta(days=1), None)]
        return result

    conn.execute.side_effect = execute
    monkeypatch.setattr(full_v1, "current_source", lambda conn, key, purpose: dict(
        tenant_id=TENANT, id=key, revision=1, purpose=purpose, source_revision="1", fragment_ref="line"))
    work, pid = str(uuid4()), str(uuid4())
    proposal = dict(tenant_id=TENANT, id=pid, work_id=work, revision=2, status="AWAITING_APPROVAL",
                    content_diff={"title": "海岸導覽"}, required_material=[])
    monkeypatch.setattr(insight_repository, "get_proposal", Mock(return_value=proposal))
    monkeypatch.setattr(insight_repository, "usable_asset_uses", Mock(return_value=[]))
    monkeypatch.setattr(approval_repository, "get_decision_request", Mock(return_value={"work_id": work}))
    row = boundary.get_service_version.return_value
    row["tenant_id"] = TENANT
    row["content"].update(publication_sources=capture_sources(ctx, service_id="tour", work_id=work,
        channels={channel: ["description"] for channel in CHANNELS}),
        eng11_proposal=dict(proposal_id=pid, proposal_revision=2, asset_uses=[]))
    approval = approval_repository.get_approval_record.return_value
    approval.update(decision_id="decision", reviewed_revision=1,
                    payload_hash=canonical_json.payload_hash(approval["approved_payload"]))
    return ctx, proposal


@pytest.fixture
def authorized(repo, monkeypatch):
    return bound_channels(monkeypatch, repo)


def dispatch_checked(repo, svc, **kwargs):
    repo.get_publication_service_version.return_value = repo.claim_publication_dispatch.return_value
    session = Mock()
    session.command.return_value = nullcontext(svc.context)
    return svc.dispatch_publication(session=session, scope=svc.context.scope, **kwargs)


def connector_for(ota=None, **changes):
    ota = ota or OtaDelayedPublicationMock()
    if changes:
        descriptor = replace(ota.describe_capability("publication.update"), **changes)
        ota._capabilities["publication.update"] = descriptor
    return Mock(wraps=ota)


def record(repo, svc, row, result):
    repo.get_publication.return_value = row
    repo.observe_publication.reset_mock()
    repo.observe_publication.side_effect = lambda conn, **values: dict(
        row, **values, revision=row["revision"] + 1
    )
    saved = svc.record_connector_result(
        None, tenant_id=TENANT, publication_id=row["id"], expected_revision=row["revision"],
        result=result, now=NOW,
    )
    repo.observe_publication.assert_called_once()
    assert (saved["tenant_id"], saved["publication_id"]) == (TENANT, row["id"])
    return saved


def readback(repo, svc, row, ota):
    repo.get_publication.return_value = row
    claimed = dict(row, revision=row["revision"] + 1)
    repo.claim_publication_reconciliation.return_value = claimed
    intent = svc.claim_reconciliation(
        None, tenant_id=TENANT, publication_id=row["id"], expected_revision=row["revision"],
    )
    result = svc.reconcile_publication(
        tenant_id=TENANT, intent=intent, reconciliation_token=row["reconciliation_token"],
        connector=ota, now=NOW,
    )
    ota.reconcile.assert_called_once_with(TENANT, row["business_key"], row["reconciliation_token"], NOW)
    return record(repo, svc, claimed, result)


def io_counts(ota):
    return ota.submit_publication.call_count, ota.reconcile.call_count


@pytest.mark.parametrize("scenario", SCENARIOS, ids=list(SCENARIOS))
def test_five_channels_after_restart(repo, scenario, authorized):
    ctx, proposal = authorized
    cases = SCENARIOS[scenario]
    svc = PublicationService(ctx)
    adapters = {name: connector_for() for name in CHANNELS}
    if cases["ota-4"] == READ_ONLY:
        adapters["ota-4"] = connector_for(support=SupportLevel.UNSUPPORTED)
        adapters["ota-4"].ensure_capability("publication.read", SideEffect.READ)
    persist_blocked(repo)
    intents, blocked = svc.prepare_publications(
        ctx.conn, tenant_id=TENANT, service_version_id="tour-v2", service_version=2,
        targets=list(TARGETS), now=NOW,
        connectors={(t["channel"], t["connector_account_id"], t["environment"]): adapters[t["channel"]]
                    for t in TARGETS},
    )
    proposal.update(status="APPROVED", revision=3)
    by_name = {i.channel: i for i in intents}
    assert len(intents) + len(blocked) == 5
    assert set(by_name) == {name for name in CHANNELS if cases[name] != READ_ONLY}
    rows = {}
    for name, case in cases.items():
        ota = adapters[name]
        if case == READ_ONLY:
            assert blocked[0]["status"] == "BLOCKED"
            assert "UNSUPPORTED" in blocked[0]["failure_reason"]
            assert io_counts(ota) == case.initial_io
            continue
        intent = by_name[name]
        assert intent.business_key == f"publication:tour-v2:{name}:account-{name}:MOCK"
        row = dict(repo.get_service_version.return_value, id=intent.publication_id, channel=name,
                   connector_account_id=intent.connector_account_id, environment="MOCK",
                   business_key=intent.business_key, desired_version=2, status="NOT_STARTED", revision=1)
        repo.get_publication_service_version.return_value = row
        claimed = dict(row, status="DISPATCHING", revision=2)
        repo.claim_publication_dispatch.return_value = claimed
        dispatch = svc.claim_dispatch(ctx.conn, tenant_id=TENANT, intent=intent, connector=ota, now=NOW)
        if case == TRANSIENT:
            # 供應商收到第一次呼叫，但確認尚未套用，未建立外部 submission。
            ota.submit_publication.side_effect = [Failed(
                "BUSY", "稍後重試", True, SideEffectDisposition.NOT_APPLIED, ("ota:busy",), NOW,
            )]
        result = dispatch_checked(repo, svc,
            tenant_id=TENANT, intent=dispatch, connector=ota, now=NOW, simulate_response_lost=case == LOST,
        )
        ota.submit_publication.assert_called_once_with(
            TENANT, intent.business_key, name, "2", NOW, simulate_response_lost=case == LOST,
        )
        saved = record(repo, svc, claimed, result)
        if case.event in ("LIVE_VERIFIED", "REJECTED"):
            ota.advance_review(TENANT, intent.business_key, case.event)
            saved = readback(repo, svc, saved, ota)
        assert saved["status"] == case.before_restart
        assert io_counts(ota) == case.initial_io
        rows[name] = saved

    # 保留供應商與分項快照，清除呼叫計數。只重播指定事件，不實作排程器。
    assert sum(row["status"] == "LIVE" for row in rows.values()) == 3
    resumed = PublicationService(ctx)
    for name, case in cases.items():
        ota = adapters[name]
        ota.reset_mock(side_effect=True)
        if case == READ_ONLY:
            repo.get_publication_service_version.return_value = blocked[0]
            view = resumed.channel_handoff(ctx.conn, tenant_id=TENANT, publication_id=blocked[0]["id"])
            assert view == blocked[0]["handoff"]
            assert view["status"] == case.after_restart
        else:
            row = rows[name]
            repo.get_publication_service_version.return_value = row
            with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
                resumed.claim_dispatch(ctx.conn, tenant_id=TENANT, connector=ota, now=NOW,
                                       intent=replace(by_name[name], expected_revision=row["revision"]))
            if case == TRANSIENT:
                row = retry(repo, resumed, row, ota)
            elif case == LOST:
                row = readback(repo, resumed, row, ota)
            assert row["status"] == case.after_restart
        assert io_counts(ota) == case.resume_io


def retry(repo, svc, row, ota):
    ctx = svc.context
    reopened = dict(row, status="NOT_STARTED", revision=row["revision"] + 1)
    repo.retry_failed_publication.return_value = reopened
    repo.get_publication_service_version.return_value = reopened
    claimed = dict(reopened, status="DISPATCHING", revision=reopened["revision"] + 1)
    repo.claim_publication_dispatch.return_value = claimed
    intent = svc.retry_failed_publication(
        ctx.conn, tenant_id=TENANT, publication_id=row["id"], expected_revision=row["revision"],
        connector=ota, now=NOW,
    )
    repo.retry_failed_publication.assert_called_once_with(
        ctx.conn, tenant_id=TENANT, publication_id=row["id"], expected_revision=row["revision"],
    )
    assert intent.business_key == row["business_key"]
    result = dispatch_checked(repo, svc, tenant_id=TENANT, intent=intent, connector=ota, now=NOW)
    ota.submit_publication.assert_called_once_with(
        TENANT, row["business_key"], row["channel"], "2", NOW, simulate_response_lost=False,
    )
    return record(repo, svc, claimed, result)


@pytest.mark.parametrize("gate", GATES)
def test_restricted_retry_then_authorized_snapshot(repo, gate, authorized):
    ctx, proposal = authorized
    proposal.update(status="APPROVED", revision=3)
    changes = GATES[gate].copy()
    enabled = changes.pop("publication_enabled", True)
    repo.get_channel_access.return_value = {"publication_enabled": enabled}
    restricted = connector_for(**changes)
    row = dict(repo.get_service_version.return_value, id="p3", channel="ota-3",
               connector_account_id="account-ota-3", environment="MOCK", desired_version=2,
               business_key="publication:tour-v2:ota-3:account-ota-3:MOCK", status="FAILED", revision=3)
    reopened = dict(row, status="NOT_STARTED", revision=4)
    repo.retry_failed_publication.return_value = reopened
    repo.get_publication_service_version.return_value = reopened
    svc = PublicationService(ctx)
    assert svc.retry_failed_publication(
        ctx.conn, tenant_id=TENANT, publication_id=row["id"], expected_revision=3,
        connector=restricted, now=NOW,
    ) is None
    repo.claim_publication_dispatch.assert_not_called()
    repo.observe_publication.assert_called_once()
    assert repo.observe_publication.call_args.kwargs["status"] == "BLOCKED"
    assert io_counts(restricted) == (0, 0)

    # 另有有效授權且明確重新開啟後的快照。停止本身不觸發自動恢復。
    repo.get_channel_access.return_value = {"publication_enabled": True}
    repo.get_publication_service_version.return_value = dict(reopened, revision=6)
    repo.claim_publication_dispatch.return_value = dict(reopened, status="DISPATCHING", revision=7)
    active = connector_for()
    intent = DispatchIntent("p3", "ota-3", "account-ota-3", "MOCK", row["business_key"], 2, 6)
    claimed = svc.claim_dispatch(ctx.conn, tenant_id=TENANT, intent=intent, connector=active, now=NOW)
    dispatch_checked(repo, svc, tenant_id=TENANT, intent=claimed, connector=active, now=NOW)
    active.submit_publication.assert_called_once_with(
        TENANT, row["business_key"], "ota-3", "2", NOW, simulate_response_lost=False,
    )


def persist_blocked(repo):
    repo.create_publication.side_effect = lambda conn, **kw: dict(kw, id=kw["publication_id"], revision=1)
    target = TARGETS[-1]

    def observe(conn, **kw):
        row = dict(repo.get_service_version.return_value, **target, id=kw["publication_id"],
                   status=kw["status"], failure_reason=kw["failure_reason"], desired_version=2,
                   business_key="publication:tour-v2:ota-4:account-ota-4:MOCK", revision=2,
                   created_at=datetime.fromisoformat(NOW), external_reference=None)
        repo.get_publication_service_version.return_value = row
        return row
    repo.observe_publication.side_effect = observe


def test_manual_report_awaits_independent_channel_evidence(repo, authorized):
    ctx, _ = authorized
    reader = connector_for(support=SupportLevel.UNSUPPORTED)
    target = TARGETS[-1]
    persist_blocked(repo)
    intents, (blocked,) = PublicationService(ctx).prepare_publications(
        ctx.conn, tenant_id=TENANT, service_version_id="tour-v2", service_version=2,
        targets=[target], now=NOW, connectors={tuple(target.values()): reader})
    assert not intents and blocked["status"] == "BLOCKED"
    assert blocked["handoff"]["target_version"] == 2
    assert blocked["handoff"]["verification"]
    assert blocked["handoff"]["source"] == "offer-ota-4"
    assert blocked["handoff"]["state"] == "MANUAL_REQUIRED"
    ctx.conn.evidence.append((str(uuid4()), "CHANNEL_PUBLICATION_MANUAL_REPORT", "merchant:report",
                              datetime.fromisoformat(NOW), None, "manual-v1", None))
    view = PublicationService(ctx).channel_handoff(ctx.conn, tenant_id=TENANT, publication_id=blocked["id"])
    assert view["label"] == "人工回報完成，待核對"
    assert view["report"]["ref"] == "merchant:report" and view["report"]["reported_at"] == NOW.replace("Z", "+00:00")
    assert view["readback"] is None
    assert io_counts(reader) == (0, 0)
