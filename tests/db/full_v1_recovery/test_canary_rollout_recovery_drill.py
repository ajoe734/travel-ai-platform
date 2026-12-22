"""FV1-RECOVERY-CANARY（UCV-12）：隔離 PostgreSQL 16 分租戶放量、遙測告警、還原重播與回退演練。

僅使用合成資料、標記之隔離雙庫（pg_dump／pg_restore）、非管理員 app_role RLS；
不連線外部供應商、不部署、不修改正式環境。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
from uuid import UUID, uuid4

import psycopg
import pytest

from connectors.idempotency import request_hash
from db.repository import (
    billing_repository as billing,
    conversation_repository,
    db,
    execution_repository as execution,
    full_v1,
    ops_repository,
)
from scripts.full_v1_recovery import (
    BILLING_CONTRACT_ID,
    BILLING_CURRENCY_SCALE_REF,
    _NoOpContinuationResolver,
    _build_text_verifier,
)
from services.application.canary_gate import CanaryBlockedError, CanaryGate
from services.application.http import AuthenticatedContext
from services.conversations.ingress import receive_verified_text_inbound
from services.conversations.ownership import apply_thread_event, locked_lease
from services.ops.canary import CanaryRegistry, ChannelFlag, assess_rollback_readiness
from services.ops.retirement import RetirementEvidence, assess_retirement_inventory
from services.ops.telemetry import (
    CROSS_TENANT_LOGGER,
    AlertThresholds,
    RuntimeTelemetryCounters,
    collect_tenant_telemetry,
    detect_dual_reply_anomalies,
    evaluate_canary_alerts,
    to_otel_metrics,
)
from tests.db.full_v1_acceptance.cross_channel import ai_reply, append, human_reply, message, open_channel
from tests.db.full_v1_recovery.test_owner_lease_restore import (
    _claimed_thread,
    _dump_and_restore,
    _prepare_source,
    _store,
)
from tests.db.full_v1_recovery.test_restore_rehearsal import recovery_sandbox  # noqa: F401
from tests.db.full_v1_schema.test_thread import uid

NOW = datetime(2026, 1, 1, 0, 10, 0, tzinfo=timezone.utc)
SEED_TIME = "2026-01-01T00:00:00+00:00"
UNKNOWN_AT = "2026-01-01T00:00:01+00:00"
RESOLVED_AT = "2026-01-01T00:10:00+00:00"


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    """覆寫 tests/db/conftest.py 自動遷移，僅在標記之隔離來源庫執行遷移。"""


def _seed_web_inbound(conn, *, tenant_id: str, actor_id: str, source_event_id: str, text: str) -> dict:
    account_id, thread_id, conversation_id, session_id = uid(), uid(), uid(), uid()
    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
        conn.execute(
            "INSERT INTO source_account (tenant_id,id,source_id,channel) VALUES (%s,%s,%s,'WEB')",
            (tenant_id, account_id, uid()),
        )
        conversation_repository.register_session(
            conn,
            thread_id=thread_id,
            conversation_id=conversation_id,
            session_id=session_id,
            account_id=account_id,
            channel="WEB",
            external_ref=conversation_id,
            provider_ref=session_id,
            case_ids=[],
        )
    event_id = uid()
    verifier = _build_text_verifier(
        tenant_id=tenant_id,
        account_id=account_id,
        thread_id=thread_id,
        conversation_id=conversation_id,
        session_id=session_id,
        actor_id=actor_id,
        source_event_id=source_event_id,
        text=text,
        now=SEED_TIME,
    )
    acks: list[str] = []
    result = receive_verified_text_inbound(
        conn,
        verifier=verifier,
        raw_event={"opaque": f"canary-drill-{source_event_id}"},
        resolver=_NoOpContinuationResolver(),
        inbox_event_id=uid(),
        processed_at=SEED_TIME,
        acknowledge=lambda receipt: acks.append(receipt.outcome),
        event_id=event_id,
        canonical_projection=True,
    )
    assert result.receipt.outcome == "CREATED" and acks == ["CREATED"]
    return {
        "account_id": account_id,
        "thread_id": thread_id,
        "conversation_id": conversation_id,
        "session_id": session_id,
        "actor_id": actor_id,
        "source_event_id": source_event_id,
        "text": text,
        "event_id": event_id,
        "inbox_event_id": result.receipt.inbox_event_id,
    }


def _replay_web_inbound(conn, seeded: dict):
    verifier = _build_text_verifier(
        tenant_id=seeded["tenant_id"],
        account_id=seeded["account_id"],
        thread_id=seeded["thread_id"],
        conversation_id=seeded["conversation_id"],
        session_id=seeded["session_id"],
        actor_id=seeded["actor_id"],
        source_event_id=seeded["source_event_id"],
        text=seeded["text"],
        now=SEED_TIME,
    )
    return receive_verified_text_inbound(
        conn,
        verifier=verifier,
        raw_event={"opaque": f"canary-drill-{seeded['source_event_id']}"},
        resolver=_NoOpContinuationResolver(),
        inbox_event_id=uid(),
        processed_at=RESOLVED_AT,
        acknowledge=lambda _receipt: None,
        event_id=uid(),
        canonical_projection=True,
    )


def _seed_unknown_task(conn, tenant_id: str, actor_id: str, work_id: str) -> tuple[str, str]:
    task_id, attempt_id = uid(), uid()
    digest = "a" * 64
    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
        execution.create_execution_task(
            conn,
            tenant_id=tenant_id,
            task_id=task_id,
            work_id=work_id,
            kind="ACTION",
            operation="supplier.booking.create",
            business_key=f"canary-booking:{task_id}",
            request_hash=digest,
            request_snapshot={"note": "synthetic-canary-request"},
            postcondition_version="v1",
            postcondition={},
        )
        execution.record_attempt(
            conn,
            tenant_id=tenant_id,
            task_id=task_id,
            attempt_id=attempt_id,
            attempt_no=1,
            attempt_kind="DISPATCH",
            fence_token=1,
            request_hash=digest,
            request_ref="synthetic-ref",
            started_at=SEED_TIME,
        )
        execution.append_observation(
            conn,
            tenant_id=tenant_id,
            attempt_id=attempt_id,
            sequence=1,
            observed_at=UNKNOWN_AT,
            outcome="UNKNOWN",
            transport_result="TIMEOUT",
            external_ref="synthetic-ext",
            evidence_ref="synthetic-evi",
        )
    return task_id, attempt_id


def _seed_fee(conn, tenant_id: str, actor_id: str, business_key: str, amount: int) -> dict:
    version_id, fee_id = uid(), uid()
    terms = {"case": amount}
    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
        billing.create_contract_version(
            conn,
            tenant_id=tenant_id,
            contract_version_id=version_id,
            contract_id=BILLING_CONTRACT_ID,
            version=1,
            terms=terms,
            terms_hash=hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest(),
            currency="TWD",
            currency_scale_ref=BILLING_CURRENCY_SCALE_REF,
            effective_at=SEED_TIME,
        )
        payload = {"business_key": business_key, "amount_minor_units": amount}
        fee = billing.record_business_fee(
            conn,
            tenant_id=tenant_id,
            fee_id=fee_id,
            contract_version_id=version_id,
            business_key=business_key,
            request_hash=request_hash(payload),
            usage_kind="CASE",
            usage_quantity=1,
            unit="case",
            amount_minor_units=amount,
            currency="TWD",
            currency_scale_ref=BILLING_CURRENCY_SCALE_REF,
            occurred_at=SEED_TIME,
            evidence={"drill": "FV1-RECOVERY-CANARY"},
        )
    return {"fee_id": str(fee["id"]), "version_id": version_id, "payload": payload, "amount": amount}


def test_isolated_pg16_canary_enable_stop_restore_reconcile_rollback_and_forward_fix(
    recovery_sandbox, caplog
):
    caplog.set_level(logging.WARNING, logger=CROSS_TENANT_LOGGER)
    pair = _prepare_source(recovery_sandbox)
    north_id, south_id = pair.north["store"], pair.south["store"]
    actor = pair.actor
    fee_key = "canary:billing:drill-1"

    with db.connect(pair.source_dsn) as conn:
        side_a = _claimed_thread(conn, pair.north, actor, steps=0)
        inbound_a = dict(
            _seed_web_inbound(
                conn,
                tenant_id=north_id,
                actor_id=actor,
                source_event_id="canary-ev-north-1",
                text="合成旅客詢問 A",
            ),
            tenant_id=north_id,
        )
        inbound_b = dict(
            _seed_web_inbound(
                conn,
                tenant_id=south_id,
                actor_id=actor,
                source_event_id="canary-ev-south-1",
                text="合成旅客詢問 B",
            ),
            tenant_id=south_id,
        )
        task_a, attempt_a = _seed_unknown_task(conn, north_id, actor, pair.north["work"])
        fee_a = _seed_fee(conn, north_id, actor, fee_key, 500)
        fee_b = _seed_fee(conn, south_id, actor, fee_key, 750)

    # 1. 預設關閉 -> 僅對 tenant_a（單一 owner）啟用 -> tenant_b 維持關閉。
    registry = CanaryRegistry()
    assert registry.is_enabled(north_id, "WEB", environment="TEST") is False
    assert registry.is_enabled(south_id, "WEB", environment="TEST") is False

    registry = registry.with_flag(
        ChannelFlag(north_id, "WEB", "TEST", mode="ENABLED", single_owner=True, policy_version="v1")
    )
    registry = registry.with_flag(
        ChannelFlag(north_id, "VOICE", "TEST", mode="ENABLED", single_owner=True, policy_version="v1")
    )
    assert registry.is_enabled(north_id, "WEB", environment="TEST") is True
    assert registry.is_enabled(south_id, "WEB", environment="TEST") is False

    # 2. 停止 tenant_a WEB 新 mutation，保留查詢與查核。
    registry = registry.stop_mutations(north_id, "WEB", policy_version="v2")
    ctx_a = AuthenticatedContext(
        north_id, {"actor_kind": "EMPLOYEE", "actor_id": actor}, "MERCHANT_USER", frozenset()
    )
    gate = CanaryGate(lambda: registry, environment="TEST")
    with pytest.raises(CanaryBlockedError) as blocked_err:
        gate.check(ctx_a, channel="WEB", action_kind="MUTATION", thread_id=inbound_a["thread_id"])
    assert blocked_err.value.decision.reason == "MUTATIONS_STOPPED"
    assert gate.check(ctx_a, channel="WEB", action_kind="READ").allowed is True
    assert gate.check(ctx_a, channel="WEB", action_kind="RECONCILE").allowed is True
    assert registry.is_enabled(north_id, "VOICE", environment="TEST") is True

    # 回退前因 UNKNOWN 未清零而必須阻擋。
    pre_check = assess_rollback_readiness(
        tenant_id=north_id,
        channel="WEB",
        mode="STOPPED",
        pending_count=0,
        unknown_count=1,
        in_flight_count=0,
        schema_compatible=True,
        external_committed=False,
    )
    assert pre_check.action == "BLOCKED" and "UNKNOWN_ACTIVE" in pre_check.blockers

    # 3. 隔離雙庫 pg_dump / pg_restore。
    timings = _dump_and_restore(pair.cfg)
    assert timings["pg_dump"] >= 0 and timings["pg_restore"] >= 0

    # 4. 還原後核對：單一 owner 租約、遙測告警、重播去重、計費冪等與跨店隔離。
    with db.connect(pair.target_dsn) as conn:
        with full_v1.store_transaction(conn, tenant_id=north_id, actor_id=actor):
            restored_lease = locked_lease(conn, side_a.thread["id"])
            assert restored_lease["owner_epoch"] == 1 and restored_lease["state"] == "AI_ACTIVE"
            snap_before = collect_tenant_telemetry(
                conn,
                tenant_id=north_id,
                now=NOW,
                task_ids=[task_a],
                unknown_task_ids=[task_a],
                runtime=RuntimeTelemetryCounters(inbound_created=1, cross_tenant_rejections=0),
            )
            metric_names = {p["name"] for p in to_otel_metrics(snap_before)}
            assert "travel.reconciliation.unknown_open_max_wait_seconds" in metric_names
            assert "travel.reply.dual_reply_anomalies" in metric_names
            assert "travel.security.cross_tenant_rejections" in metric_names
            assert "travel.delivery.latency_avg_seconds" not in metric_names  # 無樣本不填 0.0
            ops_alerts = ops_repository.operational_alerts(
                conn, tenant_id=north_id, now=RESOLVED_AT, stale_before=RESOLVED_AT
            )
            alerts = evaluate_canary_alerts(
                snap_before,
                thresholds=AlertThresholds(max_unknown_wait_seconds=300.0),
                operational_alerts=ops_alerts,
            )
            overdue = next(a for a in alerts if a.code == "UNKNOWN_OPERATION_OVERDUE")
            assert overdue.stop_rollout is True and overdue.owner_domain == "reconciliation_ops"

        # 正式對話收件重播兩次 -> DUPLICATE 且無新增事件與 outbox。
        with full_v1.store_transaction(conn, tenant_id=north_id, actor_id=actor):
            ev_before = conn.execute(
                "SELECT count(*) FROM conversation_event WHERE thread_id=%s", (inbound_a["thread_id"],)
            ).fetchone()[0]
            ob_before = conn.execute(
                "SELECT count(*) FROM outbox_event WHERE aggregate_id=%s", (inbound_a["thread_id"],)
            ).fetchone()[0]
            assert ob_before >= 1
        for _ in range(2):
            replay = _replay_web_inbound(conn, inbound_a)
            assert replay.receipt.outcome == "DUPLICATE"
            assert replay.receipt.inbox_event_id == inbound_a["inbox_event_id"]
        with full_v1.store_transaction(conn, tenant_id=north_id, actor_id=actor):
            ev_after = conn.execute(
                "SELECT count(*) FROM conversation_event WHERE thread_id=%s", (inbound_a["thread_id"],)
            ).fetchone()[0]
            ob_after = conn.execute(
                "SELECT count(*) FROM outbox_event WHERE aggregate_id=%s", (inbound_a["thread_id"],)
            ).fetchone()[0]
            assert (ev_after, ob_after) == (ev_before, ob_before)

        # 計費同鍵重播 -> 回傳原 fee_id，無重複計費。
        with full_v1.store_transaction(conn, tenant_id=north_id, actor_id=actor):
            replayed_fee = billing.record_business_fee(
                conn,
                tenant_id=north_id,
                fee_id=uid(),
                contract_version_id=fee_a["version_id"],
                business_key=fee_key,
                request_hash=request_hash(fee_a["payload"]),
                usage_kind="CASE",
                usage_quantity=1,
                unit="case",
                amount_minor_units=fee_a["amount"],
                currency="TWD",
                currency_scale_ref=BILLING_CURRENCY_SCALE_REF,
                occurred_at=SEED_TIME,
                evidence={"drill": "replay"},
            )
            assert str(replayed_fee["id"]) == fee_a["fee_id"]

        # 跨租戶隔離探測：tenant_b 看不到 tenant_a 的對話、計費與任務。
        with full_v1.store_transaction(conn, tenant_id=south_id, actor_id=actor):
            assert conn.execute(
                "SELECT count(*) FROM conversation_event WHERE id=%s", (inbound_a["event_id"],)
            ).fetchone()[0] == 0
            south_fee_ids = [
                str(r[0]) for r in conn.execute(
                    "SELECT id FROM business_fee_charge WHERE business_key=%s", (fee_key,)
                ).fetchall()
            ]
            assert south_fee_ids == [fee_b["fee_id"]]
            assert inbound_b["event_id"] != inbound_a["event_id"]

        ctx_b = AuthenticatedContext(
            south_id, {"actor_kind": "EMPLOYEE", "actor_id": actor}, "MERCHANT_USER", frozenset()
        )
        with pytest.raises(PermissionError, match="cross-tenant"):
            gate.check(ctx_b, channel="WEB", target_tenant_id=north_id)
        assert any(r.name == CROSS_TENANT_LOGGER for r in caplog.records)

        # 5. 查核 UNKNOWN -> SUCCEEDED，驗證回退與向前修復兩條路徑。
        with full_v1.store_transaction(conn, tenant_id=north_id, actor_id=actor):
            execution.append_observation(
                conn,
                tenant_id=north_id,
                attempt_id=attempt_a,
                sequence=2,
                observed_at=RESOLVED_AT,
                outcome="SUCCEEDED",
                transport_result="RESPONSE_RECEIVED",
                external_ref="synthetic-ext",
                evidence_ref="synthetic-evi-2",
            )
            snap_after = collect_tenant_telemetry(
                conn,
                tenant_id=north_id,
                now=NOW,
                task_ids=[task_a],
                unknown_task_ids=[task_a],
                runtime=RuntimeTelemetryCounters(cross_tenant_rejections=1),
            )
            assert snap_after.reconciliations[0].open_wait_seconds is None
            assert snap_after.reconciliations[0].resolved[0].wait_seconds == 599.0
            cross_alerts = evaluate_canary_alerts(snap_after)
            assert any(
                a.code == "CROSS_TENANT_REJECTION"
                and a.stop_rollout is True
                and a.owner_domain == "tenant_isolation_boundary"
                for a in cross_alerts
            )

    # Path A: 尚未外部成交且 schema 相容 -> 可回退至 DISABLED。
    rollback_ok = assess_rollback_readiness(
        tenant_id=north_id,
        channel="WEB",
        mode="STOPPED",
        pending_count=0,
        unknown_count=0,
        in_flight_count=0,
        schema_compatible=True,
        external_committed=False,
    )
    assert rollback_ok.can_rollback is True
    rolled_back = registry.rollback(north_id, "WEB", assessment=rollback_ok, policy_version="v3")
    assert rolled_back.evaluate(north_id, "WEB", environment="TEST", action_kind="MUTATION").reason == "CHANNEL_DISABLED"

    # Path B: 外部已成交或 schema 不相容 -> 強制向前修復，禁止回退。
    forward_fix = assess_rollback_readiness(
        tenant_id=north_id,
        channel="WEB",
        mode="STOPPED",
        pending_count=0,
        unknown_count=0,
        in_flight_count=0,
        schema_compatible=False,
        external_committed=True,
    )
    assert forward_fix.action == "FORWARD_FIX_REQUIRED"
    with pytest.raises(ValueError, match="FORWARD_FIX_REQUIRED"):
        registry.rollback(north_id, "WEB", assessment=forward_fix, policy_version="v4")

    # 6. 退役盤點守衛：尚有 caller 或無現場零流量證據時維持相容、不可刪除。
    review = assess_retirement_inventory(
        [
            RetirementEvidence(
                tenant_id=north_id,
                channel="WEB",
                assessment_id="drill-batch-1",
                remaining_callers=1,
                traffic_source="STATIC",
                calls=None,
                in_flight=0,
                pending=0,
                unknown=0,
                writes_stopped=True,
                migration_verified=True,
                replay_verified=True,
                rollback_verified=True,
            )
        ],
        expected=[(north_id, "WEB", "drill-batch-1")],
    )
    assert review.ready_for_review is False


def test_pg16_dual_reply_anomaly_detection_and_clean_single_owner_baseline(recovery_sandbox):
    pair = _prepare_source(recovery_sandbox)
    north_id, actor = pair.north["store"], pair.actor

    with db.connect(pair.source_dsn) as conn:
        side = _claimed_thread(conn, pair.north, actor, steps=0)
        with _store(conn, side):
            lease = locked_lease(conn, side.thread["id"])
            binding, account, _ = open_channel(conn, pair.north, lease, "LINE", uid())
            first_inbound = message(pair.north, binding, 1)
            assert append(conn, binding, account, first_inbound) == "CREATED"
            first_ai = ai_reply(pair.north, binding, 2, causation_id=first_inbound["event_id"])
            assert append(conn, binding, account, first_ai) == "CREATED"

            # 推進至 epoch 4 HUMAN_ACTIVE，並寫入合法真人回覆。
            for ev in side.events:
                apply_thread_event(conn, ev, read_evidence=lambda *_: side.proof)
            first_human = human_reply(
                pair.north,
                binding,
                3,
                actor=actor,
                epoch=4,
                owner_revision=0,
                cause=first_inbound["event_id"],
            )
            assert append(conn, binding, account, first_human) == "CREATED"

            # 基準：epoch 1 AI_ACTIVE 只有 AI_RESPONSE，epoch 4 HUMAN_ACTIVE 只有 HUMAN_RESPONSE -> 零異常。
            clean = detect_dual_reply_anomalies(conn, tenant_id=north_id)
            assert clean.total_anomalies == 0

            # 正式入口必須攔截 HUMAN_ACTIVE 狀態下的 AI_RESPONSE。
            late_ai = ai_reply(pair.north, binding, 4, causation_id=first_inbound["event_id"])
            late_ai["owner_epoch"] = 4
            with pytest.raises(PermissionError):
                append(conn, binding, account, late_ai)

            # 模擬繞過應用層防線的合成異常資料（保留全部 0015 觸發器與約束，不關閉觸發器），
            # 驗證 detect_dual_reply_anomalies 與 evaluate_canary_alerts 能精確攔下並定位責任域。
            conn.execute(
                """
                INSERT INTO conversation_event
                    (tenant_id, thread_id, conversation_id, account_id, inbox_id, envelope)
                VALUES (%s, %s, %s, %s, NULL, %s::jsonb)
                """,
                (
                    north_id,
                    binding["thread"]["id"],
                    binding["conversation"]["id"],
                    account,
                    json.dumps(late_ai),
                ),
            )
            anomalies = detect_dual_reply_anomalies(conn, tenant_id=north_id)
            assert anomalies.ai_reply_non_ai_lease == 1
            assert anomalies.same_epoch_ai_and_human_replies == 1
            assert anomalies.total_anomalies == 2

            snap = collect_tenant_telemetry(conn, tenant_id=north_id, now=NOW)
            alerts = evaluate_canary_alerts(snap)
            dual = next(a for a in alerts if a.code == "DUAL_REPLY_DETECTED")
            assert dual.severity == "CRITICAL"
            assert dual.stop_rollout is True
            assert dual.owner_domain == "conversation_ownership"
