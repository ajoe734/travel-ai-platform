"""FV1-RECOVERY-CANARY-DEV-17：隔離備份還原後對話收件投影的全欄位完整性與重播深度驗證。

主演練（test_restore_rehearsal.py 的 test_full_backup_restore_and_restart_reconciliation_rehearsal）
已在同一次 pg_dump / pg_restore 內，以正式 services.conversations.ingress.receive_verified_text_inbound
入口為兩租戶各建立一筆共用帳號與來源識別碼的對話收件，核對還原後識別碼、序號與狀態，並以新連線
重播兩次驗證冪等。

本檔不另建備援演練，沿用同一隔離雙庫與 `_launch` 重跑一次同一支 scripts/full_v1_recovery.py，
補強主演練未逐一核對的部分：
1. source_account、conversation_thread、channel_conversation、channel_session、conversation_event、
   inbox_event 全欄位（含 envelope、raw_payload、raw_hash）在來源與還原後完全一致。
2. 還原後以新連線對同一來源識別碼送出內容不同的重播，確認耐久 inbox 以 CONFLICT 隔離原事件，
   不建立新的 canonical event，且租戶 B 的對照對話與原已處理事件皆不受影響。

以下四則反例（缺列、錯誤帳號關聯、重複 canonical event、重複派送）直接呼叫
`scripts.full_v1_recovery` 正式演練（`run_rehearsal` 的 `step_verify_conversation`）沿用的
`_verify_conversation_restore_identity` 與 `_verify_conversation_replay_integrity` 這兩個共用查核
入口本身，以查核輸入（monkeypatch 置換底層 `_fetch_conversation_restore_facts` /
`_fetch_conversation_replay_facts`）模擬還原資料各缺陷維度，斷言正式 `StartupError` 與對應原因，
且正常資料仍保持通過；不停用任何資料庫觸發器，也不僅止於比較快照差異。
"""
from __future__ import annotations

import json
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

import scripts.full_v1_recovery as full_v1_recovery
from db.repository import db
from scripts.full_v1_recovery import (
    CONVERSATION_ACCOUNT_ID,
    CONVERSATION_PRODUCER,
    CONVERSATION_SOURCE_EVENT_ID,
    REHEARSAL_ACTOR,
    StartupError,
    _NoOpContinuationResolver,
    _build_text_verifier,
    _verify_conversation_replay_integrity,
    _verify_conversation_restore_identity,
)
from services.conversations.ingress import receive_verified_text_inbound
from tests.db.full_v1_recovery.test_restore_rehearsal import (
    _launch, _migrated_schema, mark_recovery_pair, recovery_sandbox,
)

_THREAD_COLUMNS = ("tenant_id::text", "id::text")
_CONVERSATION_COLUMNS = (
    "tenant_id::text", "id::text", "thread_id::text", "account_id::text", "channel", "external_ref",
)
_SESSION_COLUMNS = (
    "tenant_id::text", "id::text", "thread_id::text", "conversation_id::text", "account_id::text",
    "channel", "provider_ref", "case_id::text", "status",
)
_EVENT_COLUMNS = (
    "tenant_id::text", "id::text", "thread_id::text", "conversation_id::text", "account_id::text",
    "inbox_id::text", "envelope", "session_id::text", "sequence", "channel_sequence", "event_type",
)
_INBOX_COLUMNS = (
    "tenant_id::text", "id::text", "connector_account_id::text", "environment", "producer",
    "source_event_id", "raw_hash", "raw_payload", "processing_status",
)
_SOURCE_ACCOUNT_COLUMNS = ("tenant_id::text", "id::text", "channel")


def _fetch_one(conn: psycopg.Connection, table: str, columns: tuple, tenant_id: str, key_value: str) -> tuple:
    return conn.execute(
        f"SELECT {', '.join(columns)} FROM {table} WHERE tenant_id = %s AND id = %s",
        (tenant_id, key_value),
    ).fetchone()


def test_conversation_projection_full_column_integrity_and_conflict_rejection(recovery_sandbox, capsys):
    env, cfg, maint_cfg = recovery_sandbox
    mark_recovery_pair(maint_cfg, cfg)

    report = _launch(env, 0)
    conversation_report = report["conversation"]
    conv_a, conv_b = conversation_report["tenant_a"], conversation_report["tenant_b"]

    with psycopg.connect(**cfg["target_admin"]) as target_admin:
        tenants = dict(target_admin.execute("SELECT name, id::text FROM tenant").fetchall())
    tenant_a = next(tid for name, tid in tenants.items() if "rehearsal-a" in name)
    tenant_b = next(tid for name, tid in tenants.items() if "rehearsal-b" in name)

    # 1. 來源與還原後，對話收件投影涉及的六張表全欄位完全一致。
    with psycopg.connect(**cfg["source_admin"]) as source_admin, \
         psycopg.connect(**cfg["target_admin"]) as target_admin:
        for label, tenant_id, seeded in (("tenant_a", tenant_a, conv_a), ("tenant_b", tenant_b, conv_b)):
            source_account = _fetch_one(source_admin, "source_account", _SOURCE_ACCOUNT_COLUMNS, tenant_id, seeded["account_id"])
            target_account = _fetch_one(target_admin, "source_account", _SOURCE_ACCOUNT_COLUMNS, tenant_id, seeded["account_id"])
            assert source_account == target_account == (tenant_id, seeded["account_id"], "WEB")

            source_thread = _fetch_one(source_admin, "conversation_thread", _THREAD_COLUMNS, tenant_id, seeded["thread_id"])
            target_thread = _fetch_one(target_admin, "conversation_thread", _THREAD_COLUMNS, tenant_id, seeded["thread_id"])
            assert source_thread == target_thread == (tenant_id, seeded["thread_id"])

            source_room = _fetch_one(source_admin, "channel_conversation", _CONVERSATION_COLUMNS, tenant_id, seeded["conversation_id"])
            target_room = _fetch_one(target_admin, "channel_conversation", _CONVERSATION_COLUMNS, tenant_id, seeded["conversation_id"])
            assert source_room == target_room
            assert source_room[2:] == (seeded["thread_id"], seeded["account_id"], "WEB", seeded["conversation_id"])

            source_session = _fetch_one(source_admin, "channel_session", _SESSION_COLUMNS, tenant_id, seeded["session_id"])
            target_session = _fetch_one(target_admin, "channel_session", _SESSION_COLUMNS, tenant_id, seeded["session_id"])
            assert source_session == target_session
            assert source_session[2:6] == (seeded["thread_id"], seeded["conversation_id"], seeded["account_id"], "WEB")
            assert source_session[8] == "ACTIVE"

            source_event = _fetch_one(source_admin, "conversation_event", _EVENT_COLUMNS, tenant_id, seeded["event_id"])
            target_event = _fetch_one(target_admin, "conversation_event", _EVENT_COLUMNS, tenant_id, seeded["event_id"])
            assert source_event == target_event
            assert source_event[2:6] == (
                seeded["thread_id"], seeded["conversation_id"], seeded["account_id"], seeded["inbox_event_id"],
            )
            assert source_event[7] == seeded["session_id"]
            assert source_event[8] == 1
            assert source_event[10] == "INBOUND_MESSAGE"
            envelope = source_event[6]
            assert envelope["source_event_id"] == seeded["source_event_id"] == CONVERSATION_SOURCE_EVENT_ID

            source_inbox = _fetch_one(source_admin, "inbox_event", _INBOX_COLUMNS, tenant_id, seeded["inbox_event_id"])
            target_inbox = _fetch_one(target_admin, "inbox_event", _INBOX_COLUMNS, tenant_id, seeded["inbox_event_id"])
            assert source_inbox == target_inbox
            assert source_inbox[2:6] == (seeded["account_id"], "MOCK", CONVERSATION_PRODUCER, seeded["source_event_id"])
            assert source_inbox[8] == "PROCESSED"

    # 2. 跨租戶共用帳號與來源識別碼不可互相查見（僅租戶 RLS 隔離，業務鍵並非全域唯一）。
    assert conv_a["account_id"] == conv_b["account_id"] == CONVERSATION_ACCOUNT_ID
    assert conv_a["source_event_id"] == conv_b["source_event_id"] == CONVERSATION_SOURCE_EVENT_ID
    assert conv_a["thread_id"] != conv_b["thread_id"]
    assert conv_a["event_id"] != conv_b["event_id"]
    assert conv_a["inbox_event_id"] != conv_b["inbox_event_id"]

    # 3. 還原後以新連線對同一來源識別碼送出內容不同的重播：耐久 inbox 以 CONFLICT 隔離原事件，
    #    不建立新的 canonical event，且租戶 B 的對照對話與其原已處理事件完全不受影響。
    target_app_dsn = make_conninfo(**cfg["target_app"])
    with db.connect(target_app_dsn) as conn:
        verifier = _build_text_verifier(
            tenant_id=tenant_a, account_id=conv_a["account_id"], thread_id=conv_a["thread_id"],
            conversation_id=conv_a["conversation_id"], session_id=conv_a["session_id"],
            actor_id=REHEARSAL_ACTOR, source_event_id=conv_a["source_event_id"],
            text="與首次收件內容不同的衝突探測", now="2026-12-01T00:20:00+00:00",
        )
        acks: list[str] = []
        result = receive_verified_text_inbound(
            conn, verifier=verifier, raw_event={"opaque": "rehearsal-conversation-conflict-probe"},
            resolver=_NoOpContinuationResolver(), inbox_event_id=str(uuid4()),
            processed_at="2026-12-01T00:20:00+00:00", acknowledge=lambda r: acks.append(r.outcome),
            event_id=str(uuid4()), canonical_projection=True,
        )
        assert result.receipt.outcome == "CONFLICT" and acks == []
        assert result.receipt.inbox_event_id == conv_a["inbox_event_id"]

    with psycopg.connect(**cfg["target_admin"]) as target_admin:
        quarantined = target_admin.execute(
            "SELECT processing_status FROM inbox_event WHERE tenant_id = %s AND id = %s",
            (tenant_a, conv_a["inbox_event_id"]),
        ).fetchone()
        assert quarantined == ("QUARANTINED",)
        assert target_admin.execute(
            "SELECT id::text FROM conversation_event WHERE tenant_id = %s AND thread_id = %s",
            (tenant_a, conv_a["thread_id"]),
        ).fetchall() == [(conv_a["event_id"],)]

        unaffected = target_admin.execute(
            "SELECT processing_status FROM inbox_event WHERE tenant_id = %s AND id = %s",
            (tenant_b, conv_b["inbox_event_id"]),
        ).fetchone()
        assert unaffected == ("PROCESSED",)
        assert target_admin.execute(
            "SELECT id::text FROM conversation_event WHERE tenant_id = %s AND thread_id = %s",
            (tenant_b, conv_b["thread_id"]),
        ).fetchall() == [(conv_b["event_id"],)]

    with capsys.disabled():
        print(json.dumps({
            "conversation_source_event_id": conv_a["source_event_id"],
            "tenant_a_event_id": conv_a["event_id"],
            "tenant_b_event_id": conv_b["event_id"],
            "conflict_quarantined_original": True,
            "tenant_b_unaffected": True,
        }), flush=True)


def _seeded_identity() -> dict[str, str]:
    """反例測試共用的合成還原身分，欄位形狀與 `_seed_conversation_inbound` 回傳值一致。"""
    return {
        "event_id": str(uuid4()), "thread_id": str(uuid4()), "session_id": str(uuid4()),
        "inbox_event_id": str(uuid4()), "account_id": CONVERSATION_ACCOUNT_ID,
        "source_event_id": CONVERSATION_SOURCE_EVENT_ID,
    }


def _baseline_restore_facts(seeded: dict[str, str]) -> dict[str, object]:
    """`_fetch_conversation_restore_facts` 在正常還原下應回傳的查核事實基準值。"""
    return {
        "event_row": (seeded["event_id"], seeded["thread_id"], seeded["session_id"],
                      seeded["inbox_event_id"], 1),
        "thread_event_count": 1,
        "inbox_row": (seeded["inbox_event_id"], seeded["account_id"], "PROCESSED"),
        "shared_identity_count": 1,
    }


def test_conversation_restore_identity_passes_on_normal_restore_facts(monkeypatch):
    """基準：`_verify_conversation_restore_identity` 在正常還原查核事實下不得拋出。"""
    seeded = _seeded_identity()
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: _baseline_restore_facts(seeded),
    )
    facts = _verify_conversation_restore_identity(
        object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a",
    )
    assert facts == _baseline_restore_facts(seeded)


def test_restored_conversation_event_missing_row_fails_projection_verification(monkeypatch):
    """反例 1／缺列：還原後查無對話主線事件列（主線筆數歸零），
    正式演練與反例共用的 `_verify_conversation_restore_identity` 入口必須以 `StartupError` 攔下，
    而非僅證明快照資料與基準不同。
    """
    seeded = _seeded_identity()
    facts = {**_baseline_restore_facts(seeded), "event_row": None, "thread_event_count": 0}
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="事件識別或序號不符"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_inbox_event_wrong_account_linkage_fails_projection_verification(monkeypatch):
    """反例 2／錯誤關聯：還原後 `inbox_event.connector_account_id` 錯接到另一帳號，
    `_verify_conversation_restore_identity` 必須以 `StartupError` 攔下，而非僅止於比較快照差異。
    """
    seeded = _seeded_identity()
    wrong_account = str(uuid4())
    facts = {
        **_baseline_restore_facts(seeded),
        "inbox_row": (seeded["inbox_event_id"], wrong_account, "PROCESSED"),
    }
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="收件帳號關聯或狀態不符"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_duplicate_canonical_event_fails_projection_verification(monkeypatch):
    """反例 3／重複 canonical event：同一對話主線還原後多出一筆事件（主線筆數為 2），
    `_verify_conversation_restore_identity` 必須以 `StartupError` 攔下。
    """
    seeded = _seeded_identity()
    facts = {**_baseline_restore_facts(seeded), "thread_event_count": 2}
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="主線事件筆數不為 1"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_conversation_replay_integrity_passes_on_normal_replay_facts(monkeypatch):
    """基準：`_verify_conversation_replay_integrity` 在正常重播查核事實下不得拋出。"""
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, thread_id: {"thread_event_count": 1, "outbox_count": 1},
    )
    facts = _verify_conversation_replay_integrity(
        object(), tenant_id="tenant_a", thread_id=str(uuid4()), label="tenant_a",
    )
    assert facts == {"thread_event_count": 1, "outbox_count": 1}


def test_restored_duplicate_reply_dispatch_fails_projection_verification(monkeypatch):
    """反例 4／重複派送：兩次重播後對話主線多出一筆回覆派送（`outbox_event` 筆數為 2），
    正式演練與反例共用的 `_verify_conversation_replay_integrity` 入口必須以 `StartupError` 攔下，
    證明重複派送不會被靜默放行。
    """
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, thread_id: {"thread_event_count": 1, "outbox_count": 2},
    )
    with pytest.raises(StartupError, match="新增了對話回覆派送事件"):
        _verify_conversation_replay_integrity(
            object(), tenant_id="tenant_a", thread_id=str(uuid4()), label="tenant_a",
        )
