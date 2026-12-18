from copy import deepcopy
from dataclasses import replace
from datetime import date
from unittest.mock import patch

import pytest

from services.insights.improvement_metrics import Order, Source, calculate_observations, calculate_periods
from services.insights.observation_window import observations, window
from services.insights.service import InsightService

DAYS = tuple(date(2026, 1, day) for day in (1, 2, 3))
SCOPE = dict(tenant_id="t", store_id="t", case_id="c", minimum_sample=1)
END = "2026-01-03T00:00:00Z"


def sources():
    order = Order("a", "2026-01-01T12:00:00Z", "USD", 100, 10, {"fee": 20},
                  "verified", currency_scale_ref="usd-2")
    yen = Order("b", order.at, "JPY", 500, 0, {"fee": 30, "tax": None},
                currency_scale_ref="jpy-0")
    later = replace(order, id="c", verified_order_id=None, at="2026-01-02T12:00:00Z", revenue=200)
    pos = Source("t", "t", "pos", "v1", END, "UTC", "order", (order, yen, later))
    mirror = replace(pos, ref="sync", version="v2", rows=(replace(order, id="copy"),),
                     updated_at="2026-01-01T23:00:00Z", promotion=True)
    return [mirror, pos]


@pytest.mark.parametrize("edit", ["version", "delete", "append"])
def test_single_period_evidence(edit):
    inputs = sources()
    original = deepcopy(inputs)
    items = calculate_observations(inputs, start=DAYS[0], end=DAYS[1], **SCOPE)
    revenue, profit = items[:2]
    assert [item["coverage"]["axis"] for item in items[:2]] == ["Revenue", "Profit"]
    refs = revenue["evidence_refs"]
    assert refs == profit["evidence_refs"]
    saved = deepcopy(items)
    if edit == "version":
        refs[0]["version"] = "changed"
    elif edit == "delete":
        refs.pop()
    else:
        refs.append({**refs[0], "ref": "extra"})
    assert items[1:] == saved[1:]
    assert inputs == original
    assert calculate_observations(inputs, start=DAYS[0], end=DAYS[1], **SCOPE) == saved


def mutable_ids(value):
    if isinstance(value, (dict, list)):
        yield id(value)
        for child in value.values() if isinstance(value, dict) else value:
            yield from mutable_ids(child)


def test_periods_and_currency_groups():
    inputs = sources()
    periods = calculate_periods(inputs, boundaries=DAYS, **SCOPE)
    assert periods == [calculate_observations(inputs, start=a, end=b, **SCOPE)
                       for a, b in zip(DAYS, DAYS[1:])]
    first, second = periods
    assert [[(i["numerator"]["currency"], i["numerator"]["value"], i["coverage"]["covered"])
             for i in period] for period in periods] == [
        [("JPY", 500, 1), ("JPY", 470, 0), ("USD", 90, 1), ("USD", 70, 1)],
        [("USD", 190, 1), ("USD", 170, 1)],
    ]
    assert first[1]["coverage"]["missing_costs"] == {"tax": 1}
    assert first[2]["coverage"]["unlinked_orders"] == 0
    assert second[0]["coverage"]["unlinked_orders"] == 1
    for item in first + second:
        assert item["denominator"] == {"value": 1, "unit": "orders"}
        assert item["coverage"]["population"] == 1
        assert item["coverage"]["stale_sources"] == ["sync"]
    identities = list(mutable_ids(periods))
    assert len(identities) == len(set(identities))


def test_window_record_payload():
    inputs = sources()
    plan = dict(window(DAYS[1], DAYS[2], "UTC", 1, [(s.kind, s.ref) for s in inputs]),
                tenant_id="t", case_id="c", proposal_id="p", revision=1, work_id="w")
    items = observations(plan, inputs, END)
    assert [i["coverage"]["period"] for i in items] == ["baseline"] * 4 + ["observation"] * 2
    expected = [{"ref": s.ref, "version": s.version, "updated_at": s.updated_at,
                 "status": "ok", "promotion": s.promotion} for s in reversed(inputs)]
    with patch("services.insights.service.repo.create_insight", autospec=True) as write:
        for item in items:
            InsightService().record_observation(None, **item)
            assert write.call_args.kwargs["evidence_refs"] == expected
