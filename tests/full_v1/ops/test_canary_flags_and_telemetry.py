"""FV1-RECOVERY-CANARY（UCV-12）離線測試：分租戶開關、正式入口閘門、OTel 遙測與告警。

閘門案例經正式 Application 與 ThreadRuntime，只替換 PG 讀寫。真實資料列判定與寫入見
tests/db/full_v1_recovery/test_canary_thread_gate.py。
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
from types import SimpleNamespace
from uuid import UUID

from psycopg.pq import TransactionStatus
import pytest

from services.application import threads
from services.application.http import Application, AuthenticatedContext, StaticSessionResolver
from services.authorization.errors import AuthorizationError
from services.conversations.agent import View
from services.conversations.ingress import ChannelAccount
from services.ops.canary import (
    CanaryRegistry,
    ChannelFlag,
    UnresolvedOperations,
    assess_rollback_readiness,
    measure_unresolved,
)
from services.ops.delivery_metrics import DeliveryMetrics
from services.ops.identity_metrics import IdentityLinkMetrics
from services.ops.inbound_metrics import observe_text_inbound
from services.ops.logging import structured_operation_log
from services.ops.operation_metrics import OperationMetrics, observe_operation_receipt
from services.ops.reconciliation_metrics import ReconciliationMetrics, Resolution
from services.ops.reply_fence_metrics import observe_rejection
from services.ops.telemetry import (
    AlertThresholds,
    DualReplyAnomalyMetrics,
    RuntimeTelemetryCounters,
    TelemetryHandler,
    TenantTelemetrySnapshot,
    evaluate_canary_alerts,
    to_otel_metrics,
)
from services.ops.transfer_metrics import TransferMetrics
from services.voice.gateway_store import GatewayStore
from tests.full_v1.application.test_http_entrypoint import call

T_A = str(UUID(int=101))
T_B = str(UUID(int=202))
ACTOR = str(UUID(int=9))
THREAD, SESSION, CASE = (str(UUID(int=n)) for n in (1, 3, 2))
PATH = f"/v1/threads/{THREAD}/"
NOW = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone.utc)
CORRELATION = {
    "thread_id": THREAD,
    "case_id": CASE,
    "channel_session_id": SESSION,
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


def _flag(tenant=T_A, channel="LINE", mode="ENABLED", environment="MOCK", **changes):
    return ChannelFlag(tenant, channel, environment, mode=mode, single_owner=True, **changes)


def test_registry_defaults_off_and_requires_explicit_single_owner():
    decision = CanaryRegistry().evaluate(T_A, "LINE", environment="MOCK")
    assert (decision.allowed, decision.reason) == (False, "DEFAULT_DISABLED")
    with pytest.raises(ValueError, match="單一 owner"):
        ChannelFlag(T_A, "LINE", "MOCK", mode="ENABLED")
    for bad in (dict(tenant_id=""), dict(tenant_id=" north"), dict(channel="line"), dict(channel="DIRECT"),
                dict(environment="DEV"), dict(mode="ON"), dict(single_owner=1), dict(policy_version=" ")):
        with pytest.raises(ValueError):
            ChannelFlag(**(dict(tenant_id=T_A, channel="LINE", environment="MOCK") | bad))
    with pytest.raises(ValueError, match="重複"):
        CanaryRegistry([_flag(), _flag()])


def test_stop_is_scoped_and_rollback_needs_current_drained_evidence():
    registry = CanaryRegistry([_flag(), _flag(channel="VOICE"), _flag(T_B)])
    assert registry.evaluate(T_A, "LINE", environment="SANDBOX").reason == "ENVIRONMENT_MISMATCH"
    stopped = registry.stop_mutations(T_A, "LINE", policy_version="v2")
    assert stopped.evaluate(T_A, "LINE", environment="MOCK").reason == "MUTATIONS_STOPPED"
    assert stopped.evaluate(T_A, "VOICE", environment="MOCK").allowed
    assert stopped.evaluate(T_B, "LINE", environment="MOCK").allowed
    assert registry.evaluate(T_A, "LINE", environment="MOCK").allowed  # 原登錄表不變

    clear = dict(unresolved=UnresolvedOperations(0, 0, 0), schema_compatible=True, external_committed=False)
    flag = stopped.flag(T_A, "LINE")
    assert assess_rollback_readiness(_flag(), **clear).blockers == ("MUTATIONS_NOT_STOPPED",)
    blocked = assess_rollback_readiness(flag, unresolved=UnresolvedOperations(1, None, False),
                                        schema_compatible=None, external_committed=None)
    assert (blocked.action, blocked.blockers) == ("BLOCKED", (
        "PENDING", "MISSING_UNKNOWN", "INVALID_IN_FLIGHT",
        "MISSING_SCHEMA_COMPATIBLE", "MISSING_EXTERNAL_COMMITTED"))
    forward = assess_rollback_readiness(flag, **(clear | dict(schema_compatible=False, external_committed=True)))
    assert (forward.action, forward.blockers) == (
        "FORWARD_FIX_REQUIRED", ("SCHEMA_INCOMPATIBLE", "EXTERNAL_COMMITTED"))
    for assessment in (blocked, forward):
        with pytest.raises(ValueError, match=assessment.action):
            stopped.rollback(assessment, policy_version="v3")

    ready = assess_rollback_readiness(flag, **clear)
    # 判定後又改過設定，舊判定不能沿用。
    with pytest.raises(ValueError, match="已變更"):
        stopped.stop_mutations(T_A, "LINE", policy_version="v2b").rollback(ready, policy_version="v3")
    rolled_back = stopped.rollback(ready, policy_version="v3")
    assert rolled_back.evaluate(T_A, "LINE", environment="MOCK").reason == "CHANNEL_DISABLED"
    assert rolled_back.evaluate(T_A, "VOICE", environment="MOCK").allowed


@pytest.mark.parametrize("status,receipt,session,expected", [
    ("REQUESTED", None, "TRANSFERRING", (1, 0, 0)),
    ("RINGING", "ring", "TRANSFERRING", (1, 0, 0)),
    ("REQUESTED", None, "CLOSED", (1, 0, 0)),  # 掛斷不等於轉接有結果
    ("FAILED", None, "ACTIVE", (0, 0, 0)),
    ("CONNECTED", "result", "CLOSED", (0, 0, 0)),
    ("CONNECTED", None, "CLOSED", (0, 1, 0)),
    ("CONNECTED", "result", "ACTIVE", (0, 1, 0)),
    ("NOT_A_TRANSFER_STATE", None, "ACTIVE", (0, 1, 0)),
])
def test_unresolved_includes_transfers_without_trusted_terminal(status, receipt, session, expected):
    """只替換 PG 回應。資料表約束擋下的狀態只能在此驗證，正式寫入見 test_canary_thread_gate.py。"""
    def execute(sql, params=()):
        rows = [(str(UUID(int=5)), status, receipt, SESSION, session)] if "FROM voice_transfer" in sql else []
        one = (T_A,) if "current_setting" in sql else (0,)
        return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: one)

    conn = SimpleNamespace(execute=execute, info=SimpleNamespace(transaction_status=TransactionStatus.INTRANS))
    found = measure_unresolved(conn, tenant_id=T_A)
    assert (found.pending, found.unknown, found.in_flight) == expected
    assessment = assess_rollback_readiness(_flag(mode="STOPPED"), unresolved=found,
                                           schema_compatible=True, external_committed=False)
    assert assessment.action == ("BLOCKED" if any(expected) else "ROLLBACK_READY")


class _Conn:
    """只回答閘門的渠道查詢。"""

    def __init__(self, channel):
        self.channel = channel

    def execute(self, sql, params):
        assert params[0] == T_A and ("channel_session" in sql or "source_account" in sql)
        return SimpleNamespace(fetchone=lambda: self.channel and (self.channel,))


def _binding():
    def ref(value):
        return dict(tenant_id=T_A, id=value)
    return dict(tenant_id=T_A, environment="MOCK", thread=ref(THREAD), session=ref(SESSION), case=ref(CASE),
                owner_epoch=3)


def _receipt(status, binding=None):
    return SimpleNamespace(read_binding=binding or _binding(), result=dict(status=status))


@pytest.fixture
def entry(monkeypatch):
    """正式 HTTP 入口。各業務步驟以失敗的替身證明閘門先行。"""
    context = AuthenticatedContext(T_A, dict(actor_kind="EMPLOYEE", actor_id=ACTOR), "MERCHANT_USER",
                                   frozenset({"workbench:read", "workbench:write"}))
    state = SimpleNamespace(channel="LINE", registry=CanaryRegistry(), environment="MOCK", reached=[], receipts=[])
    session = dict(session=dict(tenant_id=T_A, id=SESSION), conversation="room", status="ACTIVE",
                   case=dict(tenant_id=T_A, id=CASE))
    cause = dict(event_id=str(UUID(int=4)), event_type="INBOUND_MESSAGE", case=session["case"],
                 session=session["session"], visibility="traveler_visible")
    history = dict(thread=dict(tenant_id=T_A, id=THREAD), sessions=[session], events=[cause],
                   conversations=[dict(conversation="room", channel_type="VOICE")])
    monkeypatch.setattr(threads.full_v1, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(threads.repository, "scope", lambda conn: (T_A, state.environment))
    monkeypatch.setattr(threads.ownership, "locked_lease", lambda *a, **kw: dict(state="AI_ACTIVE", handoff_attempt=None))
    monkeypatch.setattr(threads.text, "load_text_thread_state", lambda *a, **kw: history)

    def reach(name, result=None):
        def step(*args, **kwargs):
            state.reached.append(name)
            return result
        return step

    def run_turn(*, transaction, read, **options):
        with transaction() as conn:
            state.view = read(conn)
        state.reached.append("model")
        return dict(binding=state.view.binding, output={})

    monkeypatch.setattr(threads.agent, "run_turn", run_turn)
    monkeypatch.setattr(threads.ownership, "apply_thread_event",
                        reach("lease", dict(state="AI_RESUME_PENDING", owner_epoch=4)))
    monkeypatch.setattr(threads.ThreadRuntime, "project", reach("read", {}))
    route = SimpleNamespace(account=ChannelAccount(T_A, str(UUID(int=5)), "MOCK", "line", ACTOR))

    def view(conn):
        return View(_binding(), [], ["proposal"], state.receipts)

    def app(**changes):
        runtime = threads.ThreadRuntime(
            lambda: nullcontext(_Conn(state.channel)), lambda *_: True, state.environment,
            channels=lambda *_: route, replies=reach("replies"), voice=reach("voice"),
            turns=lambda *_: dict(read=view), canary=lambda: state.registry)
        return Application(sessions=StaticSessionResolver({"merchant": context}), workbench=None,
                           threads=replace(runtime, **changes))

    state.app = app

    def past_the_gate(conn):
        state.reached.append("inbound")
        raise TimeoutError

    monkeypatch.setattr(threads.ownership, "database_now", past_the_gate)
    return state


MUTATIONS = {
    "inbound": dict(provider="line", payload="private-text", signature="private-signature"),
    "turn": dict(session_id=SESSION),
    "reply": dict(expected_epoch=3, causation_id=str(UUID(int=4)), text="private-text"),
    "transfer": dict(session_id=SESSION),
}


def _send(entry, action, **changes):
    headers = {"HTTP_IDEMPOTENCY_KEY": str(UUID(int=77))}
    return call(entry.app(**changes), "POST", PATH + action, body=MUTATIONS[action], headers=headers)[:2]


@pytest.mark.parametrize("action", MUTATIONS)
def test_formal_entry_blocks_new_operations_unless_this_tenant_channel_is_enabled(entry, action):
    enabled = CanaryRegistry([_flag()])
    for registry in (CanaryRegistry(), CanaryRegistry([_flag(T_B), _flag(channel="VOICE")]),
                     CanaryRegistry([_flag(environment="SANDBOX")]),
                     enabled.stop_mutations(T_A, "LINE", policy_version="v2")):
        entry.registry = registry
        status, problem = _send(entry, action)
        assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")
        assert entry.reached == []
    # 帳號或 session 不屬於本店時不揭露開關狀態。
    entry.channel = None
    assert _send(entry, action)[0] == 403 and entry.reached == []
    entry.channel, entry.registry = "LINE", enabled
    _send(entry, action)
    assert entry.reached


def test_missing_registry_is_closed_outside_the_mock_harness(entry):
    entry.environment = "SANDBOX"
    status, problem = _send(entry, "transfer", canary=None)
    assert (status, problem["code"], entry.reached) == (422, "CAPABILITY_UNAVAILABLE", [])
    entry.environment = "MOCK"
    _send(entry, "transfer", canary=None)
    assert entry.reached == ["voice"]


@pytest.mark.parametrize("environment", ["MOCK", "SANDBOX", "PRODUCTION"])
def test_thread_runtime_and_voice_gateway_share_one_decision(entry, caplog, environment):
    """同一登錄表與資料列，兩個入口的結論與 canary_gate 紀錄完全相同。"""
    entry.environment, entry.channel = environment, "VOICE"
    route = SimpleNamespace(binding=SimpleNamespace(thread_id=THREAD, case_id=CASE), session_id=SESSION,
                            owner_epoch=1, thread_epoch=3)
    context = SimpleNamespace(tenant_id=T_A)
    enabled = CanaryRegistry([_flag(channel="VOICE", environment=environment)])
    cases = [(None, environment == "MOCK"), (CanaryRegistry(), False), (enabled, True),
             (CanaryRegistry([_flag(channel="VOICE", environment="TEST")]), False),
             (CanaryRegistry([_flag(T_B, "VOICE", environment=environment)]), False),
             (CanaryRegistry([_flag(channel="LINE", environment=environment)]), False),
             (CanaryRegistry([_flag(channel="VOICE", mode="DISABLED", environment=environment)]), False),
             (enabled.stop_mutations(T_A, "VOICE", policy_version="v2"), False)]
    caplog.set_level(logging.INFO, logger="services.ops.canary")
    for registry, allowed in cases:
        canary = registry and (lambda: registry)
        runtime = threads.ThreadRuntime(None, None, environment, canary=canary)
        store = GatewayStore(voice=None, transaction=None, agent_options=None, segment=None, canary=canary)
        caplog.clear()
        assert runtime.canary_open(_Conn("VOICE"), context, THREAD, session_id=SESSION, case_id=CASE,
                                   owner_epoch=3) is allowed
        assert store._canary_open(_Conn("VOICE"), route) is allowed
        records = [record.msg for record in caplog.records]
        if registry is None and environment == "MOCK":
            assert records == []
            continue
        text, voice = records
        assert text == voice
        assert set(voice) - {"policy_version"} == {"event", "tenant_id", "channel", "environment", "outcome",
                                                   "thread_id", "channel_session_id", "case_id", "owner_epoch"}
    # 資料列不屬於本店時，兩者都不揭露開關狀態。
    for check in (lambda: runtime.canary_open(_Conn(None), context, THREAD, session_id=SESSION),
                  lambda: store._canary_open(_Conn(None), route)):
        with pytest.raises(PermissionError):
            check()


def test_stop_keeps_reads_and_lease_control(entry):
    entry.registry = CanaryRegistry([_flag(mode="STOPPED")])
    for action in ("timeline", "receipts", "citations", "audio"):
        assert call(entry.app(), "GET", PATH + action)[0] == 200
    status, _, _ = call(entry.app(), "POST", PATH + "release", body=dict(expected_epoch=3),
                        headers={"HTTP_IDEMPOTENCY_KEY": str(UUID(int=77))})
    assert status == 200 and entry.reached == ["read"] * 4 + ["lease"]


@pytest.mark.parametrize("receipt,allowed", [
    ("UNKNOWN", True), ("PENDING", True), ("ACCEPTED", True), ("SUCCEEDED", False), ("FAILED", False)])
def test_stopped_turn_only_continues_unresolved_receipts(entry, receipt, allowed):
    entry.registry, entry.receipts = CanaryRegistry([_flag(mode="STOPPED")]), [_receipt(receipt)]
    status, _ = _send(entry, "turn")
    assert (status, entry.reached) == ((200, ["model"]) if allowed else (422, []))
    if allowed:
        # 模型只看得到原收據，沒有可提交的提案。
        assert entry.view.proposals == [] and entry.view.receipts == entry.receipts


def test_stopped_turn_ignores_receipts_from_another_binding(entry):
    entry.registry = CanaryRegistry([_flag(mode="STOPPED")])
    entry.receipts = [_receipt("UNKNOWN", dict(_binding(), owner_epoch=2))]
    assert _send(entry, "turn")[0] == 422 and entry.reached == []


def test_stop_during_model_call_prevents_delivery(entry, monkeypatch):
    entry.registry, entry.receipts = CanaryRegistry([_flag()]), [_receipt("UNKNOWN")]
    original = threads.agent.run_turn

    def stop_after_model(**kwargs):
        result = original(**kwargs)
        entry.registry = entry.registry.stop_mutations(T_A, "LINE", policy_version="v2")
        return result

    monkeypatch.setattr(threads.agent, "run_turn", stop_after_model)
    monkeypatch.setattr(threads.agent, "_snapshot", lambda conn, read: (read(conn), None, None))
    turns = lambda *_: dict(read=lambda c: View(_binding(), [], [], entry.receipts),  # noqa: E731
                            delivery=lambda *_: pytest.fail("delivered after stop"))
    assert _send(entry, "turn", turns=turns)[0] == 422 and entry.reached == ["model"]


@pytest.fixture
def telemetry():
    exported = []
    handler = TelemetryHandler(exported.append).attach()
    yield SimpleNamespace(handler=handler, exported=exported)
    handler.close()


def test_http_telemetry_shares_trace_and_excludes_request_content(entry, telemetry):
    entry.registry = CanaryRegistry([_flag(mode="STOPPED", policy_version="v7")])
    status, problem, headers = call(entry.app(), "POST", PATH + "reply", body=MUTATIONS["reply"],
                                    headers={"HTTP_IDEMPOTENCY_KEY": str(UUID(int=77))})
    assert status == 422
    gate, span = telemetry.exported
    trace = headers["X-Trace-Id"].replace("-", "")
    assert gate["trace_id"] == span["trace_id"] == trace and gate["span_id"] == span["span_id"]
    assert gate["attributes"] == {f"travel.{k}": v for k, v in dict(
        event="canary_gate", tenant_id=T_A, channel="LINE", environment="MOCK", outcome="MUTATIONS_STOPPED",
        policy_version="v7", thread_id=THREAD, channel_session_id=SESSION, case_id=CASE,
        event_id=str(UUID(int=77)), owner_epoch=3).items()}
    assert span["attributes"] == {"travel.tenant_id": T_A, "travel.operation": "reply",
                                  "travel.thread_id": THREAD, "travel.outcome": "CAPABILITY_UNAVAILABLE"}
    assert span["status_code"] == "OK" and span["end_time_unix_nano"] >= span["start_time_unix_nano"]
    assert "private" not in json.dumps(telemetry.exported)

    # 未登入或未知路徑上的任意字串不進入遙測。
    telemetry.exported.clear()
    assert call(entry.app(), "GET", "/v1/threads/0912345678/private-name")[0] == 404
    assert call(entry.app(), "GET", "/v1/threads/0912345678/private-name", token=None)[0] == 401
    assert len(telemetry.exported) == 2
    assert not any(leak in json.dumps(telemetry.exported) for leak in ("0912345678", "private"))


def test_conflict_response_without_problem_code_keeps_its_contract(entry, telemetry, monkeypatch):
    monkeypatch.setattr(threads.ThreadRuntime, "receive", lambda *a, **kw: dict(outcome="CONFLICT", inbox_event_id=THREAD))
    assert _send(entry, "inbound") == (409, dict(outcome="CONFLICT", inbox_event_id=THREAD))
    assert telemetry.exported[-1]["attributes"]["travel.outcome"] == "CONFLICT"


def test_scope_rejections_are_counted_per_tenant_without_foreign_ids(entry, telemetry):
    class CrossTenant:
        def get_home_view(self, tenant_id):
            raise AuthorizationError("CROSS_TENANT_REFERENCE_REJECTED", f"foreign {T_B}")

    target = entry.app()
    target._workbench = CrossTenant()
    status, problem, _ = call(target, "GET", "/v1/workbench/home")
    # 沿用既有防枚舉契約，對外仍是 404。
    assert (status, problem["code"]) == (404, "CROSS_TENANT_REFERENCE_REJECTED")
    entry.channel = None
    assert _send(entry, "transfer")[0] == 403
    assert telemetry.handler.drain(T_B) == RuntimeTelemetryCounters()
    assert telemetry.handler.drain(T_A) == RuntimeTelemetryCounters(cross_tenant_rejections=1, scope_denied=1)
    assert telemetry.handler.drain(T_A) == RuntimeTelemetryCounters()  # 每個窗口只取一次
    assert T_B not in json.dumps(telemetry.exported)


def test_handler_aggregates_existing_observers_and_reports_export_gaps(caplog):
    def broken(record):
        raise ConnectionError("collector")

    handler = TelemetryHandler(broken).attach()
    try:
        observe_text_inbound(T_A, "CREATED", continued=True)
        observe_text_inbound(T_A, "CREATED", continued=False)
        observe_text_inbound(T_A, "DUPLICATE", continued=None)
        for outcome in ("STALE_OWNER_EPOCH", "HUMAN_HANDLING", "STALE_VERSION"):
            observe_rejection(T_A, outcome)
        observe_rejection(T_B, "STALE_OWNER_EPOCH")
        assert handler.drain(T_A) == RuntimeTelemetryCounters(
            inbound_created=2, inbound_duplicates=1, inbound_continued=1, inbound_not_continued=1,
            stale_epoch_fenced=1, human_handling_fenced=1, stale_version_fenced=1)
        assert handler.drain(T_B) == RuntimeTelemetryCounters(stale_epoch_fenced=1)
        assert handler.export_failures == 9
    finally:
        handler.close()
    assert not any(handler in logging.getLogger(name).handlers for name in TelemetryHandler.LOGGERS)


def test_operation_receipt_links_all_correlation_fields(telemetry):
    receipt = str(UUID(int=44))
    observe_operation_receipt(dict(
        binding=_binding(), receipt=dict(tenant_id=T_A, id=receipt), status="UNKNOWN",
        task=dict(tenant_id=T_A, id=str(UUID(int=45))), request_hash="private"))
    record, = telemetry.exported
    assert record["attributes"] == {f"travel.{k}": v for k, v in dict(
        event="conversation_operation", outcome="UNKNOWN", tenant_id=T_A, thread_id=THREAD, case_id=CASE,
        channel_session_id=SESSION, owner_epoch=3, event_id=receipt, operation_ref=receipt,
        task_id=str(UUID(int=45))).items()}
    observe_operation_receipt({})  # 收據已提交，格式不符也不得丟例外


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
        "travel.security.scope_denied",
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


def test_unreadable_reconciliation_is_reported_but_undispatched_tasks_are_not():
    points = to_otel_metrics(_snapshot(reconciliations=(
        ReconciliationMetrics(unreadable_reason="missing_observations"),
        ReconciliationMetrics(unreadable_reason="inconsistent_time"))))
    assert [p["value"] for p in points if p["name"] == "travel.reconciliation.unreadable_count"] == [1]


def test_evaluate_canary_alerts_maps_codes_severity_stop_and_owner_domains():
    assert evaluate_canary_alerts(_snapshot(), operational_alerts={}) == ()

    faulty = _snapshot(
        dual_reply=DualReplyAnomalyMetrics(1, 1),
        operations=OperationMetrics(1, 2, 0, 0),
        reconciliations=(ReconciliationMetrics((), 600.0, None),),
        runtime=RuntimeTelemetryCounters(stale_epoch_fenced=1, cross_tenant_rejections=3, scope_denied=2),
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
    assert by_code["SCOPE_DENIED"].owner_domain == "tenant_isolation_boundary"
    assert by_code["SCOPE_DENIED"].stop_rollout is False
    assert by_code["OVERDUE_RECONCILIATION"].owner_domain == "reconciliation_ops"
    assert by_code["INBOX_EXCEPTION"].owner_domain == "ingress_projection"
    assert by_code["EXPIRED_EXECUTION_LEASE"].owner_domain == "reconciliation_ops"
    assert by_code["STUCK_PUBLICATION"].owner_domain == "publication_delivery"
    assert by_code["STUCK_PUBLICATION"].stop_rollout is False
