"""併入 Work（take-over）的唯讀查核與租約衝突。正式 WSGI、ThreadRuntime、WorkbenchService、app_role 與 PG。

只有登入、收件匣認領與交還的來源讀取是合成資料。
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import psycopg
import pytest

from db.repository import db, full_v1, work_repository
from services.application.http import Application, StaticSessionResolver
from services.application.threads import ThreadRuntime
from services.conversations.ownership import apply_thread_event
from services.conversations.work_takeover_evidence import read_work_takeover_evidence
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.db.full_v1_application.test_thread_http import login
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import ref, stores, uid
from tests.full_v1.application.test_http_entrypoint import call

NOW = "2026-12-26T00:00:00+00:00"
TABLES = ("work_event", "outbox_event", "ownership", "reply_lease", "case_record", "work")


@pytest.fixture
def side(conn, stores, app_database_url, admin_database_url):
    """一個已由 staff 認領（epoch 4）、尚未併入 Work 的 Thread。"""
    actor, x, other = stores
    tenant, colleague = x["store"], uid()
    with conn.transaction():
        role, = conn.execute("SELECT session_user").fetchone()
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,%s)",
                      (tenant, colleague, role))
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        lease, request = start(conn, x)
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        claim = replace(request, kind="CLAIM", expected_epoch=3, event_id=uid(), actor=ref(x, actor), source="INBOX",
                        accepted_evidence=ref(x, uid()), connected_evidence=ref(x, uid()))
        proof = dict(thread=claim.thread, attempt=claim.attempt, actor=claim.actor, expected_epoch=3,
                     accepted=claim.accepted_evidence, connected=claim.connected_evidence, outcome="CLAIMED")
        assert apply_thread_event(conn, claim, read_evidence=lambda *_: proof)["owner_epoch"] == 4

    def connect():
        return db.connect(app_database_url)

    merchant = login(x, actor)
    sessions = StaticSessionResolver({
        "staff": merchant, "colleague": login(x, colleague), "south": login(other, actor),
        "reader": replace(merchant, capabilities=merchant.capabilities - {"workbench:write"})})
    threads = ThreadRuntime(connect, lambda *_: True, "MOCK")
    # PostgresWorkbenchRepository 綁定單一登入者，與正式組裝相同。
    apps = {name: Application(
        sessions=sessions, threads=threads,
        workbench=WorkbenchService(PostgresWorkbenchRepository(connect, actor_id=person)),
        source_reader=lambda *_: {"price": 1800}, ai_owner=dict(actor_kind="AI_AGENT", actor_id=lease["owner"]["id"]))
        for name, person in (("staff", actor), ("colleague", colleague), ("south", actor), ("reader", actor))}
    thread, attempt = lease["thread"]["id"], request.attempt["id"]
    key = dict(case_id=x["case"], work_id=x["work"], attempt_id=attempt, owner_epoch=4)

    def post(path, body, token="staff", **headers):
        status, result, _ = call(apps[token], "POST", path, token=token, body=body, headers=headers)
        return status, result

    def work(action, epoch, token="staff", **body):
        return post(f"/v1/workbench/works/{x['work']}/{action}", dict(body, case_id=x["case"], expected_lease=dict(
            thread_id=thread, attempt_id=attempt, owner_epoch=epoch)), token)

    def written():
        """兩個據點在相關資料表的完整內容。"""
        with psycopg.connect(admin_database_url) as admin:
            return {table: admin.execute(
                f"SELECT to_jsonb(t)::text FROM {table} t WHERE tenant_id::text=ANY(%s) ORDER BY 1",
                ([tenant, other["store"]],)).fetchall() for table in TABLES}

    return SimpleNamespace(
        x=x, other=other, actor=actor, colleague=colleague, thread=thread, attempt=attempt, key=key, post=post,
        written=written, store=dict(tenant_id=tenant, actor_id=actor), admin=admin_database_url,
        take_over=lambda token="staff", epoch=4: work("take-over", epoch, token, reason="inbox"),
        hand_back=lambda epoch=5: work("return-to-ai", epoch, ai_proposal={"price": 1800}),
        release=lambda: post(f"/v1/threads/{thread}/release", {"expected_epoch": 4}, HTTP_IDEMPOTENCY_KEY=uid()),
        evidence=lambda token="staff", **change: post(
            f"/v1/threads/{thread}/takeover-evidence", dict(key, **change), token))


def taken_over(side):
    with psycopg.connect(side.admin) as admin:
        return admin.execute(
            """SELECT (SELECT count(*) FROM work_event WHERE tenant_id=%(t)s AND work_id=%(w)s
                       AND event_type='work.taken_over'),
                      (SELECT count(*) FROM outbox_event WHERE tenant_id=%(t)s AND aggregate_id=%(w)s
                       AND event_type='work.taken_over'),
                      (SELECT count(*) FROM ownership WHERE tenant_id=%(t)s AND case_id=%(c)s),
                      (SELECT owner_revision FROM case_record WHERE tenant_id=%(t)s AND id=%(c)s)""",
            dict(t=side.x["store"], w=side.x["work"], c=side.x["case"])).fetchone()


def test_evidence_only_accepts_my_own_original_takeover(side):
    assert side.evidence() == (200, {"verified": False})
    assert side.take_over()[0] == 200
    before = side.written()
    for _ in range(2):
        assert side.evidence() == (200, {"verified": True})
    # 同店同事不能認領別人的操作，任一識別值不符也不行。
    assert side.evidence("colleague") == (200, {"verified": False})
    for change in (dict(case_id=uid()), dict(work_id=uid()), dict(attempt_id=uid()), dict(owner_epoch=3),
                   dict(owner_epoch=5), dict(case_id=side.other["case"]), dict(work_id=side.other["work"])):
        assert side.evidence(**change) == (200, {"verified": False}), change
    for token in ("south", "reader"):
        status, problem = side.evidence(token)
        assert (status, problem["code"]) == (403, "SCOPE_DENIED"), token
    assert side.written() == before
    # 之後交還 AI，原事件仍在，結論不變。
    assert side.release()[0] == 200
    assert side.hand_back()[0] == 200
    assert side.evidence() == (200, {"verified": True})


def test_evidence_rejects_malformed_and_claimed_identity(side):
    assert side.take_over()[0] == 200
    before = side.written()
    path = f"/v1/threads/{side.thread}/takeover-evidence"
    for change in (dict(work_id=side.key["work_id"].upper()), dict(work_id="w1"), dict(case_id="c1"),
                   dict(attempt_id="a1"), dict(owner_epoch=0), dict(owner_epoch=True), dict(owner_epoch="4"),
                   dict(actor_id=side.actor), dict(tenant_id=side.x["store"]), dict(actor=side.actor)):
        status, problem = side.post(path, dict(side.key, **change))
        assert status == 400, (change, problem)
    for field in side.key:
        assert side.post(path, {k: v for k, v in side.key.items() if k != field})[0] == 400, field
    assert side.written() == before


@pytest.mark.parametrize("change", ["duplicate", "other_work", "actor", "attempt", "thread", "epoch_format", "revision"])
def test_evidence_rejects_contradictory_events(conn, side, change):
    """事件表只能新增。重複或內容矛盾的事件都不能當作本人的接手。"""
    x, actor = side.x, side.actor
    event = dict(owner_revision=1, new_owner=dict(actor_kind="EMPLOYEE", actor_id=actor),
                 thread=ref(x, side.thread), owner_epoch=4, handoff_attempt=ref(x, side.attempt))
    changed = {
        "actor": dict(new_owner=dict(actor_kind="EMPLOYEE", actor_id=side.colleague)),
        "attempt": dict(handoff_attempt=ref(x, uid())),
        "thread": dict(thread=dict(tenant_id=side.other["store"], id=side.thread)),
        "epoch_format": dict(owner_epoch=4.0),
        "revision": dict(owner_revision=2),
    }.get(change, {})
    work = x["work"]

    def append(payload, work_id):
        work_repository.append_work_event(conn, tenant_id=x["store"], work_id=work_id, event_type="work.taken_over",
                                          schema_version="1.0", payload=payload, occurred_at=NOW, resource_revision=1)

    with full_v1.store_transaction(conn, **side.store):
        append(dict(event, **changed), work)
        read = dict(tenant_id=x["store"], thread_id=side.thread, **side.key)
        assert read_work_takeover_evidence(conn, **read) is (not changed)
        if change == "duplicate":
            append(event, work)
        if change == "other_work":
            second = uid()
            conn.execute(
                """INSERT INTO work SELECT (jsonb_populate_record(w, jsonb_build_object('id', %s::text))).*
                   FROM work w WHERE tenant_id=%s AND id=%s""", (second, x["store"], work))
            append(event, second)
        assert read_work_takeover_evidence(conn, **read) is False


def test_identical_takeovers_commit_once(side):
    gate = Barrier(2)

    def send(_):
        gate.wait(timeout=10)
        return side.take_over()

    with ThreadPoolExecutor(2) as pool:
        results = sorted(pool.map(send, range(2)), key=lambda result: result[0])
    assert [status for status, _ in results] == [200, 409]
    assert results[1][1]["code"] == "VERSION_CONFLICT"
    assert taken_over(side) == (1, 1, 2, 1)
    before = side.written()
    # 晚到的原請求也只會得到衝突。
    status, problem = side.take_over()
    assert (status, problem["code"]) == (409, "VERSION_CONFLICT")
    assert side.written() == before
    assert side.evidence() == (200, {"verified": True})


def test_moved_lease_is_a_conflict_without_writes(side):
    def conflict(result):
        assert (result[0], result[1]["code"]) == (409, "VERSION_CONFLICT")
        assert side.written() == before

    before = side.written()
    conflict(side.take_over("colleague"))
    conflict(side.take_over(epoch=3))
    conflict(side.hand_back(4))
    assert side.take_over()[0] == 200
    assert side.release()[0] == 200
    before = side.written()
    conflict(side.take_over())
    conflict(side.hand_back(4))
    assert side.hand_back()[0] == 200
    before = side.written()
    conflict(side.hand_back())


def test_scope_refusals_keep_their_status(side):
    """他店、唯讀、不屬於本店的案件與撤權都不是租約衝突。"""
    before = side.written()
    path = f"/v1/workbench/works/{side.x['work']}/take-over"
    lease = dict(thread_id=side.thread, attempt_id=side.attempt, owner_epoch=4)
    body = dict(case_id=side.x["case"], reason="inbox", expected_lease=lease)
    for token, change, expected in (("south", {}, (404, "WORK_NOT_FOUND")), ("reader", {}, (403, "SCOPE_DENIED")),
                                    ("staff", dict(case_id=side.other["case"]), (403, "SCOPE_DENIED"))):
        status, problem = side.post(path, dict(body, **change), token)
        assert (status, problem["code"]) == expected, (token, change)
    with psycopg.connect(side.admin) as admin:
        admin.execute("UPDATE store_membership SET revoked_at=now() WHERE tenant_id=%s AND actor_id=%s",
                      (side.x["store"], side.actor))
    assert side.evidence()[0] == 403
    assert side.take_over()[0] == 403
    assert side.written() == before
