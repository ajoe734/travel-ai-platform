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
