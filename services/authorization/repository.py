"""PostgreSQL 授權儲存。每個命令使用呼叫端連線，可與保留及 outbox 共用交易。"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from uuid import uuid4

from psycopg.types.json import Jsonb

from db.repository import approval_repository as approvals, db
from .canonical_json import payload_hash
from .errors import (actor_role_mismatch, authorization_scope_mismatch, authorization_stale,
                     cross_tenant_rejected, version_conflict)
from .temporal import parse_timestamp


def __getattr__(name):
    # 舊測試的 import 相容層。正式套件不包含測試替身。
    if name == "InMemoryAuthorizationRepository":
        from full_v1.authorization.memory import InMemoryAuthorizationRepository
        return InMemoryAuthorizationRepository
    raise AttributeError(name)


def ref(tenant, key):
    return {"tenant_id": tenant, "id": str(key)}


def wire(row, *refs):
    if row is None:
        return None
    result = {k: v.isoformat() if isinstance(v, datetime) else v
              for k, v in row.items() if v is not None}
    for key in refs:
        result[key] = ref(result["tenant_id"], result[key])
    return result


class PostgresAuthorizationRepository:
    def __init__(self, conn, *, tenant_id, authority):
        self.conn = conn
        self.tenant = tenant_id
        self.authority = authority

    @contextmanager
    def command(self, name, args):
        tenant = args["tenant_id"]
        if tenant != self.tenant:
            raise cross_tenant_rejected("tenant mismatch")
        with db.tenant_transaction(self.conn, tenant):
            approvals.lock_authority(self.conn, tenant)
            now = self.conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc).isoformat()
            for field in ("now", "issued_at", "used_at", "approved_at", "created_at"):
                if field in args:
                    args[field] = now
            for key in ("approved_by", "rejected_by", "revoked_by"):
                if key in args and not self.authority.permits(
                    tenant, args[key], name, args.get("verified_actor_ref"),
                    args.get("decision_id", args.get("approval_id"))
                ):
                    raise actor_role_mismatch("未驗證決策權限")
            if name == "revoke_approval":
                args["effective_at"] = now
            yield

    def lock_for(self, tenant, key):
        # 外層 command 已取得交易鎖，直到最外層 commit 才釋放。
        return nullcontext()

    def get_decision_revision(self, tenant, key, revision=None):
        row = approvals.get_decision_request(self.conn, tenant_id=tenant, decision_id=key, revision=revision)
        return wire(row, "work_id")

    get_decision_latest = get_decision_revision

    def put_decision(self, d):
        from .policy import validate_display
        validate_display(d)
        approvals.create_decision_request(
            self.conn, tenant_id=self.tenant, decision_id=d["id"], work_id=d["work_id"]["id"],
            **{k: d[k] for k in ("revision", "decision_type", "options", "payload_hash",
                                  "target_revision", "expires_at", "requested_role", "display_payload")})
        self.conn.execute("""UPDATE decision_request SET context_refs=%s WHERE tenant_id=%s
                             AND id=%s AND revision=%s""",
                          (Jsonb(d.get("context_refs", [])), self.tenant, d["id"], d["revision"]))

    def list_pending_decisions(self, tenant):
        return [self.get_decision_latest(tenant, str(row[0])) for row in self.conn.execute(
            "SELECT id FROM decision_request WHERE tenant_id=%s AND status='PENDING'", (tenant,))]

    def update_decision_status(self, tenant, key, revision, status, selected=None):
        if status == "REJECTED":
            approvals.reject_decision(self.conn, tenant_id=tenant, decision_id=key,
                                      reviewed_revision=revision, selected_option_id=selected)
        elif status not in ("EXPIRED", "SUPERSEDED") or not self.conn.execute(
            """UPDATE decision_request SET status=%s WHERE tenant_id=%s AND id=%s
               AND revision=%s AND status='PENDING'""", (status, tenant, key, revision)).rowcount:
            raise version_conflict("decision changed")
        return self.get_decision_revision(tenant, key, revision)

    def get_idempotency(self, tenant, actor, operation, key):
        row = self.conn.execute("""SELECT request_hash,response_snapshot FROM idempotency_key_record
            WHERE tenant_id=%s AND actor_id=%s AND operation=%s AND idempotency_key=%s""",
            (tenant, actor, "authorization." + operation, key)).fetchone()
        return {"request_hash": row[0], "result_ref": row[1]} if row else None

    def put_idempotency(self, tenant, actor, operation, key, digest, result):
        self.conn.execute("""INSERT INTO idempotency_key_record
            (tenant_id,actor_id,operation,idempotency_key,request_hash,response_snapshot)
            VALUES (%s,%s,%s,%s,%s,%s)""", (tenant, actor, "authorization." + operation, key, digest, Jsonb(result)))

    def put_rejection_reason(self, tenant, key, revision, reason, actor):
        self.put_idempotency(tenant, key, "rejection", str(revision), payload_hash(reason),
                             {"reason": reason, "rejected_by": actor})

    def get_rejection_reason(self, tenant, key, revision):
        return self.get_idempotency(tenant, key, "rejection", str(revision))["result_ref"]

    def issue_nonce(self, tenant, key, revision, digest):
        nonce = str(uuid4())
        self.put_idempotency(tenant, tenant, "nonce", payload_hash(nonce), digest,
                             dict(tenant_id=tenant, decision_id=key, revision=revision, payload_hash=digest))
        return nonce

    def peek_nonce(self, nonce):
        key = payload_hash(nonce)
        record = self.get_idempotency(self.tenant, self.tenant, "nonce", key)
        if record:
            return dict(record["result_ref"], consumed=bool(
                self.get_idempotency(self.tenant, self.tenant, "confirmed", key)))

    def consume_nonce(self, nonce):
        record = self.peek_nonce(nonce)
        if record and not record["consumed"]:
            self.put_idempotency(self.tenant, self.tenant, "confirmed", payload_hash(nonce),
                                 record["payload_hash"], record)
            return record

    def approve(self, approval, selected):
        key = approval["decision_id"]["id"]
        d = self.get_decision_latest(self.tenant, key)
        p = d["display_payload"]
        if (selected != p["approval_option_id"] or approval["approved_by"]["actor_kind"] != "EMPLOYEE"
                or approval.get("policy_version", p["service_or_policy_version"]) != p["service_or_policy_version"]
                or parse_timestamp(approval.get("expires_at", p["expires_at"])) > parse_timestamp(p["expires_at"])):
            raise authorization_scope_mismatch("批准選項、角色、版本或期限不符")
        approval.setdefault("expires_at", p["expires_at"])
        approval.setdefault("policy_version", p["service_or_policy_version"])
        approvals.approve_decision(self.conn, approval_id=approval["id"], decision_id=key,
            selected_option_id=selected, **{k: v for k, v in approval.items()
                                           if k not in ("id", "decision_id", "canonicalization_version")})
        return approval, True

    def get_approval(self, tenant, key):
        row = approvals.get_approval_record(self.conn, tenant_id=tenant, approval_id=key)
        if row:
            row.pop("created_at")
        return wire(row, "decision_id")

    def is_approval_effective(self, tenant, key, now):
        return approvals.approval_is_effective(self.conn, tenant_id=tenant, approval_id=key, now=now)

    def put_revocation_if_absent(self, tenant, key, r):
        row = self.conn.execute("""SELECT to_jsonb(r) FROM approval_revocation r
            WHERE tenant_id=%s AND approval_id=%s ORDER BY effective_at LIMIT 1""", (tenant, key)).fetchone()
        if row:
            return wire(row[0], "approval_id"), False
        approvals.revoke_approval(self.conn, tenant_id=tenant, approval_id=key, revocation_id=r["id"],
                                  revoked_by=r["revoked_by"], reason=r["reason"], effective_at=r["effective_at"])
        return r, True

    def find_authorizations_referencing_approval(self, tenant, key):
        refs = Jsonb([ref(tenant, key)])
        return [{"id": str(row[0])} for row in self.conn.execute(
            """SELECT id FROM execution_authorization WHERE tenant_id=%s
               AND (approval_refs @> %s OR grant_refs @> %s)""", (tenant, refs, refs))]

    def mark_dispatched(self, tenant, key, now):
        if not self.is_dispatched(tenant, key):
            self.put_idempotency(tenant, key, "dispatch", key, payload_hash(key), {"at": now})

    def is_dispatched(self, tenant, key):
        return bool(self.get_idempotency(tenant, key, "dispatch", key))
