"""FV1-ACCEPT-CROSS：UCV-AT-012 tenant A 嘗試讀取 tenant B 的 thread／dataset，須全部拒絕。

既有測試分別核對過 Thread 複製（tests/db/full_v1_schema/test_thread.py 的
test_membership_boundary_and_foreign_account）與 DatasetMapping 寫入時的租戶核對
（test_lease_delivery_and_mapping 的 map_dataset "store" 檢查），但沒有單一測試同時
核對同一個越權 actor 對 ConversationThread 與 DatasetMapping 兩者皆為 0 洩漏。本檔把
兩者放進同一筆越權嘗試，並補上 DatasetMapping 的查詢面（current_datasets）而非只檢查
寫入面。
"""
import pytest
import psycopg

from db.repository import conversation_repository as threads
from db.repository import full_v1
from db.repository.full_v1 import thread_scope
from db.seeds import full_v1 as seed
from tests.db.full_v1_schema.test_thread import ref, room, stores, uid  # noqa: F401


def test_cross_tenant_actor_reads_zero_thread_and_dataset_rows(conn, stores):
    actor, north, south = stores
    scope = dict(channel="LINE", purpose="FAQ", visibility="traveler_visible")

    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        seed.itinerary(conn, north)
        thread_id = uid()
        _sid, account, _room = room(conn, north, "LINE", thread_id, [north["case"]])

        version = uid()
        source = dict(seed.source(north), purpose=scope["purpose"], observed_at="2026-12-16T00:00:00Z")
        full_v1.record_source(conn, source, version_id=version, revision=1, fragment_ref="doc", confirmed=True)
        mapping = dict(schema_version="1.1", tenant_id=north["store"], **scope,
                      store=ref(north, north["store"]), source=source["source"], dataset_id="fixture",
                      document="doc", source_revision="etag-1", source_hash="b" * 64,
                      approval=ref(north, uid()), approved_at="2026-12-16T00:00:00Z",
                      effective_from="2026-12-16T00:00:00Z", effective_until="2099-01-01T00:00:00Z",
                      revoked_at=None)
        thread_scope.map_dataset(conn, mapping, version_id=version, revision=1)
        assert thread_scope.current_datasets(conn, **scope)[0]["source"] == source["source"]

        # tenant A 寫入時嘗試把 DatasetMapping 的 store 指向 tenant B：必須拒絕，不建立跨租戶映射。
        with pytest.raises(ValueError, match="store"):
            thread_scope.map_dataset(conn, dict(mapping, store=ref(south, south["store"])),
                                     version_id=version, revision=1)

    # 同一個 actor 改在 tenant B（south）的交易範圍內嘗試讀取 tenant A 的資料：
    # ConversationThread 與 DatasetMapping 都必須是 0 筆，不得洩漏任何內容。
    with full_v1.store_transaction(conn, tenant_id=south["store"], actor_id=actor):
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            threads.register_session(conn, thread_id=uid(), conversation_id=uid(), session_id=uid(),
                                     account_id=account, channel="LINE", external_ref="leak-attempt",
                                     provider_ref="leak-attempt", case_ids=[north["case"]])
        assert not conn.execute(
            "SELECT 1 FROM conversation_thread WHERE tenant_id=%s AND id=%s",
            (north["store"], thread_id)).fetchall()
        # DatasetMapping 查詢面：south 的交易範圍內查同一 channel/purpose/visibility，
        # 必須看不到 north 剛建立的那筆映射（current_datasets 以 scope(conn) 的租戶過濾）。
        assert thread_scope.current_datasets(conn, **scope) == []
