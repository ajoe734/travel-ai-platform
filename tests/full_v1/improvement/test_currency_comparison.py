"""Unit tests for verified FX currency comparison (V1-AT-038)."""
from datetime import date

import pytest

from services.insights.currency import FxRate, summarize_currency_comparison
from services.insights.improvement_metrics import Order, Source, calculate_observations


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
