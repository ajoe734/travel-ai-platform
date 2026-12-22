"""FV1-ACCEPT-CROSS：UCV-AT-012 跨租戶的渠道身分、Thread 與 dataset 全數拒絕，
以及 UCV-11 情境 10 在 LINE、VOICE 使用相同現行來源且不命中撤回或過期文件。

正式 PG16 與 app_role RLS。同一 actor 同時是兩店成員，核對的是交易範圍，不是缺少成員資格。
"""
import psycopg
import pytest

from db.repository import conversation_repository as threads, full_v1
from db.repository.full_v1 import thread_scope
from db.seeds import full_v1 as seed
from services.conversations.context import read_agent_events
from tests.db.full_v1_acceptance.cross_channel import append, message, open_channel
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import END, START, ref, stores, uid  # noqa: F401

SCOPED = ("conversation_thread", "thread_case", "channel_conversation", "channel_session", "session_grant",
          "reply_lease", "conversation_event", "dataset_mapping", "identity_link", "source_version")


def mapping(x, source, channel, effective_until=END):
    return dict(schema_version="1.1", tenant_id=x["store"], store=ref(x, x["store"]), channel=channel,
                purpose="FAQ", visibility="traveler_visible", source=source["source"], dataset_id="policy",
                document=source["external_ref"], source_revision=source["source_revision"], source_hash="b" * 64,
                approval=ref(x, uid()), approved_at=START, effective_from=START,
                effective_until=effective_until, revoked_at=None)


def publish(conn, x, *, channels, document, effective_until=END):
    """登錄一份已核准文件並映射到指定渠道，回傳 (來源, 版本識別)。"""
    version = uid()
    source = dict(seed.source(x), purpose="FAQ", external_ref=document, observed_at=START)
    full_v1.record_source(conn, source, version_id=version, revision=1, fragment_ref=document, confirmed=True)
    for channel in channels:
        thread_scope.map_dataset(conn, mapping(x, source, channel, effective_until), version_id=version, revision=1)
    return source, version


def datasets(conn, channel):
    return thread_scope.current_datasets(conn, channel=channel, purpose="FAQ", visibility="traveler_visible")


def test_cross_tenant_actor_reads_zero_identity_thread_and_dataset(conn, stores):
    """UCV-AT-012：south 交易讀不到、也不能引用 north 的渠道身分、主線、訊息與文件。"""
    actor, north, south = stores

    def rows(table):
        return conn.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s", (north["store"],)).fetchone()[0]

    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        seed.itinerary(conn, north)
        lease, _ = start(conn, north)
        line, account, link = open_channel(conn, north, lease, "LINE", uid())
        secret = message(north, line, 1)
        assert append(conn, line, account, secret) == "CREATED"
        source, version = publish(conn, north, channels=["LINE"], document="north-policy")
        # 外租戶參照先被範圍檢查拒絕，偽裝成本租戶參照的外店識別再由店家檢查拒絕。
        for store, reason in ((ref(south, south["store"]), "tenant_id"), (ref(north, south["store"]), "store")):
            with pytest.raises(ValueError, match=reason):
                thread_scope.map_dataset(conn, dict(mapping(north, source, "LINE"), store=store),
                                         version_id=version, revision=1)
        assert [row.event for row in read_agent_events(conn, line)] == [secret]
        assert [row["document"] for row in datasets(conn, "LINE")] == ["north-policy"]
        # 對照：每張表在 north 都有資料，south 的 0 筆不是因為沒有寫入。
        assert all(rows(table) > 0 for table in SCOPED)

    with full_v1.store_transaction(conn, tenant_id=south["store"], actor_id=actor):
        assert {table: rows(table) for table in SCOPED} == dict.fromkeys(SCOPED, 0)
        assert threads.replay(
            conn, thread_id=lease["thread"]["id"], case_id=north["case"], session_id=line["session"]["id"],
            subject_id=line["subject"]["id"], channel_identity_id=line["channel_identity"]["id"],
            resource_id=north["order"], purpose="BOOK") == []
        assert datasets(conn, "LINE") == []
        for attempt in (lambda: read_agent_events(conn, line),
                        lambda: thread_scope.issue_grant(conn, link, session_id=line["session"]["id"]),
                        lambda: thread_scope.map_dataset(conn, mapping(north, source, "LINE"),
                                                         version_id=version, revision=1)):
            with pytest.raises((PermissionError, ValueError)):
                attempt()
        # 以 south 名義引用 north 的帳號與案件，由複合外鍵拒絕。
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            threads.register_session(conn, thread_id=uid(), conversation_id=uid(), session_id=uid(),
                                     account_id=account, channel="LINE", external_ref="probe",
                                     provider_ref="probe", case_ids=[north["case"]])
        assert conn.execute("SELECT count(*) FROM conversation_thread").fetchone() == (0,)
    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        assert [row.event for row in read_agent_events(conn, line)] == [secret]


def test_expired_and_withdrawn_documents_are_absent_from_both_channels(conn, stores):
    """UCV-11 情境 10：撤回立即對兩渠道生效，過期文件從未命中，留存者的來源與版本相同。"""
    actor, x, _ = stores
    both = ("LINE", "VOICE")
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        seed.itinerary(conn, x)
        publish(conn, x, channels=both, document="current")
        publish(conn, x, channels=both, document="expired", effective_until="2020-06-01T00:00:00Z")
        withdrawn, version = publish(conn, x, channels=both, document="withdrawn")
        for channel in both:
            assert {row["document"] for row in datasets(conn, channel)} == {"current", "withdrawn"}
        full_v1.record_source(conn, dict(withdrawn, usage="HISTORICAL_ONLY"), version_id=version, revision=2,
                              fragment_ref="withdrawn", confirmed=True)
        line, voice = ([{key: row[key] for key in ("source", "source_revision", "source_hash", "document")}
                        for row in datasets(conn, channel)] for channel in both)
        assert line == voice
        assert [row["document"] for row in line] == ["current"]
