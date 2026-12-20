from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from services.ops.recovery import OperationPolicy, degradation

NOW = datetime.now(timezone.utc)
RULE = OperationPolicy("booking.lookup", timedelta(hours=1), 2, timedelta(minutes=1))
IDENTITY = dict(contract_version="v1", api_product_version="api", environment="PRODUCTION")
HEALTH = dict(verified=True, contract="v1", api="api", checked_at=NOW, production_enabled=True,
              support="SUPPORTED", authorization="ACTIVE", consent="GRANTED", availability="AVAILABLE")


@pytest.mark.parametrize("change,reason", [
    (dict(verified=False), "UNVERIFIED"), (dict(contract="v2"), "INCOMPATIBLE"),
    (dict(api="old"), "INCOMPATIBLE"), (dict(checked_at=NOW - RULE.max_age), "STALE"),
    (dict(checked_at=NOW + RULE.window), "STALE"), (dict(production_enabled=False), "PRODUCTION_DISABLED"),
    (dict(support="UNSUPPORTED"), "UNSUPPORTED"), (dict(authorization="EXPIRED"), "EXPIRED"),
    (dict(consent="WITHDRAWN"), "WITHDRAWN"), (dict(availability="DEGRADED"), "DEGRADED"),
])
def test_independent_health_dimensions(change, reason):
    assert degradation({**HEALTH, **change}, IDENTITY, RULE, NOW, None) == (reason, None)
    assert degradation(HEALTH, IDENTITY, RULE, NOW, None) == (None, None)


def test_retry_deadline_and_quota():
    later = NOW + RULE.window * 2
    rule = replace(RULE, retry_after=later)
    assert degradation(HEALTH, IDENTITY, rule, NOW, NOW + RULE.window) == ("RATE_LIMITED", later)
    assert degradation(HEALTH, IDENTITY, rule, later, later) == (None, None)
    with pytest.raises(ValueError):
        replace(rule, limit=0)
