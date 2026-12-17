"""只固定合成識別，沿用正式 repository、租戶交易與重播入口。"""
from uuid import UUID, uuid4

import pytest

import test_receipt_replay as history
from db.repository import db
from test_receipt_replay import _counts, _receipt, _replay, setup

NOTE = UUID("12345678-1234-4234-8234-123456789012")
TASK = UUID("22345678-1234-4234-8234-123456789012")
ATTEMPT = UUID("32345678-1234-4234-8234-123456789012")


def _history(setup, monkeypatch, **kwargs):
    ids = iter((NOTE, TASK, ATTEMPT))
    with monkeypatch.context() as patch:
        patch.setattr(history, "uuid4", lambda: next(ids, None) or uuid4())
        return history._notification(*setup, **kwargs)


@pytest.mark.parametrize("field", ["notification_id", "attempt_id", "tenant_id"])
def test_numeric_receipt_is_unlinked(setup, monkeypatch, app_database_url, field):
    conn, tenant, _ = setup
    note, (attempt,) = _history(setup, monkeypatch)
    payload = dict(notification_id=note, attempt_id=attempt, tenant_id=tenant)
    payload[field] = int(UUID(payload[field]).hex) if field != "tenant_id" else int(NOTE.hex)
    bad = _receipt(conn, tenant, note, attempt, "DELIVERED", **payload).row["id"]
    before = _counts(conn, tenant)
    pending = _replay(conn, tenant, note)
    assert not pending.state.requirement_met, pending
    assert pending.state.status == "UNKNOWN" and pending.resend.action == "RECONCILE"
    assert pending.unlinked == (str(bad),) and not pending.applied_receipts
    assert _counts(conn, tenant) == before

    good = _receipt(conn, tenant, note, attempt, "DELIVERED", tenant_id=tenant.upper(),
                    origin={"connector_account_id": history.CONNECTOR_ACCOUNT.upper()}).row["id"]
    before = _counts(conn, tenant)
    delivered = _replay(conn, tenant, NOTE)
    assert delivered.state.status == "DELIVERED" and delivered.state.requirement_met
    assert delivered.applied_receipts == (str(good),) and delivered.unlinked == (str(bad),)
    with db.connect(app_database_url) as fresh:
        assert _replay(fresh, tenant, note) == delivered
        assert _counts(fresh, tenant) == before


@pytest.mark.parametrize("field,identity,error", [
    ("notification_id", NOTE, "reserved notification_id"),
    ("task_id", TASK, "formal attempt reference"),
    ("attempt_id", ATTEMPT, "formal attempt reference"),
    ("connector_account_id", NOTE, "expected receipt source"),
])
def test_numeric_dispatch_is_rejected(setup, monkeypatch, field, identity, error):
    conn, tenant, _ = setup
    note, (attempt,) = _history(setup, monkeypatch, tamper={field: int(identity.hex)})
    origin = {"connector_account_id": str(NOTE)} if field == "connector_account_id" else None
    _receipt(conn, tenant, note, attempt, "DELIVERED", origin=origin)
    before = _counts(conn, tenant)
    with pytest.raises(ValueError, match=error):
        _replay(conn, tenant, note)
    assert _counts(conn, tenant) == before


@pytest.mark.parametrize("omit,error", [
    ((), "another or unknown notification"),
    ((1,), "lacks dispatch outbox"),
])
def test_numeric_snapshot_requires_reconciliation(setup, monkeypatch, omit, error):
    conn, tenant, _ = setup
    note, _ = _history(setup, monkeypatch, snapshot_case=lambda _: int(NOTE.hex), omit_dispatch=omit)
    before = _counts(conn, tenant)
    with pytest.raises(ValueError, match=error):
        _replay(conn, tenant, note)
    assert _counts(conn, tenant) == before


def test_numeric_replay_argument_is_rejected(setup, monkeypatch):
    conn, tenant, _ = setup
    _history(setup, monkeypatch)
    with pytest.raises(ValueError, match="must be UUIDs"):
        _replay(conn, tenant, int(NOTE.hex))
