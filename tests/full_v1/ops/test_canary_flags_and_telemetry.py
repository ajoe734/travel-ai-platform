"""FV1-RECOVERY-CANARY（UCV-12）離線測試：分租戶開關、OTel 遙測、去識別化與告警。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import logging
from uuid import UUID

import pytest

from services.application.canary_gate import CANARY_LOGGER, CanaryBlockedError, CanaryGate
from services.application.http import Application, AuthenticatedContext, StaticSessionResolver
from services.authorization.errors import AuthorizationError
from services.ops.canary import (
    CanaryRegistry,
    ChannelFlag,
    assess_rollback_readiness,
)
from services.ops.delivery_metrics import DeliveryMetrics
from services.ops.identity_metrics import IdentityLinkMetrics
from services.ops.logging import structured_operation_log
from services.ops.operation_metrics import OperationMetrics
from services.ops.reconciliation_metrics import ReconciliationMetrics, Resolution
from services.ops.telemetry import (
    CROSS_TENANT_LOGGER,
    AlertThresholds,
    DualReplyAnomalyMetrics,
    RuntimeTelemetryCounters,
    TenantTelemetrySnapshot,
    evaluate_canary_alerts,
    observe_cross_tenant_rejection,
    otel_log_record,
    otel_span,
    to_otel_metrics,
)
from services.ops.transfer_metrics import TransferMetrics

T_A = str(UUID(int=101))
T_B = str(UUID(int=202))
NOW = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone.utc)
TRACE_ID = "0123456789abcdef0123456789abcdef"
SPAN_ID = "0123456789abcdef"
PARENT_SPAN_ID = "fedcba9876543210"
CORRELATION = {
    "thread_id": str(UUID(int=1)),
    "case_id": str(UUID(int=2)),
    "channel_session_id": str(UUID(int=3)),
    "event_id": str(UUID(int=4)),
    "owner_epoch": 3,
    "operation_ref": "booking:create:op-1",
}


def _snapshot(**overrides) -> TenantTelemetrySnapshot:
    base = dict(
        tenant_id=T_A,
        observed_at=NOW,
        identity=IdentityLinkMetrics(3, 1, 1, 1, 0),
        transfers=TransferMetrics(4, 1, 0, 1, 2, 0, 0),
        delivery=DeliveryMetrics(2, 2, 3.0, 1.0, (), 2, 1),
        operations=OperationMetrics(2, 0, 0, 0),
        reconciliations=(ReconciliationMetrics((Resolution("SUCCEEDED", 12.5),), None, None),),
        dual_reply=DualReplyAnomalyMetrics(0, 0),
        runtime=RuntimeTelemetryCounters(
            inbound_created=5,
            inbound_duplicates=2,
            inbound_continued=4,
            inbound_not_continued=1,
            stale_epoch_fenced=0,
            human_handling_fenced=1,
            stale_version_fenced=0,
            cross_tenant_rejections=0,
        ),
    )
    base.update(overrides)
    return TenantTelemetrySnapshot(**base)


def test_logging_redacts_audio_recording_transcript_prompt_and_model_output():
    sensitive = {
        "audio": "synthetic-audio-bytes",
        "audio_bytes": "raw-pcm",
        "recording": "rec-secret",
        "recording_url": "https://storage.invalid/secret.wav",
        "transcript": "synthetic traveler speech",
        "prompt": "system prompt secret",
        "model_output": "raw model answer",
        "raw_model_output": "raw model answer 2",
        "llm_response": "raw llm reply",
        "completion": "raw completion",
        "message_body": "hello private",
        "pii": "synthetic-id-number",
        "custom_audio_blob": "binary-secret-val",
        "my_transcript_chunk": "transcript-chunk-secret-val",
        "system_prompt_v2": "hidden-prompt-val",
        "cached_model_output": "cached-output-val",
        "last_llm_response": "last-llm-val",
        "recording_ref": "rec-ref-secret-val",
    }
    record = structured_operation_log(tenant_id=T_A, **CORRELATION, **sensitive)
    for key in ("tenant_id", *CORRELATION):
        assert record[key] == (T_A if key == "tenant_id" else CORRELATION[key])
    for key, raw_value in sensitive.items():
        assert record[key] == "[REDACTED]"
        assert raw_value not in json.dumps(list(record.values()))


def test_canary_registry_defaults_off_and_enforces_single_owner():
    empty = CanaryRegistry()
    assert empty.is_enabled(T_A, "LINE", environment="TEST") is False
    decision = empty.evaluate(T_A, "LINE", environment="TEST", **CORRELATION)
    assert (decision.allowed, decision.mode, decision.reason) == (False, "DISABLED", "DEFAULT_DISABLED")
    assert decision.log["thread_id"] == CORRELATION["thread_id"]
    assert decision.log["operation_ref"] == CORRELATION["operation_ref"]

    with pytest.raises(ValueError, match="單一 owner"):
        ChannelFlag(T_A, "LINE", "TEST", mode="ENABLED", single_owner=False)
    for bad in (
        dict(tenant_id="", channel="LINE", environment="TEST"),
        dict(tenant_id=" north", channel="LINE", environment="TEST"),
        dict(tenant_id=T_A, channel="line", environment="TEST"),
        dict(tenant_id=T_A, channel="LINE ", environment="TEST"),
        dict(tenant_id=T_A, channel="SMS", environment="TEST"),
        dict(tenant_id=T_A, channel="LINE", environment="DEV"),
        dict(tenant_id=T_A, channel="LINE", environment="TEST", mode="ON"),
        dict(tenant_id=T_A, channel="LINE", environment="TEST", single_owner=1),
        dict(tenant_id=T_A, channel="LINE", environment="TEST", policy_version=" "),
    ):
        with pytest.raises(ValueError):
            ChannelFlag(**bad)

    with pytest.raises(ValueError, match="重複"):
        CanaryRegistry([ChannelFlag(T_A, "LINE", "TEST"), ChannelFlag(T_A, "LINE", "TEST")])


def test_canary_stop_mutations_rollback_and_forward_fix_isolation():
    registry = CanaryRegistry([
        ChannelFlag(T_A, "LINE", "TEST", mode="ENABLED", single_owner=True, policy_version="v1"),
        ChannelFlag(T_A, "VOICE", "TEST", mode="ENABLED", single_owner=True, policy_version="v1"),
        ChannelFlag(T_B, "LINE", "TEST", mode="ENABLED", single_owner=True, policy_version="v1"),
    ])
    assert registry.evaluate(T_A, "LINE", environment="SANDBOX").reason == "ENVIRONMENT_MISMATCH"
    assert registry.is_enabled(T_A, "LINE", environment="TEST") is True

    stopped = registry.stop_mutations(T_A, "LINE", policy_version="v2")
    # 停寫只影響指定租戶與渠道。
    assert stopped.evaluate(T_A, "LINE", environment="TEST", action_kind="MUTATION").reason == "MUTATIONS_STOPPED"
    assert stopped.evaluate(T_A, "LINE", environment="TEST", action_kind="READ").allowed is True
    assert stopped.evaluate(T_A, "LINE", environment="TEST", action_kind="RECONCILE").allowed is True
    assert stopped.is_enabled(T_A, "VOICE", environment="TEST") is True
    assert stopped.is_enabled(T_B, "LINE", environment="TEST") is True
    # 原 registry 不可變。
    assert registry.is_enabled(T_A, "LINE", environment="TEST") is True

    # 回退前各種阻擋與向前修復判斷。
    assert assess_rollback_readiness(
        tenant_id=T_A, channel="LINE", mode="ENABLED",
        pending_count=0, unknown_count=0, in_flight_count=0,
        schema_compatible=True, external_committed=False,
    ).blockers == ("MUTATIONS_NOT_STOPPED",)

    blocked = assess_rollback_readiness(
        tenant_id=T_A, channel="LINE", mode="STOPPED",
        pending_count=1, unknown_count=None, in_flight_count=False,
        schema_compatible=None, external_committed=False,
    )
    assert blocked.action == "BLOCKED"
    assert blocked.can_rollback is False
    assert set(blocked.blockers) == {
        "PENDING_ACTIVE", "MISSING_UNKNOWN", "INVALID_IN_FLIGHT", "MISSING_SCHEMA_COMPATIBLE",
    }

    forward_fix = assess_rollback_readiness(
        tenant_id=T_A, channel="LINE", mode="STOPPED",
        pending_count=0, unknown_count=0, in_flight_count=0,
        schema_compatible=False, external_committed=True,
    )
    assert forward_fix.action == "FORWARD_FIX_REQUIRED"
    assert forward_fix.can_rollback is False
    assert set(forward_fix.blockers) == {"SCHEMA_INCOMPATIBLE", "EXTERNAL_COMMITTED"}

    with pytest.raises(ValueError, match="FORWARD_FIX_REQUIRED"):
        stopped.rollback(T_A, "LINE", assessment=forward_fix, policy_version="v3")

    ready = assess_rollback_readiness(
        tenant_id=T_A, channel="LINE", mode="STOPPED",
        pending_count=0, unknown_count=0, in_flight_count=0,
        schema_compatible=True, external_committed=False,
    )
    assert ready.can_rollback is True
    both_stopped = stopped.stop_mutations(T_B, "LINE", policy_version="v2")
    with pytest.raises(ValueError, match="不符"):
        both_stopped.rollback(T_B, "LINE", assessment=ready, policy_version="v3")
    with pytest.raises(ValueError, match="STOPPED"):
        registry.rollback(T_A, "LINE", assessment=ready, policy_version="v3")

    rolled_back = stopped.rollback(T_A, "LINE", assessment=ready, policy_version="v3")
    assert rolled_back.evaluate(T_A, "LINE", environment="TEST", action_kind="MUTATION").reason == "CHANNEL_DISABLED"
    assert rolled_back.evaluate(T_A, "LINE", environment="TEST", action_kind="RECONCILE").allowed is True


def test_otel_log_and_span_validate_ids_and_redact_sensitive_fields():
    record = otel_log_record(
        event_name="conversation.inbound",
        severity_text="INFO",
        trace_id=TRACE_ID,
        span_id=SPAN_ID,
        observed_at=NOW,
        tenant_id=T_A,
        transcript="private-speech",
        model_output="private-llm",
        **CORRELATION,
    )
    assert record["trace_id"] == TRACE_ID
    assert record["span_id"] == SPAN_ID
    assert record["attributes"]["travel.thread_id"] == CORRELATION["thread_id"]
    assert record["attributes"]["travel.case_id"] == CORRELATION["case_id"]
    assert record["attributes"]["travel.channel_session_id"] == CORRELATION["channel_session_id"]
    assert record["attributes"]["travel.event_id"] == CORRELATION["event_id"]
    assert record["attributes"]["travel.owner_epoch"] == CORRELATION["owner_epoch"]
    assert record["attributes"]["travel.operation_ref"] == CORRELATION["operation_ref"]
    assert record["attributes"]["travel.transcript"] == "[REDACTED]"
    assert record["attributes"]["travel.model_output"] == "[REDACTED]"

    span = otel_span(
        name="conversation.turn",
        trace_id=TRACE_ID,
        span_id=SPAN_ID,
        parent_span_id=PARENT_SPAN_ID,
        start_time=NOW,
        end_time=NOW + timedelta(milliseconds=250),
        status_code="OK",
        tenant_id=T_A,
        audio_bytes="secret-pcm",
        **CORRELATION,
    )
    assert span["end_time_unix_nano"] - span["start_time_unix_nano"] == 250_000_000
    assert span["attributes"]["travel.audio_bytes"] == "[REDACTED]"

    for bad_trace in ("0" * 32, "short", "ZZZZ" + "a" * 28, "user@example.invalid"):
        with pytest.raises(ValueError, match="trace_id"):
            otel_log_record(event_name="e", trace_id=bad_trace)
    for bad_span in ("0" * 16, "bad", "A" * 16):
        with pytest.raises(ValueError, match="span_id"):
            otel_log_record(event_name="e", span_id=bad_span)
    with pytest.raises(ValueError, match="end_time"):
        otel_span(
            name="op", trace_id=TRACE_ID, span_id=SPAN_ID,
            start_time=NOW, end_time=NOW - timedelta(seconds=1),
        )


def test_cross_tenant_rejection_telemetry_is_redacted_and_fail_safe(caplog):
    caplog.set_level(logging.WARNING, logger=CROSS_TENANT_LOGGER)
    record = observe_cross_tenant_rejection(
        T_A,
        outcome="CROSS_TENANT_REFERENCE_REJECTED",
        trace_id=TRACE_ID,
        foreign_tenant_id=T_B,
        email="private@example.invalid",
        case_id=CORRELATION["case_id"],
    )
    assert record is not None
    assert record["severity_text"] == "WARN"
    assert record["attributes"]["travel.tenant_id"] == T_A
    assert record["attributes"]["travel.outcome"] == "CROSS_TENANT_REFERENCE_REJECTED"
    assert T_B not in json.dumps(record)
    assert "private@example.invalid" not in json.dumps(record)
    assert len(caplog.records) == 1

    assert observe_cross_tenant_rejection(T_A, outcome="NOT_ALLOWED") is None
    assert observe_cross_tenant_rejection(" ", outcome="CROSS_TENANT_SCOPE_DENIED") is None
    assert observe_cross_tenant_rejection(T_A, trace_id="invalid") is None


def test_to_otel_metrics_covers_all_ucv12_dimensions_and_avoids_zero_on_empty_latency():
    points = to_otel_metrics(_snapshot())
    names = {p["name"] for p in points}
    assert {
        "travel.identity_links",
        "travel.inbound.continuation",
        "travel.inbound.events",
        "travel.delivery.dispatches",
        "travel.reply_fence.rejections",
        "travel.reply.dual_reply_anomalies",
        "travel.voice.transfers",
        "travel.operations.dispatches",
        "travel.security.cross_tenant_rejections",
        "travel.reconciliation.unknown_open_count",
        "travel.reconciliation.unknown_resolved_count",
        "travel.delivery.valid_samples",
        "travel.delivery.latency_avg_seconds",
        "travel.delivery.observation_delay_avg_seconds",
    } <= names
    # 無有效樣本時不得以 0.0 偽裝投遞延遲（V1-AT-048）。
    empty_points = to_otel_metrics(_snapshot(delivery=DeliveryMetrics(notifications_considered=1, valid_delivery_samples=0)))
    empty_names = {p["name"] for p in empty_points}
    assert "travel.delivery.latency_avg_seconds" not in empty_names
    assert "travel.delivery.observation_delay_avg_seconds" not in empty_names
    valid_point = next(p for p in empty_points if p["name"] == "travel.delivery.valid_samples")
    assert valid_point["value"] == 0


def test_evaluate_canary_alerts_maps_codes_severity_stop_and_owner_domains():
    assert evaluate_canary_alerts(_snapshot(), operational_alerts={}) == ()

    faulty = _snapshot(
        dual_reply=DualReplyAnomalyMetrics(1, 1),
        operations=OperationMetrics(1, 2, 0, 0),
        reconciliations=(ReconciliationMetrics((), 600.0, None),),
        runtime=RuntimeTelemetryCounters(stale_epoch_fenced=1, cross_tenant_rejections=3),
    )
    ops_alerts = {
        "overdue_reconciliation": [{"task_id": "t1"}],
        "inbox_exceptions": [{"inbox_event_id": "i1"}],
        "expired_execution_lease": [{"task_id": "t2"}],
        "stuck_publications": [{"publication_id": "p1"}],
    }
    alerts = evaluate_canary_alerts(
        faulty, thresholds=AlertThresholds(max_unknown_wait_seconds=300.0), operational_alerts=ops_alerts
    )
    by_code = {a.code: a for a in alerts}
    assert by_code["DUAL_REPLY_DETECTED"].owner_domain == "conversation_ownership"
    assert by_code["DUAL_REPLY_DETECTED"].stop_rollout is True
    assert by_code["CROSS_TENANT_REJECTION"].owner_domain == "tenant_isolation_boundary"
    assert by_code["CROSS_TENANT_REJECTION"].stop_rollout is True
    assert by_code["DUPLICATE_OPERATION_DISPATCH"].owner_domain == "execution_idempotency"
    assert by_code["DUPLICATE_OPERATION_DISPATCH"].stop_rollout is True
    assert by_code["UNKNOWN_OPERATION_OVERDUE"].owner_domain == "reconciliation_ops"
    assert by_code["UNKNOWN_OPERATION_OVERDUE"].stop_rollout is True
    assert by_code["STALE_OWNER_EPOCH_FENCED"].severity == "WARNING"
    assert by_code["STALE_OWNER_EPOCH_FENCED"].stop_rollout is False
    assert by_code["OVERDUE_RECONCILIATION"].owner_domain == "reconciliation_ops"
    assert by_code["INBOX_EXCEPTION"].owner_domain == "ingress_projection"
    assert by_code["EXPIRED_EXECUTION_LEASE"].owner_domain == "reconciliation_ops"
    assert by_code["STUCK_PUBLICATION"].owner_domain == "publication_delivery"
    assert by_code["STUCK_PUBLICATION"].stop_rollout is False


def test_canary_gate_and_http_cross_tenant_telemetry(caplog):
    caplog.set_level(logging.INFO, logger=CANARY_LOGGER)
    caplog.set_level(logging.WARNING, logger=CROSS_TENANT_LOGGER)
    ctx_a = AuthenticatedContext(
        T_A, {"actor_kind": "EMPLOYEE", "actor_id": str(UUID(int=9))},
        "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}),
    )
    registry = CanaryRegistry([ChannelFlag(T_A, "LINE", "TEST", mode="ENABLED", single_owner=True)])
    gate = CanaryGate(lambda: registry, environment="TEST")

    assert gate.check(ctx_a, channel="LINE", **CORRELATION).allowed is True
    with pytest.raises(PermissionError, match="cross-tenant"):
        gate.check(ctx_a, channel="LINE", target_tenant_id=T_B, **CORRELATION)

    registry = registry.stop_mutations(T_A, "LINE", policy_version="v2")
    with pytest.raises(CanaryBlockedError) as exc_info:
        gate.check(ctx_a, channel="LINE", action_kind="MUTATION", **CORRELATION)
    assert exc_info.value.decision.reason == "MUTATIONS_STOPPED"
    assert gate.check(ctx_a, channel="LINE", action_kind="RECONCILE", **CORRELATION).allowed is True

    # HTTP 邊界：CROSS_TENANT_REFERENCE_REJECTED 輸出 OTel 告警、CanaryBlockedError 轉 422。
    class CrossTenantWorkbench:
        def get_home_view(self, tenant_id):
            raise AuthorizationError("CROSS_TENANT_REFERENCE_REJECTED", "cross-tenant")

        def stop_work(self, tenant_id, work_id, *, reason, now):
            raise CanaryBlockedError(
                registry.evaluate(tenant_id, "LINE", environment="TEST", action_kind="MUTATION")
            )

    app = Application(
        sessions=StaticSessionResolver({"tok": ctx_a}),
        workbench=CrossTenantWorkbench(),
    )

    def call(method, path, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": BytesIO(raw),
            "HTTP_AUTHORIZATION": "Bearer tok",
        }
        status = []
        payload = json.loads(b"".join(app(environ, lambda s, h: status.append(int(s.split()[0])))))
        return status[0], payload

    st, payload = call("GET", "/v1/workbench/home")
    # AuthorizationError CROSS_TENANT_REFERENCE_REJECTED 依既有防枚舉契約回傳 404。
    assert st == 404 and payload["code"] == "CROSS_TENANT_REFERENCE_REJECTED"
    cross_records = [r for r in caplog.records if r.name == CROSS_TENANT_LOGGER]
    assert len(cross_records) == 2
    assert cross_records[-1].msg["attributes"]["travel.outcome"] == "CROSS_TENANT_REFERENCE_REJECTED"

    st, payload = call("POST", f"/v1/workbench/works/{UUID(int=77)}/stop", {"reason": "drill"})
    assert st == 422 and payload["code"] == "CANARY_MUTATIONS_STOPPED"
