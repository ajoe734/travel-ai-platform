"""僅模擬服務端快照、內容審核及 #300 的檢索邊界。"""
import unittest
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

from jsonschema import ValidationError

from services.conversations.knowledge import KnowledgeAccess, search
from services.source_context.model import LIVE
from tests.full_v1.contracts.test_thread_scope import (
    BASE, BINDING, END, LEASE, LINK, NOW, START, TENANT, ref,
)

REQUEST = dict(tool="knowledge.search", query="早餐幾點開始？")
TEXT = "早餐七點開始。"


def digest(text):
    return sha256(text.encode()).hexdigest()


class KnowledgeTest(unittest.TestCase):
    def setUp(self):
        self.source = dict(BASE, store=ref(18), channel="WEB", purpose="FAQ",
                           visibility="traveler_visible", dataset_id="mock", source=ref(19),
                           document="doc", source_revision="v1", source_hash="c"*64,
                           approval=ref(20), approved_at=START, effective_from=START,
                           effective_until=END, revoked_at=None)
        self.access = KnowledgeAccess(
            binding=dict(BINDING, purpose="FAQ"), link=dict(LINK, purpose="FAQ"),
            lease=LEASE, store=ref(18), channel="WEB", visibility="traveler_visible",
            predicate="breakfast", mappings=[self.source], now=NOW)
        self.item = dict(mapping=deepcopy(self.source), chunk=TEXT, chunk_hash=digest(TEXT),
                         citation="早餐 §1", retrieved_at=NOW, evidence_ref=ref(21))
        self.outcome = SimpleNamespace(status="FOUND", fallback_used=False, isolation_breach=False,
                                       knowledge_result=dict(BASE, status="FOUND", citations=[self.item]))
        self.retrieve = Mock(return_value=self.outcome)

    def run_search(self, request=REQUEST, after=None):
        return search(request, tenant_id=TENANT, environment="MOCK",
                      current=Mock(side_effect=[self.access, after or self.access]),
                      scope_factory=SimpleNamespace, retrieve=self.retrieve,
                      allow_evidence=lambda query, result: all(
                          c["chunk"] == TEXT and c["citation"] == "早餐 §1"
                          for c in result["citations"]))

    def assert_unknown(self, **kwargs):
        self.assertEqual(self.run_search(**kwargs), dict(BASE, status="UNKNOWN", citations=[]))

    def test_model_cannot_override_scope(self):
        for key in ("tenant", "tenant_id", "dataset", "dataset_ids", "api_key", "filter",
                    "metadata_condition", "store", "case", "purpose", "visibility", "options"):
            with self.subTest(key=key), self.assertRaises((ValueError, ValidationError)):
                self.run_search(dict(REQUEST, **{key: "other"}))
        for request in ({"tool": "quote.lookup"}, {"response": TEXT}, dict(REQUEST, query=" ")):
            with self.assertRaises((ValueError, ValidationError)):
                self.run_search(request)
        self.retrieve.assert_not_called()

    def test_revoke_during_retrieval(self):
        def revoke(scope, query):
            self.access.link["revoked_at"] = NOW
            return self.outcome

        self.retrieve.side_effect = revoke
        self.assert_unknown()
        self.retrieve.assert_called_once()

    def test_same_evidence_across_channels(self):
        for channel in ("WEB", "VOICE"):
            self.source["channel"] = channel
            self.item["mapping"] = deepcopy(self.source)
            self.access = replace(self.access, channel=channel)
            result = self.run_search()
            self.assertEqual(result["citations"][0]["evidence_ref"], ref(21))
            scope, question = self.retrieve.call_args.args
            self.assertEqual(question, REQUEST["query"])
            self.assertEqual(vars(scope), dict(tenant_id=TENANT, store=ref(18), channel=channel,
                                               actor_role="TRAVELER", purpose="FAQ",
                                               visibility="traveler_visible", predicate="breakfast"))
