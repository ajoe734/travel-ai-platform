"""FV1-INTEGRATE 與語音查核共用的操作原因契約（SD §3）。"""
import pytest

from connectors.fixtures import FIXED_NOW
from connectors.types import Pending, Unknown

INVALID_REASONS = [None, "", "　", " \t\n", True, 42, b"reason", ["reason"]]


@pytest.mark.parametrize("reason", INVALID_REASONS)
def test_pending_requires_nonblank_reason(reason):
    with pytest.raises(ValueError, match="pending_reason"):
        Pending("ref", "token", reason, ("accepted",), FIXED_NOW)


@pytest.mark.parametrize("reason", INVALID_REASONS)
def test_unknown_requires_nonblank_reason(reason):
    with pytest.raises(ValueError, match="reason_code"):
        Unknown("token", reason, "dispatch", FIXED_NOW)


def test_valid_reasons_are_preserved_verbatim():
    reason = " 供應商:Review/01　"
    assert Pending("ref", "token", reason, ("accepted",), FIXED_NOW).pending_reason == reason
    assert Unknown("token", reason, "dispatch", FIXED_NOW).reason_code == reason
