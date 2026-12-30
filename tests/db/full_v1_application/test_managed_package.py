"""原行程服務發行四分項，由受管應用查回、同意和改版。外部來源沿用合成讀值。"""
from dataclasses import replace
import json

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import db, full_v1
from services.agency.service import process
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.threads import ThreadRuntime, create_application
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_agency.test_agency_process import itinerary, record, revise_source
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_managed_booking import post
from tests.db.full_v1_application.test_traveler_work_pg import grant_for_work
from tests.db.full_v1_authorization.test_identity_link_reader import _binding, _grant, _room, ref, uid


def test_current_itinerary_needs_its_own_read_and_booking_grants(conn, itinerary, app_database_url):
    key, issue, access, subject = itinerary
    tenant, work, case = key["tenant_id"], key["work_id"], key["case_id"]
    view = process(conn, **key, issue=dict(issue, expected_revision=0))
    scope = dict(store=tenant, case=case, order=work)
    thread = uid()
    with full_v1.store_transaction(conn, **access):
        session, conversation = _room(conn, scope, thread=thread)
        link = _grant(conn, scope, session=session, conversation=conversation, subject=subject["actor_id"])
        booking = dict(_binding(link, session=session, thread=thread), work=ref(tenant, work))
    guest = AuthenticatedContext(tenant, subject, "TRAVELER",
            frozenset({"traveler:work:read", "traveler:booking:confirm"}), session_id=session)
    sessions = StaticSessionResolver(dict(guest=guest, wrong=replace(guest, session_id=uid()),
                                          other=replace(guest, actor=dict(subject, actor_id=uid()))))
    directory = {"BOOK": booking}

    def rebuild():
        connect = lambda: db.connect(app_database_url)
        return create_application(
            sessions=sessions, repository=PostgresWorkbenchRepository(connect, actor_id=access["actor_id"]),
            connector=OtaDelayedPublicationMock(), threads=ThreadRuntime(connect, lambda *_: False, "MOCK"),
            environment="MOCK", traveler_binding=lambda conn, ctx, work, *, purpose: directory.get(purpose),
            booking_source=lambda *_: pytest.fail("既有組合不可借用單項來源重新報價"))

    app = rebuild()
    path = f"/v1/bookings/{work}/"
    read = f"/v1/traveler/works/{work}"
    assert _call(app, read, "guest")[0] == 403
    with full_v1.store_transaction(conn, **access):
        directory["traveler:work:read"] = grant_for_work(
            conn, link, booking, work=work, resource=work, purpose="traveler:work:read")

    def challenge(token="guest"):
        return _call(app, path + "challenge", token, method="POST", body={})

    assert challenge("wrong")[0] == 403 and challenge("other")[0] == 404
    status, projection = _call(app, read, "guest")
    assert status == 200 and projection["order_ref"] is None and "order" not in projection
    assert projection["booking"]["consent_status"] == "PENDING"
    status, first = challenge()
    assert status == 200 and first["quote"] == projection["booking"]["quote"] and first["nonce"]
    assert set(first["quote"]["lines"]) == {"room", "tour", "ride", "pass"}
    assert all(key not in json.dumps(first) for key in ("owner", "evidence", "account", "external_ref"))
    status, accepted = post(app, path, "guest", "confirm", "v1", first)
    assert status == 200 and accepted == dict(status="WAITING_SUPPLY", work_id=work, consent_status="ACCEPTED")
    assert post(rebuild(), path, "guest", "confirm", "v1", first) == (200, accepted)
    assert post(app, path, "guest", "confirm", "again", first)[0] == 409
    status, shown = challenge()
    assert status == 200 and shown["consent_status"] == "ACCEPTED" and "nonce" not in shown
    for name in ("room", "tour", "pass"):
        view = process(conn, **key, event=record(conn, itinerary, view, name, "CONFIRMED"))
    status, projection = _call(rebuild(), read, "guest")
    assert status == 200 and projection["booking"]["quote"]["supply_label"] == "部分確認"
    assert projection["status"] != "COMPLETED"
    price = issue["catalog"].readings[tenant, "ride", "PRICE"]
    price.data.update(amount_minor=3900, revision="2")
    price.ref.update(source_revision="2")
    revise_source(conn, access, price)
    updated = process(conn, **key, issue=dict(issue, expected_revision=1))
    assert updated["state"].required_consent
    status, second = challenge()
    assert status == 200 and second["consent_status"] == "PENDING"
    assert second["quote"]["revision"] == 2 and second["quote"]["delta_minor"] == {"TWD": "300"}
    assert second["quote"]["lines"]["ride"]["previous"]["amount"] == "3600"
    assert post(app, path, "guest", "confirm", "v1", second)[0] == 409
    assert post(app, path, "guest", "confirm", "old-proof", dict(second, nonce=first["nonce"]))[0] == 409
    assert post(app, path, "guest", "confirm", "v2", second)[0] == 200
    assert process(conn, **key)["state"].required_consent is None
    with full_v1.store_transaction(conn, **access):
        assert conn.execute("""SELECT target_revision FROM customer_consent
            WHERE tenant_id=%s AND case_id=%s AND purpose='AGENCY_QUOTE' ORDER BY target_revision""",
            (tenant, case)).fetchall() == [(1,), (2,)]
        full_v1.append_identity(conn, dict(link["identity"], revision=2, status="REVOKED",
                                           revocation=ref(tenant, uid())), case_id=case)
    assert _call(app, read, "guest")[0] == challenge()[0] == 403
    assert post(rebuild(), path, "guest", "confirm", "v2", second)[0] == 403
