"""合成盤點快照，直接驗證唯讀判定。"""
from dataclasses import replace

import pytest

from services.ops.retirement import RetirementEvidence, assess_retirement


SCOPE = dict(tenant_id="north", channel="DIRECT", assessment_id="test-v1-window-3")
CLEAR = RetirementEvidence(
    **SCOPE, remaining_callers=0, traffic_source="RUNTIME", runtime_ref="trace-3",
    calls=0, in_flight=0, pending=0, unknown=0, writes_stopped=True,
    migration_verified=True, replay_verified=True, rollback_verified=True,
)


def test_zero_is_reviewable_only_with_runtime_evidence():
    assert assess_retirement([CLEAR], **SCOPE).ready_for_review
    for row in (replace(CLEAR, traffic_source="STATIC"), replace(CLEAR, traffic_source=None),
                replace(CLEAR, runtime_ref="  "), replace(CLEAR, runtime_ref=None)):
        assert assess_retirement([row], **SCOPE).blockers == ("MISSING_RUNTIME_EVIDENCE",)


@pytest.mark.parametrize("name", ["remaining_callers", "calls", "in_flight", "pending", "unknown"])
@pytest.mark.parametrize("value,prefix", [(None, "MISSING_"), (1, ""), (False, "INVALID_"),
                                           (-1, "INVALID_"), (0.0, "INVALID_"), ("0", "INVALID_")])
def test_each_count_requires_explicit_integer_zero(name, value, prefix):
    result = assess_retirement([replace(CLEAR, **{name: value})], **SCOPE)
    assert result.blockers == (prefix + name.upper(),)
    assert not result.ready_for_review


@pytest.mark.parametrize("name", ["writes_stopped", "migration_verified", "replay_verified", "rollback_verified"])
@pytest.mark.parametrize("value", [None, False, 1, "true"])
def test_each_check_requires_confirmation(name, value):
    result = assess_retirement([replace(CLEAR, **{name: value})], **SCOPE)
    assert not result.ready_for_review


@pytest.mark.parametrize("other", [dict(tenant_id="south"), dict(channel="SIP_TEST"),
                                    dict(assessment_id="test-v1-window-2")])
def test_no_cross_scope_substitution_or_mutation(other):
    neighbor = replace(CLEAR, **other)
    assert assess_retirement([neighbor], **SCOPE).blockers == ("MISSING_SNAPSHOT",)
    blocked = replace(CLEAR, pending=1, unknown=2, migration_verified=None)
    rows = [blocked, neighbor]
    assert assess_retirement(rows, **SCOPE).blockers == ("PENDING", "UNKNOWN", "MISSING_MIGRATION_VERIFIED")
    assert assess_retirement(rows, **(SCOPE | other)).ready_for_review
    assert rows == [blocked, neighbor]


def test_never_picks_a_winner_or_fills_missing_values():
    assert assess_retirement([], **SCOPE).blockers == ("MISSING_SNAPSHOT",)
    for rows in ([CLEAR, replace(CLEAR, calls=1)],
                 [replace(CLEAR, pending=None), replace(CLEAR, unknown=None)]):
        assert assess_retirement(rows, **SCOPE).blockers == ("AMBIGUOUS_SNAPSHOT",)
    for key in SCOPE:
        blank = SCOPE | {key: " "}
        assert assess_retirement([replace(CLEAR, **blank)], **blank).blockers == ("INVALID_SCOPE",)
