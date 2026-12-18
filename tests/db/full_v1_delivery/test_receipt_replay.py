"""FV1-DELIVERY-DEV-2：通知回執持久化重播。需隔離 PostgreSQL（見 tests/db/conftest.py）。

資料皆為合成。僅使用正式的 execution/outbox/inbox repository 與
services.delivery.receipt_replay.replay_notification；沒有任何真實渠道。
"""
import hashlib
import json
from uuid import uuid4

import pytest
from psycopg import sql

from db.repository import db, execution_repository as execution, outbox_inbox_repository as box
from services.delivery.receipt_replay import RECEIPT_SCHEMA, replay_notification

CONNECTOR_ACCOUNT = "00000000-0000-4000-8000-0000000000a1"  # 穩定合成 UUID
OTHER_ACCOUNT = "00000000-0000-4000-8000-0000000000b2"
SOURCE = {"connector_account_id": CONNECTOR_ACCOUNT, "environment": "MOCK", "producer": "notify-channel"}
NOW = "2026-01-01T00:00:00+00:00"
TABLES = ("execution_task", "execution_attempt", "execution_attempt_observation", "outbox_event",
          "inbox_event", "order_record", "refund", "completion_evidence")


def _counts(conn, tenant):
    with db.tenant_transaction(conn, tenant):
        return {t: conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(t))).fetchone()[0]
                for t in TABLES}


def _notification(conn, tenant, work, *, required=True, attempts=1, tamper=None, omit_dispatch=(), source=None,
                  snapshot_case=str, route=None, snapshot_source=None):
    """正式交易結果 RESULT 後依序 DISPATCH；回傳 (notification_id, [attempt_id])。"""
    notification, task = str(uuid4()), str(uuid4())
    ids = [str(uuid4()) for _ in range(attempts)]
    result = {"transaction_id": "booking-1", "voucher_ref": "voucher-1@v1", "required": required}
    if route:
        result["route"] = route
    snapshot = {"notification_id": snapshot_case(notification)}
    if snapshot_source is not None:
        snapshot.update(result, **snapshot_source)
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    with db.tenant_transaction(conn, tenant):
        execution.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=work, kind="ACTION",
            operation="notification.send", business_key=f"notification.send:{notification}",
            request_hash=digest, request_snapshot=snapshot,
            postcondition_version="notification-v1", postcondition={},
        )
        box.append_outbox_event(
            conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="notification",
            aggregate_id=notification, sequence=1, event_type="RESULT", schema_version="v1",
            payload=result,
            occurred_at=NOW,
        )
        seq = 1
        for no, attempt in enumerate(ids, start=1):
            execution.record_attempt(
                conn, tenant_id=tenant, attempt_id=attempt, task_id=task, attempt_no=no,
                attempt_kind="DISPATCH", fence_token=1, request_hash=digest, started_at=NOW,
            )
            if no in omit_dispatch:
                continue  # 只落盤嘗試、不寫 DISPATCH outbox（關聯缺口）
            seq += 1
            box.append_outbox_event(
                conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="notification",
                aggregate_id=notification, sequence=seq, event_type="DISPATCH", schema_version="v1",
                payload={"attempt_id": attempt, "task_id": task, **(SOURCE if source is None else source),
                         **((tamper or {}) if no == attempts else {})},
                occurred_at=NOW,
            )
    return notification, ids


def _receipt(conn, tenant, notification, attempt, kind, source=None, origin=None, **extra):
    origin = {**SOURCE, **(origin or {})}
    payload = {"schema": RECEIPT_SCHEMA, "notification_id": notification, "attempt_id": attempt,
               "receipt_kind": kind, **extra}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    with db.tenant_transaction(conn, tenant):
        return box.record_inbound_event(
            conn, tenant_id=tenant, event_id=str(uuid4()), connector_account_id=origin["connector_account_id"],
            environment=origin["environment"], producer=origin["producer"], source_event_id=source or str(uuid4()),
            raw_hash=digest, raw_payload=payload,
        )


def _replay(conn, tenant, notification):
    with db.tenant_transaction(conn, tenant):
        return replay_notification(conn, tenant_id=tenant, notification_id=notification)


@pytest.fixture()
def setup(conn, tenant_a, case_factory, work_factory):
    return conn, tenant_a, work_factory(tenant_a, case_factory(tenant_a))


def test_commit_reconnect_and_replay_is_side_effect_free(setup, app_database_url):
    conn, tenant, work = setup
    notification, (attempt,) = _notification(conn, tenant, work)
    _receipt(conn, tenant, notification, attempt, "ACCEPTED")
    _receipt(conn, tenant, notification, attempt, "DELIVERED")
    before = _counts(conn, tenant)
    first = _replay(conn, tenant, notification)
    assert first.state.status == "DELIVERED" and first.state.requirement_met
    assert (first.state.transaction_id, first.state.voucher_ref) == ("booking-1", "voucher-1@v1")
    fresh = db.connect(app_database_url)
    try:
        again = _replay(fresh, tenant, notification)
        assert _counts(fresh, tenant) == before
    finally:
        fresh.close()
    assert _counts(conn, tenant) == before
    assert (again.state, again.applied_receipts) == (first.state, first.applied_receipts)
    assert len(first.applied_receipts) == 2


def test_duplicate_counts_once_and_same_id_different_content_is_quarantined(setup):
    conn, tenant, work = setup
    notification, (attempt,) = _notification(conn, tenant, work)
    assert _receipt(conn, tenant, notification, attempt, "ACCEPTED", source="src-1").outcome == "created"
    assert _receipt(conn, tenant, notification, attempt, "ACCEPTED", source="src-1").outcome == "duplicate"
    result = _replay(conn, tenant, notification)
    assert len(result.applied_receipts) == 1 and result.state.status == "ACCEPTED"
    # 相同識別但內容不同：隔離，不得被視為送達證據。
    assert _receipt(conn, tenant, notification, attempt, "DELIVERED", source="src-1").outcome == "conflict"
    result = _replay(conn, tenant, notification)
    assert result.state.status == "UNKNOWN"
    assert not result.state.requirement_met
    assert len(result.quarantined) == 1 and result.applied_receipts == ()


def test_out_of_order_keeps_delivery_and_accepted_or_read_do_not_satisfy(setup):
    conn, tenant, work = setup
    notification, (attempt,) = _notification(conn, tenant, work)
    _receipt(conn, tenant, notification, attempt, "ACCEPTED")
    _receipt(conn, tenant, notification, attempt, "READ")
    partial = _replay(conn, tenant, notification)
    assert partial.state.status == "ACCEPTED" and partial.state.read
    assert not partial.state.requirement_met and partial.state.next_action == "WAIT"
    _receipt(conn, tenant, notification, attempt, "DELIVERED")
    _receipt(conn, tenant, notification, attempt, "ACCEPTED")  # 晚到的較低證據
    _receipt(conn, tenant, notification, attempt, "UNKNOWN")
    final = _replay(conn, tenant, notification)
    assert final.state.status == "DELIVERED" and final.state.requirement_met


def test_unknown_result_keeps_reconcile_duty(setup):
    conn, tenant, work = setup
    notification, _ = _notification(conn, tenant, work)
    result = _replay(conn, tenant, notification)
    assert result.state.status == "UNKNOWN" and result.state.next_action == "RECONCILE"
    assert not result.state.requirement_met


def test_cross_tenant_and_unlinked_receipts_do_not_update(
    setup, tenant_b, case_factory, work_factory
):
    conn, tenant, work = setup
    notification, (attempt,) = _notification(conn, tenant, work)
    # 其他租戶寫入指向本租戶通知／嘗試的回執：RLS 下本租戶看不到，也不可能被套用。
    _receipt(conn, tenant_b, notification, attempt, "DELIVERED")
    # 本租戶內：未知嘗試、外部自報他租戶、不合法種類，均保留未關聯。
    stray = _receipt(conn, tenant, notification, str(uuid4()), "DELIVERED").row["id"]
    spoof = _receipt(conn, tenant, notification, attempt, "DELIVERED", tenant_id=tenant_b).row["id"]
    bad = _receipt(conn, tenant, notification, attempt, "SENT").row["id"]
    result = _replay(conn, tenant, notification)
    assert result.state.status == "UNKNOWN" and not result.state.requirement_met
    assert set(map(str, (stray, spoof, bad))) == set(result.unlinked)
    assert result.applied_receipts == ()
    # 其他租戶沒有該通知的原結果，不能以回執憑空重建。
    with pytest.raises(ValueError, match="missing original result"):
        _replay(conn, tenant_b, notification)


def test_dispatch_must_reference_persisted_notification_attempt(setup):
    conn, tenant, work = setup
    notification = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        for seq, kind, payload in (
            (1, "RESULT", {"transaction_id": "t", "voucher_ref": "v@1", "required": True}),
            (2, "DISPATCH", {"attempt_id": str(uuid4()), "task_id": str(uuid4())}),
        ):
            box.append_outbox_event(
                conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="notification",
                aggregate_id=notification, sequence=seq, event_type=kind, schema_version="v1",
                payload=payload, occurred_at=NOW,
            )
    with pytest.raises(ValueError, match="persisted notification attempt"):
        _replay(conn, tenant, notification)


def test_resend_requires_confirmed_failure_and_late_first_proof_is_kept(setup):
    conn, tenant, work = setup
    notification, (first, second) = _notification(conn, tenant, work, attempts=2)
    # 第一次結果未知就出現第二次 DISPATCH：不可盲目補送，停止套用。
    with pytest.raises(ValueError, match="dispatch not allowed"):
        _replay(conn, tenant, notification)
    _receipt(conn, tenant, notification, first, "FAILED")
    resent = _replay(conn, tenant, notification)
    assert resent.state.status == "UNKNOWN" and resent.state.next_action == "RECONCILE"
    _receipt(conn, tenant, notification, first, "DELIVERED")  # 第一次嘗試晚到的送達證據
    _receipt(conn, tenant, notification, second, "FAILED")
    final = _replay(conn, tenant, notification)
    assert final.state.status == "DELIVERED" and final.state.requirement_met


def _dead_letter(conn, tenant, inbox_id):
    with db.tenant_transaction(conn, tenant):
        conn.execute("UPDATE inbox_event SET processing_status = 'DEAD_LETTER' WHERE tenant_id = %s AND id = %s",
                     (tenant, inbox_id))


def test_only_trusted_status_and_valid_types_count_and_do_not_block(setup):
    conn, tenant, work = setup
    notification, (attempt,) = _notification(conn, tenant, work)
    dead = _receipt(conn, tenant, notification, attempt, "DELIVERED").row["id"]
    _dead_letter(conn, tenant, dead)
    malformed = _receipt(conn, tenant, notification, attempt, ["DELIVERED"]).row["id"]  # 型別錯誤不得 TypeError
    result = _replay(conn, tenant, notification)
    assert result.state.status == "UNKNOWN" and not result.state.requirement_met
    assert set(map(str, (dead, malformed))) == set(result.unlinked) and result.applied_receipts == ()
    good = _receipt(conn, tenant, notification, attempt, "DELIVERED").row["id"]  # 無效回執不阻斷合法證據
    result = _replay(conn, tenant, notification)
    assert result.state.status == "DELIVERED" and result.state.requirement_met
    assert result.applied_receipts == (str(good),)


def test_outbox_payload_cannot_override_event_type(setup):
    conn, tenant, work = setup
    # 第三筆 DISPATCH 夾帶 event_type=DELIVERED 企圖繞過嘗試核對並無 inbox 證據送達。
    notification, _ = _notification(conn, tenant, work, tamper={"event_type": "DELIVERED"})
    with pytest.raises(ValueError, match="reserved event_type"):
        _replay(conn, tenant, notification)


def test_same_tenant_dispatch_referencing_other_notification_attempt_is_held(setup):
    conn, tenant, work = setup
    note_a, (attempt_a,) = _notification(conn, tenant, work)
    with db.tenant_transaction(conn, tenant):
        task_a = conn.execute(
            "SELECT task_id FROM execution_attempt WHERE tenant_id = %s AND id = %s", (tenant, attempt_a)
        ).fetchone()[0]
        note_b = str(uuid4())
        for seq, kind, payload in (
            (1, "RESULT", {"transaction_id": "booking-2", "voucher_ref": "v@2", "required": True}),
            (2, "DISPATCH", {"attempt_id": attempt_a, "task_id": str(task_a)}),
        ):
            box.append_outbox_event(
                conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="notification",
                aggregate_id=note_b, sequence=seq, event_type=kind, schema_version="v1",
                payload=payload, occurred_at=NOW,
            )
    _receipt(conn, tenant, note_b, attempt_a, "DELIVERED")
    with pytest.raises(ValueError, match="another or unknown notification"):
        _replay(conn, tenant, note_b)
    # A 不受 B 的錯接影響，也不吃到 B 的回執。
    result = _replay(conn, tenant, note_a)
    assert result.state.status == "UNKNOWN" and not result.state.requirement_met
    assert result.applied_receipts == ()


def test_receipt_source_must_match_expected_attempt_source_field_by_field(setup):
    conn, tenant, work = setup
    prod = {"connector_account_id": CONNECTOR_ACCOUNT, "environment": "PRODUCTION", "producer": "producer-a"}
    notification, (attempt,) = _notification(conn, tenant, work, source=prod)
    good = _receipt(conn, tenant, notification, attempt, "ACCEPTED", origin=prod).row["id"]
    result = _replay(conn, tenant, notification)
    assert result.applied_receipts == (str(good),) and result.state.status == "ACCEPTED"
    mismatches = (
        {"connector_account_id": OTHER_ACCOUNT},
        {"environment": "MOCK"},
        {"environment": "SANDBOX"},
        {"producer": "producer-b"},
        {"connector_account_id": OTHER_ACCOUNT, "environment": "MOCK", "producer": "producer-b"},
    )
    bad = [str(_receipt(conn, tenant, notification, attempt, "DELIVERED", origin={**prod, **m}).row["id"])
           for m in mismatches]
    result = _replay(conn, tenant, notification)
    assert set(bad) == set(result.unlinked)
    assert result.state.status == "ACCEPTED" and not result.state.requirement_met
    assert result.applied_receipts == (str(good),)
    ok = _receipt(conn, tenant, notification, attempt, "DELIVERED", origin=prod).row["id"]
    final = _replay(conn, tenant, notification)
    assert final.state.status == "DELIVERED" and final.state.requirement_met
    assert str(ok) in final.applied_receipts


def test_null_receipt_source_and_missing_expected_source(setup):
    conn, tenant, work = setup
    notification, (attempt,) = _notification(conn, tenant, work)
    payload = {"schema": RECEIPT_SCHEMA, "notification_id": notification, "attempt_id": attempt,
               "receipt_kind": "DELIVERED"}
    with db.tenant_transaction(conn, tenant):  # 缺 connector_account_id／environment（欄位允許 NULL）
        nulled = box.record_inbound_event(
            conn, tenant_id=tenant, event_id=str(uuid4()), connector_account_id=None, environment=None,
            producer="notify-channel", source_event_id=str(uuid4()),
            raw_hash=hashlib.sha256(json.dumps(payload).encode()).hexdigest(), raw_payload=payload,
        ).row["id"]
    result = _replay(conn, tenant, notification)
    assert result.unlinked == (str(nulled),) and result.state.status == "UNKNOWN"
    # DISPATCH 沒有載明預期來源：無從核對，拒絕重播而非猜測。
    note2, _ = _notification(conn, tenant, work, source={"producer": ""})
    with pytest.raises(ValueError, match="expected receipt source"):
        _replay(conn, tenant, note2)


def test_persisted_attempt_without_dispatch_outbox_is_not_resendable(setup):
    conn, tenant, work = setup
    notification, (attempt,) = _notification(conn, tenant, work, omit_dispatch=(1,))
    _receipt(conn, tenant, notification, attempt, "DELIVERED")
    with pytest.raises(ValueError, match="lacks dispatch outbox"):
        _replay(conn, tenant, notification)
    # 後續嘗試遺漏：第一筆有 DISPATCH，第二筆只在 execution_attempt。
    note2, (first, second) = _notification(conn, tenant, work, attempts=2, omit_dispatch=(2,))
    _receipt(conn, tenant, note2, first, "FAILED")
    _receipt(conn, tenant, note2, second, "DELIVERED")
    with pytest.raises(ValueError, match="lacks dispatch outbox"):
        _replay(conn, tenant, note2)


def test_notification_never_sent_still_pending_send(setup):
    conn, tenant, work = setup
    notification = str(uuid4())
    with db.tenant_transaction(conn, tenant):  # 只有 RESULT，確實沒有任何嘗試
        box.append_outbox_event(
            conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="notification",
            aggregate_id=notification, sequence=1, event_type="RESULT", schema_version="v1",
            payload={"transaction_id": "t", "voucher_ref": "v@1", "required": True}, occurred_at=NOW,
        )
    result = _replay(conn, tenant, notification)
    assert result.state.status == "PENDING" and result.state.next_action == "CHECK_INITIAL_POLICY"


def _dispatch_only(conn, tenant, notification, attempt, task, seq):
    with db.tenant_transaction(conn, tenant):
        box.append_outbox_event(
            conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="notification",
            aggregate_id=notification, sequence=seq, event_type="DISPATCH", schema_version="v1",
            payload={"attempt_id": attempt, "task_id": task, **SOURCE}, occurred_at=NOW,
        )


def test_uppercase_snapshot_missing_dispatch_is_held_not_resendable(setup):
    conn, tenant, work = setup
    # 小寫對照：快照大小寫與 UUID 同值，漏 DISPATCH 一律拒絕，不得回 PENDING/CHECK_INITIAL_POLICY。
    for case in (str, str.upper):
        notification, (attempt,) = _notification(conn, tenant, work, omit_dispatch=(1,), snapshot_case=case)
        with pytest.raises(ValueError, match="lacks dispatch outbox"):
            _replay(conn, tenant, notification)
    # 補齊 DISPATCH 後，大寫快照亦被正向接受。
    with db.tenant_transaction(conn, tenant):
        task = conn.execute(
            "SELECT task_id FROM execution_attempt WHERE tenant_id = %s AND id = %s", (tenant, attempt)
        ).fetchone()[0]
    _dispatch_only(conn, tenant, notification, attempt, str(task), 2)
    _receipt(conn, tenant, notification, attempt, "DELIVERED")
    result = _replay(conn, tenant, notification)
    assert result.state.status == "DELIVERED" and result.state.requirement_met


def test_uppercase_snapshot_later_attempt_missing_dispatch_is_held(setup):
    conn, tenant, work = setup
    notification, (first, second) = _notification(
        conn, tenant, work, attempts=2, omit_dispatch=(2,), snapshot_case=str.upper
    )
    _receipt(conn, tenant, notification, first, "FAILED")
    with pytest.raises(ValueError, match="lacks dispatch outbox"):
        _replay(conn, tenant, notification)


def test_uppercase_receipt_ids_still_deliver_and_malformed_ids_do_not_break(setup):
    conn, tenant, work = setup
    notification, (attempt,) = _notification(conn, tenant, work)
    upper = _receipt(conn, tenant, notification.upper(), attempt.upper(), "DELIVERED").row["id"]
    # 畸形 ID：不得因 cast 例外使其他回執重播失敗；有效 attempt 者留待查，完全無法歸屬者不列入。
    junk_attempt = _receipt(conn, tenant, notification, "not-a-uuid", "DELIVERED").row["id"]
    junk_both = _receipt(conn, tenant, "zzz", ["x"], "DELIVERED").row["id"]
    junk_note = _receipt(conn, tenant, "{bad", attempt, "DELIVERED").row["id"]
    result = _replay(conn, tenant, notification)
    assert result.state.status == "DELIVERED" and result.state.requirement_met
    assert result.applied_receipts == (str(upper),)
    assert str(junk_attempt) in result.unlinked and str(junk_note) in result.unlinked
    assert str(junk_both) not in result.unlinked and str(junk_both) not in result.applied_receipts
