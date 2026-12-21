"""以正式 ExecutionWorker 的短交易實作連線降級與復原。"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from connectors.types import SideEffect
from db.repository import ops_repository as ops, work_repository
from services.execution.worker import ExecutionWorker, PostgresExecutionStorage, _extract_connector_identity
from services.ops.logging import structured_operation_log
from services.organization.support import support_action


@dataclass(frozen=True)
class OperationPolicy:
    # 由部署端設定。查核使用對應的唯讀能力，不借用寫入權限。
    operation: str
    max_age: timedelta
    limit: int
    window: timedelta
    retry_after: datetime | None = None

    # 只接受發布寫入政策的渠道代碼，唯讀政策獨立判定。
    stopped_channels: frozenset[str] = frozenset()

    def __post_init__(self):
        if (not isinstance(self.stopped_channels, frozenset)
                or self.stopped_channels and self.operation != "publication.update"
                or any(not isinstance(c, str) or not c or c != c.strip().upper()
                       for c in self.stopped_channels)):
            raise ValueError("停寫設定須為發布渠道代碼集合")
        if (not self.operation.strip() or type(self.limit) is not int or self.limit < 1
                or min(self.window, self.max_age) <= timedelta()
                or self.retry_after is not None and self.retry_after.utcoffset() is None):
            raise ValueError("操作、期限或配額不合法")


def degradation(observation, identity, rule, now, quota_until):
    if not observation or not observation["verified"]:
        return "UNVERIFIED", None
    if not now - rule.max_age < observation["checked_at"] <= now:
        return "STALE", None
    if (not identity["contract_version"] or not identity["api_product_version"]
            or observation["contract"] != identity["contract_version"]
            or observation["api"] != identity["api_product_version"]):
        return "INCOMPATIBLE", None
    if identity["environment"] == "PRODUCTION" and not observation["production_enabled"]:
        return "PRODUCTION_DISABLED", None
    for key, expected in (("support", "SUPPORTED"), ("authorization", "ACTIVE"),
                          ("consent", "GRANTED"), ("availability", "AVAILABLE")):
        if observation[key] != expected:
            return observation[key], None
    until = max((t for t in (quota_until, rule.retry_after) if t and t > now), default=None)
    return ("RATE_LIMITED", until) if until else (None, None)


def operation_status(conn, *, tenant_id, connector, rule, effect):
    """查詢指定帳號單一讀、寫或轉接能力。結果只供診斷，不取代執行授權。"""
    identity = _extract_connector_identity(connector)
    account, env = identity["account_id"], identity["environment"]
    if (identity["tenant_id"] != tenant_id or not account
            or env not in ("TEST", "SANDBOX", "PRODUCTION")):
        return {"reason": "UNVERIFIED", "retry_at": None}
    descriptor = connector.describe_capability(rule.operation)
    if (descriptor.capability_key != rule.operation or descriptor.side_effect != effect
            or not descriptor.is_callable()):
        return {"reason": "CAPABILITY_UNAVAILABLE", "retry_at": None}
    bucket = str(uuid5(NAMESPACE_URL, f"{tenant_id}/{account}/{env}/{rule.operation}"))
    now, until = ops.operation_window(conn, tenant_id=tenant_id, bucket=bucket,
                                      window=rule.window, limit=rule.limit)
    health = ops.operation_health(conn, tenant_id=tenant_id, account_id=account,
                                  environment=env, operation=rule.operation)
    reason, retry = degradation(health, identity, rule, now, until)
    return {"reason": reason, "retry_at": retry, "bucket": bucket, "observed_at": now,
            "checked_at": health["checked_at"] if health else None,
            "contract": health["contract"] if health else None, "api": health["api"] if health else None}


class _Hold(Exception):
    def __init__(self, tenant, task, reason, until=None):
        self.result = dict(action="BLOCK", outcome=reason, retry_at=until,
                           reasons=(reason,), task_id=task["id"],
                           log=structured_operation_log(tenant_id=tenant, task_id=task["id"],
                                                        event="ops.hold", outcome=reason))


class _Storage(PostgresExecutionStorage):
    def __init__(self, factory, actor, connector, policies):
        super().__init__(factory, actor_id=actor)
        self.connector = connector
        # 部署端以單鍵替換不可變政策，長駐 worker 每次 TX1 重新讀取。
        self.policies = policies

    def record_attempt(self, conn, **args):
        # 此時已完成正式綁定與 lease。拒絕時讓整個 TX1（含授權消耗）回滾。
        tenant = args["tenant_id"]
        task = self.get_task(conn, tenant_id=tenant, task_id=args["task_id"])
        kind = args["attempt_kind"]
        identity = _extract_connector_identity(self.connector)
        account, env = identity["account_id"], identity["environment"]
        key = tenant, account, env, task["operation"], kind
        rule = self.policies.get(key)
        # ExecutionWorker 的 _call_dispatch 目前只實作 OTA 發布，其他領域保留原服務。
        expected = {"DISPATCH": "publication.update", "RECONCILE": "publication.read"}.get(kind)
        if (task["tenant_id"] != tenant or task["operation"] != "publication.update"
                or not rule or rule.operation != expected):
            raise _Hold(tenant, task, "UNVERIFIED")
        status = operation_status(conn, tenant_id=tenant, connector=self.connector, rule=rule,
                                  effect=SideEffect.READ if kind == "RECONCILE" else SideEffect.WRITE)
        if status["reason"]:
            raise _Hold(tenant, task, status["reason"], status["retry_at"])
        # 配額鎖可能等待。期間換版時回滾，避免沿用舊配額或停寫前的政策。
        if self.policies.get(key) != rule:
            raise _Hold(tenant, task, "POLICY_CHANGED")
        if kind == "DISPATCH":
            channel = (task.get("request_snapshot") or {}).get("channel")
            if not isinstance(channel, str) or not channel.strip():
                raise _Hold(tenant, task, "UNVERIFIED")
            if channel.strip().upper() in rule.stopped_channels:
                raise _Hold(tenant, task, "DISPATCH_STOPPED")
        work_repository.append_work_event(
            conn, tenant_id=tenant, work_id=task["work_id"], event_type="ops.operation_reserved",
            schema_version="1.0", occurred_at=status["observed_at"].isoformat(),
            payload={"bucket": status["bucket"], "task_id": task["id"], "attempt_id": args["attempt_id"]})
        return super().record_attempt(conn, **args)


class RecoveryWorker(ExecutionWorker):
    """每個連線獨立設定，沿用 dispatch_task、reconcile_task、tick_work 與到期排程。"""
    def __init__(self, connection_factory, *, actor_id, connector, policies):
        if not actor_id:
            raise ValueError("需要據點執行身分")
        super().__init__(_Storage(connection_factory, actor_id, connector, policies), connector)

    def dispatch_task(self, *args, **kwargs):
        try:
            return super().dispatch_task(*args, **kwargs)
        except _Hold as hold:
            return hold.result

    def reconcile_task(self, *args, **kwargs):
        try:
            return super().reconcile_task(*args, **kwargs)
        except _Hold as hold:
            return hold.result


def incident_report(ctx, *, source_account, environment, source_kind, operation=None,
                    channel=None, source_revision=None):
    """據點管理者及營運人員檢視。支援票不得進入此入口。"""
    ctx.require("MANAGER", "OPERATOR")
    conn = ctx.conn
    affected = ops.affected_operations(
        conn, tenant_id=ctx.tenant, source_account=source_account, environment=environment,
        source_kind=source_kind, channel=channel, operation=operation, source_revision=source_revision)
    impacted = {row["task_id"]: row for row in affected}
    backlog = ops.recovery_backlog(conn, tenant_id=ctx.tenant)
    for row in backlog:
        match = impacted.get(row["task_id"])
        row["matched_source"] = match is not None
        if match:
            row["source_status"] = match["source_status"]
            row["last_outcome"] = match["last_outcome"]
    return backlog


def inspect_connection(conn, *, tenant_id, actor_id, approval_id):
    """支援登入只能讀取原 ticket 的診斷投影。每次讀取重查批准。"""
    ticket = dict(tenant_id=tenant_id, actor_id=actor_id, approval_id=approval_id)
    support_action(conn, **ticket, action="ENTER")
    try:
        return support_action(conn, **ticket, action="INSPECT")
    finally:
        support_action(conn, **ticket, action="EXIT")
