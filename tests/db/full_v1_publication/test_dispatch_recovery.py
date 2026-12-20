"""隔離 PostgreSQL 驗證發布領取後中斷的原操作查核與雙連線並發保護。

使用正式 0007/0008/0014 migration、RLS、StoreSession 與 production repository 路徑，
僅外部渠道 SDK 以合成 BusinessKeyPublicationConnector 模擬。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from psycopg.pq import TransactionStatus

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import (
    Failed,
    LookupSupport,
    OperationalAvailability,
    Pending,
    SideEffectDisposition,
    Succeeded,
    Unknown,
)
from db.repository import db as repo_db, full_v1, publication_repository
from services.organization.context import StoreSession
from services.publication.service import DispatchIntent, PublicationError, PublicationService
from tests.db.full_v1_source_context.test_context import install, stores  # noqa: F401
from tests.db.test_insight_workflow import _approval
from tests.db.test_publication_workflow import _approve_prepared, _draft
from tests.full_v1.publication.test_dispatch_recovery import BusinessKeyPublicationConnector


def _setup_claimed_publication(conn, session, store, *, channels=None, service_id=None, version=2):
    tenant, work = store["store"], store["work"]
    scope = session.switch(tenant)
    service_id = service_id or str(uuid4())
    channels = channels or ["ota-1"]
    targets = [
        {"channel": ch, "connector_account_id": f"account-{ch}", "environment": "MOCK"}
        for ch in channels
    ]
    connectors = {(t["channel"], t["connector_account_id"], t["environment"]): BusinessKeyPublicationConnector() for t in targets}

    with session.command(scope) as ctx:
        content = _draft(ctx, store, service_id, channels, f"v{version}")
        approval_id, now = _approval(
            ctx.conn,
            tenant,
            work,
            service_id,
            version,
            content,
            [(t["channel"], t["connector_account_id"]) for t in targets],
        )
        svc = PublicationService(ctx)
        version_id = svc.create_approved_version(
            ctx.conn,
            tenant_id=tenant,
            service_id=service_id,
            version=version,
            content=content,
            approval_id=approval_id,
            now=now,
        )
        for target in targets:
            publication_repository.set_channel_access(
                ctx.conn, tenant_id=tenant, **target, publication_enabled=True, reason=None,
            )
        intents, blocked = svc.prepare_publications(
            ctx.conn,
            tenant_id=tenant,
            service_version_id=version_id,
            service_version=version,
            targets=targets,
            now=now,
            connectors=connectors,
        )
        assert not blocked and len(intents) == len(channels)
        _approve_prepared(ctx, content)

    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        claimed = {
            intent.channel: svc.claim_dispatch(
                ctx.conn,
                tenant_id=tenant,
                intent=intent,
                connector=connectors[
                    (intent.channel, intent.connector_account_id, intent.environment)
                ],
                now=now,
            )
            for intent in intents
        }
    assert all(claimed.values())
    return tenant, scope, service_id, version_id, now, claimed, connectors


def test_pg_dispatch_crash_reconnect_recovers_by_business_key_without_extra_write(
    conn, app_database_url, stores
):
    session, store, other = stores
    tenant, scope, _, _, now, claimed_map, connectors = _setup_claimed_publication(conn, session, store)
    claimed = claimed_map["ota-1"]
    connector = connectors[("ota-1", "account-ota-1", "MOCK")]

    # 1. 交易外呼叫真實 dispatch_publication，模擬送出成功後於保存回應前中斷。
    assert conn.info.transaction_status == TransactionStatus.IDLE
    dispatched = PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=claimed, connector=connector, now=now,
    )
    assert isinstance(dispatched, Pending)
    assert connector.write_calls == 1
    connector.advance_review(tenant, claimed.business_key, "LIVE_VERIFIED")

    # 2. 重連全新 PostgreSQL 連線與 StoreSession。
    with repo_db.connect(app_database_url) as reconn:
        re_session = StoreSession(reconn, organization_id=session.org, actor_id=session.actor)
        re_scope = re_session.switch(tenant)
        with re_session.command(re_scope) as ctx:
            persisted = publication_repository.get_publication(
                ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            assert persisted["status"] == "DISPATCHING"
            assert persisted["reconciliation_token"] is None
            assert persisted["external_reference"] is None
            pg_now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
            too_early = (persisted["updated_at"] - timedelta(seconds=10)).isoformat()
            future = (pg_now + timedelta(hours=1)).isoformat()

            fresh = PublicationService(ctx)
            with pytest.raises(PublicationError, match="DISPATCH_IN_FLIGHT"):
                fresh.claim_reconciliation(
                    ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=persisted["revision"],
                )
            with pytest.raises(PublicationError, match="DISPATCH_IN_FLIGHT"):
                fresh.claim_reconciliation(
                    ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=persisted["revision"], dispatch_stale_before=too_early,
                    now=pg_now.isoformat(),
                )
            for bad_cutoff in (future, pg_now.isoformat()):
                with pytest.raises(PublicationError, match="DISPATCH_STALE_BEFORE_INVALID"):
                    fresh.claim_reconciliation(
                        ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
                        expected_revision=persisted["revision"], dispatch_stale_before=bad_cutoff,
                        now=pg_now.isoformat(),
                    )
            # 即使省略 service 層 now，PostgreSQL SQL（< now()）與 service 皆必須拒絕未來／同交易截止時間。
            assert publication_repository.claim_publication_reconciliation(
                ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=persisted["revision"], dispatch_stale_before=future,
            ) is None
            with pytest.raises(PublicationError, match="DISPATCH_STALE_BEFORE_INVALID"):
                fresh.claim_reconciliation(
                    ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=persisted["revision"], dispatch_stale_before=future,
                )

        # 跨租戶 RLS 隔離：另一據點看不到且無法領取。
        other_scope = re_session.switch(other["store"])
        with re_session.command(other_scope) as other_ctx:
            with pytest.raises(PublicationError, match="PUBLICATION_NOT_FOUND"):
                PublicationService(other_ctx).claim_reconciliation(
                    other_ctx.conn, tenant_id=other["store"], publication_id=claimed.publication_id,
                    expected_revision=persisted["revision"],
                )

        # 等待過期截止並取得同一筆業務鍵的查核權。
        time.sleep(0.05)
        with re_session.command(re_session.switch(tenant)) as ctx:
            stale_cutoff = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
        time.sleep(0.02)

        re_scope = re_session.switch(tenant)
        with re_session.command(re_scope) as ctx:
            fresh = PublicationService(ctx)
            rec_now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            rec_intent = fresh.claim_reconciliation(
                ctx.conn,
                tenant_id=tenant,
                publication_id=claimed.publication_id,
                expected_revision=claimed.expected_revision,
                dispatch_stale_before=stale_cutoff.isoformat(),
                now=rec_now,
            )
            assert rec_intent.business_key == claimed.business_key
            assert rec_intent.expected_revision == claimed.expected_revision + 1
            assert rec_intent.purpose == "RECONCILIATION"
            assert rec_intent.tenant_id == tenant
            claimed_row = publication_repository.get_publication(
                ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            assert claimed_row["status"] == "UNKNOWN"
            assert claimed_row["reconciliation_token"] == ""
            assert claimed_row["failure_reason"] == "DISPATCH_RECOVERY_REQUIRED"

        # 重連後誤將復原 intent 或偽造 DISPATCH intent 傳入 dispatch_publication，必須拒絕且不增加寫入。
        misdispatch = PublicationService().dispatch_publication(
            session=re_session, scope=re_scope, tenant_id=tenant, intent=rec_intent, connector=connector, now=rec_now,
        )
        assert isinstance(misdispatch, Failed)
        assert misdispatch.code == "PUBLICATION_GUARD_REJECTED"
        assert misdispatch.message == "RECONCILIATION_INTENT_CANNOT_DISPATCH"
        assert misdispatch.side_effect_disposition is SideEffectDisposition.NOT_APPLIED
        forged_intent = DispatchIntent(
            rec_intent.publication_id,
            rec_intent.channel,
            rec_intent.connector_account_id,
            rec_intent.environment,
            rec_intent.business_key,
            rec_intent.service_version,
            rec_intent.expected_revision,
            tenant_id=tenant,
        )
        forged_dispatch = PublicationService().dispatch_publication(
            session=re_session, scope=re_scope, tenant_id=tenant, intent=forged_intent, connector=connector, now=rec_now,
        )
        assert isinstance(forged_dispatch, Failed)
        assert forged_dispatch.code == "PUBLICATION_GUARD_REJECTED"
        assert forged_dispatch.message == "PUBLICATION_VERSION_CONFLICT"
        assert connector.write_calls == 1

        # 外部讀取必須發生在交易外（連線 IDLE）；跨租戶（含無 token 與具 token）必須在 I/O 前拒絕。
        assert reconn.info.transaction_status == TransactionStatus.IDLE
        for tok in (None, "tok-other"):
            with pytest.raises(PublicationError, match="PUBLICATION_TENANT_MISMATCH"):
                PublicationService().reconcile_publication(
                    tenant_id=other["store"],
                    intent=rec_intent,
                    reconciliation_token=tok,
                    connector=connector,
                    now=rec_now,
                )
        assert connector.read_calls == 0
        assert connector.reconcile_calls == 0
        readback = PublicationService().reconcile_publication(
            tenant_id=tenant, intent=rec_intent, reconciliation_token=None, connector=connector, now=rec_now,
        )
        assert isinstance(readback, Succeeded)
        assert connector.write_calls == 1
        assert connector.read_calls == 1

        with re_session.command(re_scope) as ctx:
            fresh = PublicationService(ctx)
            # 晚到原回應不得覆蓋或推進版本。
            with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
                fresh.record_connector_result(
                    ctx.conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=claimed.expected_revision,
                    result=dispatched,
                    now=rec_now,
                )
            # 缺乏 LIVE_VERIFIED 實質生效證實的 Succeeded 必須保持 UNKNOWN 不轉 LIVE，
            # 且對持有在途標記之已完成查核須以同版 CAS 釋放標記（revision+1、failure_reason=None），
            # 拒絕舊版寫回並允許新 worker 省略 cutoff 續查。
            current_intent = rec_intent
            for non_live_data in (
                {"channel": rec_intent.channel, "observed_sales_state": "PENDING"},
                {"channel": rec_intent.channel, "observed_sales_state": "PAUSED_VERIFIED"},
                {},
            ):
                bad_succeeded = Succeeded(
                    dispatched.external_reference,
                    non_live_data,
                    ("read:non-live",),
                    rec_now,
                    source_revision="2",
                )
                kept = fresh.record_connector_result(
                    ctx.conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=current_intent.expected_revision,
                    result=bad_succeeded,
                    now=rec_now,
                )
                assert kept["status"] == "UNKNOWN"
                assert kept["failure_reason"] is None
                assert kept["reconciliation_token"] == ""
                assert kept["revision"] == current_intent.expected_revision + 1
                with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
                    fresh.record_connector_result(
                        ctx.conn,
                        tenant_id=tenant,
                        publication_id=claimed.publication_id,
                        expected_revision=current_intent.expected_revision,
                        result=bad_succeeded,
                        now=rec_now,
                    )
                current_intent = PublicationService(ctx).claim_reconciliation(
                    ctx.conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=kept["revision"],
                )

            live = fresh.record_connector_result(
                ctx.conn,
                tenant_id=tenant,
                publication_id=claimed.publication_id,
                expected_revision=current_intent.expected_revision,
                result=readback,
                now=rec_now,
            )
            assert live["status"] == "LIVE"
            assert live["observed_version"] == 2
            assert live["submitted_version"] == 2
            assert live["external_reference"] == dispatched.external_reference
            assert live["observed_at"] is not None
            assert live["failure_reason"] is None
            assert live["evidence_refs"] == readback.evidence_refs

            # 轉 LIVE 後晚到原回應不得覆蓋或推進版本。
            with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
                fresh.record_connector_result(
                    ctx.conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=claimed.expected_revision,
                    result=dispatched,
                    now=rec_now,
                )

    # 3. 再次重連全新 PostgreSQL 連線與 StoreSession：證據引用必須持久可取回且受 RLS 隔離。
    with repo_db.connect(app_database_url) as verify_conn:
        v_session = StoreSession(verify_conn, organization_id=session.org, actor_id=session.actor)
        with v_session.command(v_session.switch(tenant)) as ctx:
            repo_ev = publication_repository.list_publication_evidence(
                ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            svc_ev = PublicationService(ctx).list_publication_evidence(
                ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            assert repo_ev == svc_ev
            assert len(svc_ev) == 1
            ev = svc_ev[0]
            assert ev["tenant_id"] == tenant
            assert ev["publication_id"] == claimed.publication_id
            assert ev["service_version_id"] == live["service_version_id"]
            assert ev["business_key"] == claimed.business_key
            assert ev["channel"] == claimed.channel
            assert ev["connector_account_id"] == claimed.connector_account_id
            assert ev["environment"] == claimed.environment
            assert ev["desired_version"] == 2
            assert ev["observed_version"] == 2
            assert ev["source_revision"] == "2"
            assert ev["status"] == "LIVE"
            assert ev["external_reference"] == dispatched.external_reference
            assert ev["publication_revision"] == live["revision"]
            assert ev["evidence_refs"] == readback.evidence_refs
        with v_session.command(v_session.switch(other["store"])) as other_ctx:
            assert publication_repository.list_publication_evidence(
                other_ctx.conn, tenant_id=other["store"], publication_id=claimed.publication_id,
            ) == []
            assert PublicationService(other_ctx).list_publication_evidence(
                other_ctx.conn, tenant_id=tenant, publication_id=claimed.publication_id,
            ) == []
    assert connector.write_calls == 1


def test_pg_dual_connection_concurrent_recovery_allows_only_one_winner(
    conn, app_database_url, stores
):
    session, store, _ = stores
    tenant, scope, _, _, now, claimed_map, connectors = _setup_claimed_publication(conn, session, store)
    claimed = claimed_map["ota-1"]
    connector = connectors[("ota-1", "account-ota-1", "MOCK")]
    PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=claimed, connector=connector, now=now,
    )
    connector.advance_review(tenant, claimed.business_key, "LIVE_VERIFIED")

    time.sleep(0.05)
    with session.command(scope) as ctx:
        stale_cutoff = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    time.sleep(0.02)

    barrier = threading.Barrier(2)

    def _compete():
        with repo_db.connect(app_database_url) as worker_conn:
            with full_v1.store_transaction(worker_conn, tenant_id=tenant, actor_id=session.actor):
                barrier.wait(timeout=10)
                return PublicationService().claim_reconciliation(
                    worker_conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=claimed.expected_revision,
                    dispatch_stale_before=stale_cutoff,
                )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_compete), pool.submit(_compete)]
        results = []
        errors = []
        for fut in futures:
            try:
                results.append(fut.result(timeout=15))
            except PublicationError as exc:
                errors.append(str(exc))

    assert len(results) == 1
    assert len(errors) == 1 and "PUBLICATION_VERSION_CONFLICT" in errors[0]
    winner = results[0]
    assert winner.expected_revision == claimed.expected_revision + 1
    assert winner.purpose == "RECONCILIATION"

    # 勝出方提交後已轉 UNKNOWN 且 updated_at 已刷新；第三條交易無論省略 cutoff、直接呼 repository 或重傳相同 stale_cutoff 都不得搶占。
    with repo_db.connect(app_database_url) as third_conn:
        with full_v1.store_transaction(third_conn, tenant_id=tenant, actor_id=session.actor):
            with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
                PublicationService().claim_reconciliation(
                    third_conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=winner.expected_revision,
                )
            assert publication_repository.claim_publication_reconciliation(
                third_conn,
                tenant_id=tenant,
                publication_id=claimed.publication_id,
                expected_revision=winner.expected_revision,
            ) is None
            with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
                PublicationService().claim_reconciliation(
                    third_conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=winner.expected_revision,
                    dispatch_stale_before=stale_cutoff,
                )

    # 勝出方復原 intent 不得透過 dispatch_publication 重送寫入，且完成一輪回寫後可正常省略 cutoff 續查並轉 LIVE。
    misdispatch = PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=winner, connector=connector, now=now,
    )
    assert isinstance(misdispatch, Failed)
    assert misdispatch.code == "PUBLICATION_GUARD_REJECTED"
    assert connector.write_calls == 1

    # 勝出方先寫入一筆非在途 Unknown（模擬暫時查無資料）-> 清除在途標記 -> 省略 cutoff 可正常續查。
    read_now = datetime.now(timezone.utc).isoformat()
    with session.command(scope) as ctx:
        after_round1 = PublicationService(ctx).record_connector_result(
            ctx.conn,
            tenant_id=tenant,
            publication_id=claimed.publication_id,
            expected_revision=winner.expected_revision,
            result=Unknown(winner.business_key, "NOT_FOUND_RETRY", "ev-round1", read_now),
            now=read_now,
        )
        assert after_round1["status"] == "UNKNOWN"
        assert after_round1["failure_reason"] == "NOT_FOUND_RETRY"
    with session.command(scope) as ctx:
        resumed = PublicationService(ctx).claim_reconciliation(
            ctx.conn,
            tenant_id=tenant,
            publication_id=claimed.publication_id,
            expected_revision=after_round1["revision"],
        )
        assert resumed.expected_revision == after_round1["revision"] + 1
    with repo_db.connect(app_database_url) as fourth_conn:
        with full_v1.store_transaction(fourth_conn, tenant_id=tenant, actor_id=session.actor):
            with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
                PublicationService().claim_reconciliation(
                    fourth_conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=resumed.expected_revision,
                )

    readback = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=resumed, reconciliation_token=None, connector=connector, now=read_now,
    )
    with session.command(scope) as ctx:
        saved = PublicationService(ctx).record_connector_result(
            ctx.conn,
            tenant_id=tenant,
            publication_id=claimed.publication_id,
            expected_revision=resumed.expected_revision,
            result=readback,
            now=read_now,
        )
        assert saved["status"] == "LIVE"
    assert connector.write_calls == 1


def test_pg_unknown_vs_pending_no_lookup_and_stale_source_revision_constraints(
    conn, stores
):
    session, store, _ = stores
    # 1. 無可靠無 token lookup 能力的標準 OtaDelayedPublicationMock：保存為 UNKNOWN 並保留原操作。
    service_id = str(uuid4())
    tenant, scope, _, _, now, claimed_map, connectors = _setup_claimed_publication(
        conn, session, store, channels=["ota-1", "ota-2"], service_id=service_id, version=2,
    )
    plain_ota = OtaDelayedPublicationMock()
    c1 = claimed_map["ota-1"]
    PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=c1, connector=plain_ota, now=now,
    )
    plain_ota.advance_review(tenant, c1.business_key, "LIVE_VERIFIED")

    c2 = claimed_map["ota-2"]
    conn2 = connectors[("ota-2", "account-ota-2", "MOCK")]
    # c2 刻意未送出（lookup miss）。

    time.sleep(0.05)
    with session.command(scope) as ctx:
        stale_cutoff = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    time.sleep(0.02)

    with session.command(scope) as ctx:
        fresh = PublicationService(ctx)
        rec_now = ctx.conn.execute("SELECT now()").fetchone()[0].isoformat()
        i1 = fresh.claim_reconciliation(
            ctx.conn, tenant_id=tenant, publication_id=c1.publication_id,
            expected_revision=c1.expected_revision, dispatch_stale_before=stale_cutoff, now=rec_now,
        )
        i2 = fresh.claim_reconciliation(
            ctx.conn, tenant_id=tenant, publication_id=c2.publication_id,
            expected_revision=c2.expected_revision, dispatch_stale_before=stale_cutoff, now=rec_now,
        )

    r1 = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=i1, reconciliation_token=None, connector=plain_ota, now=stale_cutoff,
    )
    r2 = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=i2, reconciliation_token=None, connector=conn2, now=stale_cutoff,
    )
    with session.command(scope) as ctx:
        fresh = PublicationService(ctx)
        s1 = fresh.record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=c1.publication_id,
            expected_revision=i1.expected_revision, result=r1, now=stale_cutoff,
        )
        s2 = fresh.record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=c2.publication_id,
            expected_revision=i2.expected_revision, result=r2, now=stale_cutoff,
        )
        assert s1["status"] == "UNKNOWN"
        assert s1["reconciliation_token"] == ""
        assert s1["failure_reason"] == "RECONCILIATION_LOOKUP_UNAVAILABLE"
        assert s2["status"] == "UNKNOWN"
        assert s2["reconciliation_token"] == ""
        assert s2["failure_reason"] == "NOT_FOUND_RETRY"
        with pytest.raises(PublicationError, match="PUBLICATION_RETRY_NOT_ALLOWED"):
            fresh.retry_failed_publication(
                ctx.conn, tenant_id=tenant, publication_id=s2["id"],
                expected_revision=s2["revision"], connector=conn2, now=stale_cutoff,
            )

    # 2. c2 補送到後尚在審核 -> UNKNOWN 依 business_key 轉為 KNOWN PENDING（清除 failure_reason），最後轉 LIVE；
    #    但來源版本不符（v1）不得轉 LIVE。
    conn2.submit_publication(tenant, c2.business_key, "ota-2", "2", stale_cutoff)
    with session.command(scope) as ctx:
        fresh = PublicationService(ctx)
        i2_pending = fresh.claim_reconciliation(
            ctx.conn, tenant_id=tenant, publication_id=s2["id"], expected_revision=s2["revision"],
        )
    r2_pending = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=i2_pending, reconciliation_token=None, connector=conn2, now=stale_cutoff,
    )
    assert isinstance(r2_pending, Pending)
    with session.command(scope) as ctx:
        fresh = PublicationService(ctx)
        p2 = fresh.record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=s2["id"],
            expected_revision=i2_pending.expected_revision, result=r2_pending, now=stale_cutoff,
        )
        assert p2["status"] == "PENDING"
        assert p2["reconciliation_token"]
        assert p2["external_reference"]
        assert p2["failure_reason"] is None

        stale_v1 = Succeeded(
            p2["external_reference"],
            {"channel": "ota-2", "observed_sales_state": "LIVE_VERIFIED"},
            ("ev-v1",),
            stale_cutoff,
            source_revision="1",
        )
        unchanged = fresh.record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=p2["id"],
            expected_revision=p2["revision"], result=stale_v1, now=stale_cutoff,
        )
        assert unchanged["status"] == "PENDING" and unchanged["revision"] == p2["revision"]
        pending_sales = Succeeded(
            p2["external_reference"],
            {"channel": "ota-2", "observed_sales_state": "PENDING"},
            ("ev-pend",),
            stale_cutoff,
            source_revision="2",
        )
        unchanged_pending = fresh.record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=p2["id"],
            expected_revision=p2["revision"], result=pending_sales, now=stale_cutoff,
        )
        assert unchanged_pending["status"] == "PENDING" and unchanged_pending["revision"] == p2["revision"]

    conn2.advance_review(tenant, c2.business_key, "LIVE_VERIFIED")
    with session.command(scope) as ctx:
        fresh = PublicationService(ctx)
        i2_live = fresh.claim_reconciliation(
            ctx.conn, tenant_id=tenant, publication_id=p2["id"], expected_revision=p2["revision"],
        )
    r2_live = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=i2_live, reconciliation_token=p2["reconciliation_token"],
        connector=conn2, now=stale_cutoff,
    )
    with session.command(scope) as ctx:
        live2 = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=p2["id"],
            expected_revision=i2_live.expected_revision, result=r2_live, now=stale_cutoff,
        )
        assert live2["status"] == "LIVE" and live2["observed_version"] == 2
    assert conn2.write_calls == 1


def test_pg_five_channel_partial_recovery_and_semantics(conn, stores):
    session, store, _ = stores
    channels = ["website", "ota-1", "ota-2", "ota-3", "ota-4"]
    tenant, scope, _, version_id, now, claimed_map, connectors = _setup_claimed_publication(
        conn, session, store, channels=channels,
    )
    dispatched = {
        ch: PublicationService().dispatch_publication(
            session=session, scope=scope, tenant_id=tenant, intent=intent,
            connector=connectors[(ch, f"account-{ch}", "MOCK")], now=now,
        )
        for ch, intent in claimed_map.items()
    }
    with session.command(scope) as ctx:
        svc = PublicationService(ctx)
        pending_rows = {}
        for ch in ("website", "ota-1", "ota-2", "ota-3"):
            pending_rows[ch] = svc.record_connector_result(
                ctx.conn, tenant_id=tenant, publication_id=claimed_map[ch].publication_id,
                expected_revision=claimed_map[ch].expected_revision, result=dispatched[ch], now=now,
            )
    for ch in ("website", "ota-1", "ota-2"):
        connectors[(ch, f"account-{ch}", "MOCK")].advance_review(tenant, claimed_map[ch].business_key, "LIVE_VERIFIED")
        with session.command(scope) as ctx:
            rec = PublicationService(ctx).claim_reconciliation(
                ctx.conn, tenant_id=tenant, publication_id=pending_rows[ch]["id"],
                expected_revision=pending_rows[ch]["revision"],
            )
        rb = PublicationService().reconcile_publication(
            tenant_id=tenant, intent=rec, reconciliation_token=pending_rows[ch]["reconciliation_token"],
            connector=connectors[(ch, f"account-{ch}", "MOCK")], now=now,
        )
        with session.command(scope) as ctx:
            PublicationService(ctx).record_connector_result(
                ctx.conn, tenant_id=tenant, publication_id=pending_rows[ch]["id"],
                expected_revision=rec.expected_revision, result=rb, now=now,
            )

    # ota-4 在 DISPATCHING 中斷且外部已 LIVE_VERIFIED；重連後僅查核 ota-4 並保留 ota-3 PENDING。
    connectors[("ota-4", "account-ota-4", "MOCK")].advance_review(
        tenant, claimed_map["ota-4"].business_key, "LIVE_VERIFIED",
    )
    time.sleep(0.05)
    with session.command(scope) as ctx:
        stale_cutoff = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    time.sleep(0.02)

    with session.command(scope) as ctx:
        rec_now = ctx.conn.execute("SELECT now()").fetchone()[0].isoformat()
        rec4 = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=tenant, publication_id=claimed_map["ota-4"].publication_id,
            expected_revision=claimed_map["ota-4"].expected_revision,
            dispatch_stale_before=stale_cutoff, now=rec_now,
        )
    rb4 = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=rec4, reconciliation_token=None,
        connector=connectors[("ota-4", "account-ota-4", "MOCK")], now=stale_cutoff,
    )
    with session.command(scope) as ctx:
        PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=claimed_map["ota-4"].publication_id,
            expected_revision=rec4.expected_revision, result=rb4, now=stale_cutoff,
        )
        summary = publication_repository.publication_summary(
            ctx.conn, tenant_id=tenant, service_version_id=version_id,
        )
    assert summary == {"LIVE": 4, "PENDING": 1}
    assert all(c.write_calls == 1 for c in connectors.values())


def test_pg_inflight_recovery_timeout_takeover_and_cross_tenant_reconcile_guard(
    conn, app_database_url, stores
):
    session, store, other = stores
    tenant, scope, _, _, now, claimed_map, connectors = _setup_claimed_publication(conn, session, store)
    claimed = claimed_map["ota-1"]
    connector = connectors[("ota-1", "account-ota-1", "MOCK")]
    PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=claimed, connector=connector, now=now,
    )
    assert connector.write_calls == 1
    # 僅 other 租戶在同 business_key 有 LIVE_VERIFIED；驗證錯租戶於 I/O 前拒絕（seed 寫入佔用 1 次，總計 2）。
    other_pending = connector.submit_publication(other["store"], claimed.business_key, claimed.channel, "2", now)
    assert connector.write_calls == 2
    connector.advance_review(other["store"], claimed.business_key, "LIVE_VERIFIED")
    connector.advance_review(tenant, claimed.business_key, "LIVE_VERIFIED")

    time.sleep(0.05)
    with session.command(scope) as ctx:
        stale_cutoff = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    time.sleep(0.02)

    # Worker A 領取逾時 DISPATCHING -> UNKNOWN rev 3 並模擬中斷（未呼叫 record_connector_result）。
    with session.command(scope) as ctx:
        rec_now = ctx.conn.execute("SELECT now()").fetchone()[0].isoformat()
        worker_a = PublicationService(ctx).claim_reconciliation(
            ctx.conn,
            tenant_id=tenant,
            publication_id=claimed.publication_id,
            expected_revision=claimed.expected_revision,
            dispatch_stale_before=stale_cutoff,
            now=rec_now,
        )
    assert worker_a.tenant_id == tenant

    # 跨租戶（含無 token 與具 token）於 I/O 前拒絕。
    for tok in (None, other_pending.reconciliation_token):
        with pytest.raises(PublicationError, match="PUBLICATION_TENANT_MISMATCH"):
            PublicationService().reconcile_publication(
                tenant_id=other["store"],
                intent=worker_a,
                reconciliation_token=tok,
                connector=connector,
                now=stale_cutoff,
            )
    assert connector.read_calls == 0
    assert connector.reconcile_calls == 0

    # 第二條連線省略 cutoff 或重傳舊 cutoff 皆不得搶占。
    with repo_db.connect(app_database_url) as second_conn:
        with full_v1.store_transaction(second_conn, tenant_id=tenant, actor_id=session.actor):
            with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
                PublicationService().claim_reconciliation(
                    second_conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=worker_a.expected_revision,
                )
            with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
                PublicationService().claim_reconciliation(
                    second_conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=worker_a.expected_revision,
                    dispatch_stale_before=stale_cutoff,
                )

    # 等待逾時後由第三條連線帶新 cutoff 接手（rev 4）。
    time.sleep(0.05)
    with session.command(scope) as ctx:
        takeover_cutoff = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    time.sleep(0.02)
    with repo_db.connect(app_database_url) as third_conn:
        with full_v1.store_transaction(third_conn, tenant_id=tenant, actor_id=session.actor):
            takeover_now = third_conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            worker_c = PublicationService().claim_reconciliation(
                third_conn,
                tenant_id=tenant,
                publication_id=claimed.publication_id,
                expected_revision=worker_a.expected_revision,
                dispatch_stale_before=takeover_cutoff,
                now=takeover_now,
            )
    assert worker_c.expected_revision == worker_a.expected_revision + 1
    assert worker_c.tenant_id == tenant

    # 接手後第四條連線省略 cutoff 仍不得搶占。
    with repo_db.connect(app_database_url) as fourth_conn:
        with full_v1.store_transaction(fourth_conn, tenant_id=tenant, actor_id=session.actor):
            with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
                PublicationService().claim_reconciliation(
                    fourth_conn,
                    tenant_id=tenant,
                    publication_id=claimed.publication_id,
                    expected_revision=worker_c.expected_revision,
                )

    # 第三條連線完成讀取，Worker A 的晚到寫回遭拒，第三條連線寫回 LIVE 且零重送。
    readback_c = PublicationService().reconcile_publication(
        tenant_id=tenant,
        intent=worker_c,
        reconciliation_token=None,
        connector=connector,
        now=takeover_now,
    )
    with session.command(scope) as ctx:
        with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
            PublicationService(ctx).record_connector_result(
                ctx.conn,
                tenant_id=tenant,
                publication_id=claimed.publication_id,
                expected_revision=worker_a.expected_revision,
                result=readback_c,
                now=takeover_now,
            )
        live = PublicationService(ctx).record_connector_result(
            ctx.conn,
            tenant_id=tenant,
            publication_id=claimed.publication_id,
            expected_revision=worker_c.expected_revision,
            result=readback_c,
            now=takeover_now,
        )
        assert live["status"] == "LIVE"
        assert live["external_reference"].startswith(f"ota-pub-{tenant}:")
    # 1 次 tenant 派送 + 1 次 other 租戶 seed，跨租戶防護與逾時接手期間無新增寫入。
    assert connector.write_calls == 2


def test_pg_non_advancing_readback_releases_inflight_for_reconnect_resume_and_preserves_unclaimed_guard(
    conn, app_database_url, stores
):
    from dataclasses import replace

    session, store, _ = stores
    service_id = str(uuid4())
    tenant, scope, _, _, now, claimed_map, connectors = _setup_claimed_publication(
        conn, session, store, channels=["ota-1", "ota-2", "ota-3", "ota-4"], service_id=service_id, version=2,
    )

    # 1. 弱唯一性 lookup（method='business_key', uniqueness='best_effort'）：不查不寫、保持 UNKNOWN，
    #    恢復可靠契約後由全新 PG 連線省略 cutoff 續查轉 LIVE。
    c_weak = connectors[("ota-4", "account-ota-4", "MOCK")]
    claimed_weak = claimed_map["ota-4"]
    PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=claimed_weak, connector=c_weak, now=now,
    )
    c_weak.advance_review(tenant, claimed_weak.business_key, "LIVE_VERIFIED")
    orig_update_cap = c_weak._capabilities["publication.update"]
    c_weak._capabilities = {
        **c_weak._capabilities,
        "publication.update": replace(orig_update_cap, lookup=LookupSupport("business_key", "best_effort")),
    }
    time.sleep(0.05)
    with session.command(scope) as ctx:
        stale_cutoff = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    time.sleep(0.02)
    with session.command(scope) as ctx:
        rec_now_weak = ctx.conn.execute("SELECT now()").fetchone()[0].isoformat()
        rec_weak = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=tenant, publication_id=claimed_weak.publication_id,
            expected_revision=claimed_weak.expected_revision, dispatch_stale_before=stale_cutoff, now=rec_now_weak,
        )
    weak_rb = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=rec_weak, reconciliation_token=None, connector=c_weak, now=stale_cutoff,
    )
    assert isinstance(weak_rb, Unknown)
    assert weak_rb.reason_code == "RECONCILIATION_LOOKUP_UNSUPPORTED"
    assert c_weak.read_calls == 0
    with session.command(scope) as ctx:
        weak_saved = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=claimed_weak.publication_id,
            expected_revision=rec_weak.expected_revision, result=weak_rb, now=stale_cutoff,
        )
        assert weak_saved["status"] == "UNKNOWN"
        assert weak_saved["failure_reason"] == "RECONCILIATION_LOOKUP_UNSUPPORTED"
    c_weak._capabilities = {**c_weak._capabilities, "publication.update": orig_update_cap}
    with repo_db.connect(app_database_url) as reconn:
        with full_v1.store_transaction(reconn, tenant_id=tenant, actor_id=session.actor):
            resumed_weak = PublicationService().claim_reconciliation(
                reconn, tenant_id=tenant, publication_id=claimed_weak.publication_id,
                expected_revision=weak_saved["revision"],
            )
    good_weak_rb = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=resumed_weak, reconciliation_token=None, connector=c_weak, now=stale_cutoff,
    )
    with repo_db.connect(app_database_url) as reconn:
        with full_v1.store_transaction(reconn, tenant_id=tenant, actor_id=session.actor):
            live_weak = PublicationService().record_connector_result(
                reconn, tenant_id=tenant, publication_id=claimed_weak.publication_id,
                expected_revision=resumed_weak.expected_revision, result=good_weak_rb, now=stale_cutoff,
            )
            assert live_weak["status"] == "LIVE"
    assert c_weak.read_calls == 1
    assert c_weak.write_calls == 1

    # 2. 復原領取（UNKNOWN, DISPATCH_RECOVERY_REQUIRED）：三種非推進結果以同版 CAS 釋放標記，
    #    拒絕舊版寫回並讓全新 PG 連線省略 cutoff 續查。
    c1 = connectors[("ota-1", "account-ota-1", "MOCK")]
    claimed_1 = claimed_map["ota-1"]
    PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=claimed_1, connector=c1, now=now,
    )
    c1.advance_review(tenant, claimed_1.business_key, "LIVE_VERIFIED")
    with session.command(scope) as ctx:
        rec_now_1 = ctx.conn.execute("SELECT now()").fetchone()[0].isoformat()
        rec_1 = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=tenant, publication_id=claimed_1.publication_id,
            expected_revision=claimed_1.expected_revision, dispatch_stale_before=stale_cutoff, now=rec_now_1,
        )
    rb_1 = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=rec_1, reconciliation_token=None, connector=c1, now=stale_cutoff,
    )
    cur_intent = rec_1
    for res in (
        replace(rb_1, source_revision="1"),
        replace(rb_1, data={"channel": rec_1.channel, "observed_sales_state": "PENDING"}),
        Failed("CAPABILITY_UNAVAILABLE", "paused", False, SideEffectDisposition.NOT_APPLIED, (), stale_cutoff),
    ):
        with repo_db.connect(app_database_url) as reconn:
            with full_v1.store_transaction(reconn, tenant_id=tenant, actor_id=session.actor):
                released = PublicationService().record_connector_result(
                    reconn, tenant_id=tenant, publication_id=claimed_1.publication_id,
                    expected_revision=cur_intent.expected_revision, result=res, now=stale_cutoff,
                )
                assert released["status"] == "UNKNOWN"
                assert released["failure_reason"] is None
                assert released["reconciliation_token"] == ""
                assert released["revision"] == cur_intent.expected_revision + 1
                with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
                    PublicationService().record_connector_result(
                        reconn, tenant_id=tenant, publication_id=claimed_1.publication_id,
                        expected_revision=cur_intent.expected_revision, result=res, now=stale_cutoff,
                    )
        with repo_db.connect(app_database_url) as reconn2:
            with full_v1.store_transaction(reconn2, tenant_id=tenant, actor_id=session.actor):
                cur_intent = PublicationService().claim_reconciliation(
                    reconn2, tenant_id=tenant, publication_id=claimed_1.publication_id,
                    expected_revision=released["revision"],
                )
    assert c1.write_calls == 1

    # 3. 一般領取（PENDING, RECONCILIATION_IN_FLIGHT）：含真實 v3 LIVE 較新上架防護，
    #    皆以 CAS 釋放標記並保留 PENDING / external_reference / reconciliation_token，允許 PG 重連續查。
    c2 = connectors[("ota-2", "account-ota-2", "MOCK")]
    claimed_2 = claimed_map["ota-2"]
    disp_2 = PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=claimed_2, connector=c2, now=now,
    )
    with session.command(scope) as ctx:
        p2 = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=claimed_2.publication_id,
            expected_revision=claimed_2.expected_revision, result=disp_2, now=now,
        )
        gen_intent = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=tenant, publication_id=p2["id"], expected_revision=p2["revision"],
        )
    # 建立真實同 service_id 的 v3 LIVE 列觸發 has_newer_live_publication；
    # 使用獨立 StoreSession 避免 session.switch() 使既有 scope 失效。
    v3_session = StoreSession(conn, organization_id=session.org, actor_id=session.actor)
    _, v3_scope, _, _, v3_now, v3_claimed_map, v3_connectors = _setup_claimed_publication(
        conn, v3_session, store, channels=["ota-2"], service_id=service_id, version=3,
    )
    c2_v3 = v3_connectors[("ota-2", "account-ota-2", "MOCK")]
    claimed_2_v3 = v3_claimed_map["ota-2"]
    disp_2_v3 = PublicationService().dispatch_publication(
        session=v3_session, scope=v3_scope, tenant_id=tenant, intent=claimed_2_v3, connector=c2_v3, now=v3_now,
    )
    assert isinstance(disp_2_v3, Pending)
    c2_v3.advance_review(tenant, claimed_2_v3.business_key, "LIVE_VERIFIED")
    with v3_session.command(v3_scope) as ctx:
        p2_v3 = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=claimed_2_v3.publication_id,
            expected_revision=claimed_2_v3.expected_revision, result=disp_2_v3, now=v3_now,
        )
        rec_v3 = PublicationService(ctx).claim_reconciliation(
            ctx.conn, tenant_id=tenant, publication_id=p2_v3["id"], expected_revision=p2_v3["revision"],
        )
    rb_v3 = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=rec_v3, reconciliation_token=p2_v3["reconciliation_token"],
        connector=c2_v3, now=v3_now,
    )
    with v3_session.command(v3_scope) as ctx:
        live_v3 = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=p2_v3["id"],
            expected_revision=rec_v3.expected_revision, result=rb_v3, now=v3_now,
        )
        assert live_v3["status"] == "LIVE"

    # 正式路徑驗證：PENDING 遇本地 publication.read 停用不得降為 UNKNOWN，並以 CAS 釋放標記允許 PG 重連續查。
    prev_reconciles = c2.reconcile_calls
    c2.configure("publication.read", health=OperationalAvailability.UNAVAILABLE)
    try:
        res_unavail = PublicationService().reconcile_publication(
            tenant_id=tenant, intent=gen_intent, reconciliation_token=p2["reconciliation_token"],
            connector=c2, now=now,
        )
    finally:
        c2.configure("publication.read", health=OperationalAvailability.AVAILABLE)
    assert isinstance(res_unavail, Failed)
    assert res_unavail.code == "CAPABILITY_UNAVAILABLE"
    assert c2.reconcile_calls == prev_reconciles

    for res in (
        Succeeded(p2["external_reference"], {"channel": "ota-2", "observed_sales_state": "LIVE_VERIFIED"}, ("ev-1",), now, source_revision="1"),
        Succeeded(p2["external_reference"], {"channel": "ota-2", "observed_sales_state": "PENDING"}, ("ev-2",), now, source_revision="2"),
        res_unavail,
        Succeeded(p2["external_reference"], {"channel": "ota-2", "observed_sales_state": "LIVE_VERIFIED"}, ("ev-3",), now, source_revision="2"),
    ):
        with repo_db.connect(app_database_url) as reconn:
            with full_v1.store_transaction(reconn, tenant_id=tenant, actor_id=session.actor):
                released_p = PublicationService().record_connector_result(
                    reconn, tenant_id=tenant, publication_id=p2["id"],
                    expected_revision=gen_intent.expected_revision, result=res, now=now,
                )
                assert released_p["status"] == "PENDING"
                assert released_p["failure_reason"] is None
                assert released_p["external_reference"] == p2["external_reference"]
                assert released_p["reconciliation_token"] == p2["reconciliation_token"]
                assert released_p["revision"] == gen_intent.expected_revision + 1
                with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
                    PublicationService().record_connector_result(
                        reconn, tenant_id=tenant, publication_id=p2["id"],
                        expected_revision=gen_intent.expected_revision, result=res, now=now,
                    )
        with repo_db.connect(app_database_url) as reconn2:
            with full_v1.store_transaction(reconn2, tenant_id=tenant, actor_id=session.actor):
                gen_intent = PublicationService().claim_reconciliation(
                    reconn2, tenant_id=tenant, publication_id=p2["id"],
                    expected_revision=released_p["revision"],
                )
    assert c2.write_calls == 1

    # 4. 未領取的 PENDING（failure_reason=None）收到晚到非推進事件：維持原狀態與版號。
    c3 = connectors[("ota-3", "account-ota-3", "MOCK")]
    claimed_3 = claimed_map["ota-3"]
    disp_3 = PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=claimed_3, connector=c3, now=now,
    )
    with session.command(scope) as ctx:
        p3 = PublicationService(ctx).record_connector_result(
            ctx.conn, tenant_id=tenant, publication_id=claimed_3.publication_id,
            expected_revision=claimed_3.expected_revision, result=disp_3, now=now,
        )
        assert p3["failure_reason"] is None
        for res in (
            Succeeded(p3["external_reference"], {"channel": "ota-3", "observed_sales_state": "LIVE_VERIFIED"}, ("ev-1",), now, source_revision="1"),
            Succeeded(p3["external_reference"], {"channel": "ota-3", "observed_sales_state": "PENDING"}, ("ev-2",), now, source_revision="2"),
            Failed("CAPABILITY_UNAVAILABLE", "paused", False, SideEffectDisposition.NOT_APPLIED, (), now),
        ):
            unchanged = PublicationService(ctx).record_connector_result(
                ctx.conn, tenant_id=tenant, publication_id=p3["id"],
                expected_revision=p3["revision"], result=res, now=now,
            )
            assert unchanged["status"] == "PENDING"
            assert unchanged["revision"] == p3["revision"]
            assert unchanged["failure_reason"] is None
    assert c3.write_calls == 1


def test_pg_same_transaction_cutoff_rejected_and_cross_connection_reuse_cannot_preempt(
    conn, app_database_url, stores
):
    session, store, _ = stores
    tenant, scope, _, _, now, claimed_map, connectors = _setup_claimed_publication(conn, session, store)
    claimed = claimed_map["ota-1"]
    connector = connectors[("ota-1", "account-ota-1", "MOCK")]
    PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=claimed, connector=connector, now=now,
    )
    assert connector.write_calls == 1
    connector.advance_review(tenant, claimed.business_key, "LIVE_VERIFIED")
    time.sleep(0.05)

    # 1. 同交易內取得 clock_timestamp() 或 now() 作為 cutoff（即便晚於交易起點），
    #    SQL 與 service 皆必須拒絕，防止提交後 updated_at = now() <= cutoff 被同 cutoff 搶占。
    with repo_db.connect(app_database_url) as conn_a:
        with full_v1.store_transaction(conn_a, tenant_id=tenant, actor_id=session.actor):
            time.sleep(0.02)
            same_tx_clock = conn_a.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            same_tx_now = conn_a.execute("SELECT now()").fetchone()[0].isoformat()
            time.sleep(0.01)
            later_same_tx_clock = conn_a.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()

            assert publication_repository.claim_publication_reconciliation(
                conn_a, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=claimed.expected_revision, dispatch_stale_before=same_tx_clock,
            ) is None
            assert publication_repository.claim_publication_reconciliation(
                conn_a, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=claimed.expected_revision, dispatch_stale_before=same_tx_now,
            ) is None
            with pytest.raises(PublicationError, match="DISPATCH_STALE_BEFORE_INVALID"):
                PublicationService().claim_reconciliation(
                    conn_a, tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=claimed.expected_revision, dispatch_stale_before=same_tx_clock,
                )
            with pytest.raises(PublicationError, match="DISPATCH_STALE_BEFORE_INVALID"):
                PublicationService().claim_reconciliation(
                    conn_a, tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=claimed.expected_revision,
                    dispatch_stale_before=same_tx_clock, now=later_same_tx_clock,
                )
            still_disp = publication_repository.get_publication(
                conn_a, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            assert still_disp["status"] == "DISPATCHING"
            assert still_disp["revision"] == claimed.expected_revision

    # 2. 合法 cutoff 嚴格早於交易起點：提交後 updated_at = now() > valid_cutoff，
    #    跨連線 B 在 A 外部讀取期間重用同 cutoff 或省略 cutoff 皆不得搶占。
    with repo_db.connect(app_database_url) as cut_conn:
        with full_v1.store_transaction(cut_conn, tenant_id=tenant, actor_id=session.actor):
            valid_cutoff = cut_conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    time.sleep(0.02)

    with repo_db.connect(app_database_url) as conn_a:
        with full_v1.store_transaction(conn_a, tenant_id=tenant, actor_id=session.actor):
            worker_a = PublicationService().claim_reconciliation(
                conn_a, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=claimed.expected_revision, dispatch_stale_before=valid_cutoff,
            )
            claimed_row = publication_repository.get_publication(
                conn_a, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            assert worker_a.expected_revision == claimed.expected_revision + 1
            assert claimed_row["updated_at"] > datetime.fromisoformat(valid_cutoff)

    with repo_db.connect(app_database_url) as conn_b:
        with full_v1.store_transaction(conn_b, tenant_id=tenant, actor_id=session.actor):
            with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
                PublicationService().claim_reconciliation(
                    conn_b, tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=worker_a.expected_revision, dispatch_stale_before=valid_cutoff,
                )
            assert publication_repository.claim_publication_reconciliation(
                conn_b, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=worker_a.expected_revision, dispatch_stale_before=valid_cutoff,
            ) is None
            with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
                PublicationService().claim_reconciliation(
                    conn_b, tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=worker_a.expected_revision,
                )

    # 3. 合法逾時接手：等待後另取 cutoff 嚴格早於新交易起點，連線 C 接手且連線 D 重用 takeover_cutoff 仍不得搶占。
    time.sleep(0.05)
    with repo_db.connect(app_database_url) as cut_conn2:
        with full_v1.store_transaction(cut_conn2, tenant_id=tenant, actor_id=session.actor):
            takeover_cutoff = cut_conn2.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    time.sleep(0.02)

    with repo_db.connect(app_database_url) as conn_c:
        with full_v1.store_transaction(conn_c, tenant_id=tenant, actor_id=session.actor):
            worker_c = PublicationService().claim_reconciliation(
                conn_c, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=worker_a.expected_revision, dispatch_stale_before=takeover_cutoff,
            )
            takeover_row = publication_repository.get_publication(
                conn_c, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            assert worker_c.expected_revision == worker_a.expected_revision + 1
            assert takeover_row["updated_at"] > datetime.fromisoformat(takeover_cutoff)

    with repo_db.connect(app_database_url) as conn_d:
        with full_v1.store_transaction(conn_d, tenant_id=tenant, actor_id=session.actor):
            with pytest.raises(PublicationError, match="RECONCILIATION_IN_FLIGHT"):
                PublicationService().claim_reconciliation(
                    conn_d, tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=worker_c.expected_revision, dispatch_stale_before=takeover_cutoff,
                )
            assert publication_repository.claim_publication_reconciliation(
                conn_d, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=worker_c.expected_revision, dispatch_stale_before=takeover_cutoff,
            ) is None

    readback_c = PublicationService().reconcile_publication(
        tenant_id=tenant, intent=worker_c, reconciliation_token=None, connector=connector, now=takeover_cutoff,
    )
    with repo_db.connect(app_database_url) as conn_c:
        with full_v1.store_transaction(conn_c, tenant_id=tenant, actor_id=session.actor):
            live = PublicationService().record_connector_result(
                conn_c, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=worker_c.expected_revision, result=readback_c, now=takeover_cutoff,
            )
            assert live["status"] == "LIVE"
    assert connector.write_calls == 1


def test_pg_live_evidence_atomic_with_cas_reconnect_and_stale_writeback_cannot_pollute(
    conn, app_database_url, stores
):
    """隔離 PG 實測 TX2 證據留存與 LIVE CAS 同成敗、重連可取回原引用、雙連線競爭及舊版寫回不污染證據。"""
    import psycopg

    session, store, other = stores
    tenant, scope, _, version_id, now, claimed_map, connectors = _setup_claimed_publication(
        conn, session, store,
    )
    claimed = claimed_map["ota-1"]
    connector = connectors[("ota-1", "account-ota-1", "MOCK")]
    PublicationService().dispatch_publication(
        session=session, scope=scope, tenant_id=tenant, intent=claimed, connector=connector, now=now,
    )
    connector.advance_review(tenant, claimed.business_key, "LIVE_VERIFIED")
    time.sleep(0.05)

    with repo_db.connect(app_database_url) as cut_conn:
        with full_v1.store_transaction(cut_conn, tenant_id=tenant, actor_id=session.actor):
            cutoff = cut_conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    time.sleep(0.02)

    with repo_db.connect(app_database_url) as rec_conn:
        with full_v1.store_transaction(rec_conn, tenant_id=tenant, actor_id=session.actor):
            rec_intent = PublicationService().claim_reconciliation(
                rec_conn, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=claimed.expected_revision, dispatch_stale_before=cutoff,
            )
            rec_now = rec_conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            # 1. 缺乏 evidence_refs 之 LIVE 寫入必須拒絕且維持 UNKNOWN / rev 3 / 無證據。
            for bad_refs in (None, ()):
                with pytest.raises(ValueError, match="EVIDENCE_REFS"):
                    publication_repository.observe_publication(
                        rec_conn, tenant_id=tenant, publication_id=claimed.publication_id,
                        expected_revision=rec_intent.expected_revision, status="LIVE",
                        submitted_version=2, observed_version=2, external_reference="ota-123",
                        observed_at=rec_now, evidence_refs=bad_refs,
                    )
            still = publication_repository.get_publication(
                rec_conn, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            assert still["status"] == "UNKNOWN"
            assert still["revision"] == rec_intent.expected_revision

    # 2. 同交易寫入 outbox_event 失敗時，LIVE CAS 必須一併回滾，重連後無 LIVE 亦無證據。
    class _FailOutboxConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            if "INSERT INTO outbox_event" in sql:
                raise RuntimeError("simulated outbox write failure")
            return self._inner.execute(sql, params)

    failing_result = Succeeded(
        external_reference="ota-123",
        data={"channel": claimed.channel, "observed_sales_state": "LIVE_VERIFIED"},
        evidence_refs=("proof-rolled-back",),
        observed_at=rec_now,
        source_revision="2",
    )
    with repo_db.connect(app_database_url) as fail_conn:
        with pytest.raises(RuntimeError, match="simulated outbox write failure"):
            with full_v1.store_transaction(fail_conn, tenant_id=tenant, actor_id=session.actor):
                PublicationService().record_connector_result(
                    _FailOutboxConn(fail_conn), tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=rec_intent.expected_revision, result=failing_result, now=rec_now,
                )

    with repo_db.connect(app_database_url) as check_conn:
        with full_v1.store_transaction(check_conn, tenant_id=tenant, actor_id=session.actor):
            after_rollback = publication_repository.get_publication(
                check_conn, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            assert after_rollback["status"] == "UNKNOWN"
            assert after_rollback["revision"] == rec_intent.expected_revision
            assert publication_repository.list_publication_evidence(
                check_conn, tenant_id=tenant, publication_id=claimed.publication_id,
            ) == []

    # 3. 雙連線並發競爭同版 TX2：同一 external_reference／時間／版本但不同 evidence_refs，
    #    僅一方可提交 LIVE 並留存自己的證據引用，另一方必得 PUBLICATION_VERSION_CONFLICT。
    barrier = threading.Barrier(2)

    def _race(refs):
        res = Succeeded(
            external_reference="ota-123",
            data={"channel": claimed.channel, "observed_sales_state": "LIVE_VERIFIED"},
            evidence_refs=refs,
            observed_at=rec_now,
            source_revision="2",
        )
        with repo_db.connect(app_database_url) as worker_conn:
            try:
                with full_v1.store_transaction(worker_conn, tenant_id=tenant, actor_id=session.actor):
                    barrier.wait(timeout=10)
                    saved = PublicationService().record_connector_result(
                        worker_conn, tenant_id=tenant, publication_id=claimed.publication_id,
                        expected_revision=rec_intent.expected_revision, result=res, now=rec_now,
                    )
                    return ("ok", refs, saved["revision"])
            except PublicationError as exc:
                return ("err", refs, str(exc))

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(_race, [("proof-A", "proof-A-2"), ("proof-B",)]))
    winners = [item for item in outcomes if item[0] == "ok"]
    losers = [item for item in outcomes if item[0] == "err"]
    assert len(winners) == 1
    assert len(losers) == 1
    assert losers[0][2] == "PUBLICATION_VERSION_CONFLICT"
    _, winner_refs, winner_rev = winners[0]
    assert winner_rev == rec_intent.expected_revision + 1

    # 4. 舊版寫回、已終態重複寫回與直呼 repository 皆不得污染證據；重連可取回唯一原引用且不可竄改。
    with repo_db.connect(app_database_url) as stale_conn:
        with full_v1.store_transaction(stale_conn, tenant_id=tenant, actor_id=session.actor):
            stale_res = Succeeded(
                external_reference="ota-123",
                data={"channel": claimed.channel, "observed_sales_state": "LIVE_VERIFIED"},
                evidence_refs=("proof-stale",),
                observed_at=rec_now,
                source_revision="2",
            )
            with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
                PublicationService().record_connector_result(
                    stale_conn, tenant_id=tenant, publication_id=claimed.publication_id,
                    expected_revision=rec_intent.expected_revision, result=stale_res, now=rec_now,
                )
            late_noop = PublicationService().record_connector_result(
                stale_conn, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=winner_rev, result=stale_res, now=rec_now,
            )
            assert late_noop["status"] == "LIVE"
            assert late_noop["revision"] == winner_rev
            assert publication_repository.observe_publication(
                stale_conn, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=rec_intent.expected_revision, status="LIVE",
                submitted_version=2, observed_version=2, external_reference="ota-123",
                observed_at=rec_now, evidence_refs=("proof-direct-old",),
            ) is None
            assert publication_repository.observe_publication(
                stale_conn, tenant_id=tenant, publication_id=claimed.publication_id,
                expected_revision=winner_rev, status="LIVE",
                submitted_version=2, observed_version=2, external_reference="ota-123",
                observed_at=rec_now, evidence_refs=("proof-direct-same",),
            ) is None

    with repo_db.connect(app_database_url) as verify_conn:
        with full_v1.store_transaction(verify_conn, tenant_id=tenant, actor_id=session.actor):
            ev_list = publication_repository.list_publication_evidence(
                verify_conn, tenant_id=tenant, publication_id=claimed.publication_id,
            )
            assert len(ev_list) == 1
            ev = ev_list[0]
            assert ev["tenant_id"] == tenant
            assert ev["publication_id"] == claimed.publication_id
            assert ev["service_version_id"] == version_id
            assert ev["business_key"] == claimed.business_key
            assert ev["desired_version"] == 2
            assert ev["observed_version"] == 2
            assert ev["source_revision"] == "2"
            assert ev["status"] == "LIVE"
            assert ev["external_reference"] == "ota-123"
            assert ev["publication_revision"] == winner_rev
            assert ev["evidence_refs"] == winner_refs
            ev_id = ev["event_id"]
        with pytest.raises(psycopg.Error, match="IMMUTABLE_RECORD"):
            with full_v1.store_transaction(verify_conn, tenant_id=tenant, actor_id=session.actor):
                verify_conn.execute(
                    "UPDATE outbox_event SET payload='{}'::jsonb WHERE tenant_id=%s AND id=%s",
                    (tenant, ev_id),
                )
        with full_v1.store_transaction(verify_conn, tenant_id=other["store"], actor_id=session.actor):
            assert publication_repository.list_publication_evidence(
                verify_conn, tenant_id=other["store"], publication_id=claimed.publication_id,
            ) == []
            assert publication_repository.list_publication_evidence(
                verify_conn, tenant_id=tenant, publication_id=claimed.publication_id,
            ) == []
    assert connector.write_calls == 1
