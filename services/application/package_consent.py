"""由同一份組合報價重播分項與旅客決定。確認不授予派送權。"""
from datetime import timedelta
from uuid import uuid4

from db.repository import approval_repository, work_repository
from services.agency import service
from services.agency.package import detail
from services.agency.service import demand_is_current
from services.authorization.canonical_json import payload_hash
from services.authorization.policy import Authority
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.authorization.temporal import parse_timestamp
from services.workbench.errors import VersionConflictError, WorkNotFoundError
from .offers import public_detail, public_quote, quote_sources


def _line(tenant, line):
    offer = public_quote(tenant, line["offer"])
    return dict(detail=public_detail(line["detail"]), amount=offer["total_amount_minor_units"],
                **{k: offer[k] for k in ("kind", "units", "party_size", "currency", "currency_scale_ref",
                                         "expires_at", "sources", "terms", "payment_route")})


def _summary(package, previous, state):
    lines = {}
    tenant = package["binding"]["tenant_id"]
    for item, row in package["lines"].items():
        segment = state.segments[item]
        hold = segment.source.hold_until
        lines[item] = dict(_line(tenant, row), status=segment.effective_status, next_action=segment.next_action,
                           hold_until=hold.isoformat() if hold else None, changed=item in state.changed,
                           affected=item in state.affected, depends_on=sorted(segment.source.depends_on))
        if item in state.changed:
            lines[item]["previous"] = _line(tenant, previous["lines"][item])
    totals = {currency: str(amount) for currency, amount in package["totals_minor"].items()}
    quote = dict(kind="agency", revision=package["revision"], lines=lines, totals_minor=totals,
                 delta_minor={currency: str(value) for currency, value in state.delta_minor.items()},
                 expires_at=package["expires_at"], supply_label=state.supply_label,
                 party_size=next(iter(lines.values()))["party_size"])
    if len(totals) == 1:
        currency, amount = next(iter(totals.items()))
        quote.update(currency=currency, total_amount_minor_units=amount,
                     currency_scale_ref=next(iter(lines.values()))["currency_scale_ref"])
    return quote


class PackageConsent(Authority):
    @classmethod
    def read(cls, conn, context, work):
        package, previous, decision, results, _ = service.read_itinerary(
            conn, tenant_id=context.tenant_id, work_id=work["id"])
        if package:
            return cls(conn, context, work, package, previous, decision, results)

    @classmethod
    def for_action(cls, conn, booking, context, work_id, action):
        tenant = context.tenant_id
        row = conn.execute("""SELECT w.case_id::text,EXISTS (
                SELECT 1 FROM work_context x WHERE (x.tenant_id,x.work_id)=(w.tenant_id,w.id)
                AND x.ref_kind='ORDER')
            FROM work w WHERE w.tenant_id=%s AND w.id=%s AND w.work_type='BOOKING'
            AND EXISTS (SELECT 1 FROM work_event e WHERE (e.tenant_id,e.work_id)=(w.tenant_id,w.id)
                        AND e.event_type='AgencyQuoteIssued')""", (tenant, work_id)).fetchone()
        if not row:
            return None
        case, has_order = row
        if context.subject_kind != "TRAVELER" or action not in {"challenge", "confirm"} or has_order:
            raise PermissionError
        service.lock_work(conn, tenant, case, work_id)
        work = work_repository.get_work(conn, tenant_id=tenant, work_id=work_id)
        if not work or work["principal"] != dict(context.actor):
            raise WorkNotFoundError("無此組合報價")
        if booking.store:
            from .runtime import TRAVELER, identity, require_traveler
            if case != booking.store["case"] or work["principal"] != TRAVELER:
                raise PermissionError
            require_traveler(conn, booking.store, work_id)
            verified = identity(booking.store).proof_id
        else:
            binding = booking.binding(conn, context, work_id)
            booking.link(conn, context, binding, action, work_id, case, work["principal"], work_id)
            verified = booking.verified(context)
        review = cls.read(conn, context, work)
        if not review or (review.package["policy_ref"] == "offline-v1") != bool(booking.store):
            raise PermissionError
        review.verified = verified
        return review

    def __init__(self, conn, context, work, package, previous, decision, results):
        self.tenant = tenant = context.tenant_id
        self.repo = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=self)
        self.decision = d = self.repo.get_decision_latest(tenant, decision)
        self.package, self.previous, self.results = package, previous, results
        self.proof = self.verified = None
        self.conn, self.work = conn, work
        if (work["tenant_id"] != tenant or work["principal"] != dict(context.actor)
                or work["work_type"] != "BOOKING" or work["principal"]["actor_kind"] != "CUSTOMER"
                or not d or d["requested_role"] != "CUSTOMER" or d["decision_type"] != "AGENCY_QUOTE_APPROVAL"
                or d["work_id"] != ref(tenant, work["id"]) or d["revision"] != 1
                or package["binding"] != dict(tenant_id=tenant, case_id=work["case_id"], work_id=work["id"],
                                              quote_id=package["binding"]["quote_id"])
                or package["revision"] != d["target_revision"] or d["display_payload"] != package
                or parse_timestamp(d["expires_at"]) != parse_timestamp(package["expires_at"])
                or payload_hash(package) != d["payload_hash"]):
            raise PermissionError

    def confirmation(self, tenant, evidence_ref):
        if tenant == self.tenant and self.proof and self.proof["evidence_ref"] == evidence_ref:
            return self.proof

    def _current_sources(self):
        for row in self.package["lines"].values():
            for source in quote_sources(self.tenant, row["offer"]).values():
                try:
                    service._source(self.conn, source)
                except ValueError:
                    return False
        return True

    def _state(self, now):
        d, p = self.decision, self.package
        consent = service._consent(self.conn, self.work, p, d["id"], now) if d["status"] == "APPROVED" else None
        state, *_ = detail(p, self.results, now, timedelta(minutes=5), previous=self.previous, consent_hash=consent)
        if parse_timestamp(now) >= parse_timestamp(p["expires_at"]):
            return state, "EXPIRED"
        if consent and state.required_consent is None:
            return state, "ACCEPTED"
        if (d["status"] != "PENDING" or self.work["status"] != "RUNNING"
                or "approve" not in {o["option_id"] for o in d["options"]}
                or any(line.effective_status in {"EXPIRED", "CANCELLED", "DECLINED"}
                       for line in state.segments.values()) or not self._current_sources()):
            return state, "UNAVAILABLE"
        return state, "PENDING"

    def summary(self):
        now = self.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        state, status = self._state(now)
        return dict(quote=_summary(self.package, self.previous, state), consent_status=status,
                    quote_id=self.package["binding"]["quote_id"], expires_at=self.package["expires_at"])

    def challenge(self, customer):
        if not customer or not self.verified:
            raise PermissionError
        d = self.decision
        shown = self.summary()
        shown.update(id=d["id"], revision=d["revision"], payload_hash=d["payload_hash"], work_id=self.work["id"])
        if shown["consent_status"] == "PENDING":
            shown["nonce"] = self.repo.issue_nonce(self.tenant, d["id"], d["revision"], d["payload_hash"])
        return shown

    def confirm(self, nonce, now):
        d, p, tenant = self.decision, self.package, self.tenant
        if not self.verified or not demand_is_current(self.conn, p) or self._state(now)[1] != "PENDING":
            raise VersionConflictError("組合報價或需求已改變，須重新報價")
        record = self.repo.consume_nonce(nonce)
        if (not record or record["decision_id"] != d["id"] or record["revision"] != d["revision"]
                or record["payload_hash"] != d["payload_hash"]):
            raise VersionConflictError("旅客確認不屬目前組合")
        self.proof = dict(tenant_id=tenant, case_id=ref(tenant, self.work["case_id"]), subject=self.work["principal"],
            target_type="QuoteSnapshot", target_id=p["binding"]["quote_id"], target_revision=p["revision"],
            target_hash=d["payload_hash"], purpose="AGENCY_QUOTE", confirmation_nonce_id=nonce,
            evidence_ref=str(uuid4()), issued_at=now, expires_at=p["expires_at"],
            method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT")
        consent = AuthorizationService(self.repo).record_customer_consent(
            tenant_id=tenant, evidence_ref=self.proof["evidence_ref"])
        if (consent["subject"] != self.work["principal"] or consent["target_hash"] != payload_hash(p)
                or consent["target_revision"] != p["revision"] or consent["target_id"] != p["binding"]["quote_id"]):
            raise PermissionError
        approval_repository.approve_decision(self.conn, tenant_id=tenant, decision_id=d["id"],
            reviewed_revision=d["revision"], selected_option_id="approve", approval_id=str(uuid4()),
            approved_by=consent["subject"], verified_actor_ref=self.verified,
            approved_payload=p, payload_hash=consent["target_hash"], scope_manifest=[], approved_at=now,
            policy_version=p["policy_ref"], expires_at=p["expires_at"], confirmation_evidence=consent["id"])
        return dict(status="WAITING_SUPPLY", work_id=self.work["id"], consent_status="ACCEPTED")
