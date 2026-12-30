"""使用隔離 migration、正式 WSGI、兩個 app_role 據點及重啟後的 worker。"""
from io import BytesIO
import json
import subprocess

import psycopg
from psycopg.conninfo import make_conninfo
from test_dev_bootstrap import _migrated_schema, launch, mark, sandbox

from db.repository import db, full_v1
from db.seeds import full_v1 as seed
from scripts.run_full_v1 import runtime
from services.application.__main__ import create_dev_application
from services.application.offers import KINDS
from services.application.runtime import ACTOR
from tests.full_v1.integration.j09_assertions import assert_partial_confirmation


def test_application_journey(sandbox):
    env, admin, app = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    launch(env)
    url = make_conninfo(**app)
    work = seed.ids(seed.DEFAULT, "north")
    assert runtime(app, "tick", "north")["agency_requests"] == 0
    application = create_dev_application(url, store_label="north")

    def call(action, body=None, key="key", token="dev-merchant", wid=work["work"], expected=200):
        data = json.dumps(body).encode() if body is not None else b""
        env = dict(REQUEST_METHOD="GET" if body is None else "POST", PATH_INFO=f"/v1/journeys/{wid}/{action}",
                   CONTENT_LENGTH=str(len(data)), HTTP_AUTHORIZATION="Bearer " + token, HTTP_IDEMPOTENCY_KEY=key)
        env["wsgi.input"] = BytesIO(data)
        status = []
        result = json.loads(b"".join(application(env, lambda s, h: status.append(int(s.split()[0])))))
        assert status == [expected], result
        return result

    from tests.db.full_v1_application.test_application_postgres import _call
    for path in ("onboarding", "metrics", "support", "works"):
        status, data = _call(application, "/v1/" + path, "dev-merchant")
        assert status == 200, data
    with subprocess.Popen(["node", "tests/full_v1/integration/session.mjs", work["work"]],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as controller:
        try:
            for line in controller.stdout:
                request = json.loads(line)
                headers = {"HTTP_" + k.upper().replace("-", "_"): v for k, v in request.get("headers", {}).items()}
                status, result = _call(application, request["path"], "dev-merchant", method=request["method"],
                                       body=json.loads(request.get("body", "null")), headers=headers)
                print(json.dumps(dict(status=status, result=result)), file=controller.stdin, flush=True)
            assert controller.wait(timeout=10) == 0
        finally:
            controller.stdin.close()
    initial = call("trace")
    with db.connect(url) as conn, full_v1.store_transaction(conn, tenant_id=work["store"], actor_id=ACTOR):
        rows = conn.execute("SELECT id::text,status FROM supply_item WHERE tenant_id=%s AND work_id=%s",
                            (work["store"], work["work"])).fetchall()
    assert_partial_confirmation(statuses=dict(rows), displayed={r["id"]: r["status"] for r in initial["segments"]},
        supply_label=initial["supply_label"], impacts=initial["impacts"], completed=initial["completed"])
    assert initial["view_state"] == "PARTIAL"
    call("trace", wid=seed.ids(seed.DEFAULT, "south")["work"], expected=404)
    for token in ("dev-traveler", "dev-partner"):
        call("trace", token=token, expected=403)
    bookings = []
    for kind in (*KINDS, "agency"):
        request = dict(requirements=kind, party_size=2)
        assert call("inquire", request)["status"] == "QUOTED"
        assert call("inquire", dict(request, party_size=3))["status"] == "UNAVAILABLE"
        call("book", dict(request, party_size=3), kind, expected=400)
        receipt = call("book", request, kind)
        assert receipt == call("book", request, kind)
        call("book", dict(request, party_size=1), kind, expected=400)
        assert receipt["status"] == ("RUNNING" if kind == "agency" else "WAITING_DECISION")
        assert not call("trace", wid=receipt["work_id"])["completed"]
        if kind == "agency":
            continue
        wid = receipt["work_id"]
        bookings.append(wid)
        status, traveler = _call(application, "/v1/traveler/works/" + wid, "dev-traveler")
        assert status == 200 and traveler["order_ref"] == receipt["order_id"]
        assert set(traveler) == {"work_id", "order_ref", "status", "next_step", "order", "booking"}
        assert traveler["work_id"] == wid and traveler["booking"]["consent_status"] == "PENDING"
        assert traveler["booking"]["quote"]["kind"] == kind
        assert set(traveler["booking"]["quote"]["sources"]) == {"price", "inventory"}
        assert traveler["order"] == dict(status="PENDING", supplier_booking_status="NOT_REQUESTED",
                                         payment_status="NOT_REQUESTED", refunds=[])
        base = "/v1/bookings/" + wid + "/"
        for token, step, option in (("dev-traveler", "confirm", "accept"), ("dev-merchant", "approve", "approve")):
            status, d = _call(application, base + "challenge", token, method="POST", body={})
            assert status == 200, d
            if step == "confirm":
                assert "inventory_source" not in d["quote"] and "account_id" not in json.dumps(d["quote"])
                assert d["quote"] == traveler["booking"]["quote"]
            args = dict(id=d["id"], revision=d["revision"], payload_hash=d["payload_hash"], option=option)
            headers = {"HTTP_IDEMPOTENCY_KEY": wid, "HTTP_X_APPROVAL_NONCE": d["nonce"]}
            assert _call(application, base + step, "dev-partner", method="POST", body=args, headers=headers)[0] == 403
            assert _call(application, base + step, token, method="POST", body=dict(args, revision=2),
                         headers=headers)[0] == 409
            status, result = _call(application, base + step, token, method="POST", body=args, headers=headers)
            assert status == 200, result
            assert _call(application, base + step, token, method="POST", body=args, headers=headers) == (200, result)
            assert result["status"] == ("WAITING_DECISION" if step == "confirm" else "RUNNING")
    tick = runtime(app, "tick", "north")
    assert tick["agency_requests"] == 1 and tick["bookings_checked"] == 5
    for wid in bookings:
        view = call("trace", wid=wid)
        assert view["completed"] and view["evidence"] and len(view["fees"]) == 2
        assert len(view["payments"]) == 5
        assert len(view["settlements"]) == 15
        assert view["notifications"][0]["status"] == "DELIVERED"
        assert len(view["tasks"][0]["observations"]) == 1
    assert runtime(app, "tick", "north")["agency_requests"] == 0
    package_id = receipt["work_id"]
    package = call("trace", wid=package_id)
    assert len(package["segments"]) == 5 and package["decisions"][0]["status"] == "PENDING"
    assert len(package["orders"]) == 6
    base = "/v1/bookings/" + package_id + "/"
    assert _call(application, base + "challenge", "dev-merchant", method="POST", body={})[0] == 403
    status, card = _call(application, base + "challenge", "dev-traveler", method="POST", body={})
    assert status == 200 and set(card["quote"]["lines"]) == set(KINDS)
    args = dict(id=card["id"], revision=card["revision"], payload_hash=card["payload_hash"], option="accept")
    headers = {"HTTP_X_APPROVAL_NONCE": card["nonce"], "HTTP_IDEMPOTENCY_KEY": package_id}
    assert _call(application, base + "confirm", "dev-traveler", method="POST",
                 headers=headers, body=dict(args, payload_hash="wrong"))[0] == 409
    assert _call(application, base + "confirm", "dev-traveler", method="POST",
                 headers=dict(headers, HTTP_X_APPROVAL_NONCE="not-issued"), body=args)[0] == 409
    assert call("trace", wid=package_id)["decisions"][0]["status"] == "PENDING"
    status, accepted = _call(application, base + "confirm", "dev-traveler", method="POST", headers=headers, body=args)
    assert status == 200 and accepted["status"] == "WAITING_SUPPLY", accepted
    status, shown = _call(application, base + "challenge", "dev-traveler", method="POST", body={})
    assert status == 200 and shown["consent_status"] == "ACCEPTED" and "nonce" not in shown
    for count in range(1, 6):
        runtime(app, "tick", "north")
        progress = call("trace", wid=package_id)
        assert sum(r["status"] == "CONFIRMED" for r in progress["segments"]) == count
        assert progress["completed"] == (count == 5)
        status, traveler = _call(application, "/v1/traveler/works/" + package_id, "dev-traveler")
        assert status == 200 and traveler["order_ref"] is None and "order" not in traveler
        quote = traveler["booking"]["quote"]
        assert sum(line["status"] == "CONFIRMED" for line in quote["lines"].values()) == count
        assert quote["supply_label"] == ("全部確認" if count == 5 else "部分確認")
        assert len(progress["fees"]) == int(count == 5)
    assert not call("trace")["completed"]
    payment = view["payments"][0]
    args = dict(order_id=payment["order_id"], payment_id=payment["id"])
    call("refund", dict(args, payment_id=view["payments"][1]["id"]), expected=400)
    preview = call("refund", args)
    assert preview["status"] == "WAITING_CONSENT"
    base = "/v1/refunds/" + preview["preview_id"] + "/"
    assert _call(application, base + "challenge", "dev-merchant", method="POST", body={})[0] == 403
    status, d = _call(application, base + "challenge", "dev-traveler", method="POST", body={})
    assert status == 200 and d["amount"] == payment["captured_amount_minor_units"]
    assert not call("trace")["refunds"]
    body = dict(id=d["id"], revision=d["revision"], payload_hash=d["payload_hash"], option="accept")
    headers = {"HTTP_IDEMPOTENCY_KEY": "refund", "HTTP_X_APPROVAL_NONCE": d["nonce"]}
    for _ in range(2):
        status, accepted = _call(application, base + "confirm", "dev-traveler", method="POST",
                                 body=body, headers=headers)
        assert status == 200 and accepted["status"] == "ACCEPTED"
    assert runtime(app, "tick", "north")["refunds_checked"] == 1
    assert runtime(app, "tick", "north")["refunds_checked"] == 0
    trace = call("trace")
    assert len(trace["refunds"]) == 1 and trace["refunds"][0]["state"] == "SUCCEEDED"
    assert trace["refunds"][0]["payment_id"] == payment["id"]
    assert len(trace["settlements"]) == 18
    from tests.db.full_v1_application.test_application_postgres import _proposal
    draft = _proposal(work["case"])
    draft["fields"]["channels"] = ["WEB", "PARTNER"]
    status, revision = _call(application, "/v1/workbench/works", "dev-merchant", method="POST", body=draft)
    assert status == 201, revision
    base = "/v1/workbench/works/" + revision["id"] + "/"
    assert _call(application, base + "input", "dev-merchant", method="POST",
                 body=dict(asset_ref="offline-asset", rights_confirmed=True))[0] == 200
    status, card = _call(application, base + "request-decision", "dev-merchant", method="POST",
                         body=dict(expires_at="2099-12-21T02:00:00Z"))
    assert status == 200, card
    runtime(app, "tick", "north")
    impact = call("trace", wid=revision["id"])["improvements"]
    assert len(impact) == 1 and impact[0]["effect"]["observation"]["state"] == "NOT_SCHEDULED"
    d = card["decision"]
    status, running = _call(application, "/v1/workbench/decisions/" + d["id"] + "/submit",
        "dev-merchant", method="POST", headers={"HTTP_X_APPROVAL_NONCE": card["approval_nonce_id"],
        "HTTP_IDEMPOTENCY_KEY": "publish"}, body=dict(selected_option_id="approve",
        if_match_revision=d["revision"], if_match_payload_hash=d["payload_hash"]))
    assert status == 200 and running["status"] == "RUNNING", running
    assert runtime(app, "tick", "north")["publications_checked"] == 1
    status, detail = _call(application, base + "status", "dev-merchant")
    assert status == 200 and detail["channels"] == {"WEB": "pending", "PARTNER": "pending"}, detail
    published = call("trace", wid=revision["id"])
    assert not published["completed"] and len(published["improvements"]) == 1
    assert {t["channel"] for t in published["tasks"] if t["channel"]} == {"WEB", "PARTNER"}
    assert published["improvements"][0]["effect"]["causality"] == "not_established"
    assert call("text", {"message": "確認行程"})["conversation_id"] == work["conversation"]
    voice = call("call", {})
    assert voice["status"] == "ACTIVE"
    assert call("end", {"session_id": voice["session_id"]})["status"] == "DISCONNECTED"
    complaint = call("complain", dict(message="未收到票", category="票券", expectation="請查核"))
    application = create_dev_application(url, store_label="north")
    final = call("trace")
    assert final["case_id"] == voice["case_id"] == complaint["case_id"] == work["case"]
    assert final["complaints"][0]["id"] == complaint["complaint_id"]
    status, result = _call(application, f"/v1/workbench/works/{work['work']}/take-over",
                           "dev-merchant", method="POST", body=dict(case_id=work["case"], reason="原案查核"))
    assert status == 200, result
    assert call("trace")["owner"]["actor_id"] == ACTOR
    assert final["voice"][0]["status"] == "DISCONNECTED" and not final["completed"]
