"""連線診斷只核發一次。支援登入無商家成員資格，進出與讀取各自提交。"""
from uuid import UUID

from psycopg.pq import TransactionStatus
from psycopg.errors import InsufficientPrivilege

from db.repository import approval_repository as approvals, db
from services.authorization.canonical_json import payload_hash
from services.authorization.temporal import parse_timestamp


def authorize_support(ctx, approval_id):
    ctx.require("MANAGER")
    now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
    args = dict(tenant_id=ctx.tenant, approval_id=approval_id)
    if not approvals.approval_is_effective(ctx.conn, **args, now=now.isoformat()):
        raise PermissionError("支援批准失效")
    record = approvals.get_approval_record(ctx.conn, **args)
    if record is None:
        raise PermissionError("支援批准失效")
    decision = approvals.get_decision_request(ctx.conn, tenant_id=ctx.tenant, decision_id=record["decision_id"])
    if decision is None:
        raise PermissionError("批准內容不符")
    p = record["approved_payload"]
    verified = ctx.conn.execute("""SELECT 1 FROM idempotency_key_record
        WHERE tenant_id=%s AND actor_id=%s AND operation='authorization.verified'
        AND idempotency_key=%s AND request_hash=%s AND response_snapshot->>'id'=%s""",
        (ctx.tenant, decision["id"], str(decision["revision"]), record["payload_hash"], str(approval_id))).fetchone()
    if (not verified or record["policy_version"] != "support-v1" or not record["expires_at"]
            or p.get("data_purpose") != "CONNECTION_DIAGNOSTICS"
            or decision["decision_type"] != "SUPPORT_ACCESS" or decision["display_payload"] != p
            or record["payload_hash"] != payload_hash(p) or decision["payload_hash"] != record["payload_hash"]
            or record["approved_by"] != {"actor_kind": "EMPLOYEE", "actor_id": ctx.actor}
            or p.get("tenant_id") != ctx.tenant or p.get("purpose") != "CONNECTION_DIAGNOSTICS"
            or p.get("operation") != "support.inspect" or p.get("service_or_policy_version") != "support-v1"
            or p.get("required_consent_refs") != [] or p.get("target_type") != "SOURCE_ACCOUNT"
            or p.get("approval_option_id") != decision["selected_option_id"]
            or len(record["scope_manifest"]) != 1 or record["scope_manifest"] != p.get("manifest_items")):
        raise PermissionError("批准內容不符")
    item, = record["scope_manifest"]
    account = str(UUID(p["target_id"]["id"]))
    actor = str(UUID(p["subject"]["actor_id"]))
    login = item["account"]
    deadline = min(parse_timestamp(p["expires_at"]), decision["expires_at"],
                   record["expires_at"] or decision["expires_at"])
    if (deadline <= now or actor == ctx.actor or not login.strip() or len(login.encode()) > 63
            or p["subject"]["actor_kind"] != "EMPLOYEE" or p["target_revision"] != 1
            or p["target_id"] != {"tenant_id": ctx.tenant, "id": account}
            or item != dict(item_id="inspect", operation=p["operation"], purpose=p["purpose"],
                            account=login, channel="SUPPORT", resource_ref=p["target_id"],
                            resource_revision=1, expires_at=p["expires_at"])):
        raise PermissionError("支援帳號、期限或目標不符")
    ctx.conn.execute("INSERT INTO support_ticket VALUES (%s,%s,%s,%s,%s,%s)",
                     (ctx.tenant, approval_id, actor, login, account, deadline))
    ctx.audit("AUTHORIZE", approval_id, account=account, actor=actor, expires=deadline.isoformat())


def support_action(conn, *, tenant_id, actor_id, approval_id, action):
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("支援稽核須獨立提交")
    try:
        with db.tenant_transaction(conn, str(UUID(str(tenant_id)))):
            conn.execute("SELECT set_config('app.actor_id',%s,true)", (str(UUID(str(actor_id))),))
            return conn.execute("SELECT support_action(%s,%s)", (approval_id, action)).fetchone()[0]
    except InsufficientPrivilege as exc:
        raise PermissionError("支援範圍或狀態不符") from exc
