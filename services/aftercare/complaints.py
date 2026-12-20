"""目的綁定的客訴入口。未驗證旅客可受理，不可讀取原單。"""
from uuid import UUID

from psycopg.types.json import Jsonb

from db.repository import remedy_repository as repo
from db.repository.outbox_inbox_repository import append_outbox_event
from services.billing.results import tenant
from .complaint_lifecycle import required
from .decision import check
from .service import clock, uid


class Complaints:
    def __init__(self, authority):
        self.authority = authority

    def require(self, conn, actor, purpose, resource):
        check(self.authority.permits(conn, actor, purpose, resource) is True, "無權處理此客訴")

    def intake(self, conn, *, actor, case_id, complaint_id, claim, category, expectation, source, attachments=()):
        case_id, cid = str(UUID(case_id)), str(UUID(complaint_id))
        self.require(conn, actor, "INTAKE", case_id)
        check(source in ("VOICE", "TEXT", "EMAIL", "CHANNEL", "OTHER"), "無效來源")
        store, now = tenant(conn), clock(conn)
        refs = [str(UUID(asset)) for asset in attachments]
        for asset in refs:
            self.require(conn, actor, "COMPLAINT_EVIDENCE", (case_id, asset))
        statement = dict(text=required(claim, "claim"), source=source)
        outcome = dict(category=required(category, "category"), description=required(expectation, "expectation"))
        payload = dict(case_id=case_id, actor=actor, statement=statement, requested_outcome=outcome,
                       attachments=refs, purpose="COMPLAINT_ONLY")
        inserted = conn.execute("""INSERT INTO complaint
            (tenant_id,id,case_id,status,verification_state,customer_statements,requested_outcome)
            VALUES (%s,%s,%s,'OPEN','UNVERIFIED',%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
            (store, cid, case_id, Jsonb([dict(statement, stated_at=now.isoformat())]), Jsonb(outcome))).fetchone()
        if not inserted:
            old = conn.execute("""SELECT payload FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s
                AND aggregate_type='Complaint' AND sequence=1""", (store, cid)).fetchone()
            check(old and old[0] == payload, "受理鍵內容衝突")
            return cid
        append_outbox_event(conn, tenant_id=store, aggregate_type="Complaint", aggregate_id=cid,
            event_id=uid(), sequence=1, resource_revision=1, event_type="Complaint.OPEN",
            schema_version="1", occurred_at=now.isoformat(), payload=payload)
        return cid

    def investigate(self, conn, *, actor, complaint_id, expected_revision, order_id, merchant_statement,
                    facts, evidence):
        store = tenant(conn)
        complaint_id, order_id = str(UUID(complaint_id)), str(UUID(order_id))
        self.require(conn, actor, "VERIFY", (complaint_id, order_id))
        row = repo._lock(conn, store, complaint_id, expected_revision)
        check(row[0] == expected_revision and row[1] in ("OPEN", "CHECKING", "REOPENED"), "非目前調查版本")
        confirmed, previous = conn.execute("""SELECT c.confirmed_facts,e.payload FROM complaint c
            LEFT JOIN outbox_event e ON e.tenant_id=c.tenant_id AND e.aggregate_id=c.id
                AND e.aggregate_type='Complaint' AND e.sequence=c.revision
            WHERE c.tenant_id=%s AND c.id=%s""", (store, complaint_id)).fetchone()
        for fact in facts:
            ref = str(UUID(fact))
            self.require(conn, actor, "CONFIRMED_FACT", (complaint_id, order_id, ref))
            entry = dict(tenant_id=store, id=ref)
            if entry not in confirmed:
                confirmed.append(entry)
        payload = dict(actor=actor, merchant_statement=required(merchant_statement, "merchant_statement"),
                       evidence=required(evidence, "evidence"), confirmed_facts=confirmed,
                       purpose="COMPLAINT_ONLY", order_id=order_id)
        if previous and previous.get("due_at"):
            payload.update(due_at=previous["due_at"], unresolved_items=previous["unresolved_items"],
                           active_actions=repo._active_actions(conn, store, complaint_id))
        check(conn.execute("""UPDATE complaint c SET order_id=o.id,verification_state='VERIFIED',
            confirmed_facts=%s FROM order_record o WHERE c.tenant_id=%s AND c.id=%s
            AND o.tenant_id=c.tenant_id AND o.case_id=c.case_id AND o.id=%s
            AND (c.order_id IS NULL OR c.order_id=o.id) RETURNING c.id""",
            (Jsonb(confirmed), store, complaint_id, order_id)).fetchone(), "非同案訂單")
        return repo._record(conn, store, complaint_id, expected_revision, "CHECKING", payload, clock(conn))

    def transition(self, conn, *, actor, complaint_id, operation, **fields):
        complaint_id = str(UUID(complaint_id))
        commands = {"FOLLOW_UP": repo.follow_up_complaint, "RESOLVE": repo.resolve_complaint,
                    "REOPEN": repo.reopen_complaint}
        check(operation in commands, "未知客訴操作")
        self.require(conn, actor, operation, complaint_id)
        return commands[operation](conn, tenant_id=tenant(conn), complaint_id=complaint_id, **fields)
