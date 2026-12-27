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
from .temporal import parse_timestamp, is_at_or_before
from . import schema_validation
from .errors import policy_approval_required, unverified_approval_rejected
from .policy import (
    Authority, covers, require, standing_rule_effective_expiry,
    target_hash, validate_display, validate_evidence,
)

_AUTHORITY_REQUIRED_COMMANDS = {
    "approve_decision": "approved_by",
    "reject_decision": "rejected_by",
    "revoke_approval": "revoked_by",
    "pause_standing_rule": "paused_by",
    "resume_standing_rule": "resumed_by",
    "list_standing_rules": "actor",
    "get_standing_rule": "actor",
    "preview_standing_rule_impact": "actor",
}

_SERVER_NOW_COMMANDS = {
    "record_customer_consent",
    "list_standing_rules",
    "get_standing_rule",
    "preview_standing_rule_impact",
    "pause_standing_rule",
    "resume_standing_rule",
}


def __getattr__(name):
    # 舊測試的 import 相容層。正式套件不包含測試替身。
    if name == "InMemoryAuthorizationRepository":
        try:
            from full_v1.authorization.memory import InMemoryAuthorizationRepository
        except ModuleNotFoundError as error:
            raise AttributeError(name) from error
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
    def __init__(self, conn, *, tenant_id, authority: Authority, nonce_actor_id=None):
        self.conn = conn
        self.tenant = tenant_id
        self.authority = authority
        # 工作台只允許原登入員工使用該次確認。其餘既有流程沿用租戶範圍。
        self.nonce_actor_id = nonce_actor_id if nonce_actor_id is not None else tenant_id

    @contextmanager
    def command(self, name, args):
        tenant = args["tenant_id"]
        if tenant != self.tenant:
            raise cross_tenant_rejected("tenant mismatch")
        with db.tenant_transaction(self.conn, tenant):
            approvals.lock_authority(self.conn, tenant)
            now = self.conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc).isoformat()
            if name in _SERVER_NOW_COMMANDS or "now" in args:
                args["now"] = now
            for field in ("issued_at", "used_at", "approved_at", "created_at"):
                if field in args:
                    args[field] = now
            if "idempotency_key" in args and (
                not isinstance(args["idempotency_key"], str) or not args["idempotency_key"].strip()
            ):
                raise ValueError("Idempotency-Key 必填")
            actor_key = _AUTHORITY_REQUIRED_COMMANDS.get(name)
            if actor_key is not None:
                actor = args.get(actor_key)
                if not isinstance(actor, dict) or not actor.get("actor_kind") or not actor.get("actor_id"):
                    raise actor_role_mismatch("未驗證操作者身分")
                resource_id = args.get("decision_id") or args.get("approval_id")
                if not self.authority.permits(
                    tenant, actor, name, args.get("verified_actor_ref"), resource_id
                ):
                    raise actor_role_mismatch("未驗證決策權限")
            yield

    def lock_for(self, tenant, key):
        # 外層 command 已取得交易鎖，直到最外層 commit 才釋放。
        return nullcontext()

    def get_decision_revision(self, tenant, key, revision=None):
        row = approvals.get_decision_request(self.conn, tenant_id=tenant, decision_id=key, revision=revision)
        return wire(row, "work_id")

    get_decision_latest = get_decision_revision

    def put_decision(self, d):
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
            if not isinstance(selected, str) or not selected:
                raise version_conflict("缺少拒絕選項")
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
        self.put_idempotency(tenant, self.nonce_actor_id, "nonce", payload_hash(nonce), digest,
                             dict(tenant_id=tenant, decision_id=key, revision=revision, payload_hash=digest))
        return nonce

    def peek_nonce(self, nonce):
        key = payload_hash(nonce)
        record = self.get_idempotency(self.tenant, self.nonce_actor_id, "nonce", key)
        if record:
            return dict(record["result_ref"], consumed=bool(
                self.get_idempotency(self.tenant, self.nonce_actor_id, "confirmed", key)))

    def consume_nonce(self, nonce):
        record = self.peek_nonce(nonce)
        if record and not record["consumed"]:
            self.put_idempotency(self.tenant, self.nonce_actor_id, "confirmed", payload_hash(nonce),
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
        if is_at_or_before(approval.get("expires_at", p["expires_at"]), approval["approved_at"]):
            raise authorization_stale("批准已過期")
        if d["decision_type"] != "AUTHORITY_GRANT":
            current = self.authority.current(self.tenant, d["work_id"]["id"], p["root_business_key"])
            require(payload_hash(current) == d["payload_hash"])
        self.put_idempotency(self.tenant, key, "verified", str(d["revision"]), d["payload_hash"],
                             {"id": approval["id"]})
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
        return (
            approvals.approval_is_effective(self.conn, tenant_id=tenant, approval_id=key, now=now)
            and not self.is_standing_rule_paused(tenant, key, at=now)
        )

    def list_standing_rule_controls(self, tenant, approval_id):
        rows = self.conn.execute(
            """SELECT response_snapshot FROM idempotency_key_record
               WHERE tenant_id=%s AND actor_id=%s AND operation='authorization.standing_rule_control'
               ORDER BY CASE WHEN idempotency_key ~ '^[0-9]+$' THEN idempotency_key::integer END ASC,
                        idempotency_key ASC""",
            (tenant, approval_id),
        ).fetchall()
        return [dict(row[0]) for row in rows]

    def append_standing_rule_control(self, tenant, approval_id, record):
        self.put_idempotency(
            tenant, approval_id, "standing_rule_control", str(record["sequence"]),
            payload_hash(record), record,
        )
        return dict(record)

    def is_standing_rule_paused(self, tenant, approval_id, *, at=None):
        controls = self.list_standing_rule_controls(tenant, approval_id)
        if at is not None:
            controls = [c for c in controls if is_at_or_before(c["effective_at"], at)]
        return bool(controls) and controls[-1]["action"] == "PAUSE"

    def check_approver_retained(self, tenant, approval, decision_id):
        return bool(self.authority.permits(
            tenant, approval["approved_by"], "retain_approval",
            approval["verified_actor_ref"], decision_id,
        ))

    def has_grant_or_standing_rule(self, tenant, key):
        row = self.conn.execute(
            """SELECT 1 FROM approval_record a
               JOIN decision_request d
                 ON (a.tenant_id,a.decision_id,a.reviewed_revision)=(d.tenant_id,d.id,d.revision)
               WHERE a.tenant_id=%s AND a.id=%s AND d.decision_type='AUTHORITY_GRANT'
               LIMIT 1""",
            (tenant, key),
        ).fetchone()
        return row is not None

    def get_standing_rule_record(self, tenant, approval_id, now):
        row = self.conn.execute(
            """SELECT a.id FROM approval_record a
               JOIN decision_request d
                 ON (a.tenant_id,a.decision_id,a.reviewed_revision)=(d.tenant_id,d.id,d.revision)
               WHERE a.tenant_id=%s AND a.id=%s AND d.decision_type='AUTHORITY_GRANT'""",
            (tenant, approval_id),
        ).fetchone()
        if not row:
            return None
        a = self.get_approval(tenant, approval_id)
        if not a:
            return None
        d = self.get_decision_revision(tenant, a["decision_id"]["id"], a["reviewed_revision"])
        if not d:
            return None
        p = a["approved_payload"]
        proof = self.get_idempotency(tenant, d["id"], "verified", str(d["revision"]))
        if (not proof or proof["result_ref"]["id"] != approval_id
                or proof["request_hash"] != d["payload_hash"]
                or not p.get("root_business_key") or not a.get("expires_at")
                or a["approved_by"]["actor_kind"] != "EMPLOYEE"
                or d["selected_option_id"] != p.get("approval_option_id")
                or d["payload_hash"] != payload_hash(p) or a["payload_hash"] != d["payload_hash"]
                or a["scope_manifest"] != p["manifest_items"]
                or a["policy_version"] != p["service_or_policy_version"]):
            return None
        rev_row = self.conn.execute(
            """SELECT to_jsonb(r) FROM approval_revocation r
               WHERE tenant_id=%s AND approval_id=%s AND effective_at <= %s
               ORDER BY effective_at DESC, created_at DESC LIMIT 1""",
            (tenant, approval_id, now),
        ).fetchone()
        revocation = wire(rev_row[0], "approval_id") if rev_row else None
        sched_rev_row = self.conn.execute(
            """SELECT to_jsonb(r) FROM approval_revocation r
               WHERE tenant_id=%s AND approval_id=%s AND effective_at > %s
               ORDER BY effective_at ASC, created_at ASC LIMIT 1""",
            (tenant, approval_id, now),
        ).fetchone()
        scheduled_revocation = wire(sched_rev_row[0], "approval_id") if sched_rev_row else None
        controls = self.list_standing_rule_controls(tenant, approval_id)
        auth_rows = self.conn.execute(
            """SELECT ea.id, ea.work_id, w.case_id, ea.root_business_key, ea.issued_at, ea.expiry
               FROM execution_authorization ea
               JOIN work w ON (w.tenant_id, w.id) = (ea.tenant_id, ea.work_id)
               WHERE ea.tenant_id=%s AND ea.grant_refs @> %s
               ORDER BY ea.issued_at ASC, ea.id ASC""",
            (tenant, Jsonb([ref(tenant, approval_id)])),
        ).fetchall()
        authorizations = [
            {
                "authorization_id": str(r[0]),
                "work_id": str(r[1]),
                "case_id": str(r[2]),
                "root_business_key": r[3],
                "issued_at": r[4].isoformat() if isinstance(r[4], datetime) else r[4],
                "expiry": (r[5].isoformat() if isinstance(r[5], datetime) else r[5]) if r[5] is not None else None,
                "dispatched": self.is_dispatched(tenant, str(r[0])),
            }
            for r in auth_rows
        ]
        return {
            "approval": a,
            "decision": d,
            "payload": p,
            "revocation": revocation,
            "scheduled_revocation": scheduled_revocation,
            "control_history": controls,
            "authorizations": authorizations,
            "approver_permitted": self.check_approver_retained(tenant, a, d["id"]),
        }

    def list_standing_rule_records(self, tenant, now):
        rows = self.conn.execute(
            """SELECT a.id FROM approval_record a
               JOIN decision_request d
                 ON (a.tenant_id,a.decision_id,a.reviewed_revision)=(d.tenant_id,d.id,d.revision)
               WHERE a.tenant_id=%s AND d.decision_type='AUTHORITY_GRANT'
               ORDER BY a.approved_at DESC, a.id ASC""",
            (tenant,),
        ).fetchall()
        out = []
        for (aid,) in rows:
            rec = self.get_standing_rule_record(tenant, str(aid), now)
            if rec is not None:
                out.append(rec)
        return out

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

    def _basis(self, key, now, *, grant):
        a = self.get_approval(self.tenant, key)
        if not a or not self.is_approval_effective(self.tenant, key, now):
            return None
        if grant and self.is_standing_rule_paused(self.tenant, key, at=now):
            return None
        d = self.get_decision_latest(self.tenant, a["decision_id"]["id"])
        p = a["approved_payload"]
        proof = self.get_idempotency(self.tenant, d["id"], "verified", str(d["revision"]))
        if (not proof or proof["result_ref"]["id"] != key or proof["request_hash"] != d["payload_hash"]
                or (d["decision_type"] == "AUTHORITY_GRANT") != grant
                or not p.get("root_business_key") or not a.get("expires_at")
                or a["approved_by"]["actor_kind"] != "EMPLOYEE"
                or d["selected_option_id"] != p.get("approval_option_id")
                or d["payload_hash"] != payload_hash(p) or a["payload_hash"] != d["payload_hash"]
                or a["scope_manifest"] != p["manifest_items"]
                or a["policy_version"] != p["service_or_policy_version"]
                or not self.authority.permits(self.tenant, a["approved_by"], "retain_approval",
                                              a["verified_actor_ref"], d["id"])):
            return None
        return p

    def get_grant(self, tenant, key, *, now=None):
        if now is None:
            now = self.conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc).isoformat()
        p = self._basis(key, now, grant=True)
        if p:
            a = self.get_approval(tenant, key)
            expiry = standing_rule_effective_expiry(a, p) or p["expires_at"]
            count = self.conn.execute("""SELECT count(*) FROM execution_authorization
                WHERE tenant_id=%s AND grant_refs @> %s""", (tenant, Jsonb([ref(tenant, key)]))).fetchone()[0]
            return dict(id=key, expiry=expiry, capabilities=[p["operation"]],
                        budget_remaining=p["max_uses"] - count, payload=p, paused=False, revoked=False)

    def find_covering_grant(self, tenant, capability, now, *, work_id, root_business_key, readonly=False):
        p, _, principal = self._current(work_id, root_business_key, readonly=readonly)
        candidates = []
        for row in self.conn.execute("""SELECT a.id FROM approval_record a JOIN decision_request d
            ON (a.tenant_id,a.decision_id,a.reviewed_revision)=(d.tenant_id,d.id,d.revision)
            WHERE a.tenant_id=%s AND d.decision_type='AUTHORITY_GRANT'
            AND a.approved_payload->>'operation'=%s""", (tenant, capability)):
            grant = self.get_grant(tenant, str(row[0]), now=now)
            if grant and grant["payload"]["service_or_policy_version"] == p["service_or_policy_version"]:
                candidates.append(grant)
        if len(candidates) == 1 and covers(candidates[0]["payload"], p, principal):
            if candidates[0]["budget_remaining"] > 0 or self.get_idempotency(
                    tenant, work_id["id"], "issue", root_business_key):
                return candidates[0]

    def _current(self, work, root, *, readonly=False):
        row = self.conn.execute("""SELECT w.case_id,w.principal,w.revision,c.owner_revision
            FROM work w JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
            WHERE w.tenant_id=%s AND w.id=%s AND w.status='RUNNING'""" + ("" if readonly else " FOR SHARE OF w,c"),
            (self.tenant, work["id"])).fetchone()
        if not row:
            raise authorization_stale("Work 不可執行")
        p = self.authority.current(self.tenant, work["id"], root)
        if p is None:
            raise authorization_stale("找不到目前的授權範圍")
        require(p and p["tenant_id"] == self.tenant and p["work_id"] == work
                and p["root_business_key"] == root and p["work_revision"] == row[2]
                and p["owner_revision"] == row[3] and p["target_id"]["tenant_id"] == self.tenant
                and self.authority.permits(self.tenant, row[1], "execute", None, work["id"]))
        return p, ref(self.tenant, row[0]), row[1]

    def record_consent(self, evidence_ref, now):
        evidence = self.authority.confirmation(self.tenant, evidence_ref)
        if not evidence or evidence.get("tenant_id") != self.tenant or evidence.get("evidence_ref") != evidence_ref:
            raise unverified_approval_rejected("查無可信確認")
        fields = ("tenant_id", "case_id", "subject", "target_type", "target_id", "target_revision",
                  "target_hash", "purpose", "confirmation_nonce_id", "evidence_ref", "issued_at", "expires_at")
        if not all(evidence.get(k) for k in fields):
            raise unverified_approval_rejected("確認證據不完整")
        consent = {k: evidence[k] for k in fields}
        consent["id"] = str(uuid4())
        validate_evidence(evidence, consent, now)
        require(consent["case_id"]["tenant_id"] == self.tenant)
        schema_validation.validate("CustomerConsent", consent)
        self.conn.execute("""INSERT INTO customer_consent
            (tenant_id,id,case_id,subject,target_type,target_id,target_revision,target_hash,purpose,
             confirmation_nonce_id,evidence_ref,issued_at,expires_at)
            VALUES (%(tenant_id)s,%(id)s,%(case_id)s,%(subject)s,%(target_type)s,%(target_id)s,
             %(target_revision)s,%(target_hash)s,%(purpose)s,%(confirmation_nonce_id)s,
             %(evidence_ref)s,%(issued_at)s,%(expires_at)s)
            ON CONFLICT (tenant_id,confirmation_nonce_id) DO NOTHING""",
            dict(consent, case_id=consent["case_id"]["id"], subject=Jsonb(consent["subject"])))
        row = self.conn.execute("""SELECT to_jsonb(c)-'created_at' FROM customer_consent c
            WHERE tenant_id=%s AND confirmation_nonce_id=%s""",
            (self.tenant, consent["confirmation_nonce_id"])).fetchone()
        stored = wire(row[0], "case_id")
        validate_evidence(evidence, stored, now)
        return stored

    def _consent(self, p, case, now):
        refs = p["required_consent_refs"]
        if ("refund" in p["operation"] or p["operation"] in ("booking.create", "booking.reschedule")
                or p.get("customer_consent_required")):
            require(refs and p.get("subject"))
        for r in refs:
            require(r["tenant_id"] == self.tenant)
            row = self.conn.execute("""SELECT to_jsonb(c) FROM customer_consent c
                WHERE tenant_id=%s AND id=%s""", (self.tenant, r["id"])).fetchone()
            require(row)
            c = wire(row[0], "case_id")
            require(c["case_id"] == case and c["subject"] == p["subject"]
                    and c["target_id"] == p["target_id"]["id"] and c["target_hash"] == target_hash(p)
                    and all(c[k] == p[k] for k in ("target_type", "target_revision", "purpose")))
            evidence = self.authority.confirmation(self.tenant, c["evidence_ref"])
            validate_evidence(evidence, c, now)

    def validate_issue(self, auth, now, *, readonly=False):
        work, root = auth["work_id"], auth["root_business_key"]
        p, case, principal = self._current(work, root, readonly=readonly)
        items = p["manifest_items"]
        require(items and payload_hash(items) == auth["manifest_hash"]
                and [i["item_id"] for i in items] == sorted({i["item_id"] for i in items})
                and auth["capabilities"] == [p["operation"]]
                and not is_at_or_before(p["expires_at"], now))
        for i in items:
            schema_validation.validate("ManifestItem", i)
            require(i["operation"] == p["operation"] and i["purpose"] == p["purpose"]
                    and i["resource_ref"]["tenant_id"] == self.tenant and i["resource_revision"] >= 1
                    and not is_at_or_before(i["expires_at"], now))
            if "refund" in p["operation"]:
                require(i.get("account") and i.get("channel") and i.get("amount")
                        and int(i["amount"]["amount_minor_units"]) > 0)
        for key, expected in (("policy_versions", [p["service_or_policy_version"]]),
                              ("resource_refs", [i["resource_ref"] for i in items])):
            require(auth.setdefault(key, expected) == expected)
        require(auth.get("consent_refs", []) == p["required_consent_refs"])
        self._consent(p, case, now)
        for r in auth.get("approval_refs", []):
            require(payload_hash(self._basis(r["id"], now, grant=False)) == payload_hash(p))
        if auth.get("grant_refs"):
            grant = self.find_covering_grant(
                self.tenant, p["operation"], now, work_id=work, root_business_key=root, readonly=readonly
            )
            if not grant or auth["grant_refs"] != [ref(self.tenant, grant["id"])]:
                raise policy_approval_required("政策矛盾、超額或不適用")
        if auth.get("expiry"):
            require(not is_at_or_before(auth["expiry"], now))
        previous = self.get_idempotency(self.tenant, work["id"], "issue", root)
        if previous:
            require(previous["request_hash"] == payload_hash(p))
            stored = self.get_authorization(self.tenant, previous["result_ref"]["id"])
            if stored.get("expiry") or auth.get("expiry"):
                require(stored.get("expiry") and auth.get("expiry")
                        and parse_timestamp(stored["expiry"]) == parse_timestamp(auth["expiry"]))
            require(all(stored.get(k) == auth.get(k) for k in (
                "approval_refs", "grant_refs", "consent_refs", "manifest_hash", "capabilities")))
            return stored
        self.put_idempotency(self.tenant, work["id"], "issue", root, payload_hash(p), {"id": auth["id"]})

    def put_authorization(self, a):
        self.conn.execute("""INSERT INTO execution_authorization
            (tenant_id,id,work_id,root_business_key,capabilities,resource_refs,grant_refs,consent_refs,
             approval_refs,policy_versions,manifest_hash,expiry,issued_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (self.tenant, a["id"], a["work_id"]["id"], a["root_business_key"], Jsonb(a["capabilities"]),
             Jsonb(a["resource_refs"]), *(Jsonb(a[k]) if k in a else None for k in (
                 "grant_refs", "consent_refs", "approval_refs")), Jsonb(a["policy_versions"]),
             a["manifest_hash"], a.get("expiry"), a["issued_at"]))

    def get_authorization(self, tenant, key):
        row = self.conn.execute("""SELECT to_jsonb(a)-'created_at' FROM execution_authorization a
            WHERE tenant_id=%s AND id=%s""", (tenant, key)).fetchone()
        return wire(row[0], "work_id") if row else None

    def get_authorization_use(self, tenant, key):
        row = self.conn.execute("""SELECT to_jsonb(u)-'created_at' FROM authorization_use u
            WHERE tenant_id=%s AND authorization_id=%s""", (tenant, key)).fetchone()
        return wire(row[0], "authorization_id", "root_task_id") if row else None

    def _task(self, a, use, *, bound):
        row = self.conn.execute("""SELECT operation,request_snapshot,kind,authorization_use_id,manifest_item_id,
            owner_revision FROM execution_task WHERE tenant_id=%s AND id=%s AND work_id=%s
            AND parent_task_id IS NULL AND business_key=%s AND request_hash=%s
            AND status IN ('NEW','VALIDATING','READY','EXECUTING') FOR UPDATE""",
            (self.tenant, use["root_task_id"]["id"], a["work_id"]["id"], a["root_business_key"],
             use["request_hash"])).fetchone()
        require(row and row[0] in a["capabilities"] and payload_hash(row[1]) == use["request_hash"])
        p, _, _ = self._current(a["work_id"], a["root_business_key"])
        pinned = self.get_idempotency(self.tenant, a["work_id"]["id"], "issue", a["root_business_key"])
        require(row[5] == p["owner_revision"] and use["request_hash"] == pinned["request_hash"] == payload_hash(p))
        items = p["manifest_items"]
        require(row[2] == "GROUP" or len(items) == 1)
        item_id = items[0]["item_id"] if row[2] == "ACTION" else None
        if bound:
            require(str(row[3]) == use["id"] and row[4] == item_id)
        else:
            require(row[3] is None and row[4] in (None, item_id))
        return item_id

    def _child(self, auth, use, child):
        row = self.conn.execute("""SELECT operation,request_snapshot,request_hash,authorization_use_id,
                manifest_item_id,owner_revision FROM execution_task
            WHERE tenant_id=%s AND id=%s AND parent_task_id=%s AND work_id=%s AND kind='ACTION'
              AND status IN ('NEW','VALIDATING','READY','EXECUTING') FOR UPDATE""",
            (self.tenant, child["id"], use["root_task_id"]["id"], auth["work_id"]["id"])).fetchone()
        require(row and row[0] in auth["capabilities"] and payload_hash(row[1]) == row[2])
        p, _, _ = self._current(auth["work_id"], auth["root_business_key"])
        require(payload_hash(p) == use["request_hash"] and row[5] == p["owner_revision"]
                and row[2] in {payload_hash(i) for i in p["manifest_items"]})
        item = row[1]["item_id"]
        require(row[4] in (None, item) and (row[3] is None or str(row[3]) == use["id"]))
        binding = self.get_idempotency(self.tenant, use["id"], "item", item)
        if binding:
            require(binding["result_ref"] == child and binding["request_hash"] == row[2])
        else:
            self.put_idempotency(self.tenant, use["id"], "item", item, row[2], child)
        self.conn.execute("""UPDATE execution_task SET authorization_use_id=%s,manifest_item_id=%s
            WHERE tenant_id=%s AND id=%s""", (use["id"], item, self.tenant, child["id"]))

    def recheck(self, auth, now, *, dispatch, child=None):
        previous = self.get_idempotency(self.tenant, auth["work_id"]["id"], "issue", auth["root_business_key"])
        require(previous and previous["result_ref"]["id"] == auth["id"])
        self.validate_issue(auth, now)
        use = self.get_authorization_use(self.tenant, auth["id"])
        if dispatch:
            require(use)
        if use:
            item = self._task(auth, use, bound=True)
            if dispatch:
                require((item is None) == (child is not None))
                if child is not None:
                    self._child(auth, use, child)

    def preview_recheck(self, auth, now, *, child=None):
        """唯讀版派送前重驗，供排程閘道預覽使用。

        不取得 ``FOR UPDATE``、不建立 item binding，也不寫入 idempotency；但和
        ``recheck(... dispatch=True)`` 一樣核對目前 Work、授權範圍與持續規則。
        """
        previous = self.get_idempotency(self.tenant, auth["work_id"]["id"], "issue", auth["root_business_key"])
        require(previous and previous["result_ref"]["id"] == auth["id"])
        self.validate_issue(auth, now, readonly=True)
        use = self.get_authorization_use(self.tenant, auth["id"])
        require(use)
        # _task/_child 在正式派送會取得列鎖並補 item binding。預覽只需確認
        # 同一 root/use 與子項仍可被該 manifest 涵蓋；實際 TX1 仍會完整重查。
        root = self.conn.execute("""SELECT operation,request_snapshot,kind,authorization_use_id,manifest_item_id,
            owner_revision FROM execution_task WHERE tenant_id=%s AND id=%s AND work_id=%s
            AND parent_task_id IS NULL AND business_key=%s AND request_hash=%s
            AND status IN ('NEW','VALIDATING','READY','EXECUTING')""",
            (self.tenant, use["root_task_id"]["id"], auth["work_id"]["id"], auth["root_business_key"], use["request_hash"])).fetchone()
        require(root and root[0] in auth["capabilities"] and payload_hash(root[1]) == use["request_hash"])
        if child is not None:
            row = self.conn.execute("""SELECT operation,request_snapshot,request_hash,authorization_use_id,
                manifest_item_id,owner_revision FROM execution_task
                WHERE tenant_id=%s AND id=%s AND parent_task_id=%s AND work_id=%s AND kind='ACTION'
                  AND status IN ('NEW','VALIDATING','READY','EXECUTING')""",
                (self.tenant, child["id"], use["root_task_id"]["id"], auth["work_id"]["id"])).fetchone()
            require(row and row[0] in auth["capabilities"] and payload_hash(row[1]) == row[2]
                    and row[2] in {payload_hash(i) for i in self.authority.current(
                        self.tenant, auth["work_id"], auth["root_business_key"])["manifest_items"]})

    def put_authorization_use_if_absent(self, tenant, key, use):
        a = self.get_authorization(tenant, key)
        item = self._task(a, use, bound=False)
        task = use["root_task_id"]["id"]
        self.conn.execute("""INSERT INTO authorization_use
            (tenant_id,id,authorization_id,root_task_id,root_business_key,request_hash,used_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (tenant, use["id"], key, task, use["root_business_key"], use["request_hash"], use["used_at"]))
        self.conn.execute("""UPDATE execution_task SET authorization_use_id=%s,manifest_item_id=%s
            WHERE tenant_id=%s AND id=%s""", (use["id"], item, tenant, task))
        return use, True
