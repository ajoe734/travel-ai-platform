"""正式 QuoteCatalog 與行程函式，僅合成接入端 Reading。"""
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.idempotency import request_hash
from services.agency import service
from services.agency.itinerary_state import Scope
from services.agency.package import Requirement, alternatives, compose, detail, impacts, inquiry_board
from services.agency.service import apply_result
from services.authorization.canonical_json import payload_hash
from services.fulfillment.quote_availability import Product, QuoteCatalog, Reading, Source, source_ref

NOW = "2026-12-01T00:00:00Z"
END = "2026-12-01T02:00:00Z"
LEAD = timedelta(minutes=15)
TENANT = str(uuid4())
SCOPE = Scope(TENANT, "work", "chain")


def inputs(tenant=TENANT, now=NOW, end=END, service_at="2027-03-01T03:00:00Z"):
    catalog = QuoteCatalog()
    check_in = (datetime.fromisoformat(service_at) + timedelta(hours=8)).date()
    check_out = check_in + timedelta(days=1)
    requirements = {}
    for name, amount in (("room", 10400), ("ride", 3600), ("tour", 3200), ("pass", 1400)):
        account = Source(str(uuid4()), str(uuid4()), name)
        price = replace(account, external_ref=name + "-price")
        kind, terms, stock = {
            "room": ("lodging", dict(check_in=str(check_in), check_out=str(check_out),
                                     rooms=1, guests_per_room=2), {str(check_in): 1}),
            "ride": ("transport", {"kind": "seats"}, {"seats": 1}),
            "tour": ("experience", {"shared": []},
                     {"tour": {"session_id": "tour", "capacity": 2, "booked": 1}}),
            "pass": ("ticket", {"venue": "gate"}, dict(venue="gate", remaining=1, expires_at=end)),
        }[name]
        catalog.products[tenant, name] = Product(kind, price, account, "TWD", "iso-TWD", terms)
        catalog.readings[tenant, name, "PRICE"] = Reading(
            source_ref(tenant, price, "PRICE", now, "1"), end,
            dict(amount_minor=amount, currency="TWD", revision="1", evidence_refs=["rate-" + name]))
        catalog.readings[tenant, name, "INVENTORY"] = Reading(
            source_ref(tenant, account, "INVENTORY", now, request_hash(stock)), end, stock)
        requirements[name] = Requirement(
            name, "旅行社", name, "收款方", "客服", "負責人-" + name, end, service_at,
            "Asia/Taipei", "服務", "小費", "依原單", "核對集合", "核對已付費用",
            ("ride",) if name == "tour" else ())
    return dict(catalog=catalog, requirements=requirements, party=1, deadline=end,
                demand_revision=1, policy_ref="all-v1", reason="組合詢價")


def quote(params, **extra):
    return compose(scope=SCOPE, case_id="case", now=NOW, **params, **extra)


@pytest.mark.parametrize("invalid", [
    None, "approval", "decision", "both", "expired",
    "approved_by", "verified_actor_ref", "policy_version", "approval_hash",
    "payload_hash", "selected_option_id", "work_id", "target_revision",
])
def test_consent_requires_both_matching_records(monkeypatch, invalid):
    package = quote(inputs())
    work = dict(tenant_id=TENANT, id=SCOPE.work_id, principal=dict(actor_kind="CUSTOMER", actor_id="guest"))
    approval = dict(approved_by=work["principal"], verified_actor_ref="proof", policy_version=package["policy_ref"],
                    payload_hash=payload_hash(package))
    decision = dict(selected_option_id="approve", work_id=work["id"], target_revision=package["revision"],
                    payload_hash=approval["payload_hash"])
    if invalid == "approval_hash":
        approval["payload_hash"] = "other"
    elif invalid in ("approved_by", "verified_actor_ref", "policy_version"):
        approval[invalid] = {"approved_by": dict(actor_kind="CUSTOMER", actor_id="other"),
                             "verified_actor_ref": None, "policy_version": "other"}[invalid]
    elif invalid in decision:
        decision[invalid] = 2 if invalid == "target_revision" else "other"
    conn, repo = Mock(), Mock()
    conn.execute.return_value.fetchone.side_effect = [(package["demand_revision"],), ("approval",)]
    monkeypatch.setattr(service, "approvals", repo)
    repo.get_approval_record.return_value = None if invalid in ("approval", "both") else approval
    repo.get_decision_request.return_value = None if invalid in ("decision", "both") else decision
    repo.approval_is_effective.return_value = True
    consent = service._consent(conn, work, package, "decision", END if invalid == "expired" else NOW)
    if invalid:
        assert consent is None
        repo.approval_is_effective.assert_not_called()
    else:
        assert consent == request_hash(package)
        repo.approval_is_effective.assert_called_once_with(conn, tenant_id=TENANT, approval_id="approval", now=NOW)


def test_replay_legacy_snapshot_without_revision(monkeypatch):
    # 第二版沿用住宿快照。舊格式的報價及查核事件都未存 quote_revision。
    row = dict(snapshot="stay", status="REQUESTED")
    observed = dict(event=dict(event_id="check", item="room"), result=dict(row, status="CONFIRMED"))
    events = [
        dict(event_type=service.PACKAGE, payload=dict(package=dict(revision=1), results={"room": row}, decision="d1")),
        dict(event_type=service.PACKAGE, payload=dict(package=dict(revision=2), results={"room": row}, decision="d2")),
        dict(event_type=service.RESULT, payload=observed),
    ]
    monkeypatch.setattr(service.work_repository, "list_work_events", Mock(return_value=events))
    current, previous, decision, results, history = service.read_itinerary(None, tenant_id=TENANT, work_id=SCOPE.work_id)
    assert (current["revision"], previous["revision"], decision) == (2, 1, "d2")
    assert results == {"room": dict(snapshot="stay", status="CONFIRMED", quote_revision=1)}
    assert history == {"check": observed} and "quote_revision" not in observed["result"]


@pytest.mark.parametrize("item", ["room", "ride", "tour", "pass"])
def test_price_revision_and_current_consent(item):
    params = inputs()
    first = quote(params)
    price = params["catalog"].readings[TENANT, item, "PRICE"]
    price.data.update(amount_minor=price.data["amount_minor"] + 300, revision="2")
    price.ref["source_revision"] = "2"
    second = quote(params, previous=first)
    assert first["totals_minor"] == {"TWD": 18600}
    assert second["totals_minor"] == {"TWD": 18900}
    rows = {k: dict(status="CONFIRMED", revision=1, evidence_id=k, operation=k) for k in first["lines"]}
    for now, consent, required in [(NOW, first, True), (NOW, second, False), (END, second, True)]:
        state = detail(second, rows, now, LEAD, previous=first, consent_hash=request_hash(consent))[0]
        assert state.changed == {item} and state.delta_minor == {"TWD": 300}
        assert (state.required_consent is not None) == required
        assert state.affected == ({"ride", "tour"} if item == "ride" else {item})


def test_quote_covers_required_demand_revision():
    params = inputs()
    first, second = quote(params), quote(dict(params, demand_revision=2))
    assert (first["demand_revision"], second["demand_revision"]) == (1, 2)
    # 其餘內容相同時，版本仍改變報價雜湊與決策內容。
    assert request_hash(first) != request_hash(second)
    assert payload_hash(first) != payload_hash(second)
    assert dict(second, demand_revision=1) == first
    for value in (None, "1", True, 1.0):
        with pytest.raises(ValueError, match="需求版本"):
            quote(dict(params, demand_revision=value))
    del params["demand_revision"]
    with pytest.raises(TypeError, match="demand_revision"):
        quote(params)


def _set_currency(catalog, item, currency, scale_ref):
    catalog.products[TENANT, item] = replace(catalog.products[TENANT, item],
                                             currency=currency, scale_ref=scale_ref)
    price = catalog.readings[TENANT, item, "PRICE"]
    revision = str(int(price.data["revision"]) + 1)
    price.data.update(currency=currency, revision=revision)
    price.ref["source_revision"] = revision


def test_separate_currencies_and_alternatives_fail_closed():
    params = inputs()
    catalog = params["catalog"]
    _set_currency(catalog, "ride", "JPY", "iso-JPY")
    package = quote(params)
    assert package["totals_minor"] == {"TWD": 15000, "JPY": 3600}
    assert package["lines"]["ride"]["detail"]["service_at"] == "2027-03-01T11:00:00+08:00"
    ride = params["requirements"]["ride"]
    choices = [replace(ride, product_id="missing"), params["requirements"]["tour"], ride]
    assert list(alternatives(catalog, TENANT, choices, 1, NOW, END, "transport")) == [package["lines"]["ride"]]
    assert not list(alternatives(catalog, str(uuid4()), choices, 1, NOW, END, "transport"))
    assert not list(alternatives(catalog, TENANT, choices, 1, END, END, "transport"))


def _move_jpy_to_ticket(scale_ref):
    params = inputs()
    catalog = params["catalog"]
    _set_currency(catalog, "ride", "JPY", "iso-JPY")
    first = quote(params)
    _set_currency(catalog, "ride", "TWD", "iso-TWD")
    _set_currency(catalog, "pass", "JPY", scale_ref)
    return first, params


def test_reject_mixed_scales_in_one_quote_or_on_the_same_item():
    params = inputs()
    catalog = params["catalog"]
    _set_currency(catalog, "ride", "TWD", "iso-TWD-v2")
    with pytest.raises(ValueError, match="計量單位|量尺"):
        quote(params)

    params["requirements"] = {"ride": params["requirements"]["ride"]}
    first = quote(params)
    _set_currency(catalog, "ride", "TWD", "iso-TWD-v3")
    with pytest.raises(ValueError, match="量尺"):
        quote(params, previous=first)


def test_reject_mixed_scales_when_currency_moves_between_items():
    first, params = _move_jpy_to_ticket("iso-JPY-v2")
    with pytest.raises(ValueError, match="量尺"):
        quote(params, previous=first)


def test_reject_mixed_scales_when_replaying_historical_quotes():
    first, params = _move_jpy_to_ticket("iso-JPY-v2")
    # 模擬舊版已簽發的兩份報價。每版內部的量尺一致，前版雜湊也正確。
    second = dict(quote(params), revision=2, previous_hash=request_hash(first))
    rows = {k: dict(status="REQUESTED", revision=1, operation=k) for k in second["lines"]}
    with pytest.raises(ValueError, match="量尺"):
        detail(second, rows, NOW, LEAD, previous=first)


def test_same_scale_when_currency_moves_between_items():
    first, params = _move_jpy_to_ticket("iso-JPY")
    second = quote(params, previous=first)
    assert first["totals_minor"] == {"TWD": 15000, "JPY": 3600}
    assert second["totals_minor"] == {"TWD": 17200, "JPY": 1400}
    rows = {k: dict(status="REQUESTED", revision=1, operation=k) for k in second["lines"]}
    state = detail(second, rows, NOW, LEAD, previous=first, consent_hash=request_hash(first))[0]
    assert state.changed == {"pass", "ride"}
    assert state.delta_minor == {"TWD": 2200, "JPY": -2200}
    assert state.required_consent.content_hash == request_hash(second)
    reconsented = detail(second, rows, NOW, LEAD, previous=first, consent_hash=request_hash(second))[0]
    assert reconsented.changed == {"pass", "ride"}
    assert reconsented.delta_minor == {"TWD": 2200, "JPY": -2200}
    assert reconsented.required_consent is None


def test_contact_unknown_lookup_hold_and_disruption():
    package = quote(inputs())
    rows = {k: dict(status="CONFIRMED", revision=1, evidence_id=k, operation=k) for k in package["lines"]}
    rows["ride"] = dict(status="REQUESTED", revision=1, operation="ride")

    def change(kind, **options):
        event = dict(kind=kind, item="ride", revision=rows["ride"]["revision"], operation="ride",
                     quote_hash=request_hash(package), evidence_id="e-" + kind)
        rows["ride"] = apply_result(package, rows, event | options)

    change("CONTACT_SENT")
    change("VERBAL")
    state = detail(package, rows, NOW, LEAD)[0]
    assert state.supply_label == "部分確認"
    assert state.segments["ride"].source.contact_sent and state.segments["ride"].source.owner == "負責人-ride"
    for kind in ("PROMISED", "FULFILLED"):
        with pytest.raises(ValueError):
            change(kind)
    change("UNKNOWN")
    assert detail(package, rows, NOW, LEAD)[0].segments["ride"].next_action == "查核"
    with pytest.raises(ValueError):
        change("CONFIRMED")
    change("HELD", lookup_ref="lookup", hold_until="2026-12-01T08:15:00+08:00")
    assert detail(package, rows, NOW, LEAD)[2][0].kind == "FOLLOWUP"
    assert detail(package, rows, "2026-12-01T00:15:00Z", LEAD)[2][0].kind == "CHECK"
    change("CONFIRMED")
    before = rows.copy()
    change("FLIGHT_CHANGED")
    assert rows["ride"]["change_evidence"] == "e-FLIGHT_CHANGED"
    assert rows["ride"]["status"] == "CONFIRMED"
    with pytest.raises(ValueError):
        change("IMPACT_VERIFIED", change_ref="different")
    change("IMPACT_VERIFIED", change_ref="e-FLIGHT_CHANGED")
    assert "change_evidence" not in rows["ride"]
    change("WEATHER_CANCELLED")
    assert impacts(package, "ride").keys() == {"ride", "tour"}
    assert rows["ride"]["status"] == "CANCELLED"
    assert all(rows[k] == before[k] for k in ("room", "tour", "pass"))
    with pytest.raises(ValueError):
        change("CONFIRMED")


def test_two_segments_cannot_be_reported_as_four_or_require_four():
    params = inputs()
    params["requirements"] = {k: params["requirements"][k] for k in ("ride", "tour")}
    package = quote(params)
    results = {k: dict(status="CONFIRMED", revision=1, evidence_id=k, operation=k) for k in package["lines"]}
    assert detail(package, results, NOW, LEAD)[0].supply_label == "全部確認"


def test_contact_during_hold_keeps_expiry_lookup_and_latest_contact_evidence():
    params = inputs()
    params["requirements"] = {"ride": params["requirements"]["ride"]}
    package = quote(params)
    rows = {"ride": dict(status="REQUESTED", revision=1, operation="ride")}
    base = dict(operation="ride", item="ride", quote_hash=request_hash(package))
    rows["ride"] = apply_result(package, rows, dict(
        base, revision=1, kind="HELD", hold_until="2026-12-01T00:15:00Z", evidence_id="hold"))
    before = detail(package, rows, NOW, LEAD)[2]
    rows["ride"] = apply_result(package, rows, dict(
        base, revision=2, kind="CONTACT_SENT", evidence_id="contact"))
    assert rows["ride"]["contact"] == "contact"
    assert detail(package, rows, NOW, LEAD, existing=before)[2:] == ([], [])
    state, _, tasks, _ = detail(package, rows, "2026-12-01T00:15:00Z", LEAD,
                                consent_hash=request_hash(package))
    assert tasks[0].kind == "CHECK" and state.required_consent


def test_partial_inquiry_keeps_other_offers_without_issuing_incomplete_quote():
    params = inputs()
    catalog = params["catalog"]
    del catalog.readings[TENANT, "tour", "PRICE"]
    stock = catalog.readings[TENANT, "ride", "INVENTORY"]
    stock.data["seats"] = 0
    stock.ref["source_revision"] = request_hash(stock.data)
    board = inquiry_board(catalog, TENANT, params["requirements"], 1, NOW, END)
    assert board["ride"]["status"] == "SOLD_OUT"
    assert board["tour"]["status"] == "UNAVAILABLE"
    assert board["room"]["line"]["offer"]["total_amount_minor_units"] == "10400"
    with pytest.raises(ValueError, match="SOLD_OUT"):
        quote(params)


@pytest.mark.parametrize("status", ["DECLINED", "EXPIRED"])
def test_close_unsuccessful_inquiry_without_travel_change(status):
    package = quote(inputs())
    rows = {"ride": dict(status=status, revision=2, operation="ride", evidence_id="original")}
    event = dict(item="ride", revision=2, operation="ride", quote_hash=request_hash(package),
                 evidence_id="closure", kind="CANCELLED")
    for invalid in ({"kind": "CONFIRMED"}, {"kind": "HELD", "hold_until": END}, {"evidence_id": ""}):
        with pytest.raises(ValueError):
            apply_result(package, rows, event | invalid)
    closed = apply_result(package, rows, event)
    assert closed["status"] == "CANCELLED" and closed["revision"] == 3
    assert closed["evidence_id"] == "closure" and "change_evidence" not in closed
    with pytest.raises(ValueError):
        apply_result(package, {"ride": closed}, event | {"revision": 3})


def test_verified_expiry_does_not_restore_consent():
    package = quote(inputs())
    rows = {k: dict(status="CONFIRMED", revision=1, evidence_id=k, operation=k) for k in package["lines"]}
    rows["ride"] = dict(status="HELD", revision=2, operation="ride", hold_until=NOW, evidence_id="hold")
    consent = request_hash(package)
    assert detail(package, rows, NOW, LEAD, consent_hash=consent)[0].required_consent
    rows["ride"] = apply_result(package, rows, dict(
        item="ride", revision=2, operation="ride", quote_hash=consent, evidence_id="expiry", kind="EXPIRED"))
    assert rows["ride"]["hold_until"] is None
    assert detail(package, rows, NOW, LEAD, consent_hash=consent)[0].required_consent
