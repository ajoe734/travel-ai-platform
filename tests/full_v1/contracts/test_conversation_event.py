"""FV1-CONTRACT-THREAD 接回點。以合成完整主線呼叫 shared.validate，不連接渠道或 PG。"""
import unittest
from uuid import UUID

from jsonschema import ValidationError

from specs.full_v1.shared.validation import validate


def uid(n):
    return str(UUID(int=n))


BASE = dict(schema_version="1.0", tenant_id=uid(1))
SCOPE = dict(tenant_id=uid(1), environment="MOCK")
NOW = "2026-12-20T11:00:00Z"


def ref(n):
    return dict(tenant_id=uid(1), id=uid(n))


def thread():
    conversations, sessions, events = [], [], []
    for n, channel in enumerate(("LINE", "WEB", "VOICE"), 1):
        conversations.append(dict(BASE, conversation=ref(10+n), channel_type=channel,
                                  external_ref=f"room-{n}", account=ref(20+n)))
        sessions.append(dict(BASE, session=ref(30+n), conversation=ref(10+n),
                             provider_session_ref=f"session-{n}", status="ACTIVE"))
        events.append(dict(BASE, event_id=uid(40+n), session=ref(30+n), case=ref(2 if n < 3 else 3),
                           sequence=n, aggregate_version=n, channel_sequence=1,
                           occurred_at=f"2026-12-20T10:0{5-n}:00Z", received_at=NOW,
                           causation_id=None, correlation_id=uid(50),
                           actor=dict(actor_kind="CUSTOMER", actor_id=uid(51)),
                           visibility="traveler_visible", event_type="INBOUND_MESSAGE",
                           producer="offline", source_event_id="same", content_hash=str(n)*64,
                           content_ref=ref(60+n), retention="RETAINED"))
    sessions[2]["case"] = ref(3)
    events[2].update(event_type="TRANSCRIPT", visibility="restricted",
                     retention="METADATA_ONLY", content_ref=None,
                     segment=dict(BASE, turn=ref(70), sequence=1, start_ms=0, end_ms=500,
                                  confidence=0.9, language="zh-TW"))
    return dict(BASE, thread=ref(4), revision=3, environment="MOCK", cases=[ref(2), ref(3)],
                conversations=conversations, sessions=sessions, events=events)


class ConversationTest(unittest.TestCase):
    def test_multichannel(self):
        record = thread()
        projection = validate(record, **SCOPE)
        self.assertEqual([event["event_id"] for event in projection["events"]],
                         [uid(41), uid(42), uid(43)])
        self.assertEqual(projection["cases"], [ref(2), ref(3)])
        record["events"].reverse()
        self.assertEqual(validate(record, **SCOPE), projection)
