"""合成原序觀測。來源正確仍須獨立核對畫面與有效操作。"""

import pytest

from store_context_assertions import assert_store_context


def observations():
    name = "海岸半日體驗"
    a = dict(shop="海行", service="sa", name=name)
    b = dict(shop="山海", service="sb", name=name)

    def view(shop, service, request, draft, content, grant, applied=None):
        return dict(kind="view", shop=shop, source_shop=shop, service=service,
                    query_shop=shop, request=request, applied=applied,
                    visible_draft=draft, visible_content=content,
                    operation_shop=shop if grant else None, grant=grant)

    return [
        dict(kind="open", **a),
        dict(kind="granted", shop="海行", grant="ga"),
        dict(kind="draft", owner="海行", service="sa", draft="da", content="含接送"),
        dict(kind="query", shop="海行", request="a1"),
        view("海行", "sa", "a1", "da", "含接送", "ga"),
        dict(kind="query", shop="海行", request="a2"),
        view("海行", "sa", "a2", "da", "含接送", "ga"),
        dict(kind="switch", **b),
        dict(kind="granted", shop="山海", grant="gb"),
        dict(kind="draft", owner="山海", service="sb", draft="db", content="無接送"),
        dict(kind="query", shop="山海", request="b1"),
        view("山海", "sb", "b1", "db", "無接送", "gb"),
        dict(kind="late", shop="海行", request="a1"),
        view("山海", "sb", "b1", "db", "無接送", "gb"),
        dict(kind="expired", shop="海行", grant="ga"),
        view("山海", "sb", "b1", "db", "無接送", "gb"),
        dict(kind="return", **a),
        dict(kind="query", shop="海行", request="a3"),
        view("海行", "sa", "a3", None, None, None),
        dict(kind="late", shop="山海", request="b1"),
        view("海行", "sa", "a3", None, None, None),
        dict(kind="result", shop="海行", request="a3"),
        view("海行", "sa", "a3", None, None, None, "a3"),
        dict(kind="denied", shop="海行", grant="ga"),
        dict(kind="granted", shop="海行", grant="ga-new"),
        dict(kind="draft", owner="海行", service="sa", draft="da-new", content="前一日預約接送"),
        view("海行", "sa", "a3", "da-new", "前一日預約接送", "ga-new", "a3"),
        dict(kind="late", shop="海行", request="a2"),
        view("海行", "sa", "a3", "da-new", "前一日預約接送", "ga-new", "a3"),
    ]


def test_switch_clear_and_reauthorize():
    assert_store_context(iter(observations()))


def test_wrong_visible_draft_with_correct_source_and_grant():
    events = observations()
    events[13]["visible_draft"] = "da"
    with pytest.raises(AssertionError, match=r"J-01 store #14 view\.visible_draft"):
        assert_store_context(events)


@pytest.mark.parametrize("number,change", [
    (3, dict(owner="山海")), (6, dict(request="a1")),
    (8, dict(shop="海行")), (8, dict(service="sa")), (8, dict(name="另一服務")),
    (9, dict(grant="ga")), (10, dict(draft="da")), (10, dict(service="sa")),
    (10, dict(content="含接送")), (11, dict(shop="海行")),
    (12, dict(operation_shop="海行")), (12, dict(visible_content="含接送")),
    (14, dict(source_shop="海行")), (14, dict(applied="a1")), (14, dict(grant="ga")),
    (16, dict(grant=None)), (18, dict(request="a2")),
    (19, dict(grant="ga")), (19, dict(visible_draft="da")),
    (21, dict(operation_shop="山海")), (21, dict(visible_content="無接送")),
    (21, dict(applied="b1")), (21, dict(query_shop="山海")),
    (23, dict(grant="ga")), (24, dict(kind="send")),
    (25, dict(grant="ga")), (25, dict(grant="gb")), (25, dict(shop="山海")),
    (26, dict(draft="da")), (27, dict(grant="ga")),
    (28, dict(request="a3")), (29, dict(applied="a2")), (29, dict(request="a2")),
    (29, dict(visible_draft="da")), (29, dict(visible_content="含接送")),
    (29, dict(grant="ga")), (29, dict(operation_shop="山海")),
])
def test_first_invalid_event(number, change):
    events = observations()
    events[number - 1].update(change)
    with pytest.raises(AssertionError, match=f"J-01 store #{number} "):
        assert_store_context(events)


@pytest.mark.parametrize("number", [3, 10, 26])
@pytest.mark.parametrize("field", ["owner", "draft", "content"])
@pytest.mark.parametrize("value", [None, " ", False])
def test_missing_or_invalid_draft_observation(number, field, value):
    events = observations()
    if value is None:
        del events[number - 1][field]
    else:
        events[number - 1][field] = value
    with pytest.raises(AssertionError, match=f"J-01 store #{number} "):
        assert_store_context(events)


@pytest.mark.parametrize("number", [12, 14, 19, 21, 23, 29])
def test_transient_leak_before_correct_view(number):
    events = observations()
    events.insert(number - 1, dict(events[number - 1], visible_content="含接送"))
    with pytest.raises(AssertionError, match=rf"J-01 store #{number} view\.visible_content"):
        assert_store_context(events)


@pytest.mark.parametrize("index", range(29))
def test_missing_or_extra_event(index):
    events = observations()
    with pytest.raises(AssertionError, match=f"J-01 store #{index + 1} "):
        assert_store_context(events[:index] + events[index + 1:])
    with pytest.raises(AssertionError, match=f"J-01 store #{index + 2} "):
        assert_store_context(events[:index + 1] + events[index:])
