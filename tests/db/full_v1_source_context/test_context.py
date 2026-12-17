"""合成據點及外部片段，走 0014、正式組織安裝、app_role 與 StoreSession。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from db.repository import execution_repository
from db.seeds import full_v1 as seed
from services.data_governance import access as data
from services.organization.context import StoreSession
from services.source_context import service
from services.source_context.model import Fact, Question, fragment
from tests.full_v1.source_context import source_cases as samples

DEC = datetime(2026, 12, 1, tzinfo=timezone.utc)
JAN = datetime.fromisoformat(samples.START)
FEB = datetime.fromisoformat(samples.END)
Q = Question("room-1", "web", "breakfast", "guest_terms", DEC)


@pytest.fixture(scope="module", autouse=True)
def install(admin_database_url):
    root = Path(__file__).resolve().parents[3] / "services"
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        if admin.execute("SELECT to_regclass('public.scope_event')").fetchone()[0] is None:
            admin.execute((root / "organization/install.sql").read_text())
        folder = root / "source_context"
        if not admin.execute("SELECT to_regclass('public.context_fact')").fetchone()[0]:
            admin.execute((folder / "install.sql").read_text())
            admin.execute((folder / "uninstall.sql").read_text())
            admin.execute((folder / "install.sql").read_text())


@pytest.fixture
def stores(conn, admin_database_url):
    org, actor = uuid4(), uuid4()
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, org)
        seed.enroll(admin, org, actor, login)
        admin.execute("UPDATE store_membership SET store_role='MANAGER' WHERE actor_id=%s", (actor,))
    session = StoreSession(conn, organization_id=org, actor_id=actor)
    a, b = (seed.ids(org, label) for label in ("north", "south"))
    for x in (a, b):
        with session.command(session.switch(x["store"])) as ctx:
            seed.itinerary(ctx.conn, x)
    return session, a, b


def permit(ctx, key, revision=1, purpose="guest_terms", derive=True):
    now = datetime.now(timezone.utc)
    data.consent(ctx, key, purpose, revision=revision, evidence_ref="同意書",
                 allowed_until=now + timedelta(days=1), retain_until=now + timedelta(days=2),
                 retention_basis="BUSINESS", allow_derivation=derive)


def put(ctx, x, facts, *, kind="WEB", key=None, rev=1, purpose="guest_terms", confirmed=True,
        derive=True, etag=None):
    key = key or str(uuid4())
    src = dict(seed.source(x), purpose=purpose, external_ref=key, source_revision=etag or str(rev),
               observed_at=(DEC + timedelta(hours=rev)).isoformat())
    assert service.record(ctx, src, source_id=key, expected_revision=rev-1, fragment_ref="line:1",
                          confirmed=confirmed, kind=kind, facts=facts) == rev
    if confirmed:
        permit(ctx, key, rev, purpose, derive)
    return key


def fact(value, **kw):
    return replace(Fact("room-1", "web", "breakfast", value, value, DEC, FEB), **kw)


def test_revoke_index_cache_draft_and_inflight(stores, conn):
    session, a, b = stores
    selected = session.switch(a["store"])
    with session.command(selected) as ctx:
        key = put(ctx, a, [fact("含")])
        draft = uuid4()
        conn.execute("""INSERT INTO work (tenant_id,id,case_id,work_type,objective,
            completion_contract_version,completion_conditions,principal,status)
            VALUES (%s,%s,%s,'BOOKING','草稿','v1','{}','{}','DRAFT')""", (ctx.tenant, draft, a["case"]))
        cached = service.reference(ctx, Q, kind="DRAFT", work_id=draft)
        derived = service.reference(ctx, Q, derived=True, kind="DERIVED", work_id=a["work"])
        for state in ("SCHEDULED", "SENT", "UNKNOWN", "PENDING", "DONE"):
            task = uuid4()
            execution_repository.create_execution_task(
                conn, tenant_id=ctx.tenant, task_id=str(task), work_id=a["work"], kind="ACTION",
                operation="supplier.request", business_key="supplier:" + state, request_hash="a"*64,
                request_snapshot={}, postcondition_version="v1", postcondition={})
            conn.execute("INSERT INTO operation_schedule VALUES (%s,%s,%s,%s,1,%s,%s)",
                         (ctx.tenant, a["work"], task, key, FEB, state))
        assert service.reuse(ctx, derived).value == "含"
        before = service.impact(ctx, key, 1)
        assert {r["kind"]: r["next_action"] for r in before} == {
            "DRAFT": "REASSESS", "DERIVED": "REASSESS", "SCHEDULED": "REASSESS",
            "SENT": "RECONCILE", "UNKNOWN": "RECONCILE", "PENDING": "RECONCILE"}
        put(ctx, a, [fact("另購")], key=key, rev=2)
        assert service.impact(ctx, key, 1) == before
        for ref in (cached, derived):
            with pytest.raises(PermissionError):
                service.reuse(ctx, ref)
        for rev, etag in ((2, "late"), (3, "1")):
            with pytest.raises(ValueError):
                put(ctx, a, [fact("含")], key=key, rev=rev, etag=etag)
        cached = service.reference(ctx, Q)
        derived = service.reference(ctx, Q, derived=True)
        assert service.reuse(ctx, cached).value == "另購"
    with session.command(selected) as ctx:
        data.withdraw(ctx, key, Q.purpose, revision=2, reason="撤回")
        assert service.lookup(ctx, Q).state == "MISSING"
        assert not conn.execute("SELECT excerpt FROM context_fact").fetchall()
        for ref in (cached, derived):
            with pytest.raises(PermissionError):
                service.reuse(ctx, ref)
    with session.command(session.switch(b["store"])) as ctx:
        assert not service.impact(ctx, key, 1)
        with pytest.raises(PermissionError):
            service.reuse(ctx, cached)


def test_order_and_evidence(stores):
    session, a, b = stores
    with session.command(session.switch(a["store"])) as ctx:
        permit(ctx, a["version"], purpose="QUOTE")
        data.withdraw(ctx, a["version"], "QUOTE", revision=1, reason="舊版")
        put(ctx, a, [fact("新方案")])
        assert service.order_terms(ctx, a["order"])["content"] == {"promise": "原條件"}
        proof = service.historical_evidence(ctx, a["order"], a["version"], 1, basis="BUSINESS")
        assert proof["use"] == "order_audit" and proof["purpose"] == "QUOTE"
        with pytest.raises(PermissionError):
            service.historical_evidence(ctx, a["order"], a["version"], 1, basis="LEGAL")
        with pytest.raises(PermissionError):
            service.order_terms(ctx, b["order"])


def test_roles_and_access(stores):
    session, a, b = stores
    with session.command(session.switch(a["store"])) as ctx:
        roles = vars(samples.ROLES)
        put(ctx, a, [fact(fragment("SYSTEM", roles, field=k), predicate=k) for k in roles],
            kind="SYSTEM", derive=False)
        for k, v in roles.items():
            q = replace(Q, predicate=k)
            assert service.lookup(ctx, q).value == v
            with pytest.raises(PermissionError):
                service.reference(ctx, q, derived=True)
        with pytest.raises(PermissionError):
            put(ctx, a, [fact("含", case_id=b["case"])])
        put(ctx, a, [fact("含")], confirmed=False)
        assert service.lookup(ctx, Q).state == "MISSING"
        with pytest.raises(PermissionError):
            service.lookup(ctx, replace(Q, purpose="marketing"))
        assert service.lookup(ctx, replace(Q, predicate="price")).state == "CHECK_DESIGNATED_SOURCE"
        key = put(ctx, a, [fact("原旅館", predicate="fulfiller", channel="OTA")], kind="MERCHANT")
        q = replace(Q, predicate="fulfiller", channel="OTA")
        ref = service.reference(ctx, q, work_id=a["work"])
        put(ctx, a, [fact("新旅館", predicate="fulfiller", channel="OTA")], key=key, rev=2, kind="MERCHANT")
        assert service.lookup(ctx, q).value == "新旅館"
        assert str(service.impact(ctx, key, 1)[0]["case_id"]) == a["case"]
        with pytest.raises(PermissionError):
            service.reuse(ctx, ref)


# 外部抽取器的合成輸入。只提供原文和已定位的字詞，不提供問題的答案或優先序。
ANNOTATIONS = {
    samples.PAGE.fragment: ("WEB", "含", "含"),
    samples.OTHER.fragment: ("WEB", "含", "不含"),
    samples.SHEET.fragment: ("TABLE", "不含", "不含"),
    samples.DISPUTE.fragment: ("DOCUMENT", "不含", "含"),
    samples.JAN.fragment: ("MERCHANT", "不含", "含"),
    samples.EXCEPTION.fragment: ("MERCHANT", None, "加贈"),
    samples.INSTRUCTION.fragment: ("DOCUMENT", None, None),
    samples.PRICE.fragment: ("DOCUMENT", None, None),
}


def ingest_sample(ctx, x, item, key, account, revision):
    src = dict(seed.source(x), purpose=item.purpose, external_ref=item.key.external_ref,
               source_revision=item.key.source_revision, account=dict(id=account, tenant_id=ctx.tenant),
               source=dict(id=item.key.source_id, tenant_id=ctx.tenant), observed_at=(datetime.fromisoformat(item.observed_at) - timedelta(days=365)).isoformat())
    kind, breakfast, transfer = ANNOTATIONS[item.fragment]
    if item.key == samples.NEW.key:
        kind = "WEB"
    if kind == "TABLE":
        excerpt = fragment(kind, "方案\n" + item.fragment, field="方案", row=0)
    else:
        excerpt = fragment(kind, item.fragment)
    values = {"breakfast": breakfast, "transfer": transfer}
    if not breakfast and not transfer:
        values = {"price" if item == samples.PRICE else "description": excerpt}
    facts = [Fact(item.key.scope.service_id, item.key.scope.channel, name, value, excerpt,
                  datetime.fromisoformat(item.valid_from),
                  datetime.fromisoformat(item.valid_until) if item.valid_until else FEB + timedelta(days=90),
                  x["case"] if item.case_id else None) for name, value in values.items() if value]
    service.record(ctx, src, source_id=key, expected_revision=revision-1, fragment_ref="範例:1",
                   confirmed=item.confirmed, kind=kind, facts=facts)
    permit(ctx, key, revision, item.purpose)
    if item.usage == "HISTORICAL_ONLY":
        data.withdraw(ctx, key, item.purpose, revision=revision, reason="撤回")
        assert service.versions(ctx, key)[0]["state"] == "WITHDRAWN"


@pytest.mark.parametrize("name", [n for n in samples.CASES if n not in ("old_order", "audit", "marketing")])
def test_sample_resolution(stores, name):
    session, a, b = stores
    scenario = samples.CASES[name]
    q = scenario.query
    streams = {}
    for item in scenario.sources:
        if item.order_id:
            continue  # 成交快照另走 order_terms
        x = b if item.key.scope == samples.SOUTH else a
        with session.command(session.switch(x["store"])) as ctx:
            stream = (x["store"], item.key.account_id, item.key.external_ref)
            if stream not in streams:
                ctx.conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,%s)",
                                 (ctx.tenant, item.key.account_id, item.key.source_id, item.key.scope.channel))
                streams[stream] = (str(uuid4()), 0)
            key, revision = streams[stream]
            ingest_sample(ctx, x, item, key, item.key.account_id, revision+1)
            streams[stream] = key, revision+1
    x = b if q.scope == samples.SOUTH else a
    citations, conflicts, values = set(), set(), {}
    with session.command(session.switch(x["store"])) as ctx:
        case_id = None
        if q.case_id == samples.SPECIAL:
            case_id = x["case"]
        elif q.case_id:
            from db.repository import case_repository
            case_id = str(uuid4())
            case_repository.create_case(ctx.conn, tenant_id=ctx.tenant, case_id=case_id,
                                        case_type="BOOKING", demand_revision=1,
                                        current_owner={"actor_kind": "EMPLOYEE", "actor_id": ctx.actor},
                                        next_step={"summary": "一般案件"})
        predicates = {"internal_note": ["description"], "live_quote": ["price"]}.get(
            q.purpose, [k for k, term in (("breakfast", "早餐"), ("transfer", "接送")) if term in q.question])
        for predicate in predicates:
            answer = service.lookup(ctx, Question(q.scope.service_id, q.scope.channel, predicate,
                                                  q.purpose, datetime.fromisoformat(q.as_of), case_id))
            for c in answer.citations:
                assert c.tenant == x["store"]
                scope = replace(q.scope, service_id=c.fact.service, channel=c.fact.channel)
                dest = conflicts if answer.state == "CLARIFY" else citations
                dest.add(samples.Citation(scope, c.origin_id, c.account_id, c.external_ref, c.source_revision))
            if predicate == "price":
                values["needs_live_lookup"] = answer.state == "CHECK_DESIGNATED_SOURCE"
            elif predicate == "description":
                assert answer.value == samples.INSTRUCTION.fragment
            elif answer.value:
                values[predicate] = answer.value in ("含", "加贈")
    samples.assert_result(scenario, samples.Observation(q, frozenset(citations), conflicts=frozenset(conflicts),
                                                       **values))


def test_case_visibility_and_correction_invalidate_cache(stores, conn):
    from services.organization.context import change_member

    session, a, _ = stores
    viewer = StoreSession(conn, organization_id=session.org, actor_id=uuid4())
    q = replace(Q, at=JAN, case_id=a["case"])
    with session.command(session.switch(a["store"])) as ctx:
        change_member(ctx, viewer.actor, login=conn.execute("SELECT session_user").fetchone()[0], role="VIEWER")
        put(ctx, a, [fact("另購")])
        cached = service.reference(ctx, q)
        put(ctx, a, [fact("贈送", case_id=a["case"], valid_from=JAN)],
            purpose="case_terms", kind="MERCHANT")
        with pytest.raises(PermissionError):
            service.reuse(ctx, cached)
        assert service.lookup(ctx, q).value == "贈送"
    with viewer.command(viewer.switch(a["store"])) as ctx:
        assert service.lookup(ctx, Q).value == "另購"
        with pytest.raises(PermissionError):
            service.lookup(ctx, q)
        with pytest.raises(PermissionError):
            put(ctx, a, [fact("竄改")])
