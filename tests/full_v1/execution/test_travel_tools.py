"""只替換主線儲存、模型與供應商邊界。"""
from contextlib import nullcontext
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator, ValidationError

from services.conversations.context import ScopedEvent, build_agent_context
from services.execution import travel_tools as tools
from tests.full_v1.acceptance.test_cross_channel_knowledge import accept_all
from tests.full_v1.booking import test_quote_availability as prices
from tests.full_v1.booking.test_agent_context import channel, events, ref
from tests.full_v1.contracts.test_thread_scope import NOW, TENANT
from tests.full_v1 import test_conversation_knowledge as faq


def model_turn(monkeypatch, output, *, revoked=False):
    scope = channel(True)
    rows = events()
    context = build_agent_context(**scope, events=[ScopedEvent(scope["binding"], e) for e in rows])
    monkeypatch.setattr(tools.threads, "scope", lambda c: (TENANT, "MOCK"))
    monkeypatch.setattr(tools.threads, "replay", Mock(return_value=rows[1:] if revoked else rows))
    content = {ref(61)["id"]: "12 月 24 日兩位", ref(63)["id"]: "延續剛才的日期"}
    client = Mock()
    client.responses.create.return_value = SimpleNamespace(
        status="completed", output_text=json.dumps({"output": output}))
    monkeypatch.setattr(tools.agent_context, "_authorize_read", lambda conn, binding: TENANT)
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (context["binding"]["thread_revision"],)
    conn.execute.return_value.fetchall.return_value = [(row,) for row in rows]
    model = tools.ResponsesModel(client, "synthetic", lambda: nullcontext(conn),
                                 lambda c, tenant, key: content[key], lambda c: context)
    return model, context, client.responses.create


def test_responses_receives_only_replayed_text(monkeypatch):
    output = {"tool": "quote.lookup"}
    model, context, create = model_turn(monkeypatch, output)
    assert model(context) == output
    args = create.call_args.kwargs
    assert args["store"] is False and TENANT not in args["input"]
    assert json.loads(args["input"])["messages"] == [
        dict(kind="INBOUND_MESSAGE", text="12 月 24 日兩位"),
        dict(kind="TRANSCRIPT", text="延續剛才的日期")]
    schema = Draft202012Validator(args["text"]["format"]["schema"])
    for item in (output, {"response": "好"}, faq.REQUEST, {"tool": "receipt.lookup"}, {"tool": "booking.propose"}):
        schema.validate({"output": item})
    assert not schema.is_valid({"output": dict(output, confirmed=True)})
    model, context, create = model_turn(monkeypatch, output, revoked=True)
    with pytest.raises(PermissionError):
        model(context)
    create.assert_not_called()


@pytest.mark.parametrize("field", ["tenant_id", "confirmed", "identity_grant", "owner_epoch", "resource"])
def test_sdk_output_is_untrusted(monkeypatch, field):
    model, context, _ = model_turn(monkeypatch, {"tool": "booking.propose", field: True})
    with pytest.raises(ValidationError):
        model(context)


def test_live_quote_reloads_both_sources_and_rechecks_authority():
    catalog = prices.experience()
    key = prices.STOCK.external_ref
    product = catalog.products[prices.TENANT, key]
    supplier = prices.SupplierMock(prices.MockAccount(prices.TENANT, prices.PRICE.account_id, prices.NOW),
                                   {product.price.external_ref: prices.Offer(300, "TWD", "v2", prices.EXPIRES_AT)})
    stock = prices.ExperienceReservationMock({key: 3, "gear": 2}, account=prices.account(prices.TENANT))
    request = tools.QuoteRequest(key, 2, prices.EXPIRES_AT, prices.EXPIRES_AT, catalog, supplier, stock)
    context = dict(binding=dict(tenant_id=prices.TENANT, purpose="BOOK"))
    current = Mock(return_value=(context, prices.NOW))
    read = tools.ReadTools(current, lambda b: request, None, {})
    output = dict(tool="quote.lookup")
    result = read(context, output)["result"]
    assert result["total_amount_minor_units"] == "600"
    assert result["price_source"]["source_revision"] == "v2"
    current.side_effect = [(context, prices.NOW), ({}, prices.NOW)]
    with pytest.raises(PermissionError):
        read(context, output)
    current.side_effect = None
    stock.query_availability = Mock(side_effect=TimeoutError)
    with pytest.raises(prices.Unavailable):
        read(context, output)


def test_knowledge_search_bound_to_current_session():
    source = faq.KnowledgeTest()
    source.setUp()
    source.run_search()
    context = dict(binding=deepcopy(source.access.binding))
    read = tools.ReadTools(lambda: (context, NOW), None, lambda: source.access,
                           dict(scope_factory=SimpleNamespace, retrieve=source.retrieve,
                                judge_evidence=accept_all))
    assert read(context, faq.REQUEST)["result"]["citations"][0]["chunk"] == faq.TEXT
    source.access.binding["session"] = ref(92)
    source.retrieve.reset_mock()
    assert read(context, faq.REQUEST)["result"]["status"] == "UNKNOWN"
    source.retrieve.assert_not_called()


def test_gateway_uses_same_version_parameters_and_write_gate():
    schema = Draft202012Validator(tools.catalog())
    definitions = tools.gateway_tools()
    assert {item.name for item in definitions} == {
        "knowledge.search", "quote.lookup", "booking.propose", "receipt.lookup",
        "aftercare.reschedule.propose", "aftercare.cancel.propose", "aftercare.refund.propose"}
    for item in definitions:
        assert item.schema_version == tools.VERSION
        assert item.side_effect.value == ("MUTATE" if item.name.endswith(".propose") else "READ")
        args = dict.fromkeys(item.required_params, "早餐")
        schema.validate({"output": dict(tool=item.name, **args)})
        assert not schema.is_valid({"output": dict(tool=item.name, confirmed=True, **args)})


@pytest.mark.parametrize("revoke_after", ["selection", "price", "session", "gear", None])
def test_quote_stops_before_next_read_on_revocation(revoke_after):
    key = prices.STOCK.external_ref
    catalog = prices.experience()
    product = catalog.products[prices.TENANT, key]
    supplier = prices.SupplierMock(prices.MockAccount(prices.TENANT, prices.PRICE.account_id, prices.NOW),
                                   {product.price.external_ref: prices.Offer(300, "TWD", "v2", prices.EXPIRES_AT)})
    stock = prices.ExperienceReservationMock({key: 3, "gear": 2}, account=prices.account(prices.TENANT))
    context = dict(binding=dict(tenant_id=prices.TENANT, purpose="BOOK"))
    calls = []

    def current():
        return ({} if revoke_after in calls else context), prices.NOW

    def select(binding):
        calls.append("selection")
        return tools.QuoteRequest(key, 2, prices.EXPIRES_AT, prices.EXPIRES_AT, catalog, supplier, stock)

    quote, query = supplier.quote, stock.query_availability

    def price(*args):
        calls.append("price")
        return quote(*args)

    def inventory(resource):
        calls.append("session" if resource == key else resource)
        return query(resource)

    supplier.quote, stock.query_availability = price, inventory
    read = tools.ReadTools(current, select, None, {})
    expected = ["selection", "price", "session", "gear"]
    if revoke_after is None:
        assert read(context, dict(tool="quote.lookup"))["result"]["total_amount_minor_units"] == "600"
    else:
        with pytest.raises(PermissionError, match="stale read"):
            read(context, dict(tool="quote.lookup"))
        expected = expected[:expected.index(revoke_after) + 1]
    assert calls == expected


@pytest.mark.parametrize("change", ["source_revoked", "owner_changed", "unchanged"])
def test_model_rechecks_visibility_after_reading_text(monkeypatch, change):
    output = {"tool": "quote.lookup"}
    model, context, create = model_turn(monkeypatch, output)
    rows = tools.threads.replay.return_value
    live = deepcopy(context)

    def read_text(conn, tenant, key):
        if change == "source_revoked":
            tools.threads.replay.return_value = rows[1:]
        elif change == "owner_changed":
            live["binding"]["owner_epoch"] += 1
        return model.read_text(conn, tenant, key)

    guarded = tools.ResponsesModel(model.client, model.model, model.transaction, read_text, lambda c: live)
    if change == "unchanged":
        assert guarded(context) == output
        create.assert_called_once()
    else:
        with pytest.raises(PermissionError):
            guarded(context)
        create.assert_not_called()


@pytest.mark.parametrize("change", ["channel", "grant", "mapping", None])
def test_knowledge_rechecks_before_sending_query(change):
    source = faq.KnowledgeTest()
    source.setUp()
    source.run_search()
    source.retrieve.reset_mock()
    context = dict(binding=deepcopy(source.access.binding))
    live = deepcopy(context)

    def prepare(**scope):
        if change == "channel":
            live.clear()
        elif change == "grant":
            source.access.link["revoked_at"] = NOW
        elif change == "mapping":
            source.access.mappings.clear()
        return SimpleNamespace(**scope)

    read = tools.ReadTools(lambda: (live, NOW), None, lambda: source.access,
                           dict(scope_factory=prepare, retrieve=source.retrieve,
                                judge_evidence=accept_all))
    if change == "channel":
        with pytest.raises(PermissionError, match="stale read"):
            read(context, faq.REQUEST)
    elif change:
        assert read(context, faq.REQUEST)["result"] == dict(faq.BASE, status="UNKNOWN", citations=[])
    else:
        assert read(context, faq.REQUEST)["result"]["status"] == "FOUND"
        source.retrieve.assert_called_once()
        return
    source.retrieve.assert_not_called()


@pytest.mark.parametrize("change", [dict(work=ref(83)), dict(consent=ref(84)), dict(approval=ref(85))])
def test_replay_rechecks_envelope_before_resolving_text(monkeypatch, change):
    """replay 的精簡投影不包含 Work、批准或同意，不能只憑事件 ID 讀取文字。"""
    scope = channel(True)
    b = scope["binding"]
    line = events()[0]
    context = build_agent_context(**scope, events=[ScopedEvent(b, line)])
    monkeypatch.setattr(tools.agent_context, "_authorize_read", lambda conn, binding: TENANT)
    projected = {k: line[k] for k in ("event_id", "sequence", "event_type", "content_ref")}
    monkeypatch.setattr(tools.threads, "scope", lambda c: (TENANT, "MOCK"))
    monkeypatch.setattr(tools.threads, "replay", Mock(return_value=[projected]))
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (b["thread_revision"],)
    conn.execute.return_value.fetchall.return_value = [(dict(line, **change),)]
    read = Mock(return_value="不應讀取")
    with pytest.raises(PermissionError, match="event no longer visible"):
        tools.replay_messages(conn, context, read)
    read.assert_not_called()


@pytest.mark.parametrize("advance", [False, True])
def test_model_checks_thread_revision_even_when_visible_refs_are_unchanged(monkeypatch, advance):
    """另一渠道在兩次交易間新增內部事件，原始可見訊息與 grant 均不變。"""
    output = {"tool": "quote.lookup"}
    model, context, create = model_turn(monkeypatch, output)
    revision = context["binding"]["thread_revision"]
    conn = model.transaction().enter_result
    conn.execute.return_value.fetchone.side_effect = [(revision,), (revision + int(advance),)]
    if advance:
        with pytest.raises(ValueError, match="stale thread"):
            model(context)
        create.assert_not_called()
    else:
        assert model(context) == output
        create.assert_called_once()


@pytest.mark.parametrize("changed", ["case_revision", "demand_revision", "work_revision",
                                     "owner_revision", "owner_epoch", "missing_work", None])
def test_readers_reject_changed_case_or_owner_without_new_messages(monkeypatch, changed):
    from services.conversations import identity_link, ownership

    scope = channel(True)
    b = scope["binding"]
    live = deepcopy(b)
    if changed and changed != "missing_work":
        live[changed] += 1
    monkeypatch.setattr(tools.threads, "scope", lambda c: (TENANT, "MOCK"))
    monkeypatch.setattr(tools.threads, "replay", Mock(return_value=[]))
    monkeypatch.setattr(identity_link, "authorize_current_link", Mock())
    monkeypatch.setattr(ownership, "locked_lease", Mock(return_value=dict(
        scope["lease"], owner_epoch=live["owner_epoch"])))
    monkeypatch.setattr(ownership, "database_now", lambda c: NOW)

    def execute(sql, params):
        cursor = Mock()
        if "FROM case_record" in sql:
            cursor.fetchone.return_value = None if changed == "missing_work" else (
                live["case_revision"], live["demand_revision"], live["owner_revision"], live["work_revision"])
        else:
            cursor.fetchone.return_value = (b["thread_revision"],)
        cursor.fetchall.return_value = []
        return cursor

    conn = Mock(execute=execute)
    for read in (tools.agent_context.read_agent_events, tools.agent_context.read_booking_receipts):
        if changed:
            with pytest.raises(ValueError, match="stale"):
                read(conn, b)
        else:
            assert read(conn, b) == []
    if changed:
        tools.threads.replay.assert_not_called()


@pytest.mark.parametrize("deadline,allowed", [
    ("decision", 0), ("inventory", 1), ("price", 1), ("price", 2),
])
def test_quote_deadline_stops_remaining_provider_reads(deadline, allowed):
    key = prices.STOCK.external_ref
    catalog = prices.experience()
    product = catalog.products[prices.TENANT, key]
    cutoff = "2026-12-01T00:01:00Z"

    def expiry(kind):
        return cutoff if deadline == kind else prices.EXPIRES_AT

    supplier = prices.SupplierMock(prices.MockAccount(prices.TENANT, prices.PRICE.account_id, prices.NOW),
                                   {product.price.external_ref: prices.Offer(300, "TWD", "v2", expiry("price"))})
    stock = prices.ExperienceReservationMock({key: 3, "gear": 2}, account=prices.account(prices.TENANT))
    supplier.quote = Mock(wraps=supplier.quote)
    stock.query_availability = Mock(wraps=stock.query_availability)
    context = dict(binding=dict(tenant_id=prices.TENANT, purpose="BOOK"))
    request = tools.QuoteRequest(key, 2, expiry("inventory"), expiry("decision"), catalog, supplier, stock)
    current = Mock(side_effect=[(context, prices.NOW)] * (1 + allowed) + [(context, cutoff)] * 4)
    read = tools.ReadTools(current, lambda b: request, None, {})
    with pytest.raises(prices.Unavailable):
        read(context, dict(tool="quote.lookup"))
    assert supplier.quote.call_count == min(1, allowed)
    assert stock.query_availability.call_count == max(0, allowed - 1)


@pytest.mark.parametrize("action", ["reschedule", "cancel", "refund"])
def test_sdk_supports_only_routed_proposals(monkeypatch, action):
    output = {"tool": f"aftercare.{action}.propose"}
    model, context, _ = model_turn(monkeypatch, output)
    assert model(context) == output
    assert Draft202012Validator(tools.catalog()).is_valid({"output": output})


@pytest.mark.parametrize("action", ["credit_grant", "resend", "reminder"])
def test_schema_extension_cannot_enable_unrouted_proposals(monkeypatch, action):
    output = {"tool": f"aftercare.{action}.propose"}
    model, context, _ = model_turn(monkeypatch, output)
    with pytest.raises((ValidationError, PermissionError)):
        model(context)
    assert not Draft202012Validator(tools.catalog()).is_valid({"output": output})
