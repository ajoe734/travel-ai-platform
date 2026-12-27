"""舊 ENG-03 與故障演練專用測試替身。"""
from __future__ import annotations

import copy
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from services.authorization.canonical_json import payload_hash
from services.authorization.errors import (
    actor_role_mismatch,
    authorization_stale,
    cross_tenant_rejected,
    policy_approval_required,
)
from services.authorization.policy import (
    Authority,
    covers,
    require,
    standing_rule_effective_expiry,
    validate_display,
)
from services.authorization.repository import (
    _AUTHORITY_REQUIRED_COMMANDS, _SERVER_NOW_COMMANDS,
)
from services.authorization.temporal import is_at_or_before, parse_timestamp


class InMemoryAuthorizationRepository:
    def _snapshot(self) -> dict[str, Any]:
        return {
            "decisions": copy.deepcopy(self._decisions),
            "approvals": copy.deepcopy(self._approvals),
            "approval_by_decision_revision": copy.deepcopy(self._approval_by_decision_revision),
            "revocations": copy.deepcopy(self._revocations),
            "authorizations": copy.deepcopy(self._authorizations),
            "authorization_uses": copy.deepcopy(self._authorization_uses),
            "dispatched_at": copy.deepcopy(self._dispatched_at),
            "idempotency": copy.deepcopy(self._idempotency),
            "nonces": copy.deepcopy(self._nonces),
            "nonce_seq": self._nonce_seq,
            "grants": copy.deepcopy(self._grants),
            "rejection_reasons": copy.deepcopy(self._rejection_reasons),
            "standing_rule_controls": copy.deepcopy(self._standing_rule_controls),
            "work_cases": copy.deepcopy(self._work_cases),
        }

    def _restore(self, snap: dict[str, Any]) -> None:
        self._decisions = snap["decisions"]
        self._approvals = snap["approvals"]
        self._approval_by_decision_revision = snap["approval_by_decision_revision"]
        self._revocations = snap["revocations"]
        self._authorizations = snap["authorizations"]
        self._authorization_uses = snap["authorization_uses"]
        self._dispatched_at = snap["dispatched_at"]
        self._idempotency = snap["idempotency"]
        self._nonces = snap["nonces"]
        self._nonce_seq = snap["nonce_seq"]
        self._grants = snap["grants"]
        self._rejection_reasons = snap["rejection_reasons"]
        self._standing_rule_controls = snap["standing_rule_controls"]
        self._work_cases = snap["work_cases"]

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._tx_lock:
            snap = self._snapshot()
            try:
                yield
            except BaseException:
                self._restore(snap)
                raise

    @contextmanager
    def command(self, name, args):
        tenant = args["tenant_id"]
        if self.tenant is not None and tenant != self.tenant:
            raise cross_tenant_rejected("tenant mismatch")
        with self.transaction():
            if name in _SERVER_NOW_COMMANDS and args.get("now") is None:
                args["now"] = datetime.now(timezone.utc).isoformat()
            if "idempotency_key" in args and (
                not isinstance(args["idempotency_key"], str) or not args["idempotency_key"].strip()
            ):
                raise ValueError("Idempotency-Key 必填")
            if self.authority is not None:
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

    def validate_issue(self, auth, now):
        if self.authority is None:
            return None
        tenant = auth["tenant_id"]
        work = auth["work_id"]
        root = auth["root_business_key"]
        p = self.authority.current(tenant, work["id"], root)
        if p is None:
            raise authorization_stale("找不到目前的授權範圍")
        if auth.get("grant_refs"):
            grant = self.find_covering_grant(tenant, p["operation"], now, work_id=work, root_business_key=root)
            if not grant or auth["grant_refs"] != [{"tenant_id": tenant, "id": grant["id"]}]:
                raise policy_approval_required("政策矛盾、超額或不適用")
        if auth.get("expiry"):
            require(not is_at_or_before(auth["expiry"], now))
        previous = self.get_idempotency(tenant, work["id"], "issue", root)
        if previous:
            require(previous["request_hash"] == payload_hash(p))
            stored = self.get_authorization(tenant, previous["result_ref"]["id"])
            require(stored is not None and all(stored.get(k) == auth.get(k) for k in (
                "approval_refs", "grant_refs", "consent_refs", "manifest_hash", "capabilities")))
            return stored
        self.put_idempotency(tenant, work["id"], "issue", root, payload_hash(p), {"id": auth["id"]})
        return None

    def recheck(self, authorization, now, *, dispatch, child=None):
        if self.authority is None:
            return
        tenant = authorization["tenant_id"]
        previous = self.get_idempotency(
            tenant, authorization["work_id"]["id"], "issue", authorization["root_business_key"]
        )
        require(previous and previous["result_ref"]["id"] == authorization["id"])
        self.validate_issue(authorization, now)
        use = self.get_authorization_use(tenant, authorization["id"])
        if dispatch:
            require(use)

    def approve(self, approval, selected_option_id):
        stored, created = self.put_approval_if_absent(approval)
        if created:
            d = self.get_decision_revision(approval["tenant_id"], approval["decision_id"]["id"], approval["reviewed_revision"])
            if d is not None:
                self.put_idempotency(
                    approval["tenant_id"], d["id"], "verified", str(d["revision"]),
                    d["payload_hash"], {"id": stored["id"]},
                )
            self.update_decision_status(approval["tenant_id"], approval["decision_id"]["id"],
                                        approval["reviewed_revision"], "APPROVED", selected_option_id)
        return stored, created

    def __init__(self, *, tenant_id: str | None = None, authority: Authority | None = None) -> None:
        self.tenant = tenant_id
        self.authority = authority
        self._tx_lock = threading.RLock()
        self._master_lock = threading.RLock()

        # (tenant_id, decision_id) -> {revision: DecisionRequest dict}
        self._decisions: dict[tuple[str, str], dict[int, dict[str, Any]]] = {}

        # (tenant_id, approval_id) -> ApprovalRecord dict
        self._approvals: dict[tuple[str, str], dict[str, Any]] = {}
        # (tenant_id, decision_id, reviewed_revision) -> approval_id
        self._approval_by_decision_revision: dict[tuple[str, str, int], str] = {}

        # (tenant_id, approval_id) -> [ApprovalRevocation dict, ...] (append-only, first wins)
        self._revocations: dict[tuple[str, str], list[dict[str, Any]]] = {}

        # (tenant_id, authorization_id) -> ExecutionAuthorization dict
        self._authorizations: dict[tuple[str, str], dict[str, Any]] = {}
        # (tenant_id, authorization_id) -> AuthorizationUse dict (0..1)
        self._authorization_uses: dict[tuple[str, str], dict[str, Any]] = {}
        # (tenant_id, authorization_id) -> dispatched_at ISO string, once a worker has
        # actually sent the external call (SD §6; not a domain schema field, ENG-03/05
        # execution-time bookkeeping only).
        self._dispatched_at: dict[tuple[str, str], str] = {}

        # (tenant_id, authorization_id) -> per-root-operation lock (SD §6: "撤回與 dispatch
        # 需在同一授權/根操作鎖上有明確排序").
        self._root_locks: dict[tuple[str, str], threading.Lock] = {}

        # (tenant_id, actor_id, operation, idempotency_key) -> {"request_hash", "result_ref"}
        self._idempotency: dict[tuple[str, str, str, str], dict[str, Any]] = {}

        # nonce_id -> {"tenant_id", "decision_id", "revision", "payload_hash", "consumed"}
        self._nonces: dict[str, dict[str, Any]] = {}
        self._nonce_seq = 0

        # (tenant_id, grant_id) -> grant dict
        self._grants: dict[tuple[str, str], dict[str, Any]] = {}

        # (tenant_id, decision_id, revision) -> {"reason", "rejected_by"}; a reject_decision
        # audit sidecar, not a DecisionRequest field (the schema's additionalProperties: false
        # has no "reason" property, so it is never written onto the versioned record itself).
        self._rejection_reasons: dict[tuple[str, str, int], dict[str, Any]] = {}

        # (tenant_id, approval_id) -> [control record dicts ordered by sequence]
        self._standing_rule_controls: dict[tuple[str, str], list[dict[str, Any]]] = {}
        # (tenant_id, work_id) -> case_id
        self._work_cases: dict[tuple[str, str], str] = {}

    def register_work_case(self, tenant_id: str, work_id: str, case_id: str) -> None:
        self._work_cases[(tenant_id, work_id)] = case_id

    # -- DecisionRequest -----------------------------------------------

    def get_decision_latest(self, tenant_id: str, decision_id: str) -> dict[str, Any] | None:
        revisions = self._decisions.get((tenant_id, decision_id))
        if not revisions:
            return None
        return copy.deepcopy(revisions[max(revisions)])

    def get_decision_revision(self, tenant_id: str, decision_id: str, revision: int) -> dict[str, Any] | None:
        revisions = self._decisions.get((tenant_id, decision_id))
        if not revisions or revision not in revisions:
            return None
        return copy.deepcopy(revisions[revision])

    def put_decision(self, decision: dict[str, Any]) -> None:
        if self.authority is not None:
            validate_display(decision)
        key = (decision["tenant_id"], decision["id"])
        self._decisions.setdefault(key, {})[decision["revision"]] = copy.deepcopy(decision)

    def list_pending_decisions(self, tenant_id: str) -> list[dict[str, Any]]:
        out = []
        for (t, _decision_id), revisions in self._decisions.items():
            if t != tenant_id:
                continue
            latest = revisions[max(revisions)]
            if latest["status"] == "PENDING":
                out.append(copy.deepcopy(latest))
        return out

    def update_decision_status(
        self,
        tenant_id: str,
        decision_id: str,
        revision: int,
        status: str,
        selected_option_id: str | None = None,
    ) -> dict[str, Any]:
        row = self._decisions[(tenant_id, decision_id)][revision]
        row["status"] = status
        if selected_option_id is not None:
            row["selected_option_id"] = selected_option_id
        return copy.deepcopy(row)

    # -- ApprovalRecord --------------------------------------------------

    def get_approval(self, tenant_id: str, approval_id: str) -> dict[str, Any] | None:
        row = self._approvals.get((tenant_id, approval_id))
        return copy.deepcopy(row) if row is not None else None

    def get_approval_by_decision_revision(
        self, tenant_id: str, decision_id: str, reviewed_revision: int
    ) -> dict[str, Any] | None:
        approval_id = self._approval_by_decision_revision.get((tenant_id, decision_id, reviewed_revision))
        if approval_id is None:
            return None
        return self.get_approval(tenant_id, approval_id)

    def put_approval_if_absent(self, approval: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Atomically enforce UNIQUE(tenant_id, decision_id, reviewed_revision)."""
        tenant_id = approval["tenant_id"]
        decision_id = approval["decision_id"]["id"]
        reviewed_revision = approval["reviewed_revision"]
        key = (tenant_id, decision_id, reviewed_revision)
        with self._master_lock:
            existing_id = self._approval_by_decision_revision.get(key)
            if existing_id is not None:
                return copy.deepcopy(self._approvals[(tenant_id, existing_id)]), False
            self._approval_by_decision_revision[key] = approval["id"]
            self._approvals[(tenant_id, approval["id"])] = copy.deepcopy(approval)
            return copy.deepcopy(approval), True

    # -- ApprovalRevocation (append-only, first wins) ---------------------

    def put_revocation_if_absent(
        self, tenant_id: str, approval_id: str, revocation: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        key = (tenant_id, approval_id)
        with self._master_lock:
            existing = self._revocations.get(key, [])
            if existing:
                return copy.deepcopy(existing[0]), False
            self._revocations[key] = [copy.deepcopy(revocation)]
            return copy.deepcopy(revocation), True

    def list_revocations(self, tenant_id: str, approval_id: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(r) for r in self._revocations.get((tenant_id, approval_id), [])]

    def is_approval_effective(self, tenant_id: str, approval_id: str, at: str) -> bool:
        """Read-model projection per ADR 0003: revoked_at is never a column, only derived."""
        approval = self.get_approval(tenant_id, approval_id)
        if approval is None:
            return False
        decision = self.get_decision_revision(tenant_id, approval["decision_id"]["id"], approval["reviewed_revision"])
        if decision is None or decision["status"] != "APPROVED":
            return False
        if decision.get("display_payload") is not None and not is_at_or_before(approval["approved_at"], at):
            return False
        if approval.get("expires_at") is not None and is_at_or_before(approval["expires_at"], at):
            return False
        for revocation in self.list_revocations(tenant_id, approval_id):
            if is_at_or_before(revocation["effective_at"], at):
                return False
        if self.is_standing_rule_paused(tenant_id, approval_id, at=at):
            return False
        return True

    def list_standing_rule_controls(self, tenant_id: str, approval_id: str) -> list[dict[str, Any]]:
        rows = self._standing_rule_controls.get((tenant_id, approval_id), [])
        return [copy.deepcopy(r) for r in sorted(rows, key=lambda r: r["sequence"])]

    def append_standing_rule_control(
        self, tenant_id: str, approval_id: str, record: dict[str, Any]
    ) -> dict[str, Any]:
        key = (tenant_id, approval_id)
        with self._master_lock:
            rows = self._standing_rule_controls.setdefault(key, [])
            if any(r["sequence"] == record["sequence"] for r in rows):
                raise ValueError(f"duplicate standing rule control sequence {record['sequence']}")
            rows.append(copy.deepcopy(record))
        return copy.deepcopy(record)

    def is_standing_rule_paused(self, tenant_id: str, approval_id: str, *, at: str | None = None) -> bool:
        controls = self.list_standing_rule_controls(tenant_id, approval_id)
        if at is not None:
            controls = [c for c in controls if is_at_or_before(c["effective_at"], at)]
        return bool(controls) and controls[-1]["action"] == "PAUSE"

    def check_approver_retained(self, tenant_id: str, approval: dict[str, Any], decision_id: str) -> bool:
        if self.authority is None:
            return True
        return bool(self.authority.permits(
            tenant_id, approval["approved_by"], "retain_approval",
            approval["verified_actor_ref"], decision_id,
        ))

    def has_grant_or_standing_rule(self, tenant_id: str, key: str) -> bool:
        if (tenant_id, key) in self._grants:
            return True
        approval = self.get_approval(tenant_id, key)
        if approval is None:
            return False
        d = self.get_decision_revision(tenant_id, approval["decision_id"]["id"], approval["reviewed_revision"])
        return d is not None and d["decision_type"] == "AUTHORITY_GRANT"

    def get_standing_rule_record(
        self, tenant_id: str, approval_id: str, now: str
    ) -> dict[str, Any] | None:
        approval = self.get_approval(tenant_id, approval_id)
        if approval is None:
            return None
        d = self.get_decision_revision(tenant_id, approval["decision_id"]["id"], approval["reviewed_revision"])
        if d is None or d["decision_type"] != "AUTHORITY_GRANT":
            return None
        p = approval["approved_payload"]
        proof = self.get_idempotency(tenant_id, d["id"], "verified", str(d["revision"]))
        if (not proof or proof["result_ref"]["id"] != approval_id
                or proof["request_hash"] != d["payload_hash"]
                or not p.get("root_business_key") or not approval.get("expires_at")
                or approval["approved_by"]["actor_kind"] != "EMPLOYEE"
                or d.get("selected_option_id") != p.get("approval_option_id")
                or d["payload_hash"] != payload_hash(p) or approval["payload_hash"] != d["payload_hash"]
                or approval["scope_manifest"] != p["manifest_items"]
                or approval.get("policy_version") != p["service_or_policy_version"]):
            return None
        all_revs = self.list_revocations(tenant_id, approval_id)
        effective_revs = [r for r in all_revs if is_at_or_before(r["effective_at"], now)]
        effective_revs.sort(key=lambda r: (parse_timestamp(r["effective_at"]), r.get("created_at", "")))
        revocation = effective_revs[-1] if effective_revs else None
        future_revs = [r for r in all_revs if not is_at_or_before(r["effective_at"], now)]
        future_revs.sort(key=lambda r: (parse_timestamp(r["effective_at"]), r.get("created_at", "")))
        scheduled_revocation = future_revs[0] if future_revs else None
        controls = self.list_standing_rule_controls(tenant_id, approval_id)
        authorizations = []
        for (t, auth_id), auth in self._authorizations.items():
            if t != tenant_id:
                continue
            if any(ref["id"] == approval_id for ref in auth.get("grant_refs", [])):
                wid = auth["work_id"]["id"]
                authorizations.append({
                    "authorization_id": auth_id,
                    "work_id": wid,
                    "case_id": self._work_cases.get((tenant_id, wid), wid),
                    "root_business_key": auth["root_business_key"],
                    "issued_at": auth["issued_at"],
                    "expiry": auth.get("expiry"),
                    "dispatched": self.is_dispatched(tenant_id, auth_id),
                })
        authorizations.sort(key=lambda a: (a["issued_at"], a["authorization_id"]))
        return {
            "approval": approval,
            "decision": d,
            "payload": p,
            "revocation": revocation,
            "scheduled_revocation": scheduled_revocation,
            "control_history": controls,
            "authorizations": authorizations,
            "approver_permitted": self.check_approver_retained(tenant_id, approval, d["id"]),
        }

    def list_standing_rule_records(self, tenant_id: str, now: str) -> list[dict[str, Any]]:
        out = []
        for (t, aid), approval in self._approvals.items():
            if t != tenant_id:
                continue
            rec = self.get_standing_rule_record(tenant_id, aid, now)
            if rec is not None:
                out.append(rec)
        out.sort(key=lambda r: (r["approval"]["approved_at"], r["approval"]["id"]), reverse=True)
        return out

    # -- reject_decision reason sidecar -------------------------------------

    def put_rejection_reason(
        self, tenant_id: str, decision_id: str, revision: int, reason: str, rejected_by: dict[str, Any]
    ) -> None:
        self._rejection_reasons[(tenant_id, decision_id, revision)] = {
            "reason": reason,
            "rejected_by": copy.deepcopy(rejected_by),
        }

    def get_rejection_reason(self, tenant_id: str, decision_id: str, revision: int) -> dict[str, Any] | None:
        row = self._rejection_reasons.get((tenant_id, decision_id, revision))
        return copy.deepcopy(row) if row is not None else None

    # -- ExecutionAuthorization -------------------------------------------

    def put_authorization(self, authorization: dict[str, Any]) -> None:
        for key in {r["id"] for r in authorization.get("grant_refs", [])}:
            if (authorization["tenant_id"], key) in self._grants:
                self.consume_grant_budget(authorization["tenant_id"], key)
        self._authorizations[(authorization["tenant_id"], authorization["id"])] = copy.deepcopy(authorization)

    def get_authorization(self, tenant_id: str, authorization_id: str) -> dict[str, Any] | None:
        row = self._authorizations.get((tenant_id, authorization_id))
        return copy.deepcopy(row) if row is not None else None

    def find_authorizations_referencing_approval(self, tenant_id: str, approval_id: str) -> list[dict[str, Any]]:
        out = []
        for (t, _auth_id), auth in self._authorizations.items():
            if t != tenant_id:
                continue
            refs = list(auth.get("approval_refs", [])) + list(auth.get("grant_refs", []))
            for ref in refs:
                if ref["id"] == approval_id:
                    out.append(copy.deepcopy(auth))
                    break
        return out

    # -- AuthorizationUse ---------------------------------------------------

    @contextmanager
    def lock_for(self, tenant_id: str, authorization_id: str) -> Iterator[None]:
        key = (tenant_id, authorization_id)
        with self._master_lock:
            lock = self._root_locks.setdefault(key, threading.Lock())
        with lock:
            yield

    def get_authorization_use(self, tenant_id: str, authorization_id: str) -> dict[str, Any] | None:
        row = self._authorization_uses.get((tenant_id, authorization_id))
        return copy.deepcopy(row) if row is not None else None

    def put_authorization_use_if_absent(
        self, tenant_id: str, authorization_id: str, use: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Caller must hold ``lock_for(tenant_id, authorization_id)``."""
        key = (tenant_id, authorization_id)
        existing = self._authorization_uses.get(key)
        if existing is not None:
            return copy.deepcopy(existing), False
        self._authorization_uses[key] = copy.deepcopy(use)
        return copy.deepcopy(use), True

    def mark_dispatched(self, tenant_id: str, authorization_id: str, now: str) -> None:
        """Caller must hold ``lock_for(tenant_id, authorization_id)``."""
        self._dispatched_at[(tenant_id, authorization_id)] = now

    def is_dispatched(self, tenant_id: str, authorization_id: str) -> bool:
        return (tenant_id, authorization_id) in self._dispatched_at

    # -- Idempotency ----------------------------------------------------------

    def get_idempotency(self, tenant_id: str, actor_id: str, operation: str, key: str) -> dict[str, Any] | None:
        row = self._idempotency.get((tenant_id, actor_id, operation, key))
        return copy.deepcopy(row) if row is not None else None

    def put_idempotency(
        self, tenant_id: str, actor_id: str, operation: str, key: str, request_hash: str, result_ref: dict[str, Any]
    ) -> None:
        self._idempotency[(tenant_id, actor_id, operation, key)] = {
            "request_hash": request_hash,
            "result_ref": copy.deepcopy(result_ref),
        }

    # -- Confirmation nonce (SD §1: only a trusted UI/voice confirmation endpoint issues these) --

    def issue_nonce(self, tenant_id: str, decision_id: str, revision: int, payload_hash: str, *,
                    actor_id: str | None = None) -> str:
        with self._master_lock:
            self._nonce_seq += 1
            nonce_id = f"nonce-{self._nonce_seq}"
            self._nonces[nonce_id] = {
                "tenant_id": tenant_id,
                "decision_id": decision_id,
                "revision": revision,
                "payload_hash": payload_hash,
                "consumed": False,
            }
            if actor_id is not None:
                self._nonces[nonce_id]["actor_id"] = actor_id
            return nonce_id

    def peek_nonce(self, nonce_id: str) -> dict[str, Any] | None:
        row = self._nonces.get(nonce_id)
        return copy.deepcopy(row) if row is not None else None

    def consume_nonce(self, nonce_id: str) -> dict[str, Any] | None:
        with self._master_lock:
            row = self._nonces.get(nonce_id)
            if row is None or row["consumed"]:
                return None
            row["consumed"] = True
            return copy.deepcopy(row)

    # -- AuthorityGrant stand-in (SD §1; no formal schema yet, see module docstring) --

    def put_grant(self, grant: dict[str, Any]) -> None:
        self._grants[(grant["tenant_id"], grant["id"])] = copy.deepcopy(grant)

    def get_grant(self, tenant_id: str, grant_id: str, *, now: str | None = None) -> dict[str, Any] | None:
        row = self._grants.get((tenant_id, grant_id))
        if row is not None:
            return copy.deepcopy(row)
        if now is None:
            now = datetime.now(timezone.utc).isoformat()
        approval = self.get_approval(tenant_id, grant_id)
        if approval is None or not self.is_approval_effective(tenant_id, grant_id, now):
            return None
        if self.is_standing_rule_paused(tenant_id, grant_id, at=now):
            return None
        d = self.get_decision_revision(tenant_id, approval["decision_id"]["id"], approval["reviewed_revision"])
        if d is None or d["decision_type"] != "AUTHORITY_GRANT":
            return None
        p = approval["approved_payload"]
        proof = self.get_idempotency(tenant_id, d["id"], "verified", str(d["revision"]))
        if (not proof or proof["result_ref"]["id"] != grant_id
                or proof["request_hash"] != d["payload_hash"]
                or not p.get("root_business_key") or not approval.get("expires_at")
                or approval["approved_by"]["actor_kind"] != "EMPLOYEE"
                or d.get("selected_option_id") != p.get("approval_option_id")
                or d["payload_hash"] != payload_hash(p) or approval["payload_hash"] != d["payload_hash"]
                or approval["scope_manifest"] != p["manifest_items"]
                or approval.get("policy_version") != p["service_or_policy_version"]
                or not self.check_approver_retained(tenant_id, approval, d["id"])):
            return None
        expiry = standing_rule_effective_expiry(approval, p) or p["expires_at"]
        count = sum(
            1 for (t, _aid), auth in self._authorizations.items()
            if t == tenant_id and any(ref["id"] == grant_id for ref in auth.get("grant_refs", []))
        )
        return {
            "id": grant_id,
            "expiry": expiry,
            "capabilities": [p["operation"]],
            "budget_remaining": p["max_uses"] - count,
            "payload": p,
            "paused": False,
            "revoked": False,
        }

    def find_covering_grant(self, tenant_id: str, capability: str, now: str, **kwargs) -> dict[str, Any] | None:
        # Legacy stand-in grants (ENG-03 tests)
        for (t, _gid), grant in self._grants.items():
            if t != tenant_id:
                continue
            if grant.get("revoked"):
                continue
            if is_at_or_before(grant["expiry"], now):
                continue
            if capability not in grant.get("capabilities", []):
                continue
            if grant.get("budget_remaining") is not None and grant["budget_remaining"] <= 0:
                continue
            return copy.deepcopy(grant)

        # Standing rules (AUTHORITY_GRANT approvals) with strict conflict check
        work_id = kwargs.get("work_id")
        root_business_key = kwargs.get("root_business_key")
        current = None
        if self.authority is not None and work_id is not None and root_business_key is not None:
            current = self.authority.current(tenant_id, work_id["id"], root_business_key)
        candidates = []
        for (t, aid) in list(self._approvals.keys()):
            if t != tenant_id:
                continue
            grant = self.get_grant(tenant_id, aid, now=now)
            if grant is None or capability not in grant.get("capabilities", []):
                continue
            if current is not None and grant["payload"]["service_or_policy_version"] != current["service_or_policy_version"]:
                continue
            candidates.append(grant)
        if len(candidates) != 1:
            return None
        candidate = candidates[0]
        if current is not None:
            principal = {"actor_kind": current.get("principal_kind", "AI_AGENT")}
            if not covers(candidate["payload"], current, principal):
                return None
        if candidate["budget_remaining"] > 0 or (
            work_id is not None and root_business_key is not None
            and self.get_idempotency(tenant_id, work_id["id"], "issue", root_business_key)
        ):
            return candidate
        return None

    def consume_grant_budget(self, tenant_id: str, grant_id: str) -> None:
        with self._master_lock:
            grant = self._grants[(tenant_id, grant_id)]
            if grant.get("budget_remaining") is not None:
                grant["budget_remaining"] -= 1

    def revoke_grant(self, tenant_id: str, grant_id: str) -> None:
        self._grants[(tenant_id, grant_id)]["revoked"] = True
