"""UCV-AT-010：文字／語音共用知識入口的離線合成驗收。

本檔刻意呼叫正式 ``knowledge.search``、``ServerRetrievalScope``、
``RagflowRetrievalConnector.retrieve`` 及 connector 的 citation projection；只有
RAGFlow HTTP transport 與其輸入資料是合成的。它不是實際 RAGFlow 服務驗收。
"""
from contextlib import nullcontext
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.services import Offer, SupplierMock
from connectors.ragflow import ServerRetrievalScope
from services.application import threads
from services.application.http import Application, AuthenticatedContext, StaticSessionResolver
from services.application.thread_channels import KnowledgeRoute
from services.conversations import agent, knowledge
from services.conversations.knowledge import KnowledgeAccess, search
from services.fulfillment.quote_availability import Product, Source, read_inventory, read_offer
from services.source_context.evidence_judge import EvidenceJudge
from services.source_context.knowledge import EvidenceVerdict
from services.source_context.model import Question, resolve
from tests.full_v1.application.test_http_entrypoint import call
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


def judged(status, *supports):
    """取代內容判定。supports 為本輪片段序號，從 1 起算。"""
    return lambda _query, _result, *, deadline=None: EvidenceVerdict(status, supports)


def accept_all(_query, result, *, deadline=None):
    return EvidenceVerdict("FOUND", tuple(range(1, len(result["citations"]) + 1)))


def judge_output(status, supports, texts):
    """正式判定器輸出格式的合成回應，會推導出指定的判定。每一筆片段都要核對，事實取自該片段。"""
    listed = supports or ([1] if status == "UNKNOWN" else [])  # 沒有任何答案就是 NO_ANSWER
    return dict(reviews={str(n): dict(fact=text, answer="合成答案") if n in listed else dict(fact="", answer="")
                         for n, text in enumerate(texts, 1)},
                agreement=dict(CONFLICT="CONTRADICTORY", UNKNOWN="UNSURE").get(status, "COMPATIBLE"))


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
        judge_evidence=accept_all,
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


def _voice_result(access, connector, judge):
    context = dict(binding=access.binding)
    tools = knowledge.read_tools(current=lambda: (context, access.now), quote_request=None,
                                 knowledge_access=lambda: access, connector=connector, judge_evidence=judge)
    return tools(context, REQUEST)["result"]


def _text_turn(monkeypatch, access, connector, judge):
    """走正式 HTTP、run_turn 與 ReadTools。授權快照、登入與主線寫入為替身，回傳 HTTP 結果與寫入內容。"""
    b, written = access.binding, []
    user = AuthenticatedContext(b["tenant_id"], dict(actor_kind="EMPLOYEE", actor_id="synthetic"),
                                "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    ctx = SimpleNamespace(tenant=user.tenant_id, actor="synthetic", conn=object())

    def append(_ctx, *, turn, event, **_):
        written.append((event["event_id"], turn["result"]["citations"]))
        return "CREATED"

    monkeypatch.setattr(threads.full_v1, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(threads.repository, "scope", lambda conn: (user.tenant_id, "MOCK"))
    monkeypatch.setattr(agent, "_snapshot", lambda conn, read: (
        read(conn), dict(binding=b), SimpleNamespace(now=access.now)))
    monkeypatch.setattr(knowledge, "session_access", lambda *a, **kw: access)
    monkeypatch.setattr(knowledge, "append_response", append)
    source = SimpleNamespace(retrieve=connector.retrieve, selected=None,
                             session=SimpleNamespace(command=lambda selected: nullcontext(ctx)))
    route = dict(read=lambda conn: agent.View(b, [], [], []), model=lambda _: REQUEST, holder="test",
                 knowledge=KnowledgeRoute(source, "transfer", judge, lambda ctx, turn: dict(event_id="answer")))
    runtime = threads.ThreadRuntime(lambda: nullcontext(object()), lambda *_: True, "MOCK", turns=lambda *_: route)
    app = Application(sessions=StaticSessionResolver({"merchant": user}), workbench=None, threads=runtime)
    status, body, _ = call(app, "POST", f"/v1/threads/{b['thread']['id']}/turn",
                           body=dict(session_id=b["session"]["id"]))
    assert status == 200
    return body, written


@pytest.mark.parametrize("verdict,kept", [
    (("FOUND", 2), ["入住時間為下午三點。"]), (("NO_ANSWER",), []), (("CONFLICT", 1, 2), []), (("UNKNOWN",), [])])
def test_text_and_voice_report_the_same_verdict(monkeypatch, verdict, kept):
    """片段都已通過來源核對，結論仍取決於整組片段能否回答問題。"""
    results = {}
    for channel in ("LINE", "VOICE"):
        mapping = _make_mapping(channel=channel)
        chunks = [_make_chunk(mapping, chunk_id=f"c-{i}", content=text)
                  for i, text in enumerate(("停車場在地下一樓。", "入住時間為下午三點。"))]
        connector = _build_connector(FakeMappingStore([[mapping]]), FakeTransport(_ok_response(chunks)))
        args = _access(mapping, channel=channel), connector, judged(*verdict)
        if channel == "VOICE":
            result = _voice_result(*args)
            results[channel] = result["status"], [c["chunk"] for c in result["citations"]]
            continue
        body, written = _text_turn(monkeypatch, *args)
        # 沒有答案時不寫入 AI_RESPONSE。
        assert len(written) == (body["status"] == "FOUND")
        assert body == (dict(status="FOUND", event_id="answer") if written
                        else dict(status=body["status"], tool="knowledge.search"))
        results[channel] = body["status"], [c["chunk"] for _, items in written for c in items]
    assert results == dict.fromkeys(("LINE", "VOICE"), (verdict[0], kept))


@pytest.mark.parametrize("texts,status,listed", [
    (("停車場在地下一樓。", "入住時間為下午三點。"), "FOUND", [2]),
    (("停車場在地下一樓。", "早餐於一樓供應。"), "NO_ANSWER", []),
    (("入住時間為下午三點。", "入住時間為下午五點。"), "CONFLICT", [1, 2]),
    # 中文問題對英文片段，以及兩種語言的片段互相矛盾。
    (("Parking is on level B1.", "Check-in starts at 3 pm."), "FOUND", [2]),
    (("入住時間為下午三點。", "Check-in starts at 5 pm."), "CONFLICT", [1, 2]),
    (("停車場在地下一樓。", "入住時間另行通知。"), "UNKNOWN", []),
])
def test_text_and_voice_share_the_formal_judge(monkeypatch, texts, status, listed):
    _check_formal_judge(monkeypatch, texts, judge_output(status, listed, texts), status,
                        listed if status == "FOUND" else [])


@pytest.mark.parametrize("status,listed", [("FOUND", [1]), ("CONFLICT", [1, 2])])
def test_text_and_voice_reject_a_fact_the_passage_does_not_state(monkeypatch, status, listed):
    """片段只有停車與早餐，模型卻回報入住時間。兩個渠道都不得回答，也不得附上不相干的引用。"""
    texts = ("停車場在地下一樓。", "早餐於一樓供應。")
    output = judge_output(status, listed, texts)
    output["reviews"]["1"] = dict(fact="入住時間為下午三點。", answer="下午三點")
    _check_formal_judge(monkeypatch, texts, output, "UNKNOWN", [])


def _check_formal_judge(monkeypatch, texts, output, status, kept):
    """兩個渠道以同一版資料走正式 EvidenceJudge，只有模型 client 為替身。送出的請求與採用的引用都須相同。"""
    reply = json.dumps(output)
    results, sent = {}, {}
    for channel in ("LINE", "VOICE"):
        mapping = _make_mapping(channel=channel)
        chunks = [_make_chunk(mapping, chunk_id=f"c-{i}", content=text) for i, text in enumerate(texts)]
        connector = _build_connector(FakeMappingStore([[mapping]]), FakeTransport(_ok_response(chunks)))
        client = Mock()
        create = client.with_options.return_value.responses.create
        create.return_value = SimpleNamespace(status="completed", output_text=reply)
        args = _access(mapping, channel=channel), connector, EvidenceJudge(client, "synthetic", 5.0)
        if channel == "VOICE":
            result = _voice_result(*args)
            citations = result["citations"]
        else:
            result, written = _text_turn(monkeypatch, *args)
            citations = [c for _, items in written for c in items]
        create.assert_called_once()
        sent[channel] = create.call_args.kwargs
        results[channel] = result["status"], [
            (c["chunk"], c["chunk_hash"], c["citation"], c["mapping"]["source"], c["mapping"]["source_revision"],
             c["mapping"]["source_hash"]) for c in citations]
    assert sent["LINE"] == sent["VOICE"] and results["LINE"] == results["VOICE"]
    assert (results["LINE"][0], [c[0] for c in results["LINE"][1]]) == (status, [texts[n - 1] for n in kept])


@pytest.mark.parametrize("withdrawn", [False, True])
def test_withdrawal_during_the_formal_judgement_never_answers(monkeypatch, withdrawn):
    """片段已送出判定後才撤回。模型仍回有答案，兩個渠道都不得採用。"""
    results = {}
    for channel in ("LINE", "VOICE"):
        mapping = _make_mapping(channel=channel)
        chunk = _make_chunk(mapping)
        connector = _build_connector(FakeMappingStore([[mapping]]), FakeTransport(_ok_response([chunk])))
        access, client = _access(mapping, channel=channel), Mock()

        def reply(**_):
            access.link["revoked_at"] = access.now if withdrawn else None
            return SimpleNamespace(status="completed", output_text=json.dumps(
                judge_output("FOUND", [1], [chunk["content"]])))

        create = client.with_options.return_value.responses.create
        create.side_effect = reply
        args = access, connector, EvidenceJudge(client, "synthetic", 5.0)
        if channel == "VOICE":
            result = _voice_result(*args)
            results[channel] = result["status"], len(result["citations"])
        else:
            result, written = _text_turn(monkeypatch, *args)
            results[channel] = result["status"], sum(len(items) for _, items in written)
        create.assert_called_once()
    assert results == dict.fromkeys(("LINE", "VOICE"), ("UNKNOWN", 0) if withdrawn else ("FOUND", 1))


def test_text_reports_no_answer_when_nothing_is_retrieved(monkeypatch):
    mapping = _make_mapping(channel="LINE")
    connector = _build_connector(FakeMappingStore([[mapping]]), FakeTransport(_ok_response([])))
    body, written = _text_turn(monkeypatch, _access(mapping, channel="LINE"), connector, judged("FOUND", 1))
    assert (body, written) == (dict(status="NO_ANSWER", tool="knowledge.search"), [])
