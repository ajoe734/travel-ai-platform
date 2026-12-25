"""把組合報價的旅客同意轉為 agency._consent 所讀的同版 CUSTOMER 紀錄，不授予派送權。"""
from uuid import uuid4

from db.repository import approval_repository, work_repository
from services.agency.service import demand_is_current
from services.authorization.canonical_json import payload_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.workbench.errors import VersionConflictError
from .booking import TRAVELER
from .runtime import identity, require_traveler


class PackageConsent:
    def __init__(self, conn, store, work, decision):
        require_traveler(conn, store, work)
        self.tenant = tenant = store["store"]
        self.store = store
        self.repo = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=self)
        self.decision = d = self.repo.get_decision_latest(tenant, decision)
        self.package = p = d["display_payload"]
        self.confirmed = self.proof = None
        self.conn = conn
        self.work = w = work_repository.get_work(conn, tenant_id=tenant, work_id=work)
        if (w["principal"] != TRAVELER or w["case_id"] != store["case"] or d["requested_role"] != "CUSTOMER"
                or d["decision_type"] != "AGENCY_QUOTE_APPROVAL" or d["work_id"] != ref(tenant, work)
                or p["binding"] != dict(tenant_id=tenant, case_id=store["case"], work_id=work,
                                         quote_id=p["binding"]["quote_id"])
                or p["revision"] != d["target_revision"] or p["policy_ref"] != "offline-v1"
                or payload_hash(p) != d["payload_hash"]):
            raise PermissionError

    def confirmation(self, tenant, evidence_ref):
        if tenant == self.tenant and self.proof and self.proof["evidence_ref"] == evidence_ref:
            return self.proof

    def challenge(self, customer):
        if not customer:
            raise PermissionError
        d, p = self.decision, self.package
        if d["status"] != "PENDING" or self.work["status"] != "RUNNING":
            raise VersionConflictError("組合報價已處理")
        currency, amount = next(iter(p["totals_minor"].items()))
        lines = {k: dict(detail=v["detail"], amount=v["offer"]["total_amount_minor_units"],
                         currency=v["offer"]["currency"]) for k, v in p["lines"].items()}
        quote = dict(kind="agency", lines=lines, totals_minor=p["totals_minor"], currency=currency,
                     total_amount_minor_units=str(amount), party_size=next(iter(p["lines"].values()))["offer"]["party_size"])
        return dict(id=d["id"], revision=d["revision"], payload_hash=d["payload_hash"], quote=quote,
                    quote_id=p["binding"]["quote_id"], work_id=self.work["id"], expires_at=p["expires_at"],
                    nonce=self.repo.issue_nonce(self.tenant, d["id"], d["revision"], d["payload_hash"]))

    def confirm(self, nonce, now):
        d, p, tenant = self.decision, self.package, self.tenant
        record = self.repo.consume_nonce(nonce)
        if (not record or record["decision_id"] != d["id"] or record["revision"] != d["revision"]
                or record["payload_hash"] != d["payload_hash"] or d["status"] != "PENDING"
                or self.work["status"] != "RUNNING" or "approve" not in {o["option_id"] for o in d["options"]}):
            raise VersionConflictError("旅客確認不屬目前組合")
        if not demand_is_current(self.conn, p):
            raise VersionConflictError("需求已變更，須重新報價")
        self.proof = dict(tenant_id=tenant, case_id=ref(tenant, self.store["case"]), subject=TRAVELER,
            target_type="QuoteSnapshot", target_id=p["binding"]["quote_id"], target_revision=p["revision"],
            target_hash=d["payload_hash"], purpose="AGENCY_QUOTE", confirmation_nonce_id=nonce,
            evidence_ref=str(uuid4()), issued_at=now, expires_at=p["expires_at"],
            method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT")
        consent = AuthorizationService(self.repo).record_customer_consent(
            tenant_id=tenant, evidence_ref=self.proof["evidence_ref"])
        # agency 讀取的是 CUSTOMER 的同意投影，不能用商家 manifest 或員工批准替代。
        if (consent["subject"] != self.work["principal"] or consent["target_hash"] != payload_hash(p)
                or consent["target_revision"] != p["revision"] or consent["target_id"] != p["binding"]["quote_id"]):
            raise PermissionError
        approval_repository.approve_decision(self.conn, tenant_id=tenant, decision_id=d["id"],
            reviewed_revision=d["revision"], selected_option_id="approve", approval_id=str(uuid4()),
            approved_by=consent["subject"], verified_actor_ref=identity(self.store).proof_id,
            approved_payload=p, payload_hash=consent["target_hash"], scope_manifest=[], approved_at=now,
            policy_version=p["policy_ref"], expires_at=p["expires_at"], confirmation_evidence=consent["id"])
        return dict(status="WAITING_SUPPLY", work_id=self.work["id"], consent_id=consent["id"])
