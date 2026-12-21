"""FV1-INTERACTION-TIMELINE-DEV 唯讀事件投影與分層可見性回歸測試。

以合成 UUID、時間戳與完整 ``ConversationThread`` 驗證服務端唯讀投影；
不連接資料庫、HTTP 服務、瀏覽器或外部供應商。
"""
from copy import deepcopy
import unittest
from uuid import UUID

from jsonschema import ValidationError

from services.conversations.timeline_projection import (
    ConnectionEvidence,
    ContentRetention,
    RecordingAccess,
    TimelineAccessError,
    ViewerAccess,
    project_workbench_timeline,
)


def uid(n: int) -> str:
    return str(UUID(int=n))


TENANT = uid(1)
OTHER_TENANT = uid(999)
START = "2026-12-20T10:00:00Z"
NOW = "2026-12-20T11:00:00Z"
LATER = "2026-12-20T12:00:00Z"
EARLIER = "2026-12-20T10:30:00Z"
BASE_10 = dict(schema_version="1.0", tenant_id=TENANT)
BASE_11 = dict(schema_version="1.1", tenant_id=TENANT)


def ref(n: int, tenant_id: str = TENANT) -> dict:
    return dict(tenant_id=tenant_id, id=uid(n))


def full_operator(**overrides) -> ViewerAccess:
    params = dict(
        tenant_id=TENANT,
        viewer_id=uid(500),
        viewer_kind="EMPLOYEE",
        can_read=True,
        allowed_visibilities=frozenset({"traveler_visible", "internal", "restricted"}),
        can_view_internal_notes=True,
        can_view_pii=True,
        can_view_transcript=True,
        can_play_audio=True,
        audio_access_purpose="QUALITY_AUDIT",
        issued_at=START,
        expires_at=LATER,
    )
    params.update(overrides)
    return ViewerAccess(**params)


def customer_viewer(**overrides) -> ViewerAccess:
    params = dict(
        tenant_id=TENANT,
        viewer_id=uid(51),
        viewer_kind="CUSTOMER",
        can_read=True,
        allowed_visibilities=frozenset({"traveler_visible"}),
        can_view_internal_notes=False,
        can_view_pii=False,
        can_view_transcript=False,
        can_play_audio=False,
        issued_at=START,
        expires_at=LATER,
    )
    params.update(overrides)
    return ViewerAccess(**params)


def make_source(source_id: int = 80, account_id: int = 21, scope_id: int = 81,
                usage: str = "ACTIVE", purpose: str = "POLICY") -> dict:
    return dict(
        BASE_10,
        source=ref(source_id),
        account=ref(account_id),
        scope=ref(scope_id),
        external_ref=f"doc-{source_id}",
        source_revision="v1",
        observed_at=EARLIER,
        purpose=purpose,
        usage=usage,
    )


def make_lease(thread_id: int = 4, state: str = "AI_ACTIVE", owner_epoch: int = 2,
               expires_at: str = LATER, **overrides) -> dict:
    lease = dict(
        BASE_11,
        thread=ref(thread_id),
        owner=ref(52),
        owner_epoch=owner_epoch,
        expires_at=expires_at,
        state=state,
        handoff_attempt=None,
        accepted_evidence=None,
        connected_evidence=None,
    )
    lease.update(overrides)
    return lease


def make_identity_link(conversation_id: int = 11, case_id: int = 2,
                       status: str = "VERIFIED", revoked_at: str | None = None,
                       expires_at: str = LATER, verified_at: str | None = EARLIER,
                       evidence_ref_id: int | None = 601,
                       challenge_expires_at: str = LATER) -> dict:
    proof = ref(evidence_ref_id) if evidence_ref_id is not None else None
    identity = dict(
        BASE_10,
        link=ref(600),
        revision=1,
        conversation=ref(conversation_id),
        channel_identity=ref(602),
        subject=ref(51),
        status=status,
    )
    if status in ("VERIFIED", "REVOKED"):
        identity["proof"] = proof if proof is not None else ref(601)
    if status == "REVOKED":
        identity["revocation"] = ref(603)
    challenge = dict(
        BASE_11,
        challenge=ref(604),
        conversation=ref(conversation_id),
        channel_identity=ref(602),
        subject=ref(51),
        method="OTP",
        issued_at=START,
        expires_at=challenge_expires_at,
        verified_at=verified_at,
        evidence_ref=proof,
    )
    return dict(
        BASE_11,
        identity=identity,
        challenge=challenge,
        identity_grant=ref(605),
        case=ref(case_id),
        resource=ref(606),
        purpose="BOOK",
        expires_at=expires_at,
        revoked_at=revoked_at,
    )


def make_thread_10() -> dict:
    """最小 1.0 多渠道主線（LINE、WEB、VOICE）。"""
    conversations, sessions, events = [], [], []
    for n, channel in enumerate(("LINE", "WEB", "VOICE"), 1):
        conversations.append(dict(
            BASE_10, conversation=ref(10 + n), channel_type=channel,
            external_ref=f"room-{n}", account=ref(20 + n),
        ))
        sessions.append(dict(
            BASE_10, session=ref(30 + n), conversation=ref(10 + n),
            provider_session_ref=f"session-{n}", status="ACTIVE",
        ))
        events.append(dict(
            BASE_10,
            event_id=uid(40 + n),
            session=ref(30 + n),
            case=ref(2 if n < 3 else 3),
            sequence=n,
            aggregate_version=n,
            channel_sequence=1,
            occurred_at=f"2026-12-20T10:0{5 - n}:00Z",
            received_at=NOW,
            causation_id=None,
            correlation_id=uid(50),
            actor=dict(actor_kind="CUSTOMER", actor_id=uid(51)),
            visibility="traveler_visible",
            event_type="INBOUND_MESSAGE",
            producer="offline",
            source_event_id=f"src-{n}",
            content_hash=str(n) * 64,
            content_ref=ref(60 + n),
            retention="RETAINED",
        ))
    sessions[2]["case"] = ref(3)
    events[2].update(
        event_type="TRANSCRIPT",
        visibility="restricted",
        retention="METADATA_ONLY",
        content_ref=None,
        segment=dict(
            BASE_10, turn=ref(70), sequence=1, start_ms=0, end_ms=500,
            confidence=0.92, language="zh-TW",
        ),
    )
    return dict(
        BASE_10,
        thread=ref(4),
        revision=3,
        environment="MOCK",
        cases=[ref(2), ref(3)],
        conversations=conversations,
        sessions=sessions,
        events=events,
    )


def make_mixed_thread_11() -> dict:
    """混合 LINE / WEB / EMAIL / VOICE 的 1.1 完整主線。"""
    conversations = [
        dict(BASE_10, conversation=ref(11), channel_type="LINE", external_ref="line-room", account=ref(21)),
        dict(BASE_10, conversation=ref(12), channel_type="WEB", external_ref="web-room", account=ref(22)),
        dict(BASE_11, conversation=ref(14), channel_type="EMAIL", external_ref="mail-room", account=ref(24)),
        dict(BASE_10, conversation=ref(13), channel_type="VOICE", external_ref="voice-room", account=ref(23)),
    ]
    sessions = [
        dict(BASE_10, session=ref(31), conversation=ref(11), provider_session_ref="sess-line", status="ACTIVE"),
        dict(BASE_10, session=ref(32), conversation=ref(12), provider_session_ref="sess-web", status="ACTIVE"),
        dict(BASE_10, session=ref(34), conversation=ref(14), provider_session_ref="sess-mail", status="TRANSFERRING"),
        dict(BASE_10, session=ref(33), conversation=ref(13), provider_session_ref="sess-voice", status="ACTIVE", case=ref(2)),
    ]
    source_public = make_source(80, 21, 81)
    source_internal = make_source(82, 21, 83)
    source_restricted = make_source(84, 21, 85)
    link_public_10 = dict(BASE_10, source=source_public, payload_hash="a" * 64, visibility="traveler_visible")
    link_public_11 = dict(BASE_11, source=source_public, evidence_ref=ref(88), payload_hash="b" * 64, visibility="traveler_visible")
    link_internal = dict(BASE_11, source=source_internal, evidence_ref=ref(89), payload_hash="c" * 64, visibility="internal")
    link_restricted = dict(BASE_11, source=source_restricted, evidence_ref=ref(90), payload_hash="d" * 64, visibility="restricted")

    events = [
        # 1. LINE inbound
        dict(
            BASE_11, event_id=uid(41), session=ref(31), case=ref(2),
            sequence=1, aggregate_version=1, channel_sequence=1,
            occurred_at="2026-12-20T10:01:00Z", received_at=NOW,
            causation_id=None, correlation_id=uid(50),
            actor=dict(actor_kind="CUSTOMER", actor_id=uid(51)),
            visibility="traveler_visible", event_type="INBOUND_MESSAGE",
            producer="line", source_event_id="line-1",
            content_ref=ref(61), content_hash="1" * 64, retention="RETAINED",
            identity_grant=ref(605),
        ),
        # 2. VOICE transcript (restricted, RETAINED text, separate audio permission)
        dict(
            BASE_11, event_id=uid(42), session=ref(33), case=ref(2),
            sequence=2, aggregate_version=2, channel_sequence=1,
            occurred_at="2026-12-20T10:02:00Z", received_at=NOW,
            causation_id=uid(41), correlation_id=uid(50),
            actor=dict(actor_kind="CUSTOMER", actor_id=uid(51)),
            visibility="restricted", event_type="TRANSCRIPT",
            producer="voice-gw", source_event_id="asr-1",
            content_ref=ref(62), content_hash="2" * 64, retention="RETAINED",
            consent=ref(701),
            segment=dict(BASE_10, turn=ref(70), sequence=1, start_ms=0, end_ms=1200,
                         confidence=0.91, language="zh-TW"),
        ),
        # 3. AI response (old owner_epoch=1, mixed evidence links)
        dict(
            BASE_11, event_id=uid(43), session=ref(31), case=ref(2),
            sequence=3, aggregate_version=3, channel_sequence=2,
            occurred_at="2026-12-20T10:03:00Z", received_at=NOW,
            causation_id=uid(41), correlation_id=uid(50),
            actor=dict(actor_kind="AI_AGENT", actor_id=uid(52), on_behalf_of_case_owner_revision=0),
            visibility="traveler_visible", event_type="AI_RESPONSE",
            content_ref=ref(63), content_hash="3" * 64, retention="RETAINED",
            owner_revision=0, owner_epoch=1,
            proposal=ref(710), proposal_revision=1,
            evidence_links=[link_public_10, link_public_11, link_internal, link_restricted],
        ),
        # 4. Internal human note (internal visibility on WEB, case 3)
        dict(
            BASE_11, event_id=uid(44), session=ref(32), case=ref(3),
            sequence=4, aggregate_version=4, channel_sequence=1,
            occurred_at="2026-12-20T10:04:00Z", received_at=NOW,
            causation_id=None, correlation_id=uid(50),
            actor=dict(actor_kind="EMPLOYEE", actor_id=uid(53), on_behalf_of_case_owner_revision=1),
            visibility="internal", event_type="HUMAN_RESPONSE",
            content_ref=ref(64), content_hash="4" * 64, retention="RETAINED",
            owner_revision=1, owner_epoch=2,
        ),
        # 5. Human traveler-visible response on EMAIL (epoch=2)
        dict(
            BASE_11, event_id=uid(45), session=ref(34), case=ref(2),
            sequence=5, aggregate_version=5, channel_sequence=1,
            occurred_at="2026-12-20T10:05:00Z", received_at=NOW,
            causation_id=uid(41), correlation_id=uid(50),
            actor=dict(actor_kind="EMPLOYEE", actor_id=uid(53), on_behalf_of_case_owner_revision=1),
            visibility="traveler_visible", event_type="HUMAN_RESPONSE",
            content_ref=ref(65), content_hash="5" * 64, retention="RETAINED",
            owner_revision=1, owner_epoch=2, approval=ref(720),
        ),
        # 6. Delivery ACCEPTED for HUMAN_RESPONSE
        dict(
            BASE_11, event_id=uid(46), session=ref(34), case=ref(2),
            sequence=6, aggregate_version=6, channel_sequence=2,
            occurred_at="2026-12-20T10:06:00Z", received_at=NOW,
            causation_id=uid(45), correlation_id=uid(50),
            actor=dict(actor_kind="CHANNEL_PRINCIPAL", actor_id=uid(54)),
            visibility="traveler_visible", event_type="DELIVERY",
            producer="email", source_event_id="mail-acc-1",
            content_ref=ref(66), content_hash="6" * 64, retention="RETAINED",
            delivery=dict(BASE_10, attempt=1, status="ACCEPTED", external_ref="msg-ext-1"),
        ),
        # 7. Delivery DELIVERED for HUMAN_RESPONSE
        dict(
            BASE_11, event_id=uid(47), session=ref(34), case=ref(2),
            sequence=7, aggregate_version=7, channel_sequence=3,
            occurred_at="2026-12-20T10:07:00Z", received_at=NOW,
            causation_id=uid(45), correlation_id=uid(50),
            actor=dict(actor_kind="CHANNEL_PRINCIPAL", actor_id=uid(54)),
            visibility="traveler_visible", event_type="DELIVERY",
            producer="email", source_event_id="mail-del-1",
            content_ref=ref(67), content_hash="7" * 64, retention="RETAINED",
            delivery=dict(BASE_10, attempt=1, status="DELIVERED", external_ref="msg-ext-1"),
        ),
        # 8. TOOL_RECEIPT (internal, bound to work/task/business_key)
        dict(
            BASE_11, event_id=uid(48), session=ref(31), case=ref(2),
            sequence=8, aggregate_version=8, channel_sequence=3,
            occurred_at="2026-12-20T10:08:00Z", received_at=NOW,
            causation_id=uid(43), correlation_id=uid(50),
            actor=dict(actor_kind="SYSTEM", actor_id=uid(55)),
            visibility="internal", event_type="TOOL_RECEIPT",
            producer="executor", source_event_id="exec-1",
            content_ref=ref(68), content_hash="8" * 64, retention="RETAINED",
            work=ref(73), task=ref(74), operation="book",
            business_key="booking:create:74", request_hash="f" * 64,
            owner_revision=1, owner_epoch=2,
            consent=ref(701), approval=ref(720), identity_grant=ref(605),
        ),
    ]
    return dict(
        BASE_11,
        thread=ref(4),
        revision=len(events),
        environment="MOCK",
        cases=[ref(2), ref(3)],
        conversations=conversations,
        sessions=sessions,
        events=events,
    )


def valid_recording(**overrides) -> RecordingAccess:
    params = dict(
        tenant_id=TENANT,
        session_id=uid(33),
        event_id=uid(42),
        recording_status="RECORDING",
        recording_policy={"recording": True, "notice_version": "2026-12-v1"},
        recording_consent_ref=ref(801),
        consent_revoked=False,
        audio_ref=ref(802),
        allowed_purposes=frozenset({"QUALITY_AUDIT"}),
        retention="RETAINED",
        expires_at=LATER,
    )
    params.update(overrides)
    return RecordingAccess(**params)


class TimelineProjectionTest(unittest.TestCase):
    def test_mixed_11_projection_and_10_compatibility(self):
        thread = make_mixed_thread_11()
        lease = make_lease(
            state="HUMAN_ACTIVE",
            owner=ref(53),
            owner_epoch=2,
            handoff_attempt=ref(901),
            accepted_evidence=ref(902),
            connected_evidence=ref(903),
        )
        link = make_identity_link()
        voice_conn = ConnectionEvidence(
            tenant_id=TENANT,
            session_id=uid(33),
            evidence_ref=ref(910),
            provider_result_ref="pbx-connected-1",
            connected_at=EARLIER,
            verified=True,
        )
        projection = project_workbench_timeline(
            thread,
            viewer=full_operator(),
            environment="MOCK",
            now=NOW,
            lease=lease,
            identity_link=link,
            active_case=ref(2),
            active_work=ref(73),
            recording_access=[valid_recording()],
            connection_evidences=[voice_conn],
        )
        self.assertTrue(projection["read_only"])
        self.assertFalse(projection["authorizes_execution"])
        self.assertEqual(projection["view_state"], "READY")
        self.assertFalse(projection["has_omitted_items"])
        self.assertEqual([e["sequence"] for e in projection["events"]], list(range(1, 9)))
        self.assertEqual(
            [e["channel_type"] for e in projection["events"]],
            ["LINE", "VOICE", "LINE", "WEB", "EMAIL", "EMAIL", "EMAIL", "LINE"],
        )

        header = projection["header"]
        self.assertEqual(header["source_of_truth"], "SERVER_EVENT_LOG")
        self.assertFalse(header["uses_browser_storage"])
        self.assertFalse(header["authorizes_execution"])
        self.assertEqual(header["identity"]["status"], "VERIFIED")
        self.assertTrue(header["identity"]["verified"])
        self.assertEqual(header["identity"]["active_identity_grant"], ref(605))
        self.assertEqual(header["ownership"]["state"], "HUMAN_ACTIVE")
        self.assertTrue(header["ownership"]["human_connected"])
        self.assertEqual(header["active_case"], ref(2))
        self.assertEqual(header["active_case_status"], "KNOWN")
        self.assertEqual(header["active_work"], ref(73))
        self.assertEqual(header["active_work_status"], "KNOWN")
        self.assertEqual(header["cases"], [ref(2), ref(3)])
        self.assertEqual(header["works"], [ref(73)])

        ai_ev = projection["events"][2]
        self.assertEqual(ai_ev["owner_epoch_status"], "STALE")
        self.assertEqual(ai_ev["proposal"], ref(710))
        self.assertEqual(ai_ev["proposal_revision"], 1)
        self.assertEqual(len(ai_ev["evidence_links"]), 4)
        self.assertIsNone(ai_ev["evidence_links"][0]["evidence_ref"])
        self.assertEqual(ai_ev["evidence_links"][1]["evidence_ref"], ref(88))
        self.assertFalse(any(l["authorizes_execution"] for l in ai_ev["evidence_links"]))
        self.assertEqual(ai_ev["delivery_summary"]["status"], "UNKNOWN")
        self.assertFalse(ai_ev["delivery_summary"]["confirmed"])

        human_ev = projection["events"][4]
        self.assertEqual(human_ev["owner_epoch_status"], "CURRENT")
        self.assertEqual(human_ev["approval"], ref(720))
        self.assertEqual(human_ev["delivery_summary"]["status"], "DELIVERED")
        self.assertTrue(human_ev["delivery_summary"]["confirmed"])
        self.assertFalse(human_ev["delivery_summary"]["work_notification_verified"])

        transcript_ev = projection["events"][1]
        self.assertEqual(transcript_ev["consent"], ref(701))
        self.assertTrue(transcript_ev["audio"]["playable"])
        self.assertEqual(transcript_ev["audio"]["audio_ref"], ref(802))

        self.assertEqual(len(projection["operations"]), 1)
        op = projection["operations"][0]
        self.assertEqual(op["business_key"], "booking:create:74")
        self.assertEqual(op["transaction_status"], "UNKNOWN")
        self.assertFalse(op["authorizes_execution"])

        # 1.0 compatibility: absent owner_epoch & lease -> UNKNOWN
        proj_10 = project_workbench_timeline(
            make_thread_10(), viewer=full_operator(), environment="MOCK", now=NOW,
        )
        self.assertEqual(proj_10["schema_version"], "1.0")
        self.assertEqual(proj_10["header"]["ownership"]["state"], "UNKNOWN")
        self.assertEqual(proj_10["header"]["identity"]["status"], "UNKNOWN")
        self.assertEqual(proj_10["header"]["active_case_status"], "UNKNOWN")
        self.assertEqual(proj_10["header"]["active_work_status"], "UNKNOWN")
        self.assertTrue(all(e["owner_epoch"] is None for e in proj_10["events"]))
        self.assertTrue(all(e["owner_epoch_status"] == "UNKNOWN" for e in proj_10["events"]))
        self.assertIsNone(proj_10["events"][2]["content_ref"])
        self.assertEqual(proj_10["events"][2]["retention"], "METADATA_ONLY")

    def test_determinism_out_of_order_replay_immutability_and_append(self):
        base_thread = make_mixed_thread_11()
        baseline = project_workbench_timeline(
            base_thread, viewer=full_operator(), environment="MOCK", now=NOW,
        )
        shuffled = deepcopy(base_thread)
        shuffled["events"].reverse()
        shuffled["events"].append(deepcopy(base_thread["events"][0]))
        shuffled["sessions"].reverse()
        shuffled["conversations"].reverse()
        shuffled["cases"].reverse()

        rebuilt = project_workbench_timeline(
            shuffled, viewer=full_operator(), environment="MOCK", now=NOW,
        )
        self.assertEqual(rebuilt, baseline)

        # Mutating returned projection or input does not affect subsequent rebuilds
        rebuilt["events"][0]["actor"]["actor_id"] = uid(999)
        rebuilt["header"]["cases"].clear()
        fresh = project_workbench_timeline(
            base_thread, viewer=full_operator(), environment="MOCK", now=NOW,
        )
        self.assertEqual(fresh, baseline)

        # Valid previous_thread append check
        prior = deepcopy(base_thread)
        prior["events"] = prior["events"][:-1]
        prior["revision"] = len(prior["events"])
        appended = project_workbench_timeline(
            base_thread, viewer=full_operator(), environment="MOCK", now=NOW,
            previous_thread=prior,
        )
        self.assertEqual(appended, baseline)

        # Tampered previous_thread rejected
        tampered = deepcopy(prior)
        tampered["events"][0]["content_hash"] = "9" * 64
        with self.assertRaisesRegex(ValueError, "event history"):
            project_workbench_timeline(
                base_thread, viewer=full_operator(), environment="MOCK", now=NOW,
                previous_thread=tampered,
            )

        # Schema downgrade rejected
        downgraded_curr = make_thread_10()
        prior_11 = deepcopy(downgraded_curr)
        prior_11["schema_version"] = "1.1"
        with self.assertRaisesRegex(ValueError, "schema_version"):
            project_workbench_timeline(
                downgraded_curr, viewer=full_operator(), environment="MOCK", now=NOW,
                previous_thread=prior_11,
            )

        # Conflicting duplicate event rejected via validation.validate
        bad = deepcopy(base_thread)
        dup = deepcopy(bad["events"][0])
        dup["content_hash"] = "e" * 64
        bad["events"].append(dup)
        with self.assertRaisesRegex(ValueError, "event_id"):
            project_workbench_timeline(
                bad, viewer=full_operator(), environment="MOCK", now=NOW,
            )

        # Invalid schema rejected
        invalid = deepcopy(base_thread)
        invalid["events"][0]["actor"]["actor_kind"] = "BOT"
        with self.assertRaises(ValidationError):
            project_workbench_timeline(
                invalid, viewer=full_operator(), environment="MOCK", now=NOW,
            )

    def test_layered_visibility_isolation(self):
        thread = make_mixed_thread_11()

        # Customer sees only traveler_visible events & evidence links, no operations
        cust = project_workbench_timeline(
            thread, viewer=customer_viewer(), environment="MOCK", now=NOW,
        )
        self.assertEqual(cust["view_state"], "PARTIAL")
        self.assertTrue(cust["has_omitted_items"])
        self.assertEqual([e["event_id"] for e in cust["events"]],
                         [uid(41), uid(43), uid(45), uid(46), uid(47)])
        self.assertEqual(len(cust["events"][1]["evidence_links"]), 2)
        self.assertTrue(all(l["visibility"] == "traveler_visible" for l in cust["events"][1]["evidence_links"]))
        self.assertEqual(cust["operations"], [])
        self.assertEqual(cust["header"]["works"], [])

        # Operator without PII/transcript sees internal notes but not restricted events/links
        no_pii = full_operator(
            allowed_visibilities=frozenset({"traveler_visible", "internal"}),
            can_view_pii=False,
            can_view_transcript=False,
            can_play_audio=False,
        )
        op_no_pii = project_workbench_timeline(
            thread, viewer=no_pii, environment="MOCK", now=NOW,
        )
        ids_no_pii = [e["event_id"] for e in op_no_pii["events"]]
        self.assertIn(uid(44), ids_no_pii)
        self.assertIn(uid(48), ids_no_pii)
        self.assertNotIn(uid(42), ids_no_pii)
        ai_links = next(e for e in op_no_pii["events"] if e["event_id"] == uid(43))["evidence_links"]
        self.assertEqual({l["visibility"] for l in ai_links}, {"traveler_visible", "internal"})

        # PII-flagged event hidden when can_view_pii=False
        pii_hidden = project_workbench_timeline(
            thread,
            viewer=no_pii,
            environment="MOCK",
            now=NOW,
            content_retentions=[ContentRetention(tenant_id=TENANT, event_id=uid(41), contains_pii=True)],
        )
        self.assertNotIn(uid(41), [e["event_id"] for e in pii_hidden["events"]])

        # Hidden response (via contains_pii=True on traveler_visible response) hides its DELIVERY events too
        cust_no_leak = project_workbench_timeline(
            thread,
            viewer=customer_viewer(),
            environment="MOCK",
            now=NOW,
            content_retentions=[ContentRetention(tenant_id=TENANT, event_id=uid(45), contains_pii=True)],
        )
        self.assertNotIn(uid(45), [e["event_id"] for e in cust_no_leak["events"]])
        self.assertNotIn(uid(46), [e["event_id"] for e in cust_no_leak["events"]])
        self.assertNotIn(uid(47), [e["event_id"] for e in cust_no_leak["events"]])

        # Hidden DELIVERY on visible response does NOT leak into delivery_summary
        thread_internal_del = make_mixed_thread_11()
        thread_internal_del["events"][5]["visibility"] = "internal"
        thread_internal_del["events"][6]["visibility"] = "internal"
        cust_del = project_workbench_timeline(
            thread_internal_del, viewer=customer_viewer(), environment="MOCK", now=NOW,
        )
        human_ev = next(e for e in cust_del["events"] if e["event_id"] == uid(45))
        self.assertEqual(human_ev["delivery_summary"]["status"], "UNKNOWN")
        self.assertFalse(human_ev["delivery_summary"]["confirmed"])
        self.assertEqual(human_ev["delivery_summary"]["attempts"], [])

        # Case-scoped viewer excludes case 3 events, session, and active_case
        case_scoped = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(2)})),
            environment="MOCK",
            now=NOW,
            active_case=ref(3),
        )
        self.assertNotIn(uid(44), [e["event_id"] for e in case_scoped["events"]])
        self.assertEqual(case_scoped["header"]["cases"], [ref(2)])
        self.assertIsNone(case_scoped["header"]["active_case"])
        self.assertEqual(case_scoped["header"]["active_case_status"], "UNKNOWN")

        # Empty view when viewer has no allowed visibilities
        empty_proj = project_workbench_timeline(
            thread,
            viewer=customer_viewer(allowed_visibilities=frozenset()),
            environment="MOCK",
            now=NOW,
        )
        self.assertEqual(empty_proj["view_state"], "EMPTY")
        self.assertEqual(empty_proj["events"], [])
        self.assertTrue(empty_proj["has_omitted_items"])

        # Customer privilege escalation rejected
        for bad_cust in (
            dict(allowed_visibilities=frozenset({"traveler_visible", "internal"})),
            dict(allowed_visibilities=frozenset({"traveler_visible", "restricted"})),
            dict(can_view_internal_notes=True),
            dict(can_play_audio=True),
        ):
            with self.subTest(bad_cust=bad_cust), self.assertRaises(TimelineAccessError):
                project_workbench_timeline(
                    thread, viewer=customer_viewer(**bad_cust), environment="MOCK", now=NOW,
                )

        # Strict bool / frozenset type validation
        with self.assertRaises(ValueError):
            full_operator(can_play_audio=1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            full_operator(allowed_visibilities={"traveler_visible"})  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            RecordingAccess(
                tenant_id=TENANT, session_id=uid(33), recording_status="RECORDING",
                recording_policy={"recording": True}, consent_revoked=0,  # type: ignore[arg-type]
            )

    def test_transcript_visible_recording_access_matrix(self):
        thread = make_mixed_thread_11()
        base_viewer = full_operator(can_view_transcript=True, can_play_audio=False)

        # Positive authorized playback
        ok = project_workbench_timeline(
            thread, viewer=full_operator(), environment="MOCK", now=NOW,
            recording_access=[valid_recording()],
        )
        ok_tr = next(e for e in ok["events"] if e["event_id"] == uid(42))
        self.assertEqual(ok_tr["audio"], {
            "playable": True,
            "audio_ref": ref(802),
            "access_status": "PLAYABLE",
        })

        cases = [
            ("missing_record", None, full_operator(), "UNKNOWN"),
            ("no_play_permission", valid_recording(), base_viewer, "DENIED"),
            ("wrong_purpose", valid_recording(), full_operator(audio_access_purpose="MARKETING"), "DENIED"),
            ("missing_purpose", valid_recording(), full_operator(audio_access_purpose=None), "DENIED"),
            ("no_restricted_visibility", valid_recording(),
             full_operator(allowed_visibilities=frozenset({"traveler_visible", "internal"})), None),
            ("not_requested", valid_recording(recording_status="NOT_REQUESTED"), full_operator(), "NOT_RECORDED"),
            ("notice_given", valid_recording(recording_status="NOTICE_GIVEN"), full_operator(), "NOT_RECORDED"),
            ("declined", valid_recording(recording_status="DECLINED"), full_operator(), "NOT_RECORDED"),
            ("policy_false", valid_recording(recording_policy={"recording": False}), full_operator(), "CONSENT_REQUIRED"),
            ("policy_int_one", valid_recording(recording_policy={"recording": 1}), full_operator(), "CONSENT_REQUIRED"),
            ("policy_unknown_key", valid_recording(recording_policy={"recording": True, "extra": True}), full_operator(), "CONSENT_REQUIRED"),
            ("policy_blank_notice", valid_recording(recording_policy={"recording": True, "notice_version": "  "}), full_operator(), "CONSENT_REQUIRED"),
            ("missing_consent", valid_recording(recording_consent_ref=None), full_operator(), "CONSENT_REQUIRED"),
            ("revoked_consent", valid_recording(consent_revoked=True), full_operator(), "CONSENT_REQUIRED"),
            ("redacted_status", valid_recording(recording_status="REDACTED"), full_operator(), "REDACTED"),
            ("redacted_retention", valid_recording(retention="REDACTED"), full_operator(), "REDACTED"),
            ("metadata_only", valid_recording(retention="METADATA_ONLY"), full_operator(), "METADATA_ONLY"),
            ("expired_retention", valid_recording(retention="EXPIRED"), full_operator(), "EXPIRED"),
            ("expired_boundary", valid_recording(expires_at=NOW), full_operator(), "EXPIRED"),
            ("expired_past", valid_recording(expires_at=EARLIER), full_operator(), "EXPIRED"),
            ("missing_audio_ref", valid_recording(audio_ref=None), full_operator(), "UNAVAILABLE"),
        ]
        for label, rec, viewer, expected_status in cases:
            with self.subTest(case=label):
                proj = project_workbench_timeline(
                    thread,
                    viewer=viewer,
                    environment="MOCK",
                    now=NOW,
                    recording_access=[] if rec is None else [rec],
                )
                tr = next((e for e in proj["events"] if e["event_id"] == uid(42)), None)
                if expected_status is None:
                    self.assertIsNone(tr)
                else:
                    self.assertIsNotNone(tr)
                    self.assertFalse(tr["audio"]["playable"])
                    self.assertIsNone(tr["audio"]["audio_ref"])
                    self.assertEqual(tr["audio"]["access_status"], expected_status)

    def test_expired_and_metadata_only_content_never_restored(self):
        thread_10 = make_thread_10()
        # Attempt to override schema METADATA_ONLY back to RETAINED must fail to restore content_ref
        proj_10 = project_workbench_timeline(
            thread_10,
            viewer=full_operator(),
            environment="MOCK",
            now=NOW,
            content_retentions=[ContentRetention(tenant_id=TENANT, event_id=uid(43), retention="RETAINED")],
        )
        tr_10 = next(e for e in proj_10["events"] if e["event_id"] == uid(43))
        self.assertEqual(tr_10["retention"], "METADATA_ONLY")
        self.assertFalse(tr_10["content_available"])
        self.assertIsNone(tr_10["content_ref"])

        thread_11 = make_mixed_thread_11()
        retentions = [
            ContentRetention(tenant_id=TENANT, event_id=uid(41), expires_at=NOW),
            ContentRetention(tenant_id=TENANT, event_id=uid(42), retention="REDACTED"),
            ContentRetention(tenant_id=TENANT, event_id=uid(43), expires_at=LATER),
        ]
        proj_11 = project_workbench_timeline(
            thread_11,
            viewer=full_operator(),
            environment="MOCK",
            now=NOW,
            content_retentions=retentions,
        )
        ev_map = {e["event_id"]: e for e in proj_11["events"]}
        self.assertEqual(ev_map[uid(41)]["retention"], "EXPIRED")
        self.assertFalse(ev_map[uid(41)]["content_available"])
        self.assertIsNone(ev_map[uid(41)]["content_ref"])
        self.assertEqual(ev_map[uid(42)]["retention"], "REDACTED")
        self.assertFalse(ev_map[uid(42)]["content_available"])
        self.assertIsNone(ev_map[uid(42)]["content_ref"])
        self.assertEqual(ev_map[uid(43)]["retention"], "RETAINED")
        self.assertTrue(ev_map[uid(43)]["content_available"])
        self.assertEqual(ev_map[uid(43)]["content_ref"], ref(63))

    def test_stale_owner_epoch_and_expired_lease(self):
        thread = make_mixed_thread_11()
        human_lease = make_lease(
            state="HUMAN_ACTIVE",
            owner=ref(53),
            owner_epoch=2,
            handoff_attempt=ref(901),
            accepted_evidence=ref(902),
            connected_evidence=ref(903),
        )
        proj = project_workbench_timeline(
            thread, viewer=full_operator(), environment="MOCK", now=NOW, lease=human_lease,
        )
        ev_map = {e["event_id"]: e for e in proj["events"]}
        self.assertEqual(ev_map[uid(43)]["owner_epoch_status"], "STALE")
        self.assertEqual(ev_map[uid(43)]["delivery_summary"]["status"], "UNKNOWN")
        self.assertFalse(ev_map[uid(43)]["delivery_summary"]["confirmed"])
        self.assertEqual(ev_map[uid(45)]["owner_epoch_status"], "CURRENT")

        # Expired lease marks EXPIRED and human_connected=False
        expired_lease = make_lease(
            state="HUMAN_ACTIVE",
            owner=ref(53),
            owner_epoch=2,
            expires_at=NOW,
            handoff_attempt=ref(901),
            accepted_evidence=ref(902),
            connected_evidence=ref(903),
        )
        proj_exp = project_workbench_timeline(
            thread, viewer=full_operator(), environment="MOCK", now=NOW, lease=expired_lease,
        )
        self.assertEqual(proj_exp["header"]["ownership"]["state"], "EXPIRED")
        self.assertFalse(proj_exp["header"]["ownership"]["lease_active"])
        self.assertFalse(proj_exp["header"]["ownership"]["human_connected"])

        # Event epoch greater than lease epoch rejected
        with self.assertRaisesRegex(ValueError, "owner_epoch"):
            project_workbench_timeline(
                thread,
                viewer=full_operator(),
                environment="MOCK",
                now=NOW,
                lease=make_lease(state="AI_ACTIVE", owner_epoch=1),
            )

    def test_missing_delivery_and_connection_evidence(self):
        thread = make_mixed_thread_11()
        # Non-delivered statuses never confirm delivery
        for status, ext in (("QUEUED", None), ("ACCEPTED", "ext-1"), ("FAILED", "ext-1"), ("UNKNOWN", "ext-1")):
            with self.subTest(delivery_status=status):
                t = make_mixed_thread_11()
                t["events"] = t["events"][:6]
                t["revision"] = 6
                del_ev = t["events"][5]["delivery"]
                del_ev["status"] = status
                if ext is None:
                    del_ev.pop("external_ref", None)
                else:
                    del_ev["external_ref"] = ext
                proj = project_workbench_timeline(
                    t, viewer=full_operator(), environment="MOCK", now=NOW,
                )
                human_ev = next(e for e in proj["events"] if e["event_id"] == uid(45))
                self.assertEqual(human_ev["delivery_summary"]["status"], status)
                self.assertFalse(human_ev["delivery_summary"]["confirmed"])
                self.assertFalse(human_ev["delivery_summary"]["work_notification_verified"])

        # HUMAN_REQUESTED / HUMAN_QUEUED / AI_RESUME_PENDING never report human_connected
        for state in ("HUMAN_REQUESTED", "HUMAN_QUEUED"):
            lease = make_lease(state=state, owner_epoch=2, handoff_attempt=ref(901))
            proj = project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW, lease=lease,
            )
            self.assertFalse(proj["header"]["ownership"]["human_connected"])
        pending_lease = make_lease(
            state="AI_RESUME_PENDING", owner_epoch=2,
            handoff_attempt=ref(901), accepted_evidence=ref(902), connected_evidence=ref(903),
        )
        proj_pending = project_workbench_timeline(
            thread, viewer=full_operator(), environment="MOCK", now=NOW, lease=pending_lease,
        )
        self.assertFalse(proj_pending["header"]["ownership"]["human_connected"])

        # HUMAN_ACTIVE without evidence rejected
        with self.assertRaisesRegex(ValueError, "handoff evidence"):
            project_workbench_timeline(
                thread,
                viewer=full_operator(),
                environment="MOCK",
                now=NOW,
                lease=make_lease(state="HUMAN_ACTIVE", owner_epoch=2, handoff_attempt=ref(901)),
            )

        # TRANSFERRING session and ACTIVE session without verified ConnectionEvidence
        proj_conn = project_workbench_timeline(
            thread,
            viewer=full_operator(),
            environment="MOCK",
            now=NOW,
            connection_evidences=[
                ConnectionEvidence(
                    tenant_id=TENANT, session_id=uid(34),
                    evidence_ref=ref(911), provider_result_ref="ringing",
                    connected_at=EARLIER, verified=True,
                ),
                ConnectionEvidence(
                    tenant_id=TENANT, session_id=uid(31),
                    evidence_ref=ref(912), provider_result_ref="unverified",
                    connected_at=EARLIER, verified=False,
                ),
                ConnectionEvidence(
                    tenant_id=TENANT, session_id=uid(33),
                    evidence_ref=ref(913), provider_result_ref="pbx-ok",
                    connected_at=EARLIER, verified=True,
                ),
            ],
        )
        sess_map = {s["session_id"]: s for s in proj_conn["sessions"]}
        self.assertFalse(sess_map[uid(34)]["connected_confirmed"])
        self.assertEqual(sess_map[uid(34)]["connection_status"], "TRANSFERRING")
        self.assertFalse(sess_map[uid(31)]["connected_confirmed"])
        self.assertEqual(sess_map[uid(31)]["connection_status"], "UNKNOWN")
        self.assertIsNone(sess_map[uid(31)]["connected_evidence_ref"])
        self.assertFalse(sess_map[uid(32)]["connected_confirmed"])
        self.assertEqual(sess_map[uid(32)]["connection_status"], "UNKNOWN")
        self.assertTrue(sess_map[uid(33)]["connected_confirmed"])
        self.assertEqual(sess_map[uid(33)]["connection_status"], "CONNECTED")
        self.assertEqual(sess_map[uid(33)]["connected_evidence_ref"], ref(913))

    def test_revocation_identity_link_and_cross_tenant_rejection(self):
        thread = make_mixed_thread_11()

        # Viewer revocation & expiry gates
        for bad_viewer in (
            full_operator(revoked=True),
            full_operator(revoked_at=EARLIER),
            full_operator(expires_at=NOW),
            full_operator(issued_at=LATER, expires_at="2026-12-20T13:00:00Z"),
            full_operator(can_read=False),
        ):
            with self.subTest(bad_viewer=bad_viewer), self.assertRaises(TimelineAccessError):
                project_workbench_timeline(thread, viewer=bad_viewer, environment="MOCK", now=NOW)

        # Revoked / expired / unverified identity link never exposes active_identity_grant
        for label, link_obj, expected_status in (
            ("revoked_at", make_identity_link(revoked_at=EARLIER), "REVOKED"),
            ("status_revoked", make_identity_link(status="REVOKED"), "REVOKED"),
            ("expired_link", make_identity_link(expires_at=NOW), "EXPIRED"),
            ("expired_challenge", make_identity_link(challenge_expires_at=NOW), "EXPIRED"),
            ("unverified", make_identity_link(status="UNVERIFIED", verified_at=None, evidence_ref_id=None), "UNVERIFIED"),
        ):
            with self.subTest(identity=label):
                proj = project_workbench_timeline(
                    thread, viewer=full_operator(), environment="MOCK", now=NOW,
                    identity_link=link_obj,
                )
                self.assertEqual(proj["header"]["identity"]["status"], expected_status)
                self.assertFalse(proj["header"]["identity"]["verified"])
                self.assertIsNone(proj["header"]["identity"]["active_identity_grant"])

        # Cross-tenant rejections across every input parameter
        other_thread = deepcopy(thread)
        other_thread["tenant_id"] = OTHER_TENANT
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(other_thread, viewer=full_operator(), environment="MOCK", now=NOW)
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                previous_thread=other_thread,
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                lease=dict(make_lease(), tenant_id=OTHER_TENANT),
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                identity_link=dict(make_identity_link(), tenant_id=OTHER_TENANT),
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                active_case=ref(2, OTHER_TENANT),
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                active_work=ref(73, OTHER_TENANT),
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                content_retentions=[ContentRetention(tenant_id=OTHER_TENANT, event_id=uid(41))],
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                recording_access=[valid_recording(tenant_id=OTHER_TENANT)],
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                recording_access=[valid_recording(audio_ref=ref(802, OTHER_TENANT))],
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                recording_access=[valid_recording(recording_consent_ref=ref(801, OTHER_TENANT))],
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                connection_evidences=[
                    ConnectionEvidence(tenant_id=OTHER_TENANT, session_id=uid(33)),
                ],
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=full_operator(), environment="MOCK", now=NOW,
                connection_evidences=[
                    ConnectionEvidence(
                        tenant_id=TENANT, session_id=uid(33),
                        evidence_ref=ref(913, OTHER_TENANT),
                        provider_result_ref="pbx-ok", connected_at=EARLIER, verified=True,
                    ),
                ],
            )

        # Nested cross-tenant ref inside thread rejected by validation.validate
        nested_bad = deepcopy(thread)
        nested_bad["events"][2]["evidence_links"][1]["evidence_ref"]["tenant_id"] = OTHER_TENANT
        with self.assertRaisesRegex(ValueError, "tenant_id"):
            project_workbench_timeline(nested_bad, viewer=full_operator(), environment="MOCK", now=NOW)


if __name__ == "__main__":
    unittest.main()
