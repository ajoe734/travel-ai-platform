"""同通知、同來源、相符請求雜湊的合成派送，經正式入口重播。"""
import pytest

from db.repository import db
from test_policy_events import write
from test_receipt_replay import SOURCE, _counts, _notification, _receipt, _replay, setup
from test_resend_policy import ROUTE

REMINDER = dict(ROUTE, kind="REMINDER", slot="pre-trip", revision=1)


def _reject_after_reconnect(conn, url, tenant, note):
    before = _counts(conn, tenant)
    with db.connect(url) as fresh:
        fresh.read_only = True
        for _ in range(2):
            with pytest.raises(ValueError):
                replay = _replay(fresh, tenant, note)
                pytest.fail(f"{replay.state.status=} {replay.state.requirement_met=} {replay.resend=}")
            assert _counts(fresh, tenant) == before


@pytest.mark.parametrize("kind", ["DELIVERED", "FAILED"])
@pytest.mark.parametrize("change", [
    dict(voucher_ref="voucher-B@v1"), dict(transaction_id="booking-B"), dict(required=False),
    dict(route=dict(ROUTE, subject_id="other")), dict(route=dict(ROUTE, channel_id="other")),
    dict(route=dict(ROUTE, purpose="MARKETING")), dict(route=REMINDER),
], ids=["voucher", "transaction", "required", "subject", "channel", "purpose", "kind"])
def test_conflicting_result(setup, app_database_url, change, kind):
    conn, tenant, work = setup
    with db.tenant_transaction(conn, tenant):
        for policy in ("ACTIVE", "GRANTED"):
            write(conn, tenant, policy, **SOURCE)
    note, (attempt,) = _notification(conn, tenant, work, route=ROUTE,
                                    snapshot_source=dict(SOURCE, **change))
    _receipt(conn, tenant, note, attempt, kind)
    _reject_after_reconnect(conn, app_database_url, tenant, note)
