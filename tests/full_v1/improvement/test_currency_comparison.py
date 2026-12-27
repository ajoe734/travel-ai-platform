"""Unit tests for verified FX currency comparison (V1-AT-038)."""
import copy
from datetime import date
from itertools import permutations

import pytest

from services.insights.currency import FxRate, summarize_currency_comparison
from services.insights.improvement_metrics import NonOrderCost, Order, Source, calculate_observations


def _multi_currency_obs():
    twd = Order("o1", "2026-01-01T10:00:00Z", "TWD", 1000, 100, {"commission": 100},
                verified_order_id="v1", currency_scale_ref="twd-v1")
    usd = Order("o2", "2026-01-01T11:00:00Z", "USD", 500, 0, {"commission": None},
                verified_order_id="v2", currency_scale_ref="usd-v1")
    twd_utc = Order("o3", "2026-01-01T12:00:00Z", "TWD", 300, 0, {"commission": 30},
                    verified_order_id="v3", currency_scale_ref="twd-v1")
    src_tpe = Source("t", "s", "ota", "v1", "2026-01-02T00:00:00Z", "Asia/Taipei", "order", (twd, usd))
    src_utc = Source("t", "s", "pms", "v1", "2026-01-02T00:00:00Z", "UTC", "order", (twd_utc,))
    return calculate_observations(
        [src_tpe, src_utc], tenant_id="t", store_id="s", case_id="c",
        start=date(2026, 1, 1), end=date(2026, 1, 2),
    )


def _usd_to_twd(**overrides):
    data = dict(
        from_currency="USD",
        from_scale_ref="usd-v1",
        to_currency="TWD",
        to_scale_ref="twd-v1",
        rate="32.5",
        source_ref="fx:central-bank:2026-01-01",
        effective_at="2026-01-01T00:00:00Z",
        expires_at="2026-01-03T00:00:00Z",
    )
    data.update(overrides)
    return FxRate(**data)


def _without_usd_unit(field="currency_scale_ref", value=None):
    obs = copy.deepcopy(_multi_currency_obs())
    for item in obs:
        if item["numerator"].get("currency") == "USD":
            item["numerator"][field] = value
    return obs


def _bucket(report, metric_key, timezone="Asia/Taipei"):
    return next(b for b in report["buckets"] if (b["metric_key"], b["timezone"]) == (metric_key, timezone))


def _to_twd(obs, rates, as_of="2026-01-02T00:00:00Z"):
    return summarize_currency_comparison(
        obs, target_currency="TWD", target_scale_ref="twd-v1", fx_rates=rates, as_of=as_of)


_BOTH_METRICS = ("refund_adjusted_revenue", "known_cost_contribution")


def test_separate_without_fx_and_preserves_native_groups():
    obs = _multi_currency_obs()
    report = summarize_currency_comparison(obs)
    assert report["timezone_separation"] is True
    rev_tpe = next(b for b in report["buckets"] if b["metric_key"] == "refund_adjusted_revenue" and b["timezone"] == "Asia/Taipei")
    assert rev_tpe["presentation_mode"] == "SEPARATE_BY_CURRENCY"
    assert rev_tpe["converted_total"] is None
    assert [(g["currency"], g["value"]) for g in rev_tpe["native_groups"]] == [("TWD", 900), ("USD", 500)]
    rev_utc = next(b for b in report["buckets"] if b["metric_key"] == "refund_adjusted_revenue" and b["timezone"] == "UTC")
    assert [(g["currency"], g["value"]) for g in rev_utc["native_groups"]] == [("TWD", 300)]


def test_verified_fx_converts_revenue_and_keeps_missing_profit_unknown():
    obs = _multi_currency_obs()
    report = summarize_currency_comparison(
        obs,
        target_currency="TWD",
        target_scale_ref="twd-v1",
        fx_rates=[_usd_to_twd()],
        as_of="2026-01-02T00:00:00Z",
    )
    rev_tpe = next(b for b in report["buckets"] if b["metric_key"] == "refund_adjusted_revenue" and b["timezone"] == "Asia/Taipei")
    assert rev_tpe["presentation_mode"] == "CONVERTED"
    # 900 + 500 * 32.5 = 17150
    assert rev_tpe["converted_total"]["value"] == 17150
    assert rev_tpe["converted_total"]["unrounded_minor_units"] == "17150.0"
    assert rev_tpe["converted_total"]["denominator_orders"] == 2
    assert rev_tpe["converted_total"]["rounding_mode"] == "ROUND_HALF_UP"
    assert len(rev_tpe["converted_total"]["fx_basis"]) == 2
    assert {e["source_ref"] for e in rev_tpe["converted_total"]["fx_basis"]} == {
        "identity", "fx:central-bank:2026-01-01"
    }

    # Profit: USD order has NO known costs (value=None), so converted profit MUST stay None!
    prof_tpe = next(b for b in report["buckets"] if b["metric_key"] == "known_cost_contribution" and b["timezone"] == "Asia/Taipei")
    assert prof_tpe["presentation_mode"] == "CONVERTED"
    assert prof_tpe["converted_total"]["value"] is None
    assert prof_tpe["converted_total"]["missing_costs"] == {"commission": 1}
    assert prof_tpe["converted_total"]["metric_label"] == "known_cost_contribution"
    assert "net_profit" not in str(prof_tpe)

    # Different timezone stays separate even when target currency matches.
    rev_utc = next(b for b in report["buckets"] if b["metric_key"] == "refund_adjusted_revenue" and b["timezone"] == "UTC")
    assert rev_utc["converted_total"]["value"] == 300


def test_expired_future_missing_scale_and_ambiguous_fx_keep_separate():
    obs = _multi_currency_obs()
    cases = [
        ("expired", [_usd_to_twd(expires_at="2026-01-01T12:00:00Z")], "missing_fx_pairs"),
        ("future", [_usd_to_twd(effective_at="2026-01-02T00:00:01Z", expires_at="2026-01-04T00:00:00Z")], "missing_fx_pairs"),
        ("wrong_scale", [_usd_to_twd(from_scale_ref="usd-v2")], "missing_fx_pairs"),
        ("ambiguous", [_usd_to_twd(source_ref="src-a"), _usd_to_twd(source_ref="src-b", rate="33.0")], "ambiguous_fx_pairs"),
    ]
    for label, rates, expected_key in cases:
        report = summarize_currency_comparison(
            obs,
            target_currency="TWD",
            target_scale_ref="twd-v1",
            fx_rates=rates,
            as_of="2026-01-02T00:00:00Z",
        )
        rev_tpe = next(b for b in report["buckets"] if b["metric_key"] == "refund_adjusted_revenue" and b["timezone"] == "Asia/Taipei")
        assert rev_tpe["presentation_mode"] == "SEPARATE_BY_CURRENCY", label
        assert rev_tpe["converted_total"] is None, label
        assert rev_tpe[expected_key] == [{"currency": "USD", "currency_scale_ref": "usd-v1"}], label


def test_invalid_fx_rate_inputs_rejected():
    obs = _multi_currency_obs()
    invalid_rates = [
        _usd_to_twd(rate=32.5),  # type: ignore[arg-type]
        _usd_to_twd(rate="0"),
        _usd_to_twd(rate="-1.5"),
        _usd_to_twd(rate="NaN"),
        _usd_to_twd(source_ref=" "),
        _usd_to_twd(expires_at="2026-01-01T00:00:00Z"),
        _usd_to_twd(from_currency="twd"),
    ]
    for bad in invalid_rates:
        with pytest.raises(ValueError):
            summarize_currency_comparison(
                obs, target_currency="TWD", target_scale_ref="twd-v1",
                fx_rates=[bad], as_of="2026-01-02T00:00:00Z",
            )
    with pytest.raises(ValueError):
        summarize_currency_comparison(obs, target_currency="TWD")


@pytest.mark.parametrize("metric_key", _BOTH_METRICS)
@pytest.mark.parametrize("rates", [
    [_usd_to_twd()],
    [_usd_to_twd(expires_at=None)],
    [_usd_to_twd(), _usd_to_twd(source_ref="src-b", rate="33.0")],
])
def test_omitted_as_of_never_applies_a_cross_currency_rate(rates, metric_key):
    report = _to_twd(_multi_currency_obs(), rates, as_of=None)
    bucket = _bucket(report, metric_key)
    assert bucket["presentation_mode"] == "SEPARATE_BY_CURRENCY"
    assert bucket["converted_total"] is None
    assert bucket["missing_as_of_fx_pairs"] == [{"currency": "USD", "currency_scale_ref": "usd-v1"}]
    assert bucket["missing_fx_pairs"] == bucket["ambiguous_fx_pairs"] == []
    assert [(g["currency"], g["denominator_orders"]) for g in bucket["native_groups"]] == [("TWD", 1), ("USD", 1)]
    # Amounts already in the target unit need no rate, hence no as_of.
    assert _bucket(report, "refund_adjusted_revenue", "UTC")["converted_total"]["value"] == 300


def test_omitted_as_of_without_any_rate_reports_the_missing_rate():
    bucket = _bucket(_to_twd(_multi_currency_obs(), [], as_of=None), "refund_adjusted_revenue")
    assert bucket["converted_total"] is None
    assert bucket["missing_fx_pairs"] == [{"currency": "USD", "currency_scale_ref": "usd-v1"}]
    assert bucket["missing_as_of_fx_pairs"] == []


@pytest.mark.parametrize("as_of,active", [
    ("2025-12-31T23:59:59.999999Z", False),
    ("2026-01-01T00:00:00Z", True),
    ("2026-01-01T08:00:00+08:00", True),
    ("2026-01-01T07:59:59+08:00", False),
    ("2026-01-02T00:00:00Z", True),
    ("2026-01-02T23:59:59.999999Z", True),
    ("2026-01-03T00:00:00Z", False),
    ("2026-01-02T19:00:00-05:00", False),
    ("2026-01-02T18:59:59-05:00", True),
    ("2026-01-03T00:00:01Z", False),
])
def test_rate_validity_is_start_inclusive_end_exclusive_by_instant(as_of, active):
    bucket = _bucket(_to_twd(_multi_currency_obs(), [_usd_to_twd()], as_of=as_of), "refund_adjusted_revenue")
    if active:
        assert bucket["converted_total"]["value"] == 17150
        assert bucket["converted_total"]["denominator_orders"] == 2
        assert bucket["missing_fx_pairs"] == []
    else:
        assert bucket["converted_total"] is None
        assert bucket["missing_fx_pairs"] == [{"currency": "USD", "currency_scale_ref": "usd-v1"}]


@pytest.mark.parametrize("metric_key,native,covered", [
    ("refund_adjusted_revenue", {"TWD": 900, "USD": 500}, 1),
    ("known_cost_contribution", {"TWD": 800, "USD": None}, 0),
])
@pytest.mark.parametrize("value", [None, "", " "])
def test_missing_scale_blocks_the_total_and_keeps_every_group(value, metric_key, native, covered):
    report = _to_twd(_without_usd_unit(value=value), [_usd_to_twd()])
    bucket = _bucket(report, metric_key)
    assert bucket["presentation_mode"] == "SEPARATE_BY_CURRENCY"
    assert bucket["converted_total"] is None
    assert {g["currency"]: g["value"] for g in bucket["native_groups"]} == native
    assert sum(g["denominator_orders"] for g in bucket["native_groups"]) == 2
    assert bucket["missing_unit_groups"] == [{
        "currency": "USD", "currency_scale_ref": value,
        "denominator_orders": 1, "covered": covered, "population": 1,
    }]
    # The gap belongs to its own timezone only.
    utc = _bucket(report, "refund_adjusted_revenue", "UTC")
    assert utc["converted_total"]["value"] == 300
    assert utc["missing_unit_groups"] == []


def test_missing_currency_or_every_unit_blocks_the_total_without_a_target_too():
    no_currency = _without_usd_unit(field="currency")
    assert _bucket(_to_twd(no_currency, [_usd_to_twd()]), "refund_adjusted_revenue")["converted_total"] is None
    untargeted = _bucket(summarize_currency_comparison(no_currency), "refund_adjusted_revenue")
    assert [(g["currency"], g["currency_scale_ref"]) for g in untargeted["missing_unit_groups"]] == [(None, "usd-v1")]

    every = _without_usd_unit()
    for item in every:
        item["numerator"]["currency_scale_ref"] = None
    bucket = _bucket(_to_twd(every, [_usd_to_twd()]), "refund_adjusted_revenue")
    assert bucket["converted_total"] is None
    assert [g["currency"] for g in bucket["missing_unit_groups"]] == ["TWD", "USD"]


def test_missing_scale_and_unusable_rate_are_both_reported():
    obs = _without_usd_unit() + [
        item for item in _multi_currency_obs() if item["numerator"].get("currency") == "USD"]
    bucket = _bucket(_to_twd(obs, []), "refund_adjusted_revenue")
    assert bucket["converted_total"] is None
    assert bucket["missing_fx_pairs"] == [{"currency": "USD", "currency_scale_ref": "usd-v1"}]
    assert len(bucket["missing_unit_groups"]) == 1


def test_comparison_does_not_depend_on_input_order():
    duplicate_rates = [_usd_to_twd(source_ref="src-a"), _usd_to_twd(source_ref="src-b", rate="33.0")]
    unscaled_twice = [
        item for item in _without_usd_unit()
        if item["metric_key"] == "refund_adjusted_revenue" and item["coverage"]["timezone"] == "Asia/Taipei"
    ]
    second = copy.deepcopy(next(i for i in unscaled_twice if i["numerator"]["currency"] == "USD"))
    second["numerator"].update(value=700, revenue=700)
    unscaled_twice.append(second)
    revenue = [i for i in _multi_currency_obs() if i["metric_key"] == "refund_adjusted_revenue"]
    for obs, rates in ((revenue, [_usd_to_twd()]), (revenue, duplicate_rates), (unscaled_twice, [_usd_to_twd()])):
        expected = _to_twd(obs, rates)
        for order in permutations(obs):
            assert _to_twd(order, reversed(rates)) == expected


def test_repeated_identical_rate_stays_ambiguous():
    bucket = _bucket(_to_twd(_multi_currency_obs(), [_usd_to_twd(), _usd_to_twd()]), "refund_adjusted_revenue")
    assert bucket["converted_total"] is None
    assert bucket["ambiguous_fx_pairs"] == [{"currency": "USD", "currency_scale_ref": "usd-v1"}]


def test_unpriced_cost_without_currency_keeps_a_partial_contribution_total():
    """INCOMPLETE costs formally carry no unit: a cost gap, not an omitted amount."""
    rows = (
        Order("o1", "2026-01-01T10:00:00Z", "TWD", 1000, 100, {"commission": 100},
              verified_order_id="v1", currency_scale_ref="twd-v1"),
        Order("o2", "2026-01-01T11:00:00Z", "USD", 500, 0, {"commission": 50},
              verified_order_id="v2", currency_scale_ref="usd-v1"),
    )
    unpriced = NonOrderCost("q1", "c", "2026-01-01T11:00:00Z", "QUERY", "INCOMPLETE",
                            "NO_ORDER", False, None, None, None)

    def report(*extra):
        return _to_twd(calculate_observations(
            [Source("t", "s", "ota", "v1", "2026-01-02T00:00:00Z", "UTC", "order", (*rows, *extra))],
            tenant_id="t", store_id="s", case_id="c", start=date(2026, 1, 1), end=date(2026, 1, 2),
        ), [_usd_to_twd()])

    complete = _bucket(report(), "known_cost_contribution", "UTC")["converted_total"]
    assert (complete["value"], complete["partial"], complete["missing_costs"]) == (15425, False, {})

    with_gap = report(unpriced)
    profit = _bucket(with_gap, "known_cost_contribution", "UTC")
    assert profit["converted_total"]["value"] == 15425  # 800 + 450 * 32.5
    assert profit["converted_total"]["partial"] is True
    assert profit["converted_total"]["denominator_orders"] == 2
    assert profit["converted_total"]["missing_costs"] == {"non_order_currency_unknown": 2, "query": 1}
    assert profit["missing_unit_groups"] == []
    revenue = _bucket(with_gap, "refund_adjusted_revenue", "UTC")
    assert (revenue["converted_total"]["value"], revenue["converted_total"]["partial"]) == (17150, False)


def test_empty_period_reports_no_unit_gap_and_no_total():
    empty = calculate_observations(
        [Source("t", "s", "ota", "v1", "2026-01-02T00:00:00Z", "UTC", "order")],
        tenant_id="t", store_id="s", case_id="c", start=date(2026, 1, 1), end=date(2026, 1, 2))
    for metric_key in _BOTH_METRICS:
        bucket = _bucket(_to_twd(empty, [_usd_to_twd()]), metric_key, "UTC")
        assert bucket["converted_total"] is None
        assert bucket["missing_unit_groups"] == bucket["missing_fx_pairs"] == []
        assert bucket["native_groups"][0]["empty"] is True
