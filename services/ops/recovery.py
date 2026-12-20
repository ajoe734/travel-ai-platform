"""以正式 ExecutionWorker 的短交易實作連線降級與復原。"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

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

    def __post_init__(self):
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
        self.policies = dict(policies)

    def record_attempt(self, conn, **args):
        # 此時已完成正式綁定與 lease。拒絕時讓整個 TX1（含授權消耗）回滾。
        tenant = args["tenant_id"]
        task = self.get_task(conn, tenant_id=tenant, task_id=args["task_id"])
        kind = args["attempt_kind"]
        identity = _extract_connector_identity(self.connector)
        account, env = identity["account_id"], identity["environment"]
        rule = self.policies.get((tenant, account, env, task["operation"], kind))
        if (not rule or identity["tenant_id"] != tenant or not account
                or env not in ("TEST", "SANDBOX", "PRODUCTION")
                or (kind == "DISPATCH") != (rule.operation == task["operation"])):
            raise _Hold(tenant, task, "UNVERIFIED")
        bucket = str(uuid5(NAMESPACE_URL, f"{tenant}/{account}/{env}/{rule.operation}"))
        now, until = ops.operation_window(conn, tenant_id=tenant, bucket=bucket,
                                          window=rule.window, limit=rule.limit)
        health = ops.operation_health(conn, tenant_id=tenant, account_id=account,
                                      environment=env, operation=rule.operation)
        reason, retry = degradation(health, identity, rule, now, until)
        if reason:
            raise _Hold(tenant, task, reason, retry)
        work_repository.append_work_event(
            conn, tenant_id=tenant, work_id=task["work_id"], event_type="ops.operation_reserved",
            schema_version="1.0", occurred_at=now.isoformat(),
            payload={"bucket": bucket, "task_id": task["id"], "attempt_id": args["attempt_id"]})
        return super().record_attempt(conn, **args)


class RecoveryWorker(ExecutionWorker):
    """每個連線獨立設定，沿用 dispatch_task、reconcile_task、tick_work 與到期排程。"""
    def __init__(self, connection_factory, *, actor_id, connector, policies):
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


def inspect_connection(conn, *, tenant_id, actor_id, approval_id):
    """支援登入只能讀取原 ticket 的診斷投影。每次讀取重查批准。"""
    ticket = dict(tenant_id=tenant_id, actor_id=actor_id, approval_id=approval_id)
    support_action(conn, **ticket, action="ENTER")
    try:
        return support_action(conn, **ticket, action="INSPECT")
    finally:
        support_action(conn, **ticket, action="EXIT")
