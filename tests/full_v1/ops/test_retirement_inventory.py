"""使用合成部署清冊與快照核對唯讀整批判定。"""
from dataclasses import replace

import pytest

from services.ops.retirement import (
    RetirementEvidence, assess_retirement, assess_retirement_inventory,
)


NORTH = ("north", "DIRECT", "window-3")
SOUTH = ("south", "DIRECT", "window-3")
CLEAR = RetirementEvidence(
    tenant_id="north", channel="DIRECT", assessment_id="window-3",
    traffic_source="RUNTIME", runtime_ref="trace-3", remaining_callers=0,
    calls=0, in_flight=0, pending=0, unknown=0, writes_stopped=True,
    migration_verified=True, replay_verified=True, rollback_verified=True,
)
OTHER = replace(CLEAR, tenant_id="south", runtime_ref="trace-4")


def test_missing_expected_group_blocks_even_when_received_snapshot_passes():
    result = assess_retirement_inventory([CLEAR], expected=[NORTH, SOUTH])
    groups = dict(result.groups)
    assert groups[NORTH].ready_for_review
    assert groups[SOUTH].blockers == ("MISSING_SNAPSHOT",)
    assert not result.ready_for_review


@pytest.mark.parametrize("rows", [[], [CLEAR]])
def test_empty_inventory_never_adopts_received_scopes(rows):
    result = assess_retirement_inventory(rows, expected=[])
    assert result.blockers == ("EMPTY_INVENTORY",)
    assert not result.ready_for_review


@pytest.mark.parametrize("index", range(3))
@pytest.mark.parametrize("bad", ["", " ", " padded", None, False, []])
def test_invalid_identifiers_block_even_beside_complete_groups(index, bad):
    key = list(NORTH)
    key[index] = bad
    invalid = replace(CLEAR, **{("tenant_id", "channel", "assessment_id")[index]: bad})
    for expected, rows, reason in [
        ([NORTH, tuple(key)], [CLEAR], "INVALID_SCOPE"),
        ([NORTH], [CLEAR, invalid], "INVALID_SNAPSHOT_SCOPE"),
    ]:
        result = assess_retirement_inventory(rows, expected=expected)
        assert result.blockers == (reason,)
        assert not result.ready_for_review


@pytest.mark.parametrize("key", ["abc", ("north", "DIRECT"), None])
def test_reject_malformed_inventory_key(key):
    result = assess_retirement_inventory([CLEAR], expected=[NORTH, key])
    assert result.blockers == ("INVALID_SCOPE",)
    assert not result.ready_for_review


def test_duplicate_expected_scope_keeps_underlying_blockers():
    for rows, reasons in [([CLEAR], ()), ([], ("MISSING_SNAPSHOT",))]:
        result = assess_retirement_inventory(rows, expected=[NORTH, NORTH])
        assert dict(result.groups)[NORTH].blockers == ("DUPLICATE_EXPECTED_SCOPE", *reasons)
        assert not result.ready_for_review


@pytest.mark.parametrize("rows", [
    [CLEAR, CLEAR], [CLEAR, replace(CLEAR, calls=2)],
    [replace(CLEAR, pending=None), replace(CLEAR, unknown=None)],
])
def test_duplicate_snapshots_never_selected_or_combined(rows):
    result = assess_retirement_inventory(rows, expected=[NORTH])
    assert dict(result.groups)[NORTH].blockers == ("AMBIGUOUS_SNAPSHOT",)
    assert not result.ready_for_review
    assert result == assess_retirement_inventory(reversed(rows), expected=[NORTH])


@pytest.mark.parametrize("change", [
    dict(tenant_id="south"), dict(channel="SIP_TEST"), dict(assessment_id="window-2"),
])
def test_neighbor_cannot_replace_missing_or_pass_as_extra(change):
    neighbor = replace(CLEAR, **change)
    key = neighbor.tenant_id, neighbor.channel, neighbor.assessment_id
    for rows in ([neighbor], [neighbor, CLEAR]):
        result = assess_retirement_inventory(rows, expected=[NORTH])
        groups = dict(result.groups)
        assert groups[key].blockers == ("UNEXPECTED_SNAPSHOT",)
        assert groups[NORTH].blockers == (("MISSING_SNAPSHOT",) if len(rows) == 1 else ())
        assert not result.ready_for_review


@pytest.mark.parametrize("change", [
    dict(traffic_source="STATIC"), dict(runtime_ref=None), dict(remaining_callers=1),
    dict(calls=1), dict(in_flight=1), dict(pending=1), dict(unknown=1),
    dict(writes_stopped=False), dict(migration_verified=None),
    dict(replay_verified=False), dict(rollback_verified=False),
])
def test_group_preserves_single_assessment_and_isolation(change):
    row = replace(CLEAR, **change)
    single = assess_retirement([row], tenant_id="north", channel="DIRECT", assessment_id="window-3")
    result = assess_retirement_inventory([OTHER, row], expected=[SOUTH, NORTH])
    assert dict(result.groups)[NORTH] == single
    assert dict(result.groups)[SOUTH].ready_for_review
    assert not result.ready_for_review


def test_complete_inventory_is_order_independent_with_one_shot_inputs():
    expected = [NORTH, SOUTH]
    rows = [CLEAR, OTHER]
    result = assess_retirement_inventory(rows, expected=expected)
    assert result.ready_for_review
    assert [key for key, _ in result.groups] == expected
    assert result == assess_retirement_inventory(reversed(rows), expected=iter(expected))
    assert result == assess_retirement_inventory(iter(rows), expected=reversed(expected))
    assert rows == [CLEAR, OTHER]
    assert expected == [NORTH, SOUTH]
