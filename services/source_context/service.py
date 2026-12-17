"""每個入口由 StoreSession.command 提供交易與身分。無外部操作。"""
from dataclasses import dataclass

from psycopg.rows import dict_row

from db.repository import full_v1
from services.data_governance import access as governance
from services.organization.effective_scope import ResourceKind, Scope
from .model import AUTHORITY, STATIC, Citation, Fact, Question, resolve


def record(ctx, source, *, source_id, expected_revision, fragment_ref, confirmed, kind, facts,
           valid_until=None):
    """一個完整來源版本。限期補充用獨立來源鍵，避免使整份原始資料失效。"""
    ctx.require("MANAGER")
    facts = tuple(facts)
    if (kind not in AUTHORITY or not facts or type(confirmed) is not bool
            or source["usage"] != "ACTIVE" or not fragment_ref.strip()
            or type(expected_revision) is not int or expected_revision < 0
            or source["purpose"] not in ("guest_terms", "case_terms", "internal_note")):
        raise ValueError("來源內容、用途或版本不符")
    for fact in facts:
        if not isinstance(fact, Fact) or (source["purpose"] == "case_terms" and not fact.case_id):
            raise ValueError("缺少事實或案件")
        if fact.case_id:
            ctx.bind(ResourceKind.QUERY, fact.case_id)
    conn = ctx.conn
    latest, repeated = conn.execute("""SELECT coalesce(max(revision),0),
        bool_or(source_revision=%s OR observed_at>=%s) FROM source_version
        WHERE tenant_id=%s AND id=%s""",
        (source["source_revision"], source["observed_at"], ctx.tenant, source_id)).fetchone()
    if latest != expected_revision or repeated:
        raise ValueError("版本已變更或事件過舊")
    revision = latest + 1
    with conn.transaction():
        full_v1.record_source(conn, source, version_id=source_id, revision=revision,
                              fragment_ref=fragment_ref, confirmed=confirmed, valid_until=valid_until)
        for index, f in enumerate(facts):
            conn.execute("""INSERT INTO context_fact VALUES
                (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (ctx.tenant, source_id, revision, index, kind, f.service, f.channel, f.case_id,
                 f.predicate, f.value, f.excerpt, f.valid_from, f.valid_to))
        ctx.audit("CONTEXT_RECORD", source_id, revision=revision, confirmed=confirmed, kind=kind)
    return revision


def lookup(ctx, question, *, derive=False):
    if not isinstance(question, Question) or type(derive) is not bool:
        raise ValueError("查詢格式不符")
    if question.case_id:
        ctx.require("OPERATOR", "MANAGER")
        ctx.bind(ResourceKind.QUERY, question.case_id)
    if question.predicate not in STATIC:
        return resolve(ctx.tenant, question, ())
    if question.purpose not in ("guest_terms", "internal_note", "case_terms"):
        raise PermissionError("請走成交快照或素材權利查核")
    if question.purpose != "guest_terms" or derive:
        ctx.require("OPERATOR", "MANAGER")
    purposes = [question.purpose]
    if question.case_id and question.purpose == "guest_terms":
        purposes.append("case_terms")
    # context_fact 的 RLS 先排除撤回、未確認、逾期與沒有同意的版本。
    rows = ctx.conn.execute("""SELECT v.id,v.revision,v.source_revision,v.fragment_ref,v.observed_at,
        v.purpose,f.kind,v.account_id,a.source_id,v.external_ref,f.service,f.channel,f.predicate,f.value,f.excerpt,f.valid_from,f.valid_to,f.case_id
        FROM context_fact f JOIN source_version v
          ON (f.tenant_id,f.source_id,f.revision)=(v.tenant_id,v.id,v.revision)
        JOIN source_account a ON (a.tenant_id,a.id)=(v.tenant_id,v.account_id)
        WHERE f.tenant_id=%s AND v.purpose=ANY(%s) AND f.predicate=%s
          AND f.service IN ('*',%s) AND f.channel IN ('*',%s)
          AND (f.case_id IS NULL OR f.case_id=%s)
          AND f.valid_from<=%s AND %s<f.valid_to ORDER BY v.id,f.ordinal""",
        (ctx.tenant, purposes, question.predicate, question.service, question.channel,
         question.case_id, question.at, question.at)).fetchall()
    candidates = []
    for key, version, external, ref, observed, purpose, kind, account, origin, resource, *fields, case in rows:
        fact = Fact(*fields, str(case) if case else None)
        candidates.append(Citation(ctx.tenant, str(key), version, external, ref, observed, purpose, kind, fact,
                                   str(account), str(origin), resource))
    answer = resolve(ctx.tenant, question, candidates)
    for c in answer.citations:
        actual = governance.access(ctx, c.source_id, c.purpose, use="DERIVE" if derive else "READ")
        if int(actual["revision"]) != c.revision:
            raise PermissionError("引用版本已變更")
    return answer


@dataclass(frozen=True)
class Reference:
    scope: Scope
    question: Question
    versions: tuple[tuple[str, int], ...]
    derived: bool


def reference(ctx, question, *, derived=False, work_id=None, kind="ANSWER"):
    answer = lookup(ctx, question, derive=derived)
    if answer.state != "CONFIRMED":
        raise PermissionError("沒有可引用的確認內容")
    versions = tuple((c.source_id, c.revision) for c in answer.citations)
    if work_id is not None:
        ctx.require("MANAGER", "OPERATOR")
        if kind not in ("DRAFT", "ANSWER", "DERIVED") or (kind == "DERIVED") != derived:
            raise ValueError("依賴用途不符")
        if kind == "DRAFT":
            ctx.bind(ResourceKind.DRAFT, work_id)
        row = ctx.conn.execute("SELECT case_id FROM work WHERE tenant_id=%s AND id=%s",
                               (ctx.tenant, work_id)).fetchone()
        if not row or (question.case_id and str(row[0]) != question.case_id):
            raise PermissionError("工作或案件不符")
        for key, revision in versions:
            ctx.conn.execute("""INSERT INTO context_dependency VALUES (%s,%s,%s,%s,%s)
                                ON CONFLICT DO NOTHING""", (ctx.tenant, key, revision, work_id, kind))
    return Reference(ctx.scope, question, versions, derived)


def reuse(ctx, ref):
    if ctx.scope != ref.scope:
        raise PermissionError("據點已切換")
    answer = lookup(ctx, ref.question, derive=ref.derived)
    if (answer.state != "CONFIRMED"
            or tuple((c.source_id, c.revision) for c in answer.citations) != ref.versions):
        raise PermissionError("來源或適用規則已變更")
    return answer


def impact(ctx, source_id, revision):
    ctx.require("MANAGER", "OPERATOR")
    with ctx.conn.cursor(row_factory=dict_row) as cur:
        return cur.execute("""SELECT d.work_id,w.case_id,d.kind,NULL::uuid AS task_id,
                'REASSESS' AS next_action FROM context_dependency d
            JOIN work w ON (w.tenant_id,w.id)=(d.tenant_id,d.work_id)
            WHERE d.tenant_id=%s AND d.source_id=%s AND d.revision=%s
              AND w.status NOT IN ('COMPLETED','CANCELLED','FAILED')
              AND (d.kind<>'DRAFT' OR w.status='DRAFT')
            UNION ALL
            SELECT s.work_id,w.case_id,s.state,s.task_id,
                CASE WHEN s.state<>'SCHEDULED' OR t.status IN
                     ('EXECUTING','UNKNOWN','WAITING','VERIFYING','PARTIAL')
                     THEN 'RECONCILE' ELSE 'REASSESS' END
            FROM operation_schedule s JOIN execution_task t
              ON (s.tenant_id,s.task_id)=(t.tenant_id,t.id)
            JOIN work w ON (w.tenant_id,w.id)=(s.tenant_id,s.work_id)
            WHERE s.tenant_id=%s AND s.source_version_id=%s AND s.source_version_revision=%s
              AND s.state NOT IN ('DONE','CANCELLED') AND t.status NOT IN ('DONE','CANCELLED','FAILED')
            ORDER BY work_id,kind,task_id""", (ctx.tenant, source_id, revision)*2).fetchall()


def order_terms(ctx, order_id):
    """只讀成交條件，不能用來建立另一筆報價。"""
    ctx.require("MANAGER", "OPERATOR")
    with ctx.conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute("""SELECT o.id,o.case_id,q.id AS quote_id,q.content,q.content_hash,q.created_at
            FROM order_record o JOIN quote_snapshot q
              ON (o.tenant_id,o.case_id,o.quote_id)=(q.tenant_id,q.case_id,q.id)
            WHERE o.tenant_id=%s AND o.id=%s""", (ctx.tenant, order_id)).fetchone()
    if not row:
        raise PermissionError("找不到成交快照")
    ctx.audit("ORDER_TERMS", order_id, quote=str(row["quote_id"]))
    return dict(row, purpose="order_terms")


def historical_evidence(ctx, order_id, source_id, revision, *, basis):
    order = order_terms(ctx, order_id)
    row = ctx.conn.execute("""SELECT 1 FROM supply_item WHERE tenant_id=%s AND case_id=%s
        AND quote_id=%s AND source_version_id=%s AND source_version_revision=%s""",
        (ctx.tenant, order["case_id"], order["quote_id"], source_id, revision)).fetchone()
    if not row:
        raise PermissionError("非本單來源")
    proof = governance.evidence(ctx, source_id, revision=revision, basis=basis)
    return dict(proof, source_id=str(source_id), revision=revision, order_id=str(order_id), use="order_audit")


def versions(ctx, source_id):
    """管理端版本列表只含狀態與時間。舊版片段不透過此入口外洩。"""
    ctx.require("MANAGER")
    with ctx.conn.cursor(row_factory=dict_row) as cur:
        return cur.execute("""SELECT revision,source_revision,observed_at,valid_until,usage,confirmed,
            purpose, CASE WHEN usage='HISTORICAL_ONLY' THEN 'WITHDRAWN'
              WHEN revision<max(revision) OVER () THEN 'SUPERSEDED'
              WHEN NOT confirmed THEN 'UNCONFIRMED'
              WHEN observed_at>statement_timestamp() THEN 'NOT_YET_OBSERVED'
              WHEN valid_until<=statement_timestamp() THEN 'EXPIRED'
              WHEN NOT source_allowed(id,revision,purpose,'READ') THEN 'NO_CONSENT'
              ELSE 'AVAILABLE' END AS state
            FROM source_version WHERE tenant_id=%s AND id=%s ORDER BY revision DESC""",
            (ctx.tenant, source_id)).fetchall()
