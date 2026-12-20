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

    def test_replay_and_append(self):
        prior = thread()
        record = thread()
        event = record["events"][0]
        record["events"].append(event.copy())
        projection = validate(record, previous_thread=prior, **SCOPE)
        self.assertEqual(projection, validate(prior, **SCOPE))
        self.assertIsNone(projection["events"][2]["content_ref"])
        self.assertEqual(projection["events"][2]["content_hash"], "3"*64)
        event["content_hash"] = "a"*64
        self.assertEqual(projection["events"][0]["content_hash"], "1"*64)
        with self.assertRaisesRegex(ValueError, "event_id"):
            validate(record, **SCOPE)
        record["events"].pop()
        with self.assertRaisesRegex(ValueError, "event history"):
            validate(record, previous_thread=prior, **SCOPE)
        record = thread()
        record["conversations"][0]["account"] = ref(100)
        with self.assertRaisesRegex(ValueError, "conversation"):
            validate(record, previous_thread=prior, **SCOPE)

    def test_operation_projection(self):
        record = thread()
        receipt = dict(record["events"][0], event_id=uid(71), event_type="TOOL_RECEIPT",
                       sequence=4, aggregate_version=4, channel_sequence=2, causation_id=uid(41),
                       source_event_id="result", actor=dict(actor_kind="SYSTEM", actor_id=uid(52)),
                       visibility="internal", work=ref(73), task=ref(74), operation="book",
                       business_key="booking:create:9", request_hash="b"*64, owner_revision=1,
                       consent=ref(75), approval=ref(76), identity_grant=ref(77))
        second = dict(receipt, event_id=uid(72), sequence=5, aggregate_version=5,
                      session=ref(32), causation_id=uid(42))
        record["events"].extend([receipt, second, receipt.copy()])
        record["revision"] = 5
        projection = validate(record, previous_thread=thread(), **SCOPE)
        self.assertEqual(len(projection["events"]), 5)
        self.assertEqual(projection["operations"], [dict(operation="book", business_key="booking:create:9",
                                                        task_id=uid(74), request_hash="b"*64)])
        for change in (dict(request_hash="c"*64), dict(task=ref(80)), dict(case=ref(3)),
                       dict(work=ref(81)), dict(business_key="booking:other"),
                       dict(approval=dict(ref(76), tenant_id=uid(9)))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                record["events"][4] = dict(second, **change)
                validate(record, **SCOPE)

    def test_response_delivery_and_evidence(self):
        record = thread()
        source = dict(BASE, source=ref(80), account=ref(21), scope=ref(81), external_ref="hotel-1",
                      source_revision="etag-8", observed_at=NOW, purpose="QUOTE", usage="ACTIVE")
        link = dict(BASE, source=source, payload_hash="c"*64, visibility="restricted")
        response = dict(record["events"][0], event_type="AI_RESPONSE", event_id=uid(44),
                        actor=dict(actor_kind="AI_AGENT", actor_id=uid(52)), causation_id=uid(41),
                        sequence=4, aggregate_version=4, channel_sequence=2, evidence_links=[link])
        del response["producer"], response["source_event_id"]
        delivery = dict(record["events"][1], event_type="DELIVERY", event_id=uid(45),
                        source_event_id="receipt", sequence=5, aggregate_version=5, channel_sequence=2,
                        causation_id=uid(44), actor=dict(actor_kind="CHANNEL_PRINCIPAL", actor_id=uid(53)),
                        delivery=dict(BASE, attempt=1, status="DELIVERED", external_ref="provider-1"))
        record["events"].extend([response, delivery])
        record["revision"] = 5
        for kind, actor in (("AI_RESPONSE", "AI_AGENT"), ("HUMAN_RESPONSE", "EMPLOYEE")):
            response["event_type"] = kind
            response["actor"]["actor_kind"] = actor
            self.assertEqual(validate(record, **SCOPE)["events"][-1]["delivery"]["status"], "DELIVERED")
        for change in (dict(causation_id=uid(41)), dict(case=ref(3)), dict(causation_id=None),
                       dict(delivery=dict(BASE, attempt=1, status="DELIVERED"))):
            with self.subTest(change=change), self.assertRaises((ValidationError, ValueError)):
                record["events"][-1] = dict(delivery, **change)
                validate(record, **SCOPE)
        record["events"][-1] = delivery
        source["scope"]["tenant_id"] = uid(9)
        with self.assertRaisesRegex(ValueError, "tenant_id"):
            validate(record, **SCOPE)

    def test_reject_invalid_envelope(self):
        for field in thread()["events"][0]:
            record = thread()
            del record["events"][0][field]
            with self.subTest(field=field), self.assertRaises(ValidationError):
                validate(record, **SCOPE)
        for change in (dict(schema_version="2.0"), dict(channel_session_id=uid(31)),
                       dict(actor=dict(actor_kind="BOT", actor_id=uid(51))), dict(visibility="public"),
                       dict(content_hash="bad"), dict(retention="METADATA_ONLY"),
                       dict(case=ref(99)), dict(session=ref(99)), dict(causation_id=uid(42)),
                       dict(aggregate_version=2), dict(sequence=4), dict(received_at="yesterday"),
                       dict(occurred_at="2026-02-30T00:00:00Z")):
            record = thread()
            record["events"][0].update(change)
            with self.subTest(change=change), self.assertRaises((ValidationError, ValueError)):
                validate(record, **SCOPE)

    def test_reject_invalid_links(self):
        for collection, index, change in (
            ("events", 2, dict(case=ref(2))), ("events", 2, dict(content_ref=ref(63))),
            ("events", 2, dict(segment=dict(thread()["events"][2]["segment"], end_ms=1, start_ms=2))),
            ("sessions", 0, dict(conversation=ref(99))), ("sessions", 0, dict(session=ref(32))),
            ("conversations", 2, dict(channel_type="WEB")), ("sessions", 1, dict(schema_version="2.0")),
            ("conversations", 0, dict(account=dict(ref(21), tenant_id=uid(9)))),
            ("conversations", 1, dict(account=ref(21))),
        ):
            record = thread()
            record[collection][index].update(change)
            with self.subTest(change=change), self.assertRaises((ValidationError, ValueError)):
                validate(record, **SCOPE)
        for change in (dict(environment="PRODUCTION"), dict(revision=2), dict(cases=[ref(2)])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate(dict(thread(), **change), **SCOPE)

    def test_delivery_history(self):
        record = thread()
        response = dict(record["events"][0], event_type="HUMAN_RESPONSE", sequence=4,
                        aggregate_version=4, event_id=uid(44), channel_sequence=2,
                        source_event_id="human", actor=dict(actor_kind="EMPLOYEE", actor_id=uid(52)))
        accepted = dict(response, event_type="DELIVERY", sequence=5, aggregate_version=5,
                        event_id=uid(45), channel_sequence=3, causation_id=uid(44),
                        source_event_id="accepted", actor=dict(actor_kind="SYSTEM", actor_id=uid(53)),
                        delivery=dict(BASE, attempt=1, status="ACCEPTED", external_ref="msg-1"))
        delivered = dict(accepted, sequence=6, aggregate_version=6, event_id=uid(46),
                         source_event_id="delivered", channel_sequence=4,
                         delivery=dict(accepted["delivery"], status="DELIVERED"))
        record["events"].extend([response, accepted, delivered])
        record["revision"] = 6
        events = validate(record, **SCOPE)["events"]
        self.assertEqual([e["delivery"]["status"] for e in events[-2:]], ["ACCEPTED", "DELIVERED"])
        delivered["delivery"]["external_ref"] = "other"
        with self.assertRaisesRegex(ValueError, "delivery external_ref"):
            validate(record, **SCOPE)
        delivered["delivery"]["external_ref"] = "msg-1"
        accepted["delivery"]["status"] = "FAILED"
        with self.assertRaisesRegex(ValueError, "delivery status"):
            validate(record, **SCOPE)

    def test_source_scope_and_sequence(self):
        record = thread()
        record["conversations"][1]["account"] = ref(21)
        with self.assertRaisesRegex(ValueError, "source_event_id"):
            validate(record, **SCOPE)
        record["events"][1]["producer"] = "other"
        validate(record, **SCOPE)
        record["events"][1]["session"] = ref(31)
        with self.assertRaisesRegex(ValueError, "channel_sequence"):
            validate(record, **SCOPE)
        record["events"][1]["channel_sequence"] = 2
        record["events"][1]["case"] = None
        validate(record, **SCOPE)
        record["events"][1]["actor"]["on_behalf_of_case_owner_revision"] = 1
        with self.assertRaisesRegex(ValueError, "owner_revision"):
            validate(record, **SCOPE)


class EventUpgradeTest(unittest.TestCase):
    def test_append_email_and_fenced_response(self):
        prior = thread()
        record = thread()
        record["schema_version"] = "1.1"
        record["conversations"].append(dict(record["conversations"][0], schema_version="1.1",
                                            conversation=ref(14), channel_type="EMAIL", account=ref(24)))
        record["sessions"].append(dict(record["sessions"][0], session=ref(34), conversation=ref(14)))
        response = dict(record["events"][0], schema_version="1.1", session=ref(34),
                        event_type="AI_RESPONSE", actor=dict(actor_kind="AI_AGENT", actor_id=uid(81)),
                        sequence=4, aggregate_version=4, causation_id=uid(41), event_id=uid(44),
                        owner_epoch=2, proposal=ref(90), proposal_revision=1)
        del response["producer"], response["source_event_id"]
        record["events"].append(response)
        record["revision"] = 4
        self.assertEqual(validate(record, previous_thread=prior, **SCOPE)["events"][-1], response)
        for change in (dict(schema_version="1.0"), dict(owner_epoch=0), dict(confirmed=True)):
            record["events"][-1] = dict(response, **change)
            with self.assertRaises(ValidationError):
                validate(record, **SCOPE)
        record["events"][-1] = response
        with self.assertRaises(ValueError):
            validate(dict(record, schema_version="1.0"), **SCOPE)
        for key in ("owner_epoch", "proposal_revision"):
            record["events"][-1] = response.copy()
            del record["events"][-1][key]
            with self.assertRaises(ValidationError):
                validate(record, **SCOPE)

    def test_citation_reference_is_scoped_and_versioned(self):
        record = thread()
        source = dict(BASE, source=ref(80), account=ref(21), scope=ref(81), external_ref="hotel-1",
                      source_revision="v1", observed_at=NOW, purpose="POLICY", usage="ACTIVE")
        link = dict(BASE, schema_version="1.1", source=source, evidence_ref=ref(88),
                    payload_hash="c"*64, visibility="traveler_visible")
        event = record["events"][0]
        event["evidence_links"] = [link]
        with self.assertRaises(ValidationError):
            validate(record, **SCOPE)
        record["schema_version"] = event["schema_version"] = "1.1"
        self.assertEqual(validate(record, **SCOPE)["events"][0]["evidence_links"], [link])
        link["evidence_ref"]["tenant_id"] = uid(7)
        with self.assertRaisesRegex(ValueError, "tenant_id"):
            validate(record, **SCOPE)
