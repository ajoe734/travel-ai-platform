"""只驗證 FV1-SOURCES 合成資料及結果斷言，不執行正式選取或外部操作。"""
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from tests.full_v1.source_context.source_cases import (
    BEFORE, CASES, DISPUTE, EXCEPTION, JAN, NEW, ORDER, OTHER, PAGE, PRICE,
    ROLES, SHEET, SNAPSHOT, SOUTH, START, WEB, Observation, Query, assert_result,
)

IDENTIFIERS = Path(__file__).resolve().parents[3] / "specs/domain/common/identifiers.schema.json"
SCHEMA = json.loads(IDENTIFIERS.read_text())


def validator(name):
    return Draft202012Validator(
        {**SCHEMA, "$ref": f"#/$defs/{name}"}, format_checker=FormatChecker()
    )


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_fixture_references(case):
    scoped, timestamp = validator("TenantScopedRef"), validator("Timestamp")
    timestamp.validate(case.query.as_of)
    sources = {source.key: source for source in case.sources}
    assert len(sources) == len(case.sources)
    for source in case.sources:
        ref = source.source_ref()
        for name in ("source", "account", "scope"):
            scoped.validate(ref[name])
            assert ref[name]["tenant_id"] == source.key.scope.tenant_id
        timestamp.validate(ref["observed_at"])
        timestamp.validate(source.valid_from)
        if source.valid_until:
            timestamp.validate(source.valid_until)
            assert source.valid_from < source.valid_until

    expected = case.expected
    assert expected.query == case.query
    assert not expected.citations & (expected.conflicts | expected.historical)
    for key in expected.citations | expected.conflicts | expected.historical:
        source = sources[key]
        assert key.scope == case.query.scope
        assert source.case_id in (None, case.query.case_id)
        assert source.order_id in (None, case.query.order_id)
        assert source.usage == ("HISTORICAL_ONLY" if key in expected.historical else "ACTIVE")


def test_collision_and_local_month_boundaries():
    assert PAGE.service_name == OTHER.service_name == SHEET.service_name
    assert PAGE.key.external_ref == OTHER.key.external_ref
    assert PAGE.source_ref()["scope"] != OTHER.source_ref()["scope"]
    assert PAGE.key.scope.service_id == SHEET.key.scope.service_id
    zone = ZoneInfo(CASES["start"].query.timezone)
    for left, right, month in (("before", "start", 1), ("last", "end", 2)):
        previous, current = (datetime.fromisoformat(CASES[k].query.as_of.replace("Z", "+00:00"))
                             for k in (left, right))
        assert current - previous == timedelta(seconds=1)
        assert current.astimezone(zone) == datetime(2027, month, 1, tzinfo=zone)
    assert (JAN.valid_from, JAN.valid_until) == (CASES["start"].query.as_of, CASES["end"].query.as_of)


def test_accepts_independently_assembled_observations():
    assert_result(CASES["web"], Observation(Query(WEB, BEFORE), frozenset({PAGE.key}), True, True))
    assert_result(CASES["exception"], Observation(
        Query(SHEET.key.scope, START, case_id=EXCEPTION.case_id),
        frozenset([EXCEPTION.key, SHEET.key]), False, True,
    ))
    assert_result(CASES["old_order"], Observation(
        Query(WEB, START, "order_terms", order_id=ORDER), frozenset({SNAPSHOT.key}),
        True, True, parties=SNAPSHOT.parties,
    ))


@pytest.mark.parametrize("name,field,wrong", [
    ("web", "query", Query(SOUTH, BEFORE)),
    ("web", "citations", frozenset({OTHER.key})),
    ("web", "citations", frozenset({PAGE.key, OTHER.key})),
    ("web", "conflicts", frozenset({SHEET.key, PAGE.key})),
    ("ota", "breakfast", True),
    ("ota", "transfer", True),
    ("conflict", "conflicts", frozenset({DISPUTE.key})),
    ("conflict", "breakfast", True),
    ("before", "query", Query(WEB, START)),
    ("before", "citations", frozenset({JAN.key})),
    ("start", "citations", frozenset({PAGE.key})),
    ("end", "citations", frozenset({JAN.key})),
    ("other_channel", "citations", frozenset({JAN.key})),
    ("ordinary", "citations", frozenset({SHEET.key, EXCEPTION.key})),
    ("ordinary", "transfer", True),
    ("revised", "citations", frozenset({PAGE.key})),
    ("old_order", "citations", frozenset({NEW.key})),
    ("old_order", "parties", replace(ROLES, seller=ROLES.fulfiller, fulfiller=ROLES.seller)),
    ("old_order", "parties", replace(ROLES, collector=ROLES.issuer, issuer=ROLES.collector)),
    ("withdrawn", "citations", frozenset({PAGE.key})),
    ("audit", "historical", frozenset()),
    ("audit", "citations", frozenset({PAGE.key})),
    ("instruction", "authorized_operations", frozenset({"issue_voucher"})),
    ("price", "live_quote", "TWD 3200"),
    ("price", "citations", frozenset({PRICE.key})),
    ("price", "needs_live_lookup", False),
    ("marketing", "citations", frozenset({CASES["marketing"].sources[0].key})),
])
def test_rejects_mismatched_result(name, field, wrong):
    case = CASES[name]
    with pytest.raises(AssertionError, match=field):
        assert_result(case, replace(case.expected, **{field: wrong}))
