"""用固定的資料庫時鐘驗證同意和渠道的精確到期邊界。"""
import pytest

from services.delivery.dispatch_policy import dispatch_denial
from test_resend_policy import Evidence, ROUTE, SOURCE, decide


@pytest.mark.parametrize("stream", ["consent", "channel"])
@pytest.mark.parametrize("expiry,valid", [
    ("2026-01-01T08:00:00.000001+08:00", True),
    ("2026-01-01T08:00:00+08:00", False),
    ("2025-12-31T23:59:59.999999+00:00", False),
    ("2099-01-01T00:00:00", False),
])
def test_expiry_boundary(stream, expiry, valid):
    db = Evidence()
    events = db.streams["notification." + stream]
    kind, revision, body = events[0]
    events[0] = kind, revision, dict(body, expires_at=expiry)
    evidence = []
    reason = dispatch_denial(db, tenant="tenant", notification_id="n", transaction_id="tx",
                             route=ROUTE, source=SOURCE, evidence=evidence)
    resend = decide(db)
    assert tuple(evidence) == resend.evidence
    assert (resend.target is not None) == valid
    if valid:
        assert reason is None
    else:
        assert reason == resend.reason == stream.upper() + "_NOT_CURRENT"
