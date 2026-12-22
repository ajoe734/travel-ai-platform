"""FV1-RECOVERY-CANARY-DEV-17：隔離備份還原後對話收件投影的全欄位完整性與重播深度驗證。

主演練（test_restore_rehearsal.py 的 test_full_backup_restore_and_restart_reconciliation_rehearsal）
已在同一次 pg_dump / pg_restore 內，以正式 services.conversations.ingress.receive_verified_text_inbound
入口為兩租戶各自同一主線建立兩筆不同內容的對話收件（共用帳號，兩租戶共用同一組來源識別碼），
核對還原後逐筆完整身分、兩種序號與內容摘要，並以新連線對每則訊息的來源事件各重播兩次驗證冪等。

本檔不另建備援演練，沿用同一隔離雙庫與 `_launch` 重跑一次同一支 scripts/full_v1_recovery.py，
補強主演練未逐一核對的部分：
1. source_account、conversation_thread、channel_conversation、channel_session、conversation_event、
   inbox_event、outbox_event 全欄位（含兩筆訊息的 envelope、raw_payload、raw_hash、派送簿記欄位
   dispatch_attempts/published_at）在來源與還原後完全一致。
2. 還原後以新連線對主線第一則訊息的來源識別碼送出內容不同的重播，確認耐久 inbox 以 CONFLICT
   隔離原事件，不建立新的 canonical event，主線第二則訊息與租戶 B 的對照對話皆不受影響。

以下反例直接呼叫 `scripts.full_v1_recovery` 正式演練（`run_rehearsal` 的 `step_verify_conversation`）
沿用的 `_verify_conversation_restore_identity` 與 `_verify_conversation_replay_integrity` 這兩個共用
查核入口本身，以查核輸入（monkeypatch 置換底層 `_fetch_conversation_restore_facts` /
`_fetch_conversation_replay_facts`）模擬還原或重播資料各缺陷維度（缺列、錯誤關聯、重複事件、
歷史換序、內容竄改、room/session 實際綁定被改值、派送狀態（dispatch_attempts/published_at）
在同 id 下被改變、重播後事件缺列／換序／同 id 下內容或序號被竄改、outbox 等量替換），
斷言正式 `StartupError` 與對應原因，且正常資料仍保持通過；不停用任何資料庫觸發器，
也不僅止於比較快照差異。兩個查核入口共用同一組全欄位事實核對
（`_require_conversation_identity_facts`），使重播後的核對深度與還原後相同，
而非只比對事件與 outbox 的 id 集合。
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
    CONVERSATION_SOURCE_EVENT_ID_2,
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
_OUTBOX_COLUMNS = (
    "tenant_id::text", "id::text", "aggregate_type", "aggregate_id::text", "sequence", "event_type",
    "dispatch_attempts", "published_at",
)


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

    # 1. 來源與還原後，對話收件投影涉及的六張表（含兩筆訊息）全欄位完全一致。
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

            assert len(seeded["messages"]) == 2
            for position, message in enumerate(seeded["messages"], start=1):
                source_event = _fetch_one(source_admin, "conversation_event", _EVENT_COLUMNS, tenant_id, message["event_id"])
                target_event = _fetch_one(target_admin, "conversation_event", _EVENT_COLUMNS, tenant_id, message["event_id"])
                assert source_event == target_event
                assert source_event[2:6] == (
                    seeded["thread_id"], seeded["conversation_id"], seeded["account_id"], message["inbox_event_id"],
                )
                assert source_event[7] == seeded["session_id"]
                assert source_event[8:10] == (position, position)
                assert source_event[10] == "INBOUND_MESSAGE"
                envelope = source_event[6]
                assert envelope["source_event_id"] == message["source_event_id"]
                assert envelope["content_hash"] == message["content_hash"]

                source_inbox = _fetch_one(source_admin, "inbox_event", _INBOX_COLUMNS, tenant_id, message["inbox_event_id"])
                target_inbox = _fetch_one(target_admin, "inbox_event", _INBOX_COLUMNS, tenant_id, message["inbox_event_id"])
                assert source_inbox == target_inbox
                assert source_inbox[2:6] == (seeded["account_id"], "MOCK", CONVERSATION_PRODUCER, message["source_event_id"])
                assert source_inbox[8] == "PROCESSED"

                # 回覆派送事件與主線事件共用同一個 id（project_inbound_event 呼叫
                # append_outbox_event 時 event_id=durable["event_id"]）；此合成演練從未啟動
                # 真正的外部派送 worker，故來源與還原後皆須維持 dispatch_attempts=0、
                # published_at IS NULL，逐欄核對而非只核對 id 是否存在。
                source_outbox = _fetch_one(source_admin, "outbox_event", _OUTBOX_COLUMNS, tenant_id, message["event_id"])
                target_outbox = _fetch_one(target_admin, "outbox_event", _OUTBOX_COLUMNS, tenant_id, message["event_id"])
                assert source_outbox == target_outbox
                assert source_outbox[2:6] == ("ConversationThread", seeded["thread_id"], position, "INBOUND_MESSAGE")
                assert source_outbox[6:8] == (0, None)

    # 2. 跨租戶共用帳號與相同來源識別碼集合不可互相查見；兩租戶主線、事件身分與內容摘要各自不同。
    assert conv_a["account_id"] == conv_b["account_id"] == CONVERSATION_ACCOUNT_ID
    expected_source_event_ids = [CONVERSATION_SOURCE_EVENT_ID, CONVERSATION_SOURCE_EVENT_ID_2]
    assert [m["source_event_id"] for m in conv_a["messages"]] == expected_source_event_ids
    assert [m["source_event_id"] for m in conv_b["messages"]] == expected_source_event_ids
    assert conv_a["thread_id"] != conv_b["thread_id"]
    for msg_a, msg_b in zip(conv_a["messages"], conv_b["messages"]):
        assert msg_a["event_id"] != msg_b["event_id"]
        assert msg_a["inbox_event_id"] != msg_b["inbox_event_id"]
        assert msg_a["content_hash"] != msg_b["content_hash"]
    assert conv_a["messages"][0]["content_hash"] != conv_a["messages"][1]["content_hash"]

    # 3. 還原後以新連線對主線第一則訊息的來源識別碼送出內容不同的重播：耐久 inbox 以 CONFLICT
    #    隔離原事件，不建立新的 canonical event，主線第二則訊息與租戶 B 的對照對話皆不受影響。
    first_message = conv_a["messages"][0]
    target_app_dsn = make_conninfo(**cfg["target_app"])
    with db.connect(target_app_dsn) as conn:
        verifier = _build_text_verifier(
            tenant_id=tenant_a, account_id=conv_a["account_id"], thread_id=conv_a["thread_id"],
            conversation_id=conv_a["conversation_id"], session_id=conv_a["session_id"],
            actor_id=REHEARSAL_ACTOR, source_event_id=first_message["source_event_id"],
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
        assert result.receipt.inbox_event_id == first_message["inbox_event_id"]

    with psycopg.connect(**cfg["target_admin"]) as target_admin:
        quarantined = target_admin.execute(
            "SELECT processing_status FROM inbox_event WHERE tenant_id = %s AND id = %s",
            (tenant_a, first_message["inbox_event_id"]),
        ).fetchone()
        assert quarantined == ("QUARANTINED",)
        assert target_admin.execute(
            "SELECT id::text FROM conversation_event WHERE tenant_id = %s AND thread_id = %s ORDER BY sequence",
            (tenant_a, conv_a["thread_id"]),
        ).fetchall() == [(m["event_id"],) for m in conv_a["messages"]]

        unaffected = target_admin.execute(
            "SELECT processing_status FROM inbox_event WHERE tenant_id = %s AND id = %s",
            (tenant_b, conv_b["messages"][0]["inbox_event_id"]),
        ).fetchone()
        assert unaffected == ("PROCESSED",)
        assert target_admin.execute(
            "SELECT id::text FROM conversation_event WHERE tenant_id = %s AND thread_id = %s ORDER BY sequence",
            (tenant_b, conv_b["thread_id"]),
        ).fetchall() == [(m["event_id"],) for m in conv_b["messages"]]

    with capsys.disabled():
        print(json.dumps({
            "conversation_source_event_ids": [m["source_event_id"] for m in conv_a["messages"]],
            "tenant_a_event_ids": [m["event_id"] for m in conv_a["messages"]],
            "tenant_b_event_ids": [m["event_id"] for m in conv_b["messages"]],
            "conflict_quarantined_original": True,
            "tenant_b_unaffected": True,
        }), flush=True)


def _seeded_identity() -> dict[str, object]:
    """反例測試共用的合成還原身分，欄位形狀與 `_seed_conversation_inbound` 回傳值一致（同主線兩筆訊息）。"""
    return {
        "thread_id": str(uuid4()), "conversation_id": str(uuid4()), "session_id": str(uuid4()),
        "account_id": CONVERSATION_ACCOUNT_ID,
        "messages": [
            {
                "event_id": str(uuid4()), "inbox_event_id": str(uuid4()),
                "source_event_id": CONVERSATION_SOURCE_EVENT_ID, "content_hash": "1" * 64,
            },
            {
                "event_id": str(uuid4()), "inbox_event_id": str(uuid4()),
                "source_event_id": CONVERSATION_SOURCE_EVENT_ID_2, "content_hash": "2" * 64,
            },
        ],
    }


def _baseline_restore_facts(seeded: dict[str, object]) -> dict[str, object]:
    """`_fetch_conversation_restore_facts` 在正常還原下應回傳的查核事實基準值。"""
    event_rows = [
        (message["event_id"], seeded["thread_id"], seeded["session_id"], message["inbox_event_id"],
         seeded["account_id"], position, position, message["content_hash"])
        for position, message in enumerate(seeded["messages"], start=1)
    ]
    inbox_rows = [
        (message["inbox_event_id"], seeded["account_id"], "PROCESSED", message["source_event_id"])
        for message in seeded["messages"]
    ]
    shared_identity_counts = {message["source_event_id"]: 1 for message in seeded["messages"]}
    room = (seeded["thread_id"], seeded["account_id"], "WEB", seeded["conversation_id"])
    session = (
        seeded["thread_id"], seeded["conversation_id"], seeded["account_id"], "WEB",
        seeded["session_id"], "ACTIVE",
    )
    outbox_dispatch = {message["event_id"]: (0, None) for message in seeded["messages"]}
    return {
        "event_rows": event_rows, "inbox_rows": inbox_rows, "shared_identity_counts": shared_identity_counts,
        "room": room, "session": session, "outbox_dispatch": outbox_dispatch,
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
    """反例／缺列：還原後查無主線第二則事件列（主線筆數少於種子訊息數），
    正式演練與反例共用的 `_verify_conversation_restore_identity` 入口必須以 `StartupError` 攔下，
    而非僅證明快照資料與基準不同。
    """
    seeded = _seeded_identity()
    facts = _baseline_restore_facts(seeded)
    facts["event_rows"] = facts["event_rows"][:1]
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="主線事件筆數不符"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_inbox_event_wrong_account_linkage_fails_projection_verification(monkeypatch):
    """反例／錯誤關聯：還原後其中一則 `inbox_event.connector_account_id` 錯接到另一帳號，
    `_verify_conversation_restore_identity` 必須以 `StartupError` 攔下，而非僅止於比較快照差異。
    """
    seeded = _seeded_identity()
    facts = _baseline_restore_facts(seeded)
    wrong_account = str(uuid4())
    first = facts["inbox_rows"][0]
    facts["inbox_rows"] = [(first[0], wrong_account, first[2], first[3]), facts["inbox_rows"][1]]
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="收件帳號關聯或狀態不符"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_duplicate_canonical_event_fails_projection_verification(monkeypatch):
    """反例／重複事件：同一對話主線還原後多出一筆事件（主線筆數多於種子訊息數），
    `_verify_conversation_restore_identity` 必須以 `StartupError` 攔下。
    """
    seeded = _seeded_identity()
    facts = _baseline_restore_facts(seeded)
    facts["event_rows"] = facts["event_rows"] + [facts["event_rows"][0]]
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="主線事件筆數不符"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_reordered_conversation_history_fails_projection_verification(monkeypatch):
    """反例／歷史換序：還原後主線事件筆數不變，但依 sequence 排序出的順序被對調，
    `_verify_conversation_restore_identity` 必須以 `StartupError` 攔下，而非僅比對筆數。
    """
    seeded = _seeded_identity()
    facts = _baseline_restore_facts(seeded)
    facts["event_rows"] = [facts["event_rows"][1], facts["event_rows"][0]]
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="事件識別、序號或內容摘要不符"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_tampered_conversation_content_fails_projection_verification(monkeypatch):
    """反例／內容竄改：還原後主線事件身分、序號與筆數皆正常，但其中一則的內容摘要
    （envelope 的 content_hash）與原收件不符，`_verify_conversation_restore_identity`
    必須以 `StartupError` 攔下，證明只比身分與筆數不足以查出內容被竄改。
    """
    seeded = _seeded_identity()
    facts = _baseline_restore_facts(seeded)
    first = facts["event_rows"][0]
    facts["event_rows"] = [first[:-1] + ("f" * 64,), facts["event_rows"][1]]
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="事件識別、序號或內容摘要不符"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_tampered_room_binding_fails_projection_verification(monkeypatch):
    """反例／房間綁定竄改：還原後 `channel_conversation` 的 id 未變，但 `external_ref`
    這個實際外部房間識別碼被改值，`_verify_conversation_restore_identity` 必須以
    `StartupError` 攔下，證明只核對 id 不足以查出同 id 下綁定被改值。
    """
    seeded = _seeded_identity()
    facts = _baseline_restore_facts(seeded)
    facts["room"] = facts["room"][:-1] + ("tampered-external-ref",)
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="對話房間綁定"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_tampered_session_binding_fails_projection_verification(monkeypatch):
    """反例／連線綁定竄改：還原後 `channel_session` 的 id 未變，但 `provider_ref`
    這個實際外部連線識別碼被改值，`_verify_conversation_restore_identity` 必須以
    `StartupError` 攔下，證明只核對 id 不足以查出同 id 下綁定被改值。
    """
    seeded = _seeded_identity()
    facts = _baseline_restore_facts(seeded)
    facts["session"] = facts["session"][:-2] + ("tampered-provider-ref", "ACTIVE")
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="對話連線綁定"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_dispatch_state_changed_fails_projection_verification(monkeypatch):
    """反例／派送狀態改變：還原後主線事件身分、序號與內容摘要皆正常，但其中一則對應的
    `outbox_event` 的 `dispatch_attempts`／`published_at` 已從未派送（`0`、`NULL`）變動
    （例如曾被 `mark_outbox_published` 寫入），同一 id 不會改變 outbox id 集合，
    `_verify_conversation_restore_identity` 必須以 `StartupError` 攔下，而非僅核對 id 是否存在。
    """
    seeded = _seeded_identity()
    facts = _baseline_restore_facts(seeded)
    changed_event_id = seeded["messages"][0]["event_id"]
    facts["outbox_dispatch"] = {**facts["outbox_dispatch"], changed_event_id: (1, "2026-12-01T00:00:00+00:00")}
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_restore_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="對話回覆派送狀態已變動"):
        _verify_conversation_restore_identity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def _baseline_replay_facts(seeded: dict[str, object]) -> dict[str, object]:
    """`_fetch_conversation_replay_facts` 在正常重播下應回傳的查核事實基準值：
    與還原查核共用同一組全欄位事實，額外附上 outbox 身分集合。
    """
    event_ids = [message["event_id"] for message in seeded["messages"]]
    return {**_baseline_restore_facts(seeded), "outbox_ids": set(event_ids)}


def test_conversation_replay_integrity_passes_on_normal_replay_facts(monkeypatch):
    """基準：`_verify_conversation_replay_integrity` 在正常重播查核事實下不得拋出。"""
    seeded = _seeded_identity()
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, seeded: _baseline_replay_facts(seeded),
    )
    facts = _verify_conversation_replay_integrity(
        object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a",
    )
    assert facts == _baseline_replay_facts(seeded)


def test_restored_missing_replay_event_fails_projection_verification(monkeypatch):
    """反例／重播後缺列：兩次重播後主線事件身分序列少了一筆，
    `_verify_conversation_replay_integrity` 必須以 `StartupError` 攔下。
    """
    seeded = _seeded_identity()
    facts = _baseline_replay_facts(seeded)
    facts["event_rows"] = facts["event_rows"][:1]
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="對話主線事件筆數不符"):
        _verify_conversation_replay_integrity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_reordered_replay_events_fails_projection_verification(monkeypatch):
    """反例／重播後換序：兩次重播後主線事件身分序列筆數不變，但依 sequence 排序出的
    順序被對調，`_verify_conversation_replay_integrity` 必須以 `StartupError` 攔下，
    而非僅比對筆數。
    """
    seeded = _seeded_identity()
    facts = _baseline_replay_facts(seeded)
    facts["event_rows"] = list(reversed(facts["event_rows"]))
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="事件識別、序號或內容摘要不符"):
        _verify_conversation_replay_integrity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_replay_tampered_content_with_same_event_id_fails_projection_verification(monkeypatch):
    """反例／重播後同 id 內容竄改：兩次重播後主線事件的 id、序號與筆數皆正常，但其中
    一則的內容摘要（envelope 的 content_hash）與原收件不符。這是 Codex 退修指出的落漏：
    舊版 `_fetch_conversation_replay_facts` 只取排序後的事件 id 清單，同 id 下內容被
    改值不會被讀到，`_verify_conversation_replay_integrity` 必須以 `StartupError` 攔下。
    """
    seeded = _seeded_identity()
    facts = _baseline_replay_facts(seeded)
    first = facts["event_rows"][0]
    facts["event_rows"] = [first[:-1] + ("f" * 64,), facts["event_rows"][1]]
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="事件識別、序號或內容摘要不符"):
        _verify_conversation_replay_integrity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_replay_tampered_channel_sequence_with_same_event_id_fails_projection_verification(monkeypatch):
    """反例／重播後同 id 序號竄改：兩次重播後主線事件的 id、內容摘要與筆數皆正常，但其中
    一則的 `channel_sequence`（對外顯示序號）被改成另一個值。舊版查核只取事件 id 清單，
    同 id 下序號被改值不會被讀到，`_verify_conversation_replay_integrity` 必須以
    `StartupError` 攔下。
    """
    seeded = _seeded_identity()
    facts = _baseline_replay_facts(seeded)
    first = facts["event_rows"][0]
    facts["event_rows"] = [first[:6] + (99, first[7]), facts["event_rows"][1]]
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="事件識別、序號或內容摘要不符"):
        _verify_conversation_replay_integrity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_replay_tampered_room_binding_with_same_id_fails_projection_verification(monkeypatch):
    """反例／重播後同 id 房間綁定竄改：`channel_conversation` 的 id 未變，但 `external_ref`
    被改值。這是 Codex 退修指出的落漏：舊版重播查核完全不讀 room/session 綁定，
    `_verify_conversation_replay_integrity` 必須以 `StartupError` 攔下。
    """
    seeded = _seeded_identity()
    facts = _baseline_replay_facts(seeded)
    facts["room"] = facts["room"][:-1] + ("tampered-external-ref",)
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="對話房間綁定"):
        _verify_conversation_replay_integrity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_duplicate_reply_dispatch_fails_projection_verification(monkeypatch):
    """反例／重複派送：兩次重播後對話主線多出一筆回覆派送身分（`outbox` 身分集合筆數變多），
    正式演練與反例共用的 `_verify_conversation_replay_integrity` 入口必須以 `StartupError` 攔下，
    證明重複派送不會被靜默放行。
    """
    seeded = _seeded_identity()
    facts = _baseline_replay_facts(seeded)
    facts["outbox_ids"] = facts["outbox_ids"] | {str(uuid4())}
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="新增、遺漏或替換"):
        _verify_conversation_replay_integrity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_outbox_identity_substituted_fails_projection_verification(monkeypatch):
    """反例／等量替換 outbox：兩次重播後 outbox 身分集合筆數與原本相同，但其中一筆身分
    被替換成另一個識別碼，`_verify_conversation_replay_integrity` 必須以 `StartupError`
    攔下，證明只比筆數不足以查出同數量下的身分被置換。
    """
    seeded = _seeded_identity()
    facts = _baseline_replay_facts(seeded)
    kept = next(iter(facts["outbox_ids"]))
    assert len(facts["outbox_ids"]) == 2
    facts["outbox_ids"] = {kept, str(uuid4())}
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="新增、遺漏或替換"):
        _verify_conversation_replay_integrity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")


def test_restored_replay_dispatch_state_changed_fails_projection_verification(monkeypatch):
    """反例／重播後派送狀態改變：兩次重播後 outbox 身分集合與主線事件身分序列皆正常，
    但其中一則事件對應的 `outbox_event` 的 `dispatch_attempts`／`published_at` 已從未派送
    變動。這是 Codex 退修指出的落漏：舊版重播查核只取排序後事件 id 與 outbox id 集合，
    同一 id 下的派送簿記欄位被改動（例如同一事件被 `mark_outbox_published` 寫入兩次）不會
    改變任何 id 集合，`_verify_conversation_replay_integrity` 必須以 `StartupError` 攔下。
    """
    seeded = _seeded_identity()
    facts = _baseline_replay_facts(seeded)
    changed_event_id = seeded["messages"][1]["event_id"]
    facts["outbox_dispatch"] = {**facts["outbox_dispatch"], changed_event_id: (2, "2026-12-01T00:10:00+00:00")}
    monkeypatch.setattr(
        full_v1_recovery, "_fetch_conversation_replay_facts",
        lambda conn, *, tenant_id, seeded: facts,
    )
    with pytest.raises(StartupError, match="對話回覆派送狀態已變動"):
        _verify_conversation_replay_integrity(object(), tenant_id="tenant_a", seeded=seeded, label="tenant_a")
