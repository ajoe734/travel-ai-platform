"""FV1-INTEGRATE-THREAD：雙渠道批准重送、背景派送及重啟後查核。"""

from collections import Counter

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from db.repository import db
from db.seeds import full_v1 as seed
from scripts.run_full_v1 import runtime
from services.application.__main__ import create_dev_application
from services.application.provider import OfflinePublication
from services.application.runtime import ACTOR
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_application.test_application_postgres import _call, _proposal
from tests.db.full_v1_application.test_decision_reconnect import _snapshot
from tests.db.full_v1_integration.test_dev_bootstrap import _migrated_schema, launch, mark, sandbox  # noqa: F401


def _request(app, case):
    draft = _proposal(case)
    draft["fields"]["channels"] = ["WEB", "PARTNER"]
    status, work = _call(app, "/v1/workbench/works", "dev-merchant", method="POST", body=draft)
    assert status == 201, work
    base = f"/v1/workbench/works/{work['id']}/"
    assert _call(app, base + "input", "dev-merchant", method="POST",
                 body=dict(asset_ref="offline-asset", rights_confirmed=True))[0] == 200
    status, card = _call(app, base + "request-decision", "dev-merchant", method="POST",
                         body=dict(expires_at="2099-12-21T02:00:00Z"))
    assert status == 200, card
    decision = card["decision"]
    return work["id"], decision["id"], dict(
        path=f"/v1/workbench/decisions/{decision['id']}/submit", token="dev-merchant", method="POST",
        headers={"HTTP_X_APPROVAL_NONCE": card["approval_nonce_id"], "HTTP_IDEMPOTENCY_KEY": "publish"},
        body=dict(selected_option_id="approve", if_match_revision=decision["revision"],
                  if_match_payload_hash=decision["payload_hash"]),
    )


def _history(repo, tenant, wid):
    # 依整個據點讀取發布回執，不用預期的鍵篩掉意外新增的操作。
    with repo.short_tx(tenant) as conn, conn.cursor(row_factory=dict_row) as cur:
        works = cur.execute("SELECT id FROM work WHERE tenant_id=%s ORDER BY id", (tenant,)).fetchall()
        attempts = cur.execute(
            """SELECT t.business_key, a.*, o.sequence, o.outcome, o.external_ref
                 FROM execution_task t JOIN execution_attempt a
                   ON (a.tenant_id,a.task_id)=(t.tenant_id,t.id)
                 LEFT JOIN execution_attempt_observation o
                   ON (o.tenant_id,o.attempt_id)=(a.tenant_id,a.id)
                WHERE t.tenant_id=%s AND t.work_id=%s ORDER BY a.id,o.sequence""",
            (tenant, wid),
        ).fetchall()
        receipts = cur.execute(
            """SELECT * FROM idempotency_key_record
                WHERE tenant_id=%s AND operation='offline.provider.publication'
                ORDER BY actor_id,idempotency_key""", (tenant,),
        ).fetchall()
        evidence = cur.execute(
            "SELECT * FROM completion_evidence WHERE tenant_id=%s AND work_id=%s ORDER BY id",
            (tenant, wid),
        ).fetchall()
    return works, attempts, receipts, evidence


def _identity(snapshot, tenant, wid, decision):
    work, approvals, authorizations, tasks = snapshot
    assert str(work["id"]) == wid
    approval, = approvals
    auth, = authorizations
    assert str(approval["decision_id"]) == decision and approval["revocation_id"] is None
    assert auth["approval_refs"] == [{"tenant_id": tenant, "id": str(approval["id"])}]
    first, second, root = tasks
    assert root["kind"] == "GROUP" and root["parent_task_id"] is None
    assert auth["use_id"] and auth["use_id"] == root["authorization_use_id"]
    assert auth["root_task_id"] == root["id"]
    assert auth["used_key"] == auth["root_business_key"] == root["business_key"]
    assert {t["request_snapshot"]["channel"] for t in (first, second)} == {"WEB", "PARTNER"}
    for task in (first, second):
        channel = task["request_snapshot"]["channel"]
        assert task["kind"] == "ACTION" and task["parent_task_id"] == root["id"]
        assert task["operation"] == "publication.update"
        assert task["business_key"] == f"publication.update:{wid}:{channel.lower()}"
    return approvals, authorizations, [
        (t["id"], t["parent_task_id"], t["business_key"], t["request_hash"], t["request_snapshot"])
        for t in tasks
    ]


@pytest.mark.parametrize("replay,unknown", [(False, False), (True, False), (True, True)],
                         ids=["control", "lost-approval", "lost-approval-and-partner-response"])
def test_decision_worker_reconnect(sandbox, monkeypatch, replay, unknown):
    env, admin, config = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    launch(env)
    url = make_conninfo(**config)
    store = seed.ids(seed.DEFAULT, "north")
    tenant = store["store"]
    repo = PostgresWorkbenchRepository(lambda: db.connect(url), actor_id=ACTOR)
    assert runtime(config, "tick", "north")["publications_checked"] == 0
    app = create_dev_application(url, store_label="north")
    wid, decision, submit = _request(app, store["case"])
    status_path = f"/v1/workbench/works/{wid}/status"
    keys = {f"publication.update:{wid}:{channel}" for channel in ("web", "partner")}

    # 只在離線供應商邊界記次。讓正式來源先寫回執，再模擬 PARTNER 回應遺失。
    calls = []
    send = OfflinePublication.submit_publication

    def observe(self, tenant_id, business_key, channel, service_version, now, simulate_response_lost=False):
        calls.append((tenant_id, business_key, channel))
        return send(self, tenant_id, business_key, channel, service_version, now,
                    simulate_response_lost or (unknown and channel == "PARTNER"))

    monkeypatch.setattr(OfflinePublication, "submit_publication", observe)

    def snapshot():
        return _snapshot(repo, tenant, wid), _history(repo, tenant, wid), tuple(calls)

    def south_snapshot():
        south = seed.ids(seed.DEFAULT, "south")["store"]
        with repo.short_tx(south) as conn:
            tree = conn.execute(
                """SELECT w.id, t.id, a.id FROM work w
                     LEFT JOIN execution_task t ON (t.tenant_id,t.work_id)=(w.tenant_id,w.id)
                     LEFT JOIN execution_attempt a ON (a.tenant_id,a.task_id)=(t.tenant_id,t.id)
                    WHERE w.tenant_id=%s ORDER BY w.id,t.id,a.id""", (south,),
            ).fetchall()
        return tree, _history(repo, south, wid)

    def rejected(client, request, expected, code, detail):
        before = snapshot()
        status, error = _call(client, **request)
        assert status == expected and error["code"] == code
        assert error.pop("trace_id")
        assert error == dict(type=f"https://travel.example.invalid/problems/{code}", title=code,
                             status=expected, detail=detail, code=code, retryable=False)
        assert snapshot() == before

    def retry():
        before = snapshot()
        status, error = _call(app, **submit)
        assert status == 409 and error["code"] == "DECISION_NOT_PENDING"
        assert snapshot() == before

    works = _history(repo, tenant, wid)[0]
    if replay:
        _call(app, **submit)  # 不依賴回應中的任何 ID 或狀態。
        app = create_dev_application(url, store_label="north")
    else:
        status, result = _call(app, **submit)
        assert status == 200 and result["id"] == wid and result["status"] == "RUNNING"

    approved, history, sent = snapshot()
    assert approved[0]["status"] == "RUNNING" and history == (works, [], [], []) and not sent
    identity = _identity(approved, tenant, wid, decision)
    if replay:
        retry()
    assert runtime(config, "tick", "north")["publications_checked"] == 1
    pending, (current, attempts, receipts, evidence), sent = snapshot()
    assert current == works and _identity(pending, tenant, wid, decision) == identity
    assert pending[0]["status"] == "WAITING_EXTERNAL" and not evidence
    assert pending[0]["waiting_external"]["waiting_reason"] == ("RESULT_UNKNOWN" if unknown else "KNOWN_PENDING")
    assert Counter(sent) == Counter((tenant, f"publication.update:{wid}:{c.lower()}", c) for c in ("WEB", "PARTNER"))
    assert len(receipts) == 2 and {r["idempotency_key"] for r in receipts} == keys
    refs = {}
    for row in receipts:
        key = row["idempotency_key"]
        assert str(row["actor_id"]) == store["account"]
        submission, review = (row["response_snapshot"][name] for name in ("submission", "review"))
        assert submission["status"] == "PENDING" and review["status"] == "SUCCEEDED"
        assert review["data"]["channel"] == key.split(":")[-1].upper()
        assert submission["external_reference"] == review["external_reference"]
        refs[key] = submission["external_reference"]
    assert len(set(refs.values())) == 2
    assert len(attempts) == 2
    for task in pending[3][:2]:
        key = task["business_key"]
        lost = unknown and key.endswith(":partner")
        assert task["authorization_use_id"] == pending[2][0]["use_id"]
        assert task["status"] == ("UNKNOWN" if lost else "WAITING")
        attempt, = [a for a in attempts if a["task_id"] == task["id"]]
        assert attempt["attempt_kind"] == "DISPATCH" and attempt["outcome"] == ("UNKNOWN" if lost else "PENDING")
        if not lost:
            assert attempt["external_ref"] == refs[key]
    status, detail = _call(app, status_path, "dev-merchant")
    assert status == 200 and detail["channels"] == {"WEB": "pending", "PARTNER": "pending"}
    assert not detail["completion_record"] and not detail["completion_evidence"]
    status, trace = _call(app, f"/v1/journeys/{wid}/trace", "dev-merchant")
    assert status == 200 and not trace["completed"]

    if replay:
        retry()
        app = create_dev_application(url, store_label="north")
        retry()
        south = create_dev_application(url, store_label="south")
        read = dict(path=status_path, token="dev-merchant")
        other_store = south_snapshot()
        rejected(south, submit, 404, "WORK_NOT_FOUND", f"no decision {decision}")
        rejected(south, read, 404, "WORK_NOT_FOUND", "查無工作")
        assert south_snapshot() == other_store
        app._sessions.revoke("dev-merchant")
        for request in (submit, read):
            rejected(app, request, 401, "SESSION_INVALID", "登入已失效或憑證無效")

    # runtime 每次重新組裝 worker。查核可增加技術嘗試，但不可再次派送。
    assert runtime(config, "tick", "north")["publications_checked"] == 1
    final, (current, audit, journal, evidence), calls_after = snapshot()
    assert current == works and _identity(final, tenant, wid, decision) == identity
    assert calls_after == sent and journal == receipts
    assert final[0]["status"] == "COMPLETED" and all(t["status"] == "DONE" for t in final[3])
    assert [a for a in audit if a["attempt_kind"] == "DISPATCH"] == attempts
    assert {(a["business_key"], a["external_ref"]) for a in audit
            if a["attempt_kind"] == "RECONCILE" and a["outcome"] == "SUCCEEDED"} == set(refs.items())
    assert {(e["task_id"], e["external_ref"]) for e in evidence} == {
        (t["id"], refs[t["business_key"]]) for t in final[3][:2]
    }
