"""FV1-PUBLISH-DEV-4 發布領取後程序中斷的原操作查核與並發保護單元回歸。

保留真實 PublicationService、ENG-04 OperationResult 與 OtaDelayedPublicationMock，
僅以記憶體狀態模擬持久化邊界並以合成 BusinessKeyPublicationConnector 驗證
交易外讀取與寫入次數不增加。
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, create_autospec
from uuid import uuid4

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import (
    AuthorizationState,
    CapabilityDescriptor,
    ConnectorMode,
    Failed,
    LookupSupport,
    MerchantConsentState,
    OperationalAvailability,
    OperationResult,
    Pending,
    SideEffect,
    SideEffectDisposition,
    Succeeded,
    SupportLevel,
    Unknown,
)
from db.repository import publication_repository
from services.publication import service
from services.publication.service import DispatchIntent, PublicationError, PublicationService
from tests.full_v1.publication.channel_resume_cases import CHANNELS, TARGETS, TENANT
from tests.full_v1.publication.test_channel_resume import bound_channels, make_repo

T0 = "2026-12-16T14:00:00+00:00"
T_CLAIM = "2026-12-16T14:00:05+00:00"
T_TOO_EARLY = "2026-12-16T14:00:04+00:00"
T_STALE = "2026-12-16T14:05:00+00:00"
T_NOW = "2026-12-16T14:05:10+00:00"
T_FUTURE = "2026-12-16T14:06:00+00:00"


class BusinessKeyPublicationConnector(OtaDelayedPublicationMock):
    """具備穩定 (tenant_id, business_key) 唯讀查回能力的合成 OTA 連接器。"""

    def __init__(self) -> None:
        super().__init__()
        self.write_calls = 0
        self.read_calls = 0
        self.reconcile_calls = 0

    def submit_publication(
        self,
        tenant_id: str,
        business_key: str,
        channel: str,
        service_version: str,
        now: str,
        simulate_response_lost: bool = False,
    ) -> OperationResult:
        self.write_calls += 1
        return super().submit_publication(
            tenant_id,
            business_key,
            channel,
            service_version,
            now,
            simulate_response_lost=simulate_response_lost,
        )

    def reconcile(
        self,
        tenant_id: str,
        business_key: str,
        reconciliation_token: str,
        now: str,
    ) -> OperationResult:
        self.reconcile_calls += 1
        self.read_calls += 1
        return super().reconcile(tenant_id, business_key, reconciliation_token, now)

    def lookup_publication(self, tenant_id: str, business_key: str, now: str) -> OperationResult:
        """只依持久化 (tenant_id, business_key) 唯讀查詢外部狀態，絕不執行寫入。"""
        self._check_scope(tenant_id, business_key)
        self.ensure_capability("publication.read", SideEffect.READ)
        self.read_calls += 1
        record = self._backend.get((tenant_id, business_key))
        if record is None:
            return Unknown(
                reconciliation_token=business_key,
                reason_code="NOT_FOUND_RETRY",
                dispatch_evidence_ref=f"ota-mock:lookup-miss:{tenant_id}:{business_key}",
                observed_at=now,
            )
        token = self._token(tenant_id, business_key)
        if record.status == "SUBMITTED":
            return Pending(
                external_reference=record.external_reference,
                reconciliation_token=token,
                pending_reason="WAITING_CHANNEL_REVIEW",
                evidence_refs=(f"ota-mock:submission:{record.external_reference}",),
                observed_at=now,
            )
        if record.status == "LIVE_VERIFIED":
            return Succeeded(
                external_reference=record.external_reference,
                data={"channel": record.channel, "observed_sales_state": "LIVE_VERIFIED"},
                evidence_refs=(f"ota-mock:review-evidence:{record.external_reference}",),
                observed_at=now,
                source_revision=record.service_version,
            )
        return Failed(
            code="CHANNEL_REJECTED",
            message=f"channel '{record.channel}' rejected submission for '{business_key}'",
            retryable=False,
            side_effect_disposition=SideEffectDisposition.NOT_APPLIED,
            evidence_refs=(f"ota-mock:review-evidence:{record.external_reference}",),
            observed_at=now,
        )


def _install_stateful_repo(monkeypatch, *, clock: dict[str, str]):
    base = make_repo(monkeypatch)
    rows: dict[tuple[str, str], dict] = {}
    evidences: dict[tuple[str, str], list[dict]] = {}

    def _now_dt() -> datetime:
        return datetime.fromisoformat(clock["now"])

    def _create_publication(conn, *, tenant_id, publication_id, service_version_id, channel,
                            connector_account_id, environment, business_key, desired_version):
        now_dt = _now_dt()
        row = {
            "tenant_id": tenant_id,
            "id": publication_id,
            "service_version_id": service_version_id,
            "channel": channel,
            "connector_account_id": connector_account_id,
            "environment": environment,
            "business_key": business_key,
            "desired_version": desired_version,
            "submitted_version": None,
            "observed_version": None,
            "status": "NOT_STARTED",
            "external_reference": None,
            "reconciliation_token": None,
            "observed_at": None,
            "failure_reason": None,
            "revision": 1,
            "created_at": now_dt,
            "updated_at": now_dt,
        }
        rows[(tenant_id, publication_id)] = row
        return dict(row)

    def _get_publication(conn, *, tenant_id, publication_id):
        row = rows.get((tenant_id, publication_id))
        return dict(row) if row is not None else None

    def _get_publication_service_version(conn, *, tenant_id, publication_id):
        row = rows.get((tenant_id, publication_id))
        if row is None:
            return None
        sv = base.get_service_version.return_value
        return dict(
            row,
            service_id=sv["service_id"],
            base_version=sv["base_version"],
            approval_id=sv["approval_id"],
            content=sv["content"],
            content_hash="0" * 64,
        )

    def _claim_dispatch(conn, *, tenant_id, publication_id, expected_revision):
        row = rows.get((tenant_id, publication_id))
        if row is None or row["revision"] != expected_revision or row["status"] != "NOT_STARTED":
            return None
        row["status"] = "DISPATCHING"
        row["revision"] += 1
        row["updated_at"] = _now_dt()
        return dict(row)

    def _claim_reconciliation(conn, *, tenant_id, publication_id, expected_revision, dispatch_stale_before=None):
        row = rows.get((tenant_id, publication_id))
        if row is None or row["revision"] != expected_revision:
            return None
        if dispatch_stale_before is not None:
            cutoff = datetime.fromisoformat(dispatch_stale_before)
            if cutoff >= _now_dt() or row["updated_at"] is None or row["updated_at"] > cutoff:
                return None
            if row["status"] == "DISPATCHING":
                row["status"] = "UNKNOWN"
                if row["submitted_version"] is None:
                    row["submitted_version"] = row["desired_version"]
                if row["reconciliation_token"] is None:
                    row["reconciliation_token"] = ""
                row["failure_reason"] = "DISPATCH_RECOVERY_REQUIRED"
            elif row["status"] in ("PENDING", "UNKNOWN"):
                row["failure_reason"] = (
                    "DISPATCH_RECOVERY_REQUIRED"
                    if row["failure_reason"] == "DISPATCH_RECOVERY_REQUIRED"
                    else "RECONCILIATION_IN_FLIGHT"
                )
            else:
                return None
        else:
            if row["status"] not in ("PENDING", "UNKNOWN"):
                return None
            if row["failure_reason"] in ("DISPATCH_RECOVERY_REQUIRED", "RECONCILIATION_IN_FLIGHT"):
                return None
            row["failure_reason"] = "RECONCILIATION_IN_FLIGHT"
        row["revision"] += 1
        row["updated_at"] = _now_dt()
        return dict(row)

    def _observe(conn, *, tenant_id, publication_id, expected_revision, status,
                 submitted_version=None, observed_version=None, external_reference=None,
                 reconciliation_token=None, observed_at=None, failure_reason=None,
                 evidence_refs=None):
        normalized_refs = publication_repository._normalize_evidence_refs(
            evidence_refs, required=(status == "LIVE"),
        )
        row = rows.get((tenant_id, publication_id))
        if (row is None or row["revision"] != expected_revision
                or row["status"] in ("LIVE", "BLOCKED", "FAILED")):
            return None
        row["status"] = status
        if submitted_version is not None:
            row["submitted_version"] = submitted_version
        if observed_version is not None:
            row["observed_version"] = observed_version
        if external_reference is not None:
            row["external_reference"] = external_reference
        if reconciliation_token is not None:
            if reconciliation_token != "" or row["reconciliation_token"] is None:
                row["reconciliation_token"] = reconciliation_token
        if observed_at is not None:
            row["observed_at"] = observed_at
        if status in ("LIVE", "PENDING"):
            row["failure_reason"] = None
        elif failure_reason is not None:
            row["failure_reason"] = failure_reason
        elif row["failure_reason"] in ("DISPATCH_RECOVERY_REQUIRED", "RECONCILIATION_IN_FLIGHT"):
            row["failure_reason"] = None
        row["revision"] += 1
        row["updated_at"] = _now_dt()
        updated = dict(row)
        if normalized_refs is not None:
            observed_at_val = updated.get("observed_at") or observed_at
            if observed_at_val is None:
                raise ValueError("PUBLICATION_EVIDENCE_OBSERVED_AT_REQUIRED")
            observed_at_iso = (
                observed_at_val.isoformat()
                if hasattr(observed_at_val, "isoformat")
                else str(observed_at_val)
            )
            event_type = (
                publication_repository.PUBLICATION_EVIDENCE_EVENT_TYPE
                if updated["status"] == "LIVE"
                else f"ChannelPublication.{updated['status']}"
            )
            evidences.setdefault((tenant_id, publication_id), []).append({
                "event_id": str(uuid4()),
                "tenant_id": updated["tenant_id"],
                "publication_id": updated["id"],
                "service_version_id": updated["service_version_id"],
                "business_key": updated["business_key"],
                "channel": updated["channel"],
                "connector_account_id": updated["connector_account_id"],
                "environment": updated["environment"],
                "desired_version": updated["desired_version"],
                "observed_version": updated["observed_version"],
                "source_revision": (
                    str(updated["observed_version"])
                    if updated["observed_version"] is not None
                    else None
                ),
                "status": updated["status"],
                "external_reference": updated["external_reference"],
                "publication_revision": updated["revision"],
                "evidence_refs": normalized_refs,
                "observed_at": observed_at_iso,
                "event_type": event_type,
                "schema_version": publication_repository.PUBLICATION_EVIDENCE_SCHEMA_VERSION,
                "created_at": _now_dt(),
            })
            updated["evidence_refs"] = normalized_refs
        return updated

    def _list_publication_evidence(conn, *, tenant_id, publication_id):
        return [
            dict(item)
            for item in evidences.get((tenant_id, publication_id), [])
            if item["event_type"] == publication_repository.PUBLICATION_EVIDENCE_EVENT_TYPE
        ]

    def _retry(conn, *, tenant_id, publication_id, expected_revision):
        row = rows.get((tenant_id, publication_id))
        if row is None or row["revision"] != expected_revision or row["status"] != "FAILED":
            return None
        row["status"] = "NOT_STARTED"
        row["failure_reason"] = None
        row["reconciliation_token"] = None
        row["revision"] += 1
        row["updated_at"] = _now_dt()
        return dict(row)

    def _has_newer_live(conn, *, tenant_id, publication_id):
        row = rows.get((tenant_id, publication_id))
        if row is None:
            return False
        return any(
            other["tenant_id"] == tenant_id
            and other["channel"] == row["channel"]
            and other["connector_account_id"] == row["connector_account_id"]
            and other["environment"] == row["environment"]
            and other["desired_version"] > row["desired_version"]
            and other["status"] == "LIVE"
            for other in rows.values()
        )

    boundary = create_autospec(publication_repository)
    boundary.get_channel_access.return_value = {"publication_enabled": True}
    boundary.get_service_version.return_value = dict(base.get_service_version.return_value)
    boundary.create_publication.side_effect = _create_publication
    boundary.get_publication.side_effect = _get_publication
    boundary.get_publication_service_version.side_effect = _get_publication_service_version
    boundary.claim_publication_dispatch.side_effect = _claim_dispatch
    boundary.claim_publication_reconciliation.side_effect = _claim_reconciliation
    boundary.observe_publication.side_effect = _observe
    boundary.list_publication_evidence.side_effect = _list_publication_evidence
    boundary.retry_failed_publication.side_effect = _retry
    boundary.has_newer_live_publication.side_effect = _has_newer_live
    monkeypatch.setattr(service, "publications", boundary)
    return boundary, rows


@pytest.fixture
def env(monkeypatch):
    clock = {"now": T0}
    repo, rows = _install_stateful_repo(monkeypatch, clock=clock)
    ctx, proposal = bound_channels(monkeypatch, repo)
    session = Mock()
    session.command.return_value = nullcontext(ctx)
    return ctx, session, repo, rows, clock, proposal


def _prepare_and_claim_one(env, connector, *, target=None):
    ctx, session, repo, rows, clock, proposal = env
    target = target or TARGETS[1]
    svc = PublicationService(ctx)
    proposal.update(status="AWAITING_APPROVAL", revision=2)
    intents, blocked = svc.prepare_publications(
        ctx.conn,
        tenant_id=TENANT,
        service_version_id="tour-v2",
        service_version=2,
        targets=[target],
        now=clock["now"],
        connectors={(target["channel"], target["connector_account_id"], target["environment"]): connector},
    )
    assert not blocked and len(intents) == 1
    proposal.update(status="APPROVED", revision=3)
    clock["now"] = T_CLAIM
    claimed = svc.claim_dispatch(ctx.conn, tenant_id=TENANT, intent=intents[0], connector=connector, now=clock["now"])
    assert claimed is not None
    return claimed, rows[(TENANT, claimed.publication_id)]


def test_reproduce_dispatch_crash_without_token_recovers_to_live_without_extra_write(env):
    ctx, session, repo, rows, clock, _ = env
    connector = BusinessKeyPublicationConnector()
    claimed, row = _prepare_and_claim_one(env, connector)

    # 交易外派送成功，但在 record_connector_result 前程序中斷，本地僅留 DISPATCHING 且無 reconciliation_token。
    dispatched = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed, connector=connector, now=T_CLAIM,
    )
    assert isinstance(dispatched, Pending)
    assert connector.write_calls == 1
    assert row["status"] == "DISPATCHING"
    assert row["reconciliation_token"] is None
    assert row["external_reference"] is None

    # 外部渠道完成審核為 LIVE_VERIFIED；復原程序重啟後僅依持久化 tenant 與 business_key 查核。
    connector.advance_review(TENANT, claimed.business_key, "LIVE_VERIFIED")
    clock["now"] = T_NOW
    fresh = PublicationService(ctx)

    reconcile_intent = fresh.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision,
        dispatch_stale_before=T_STALE,
        now=T_NOW,
    )
    assert reconcile_intent.business_key == claimed.business_key
    assert reconcile_intent.expected_revision == claimed.expected_revision + 1

    readback = fresh.reconcile_publication(
        tenant_id=TENANT,
        intent=reconcile_intent,
        reconciliation_token=None,
        connector=connector,
        now=T_NOW,
    )
    assert isinstance(readback, Succeeded)
    assert connector.write_calls == 1
    assert connector.read_calls == 1

    saved = fresh.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=reconcile_intent.expected_revision,
        result=readback,
        now=T_NOW,
    )
    assert saved["status"] == "LIVE"
    assert saved["observed_version"] == 2
    assert saved["submitted_version"] == 2
    assert saved["external_reference"] == dispatched.external_reference
    assert saved["observed_at"] == T_NOW
    assert saved["failure_reason"] is None
    assert saved["evidence_refs"] == readback.evidence_refs
    assert connector.write_calls == 1
    persisted_ev = fresh.list_publication_evidence(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
    )
    assert len(persisted_ev) == 1
    assert persisted_ev[0]["tenant_id"] == TENANT
    assert persisted_ev[0]["publication_id"] == claimed.publication_id
    assert persisted_ev[0]["business_key"] == claimed.business_key
    assert persisted_ev[0]["desired_version"] == 2
    assert persisted_ev[0]["observed_version"] == 2
    assert persisted_ev[0]["source_revision"] == "2"
    assert persisted_ev[0]["external_reference"] == dispatched.external_reference
    assert persisted_ev[0]["observed_at"] == T_NOW
    assert persisted_ev[0]["publication_revision"] == saved["revision"]
    assert persisted_ev[0]["evidence_refs"] == readback.evidence_refs
    assert fresh.list_publication_evidence(
        ctx.conn, tenant_id="other-tenant", publication_id=claimed.publication_id,
    ) == []

    # 轉 LIVE 後不可再領取派送、查核或重試。
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        fresh.claim_dispatch(ctx.conn, tenant_id=TENANT, intent=claimed, connector=connector, now=T_NOW)
    with pytest.raises(PublicationError, match="PUBLICATION_RECONCILIATION_NOT_ALLOWED"):
        fresh.claim_reconciliation(ctx.conn, tenant_id=TENANT, publication_id=saved["id"], expected_revision=saved["revision"])
    with pytest.raises(PublicationError, match="PUBLICATION_RETRY_NOT_ALLOWED"):
        fresh.retry_failed_publication(
            ctx.conn, tenant_id=TENANT, publication_id=saved["id"], expected_revision=saved["revision"],
            connector=connector, now=T_NOW,
        )
    assert connector.write_calls == 1


def test_dispatch_crash_recovers_pending_vs_unknown_semantics(env):
    ctx, session, repo, rows, clock, _ = env
    connector = BusinessKeyPublicationConnector()

    # 案例 A：已送達但尚在審核 -> 轉 PENDING（已知待審，保留 token 與 external_reference），後轉 LIVE。
    claimed_a, _ = _prepare_and_claim_one(env, connector, target=TARGETS[1])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_a, connector=connector, now=T_CLAIM,
    )
    clock["now"] = T_NOW
    fresh = PublicationService(ctx)
    intent_a = fresh.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_a.publication_id,
        expected_revision=claimed_a.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    res_a = fresh.reconcile_publication(tenant_id=TENANT, intent=intent_a, reconciliation_token=None, connector=connector, now=T_NOW)
    assert isinstance(res_a, Pending)
    pending_row = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_a.publication_id,
        expected_revision=intent_a.expected_revision, result=res_a, now=T_NOW,
    )
    assert pending_row["status"] == "PENDING"
    assert pending_row["external_reference"]
    assert pending_row["reconciliation_token"]
    assert pending_row["failure_reason"] is None

    connector.advance_review(TENANT, claimed_a.business_key, "LIVE_VERIFIED")
    intent_a2 = fresh.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=pending_row["id"], expected_revision=pending_row["revision"],
    )
    res_a2 = fresh.reconcile_publication(
        tenant_id=TENANT, intent=intent_a2, reconciliation_token=pending_row["reconciliation_token"],
        connector=connector, now=T_NOW,
    )
    live_row = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=pending_row["id"],
        expected_revision=intent_a2.expected_revision, result=res_a2, now=T_NOW,
    )
    assert live_row["status"] == "LIVE"
    assert connector.write_calls == 1

    # 案例 B：領取後未成功送到外部就中斷（lookup miss）-> 保持 UNKNOWN，不可重送且仍可無 token 再查核。
    claimed_b, _ = _prepare_and_claim_one(env, connector, target=TARGETS[2])
    clock["now"] = T_NOW
    intent_b = fresh.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_b.publication_id,
        expected_revision=claimed_b.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    res_b = fresh.reconcile_publication(tenant_id=TENANT, intent=intent_b, reconciliation_token=None, connector=connector, now=T_NOW)
    assert isinstance(res_b, Unknown)
    assert res_b.reconciliation_token == claimed_b.business_key
    assert res_b.reason_code == "NOT_FOUND_RETRY"
    unknown_row = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_b.publication_id,
        expected_revision=intent_b.expected_revision, result=res_b, now=T_NOW,
    )
    assert unknown_row["status"] == "UNKNOWN"
    assert unknown_row["reconciliation_token"] == ""
    assert unknown_row["failure_reason"] == "NOT_FOUND_RETRY"
    with pytest.raises(PublicationError, match="PUBLICATION_RETRY_NOT_ALLOWED"):
        fresh.retry_failed_publication(
            ctx.conn, tenant_id=TENANT, publication_id=unknown_row["id"],
            expected_revision=unknown_row["revision"], connector=connector, now=T_NOW,
        )

    # UNKNOWN 無 token 可再次依 business_key 查核，若收到缺證 Pending（缺 evidence_refs 或 observed_at）亦保守維持 UNKNOWN，
    # 僅在收到完整 Pending 證據後轉 KNOWN PENDING。
    intent_b2 = fresh.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=unknown_row["id"], expected_revision=unknown_row["revision"],
    )
    for incomplete in (
        Pending(external_reference="ota-ref-b", reconciliation_token="recon-b", pending_reason="MISSING_EV", evidence_refs=(), observed_at=T_NOW),
        Pending(external_reference="ota-ref-b", reconciliation_token="recon-b", pending_reason="MISSING_AT", evidence_refs=("ev-b",), observed_at=""),
    ):
        still_unknown = fresh.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=unknown_row["id"],
            expected_revision=intent_b2.expected_revision, result=incomplete, now=T_NOW,
        )
        assert still_unknown["status"] == "UNKNOWN"
        assert still_unknown["failure_reason"] == "INCOMPLETE_PENDING_CONTEXT"
        assert still_unknown["reconciliation_token"] == ""
        intent_b2 = fresh.claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=still_unknown["id"], expected_revision=still_unknown["revision"],
        )
    complete_pending = Pending(
        external_reference="ota-ref-b", reconciliation_token="recon-b", pending_reason="WAITING",
        evidence_refs=("ev-b",), observed_at=T_NOW,
    )
    known_pending = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=unknown_row["id"],
        expected_revision=intent_b2.expected_revision, result=complete_pending, now=T_NOW,
    )
    assert known_pending["status"] == "PENDING"
    assert known_pending["external_reference"] == "ota-ref-b"
    assert known_pending["reconciliation_token"] == "recon-b"
    assert known_pending["failure_reason"] is None
    assert connector.write_calls == 1


def test_connector_contract_rejections_vs_service_missing_evidence_handling(env):
    ctx, session, repo, rows, clock, _ = env
    # 1. 契約拒絕（connectors/types.py）：空白 external_reference、空白 reconciliation_token 或無效 Succeeded evidence_refs 必須在建構期即遭拒。
    with pytest.raises(ValueError, match="external_reference"):
        Pending("", "tok", "BAD", ("e",), T_NOW)
    with pytest.raises(ValueError, match="reconciliation_token"):
        Pending("ref", " ", "BAD", ("e",), T_NOW)
    with pytest.raises(ValueError, match="evidence_refs"):
        Pending("ota-ref-b", "recon-b", "BLANK_EV", ("   ",), T_NOW)
    with pytest.raises(ValueError, match="pending_reason"):
        Pending("ota-ref-b", "recon-b", "   ", ("ev-b",), T_NOW)
    with pytest.raises(ValueError, match="reconciliation_token"):
        Unknown("", "LOOKUP_DELAY", "ev", T_NOW)
    with pytest.raises(ValueError, match="reconciliation_token"):
        Unknown(" ", "LOOKUP_DELAY", "ev", T_NOW)
    with pytest.raises(ValueError, match="reason_code"):
        Unknown("tok", "   ", "ev", T_NOW)
    with pytest.raises(ValueError, match="dispatch_evidence_ref"):
        Unknown("tok", "LOOKUP_DELAY", "   ", T_NOW)
    with pytest.raises(ValueError, match="external_reference"):
        Unknown("tok", "LOOKUP_DELAY", "ev", T_NOW, external_reference=" ")
    with pytest.raises(ValueError, match="evidence_refs"):
        Failed("ERR", "msg", False, SideEffectDisposition.NOT_APPLIED, ("   ",), T_NOW)
    with pytest.raises(ValueError, match="external_reference"):
        Succeeded("", {"observed_sales_state": "LIVE_VERIFIED"}, ("ev-1",), T_NOW, source_revision="2")
    with pytest.raises(ValueError, match="evidence_refs"):
        Succeeded("ota-ref", {"observed_sales_state": "LIVE_VERIFIED"}, ("   ",), T_NOW, source_revision="2")

    # 2. 若故障連接器在 lookup_publication 構造出無效 Pending/Unknown，reconcile_publication 立即拋錯且不觸發 observe_publication，保留原查核列待後續正確回讀。
    connector = BusinessKeyPublicationConnector()
    claimed, _ = _prepare_and_claim_one(env, connector, target=TARGETS[1])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed, connector=connector, now=T_CLAIM,
    )
    clock["now"] = T_NOW
    fresh = PublicationService(ctx)
    rec_intent = fresh.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    real_lookup = connector.lookup_publication

    def _malformed_pending_lookup(t, bk, n):
        res = real_lookup(t, bk, n)
        return replace(res, external_reference=" ")

    def _malformed_unknown_lookup(t, bk, n):
        return replace(
            Unknown("tok", "NOT_FOUND_RETRY", "ev", n),
            reconciliation_token=" ",
        )

    for bad_lookup, err_pattern in (
        (_malformed_pending_lookup, "external_reference"),
        (_malformed_unknown_lookup, "reconciliation_token"),
    ):
        connector.lookup_publication = bad_lookup
        repo.observe_publication.reset_mock()
        with pytest.raises(ValueError, match=err_pattern):
            fresh.reconcile_publication(
                tenant_id=TENANT, intent=rec_intent, reconciliation_token=None, connector=connector, now=T_NOW,
            )
        repo.observe_publication.assert_not_called()
        assert rows[(TENANT, claimed.publication_id)]["status"] == "UNKNOWN"

    connector.lookup_publication = real_lookup
    connector.advance_review(TENANT, claimed.business_key, "LIVE_VERIFIED")
    good = fresh.reconcile_publication(
        tenant_id=TENANT, intent=rec_intent, reconciliation_token=None, connector=connector, now=T_NOW,
    )
    live = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=rec_intent.expected_revision, result=good, now=T_NOW,
    )
    assert live["status"] == "LIVE"
    assert connector.write_calls == 1


def test_active_inflight_dispatch_cannot_be_preempted_and_invalid_cutoffs_rejected(env):
    ctx, _, repo, rows, clock, _ = env
    connector = BusinessKeyPublicationConnector()
    claimed, row = _prepare_and_claim_one(env, connector)
    svc = PublicationService(ctx)

    # 1. 未傳 dispatch_stale_before，不得搶占任何 DISPATCHING。
    with pytest.raises(PublicationError, match="DISPATCH_IN_FLIGHT"):
        svc.claim_reconciliation(ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id, expected_revision=row["revision"])

    # 2. updated_at 晚於截止時間（尚未到期）不得搶占。
    clock["now"] = T_CLAIM
    with pytest.raises(PublicationError, match="DISPATCH_IN_FLIGHT"):
        svc.claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=row["revision"], dispatch_stale_before=T_TOO_EARLY, now=T_NOW,
        )

    # 3. 未來／等同現在 cutoff、naive 時間、無效字串與缺少 updated_at 一律拒絕。
    for bad_cutoff in (T_FUTURE, T_NOW, "2026-12-16T14:05:00", "not-a-timestamp", ""):
        with pytest.raises(PublicationError, match="DISPATCH_STALE_BEFORE_INVALID"):
            svc.claim_reconciliation(
                ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
                expected_revision=row["revision"], dispatch_stale_before=bad_cutoff, now=T_NOW,
            )

    saved_updated = row["updated_at"]
    row["updated_at"] = None
    with pytest.raises(PublicationError, match="DISPATCH_IN_FLIGHT"):
        svc.claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=row["revision"], dispatch_stale_before=T_STALE, now=T_NOW,
        )
    row["updated_at"] = saved_updated

    # 4. 過期後雙重並發領取同版 DISPATCHING，僅一方勝出、另一方衝突；勝出後已轉 UNKNOWN 且 updated_at 已刷新不可再被同一 cutoff 搶占。
    clock["now"] = T_NOW
    winner = svc.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    assert winner.purpose == "RECONCILIATION"
    assert row["status"] == "UNKNOWN"
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        svc.claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=claimed.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
        )
    with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
        svc.claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=winner.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
        )


def test_no_reliable_lookup_preserves_unknown_without_guessing_or_writing(env):
    ctx, session, _, _, clock, _ = env
    svc = PublicationService(ctx)

    # 1. 未提供無 token lookup 方法的標準 OtaDelayedPublicationMock（含 Mock(wraps=...)）：不可猜測或送出寫入。
    plain_ota = OtaDelayedPublicationMock()
    wrapped_ota = Mock(wraps=plain_ota)
    claimed_plain, _ = _prepare_and_claim_one(env, wrapped_ota, target=TARGETS[1])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_plain, connector=wrapped_ota, now=T_CLAIM,
    )
    plain_ota.advance_review(TENANT, claimed_plain.business_key, "LIVE_VERIFIED")
    clock["now"] = T_NOW
    intent_plain = svc.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_plain.publication_id,
        expected_revision=claimed_plain.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    res_plain = svc.reconcile_publication(
        tenant_id=TENANT, intent=intent_plain, reconciliation_token=None, connector=wrapped_ota, now=T_NOW,
    )
    assert isinstance(res_plain, Unknown)
    assert res_plain.reason_code == "RECONCILIATION_LOOKUP_UNAVAILABLE"
    saved_plain = svc.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_plain.publication_id,
        expected_revision=intent_plain.expected_revision, result=res_plain, now=T_NOW,
    )
    assert saved_plain["status"] == "UNKNOWN"
    assert wrapped_ota.submit_publication.call_count == 1
    assert wrapped_ota.reconcile.call_count == 0

    # 2. lookup 能力宣告不足（含同 method 弱唯一性）、唯讀能力撤銷或誤標為 WRITE（SD-C-10）：保持 UNKNOWN。
    for idx, mutate in enumerate([
        lambda c: setattr(c, "_capabilities", {**c._capabilities, "publication.update": replace(c._capabilities["publication.update"], lookup=None)}),
        lambda c: setattr(c, "_capabilities", {**c._capabilities, "publication.update": replace(c._capabilities["publication.update"], lookup=LookupSupport("external_url", "best_effort"))}),
        lambda c: setattr(c, "_capabilities", {**c._capabilities, "publication.update": replace(c._capabilities["publication.update"], lookup=LookupSupport("business_key", "best_effort"))}),
        lambda c: setattr(c, "_capabilities", {**c._capabilities, "publication.update": replace(c._capabilities["publication.update"], lookup=LookupSupport("business_key", "non_unique"))}),
        lambda c: setattr(c, "_capabilities", {**c._capabilities, "publication.update": replace(c._capabilities["publication.update"], lookup=LookupSupport("business_key", "multiple submissions per business_key"))}),
        lambda c: setattr(c, "_capabilities", {**c._capabilities, "publication.update": replace(c._capabilities["publication.update"], lookup=LookupSupport("business_key", ""))}),
        lambda c: setattr(c, "_capabilities", {**c._capabilities, "publication.update": replace(c._capabilities["publication.update"], lookup=LookupSupport("publication.update.lookup", "best_effort"))}),
        lambda c: setattr(c, "_capabilities", {**c._capabilities, "publication.update": replace(c._capabilities["publication.update"], lookup=LookupSupport("external_url", "one external submission per business_key"))}),
        lambda c: c.configure("publication.read", support=SupportLevel.UNSUPPORTED),
        lambda c: c.configure("publication.read", authorization=AuthorizationState.EXPIRED),
        lambda c: c.configure("publication.read", consent=MerchantConsentState.WITHDRAWN),
        lambda c: c.configure("publication.read", health=OperationalAvailability.UNAVAILABLE),
        lambda c: setattr(c, "_capabilities", {**c._capabilities, "publication.read": replace(c._capabilities["publication.read"], side_effect=SideEffect.WRITE)}),
    ]):
        c = BusinessKeyPublicationConnector()
        claimed, _ = _prepare_and_claim_one(env, c, target=TARGETS[2 + (idx % 3)])
        PublicationService().dispatch_publication(
            session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed, connector=c, now=T_CLAIM,
        )
        c.advance_review(TENANT, claimed.business_key, "LIVE_VERIFIED")
        mutate(c)
        clock["now"] = T_NOW
        rec_intent = svc.claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=claimed.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
        )
        res = svc.reconcile_publication(tenant_id=TENANT, intent=rec_intent, reconciliation_token=None, connector=c, now=T_NOW)
        assert isinstance(res, Unknown)
        if idx < 8:
            assert res.reason_code == "RECONCILIATION_LOOKUP_UNSUPPORTED"
        saved = svc.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=rec_intent.expected_revision, result=res, now=T_NOW,
        )
        assert saved["status"] == "UNKNOWN"
        assert c.write_calls == 1
        assert c.read_calls == 0

    # 2b. 既有可靠唯一 lookup 契約正例（OtaDelayedPublicationMock / Experience/PMS / Generic Operations）。
    for idx, lookup_spec in enumerate([
        LookupSupport("business_key", "one external submission per business_key"),
        LookupSupport("business_key", "one external resource per business_key"),
        LookupSupport("publication.update.lookup", "business_key"),
    ]):
        c_ok = BusinessKeyPublicationConnector()
        claimed_ok, _ = _prepare_and_claim_one(env, c_ok, target=TARGETS[1 + (idx % 3)])
        PublicationService().dispatch_publication(
            session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_ok, connector=c_ok, now=T_CLAIM,
        )
        c_ok.advance_review(TENANT, claimed_ok.business_key, "LIVE_VERIFIED")
        c_ok._capabilities = {
            **c_ok._capabilities,
            "publication.update": replace(c_ok._capabilities["publication.update"], lookup=lookup_spec),
        }
        clock["now"] = T_NOW
        rec_ok = svc.claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed_ok.publication_id,
            expected_revision=claimed_ok.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
        )
        res_ok = svc.reconcile_publication(tenant_id=TENANT, intent=rec_ok, reconciliation_token=None, connector=c_ok, now=T_NOW)
        assert isinstance(res_ok, Succeeded)
        saved_ok = svc.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed_ok.publication_id,
            expected_revision=rec_ok.expected_revision, result=res_ok, now=T_NOW,
        )
        assert saved_ok["status"] == "LIVE"
        assert c_ok.read_calls == 1
        assert c_ok.write_calls == 1

    # 3. 寫入暫停（publication.update 不可寫）但 publication.read 仍可用時，應仍可依 business_key 唯讀查回轉 LIVE。
    c_paused = BusinessKeyPublicationConnector()
    claimed_p, _ = _prepare_and_claim_one(env, c_paused, target=TARGETS[0])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_p, connector=c_paused, now=T_CLAIM,
    )
    c_paused.advance_review(TENANT, claimed_p.business_key, "LIVE_VERIFIED")
    c_paused.configure("publication.update", health=OperationalAvailability.UNAVAILABLE)
    clock["now"] = T_NOW
    rec_p = svc.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_p.publication_id,
        expected_revision=claimed_p.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    res_p = svc.reconcile_publication(tenant_id=TENANT, intent=rec_p, reconciliation_token=None, connector=c_paused, now=T_NOW)
    assert isinstance(res_p, Succeeded)
    saved_p = svc.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_p.publication_id,
        expected_revision=rec_p.expected_revision, result=res_p, now=T_NOW,
    )
    assert saved_p["status"] == "LIVE"
    assert c_paused.write_calls == 1


def test_live_requires_matching_source_revision_evidence_and_no_newer_live(env):
    ctx, _, repo, rows, clock, _ = env
    connector = BusinessKeyPublicationConnector()
    svc = PublicationService(ctx)
    claimed, row = _prepare_and_claim_one(env, connector, target=TARGETS[1])
    clock["now"] = T_NOW
    rec_intent = svc.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )

    # 1. 來源版本不符（v1 或 None）或缺少 observed_at 的契約合法 Succeeded 均不得轉 LIVE；
    #    對持有在途標記之已完成查核須釋放標記（revision+1、failure_reason=None）並拒絕舊版寫回，讓新 worker 可省略 cutoff 續查。
    current_intent = rec_intent
    for bad_result in (
        Succeeded("ota-ref", {"channel": TARGETS[1]["channel"], "observed_sales_state": "LIVE_VERIFIED"}, ("ev-1",), T_NOW, source_revision="1"),
        Succeeded("ota-ref", {"channel": TARGETS[1]["channel"], "observed_sales_state": "LIVE_VERIFIED"}, ("ev-1",), T_NOW, source_revision=None),
        Succeeded("ota-ref", {"channel": TARGETS[1]["channel"], "observed_sales_state": "LIVE_VERIFIED"}, ("ev-1",), "", source_revision="2"),
    ):
        released = svc.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=current_intent.expected_revision, result=bad_result, now=T_NOW,
        )
        assert released["revision"] == current_intent.expected_revision + 1
        assert released["status"] == "UNKNOWN"
        assert released["failure_reason"] is None
        with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
            svc.record_connector_result(
                ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
                expected_revision=current_intent.expected_revision, result=bad_result, now=T_NOW,
            )
        current_intent = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id, expected_revision=released["revision"],
        )

    # 2. 缺可核實證據的 Failed 不得標 FAILED 以免無依據重送，須保守記錄為 UNKNOWN。
    unverified_fail = Failed(
        code="REMOTE_ERROR", message="missing evidence", retryable=True,
        side_effect_disposition=SideEffectDisposition.NOT_APPLIED, evidence_refs=(), observed_at=T_NOW,
    )
    saved_unknown = svc.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=current_intent.expected_revision, result=unverified_fail, now=T_NOW,
    )
    assert saved_unknown["status"] == "UNKNOWN"
    assert saved_unknown["failure_reason"] == "REMOTE_ERROR"

    # 3. 已有更新版 LIVE 時，舊版吻合回傳也不得轉 LIVE，但須釋放在途標記以允許新 worker 省略 cutoff 續查。
    newer = repo.create_publication(
        ctx.conn, tenant_id=TENANT, publication_id=str(uuid4()), service_version_id="tour-v3",
        channel=TARGETS[1]["channel"], connector_account_id=TARGETS[1]["connector_account_id"],
        environment=TARGETS[1]["environment"], business_key="publication:tour-v3:ota-1", desired_version=3,
    )
    repo.observe_publication(
        ctx.conn, tenant_id=TENANT, publication_id=newer["id"], expected_revision=newer["revision"],
        status="LIVE", submitted_version=3, observed_version=3, external_reference="new-ref", observed_at=T_NOW,
        evidence_refs=("seed:new-ref",),
    )
    rec_intent_2 = svc.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=saved_unknown["id"], expected_revision=saved_unknown["revision"],
    )
    good = Succeeded(
        "ota-ref",
        {"channel": TARGETS[1]["channel"], "observed_sales_state": "LIVE_VERIFIED"},
        ("ev-2",),
        T_NOW,
        source_revision="2",
    )
    blocked_by_newer = svc.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=saved_unknown["id"],
        expected_revision=rec_intent_2.expected_revision, result=good, now=T_NOW,
    )
    assert blocked_by_newer["status"] == "UNKNOWN"
    assert blocked_by_newer["failure_reason"] is None
    assert blocked_by_newer["revision"] == rec_intent_2.expected_revision + 1
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        svc.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=saved_unknown["id"],
            expected_revision=rec_intent_2.expected_revision, result=good, now=T_NOW,
        )

    # 4. 移除更新 LIVE 假想後，新 worker 可省略 cutoff 續查並順利轉 LIVE。
    rows.pop((TENANT, newer["id"]))
    rec_intent_3 = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=saved_unknown["id"], expected_revision=blocked_by_newer["revision"],
    )
    live = svc.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=saved_unknown["id"],
        expected_revision=rec_intent_3.expected_revision, result=good, now=T_NOW,
    )
    assert live["status"] == "LIVE"
    assert live["observed_version"] == 2
    assert live["external_reference"] == "ota-ref"


def test_late_response_cross_tenant_and_five_channel_partial_recovery(env):
    ctx, session, repo, rows, clock, proposal = env
    connectors = {name: BusinessKeyPublicationConnector() for name in CHANNELS}
    svc = PublicationService(ctx)

    # 五渠道準備與領取。
    proposal.update(status="AWAITING_APPROVAL", revision=2)
    intents, blocked = svc.prepare_publications(
        ctx.conn, tenant_id=TENANT, service_version_id="tour-v2", service_version=2,
        targets=list(TARGETS), now=clock["now"],
        connectors={(t["channel"], t["connector_account_id"], t["environment"]): connectors[t["channel"]] for t in TARGETS},
    )
    assert not blocked and len(intents) == 5
    proposal.update(status="APPROVED", revision=3)
    clock["now"] = T_CLAIM
    claimed = {
        intent.channel: svc.claim_dispatch(ctx.conn, tenant_id=TENANT, intent=intent, connector=connectors[intent.channel], now=clock["now"])
        for intent in intents
    }
    dispatched = {
        ch: PublicationService().dispatch_publication(
            session=session, scope=ctx.scope, tenant_id=TENANT, intent=intent, connector=connectors[ch], now=T_CLAIM,
        )
        for ch, intent in claimed.items()
    }

    # website、ota-1、ota-2 先走正常 PENDING -> LIVE；ota-3 停留 PENDING；ota-4 在寫入後未保存回應即中斷。
    for ch in ("website", "ota-1", "ota-2", "ota-3"):
        saved = svc.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed[ch].publication_id,
            expected_revision=claimed[ch].expected_revision, result=dispatched[ch], now=T_CLAIM,
        )
        if ch != "ota-3":
            connectors[ch].advance_review(TENANT, claimed[ch].business_key, "LIVE_VERIFIED")
            rec = svc.claim_reconciliation(ctx.conn, tenant_id=TENANT, publication_id=saved["id"], expected_revision=saved["revision"])
            rb = svc.reconcile_publication(
                tenant_id=TENANT, intent=rec, reconciliation_token=saved["reconciliation_token"],
                connector=connectors[ch], now=T_CLAIM,
            )
            svc.record_connector_result(
                ctx.conn, tenant_id=TENANT, publication_id=saved["id"],
                expected_revision=rec.expected_revision, result=rb, now=T_CLAIM,
            )

    # 外部 ota-4 已生效；重啟後僅對 ota-4 執行無 token 查核。
    connectors["ota-4"].advance_review(TENANT, claimed["ota-4"].business_key, "LIVE_VERIFIED")
    clock["now"] = T_NOW
    fresh = PublicationService(ctx)
    rec_4 = fresh.claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed["ota-4"].publication_id,
        expected_revision=claimed["ota-4"].expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    rb_4 = fresh.reconcile_publication(
        tenant_id=TENANT, intent=rec_4, reconciliation_token=None, connector=connectors["ota-4"], now=T_NOW,
    )
    live_4 = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed["ota-4"].publication_id,
        expected_revision=rec_4.expected_revision, result=rb_4, now=T_NOW,
    )
    assert live_4["status"] == "LIVE"
    assert all(connectors[ch].write_calls == 1 for ch in CHANNELS)

    # 1. 晚到原回應與晚到派送必須被拒絕。
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        fresh.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed["ota-4"].publication_id,
            expected_revision=claimed["ota-4"].expected_revision, result=dispatched["ota-4"], now=T_NOW,
        )
    late_dispatch = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed["ota-4"], connector=connectors["ota-4"], now=T_NOW,
    )
    assert isinstance(late_dispatch, Failed) and late_dispatch.code == "PUBLICATION_GUARD_REJECTED"
    assert connectors["ota-4"].write_calls == 1

    # 2. 跨租戶查詢必須被拒絕。
    with pytest.raises(PublicationError, match="PUBLICATION_NOT_FOUND"):
        fresh.claim_reconciliation(
            ctx.conn, tenant_id="merchant-other", publication_id=claimed["ota-3"].publication_id,
            expected_revision=rows[(TENANT, claimed["ota-3"].publication_id)]["revision"],
        )

    # 3. ota-3 轉 UNKNOWN 時（即使回傳 business_key 作為查核 fallback）不得覆寫既有 provider reconciliation_token；且五渠道終態符合預期。
    ota3_row = rows[(TENANT, claimed["ota-3"].publication_id)]
    ota3_token = ota3_row["reconciliation_token"]
    rec_3 = fresh.claim_reconciliation(ctx.conn, tenant_id=TENANT, publication_id=ota3_row["id"], expected_revision=ota3_row["revision"])
    ota3_unknown = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=ota3_row["id"], expected_revision=rec_3.expected_revision,
        result=Unknown(ota3_row["business_key"], "LOOKUP_DELAY", "ev", T_NOW), now=T_NOW,
    )
    assert ota3_unknown["status"] == "UNKNOWN"
    assert ota3_unknown["reconciliation_token"] == ota3_token

    statuses = {
        rows[(TENANT, claimed[ch].publication_id)]["status"]
        for ch in CHANNELS
    }
    assert statuses == {"LIVE", "UNKNOWN"}
    assert [rows[(TENANT, claimed[ch].publication_id)]["status"] for ch in CHANNELS] == [
        "LIVE", "LIVE", "LIVE", "UNKNOWN", "LIVE",
    ]


def test_generic_lookup_fallback_and_key_error_handling(env):
    ctx, _, _, _, clock, _ = env
    svc = PublicationService(ctx)
    caps = OtaDelayedPublicationMock()._capabilities

    class _GenericLookupConnector:
        def __init__(self) -> None:
            self.calls = []
            self.outcomes = {}

        def describe_capability(self, key: str):
            return caps[key]

        def ensure_capability(self, key: str, side_effect: SideEffect):
            desc = caps[key]
            if not desc.is_callable() or desc.side_effect is not side_effect:
                raise AssertionError("capability check failed")
            return desc

        def lookup(self, tenant_id: str, operation: str, business_key: str):
            self.calls.append((tenant_id, operation, business_key))
            if (tenant_id, business_key) not in self.outcomes:
                raise KeyError(business_key)
            return self.outcomes[(tenant_id, business_key)]

    connector = _GenericLookupConnector()
    intent = DispatchIntent(
        "pub-generic",
        "ota-1",
        "account-ota-1",
        "MOCK",
        "publication:tour-v2:ota-1:account-ota-1:MOCK",
        2,
        3,
        purpose="RECONCILIATION",
        tenant_id=TENANT,
    )
    for bad_intent, bad_tenant in (
        (replace(intent, tenant_id=None), TENANT),
        (intent, "merchant-other"),
    ):
        with pytest.raises(PublicationError, match="PUBLICATION_TENANT_MISMATCH"):
            svc.reconcile_publication(
                tenant_id=bad_tenant,
                intent=bad_intent,
                reconciliation_token=None,
                connector=connector,
                now=T_NOW,
            )
    assert connector.calls == []

    miss = svc.reconcile_publication(tenant_id=TENANT, intent=intent, reconciliation_token=None, connector=connector, now=T_NOW)
    assert isinstance(miss, Unknown)
    assert miss.reason_code == "NOT_FOUND_RETRY"

    connector.outcomes[(TENANT, intent.business_key)] = Succeeded(
        "ota-generic-ref", {"observed_sales_state": "LIVE_VERIFIED"}, ("ev-g",), T_NOW, source_revision="2",
    )
    hit = svc.reconcile_publication(tenant_id=TENANT, intent=intent, reconciliation_token="", connector=connector, now=T_NOW)
    assert isinstance(hit, Succeeded)
    assert hit.external_reference == "ota-generic-ref"
    assert connector.calls == [
        (TENANT, "publication.update", intent.business_key),
        (TENANT, "publication.update", intent.business_key),
    ]


def test_reconciliation_claim_cannot_redispatch_via_dispatch_publication_and_still_reconciles(env):
    ctx, session, repo, rows, clock, _ = env
    connector = BusinessKeyPublicationConnector()
    claimed, row = _prepare_and_claim_one(env, connector)

    dispatched = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed, connector=connector, now=T_CLAIM,
    )
    assert isinstance(dispatched, Pending)
    assert connector.write_calls == 1

    clock["now"] = T_NOW
    fresh = PublicationService(ctx)
    reconcile_intent = fresh.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision,
        dispatch_stale_before=T_STALE,
        now=T_NOW,
    )
    assert reconcile_intent.purpose == "RECONCILIATION"
    assert row["status"] == "UNKNOWN"
    assert row["reconciliation_token"] == ""
    assert row["failure_reason"] == "DISPATCH_RECOVERY_REQUIRED"

    # 1. 將 claim_reconciliation 回傳的新版 intent 原樣傳入 dispatch_publication，必須拒絕且不增加寫入。
    misdispatch = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=reconcile_intent, connector=connector, now=T_NOW,
    )
    assert isinstance(misdispatch, Failed)
    assert misdispatch.code == "PUBLICATION_GUARD_REJECTED"
    assert misdispatch.message == "RECONCILIATION_INTENT_CANNOT_DISPATCH"
    assert misdispatch.side_effect_disposition is SideEffectDisposition.NOT_APPLIED
    assert connector.write_calls == 1

    # 2. 即使偽造為 DISPATCH purpose 且套用新版 revision（含同租戶與錯租戶），亦不得重送寫入。
    forged_dispatch = replace(reconcile_intent, purpose="DISPATCH", tenant_id=TENANT)
    forged_res = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=forged_dispatch, connector=connector, now=T_NOW,
    )
    assert isinstance(forged_res, Failed)
    assert forged_res.code == "PUBLICATION_GUARD_REJECTED"
    assert forged_res.message == "PUBLICATION_VERSION_CONFLICT"
    forged_wrong_tenant = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id="merchant-other", intent=forged_dispatch, connector=connector, now=T_NOW,
    )
    assert isinstance(forged_wrong_tenant, Failed)
    assert forged_wrong_tenant.code == "PUBLICATION_GUARD_REJECTED"
    assert forged_wrong_tenant.message == "PUBLICATION_TENANT_MISMATCH"
    assert connector.write_calls == 1

    # 3. 復原 intent 傳入 claim_dispatch 時：UNKNOWN 列依狀態衝突拒於 PUBLICATION_VERSION_CONFLICT；若為 NOT_STARTED 列則拒於 RECONCILIATION_INTENT_CANNOT_DISPATCH；
    #    原派送舊版回應與誤送阻擋結果都不得覆寫 UNKNOWN。
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        fresh.claim_dispatch(ctx.conn, tenant_id=TENANT, intent=reconcile_intent, connector=connector, now=T_NOW)
    not_started_row = repo.create_publication(
        ctx.conn, tenant_id=TENANT, publication_id=str(uuid4()), service_version_id="tour-v2",
        channel=TARGETS[0]["channel"], connector_account_id=TARGETS[0]["connector_account_id"],
        environment=TARGETS[0]["environment"], business_key="publication:tour-v2:not-started", desired_version=2,
    )
    not_started_rec_intent = DispatchIntent(
        not_started_row["id"], not_started_row["channel"], not_started_row["connector_account_id"],
        not_started_row["environment"], not_started_row["business_key"], not_started_row["desired_version"],
        not_started_row["revision"], purpose="RECONCILIATION",
    )
    with pytest.raises(PublicationError, match="RECONCILIATION_INTENT_CANNOT_DISPATCH"):
        fresh.claim_dispatch(ctx.conn, tenant_id=TENANT, intent=not_started_rec_intent, connector=connector, now=T_NOW)
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        fresh.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=claimed.expected_revision, result=dispatched, now=T_NOW,
        )
    kept_unknown = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=reconcile_intent.expected_revision, result=misdispatch, now=T_NOW,
    )
    assert kept_unknown["status"] == "UNKNOWN"
    assert kept_unknown["failure_reason"] is None
    assert kept_unknown["revision"] == reconcile_intent.expected_revision + 1
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        fresh.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=reconcile_intent.expected_revision, result=misdispatch, now=T_NOW,
        )

    # 4. 外部完成審核為 LIVE_VERIFIED 後，新 worker 省略 cutoff 續查仍可依原 business_key 正常轉 LIVE。
    resumed_intent = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=kept_unknown["revision"],
    )
    connector.advance_review(TENANT, claimed.business_key, "LIVE_VERIFIED")
    readback = fresh.reconcile_publication(
        tenant_id=TENANT, intent=resumed_intent, reconciliation_token=None, connector=connector, now=T_NOW,
    )
    assert isinstance(readback, Succeeded)
    saved = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=resumed_intent.expected_revision, result=readback, now=T_NOW,
    )
    assert saved["status"] == "LIVE"
    assert connector.write_calls == 1


def test_succeeded_requires_verified_live_sales_state_and_matching_channel(env):
    ctx, session, repo, rows, clock, _ = env
    connector = BusinessKeyPublicationConnector()
    claimed, row = _prepare_and_claim_one(env, connector)

    dispatched = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed, connector=connector, now=T_CLAIM,
    )
    assert isinstance(dispatched, Pending)

    clock["now"] = T_NOW
    fresh = PublicationService(ctx)
    j = fresh.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision,
        dispatch_stale_before=T_STALE,
        now=T_NOW,
    )

    # 1. 反向案例：PENDING、非 LIVE_VERIFIED 狀態、缺值、None、非 dict、渠道/版本矛盾均不得轉 LIVE，保持 UNKNOWN 待查。
    invalid_payloads = [
        {"channel": j.channel, "observed_sales_state": "PENDING"},
        {"channel": j.channel, "observed_sales_state": "PAUSED_VERIFIED"},
        {"channel": j.channel, "observed_sales_state": "IN_REVIEW"},
        {"channel": j.channel, "observed_sales_state": "SUBMITTED"},
        {"channel": j.channel, "observed_sales_state": "DRAFT"},
        {"channel": j.channel, "observed_sales_state": "OFFLINE"},
        {"channel": j.channel, "observed_sales_state": "REJECTED"},
        {"channel": j.channel},
        {"channel": j.channel, "observed_sales_state": None},
        {"channel": j.channel, "observed_sales_state": ""},
        {"channel": j.channel, "observed_sales_state": "   "},
        {},
        None,
        "LIVE_VERIFIED",
        {"channel": "website", "observed_sales_state": "LIVE_VERIFIED"},
        {"channel": "", "observed_sales_state": "LIVE_VERIFIED"},
        {"channel": j.channel, "observed_sales_state": "LIVE_VERIFIED", "observed_version": 1},
        {"channel": j.channel, "observed_sales_state": "LIVE_VERIFIED", "observed_version": True},
    ]
    current_intent = j
    for data in invalid_payloads:
        connector.lookup_publication = (
            lambda _t, _bk, _now, payload=data: Succeeded(
                dispatched.external_reference, payload, ("read:1",), T_NOW, source_revision="2",
            )
        )
        rb = fresh.reconcile_publication(
            tenant_id=TENANT, intent=current_intent, reconciliation_token=None, connector=connector, now=T_NOW,
        )
        kept = fresh.record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=current_intent.expected_revision, result=rb, now=T_NOW,
        )
        assert kept["status"] == "UNKNOWN"
        assert kept["failure_reason"] is None
        assert kept["revision"] == current_intent.expected_revision + 1
        assert kept["observed_version"] is None
        with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
            fresh.record_connector_result(
                ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
                expected_revision=current_intent.expected_revision, result=rb, now=T_NOW,
            )
        current_intent = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=kept["revision"],
        )

    assert connector.write_calls == 1
    with pytest.raises(PublicationError, match="PUBLICATION_RETRY_NOT_ALLOWED"):
        fresh.retry_failed_publication(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=current_intent.expected_revision, connector=connector, now=T_NOW,
        )

    # 2. 正向案例：比照 OtaDelayedPublicationMock 回傳 observed_sales_state="LIVE_VERIFIED" 且渠道相符，才轉 LIVE。
    connector.lookup_publication = lambda _t, _bk, _now: Succeeded(
        dispatched.external_reference,
        {"channel": current_intent.channel, "observed_sales_state": "LIVE_VERIFIED"},
        ("read:2",),
        T_NOW,
        source_revision="2",
    )
    rb_live = fresh.reconcile_publication(
        tenant_id=TENANT, intent=current_intent, reconciliation_token=None, connector=connector, now=T_NOW,
    )
    live = fresh.record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=current_intent.expected_revision, result=rb_live, now=T_NOW,
    )
    assert live["status"] == "LIVE"
    assert live["observed_version"] == 2
    assert live["external_reference"] == dispatched.external_reference
    assert connector.write_calls == 1

    # 3. 尚未經 claim_reconciliation 的 DISPATCHING 列若直接收到無 LIVE_VERIFIED 證實的 Succeeded，必須轉 UNKNOWN 而非卡在 DISPATCHING 或轉 LIVE。
    claimed_direct, _ = _prepare_and_claim_one(env, BusinessKeyPublicationConnector(), target=TARGETS[2])
    unverified_direct = fresh.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_direct.publication_id,
        expected_revision=claimed_direct.expected_revision,
        result=Succeeded("ota-direct-ref", {"channel": claimed_direct.channel, "observed_sales_state": "PENDING"}, ("ev-d",), T_NOW, source_revision="2"),
        now=T_NOW,
    )
    assert unverified_direct["status"] == "UNKNOWN"
    assert unverified_direct["failure_reason"] == "UNVERIFIED_LIVE_STATE"
    assert unverified_direct["reconciliation_token"] == ""


def test_reconcile_publication_rejects_cross_tenant_and_unbound_intent_before_io(env):
    ctx, session, repo, rows, clock, _ = env
    svc = PublicationService(ctx)

    # 1. 無 token 查核：merchant-a 領取後中斷，僅 merchant-other 在同 business_key 有 LIVE_VERIFIED。
    connector = BusinessKeyPublicationConnector()
    claimed, row = _prepare_and_claim_one(env, connector, target=TARGETS[1])
    assert claimed.tenant_id == TENANT
    connector.submit_publication("merchant-other", claimed.business_key, claimed.channel, "2", T_CLAIM)
    connector.advance_review("merchant-other", claimed.business_key, "LIVE_VERIFIED")
    clock["now"] = T_NOW
    rec_intent = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision,
        dispatch_stale_before=T_STALE,
        now=T_NOW,
    )
    assert rec_intent.tenant_id == TENANT

    for bad_tenant, bad_intent in (
        ("merchant-other", rec_intent),
        (TENANT, replace(rec_intent, tenant_id=None)),
        (TENANT, replace(rec_intent, tenant_id="  ")),
        ("  ", rec_intent),
    ):
        with pytest.raises(PublicationError, match="PUBLICATION_TENANT_MISMATCH"):
            svc.reconcile_publication(
                tenant_id=bad_tenant,
                intent=bad_intent,
                reconciliation_token=None,
                connector=connector,
                now=T_NOW,
            )
    assert connector.read_calls == 0
    assert connector.reconcile_calls == 0
    assert row["status"] == "UNKNOWN"

    # 正向（無 token）：以原租戶查詢不會讀到 merchant-other；只有原租戶自身 LIVE_VERIFIED 才轉 LIVE。
    miss = svc.reconcile_publication(
        tenant_id=TENANT,
        intent=rec_intent,
        reconciliation_token=None,
        connector=connector,
        now=T_NOW,
    )
    assert isinstance(miss, Unknown)
    assert miss.reason_code == "NOT_FOUND_RETRY"
    kept_unknown = svc.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=rec_intent.expected_revision,
        result=miss,
        now=T_NOW,
    )
    assert kept_unknown["status"] == "UNKNOWN"
    assert kept_unknown["external_reference"] is None

    connector.submit_publication(TENANT, claimed.business_key, claimed.channel, "2", T_NOW)
    connector.advance_review(TENANT, claimed.business_key, "LIVE_VERIFIED")
    rec_intent_live = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=kept_unknown["revision"],
    )
    readback_live = svc.reconcile_publication(
        tenant_id=TENANT,
        intent=rec_intent_live,
        reconciliation_token=None,
        connector=connector,
        now=T_NOW,
    )
    saved_live = svc.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=rec_intent_live.expected_revision,
        result=readback_live,
        now=T_NOW,
    )
    assert saved_live["status"] == "LIVE"
    assert saved_live["external_reference"].startswith(f"ota-pub-{TENANT}:")

    # 2. 具 token 查核：跨租戶與未綁定 tenant 的 intent 必須在呼叫 connector.reconcile 前拒絕。
    c_tok = BusinessKeyPublicationConnector()
    claimed_tok, _ = _prepare_and_claim_one(env, c_tok, target=TARGETS[2])
    pending_a = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_tok, connector=c_tok, now=T_CLAIM,
    )
    pending_other = c_tok.submit_publication("merchant-other", claimed_tok.business_key, claimed_tok.channel, "2", T_CLAIM)
    c_tok.advance_review("merchant-other", claimed_tok.business_key, "LIVE_VERIFIED")
    pending_row = svc.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_tok.publication_id,
        expected_revision=claimed_tok.expected_revision,
        result=pending_a,
        now=T_CLAIM,
    )
    rec_tok = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=pending_row["id"],
        expected_revision=pending_row["revision"],
    )
    assert rec_tok.tenant_id == TENANT

    for bad_tenant, bad_intent, tok in (
        ("merchant-other", rec_tok, pending_other.reconciliation_token),
        (TENANT, replace(rec_tok, tenant_id=None), pending_a.reconciliation_token),
    ):
        with pytest.raises(PublicationError, match="PUBLICATION_TENANT_MISMATCH"):
            svc.reconcile_publication(
                tenant_id=bad_tenant,
                intent=bad_intent,
                reconciliation_token=tok,
                connector=c_tok,
                now=T_NOW,
            )
    assert c_tok.read_calls == 0
    assert c_tok.reconcile_calls == 0

    c_tok.advance_review(TENANT, claimed_tok.business_key, "LIVE_VERIFIED")
    rb_tok = svc.reconcile_publication(
        tenant_id=TENANT,
        intent=rec_tok,
        reconciliation_token=pending_a.reconciliation_token,
        connector=c_tok,
        now=T_NOW,
    )
    assert c_tok.reconcile_calls == 1
    live_tok = svc.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=pending_row["id"],
        expected_revision=rec_tok.expected_revision,
        result=rb_tok,
        now=T_NOW,
    )
    assert live_tok["status"] == "LIVE"
    assert live_tok["external_reference"].startswith(f"ota-pub-{TENANT}:")

    # 3. dispatch_publication 與 claim_dispatch 拒絕跨租戶 intent，且不觸發 I/O。
    c_disp = BusinessKeyPublicationConnector()
    claimed_d, _ = _prepare_and_claim_one(env, c_disp, target=TARGETS[3])
    wrong_dispatch = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id="merchant-other", intent=claimed_d, connector=c_disp, now=T_NOW,
    )
    assert isinstance(wrong_dispatch, Failed)
    assert wrong_dispatch.code == "PUBLICATION_GUARD_REJECTED"
    assert wrong_dispatch.message == "PUBLICATION_TENANT_MISMATCH"
    assert wrong_dispatch.side_effect_disposition is SideEffectDisposition.NOT_APPLIED
    assert c_disp.write_calls == 0
    with pytest.raises(PublicationError, match="PUBLICATION_TENANT_MISMATCH"):
        svc.claim_dispatch(ctx.conn, tenant_id="merchant-other", intent=claimed_d, connector=c_disp, now=T_NOW)
    assert c_disp.write_calls == 0


def test_inflight_recovery_blocks_omitted_cutoff_preemption_allows_resume_and_timeout_takeover(env):
    ctx, session, repo, rows, clock, _ = env
    svc = PublicationService(ctx)

    # 1. 復原查核期間，省略 cutoff 的一般查核與直接 repo 呼叫都不得搶占；完成後可正常續查。
    connector = BusinessKeyPublicationConnector()
    claimed, row = _prepare_and_claim_one(env, connector, target=TARGETS[1])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed, connector=connector, now=T_CLAIM,
    )
    clock["now"] = T_NOW
    worker_a = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision,
        dispatch_stale_before=T_STALE,
        now=T_NOW,
    )
    assert row["status"] == "UNKNOWN"
    assert row["failure_reason"] == "DISPATCH_RECOVERY_REQUIRED"

    with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
        svc.claim_reconciliation(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=claimed.publication_id,
            expected_revision=worker_a.expected_revision,
        )
    assert repo.claim_publication_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=worker_a.expected_revision,
    ) is None
    with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
        svc.claim_reconciliation(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=claimed.publication_id,
            expected_revision=worker_a.expected_revision,
            dispatch_stale_before=T_STALE,
            now=T_NOW,
        )

    # Worker A 回寫 Pending -> 清除在途標記 -> 可省略 cutoff 正常續查；續查期間再度保護在途。
    rb_pending = svc.reconcile_publication(
        tenant_id=TENANT,
        intent=worker_a,
        reconciliation_token=None,
        connector=connector,
        now=T_NOW,
    )
    assert isinstance(rb_pending, Pending)
    pending_row = svc.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=worker_a.expected_revision,
        result=rb_pending,
        now=T_NOW,
    )
    assert pending_row["status"] == "PENDING"
    assert pending_row["failure_reason"] is None

    next_claim = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=pending_row["revision"],
    )
    assert rows[(TENANT, claimed.publication_id)]["failure_reason"] == "RECONCILIATION_IN_FLIGHT"
    with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
        svc.claim_reconciliation(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=claimed.publication_id,
            expected_revision=next_claim.expected_revision,
        )
    connector.advance_review(TENANT, claimed.business_key, "LIVE_VERIFIED")
    rb_live = svc.reconcile_publication(
        tenant_id=TENANT,
        intent=next_claim,
        reconciliation_token=pending_row["reconciliation_token"],
        connector=connector,
        now=T_NOW,
    )
    live_row = svc.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed.publication_id,
        expected_revision=next_claim.expected_revision,
        result=rb_live,
        now=T_NOW,
    )
    assert live_row["status"] == "LIVE"
    assert connector.write_calls == 1

    # 2. 復原過程中斷後，未逾時前不可接手；逾時後帶新 cutoff 可接手，舊寫回遭拒，且接手後再度保護在途。
    c2 = BusinessKeyPublicationConnector()
    claimed_2, row_2 = _prepare_and_claim_one(env, c2, target=TARGETS[2])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_2, connector=c2, now=T_CLAIM,
    )
    c2.advance_review(TENANT, claimed_2.business_key, "LIVE_VERIFIED")
    clock["now"] = T_NOW
    crashed_recovery = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_2.publication_id,
        expected_revision=claimed_2.expected_revision,
        dispatch_stale_before=T_STALE,
        now=T_NOW,
    )
    with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
        svc.claim_reconciliation(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=claimed_2.publication_id,
            expected_revision=crashed_recovery.expected_revision,
        )
    with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
        svc.claim_reconciliation(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=claimed_2.publication_id,
            expected_revision=crashed_recovery.expected_revision,
            dispatch_stale_before=T_STALE,
            now=T_NOW,
        )
    t_takeover_stale = "2026-12-16T14:10:00+00:00"
    t_takeover_now = "2026-12-16T14:10:10+00:00"
    clock["now"] = t_takeover_now
    worker_c = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_2.publication_id,
        expected_revision=crashed_recovery.expected_revision,
        dispatch_stale_before=t_takeover_stale,
        now=t_takeover_now,
    )
    assert worker_c.expected_revision == crashed_recovery.expected_revision + 1
    assert row_2["failure_reason"] == "DISPATCH_RECOVERY_REQUIRED"
    with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
        svc.claim_reconciliation(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=claimed_2.publication_id,
            expected_revision=worker_c.expected_revision,
        )
    rb_c = svc.reconcile_publication(
        tenant_id=TENANT,
        intent=worker_c,
        reconciliation_token=None,
        connector=c2,
        now=t_takeover_now,
    )
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        svc.record_connector_result(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=claimed_2.publication_id,
            expected_revision=crashed_recovery.expected_revision,
            result=rb_c,
            now=t_takeover_now,
        )
    live_2 = svc.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_2.publication_id,
        expected_revision=worker_c.expected_revision,
        result=rb_c,
        now=t_takeover_now,
    )
    assert live_2["status"] == "LIVE"
    assert c2.write_calls == 1

    # 3. 供應商回傳與在途標記同名的 Unknown.reason_code 或無證據 Failed.code 時，正規化以免永久鎖死查核。
    c3 = BusinessKeyPublicationConnector()
    claimed_3, _ = _prepare_and_claim_one(env, c3, target=TARGETS[3])
    clock["now"] = t_takeover_now
    rec_3 = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_3.publication_id,
        expected_revision=claimed_3.expected_revision,
        dispatch_stale_before=t_takeover_stale,
        now=t_takeover_now,
    )
    norm_unknown = svc.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_3.publication_id,
        expected_revision=rec_3.expected_revision,
        result=Unknown(claimed_3.business_key, "DISPATCH_RECOVERY_REQUIRED", "ev-norm", t_takeover_now),
        now=t_takeover_now,
    )
    assert norm_unknown["status"] == "UNKNOWN"
    assert norm_unknown["failure_reason"] == "UNKNOWN_RECONCILIATION_RESULT"
    resumed_3 = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_3.publication_id,
        expected_revision=norm_unknown["revision"],
    )
    norm_failed = svc.record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_3.publication_id,
        expected_revision=resumed_3.expected_revision,
        result=Failed(
            code="RECONCILIATION_IN_FLIGHT",
            message="unverified",
            retryable=True,
            side_effect_disposition=SideEffectDisposition.NOT_APPLIED,
            evidence_refs=(),
            observed_at=t_takeover_now,
        ),
        now=t_takeover_now,
    )
    assert norm_failed["status"] == "UNKNOWN"
    assert norm_failed["failure_reason"] == "UNVERIFIED_FAILURE"
    resumed_3b = svc.claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_3.publication_id,
        expected_revision=norm_failed["revision"],
    )
    assert resumed_3b.expected_revision == norm_failed["revision"] + 1


def test_non_advancing_reconciliation_releases_inflight_marker_while_preserving_unclaimed_guard(env):
    ctx, session, repo, rows, clock, _ = env

    # 1. 復原領取（DISPATCHING -> UNKNOWN, DISPATCH_RECOVERY_REQUIRED）：四種非推進結果皆以同版 CAS 釋放在途標記，
    #    保留 UNKNOWN 與原上下文、拒絕舊版寫回，並允許新 worker 省略 cutoff 續查至 LIVE。
    c_rec = BusinessKeyPublicationConnector()
    claimed_rec, row_rec = _prepare_and_claim_one(env, c_rec, target=TARGETS[1])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_rec, connector=c_rec, now=T_CLAIM,
    )
    c_rec.advance_review(TENANT, claimed_rec.business_key, "LIVE_VERIFIED")
    clock["now"] = T_NOW
    intent = PublicationService(ctx).claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_rec.publication_id,
        expected_revision=claimed_rec.expected_revision,
        dispatch_stale_before=T_STALE,
        now=T_NOW,
    )
    assert row_rec["status"] == "UNKNOWN"
    assert row_rec["failure_reason"] == "DISPATCH_RECOVERY_REQUIRED"
    assert row_rec["reconciliation_token"] == ""
    assert row_rec["external_reference"] is None

    for case in ("stale_source_revision", "pending_sales_state", "capability_unavailable", "newer_live_exists"):
        rb = PublicationService(ctx).reconcile_publication(
            tenant_id=TENANT, intent=intent, reconciliation_token=None, connector=c_rec, now=T_NOW,
        )
        newer_id = None
        if case == "stale_source_revision":
            result = replace(rb, source_revision="1")
        elif case == "pending_sales_state":
            result = replace(rb, data={"channel": intent.channel, "observed_sales_state": "PENDING"})
        elif case == "capability_unavailable":
            result = Failed("CAPABILITY_UNAVAILABLE", "paused", False, SideEffectDisposition.NOT_APPLIED, (), T_NOW)
        else:
            newer = repo.create_publication(
                ctx.conn, tenant_id=TENANT, publication_id=str(uuid4()), service_version_id="tour-v3",
                channel=intent.channel, connector_account_id=intent.connector_account_id,
                environment=intent.environment, business_key="publication:tour-v3:rec-newer", desired_version=3,
            )
            repo.observe_publication(
                ctx.conn, tenant_id=TENANT, publication_id=newer["id"], expected_revision=newer["revision"],
                status="LIVE", submitted_version=3, observed_version=3, external_reference="new-v3-ref", observed_at=T_NOW,
                evidence_refs=("seed:new-v3-ref",),
            )
            newer_id = newer["id"]
            result = rb
        released = PublicationService(ctx).record_connector_result(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=claimed_rec.publication_id,
            expected_revision=intent.expected_revision,
            result=result,
            now=T_NOW,
        )
        if newer_id is not None:
            rows.pop((TENANT, newer_id))
        assert released["status"] == "UNKNOWN"
        assert released["failure_reason"] is None
        assert released["reconciliation_token"] == ""
        assert released["external_reference"] is None
        assert released["revision"] == intent.expected_revision + 1
        with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
            PublicationService(ctx).record_connector_result(
                ctx.conn,
                tenant_id=TENANT,
                publication_id=claimed_rec.publication_id,
                expected_revision=intent.expected_revision,
                result=result,
                now=T_NOW,
            )
        intent = PublicationService(ctx).claim_reconciliation(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=claimed_rec.publication_id,
            expected_revision=released["revision"],
        )
        assert row_rec["failure_reason"] == "RECONCILIATION_IN_FLIGHT"

    rb_final = PublicationService(ctx).reconcile_publication(
        tenant_id=TENANT, intent=intent, reconciliation_token=None, connector=c_rec, now=T_NOW,
    )
    live_rec = PublicationService(ctx).record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_rec.publication_id,
        expected_revision=intent.expected_revision,
        result=rb_final,
        now=T_NOW,
    )
    assert live_rec["status"] == "LIVE"
    assert c_rec.write_calls == 1

    # 2. 一般領取（PENDING, RECONCILIATION_IN_FLIGHT）：五種非推進結果皆釋放在途標記，
    #    保留 PENDING、original external_reference、reconciliation_token 與 submitted_version。
    c_gen = BusinessKeyPublicationConnector()
    claimed_gen, row_gen = _prepare_and_claim_one(env, c_gen, target=TARGETS[2])
    pending_res = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_gen, connector=c_gen, now=T_CLAIM,
    )
    pending_row = PublicationService(ctx).record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_gen.publication_id,
        expected_revision=claimed_gen.expected_revision,
        result=pending_res,
        now=T_CLAIM,
    )
    assert pending_row["status"] == "PENDING"
    orig_ref = pending_row["external_reference"]
    orig_tok = pending_row["reconciliation_token"]
    orig_sub = pending_row["submitted_version"]
    c_gen.advance_review(TENANT, claimed_gen.business_key, "LIVE_VERIFIED")
    gen_intent = PublicationService(ctx).claim_reconciliation(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=pending_row["id"],
        expected_revision=pending_row["revision"],
    )
    assert row_gen["failure_reason"] == "RECONCILIATION_IN_FLIGHT"

    for case in ("stale_source_revision", "pending_sales_state", "capability_unavailable", "guard_rejected", "newer_live_exists"):
        newer_id = None
        if case == "capability_unavailable":
            prev_reads = c_gen.read_calls
            prev_reconciles = c_gen.reconcile_calls
            c_gen.configure("publication.read", health=OperationalAvailability.UNAVAILABLE)
            try:
                result = PublicationService(ctx).reconcile_publication(
                    tenant_id=TENANT, intent=gen_intent, reconciliation_token=orig_tok, connector=c_gen, now=T_NOW,
                )
            finally:
                c_gen.configure("publication.read", health=OperationalAvailability.AVAILABLE)
            assert isinstance(result, Failed)
            assert result.code == "CAPABILITY_UNAVAILABLE"
            assert c_gen.read_calls == prev_reads
            assert c_gen.reconcile_calls == prev_reconciles
        else:
            rb = PublicationService(ctx).reconcile_publication(
                tenant_id=TENANT, intent=gen_intent, reconciliation_token=orig_tok, connector=c_gen, now=T_NOW,
            )
            if case == "stale_source_revision":
                result = replace(rb, source_revision="1")
            elif case == "pending_sales_state":
                result = replace(rb, data={"channel": gen_intent.channel, "observed_sales_state": "PENDING"})
            elif case == "guard_rejected":
                result = Failed("PUBLICATION_GUARD_REJECTED", "blocked", False, SideEffectDisposition.NOT_APPLIED, (), T_NOW)
            else:
                newer = repo.create_publication(
                    ctx.conn, tenant_id=TENANT, publication_id=str(uuid4()), service_version_id="tour-v3",
                    channel=gen_intent.channel, connector_account_id=gen_intent.connector_account_id,
                    environment=gen_intent.environment, business_key="publication:tour-v3:gen-newer", desired_version=3,
                )
                repo.observe_publication(
                    ctx.conn, tenant_id=TENANT, publication_id=newer["id"], expected_revision=newer["revision"],
                    status="LIVE", submitted_version=3, observed_version=3, external_reference="new-v3-gen", observed_at=T_NOW,
                    evidence_refs=("seed:new-v3-gen",),
                )
                newer_id = newer["id"]
                result = rb
        released = PublicationService(ctx).record_connector_result(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=pending_row["id"],
            expected_revision=gen_intent.expected_revision,
            result=result,
            now=T_NOW,
        )
        if newer_id is not None:
            rows.pop((TENANT, newer_id))
        assert released["status"] == "PENDING"
        assert released["failure_reason"] is None
        assert released["external_reference"] == orig_ref
        assert released["reconciliation_token"] == orig_tok
        assert released["submitted_version"] == orig_sub
        assert released["revision"] == gen_intent.expected_revision + 1
        with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
            PublicationService(ctx).record_connector_result(
                ctx.conn,
                tenant_id=TENANT,
                publication_id=pending_row["id"],
                expected_revision=gen_intent.expected_revision,
                result=result,
                now=T_NOW,
            )
        gen_intent = PublicationService(ctx).claim_reconciliation(
            ctx.conn,
            tenant_id=TENANT,
            publication_id=pending_row["id"],
            expected_revision=released["revision"],
        )

    rb_gen_live = PublicationService(ctx).reconcile_publication(
        tenant_id=TENANT, intent=gen_intent, reconciliation_token=orig_tok, connector=c_gen, now=T_NOW,
    )
    live_gen = PublicationService(ctx).record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=pending_row["id"],
        expected_revision=gen_intent.expected_revision,
        result=rb_gen_live,
        now=T_NOW,
    )
    assert live_gen["status"] == "LIVE"
    assert c_gen.write_calls == 1

    # 3. 未領取的 PENDING / UNKNOWN 收到晚到非推進事件：維持原狀與版號，不觸發 observe_publication。
    c_unclaimed = BusinessKeyPublicationConnector()
    claimed_u, _ = _prepare_and_claim_one(env, c_unclaimed, target=TARGETS[3])
    u_pending_res = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_u, connector=c_unclaimed, now=T_CLAIM,
    )
    u_pending = PublicationService(ctx).record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_u.publication_id,
        expected_revision=claimed_u.expected_revision,
        result=u_pending_res,
        now=T_CLAIM,
    )
    assert u_pending["failure_reason"] is None

    c_u2 = BusinessKeyPublicationConnector()
    claimed_u2, _ = _prepare_and_claim_one(env, c_u2, target=TARGETS[4])
    u_unknown = PublicationService(ctx).record_connector_result(
        ctx.conn,
        tenant_id=TENANT,
        publication_id=claimed_u2.publication_id,
        expected_revision=claimed_u2.expected_revision,
        result=Unknown(claimed_u2.business_key, "NETWORK_TIMEOUT", "ev-u", T_CLAIM),
        now=T_CLAIM,
    )
    assert u_unknown["status"] == "UNKNOWN"
    assert u_unknown["failure_reason"] == "NETWORK_TIMEOUT"

    newer_u = repo.create_publication(
        ctx.conn, tenant_id=TENANT, publication_id=str(uuid4()), service_version_id="tour-v3",
        channel=TARGETS[3]["channel"], connector_account_id=TARGETS[3]["connector_account_id"],
        environment=TARGETS[3]["environment"], business_key="publication:tour-v3:unclaimed", desired_version=3,
    )
    repo.observe_publication(
        ctx.conn, tenant_id=TENANT, publication_id=newer_u["id"], expected_revision=newer_u["revision"],
        status="LIVE", submitted_version=3, observed_version=3, external_reference="new-v3-u", observed_at=T_NOW,
        evidence_refs=("seed:new-v3-u",),
    )
    late_events = [
        Succeeded(u_pending["external_reference"], {"channel": u_pending["channel"], "observed_sales_state": "LIVE_VERIFIED"}, ("ev-1",), T_NOW, source_revision="1"),
        Succeeded(u_pending["external_reference"], {"channel": u_pending["channel"], "observed_sales_state": "PENDING"}, ("ev-2",), T_NOW, source_revision="2"),
        Failed("CAPABILITY_UNAVAILABLE", "paused", False, SideEffectDisposition.NOT_APPLIED, (), T_NOW),
        Succeeded(u_pending["external_reference"], {"channel": u_pending["channel"], "observed_sales_state": "LIVE_VERIFIED"}, ("ev-3",), T_NOW, source_revision="2"),
    ]
    for base_row in (u_pending, u_unknown):
        repo.observe_publication.reset_mock()
        for evt in late_events:
            res_evt = (
                replace(evt, external_reference="ota-ref-u2")
                if isinstance(evt, Succeeded) and base_row is u_unknown
                else evt
            )
            unchanged = PublicationService(ctx).record_connector_result(
                ctx.conn,
                tenant_id=TENANT,
                publication_id=base_row["id"],
                expected_revision=base_row["revision"],
                result=res_evt,
                now=T_NOW,
            )
            assert unchanged == base_row
        repo.observe_publication.assert_not_called()


def test_pending_local_read_unavailable_preserves_pending_and_resumes_while_real_unknown_transitions(env):
    ctx, session, repo, rows, clock, _ = env

    # 1. 已受理 PENDING 經正式 reconcile_publication(token=orig_tok) 遇四維能力拒絕或誤標 WRITE：
    #    不得降為 UNKNOWN，保留原 reference/token/submitted_version 並 CAS 釋放在途標記；恢復能力後可續查轉 LIVE。
    mutations = [
        lambda c: c.configure("publication.read", health=OperationalAvailability.UNAVAILABLE),
        lambda c: c.configure("publication.read", authorization=AuthorizationState.EXPIRED),
        lambda c: c.configure("publication.read", consent=MerchantConsentState.WITHDRAWN),
        lambda c: c.configure("publication.read", support=SupportLevel.UNSUPPORTED),
        lambda c: setattr(c, "_capabilities", {
            **c._capabilities,
            "publication.read": replace(c._capabilities["publication.read"], side_effect=SideEffect.WRITE),
        }),
    ]
    for idx, mutate in enumerate(mutations):
        c = BusinessKeyPublicationConnector()
        orig_read_cap = c._capabilities["publication.read"]
        claimed, _ = _prepare_and_claim_one(env, c, target=TARGETS[idx % len(TARGETS)])
        disp = PublicationService().dispatch_publication(
            session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed, connector=c, now=T_CLAIM,
        )
        p_row = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=claimed.expected_revision, result=disp, now=T_CLAIM,
        )
        assert p_row["status"] == "PENDING"
        orig_ref = p_row["external_reference"]
        orig_tok = p_row["reconciliation_token"]
        orig_sub = p_row["submitted_version"]

        clock["now"] = T_NOW
        rec = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=p_row["id"], expected_revision=p_row["revision"],
        )
        mutate(c)
        rb = PublicationService(ctx).reconcile_publication(
            tenant_id=TENANT, intent=rec, reconciliation_token=orig_tok, connector=c, now=T_NOW,
        )
        assert isinstance(rb, Failed)
        assert rb.code == "CAPABILITY_UNAVAILABLE"
        assert rb.side_effect_disposition is SideEffectDisposition.NOT_APPLIED
        assert c.read_calls == 0
        assert c.reconcile_calls == 0
        assert c.write_calls == 1

        saved = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=p_row["id"],
            expected_revision=rec.expected_revision, result=rb, now=T_NOW,
        )
        assert saved["status"] == "PENDING"
        assert saved["failure_reason"] is None
        assert saved["external_reference"] == orig_ref
        assert saved["reconciliation_token"] == orig_tok
        assert saved["submitted_version"] == orig_sub
        assert saved["revision"] == rec.expected_revision + 1
        with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
            PublicationService(ctx).record_connector_result(
                ctx.conn, tenant_id=TENANT, publication_id=p_row["id"],
                expected_revision=rec.expected_revision, result=rb, now=T_NOW,
            )

        # 恢復能力後新 worker 省略 cutoff 續查並轉 LIVE。
        c._capabilities = {**c._capabilities, "publication.read": orig_read_cap}
        c.advance_review(TENANT, claimed.business_key, "LIVE_VERIFIED")
        resumed = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=p_row["id"], expected_revision=saved["revision"],
        )
        rb_live = PublicationService(ctx).reconcile_publication(
            tenant_id=TENANT, intent=resumed, reconciliation_token=orig_tok, connector=c, now=T_NOW,
        )
        live = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=p_row["id"],
            expected_revision=resumed.expected_revision, result=rb_live, now=T_NOW,
        )
        assert live["status"] == "LIVE"
        assert c.write_calls == 1

    # 2. 防禦護欄：已受理 PENDING 若收到本地拒查 Unknown（無 token 路徑），亦不得降為 UNKNOWN；
    #    未領取列維持原狀不寫庫。
    c_def = BusinessKeyPublicationConnector()
    claimed_d, _ = _prepare_and_claim_one(env, c_def, target=TARGETS[1])
    disp_d = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_d, connector=c_def, now=T_CLAIM,
    )
    p_def = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_d.publication_id,
        expected_revision=claimed_d.expected_revision, result=disp_d, now=T_CLAIM,
    )
    c_def.configure("publication.read", health=OperationalAvailability.UNAVAILABLE)
    rec_d = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=p_def["id"], expected_revision=p_def["revision"],
    )
    local_unk = PublicationService(ctx).reconcile_publication(
        tenant_id=TENANT, intent=rec_d, reconciliation_token=None, connector=c_def, now=T_NOW,
    )
    assert isinstance(local_unk, Unknown)
    assert local_unk.dispatch_evidence_ref.startswith("publication:lookup-unavailable:")
    rel_d = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=p_def["id"],
        expected_revision=rec_d.expected_revision, result=local_unk, now=T_NOW,
    )
    assert rel_d["status"] == "PENDING"
    assert rel_d["failure_reason"] is None
    assert rel_d["external_reference"] == p_def["external_reference"]
    assert rel_d["reconciliation_token"] == p_def["reconciliation_token"]
    assert rel_d["revision"] == rec_d.expected_revision + 1
    repo.observe_publication.reset_mock()
    unchanged_d = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=p_def["id"],
        expected_revision=rel_d["revision"], result=local_unk, now=T_NOW,
    )
    assert unchanged_d == rel_d
    repo.observe_publication.assert_not_called()

    # 3. 真正供應端 Unknown：PENDING 仍須轉 UNKNOWN 並保留原 reference/token 與原因。
    real_unk = Unknown(p_def["reconciliation_token"], "UPSTREAM_503", "ota:503", T_NOW)
    rec_d2 = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=p_def["id"], expected_revision=rel_d["revision"],
    )
    unk_saved = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=p_def["id"],
        expected_revision=rec_d2.expected_revision, result=real_unk, now=T_NOW,
    )
    assert unk_saved["status"] == "UNKNOWN"
    assert unk_saved["failure_reason"] == "UPSTREAM_503"
    assert unk_saved["external_reference"] == p_def["external_reference"]
    assert unk_saved["reconciliation_token"] == p_def["reconciliation_token"]
    c_def.configure("publication.read", health=OperationalAvailability.AVAILABLE)
    c_def.advance_review(TENANT, claimed_d.business_key, "LIVE_VERIFIED")
    rec_d3 = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=p_def["id"], expected_revision=unk_saved["revision"],
    )
    rb_d3 = PublicationService(ctx).reconcile_publication(
        tenant_id=TENANT, intent=rec_d3, reconciliation_token=unk_saved["reconciliation_token"], connector=c_def, now=T_NOW,
    )
    live_d3 = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=p_def["id"],
        expected_revision=rec_d3.expected_revision, result=rb_d3, now=T_NOW,
    )
    assert live_d3["status"] == "LIVE"
    assert c_def.write_calls == 1

    # 4. 具 provider token 之 UNKNOWN 遇本地讀取停用：保持 UNKNOWN 與原 token，CAS 釋放標記，恢復後可續查轉 LIVE。
    c_unk = BusinessKeyPublicationConnector()
    claimed_u, _ = _prepare_and_claim_one(env, c_unk, target=TARGETS[2])
    lost_res = PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_u,
        connector=c_unk, now=T_CLAIM, simulate_response_lost=True,
    )
    assert isinstance(lost_res, Unknown)
    u_row = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_u.publication_id,
        expected_revision=claimed_u.expected_revision, result=lost_res, now=T_CLAIM,
    )
    assert u_row["status"] == "UNKNOWN"
    u_tok = u_row["reconciliation_token"]
    assert u_tok and u_tok != claimed_u.business_key
    c_unk.configure("publication.read", health=OperationalAvailability.UNAVAILABLE)
    rec_u = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=u_row["id"], expected_revision=u_row["revision"],
    )
    rb_u = PublicationService(ctx).reconcile_publication(
        tenant_id=TENANT, intent=rec_u, reconciliation_token=u_tok, connector=c_unk, now=T_NOW,
    )
    assert isinstance(rb_u, Failed)
    assert rb_u.code == "CAPABILITY_UNAVAILABLE"
    rel_u = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=u_row["id"],
        expected_revision=rec_u.expected_revision, result=rb_u, now=T_NOW,
    )
    assert rel_u["status"] == "UNKNOWN"
    assert rel_u["failure_reason"] is None
    assert rel_u["reconciliation_token"] == u_tok
    c_unk.configure("publication.read", health=OperationalAvailability.AVAILABLE)
    c_unk.advance_review(TENANT, claimed_u.business_key, "LIVE_VERIFIED")
    rec_u2 = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=u_row["id"], expected_revision=rel_u["revision"],
    )
    rb_u2 = PublicationService(ctx).reconcile_publication(
        tenant_id=TENANT, intent=rec_u2, reconciliation_token=u_tok, connector=c_unk, now=T_NOW,
    )
    live_u2 = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=u_row["id"],
        expected_revision=rec_u2.expected_revision, result=rb_u2, now=T_NOW,
    )
    assert live_u2["status"] == "LIVE"
    assert c_unk.write_calls == 1

    # 5. 無 token 復原（DISPATCHING -> UNKNOWN）遇本地讀取停用仍保留 UNKNOWN 與空字串 token 及 CAPABILITY_UNAVAILABLE 原因。
    c_notok = BusinessKeyPublicationConnector()
    claimed_nt, _ = _prepare_and_claim_one(env, c_notok, target=TARGETS[3])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed_nt, connector=c_notok, now=T_CLAIM,
    )
    c_notok.configure("publication.read", health=OperationalAvailability.UNAVAILABLE)
    clock["now"] = T_NOW
    rec_nt = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_nt.publication_id,
        expected_revision=claimed_nt.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    rb_nt = PublicationService(ctx).reconcile_publication(
        tenant_id=TENANT, intent=rec_nt, reconciliation_token=None, connector=c_notok, now=T_NOW,
    )
    assert isinstance(rb_nt, Unknown)
    assert rb_nt.reason_code.startswith("CAPABILITY_UNAVAILABLE:")
    saved_nt = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed_nt.publication_id,
        expected_revision=rec_nt.expected_revision, result=rb_nt, now=T_NOW,
    )
    assert saved_nt["status"] == "UNKNOWN"
    assert saved_nt["reconciliation_token"] == ""
    assert saved_nt["failure_reason"].startswith("CAPABILITY_UNAVAILABLE:")
    assert c_notok.write_calls == 1
    assert c_notok.read_calls == 0


def test_same_transaction_cutoff_rejected_and_valid_cutoff_cannot_be_reused_to_preempt(env):
    ctx, session, _, rows, clock, _ = env
    orig_exec = ctx.conn.execute.side_effect
    tx_ts = datetime.fromisoformat(T_NOW)
    same_tx_clock = "2026-12-16T14:05:11+00:00"
    later_same_tx_clock = "2026-12-16T14:05:12+00:00"

    def _exec(sql, params=()):
        if "transaction_timestamp()" in sql:
            r = Mock()
            r.fetchone.return_value = (tx_ts,)
            return r
        return orig_exec(sql, params)

    ctx.conn.execute.side_effect = _exec

    c = BusinessKeyPublicationConnector()
    claimed, row = _prepare_and_claim_one(env, c, target=TARGETS[1])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed, connector=c, now=T_CLAIM,
    )
    clock["now"] = T_NOW

    # 1. 同交易 cutoff == now() 或取自同交易較晚的 clock_timestamp() 一律拒絕。
    for bad_cutoff, bad_now in (
        (T_NOW, T_NOW),
        (same_tx_clock, None),
        (same_tx_clock, later_same_tx_clock),
    ):
        with pytest.raises(PublicationError, match="DISPATCH_STALE_BEFORE_INVALID"):
            PublicationService(ctx).claim_reconciliation(
                ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
                expected_revision=claimed.expected_revision,
                dispatch_stale_before=bad_cutoff, now=bad_now,
            )
    assert row["status"] == "DISPATCHING"
    assert row["revision"] == claimed.expected_revision

    # 2. 合法 cutoff < now() 領取後 updated_at == now() > cutoff，跨連線重用同 cutoff 不得搶占。
    worker_a = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    assert row["updated_at"] == tx_ts
    assert row["updated_at"] > datetime.fromisoformat(T_STALE)
    with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
        PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=worker_a.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
        )

    # 3. 合法逾時接手（new_cutoff >= updated_at 且 < new_now）成功推進版號。
    t_takeover_now = "2026-12-16T14:05:20+00:00"
    tx_ts = datetime.fromisoformat(t_takeover_now)
    clock["now"] = t_takeover_now
    worker_c = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=worker_a.expected_revision, dispatch_stale_before=T_NOW, now=t_takeover_now,
    )
    assert worker_c.expected_revision == worker_a.expected_revision + 1
    assert row["updated_at"] == tx_ts
    assert row["updated_at"] > datetime.fromisoformat(T_NOW)


def test_live_transition_persists_distinct_evidence_refs_and_rejects_stale_or_invalid_writes(env, monkeypatch):
    """回歸 Codex 067af0b 退修（Probe 9）：TX2 必須持久區分並保存查核證據，且拒絕無效或舊版污染。"""
    import json
    from unittest.mock import patch

    # 1. 模擬 repository 邊界直接重現 Probe 9：同 external_reference、同時間、同來源版本，
    #    僅 evidence_refs 不同時，傳給 observe_publication 之參數必須保留各自原引用。
    probe_row = {
        "tenant_id": "tenant-a",
        "id": "pub-probe",
        "service_version_id": "sv-2",
        "channel": "ota-1",
        "connector_account_id": "account-ota-1",
        "environment": "MOCK",
        "business_key": "publication:v2:ota-1",
        "desired_version": 2,
        "submitted_version": 2,
        "observed_version": None,
        "status": "UNKNOWN",
        "external_reference": None,
        "reconciliation_token": "",
        "observed_at": None,
        "failure_reason": "DISPATCH_RECOVERY_REQUIRED",
        "revision": 3,
    }
    captured = []

    def _capture_observe(_conn, **kwargs):
        captured.append(dict(kwargs))
        return dict(probe_row, status=kwargs["status"], revision=4, evidence_refs=kwargs.get("evidence_refs"))

    svc = PublicationService()
    for refs in (("proof-A",), ("proof-B",)):
        res = Succeeded(
            external_reference="ota-123",
            data={"channel": "ota-1", "observed_sales_state": "LIVE_VERIFIED"},
            evidence_refs=refs,
            observed_at=T_NOW,
            source_revision="2",
        )
        with (
            patch("services.publication.service.publications.get_publication", return_value=dict(probe_row)),
            patch("services.publication.service.publications.has_newer_live_publication", return_value=False),
            patch("services.publication.service.publications.observe_publication", side_effect=_capture_observe),
        ):
            out = svc.record_connector_result(
                None, tenant_id="tenant-a", publication_id="pub-probe",
                expected_revision=3, result=res, now=T_NOW,
            )
            assert out["evidence_refs"] == refs
    assert captured[0] != captured[1]
    assert captured[0]["evidence_refs"] == ("proof-A",)
    assert captured[1]["evidence_refs"] == ("proof-B",)

    # 2. 直呼正式 publication_repository.observe_publication 與 list_publication_evidence（SQL 記錄 fake conn）：
    #    - 缺少／非法 evidence_refs 在任何 SQL 執行前即拋 ValueError；
    #    - CAS 未命中（返回 None）不得寫入 outbox_event；
    #    - CAS 命中時必須先 UPDATE channel_publication（含終態防護），再 INSERT INTO outbox_event。
    class _SqlConn:
        def __init__(self, update_row=None, select_rows=None):
            self.calls = []
            self.update_row = update_row
            self.select_rows = select_rows or []

        def execute(self, sql, params=()):
            self.calls.append((sql, params))
            r = Mock()
            if sql.lstrip().startswith("UPDATE channel_publication"):
                r.fetchone.return_value = self.update_row
            elif sql.lstrip().startswith("SELECT "):
                r.fetchall.return_value = self.select_rows
            else:
                r.fetchone.return_value = None
            return r

    for bad_refs in (None, (), ("   ",), "bare-str", [123]):
        bad_conn = _SqlConn()
        with pytest.raises(ValueError, match="EVIDENCE_REFS"):
            publication_repository.observe_publication(
                bad_conn, tenant_id="tenant-a", publication_id="pub-probe",
                expected_revision=3, status="LIVE", submitted_version=2,
                observed_version=2, external_reference="ota-123",
                observed_at=T_NOW, evidence_refs=bad_refs,
            )
        assert bad_conn.calls == []

    miss_conn = _SqlConn(update_row=None)
    assert publication_repository.observe_publication(
        miss_conn, tenant_id="tenant-a", publication_id="pub-probe",
        expected_revision=3, status="LIVE", submitted_version=2,
        observed_version=2, external_reference="ota-123",
        observed_at=T_NOW, evidence_refs=("proof-miss",),
    ) is None
    assert len(miss_conn.calls) == 1
    assert "UPDATE channel_publication" in miss_conn.calls[0][0]
    assert "status NOT IN ('LIVE','BLOCKED','FAILED')" in miss_conn.calls[0][0]

    updated_tuple = (
        "tenant-a", "pub-probe", "sv-2", "ota-1", "account-ota-1", "MOCK",
        "publication:v2:ota-1", 2, 2, 2, "LIVE", "ota-123", "", T_NOW, None, 4, T0, T_NOW,
    )
    ok_conn = _SqlConn(update_row=updated_tuple)
    saved_repo = publication_repository.observe_publication(
        ok_conn, tenant_id="tenant-a", publication_id="pub-probe",
        expected_revision=3, status="LIVE", submitted_version=2,
        observed_version=2, external_reference="ota-123",
        observed_at=T_NOW, evidence_refs=("proof-A", " proof-opaque "),
    )
    assert saved_repo["evidence_refs"] == ("proof-A", " proof-opaque ")
    assert len(ok_conn.calls) == 2
    assert ok_conn.calls[0][0].lstrip().startswith("UPDATE channel_publication")
    insert_sql, insert_params = ok_conn.calls[1]
    assert insert_sql.lstrip().startswith("INSERT INTO outbox_event")
    assert insert_params[0] == "tenant-a"
    assert insert_params[2] == publication_repository.PUBLICATION_EVIDENCE_AGGREGATE_TYPE
    assert insert_params[3] == "pub-probe"
    assert insert_params[4] == 4
    assert insert_params[5] == publication_repository.PUBLICATION_EVIDENCE_EVENT_TYPE
    assert insert_params[8] == "sv-2"
    assert insert_params[9] == 4
    payload = json.loads(insert_params[10])
    assert payload["tenant_id"] == "tenant-a"
    assert payload["publication_id"] == "pub-probe"
    assert payload["business_key"] == "publication:v2:ota-1"
    assert payload["desired_version"] == 2
    assert payload["observed_version"] == 2
    assert payload["source_revision"] == "2"
    assert payload["external_reference"] == "ota-123"
    assert payload["publication_revision"] == 4
    assert payload["evidence_refs"] == ["proof-A", " proof-opaque "]

    read_conn = _SqlConn(select_rows=[(
        "tenant-a", insert_params[1], "pub-probe", 4,
        publication_repository.PUBLICATION_EVIDENCE_EVENT_TYPE,
        publication_repository.PUBLICATION_EVIDENCE_SCHEMA_VERSION,
        "sv-2", 4, payload, T_NOW, T_NOW,
    )])
    listed = publication_repository.list_publication_evidence(
        read_conn, tenant_id="tenant-a", publication_id="pub-probe",
    )
    assert len(listed) == 1
    assert listed[0]["evidence_refs"] == ("proof-A", " proof-opaque ")
    assert listed[0]["publication_revision"] == 4
    assert listed[0]["source_revision"] == "2"

    # 3. 完整服務流程：非 LIVE_VERIFIED／source_revision 不符／舊版寫回／轉 LIVE 後晚到事件／跨租戶讀取皆不得污染證據。
    ctx, session, repo, rows, clock, _ = env
    c = BusinessKeyPublicationConnector()
    claimed, row = _prepare_and_claim_one(env, c, target=TARGETS[1])
    PublicationService().dispatch_publication(
        session=session, scope=ctx.scope, tenant_id=TENANT, intent=claimed, connector=c, now=T_CLAIM,
    )
    c.advance_review(TENANT, claimed.business_key, "LIVE_VERIFIED")
    clock["now"] = T_NOW
    rec_intent = PublicationService(ctx).claim_reconciliation(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=claimed.expected_revision, dispatch_stale_before=T_STALE, now=T_NOW,
    )
    # 來源版本不符與非 LIVE_VERIFIED 皆不得留下 LIVE 證據。
    for bad_res in (
        Succeeded("ota-123", {"channel": rec_intent.channel, "observed_sales_state": "LIVE_VERIFIED"}, ("proof-wrong-ver",), T_NOW, source_revision="1"),
        Succeeded("ota-123", {"channel": rec_intent.channel, "observed_sales_state": "PENDING"}, ("proof-pending",), T_NOW, source_revision="2"),
    ):
        kept = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=rec_intent.expected_revision, result=bad_res, now=T_NOW,
        )
        assert kept["status"] == "UNKNOWN"
        assert PublicationService(ctx).list_publication_evidence(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        ) == []
        rec_intent = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=kept["revision"],
        )

    winner = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=rec_intent.expected_revision,
        result=Succeeded("ota-123", {"channel": rec_intent.channel, "observed_sales_state": "LIVE_VERIFIED"}, ("proof-A",), T_NOW, source_revision="2"),
        now=T_NOW,
    )
    assert winner["status"] == "LIVE"
    assert winner["evidence_refs"] == ("proof-A",)

    # 舊版寫回、同版晚到覆寫與直呼 repository 皆不得污染證據。
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
            expected_revision=rec_intent.expected_revision,
            result=Succeeded("ota-123", {"channel": rec_intent.channel, "observed_sales_state": "LIVE_VERIFIED"}, ("proof-B",), T_NOW, source_revision="2"),
            now=T_NOW,
        )
    late_noop = PublicationService(ctx).record_connector_result(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=winner["revision"],
        result=Succeeded("ota-123", {"channel": rec_intent.channel, "observed_sales_state": "LIVE_VERIFIED"}, ("proof-C",), T_NOW, source_revision="2"),
        now=T_NOW,
    )
    assert late_noop["status"] == "LIVE"
    assert repo.observe_publication(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
        expected_revision=winner["revision"], status="LIVE",
        submitted_version=2, observed_version=2, external_reference="ota-123",
        observed_at=T_NOW, evidence_refs=("proof-D",),
    ) is None

    ev_after = PublicationService(ctx).list_publication_evidence(
        ctx.conn, tenant_id=TENANT, publication_id=claimed.publication_id,
    )
    assert len(ev_after) == 1
    assert ev_after[0]["evidence_refs"] == ("proof-A",)
    assert ev_after[0]["publication_revision"] == winner["revision"]
    with pytest.raises(PublicationError, match="PUBLICATION_TENANT_MISMATCH"):
        PublicationService(ctx).list_publication_evidence(
            ctx.conn, tenant_id="   ", publication_id=claimed.publication_id,
        )
    assert PublicationService(ctx).list_publication_evidence(
        ctx.conn, tenant_id="other-tenant", publication_id=claimed.publication_id,
    ) == []
