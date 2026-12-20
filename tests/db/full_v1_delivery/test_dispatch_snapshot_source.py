"""正式任務快照與歷史 outbox 分別落盤，渠道及回執資料皆為合成。"""
import pytest

from db.repository import db
from test_policy_events import write
from test_receipt_replay import OTHER_ACCOUNT, SOURCE, _counts, _notification, _receipt, _replay, setup
from test_resend_policy import ROUTE


@pytest.mark.parametrize("change", [
    {"connector_account_id": OTHER_ACCOUNT}, {"environment": "SANDBOX"},
    {"producer": "other"}, {"producer": " notify-channel "},
], ids=["account", "environment", "producer", "whitespace"])
@pytest.mark.parametrize("kind", ["DELIVERED", "FAILED"])
def test_conflicting_dispatch(setup, app_database_url, change, kind):
    conn, tenant, work = setup
    dispatch = dict(SOURCE, **change)
    with db.tenant_transaction(conn, tenant):
        for policy in ("ACTIVE", "GRANTED"):
            write(conn, tenant, policy, **dispatch)
    note, (attempt,) = _notification(conn, tenant, work, route=ROUTE,
                                    snapshot_source=SOURCE, source=dispatch)
    _receipt(conn, tenant, note, attempt, kind, origin=dispatch)
    before = _counts(conn, tenant)
    with db.connect(app_database_url) as fresh:
        fresh.read_only = True
        for _ in range(2):
            with pytest.raises(ValueError, match="snapshot source"):
                replay = _replay(fresh, tenant, note)
                pytest.fail(f"{replay.state.status=} {replay.state.requirement_met=} {replay.resend=}")
            assert _counts(fresh, tenant) == before


@pytest.mark.parametrize("missing", [*SOURCE, "all"])
def test_partial_source_is_not_legacy(setup, missing):
    conn, tenant, work = setup
    partial = {key: value for key, value in SOURCE.items() if missing != "all" and key != missing}
    note, (attempt,) = _notification(conn, tenant, work, route=ROUTE, snapshot_source=partial)
    _receipt(conn, tenant, note, attempt, "DELIVERED")
    with pytest.raises(ValueError, match="expected receipt source"):
        _replay(conn, tenant, note)


@pytest.mark.parametrize("legacy", [False, True])
def test_matching_source_after_reconnect(setup, app_database_url, tenant_b, legacy):
    conn, tenant, work = setup
    source = dict(SOURCE, producer=" notify-channel ")
    snapshot = None if legacy else dict(source, connector_account_id=source["connector_account_id"].upper())
    note, (attempt,) = _notification(conn, tenant, work, route=ROUTE, snapshot_case=str.upper,
                                    snapshot_source=snapshot, source=source)
    _receipt(conn, tenant_b, note, attempt, "DELIVERED", origin=source)
    for kind in ("READ", "UNKNOWN"):
        _receipt(conn, tenant, note, attempt, kind, origin=source)
    pending = _replay(conn, tenant, note)
    assert pending.state.read and not pending.state.requirement_met
    assert pending.state.status == "UNKNOWN" and pending.resend.target is None
    for kind in ("DELIVERED", "ACCEPTED"):
        _receipt(conn, tenant, note, attempt.upper(), kind, origin=source)
    before = _counts(conn, tenant)
    expected = _replay(conn, tenant, note)
    assert expected.state.status == "DELIVERED" and expected.state.requirement_met
    assert len(expected.applied_receipts) == 4 and expected.resend.target is None
    with db.connect(app_database_url) as fresh:
        fresh.read_only = True
        for _ in range(2):
            assert _replay(fresh, tenant, note) == expected
            assert _counts(fresh, tenant) == before
