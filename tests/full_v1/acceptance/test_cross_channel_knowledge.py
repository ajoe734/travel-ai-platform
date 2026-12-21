"""UCV-AT-010：文字／語音共用知識入口的離線合成驗收。

本檔刻意呼叫正式 ``knowledge.search``、``ServerRetrievalScope``、
``RagflowRetrievalConnector.retrieve`` 及 connector 的 citation projection；只有
RAGFlow HTTP transport 與其輸入資料是合成的。它不是實際 RAGFlow 服務驗收。
"""
from datetime import datetime

from connectors.mocks.account import MockAccount
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.services import Offer, SupplierMock
from connectors.ragflow import ServerRetrievalScope
from services.conversations.knowledge import KnowledgeAccess, search
from services.fulfillment.quote_availability import Product, Source, read_inventory, read_offer
from services.source_context.model import Question, resolve
from tests.full_v1.contracts.test_thread_scope import BINDING, LEASE, LINK, NOW
from tests.full_v1.source_context.test_ragflow_retrieval import (
    FakeMappingStore,
    FakeTransport,
    HASH_B_V1,
    TENANT_A,
    TENANT_B,
    _build_connector,
    _make_chunk,
    _make_mapping,
    _ok_response,
)


REQUEST = {"tool": "knowledge.search", "query": "入住政策是什麼？"}


def _for_tenant(value, tenant_id):
    if isinstance(value, dict):
        return {key: tenant_id if key == "tenant_id" else _for_tenant(item, tenant_id)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_for_tenant(item, tenant_id) for item in value]
    return value


def _access(mapping, *, channel, predicate="transfer", revoked=False):
    tenant_id = mapping.tenant_id
    link = _for_tenant(LINK, tenant_id)
    link.update(purpose="POLICY", revoked_at=NOW if revoked else None)
    return KnowledgeAccess(
        binding=dict(_for_tenant(BINDING, tenant_id), purpose="POLICY"),
        link=link,
        lease=_for_tenant(LEASE, tenant_id),
        store=mapping.store,
        channel=channel,
        visibility="traveler_visible",
        predicate=predicate,
        mappings=[mapping.to_dataset_mapping()],
        now=NOW,
    )


def _search(accesses, connector):
    iterator = iter(accesses)
    return search(
        REQUEST,
        tenant_id=accesses[0].binding["tenant_id"],
        environment="MOCK",
        current=lambda: next(iterator),
        scope_factory=ServerRetrievalScope,
        retrieve=connector.retrieve,
        allow_evidence=lambda _query, _result: True,
    )


def test_line_and_voice_keep_channel_scope_and_share_verified_source_version_and_citation():
    results = {}
    scopes = {}
    for channel in ("LINE", "VOICE"):
        mapping = _make_mapping(channel=channel)
        transport = FakeTransport(_ok_response([_make_chunk(mapping)]))
        connector = _build_connector(FakeMappingStore([[mapping], [mapping]]), transport)

        result = _search([_access(mapping, channel=channel)] * 2, connector)

        assert result["status"] == "FOUND"
        assert transport.call_count == 1
        assert transport.requests[0].body["dataset_ids"] == [mapping.dataset_id]
        citation = result["citations"][0]
        results[channel] = (
            citation["mapping"]["source"],
            citation["mapping"]["source_revision"],
            citation["mapping"]["source_hash"],
            citation["citation"],
        )
        scopes[channel] = connector._mapping_store.calls[0]
        assert citation["mapping"]["channel"] == channel
        metadata = {
            condition["name"]: condition["value"]
            for condition in transport.requests[0].body["metadata_condition"]["conditions"]
        }
        assert metadata == {
            "tenant_id": TENANT_A,
            "store_id": mapping.store["id"],
            "channel": channel,
            "purpose": "POLICY",
            "visibility": "traveler_visible",
        }

    assert results["LINE"] == results["VOICE"]
    assert scopes["LINE"].channel == "LINE"
    assert scopes["VOICE"].channel == "VOICE"


def test_cross_tenant_chunk_is_not_projected_as_a_citation():
    tenant_a = _make_mapping(channel="LINE")
    # 與 tenant A 不共用 dataset/document，避免 pre-read key conflict 蓋掉
    # RAGFlow 實際回傳跨租戶 chunk 後的 verify/projection 邊界。
    tenant_b = _make_mapping(
        tenant_id=TENANT_B,
        channel="LINE",
        dataset_id="ds-tenant-b",
        document="doc-b-secret",
        document_name="b-secret-policy.pdf",
        source_uri="https://docs.example.invalid/b/b-secret-policy.pdf",
        source_hash=HASH_B_V1,
    )
    chunk_a = _make_chunk(tenant_a, chunk_id="chunk-a", content="租戶 A 入住政策")
    chunk_b = _make_chunk(tenant_b, chunk_id="chunk-b-secret", content="其他商家的秘密政策")

    for chunks in ([chunk_b], [chunk_a, chunk_b]):
        transport = FakeTransport(_ok_response(chunks))
        connector = _build_connector(
            FakeMappingStore([[tenant_a, tenant_b], [tenant_a, tenant_b]]), transport
        )

        result = _search([_access(tenant_a, channel="LINE")] * 2, connector)

        assert result == {
            "schema_version": "1.1",
            "tenant_id": TENANT_A,
            "status": "UNKNOWN",
            "citations": [],
        }
        assert transport.call_count == 1
        assert transport.requests[0].body["dataset_ids"] == [tenant_a.dataset_id]
        assert "其他商家的秘密政策" not in str(result)


def test_revocation_during_query_removes_citations_without_a_second_retrieval():
    mapping = _make_mapping(channel="VOICE")
    transport = FakeTransport(_ok_response([_make_chunk(mapping)]))
    connector = _build_connector(FakeMappingStore([[mapping], [mapping]]), transport)
    revoked = _access(mapping, channel="VOICE", revoked=True)

    result = _search([_access(mapping, channel="VOICE"), revoked], connector)

    assert result == {"schema_version": "1.1", "tenant_id": TENANT_A, "status": "UNKNOWN", "citations": []}
    assert transport.call_count == 1


def test_timeout_returns_unknown_without_a_second_retrieval_attempt():
    mapping = _make_mapping(channel="LINE")
    transport = FakeTransport([TimeoutError("synthetic RAGFlow timeout")])
    connector = _build_connector(FakeMappingStore([[mapping], [mapping]]), transport)

    result = _search([_access(mapping, channel="LINE")] * 2, connector)

    assert result == {"schema_version": "1.1", "tenant_id": TENANT_A, "status": "UNKNOWN", "citations": []}
    assert transport.call_count == 1


def test_live_transaction_question_skips_retrieval_and_keeps_designated_source_route():
    mapping = _make_mapping(channel="LINE")
    transport = FakeTransport(_ok_response([_make_chunk(mapping)]))
    connector = _build_connector(FakeMappingStore([[mapping], [mapping]]), transport)

    result = _search([_access(mapping, channel="LINE", predicate="availability")] * 2, connector)

    assert result == {"schema_version": "1.1", "tenant_id": TENANT_A, "status": "UNKNOWN", "citations": []}
    assert transport.call_count == 0
    transaction_route = resolve(
        TENANT_A,
        Question(service="tea", channel="LINE", predicate="availability", purpose="guest_terms", at=datetime.fromisoformat(NOW.replace("Z", "+00:00"))),
        (),
    )
    assert transaction_route.state == "CHECK_DESIGNATED_SOURCE"

    price_source = Source(
        "10000000-0000-4000-8000-000000000001",
        "10000000-0000-4000-8000-000000000002",
        "latest-rate",
    )
    inventory_source = Source(
        "10000000-0000-4000-8000-000000000003",
        "10000000-0000-4000-8000-000000000004",
        "latest-session",
    )
    offer_connector = SupplierMock(
        MockAccount(TENANT_A, price_source.account_id, NOW),
        {"latest-rate": Offer(12_000, "TWD", "rate-v1", "2026-12-21T12:00:00Z")},
    )
    inventory_connector = ExperienceReservationMock(
        {"latest-session": 4},
        account=MockAccount(TENANT_A, inventory_source.account_id, NOW),
    )
    product = Product(
        "experience", price_source, inventory_source, "TWD", "iso4217-minor-unit-2", {"shared": []}
    )
    assert read_offer(offer_connector, TENANT_A, price_source, NOW).data["amount_minor"] == 12_000
    assert read_inventory(
        inventory_connector, TENANT_A, product, NOW, "2026-12-21T12:00:00Z"
    ).data["latest-session"]["capacity"] == 4
