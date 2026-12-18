"""以合成的歷史 DISPATCH 驗證正式重播，不呼叫渠道。"""
import hashlib
import json
from uuid import uuid4

import pytest

from db.repository import db, execution_repository as execution, outbox_inbox_repository as box
from test_notification_events import RESULT, result
from test_policy_events import write
from test_receipt_replay import NOW, SOURCE, _counts, _receipt, _replay, setup


def _history(setup, *, kind="ACTION", wrong_hash=False, omit_dispatch=False):
    conn, tenant, work = setup
    note, task, attempt = (str(uuid4()) for _ in range(3))
    snapshot = dict(RESULT, **SOURCE, notification_id=note.upper())
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    with db.tenant_transaction(conn, tenant):
        # 讓渠道與同意有效，避免其他限制掩蓋誤判可補送的問題。
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")
        result(conn, tenant, note)
        execution.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=work, kind=kind,
            operation="notification.send", business_key=f"notification.send:{note}",
            request_hash=digest, request_snapshot=snapshot,
            postcondition_version="notification-v1", postcondition={},
        )
        execution.record_attempt(
            conn, tenant_id=tenant, attempt_id=attempt, task_id=task, attempt_no=1,
            attempt_kind="DISPATCH", fence_token=1,
            request_hash="b" * 64 if wrong_hash else digest, started_at=NOW,
        )
        if not omit_dispatch:
            # 正式通知寫入端會拒絕不一致的嘗試，直接用 outbox repository 還原舊資料。
            box.append_outbox_event(
                conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="notification",
                aggregate_id=note, sequence=2, event_type="DISPATCH", schema_version="v1",
                payload=dict(SOURCE, task_id=task, attempt_id=attempt), occurred_at=NOW,
            )
    return note, attempt


@pytest.mark.parametrize("change", [{"wrong_hash": True}, {"kind": "GROUP"}], ids=["hash", "group"])
@pytest.mark.parametrize("receipt", ["DELIVERED", "FAILED"])
def test_reject_invalid_dispatch(setup, change, receipt):
    conn, tenant, _ = setup
    note, attempt = _history(setup, **change)
    _receipt(conn, tenant, note, attempt, receipt)
    before = _counts(conn, tenant)
    with pytest.raises(ValueError, match="persisted notification attempt"):
        replay = _replay(conn, tenant, note)
        pytest.fail(f"採信不符的嘗試：{replay.state.status=}, {replay.state.requirement_met=}, "
                    f"{replay.resend.action=}, {replay.resend.target=}")
    assert _counts(conn, tenant) == before


@pytest.mark.parametrize("change", [{"wrong_hash": True}, {"kind": "GROUP"}])
def test_missing_dispatch_still_requires_reconciliation(setup, change):
    conn, tenant, _ = setup
    note, _ = _history(setup, omit_dispatch=True, **change)
    with pytest.raises(ValueError, match="lacks dispatch outbox"):
        _replay(conn, tenant, note)


def test_matching_dispatch_after_reconnect(setup, app_database_url):
    conn, tenant, _ = setup
    note, attempt = _history(setup)
    for receipt in ("DELIVERED", "ACCEPTED", "UNKNOWN"):
        _receipt(conn, tenant, note, attempt.upper(), receipt)
    before = _counts(conn, tenant)
    replay = _replay(conn, tenant, note.upper())
    assert replay.state.status == "DELIVERED" and replay.state.requirement_met
    assert len(replay.applied_receipts) == 3 and replay.resend.target is None
    with db.connect(app_database_url) as fresh:
        assert _replay(fresh, tenant, note) == replay
        assert _counts(fresh, tenant) == before
