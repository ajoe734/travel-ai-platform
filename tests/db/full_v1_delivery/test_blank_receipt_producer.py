"""通知來源只排除全空白，保留其餘 producer 的完整身分。"""

import pytest

from test_receipt_replay import SOURCE, _counts, _notification, _receipt, _replay, setup


@pytest.mark.parametrize("producer", ["", "   ", "\t", " \t\n "])
def test_blank_dispatch_cannot_authorize_matching_delivery(setup, producer):
    conn, tenant, work = setup
    source = dict(SOURCE, producer=producer)
    note, (attempt,) = _notification(conn, tenant, work, source=source)
    receipt = _receipt(conn, tenant, note, attempt, "DELIVERED", origin=source)
    assert receipt.outcome == "created"
    before = _counts(conn, tenant)

    for _ in range(2):
        with pytest.raises(ValueError, match="^dispatch lacks expected receipt source$"):
            result = _replay(conn, tenant, note)
            pytest.fail(f"unexpected replay: {result.state.status}, {result.state.requirement_met=}")
        assert _counts(conn, tenant) == before


@pytest.mark.parametrize("expected, actual", [
    ("notify-channel", " \t "),
    ("notify-channel", "other"),
    ("notify-channel", " notify-channel "),
    (" notify-channel ", "notify-channel"),
])
def test_mismatched_producer_requires_reconciliation(setup, expected, actual):
    conn, tenant, work = setup
    note, (attempt,) = _notification(conn, tenant, work, source=dict(SOURCE, producer=expected))
    receipt = _receipt(conn, tenant, note, attempt, "DELIVERED", origin={"producer": actual})
    before = _counts(conn, tenant)

    for _ in range(2):
        result = _replay(conn, tenant, note)
        assert result.unlinked == (str(receipt.row["id"]),)
        assert result.applied_receipts == ()
        assert result.state.status == "UNKNOWN" and not result.state.requirement_met
        assert result.resend.action == "RECONCILE" and result.resend.target is None
        assert _counts(conn, tenant) == before


@pytest.mark.parametrize("producer", ["notify-channel", " notify-channel\t"])
def test_exact_producer_delivers_once_on_replay(setup, producer):
    conn, tenant, work = setup
    source = dict(SOURCE, producer=producer)
    note, (attempt,) = _notification(conn, tenant, work, source=source)
    receipt = _receipt(conn, tenant, note, attempt, "DELIVERED", origin=source)
    before = _counts(conn, tenant)

    for _ in range(2):
        result = _replay(conn, tenant, note)
        assert result.unlinked == ()
        assert result.applied_receipts == (str(receipt.row["id"]),)
        assert result.state.status == "DELIVERED" and result.state.requirement_met
        assert result.resend.target is None
        assert _counts(conn, tenant) == before
