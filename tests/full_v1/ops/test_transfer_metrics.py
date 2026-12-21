"""持久化語音轉接量測的去識別化分類規則。"""
from uuid import uuid4

from services.ops.transfer_metrics import _summarize_transfer_rows


def test_terminal_replay_has_one_denominator_and_requires_trusted_connected_evidence():
    transfer = str(uuid4())
    session = str(uuid4())
    report = _summarize_transfer_rows([
        (transfer, "CONNECTED", "provider-receipt", session, "CLOSED"),
        (transfer, "CONNECTED", "provider-receipt", session, "CLOSED"),
        (str(uuid4()), "CONNECTED", None, str(uuid4()), "CLOSED"),
        (str(uuid4()), "RINGING", "ring-reference", str(uuid4()), "TRANSFERRING"),
    ])
    assert report.transfers_considered == 3
    assert report.connected_transfers == 1
    assert report.insufficient_evidence_transfers == 1
    assert report.ringing_transfers == report.pending_transfers == 1
    assert report.empty_sample is False


def test_conflicting_or_unreadable_rows_are_not_inferred_as_terminal_results():
    transfer = str(uuid4())
    report = _summarize_transfer_rows([
        (transfer, "RINGING", "ring", str(uuid4()), "TRANSFERRING"),
        (transfer, "CONNECTED", "receipt", str(uuid4()), "CLOSED"),
        (str(uuid4()), "NOT_A_TRANSFER_STATE", None, str(uuid4()), "ACTIVE"),
    ])
    assert report.transfers_considered == 2
    assert report.pending_transfers == report.connected_transfers == 0
    assert report.unreadable_transfers == 2


def test_empty_and_unreadable_samples_have_distinct_outputs_without_sensitive_values():
    empty = _summarize_transfer_rows([])
    unreadable = _summarize_transfer_rows([("not-a-uuid", "CONNECTED", "secret", None, "CLOSED")])
    assert empty.empty_sample is True and empty.unreadable_transfers == 0
    assert unreadable.empty_sample is False and unreadable.unreadable_transfers == 1
    assert "secret" not in repr(unreadable)
