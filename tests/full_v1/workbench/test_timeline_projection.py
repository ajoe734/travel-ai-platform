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

    def test_recording_dual_output_stricter_restriction_consistency(self):
        thread = make_mixed_thread_11()

        def _extract_audios(proj):
            voice = next(s for s in proj["sessions"] if s["session_id"] == uid(33))
            tr = next(e for e in proj["events"] if e["event_id"] == uid(42))
            return voice["audio"], tr["audio"]

        # Repro 1A: session consent revoked while event record is valid -> BOTH CONSENT_REQUIRED
        for label, recs in (
            ("session_first", [valid_recording(event_id=None, consent_revoked=True), valid_recording()]),
            ("event_first", [valid_recording(), valid_recording(event_id=None, consent_revoked=True)]),
        ):
            with self.subTest(case=label):
                proj = project_workbench_timeline(
                    thread, viewer=full_operator(), environment="MOCK", now=NOW,
                    recording_access=recs,
                )
                sess_audio, ev_audio = _extract_audios(proj)
                expected = {"playable": False, "audio_ref": None, "access_status": "CONSENT_REQUIRED"}
                self.assertEqual(sess_audio, expected)
                self.assertEqual(ev_audio, expected)

        # Repro 1B: session valid while event record expired -> BOTH EXPIRED
        for label, recs in (
            ("session_first_exp", [valid_recording(event_id=None), valid_recording(retention="EXPIRED")]),
            ("event_first_exp", [valid_recording(retention="EXPIRED"), valid_recording(event_id=None)]),
        ):
            with self.subTest(case=label):
                proj = project_workbench_timeline(
                    thread, viewer=full_operator(), environment="MOCK", now=NOW,
                    recording_access=recs,
                )
                sess_audio, ev_audio = _extract_audios(proj)
                expected = {"playable": False, "audio_ref": None, "access_status": "EXPIRED"}
                self.assertEqual(sess_audio, expected)
                self.assertEqual(ev_audio, expected)

        # Event expired with audio_ref=None while session still has ref(802) -> BOTH EXPIRED
        proj_exp_none = project_workbench_timeline(
            thread, viewer=full_operator(), environment="MOCK", now=NOW,
            recording_access=[
                valid_recording(event_id=None),
                valid_recording(retention="EXPIRED", audio_ref=None),
            ],
        )
        sess_audio, ev_audio = _extract_audios(proj_exp_none)
        expected_exp = {"playable": False, "audio_ref": None, "access_status": "EXPIRED"}
        self.assertEqual(sess_audio, expected_exp)
        self.assertEqual(ev_audio, expected_exp)

        # Conflicting allowed_purposes between session and event -> BOTH DENIED
        proj_purpose = project_workbench_timeline(
            thread, viewer=full_operator(), environment="MOCK", now=NOW,
            recording_access=[
                valid_recording(event_id=None, allowed_purposes=frozenset({"QUALITY_AUDIT"})),
                valid_recording(allowed_purposes=frozenset({"COMPLIANCE"})),
            ],
        )
        sess_audio, ev_audio = _extract_audios(proj_purpose)
        expected_denied = {"playable": False, "audio_ref": None, "access_status": "DENIED"}
        self.assertEqual(sess_audio, expected_denied)
        self.assertEqual(ev_audio, expected_denied)

        # Positive 1: consistent valid session + event -> BOTH PLAYABLE with ref(802)
        proj_ok = project_workbench_timeline(
            thread, viewer=full_operator(), environment="MOCK", now=NOW,
            recording_access=[valid_recording(event_id=None), valid_recording()],
        )
        sess_audio, ev_audio = _extract_audios(proj_ok)
        expected_ok = {"playable": True, "audio_ref": ref(802), "access_status": "PLAYABLE"}
        self.assertEqual(sess_audio, expected_ok)
        self.assertEqual(ev_audio, expected_ok)

        # Positive 2: transcript-only viewer sees transcript text while both audio outputs are DENIED
        proj_tr_only = project_workbench_timeline(
            thread, viewer=full_operator(can_play_audio=False), environment="MOCK", now=NOW,
            recording_access=[valid_recording(event_id=None), valid_recording()],
        )
        tr_ev = next(e for e in proj_tr_only["events"] if e["event_id"] == uid(42))
        self.assertEqual(tr_ev["content_ref"], ref(62))
        sess_audio, ev_audio = _extract_audios(proj_tr_only)
        self.assertEqual(sess_audio, expected_denied)
        self.assertEqual(ev_audio, expected_denied)

    def test_header_identity_and_work_case_and_pii_filtering(self):
        thread = make_mixed_thread_11()

        # Repro 2: out-of-scope case (allowed={3}) & can_view_pii=False hides case 2 identity & work 73
        repro2 = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(3)}), can_view_pii=False),
            environment="MOCK",
            now=NOW,
            identity_link=make_identity_link(),
            active_case=ref(2),
            active_work=ref(73),
        )
        self.assertEqual([e["event_id"] for e in repro2["events"]], [uid(44)])
        self.assertEqual(repro2["header"]["cases"], [ref(3)])
        self.assertIsNone(repro2["header"]["active_case"])
        self.assertEqual(repro2["header"]["active_case_status"], "UNKNOWN")
        self.assertEqual(
            repro2["header"]["identity"],
            {
                "status": "UNKNOWN",
                "verified": False,
                "method": None,
                "subject": None,
                "active_identity_grant": None,
                "authorizes_execution": False,
            },
        )
        self.assertIsNone(repro2["header"]["active_work"])
        self.assertEqual(repro2["header"]["active_work_status"], "UNKNOWN")
        self.assertEqual(repro2["header"]["works"], [])
        self.assertEqual(repro2["operations"], [])
        self.assertTrue(repro2["has_omitted_items"])

        # Out-of-scope case STILL hides identity & work even when can_view_pii=True
        out_scope_pii = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(3)}), can_view_pii=True),
            environment="MOCK",
            now=NOW,
            identity_link=make_identity_link(),
            active_case=ref(2),
            active_work=ref(73),
        )
        self.assertEqual(out_scope_pii["header"]["identity"]["status"], "UNKNOWN")
        self.assertIsNone(out_scope_pii["header"]["identity"]["subject"])
        self.assertIsNone(out_scope_pii["header"]["identity"]["active_identity_grant"])
        self.assertIsNone(out_scope_pii["header"]["active_work"])
        self.assertEqual(out_scope_pii["header"]["active_work_status"], "UNKNOWN")
        self.assertEqual(out_scope_pii["header"]["works"], [])
        self.assertTrue(out_scope_pii["has_omitted_items"])

        # In-scope case WITHOUT PII: keeps VERIFIED status & method, redacts subject/grant (header & event)
        in_scope_no_pii = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(2)}), can_view_pii=False),
            environment="MOCK",
            now=NOW,
            identity_link=make_identity_link(),
            active_case=ref(2),
            active_work=ref(73),
        )
        self.assertEqual(in_scope_no_pii["header"]["identity"]["status"], "VERIFIED")
        self.assertTrue(in_scope_no_pii["header"]["identity"]["verified"])
        self.assertEqual(in_scope_no_pii["header"]["identity"]["method"], "OTP")
        self.assertIsNone(in_scope_no_pii["header"]["identity"]["subject"])
        self.assertIsNone(in_scope_no_pii["header"]["identity"]["active_identity_grant"])
        ev_41 = next(e for e in in_scope_no_pii["events"] if e["event_id"] == uid(41))
        self.assertIsNone(ev_41["identity_grant"])
        self.assertEqual(in_scope_no_pii["header"]["active_case"], ref(2))
        self.assertEqual(in_scope_no_pii["header"]["active_case_status"], "KNOWN")
        self.assertEqual(in_scope_no_pii["header"]["active_work"], ref(73))
        self.assertEqual(in_scope_no_pii["header"]["active_work_status"], "KNOWN")
        self.assertEqual(in_scope_no_pii["header"]["works"], [ref(73)])
        self.assertTrue(in_scope_no_pii["has_omitted_items"])

        # In-scope case WITH PII (positive): exposes verified identity, grant, active_work & works
        in_scope_pii = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(2)}), can_view_pii=True),
            environment="MOCK",
            now=NOW,
            identity_link=make_identity_link(),
            active_case=ref(2),
            active_work=ref(73),
        )
        self.assertEqual(in_scope_pii["header"]["identity"]["status"], "VERIFIED")
        self.assertEqual(in_scope_pii["header"]["identity"]["subject"], ref(51))
        self.assertEqual(in_scope_pii["header"]["identity"]["active_identity_grant"], ref(605))
        self.assertEqual(in_scope_pii["header"]["active_work"], ref(73))
        self.assertEqual(in_scope_pii["header"]["active_work_status"], "KNOWN")
        self.assertEqual(in_scope_pii["header"]["works"], [ref(73)])

        # Unknown work case association under case scope -> UNKNOWN & omitted from works
        unknown_work = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(3)})),
            environment="MOCK",
            now=NOW,
            active_work=ref(79),
        )
        self.assertIsNone(unknown_work["header"]["active_work"])
        self.assertEqual(unknown_work["header"]["active_work_status"], "UNKNOWN")
        self.assertEqual(unknown_work["header"]["works"], [])
        self.assertTrue(unknown_work["has_omitted_items"])

        # Explicit trusted active_work_case: allowed vs disallowed vs conflict vs cross-tenant vs orphan
        allowed_explicit = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(3)})),
            environment="MOCK",
            now=NOW,
            active_work=ref(79),
            active_work_case=ref(3),
        )
        self.assertEqual(allowed_explicit["header"]["active_work"], ref(79))
        self.assertEqual(allowed_explicit["header"]["active_work_status"], "KNOWN")
        self.assertEqual(allowed_explicit["header"]["works"], [ref(79)])

        denied_explicit = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(3)})),
            environment="MOCK",
            now=NOW,
            active_work=ref(79),
            active_work_case=ref(2),
        )
        self.assertIsNone(denied_explicit["header"]["active_work"])
        self.assertEqual(denied_explicit["header"]["active_work_status"], "UNKNOWN")
        self.assertEqual(denied_explicit["header"]["works"], [])
        self.assertTrue(denied_explicit["has_omitted_items"])

        with self.assertRaisesRegex(ValueError, "conflicts"):
            project_workbench_timeline(
                thread,
                viewer=full_operator(),
                environment="MOCK",
                now=NOW,
                active_work=ref(73),
                active_work_case=ref(3),
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread,
                viewer=full_operator(),
                environment="MOCK",
                now=NOW,
                active_work=ref(79),
                active_work_case=ref(3, OTHER_TENANT),
            )
        with self.assertRaisesRegex(ValueError, "requires active_work"):
            project_workbench_timeline(
                thread,
                viewer=full_operator(),
                environment="MOCK",
                now=NOW,
                active_work_case=ref(3),
            )

        # Customer viewer never sees internal active_work, works, subject or identity grant
        cust = project_workbench_timeline(
            thread,
            viewer=customer_viewer(),
            environment="MOCK",
            now=NOW,
            identity_link=make_identity_link(),
            active_work=ref(73),
        )
        self.assertIsNone(cust["header"]["active_work"])
        self.assertEqual(cust["header"]["active_work_status"], "UNKNOWN")
        self.assertEqual(cust["header"]["works"], [])
        self.assertIsNone(cust["header"]["identity"]["subject"])
        self.assertIsNone(cust["header"]["identity"]["active_identity_grant"])
        self.assertTrue(cust["has_omitted_items"])

    def test_multi_segment_session_recording_restriction_consistency(self):
        thread = make_mixed_thread_11()
        seg2 = deepcopy(thread["events"][1])
        seg2.update(
            event_id=uid(49),
            sequence=9,
            aggregate_version=9,
            channel_sequence=2,
            source_event_id="asr-2",
            content_ref=ref(69),
        )
        seg2["segment"].update(sequence=2, start_ms=1200, end_ms=2400)
        thread["events"].append(seg2)
        thread["revision"] = 9

        def _extract_three(proj):
            voice = next(s for s in proj["sessions"] if s["session_id"] == uid(33))
            tr1 = next(e for e in proj["events"] if e["event_id"] == uid(42))
            tr2 = next(e for e in proj["events"] if e["event_id"] == uid(49))
            return voice["audio"], tr1["audio"], tr2["audio"]

        expected_exp = {"playable": False, "audio_ref": None, "access_status": "EXPIRED"}
        expected_red = {"playable": False, "audio_ref": None, "access_status": "REDACTED"}
        expected_ok = {"playable": True, "audio_ref": ref(802), "access_status": "PLAYABLE"}
        expected_denied = {"playable": False, "audio_ref": None, "access_status": "DENIED"}

        negative_cases = (
            ("expired_fwd", [valid_recording(event_id=None), valid_recording(retention="EXPIRED", audio_ref=None)], expected_exp),
            ("expired_rev", [valid_recording(retention="EXPIRED", audio_ref=None), valid_recording(event_id=None)], expected_exp),
            ("clock_expired_fwd", [valid_recording(event_id=None), valid_recording(expires_at=NOW, audio_ref=None)], expected_exp),
            ("clock_expired_rev", [valid_recording(expires_at=NOW, audio_ref=None), valid_recording(event_id=None)], expected_exp),
            ("redacted_fwd", [valid_recording(event_id=None), valid_recording(retention="REDACTED", audio_ref=None)], expected_red),
            ("explicit_seg2_same_audio", [
                valid_recording(event_id=None),
                valid_recording(event_id=uid(49)),
                valid_recording(retention="EXPIRED", audio_ref=None),
            ], expected_exp),
        )
        for label, recs, expected in negative_cases:
            with self.subTest(case=label):
                proj = project_workbench_timeline(
                    thread, viewer=full_operator(), environment="MOCK", now=NOW,
                    recording_access=recs,
                )
                for outlet in _extract_three(proj):
                    self.assertEqual(outlet, expected)

        # Positive: valid session-only record makes all 3 outlets PLAYABLE
        proj_ok = project_workbench_timeline(
            thread, viewer=full_operator(), environment="MOCK", now=NOW,
            recording_access=[valid_recording(event_id=None)],
        )
        for outlet in _extract_three(proj_ok):
            self.assertEqual(outlet, expected_ok)

        # Positive: transcript-only viewer keeps both segments' content_ref while all 3 audio outlets are DENIED
        proj_tr_only = project_workbench_timeline(
            thread, viewer=full_operator(can_play_audio=False), environment="MOCK", now=NOW,
            recording_access=[valid_recording(event_id=None)],
        )
        tr1_ev = next(e for e in proj_tr_only["events"] if e["event_id"] == uid(42))
        tr2_ev = next(e for e in proj_tr_only["events"] if e["event_id"] == uid(49))
        self.assertEqual(tr1_ev["content_ref"], ref(62))
        self.assertEqual(tr2_ev["content_ref"], ref(69))
        for outlet in _extract_three(proj_tr_only):
            self.assertEqual(outlet, expected_denied)

    def test_traveler_visible_tool_receipt_internal_field_isolation(self):
        thread = make_mixed_thread_11()
        thread["events"][-1]["visibility"] = "traveler_visible"

        # Customer viewer: keeps public event/content_ref, hides all internal Work/operation/governance fields
        cust = project_workbench_timeline(
            thread, viewer=customer_viewer(), environment="MOCK", now=NOW, active_work=ref(73),
        )
        self.assertEqual(cust["view_state"], "PARTIAL")
        self.assertTrue(cust["has_omitted_items"])
        self.assertEqual(cust["header"]["works"], [])
        self.assertIsNone(cust["header"]["active_work"])
        self.assertEqual(cust["header"]["active_work_status"], "UNKNOWN")
        self.assertEqual(cust["operations"], [])
        ev48_cust = next(e for e in cust["events"] if e["event_id"] == uid(48))
        self.assertEqual(ev48_cust["event_type"], "TOOL_RECEIPT")
        self.assertEqual(ev48_cust["visibility"], "traveler_visible")
        self.assertTrue(ev48_cust["content_available"])
        self.assertEqual(ev48_cust["content_ref"], ref(68))
        self.assertEqual(ev48_cust["content_hash"], "8" * 64)
        self.assertEqual(ev48_cust["retention"], "RETAINED")
        for field in ("work", "task", "operation", "business_key", "request_hash", "approval", "identity_grant"):
            self.assertIsNone(ev48_cust[field], f"customer should not see {field}")
        ev43_cust = next(e for e in cust["events"] if e["event_id"] == uid(43))
        ev45_cust = next(e for e in cust["events"] if e["event_id"] == uid(45))
        self.assertIsNone(ev43_cust["proposal"])
        self.assertIsNone(ev43_cust["proposal_revision"])
        self.assertIsNone(ev45_cust["approval"])

        # Employee without internal permission (both flags / either flag missing)
        no_internal_viewers = (
            ("neither", full_operator(
                allowed_visibilities=frozenset({"traveler_visible"}),
                can_view_internal_notes=False,
                can_view_pii=False,
                can_view_transcript=False,
                can_play_audio=False,
            )),
            ("missing_notes_flag", full_operator(
                allowed_visibilities=frozenset({"traveler_visible", "internal"}),
                can_view_internal_notes=False,
            )),
            ("missing_internal_visibility", full_operator(
                allowed_visibilities=frozenset({"traveler_visible"}),
                can_view_internal_notes=True,
            )),
        )
        for label, viewer in no_internal_viewers:
            with self.subTest(no_internal=label):
                proj = project_workbench_timeline(thread, viewer=viewer, environment="MOCK", now=NOW)
                self.assertEqual(proj["view_state"], "PARTIAL")
                self.assertTrue(proj["has_omitted_items"])
                self.assertEqual(proj["header"]["works"], [])
                self.assertEqual(proj["operations"], [])
                ev48 = next(e for e in proj["events"] if e["event_id"] == uid(48))
                self.assertEqual(ev48["content_ref"], ref(68))
                for field in ("work", "task", "operation", "business_key", "request_hash", "approval"):
                    self.assertIsNone(ev48[field], f"{label} should not see {field}")

        # Positive: full authorized employee sees Work, operation, and internal fields
        op_full = project_workbench_timeline(
            thread, viewer=full_operator(), environment="MOCK", now=NOW,
        )
        self.assertEqual(op_full["header"]["works"], [ref(73)])
        self.assertEqual(len(op_full["operations"]), 1)
        self.assertEqual(op_full["operations"][0], {
            "operation": "book",
            "business_key": "booking:create:74",
            "task_id": uid(74),
            "work_id": uid(73),
            "case_id": uid(2),
            "request_hash": "f" * 64,
            "transaction_status": "UNKNOWN",
            "authorizes_execution": False,
        })
        ev48_full = next(e for e in op_full["events"] if e["event_id"] == uid(48))
        self.assertEqual(ev48_full["work"], ref(73))
        self.assertEqual(ev48_full["task"], ref(74))
        self.assertEqual(ev48_full["operation"], "book")
        self.assertEqual(ev48_full["business_key"], "booking:create:74")
        self.assertEqual(ev48_full["request_hash"], "f" * 64)
        self.assertEqual(ev48_full["approval"], ref(720))
        self.assertEqual(ev48_full["identity_grant"], ref(605))
        self.assertEqual(ev48_full["content_ref"], ref(68))

        # Positive: authorized internal employee without PII keeps Work/op/approval, redacts identity_grant
        op_no_pii = project_workbench_timeline(
            thread,
            viewer=full_operator(
                allowed_visibilities=frozenset({"traveler_visible", "internal"}),
                can_view_internal_notes=True,
                can_view_pii=False,
                can_view_transcript=False,
                can_play_audio=False,
            ),
            environment="MOCK",
            now=NOW,
        )
        self.assertEqual(op_no_pii["header"]["works"], [ref(73)])
        self.assertEqual(len(op_no_pii["operations"]), 1)
        ev48_no_pii = next(e for e in op_no_pii["events"] if e["event_id"] == uid(48))
        self.assertEqual(ev48_no_pii["work"], ref(73))
        self.assertEqual(ev48_no_pii["task"], ref(74))
        self.assertEqual(ev48_no_pii["operation"], "book")
        self.assertEqual(ev48_no_pii["business_key"], "booking:create:74")
        self.assertEqual(ev48_no_pii["request_hash"], "f" * 64)
        self.assertEqual(ev48_no_pii["approval"], ref(720))
        self.assertIsNone(ev48_no_pii["identity_grant"])

        # Case-scoped authorized employee: in-scope exposes Work/op, out-of-scope hides event/Work/op
        in_scope = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(2)})),
            environment="MOCK",
            now=NOW,
        )
        self.assertEqual(in_scope["header"]["works"], [ref(73)])
        self.assertEqual(len(in_scope["operations"]), 1)
        ev48_in_scope = next(e for e in in_scope["events"] if e["event_id"] == uid(48))
        self.assertEqual(ev48_in_scope["work"], ref(73))
        self.assertEqual(ev48_in_scope["task"], ref(74))

        out_scope = project_workbench_timeline(
            thread,
            viewer=full_operator(allowed_case_ids=frozenset({uid(3)})),
            environment="MOCK",
            now=NOW,
        )
        self.assertEqual(out_scope["header"]["works"], [])
        self.assertEqual(out_scope["operations"], [])
        self.assertNotIn(uid(48), [e["event_id"] for e in out_scope["events"]])
        self.assertTrue(out_scope["has_omitted_items"])

        # Formal ConversationThread validator rejects a single Work bound to two different cases
        shared_work_thread = deepcopy(thread)
        extra_receipt = deepcopy(shared_work_thread["events"][-1])
        extra_receipt.update(
            event_id=uid(49),
            case=ref(3),
            sequence=9,
            aggregate_version=9,
            channel_sequence=4,
            occurred_at="2026-12-20T10:09:00Z",
            source_event_id="exec-2",
            content_ref=ref(69),
            content_hash="9" * 64,
            task=ref(75),
            business_key="booking:create:75",
        )
        shared_work_thread["events"].append(extra_receipt)
        shared_work_thread["revision"] = 9
        with self.assertRaisesRegex(ValueError, "^work$"):
            project_workbench_timeline(
                shared_work_thread,
                viewer=full_operator(allowed_case_ids=frozenset({uid(2)})),
                environment="MOCK",
                now=NOW,
            )

    def test_shared_content_ref_restriction_merging(self):
        def _make_alias_thread(content_ref=None):
            t = make_mixed_thread_11()
            e49 = deepcopy(t["events"][0])
            e49.update(
                event_id=uid(49),
                sequence=9,
                aggregate_version=9,
                channel_sequence=4,
                source_event_id="line-2",
            )
            if content_ref is not None:
                e49["content_ref"] = content_ref
            t["events"].append(e49)
            t["revision"] = 9
            return t

        def _summary_map(proj):
            return {
                e["event_id"]: (e["retention"], e["content_available"], e["content_ref"])
                for e in proj["events"]
            }

        # 1 & 2: Restriction on earlier event (uid(41)) or later event (uid(49))
        for target_id in (uid(41), uid(49)):
            for label, flag, expected in (
                ("expires_at_now", dict(expires_at=NOW), ("EXPIRED", False, None)),
                ("redacted", dict(retention="REDACTED"), ("REDACTED", False, None)),
                ("metadata_only", dict(retention="METADATA_ONLY"), ("METADATA_ONLY", False, None)),
                ("contains_pii", dict(contains_pii=True), None),
            ):
                with self.subTest(target=target_id, case=label):
                    t = _make_alias_thread()
                    proj = project_workbench_timeline(
                        t,
                        viewer=customer_viewer(),
                        environment="MOCK",
                        now=NOW,
                        content_retentions=[ContentRetention(tenant_id=TENANT, event_id=target_id, **flag)],
                    )
                    by_id = _summary_map(proj)
                    self.assertEqual(by_id.get(uid(41)), expected)
                    self.assertEqual(by_id.get(uid(49)), expected)
                    if expected is None:
                        self.assertTrue(proj["has_omitted_items"])
                        self.assertEqual(proj["view_state"], "PARTIAL")

        # 3: Combined / stricter-wins across both events in forward and reverse order
        for label, r_pair, viewer, expected in (
            (
                "later_vs_now",
                (
                    ContentRetention(tenant_id=TENANT, event_id=uid(41), expires_at=LATER),
                    ContentRetention(tenant_id=TENANT, event_id=uid(49), expires_at=NOW),
                ),
                customer_viewer(),
                ("EXPIRED", False, None),
            ),
            (
                "expired_vs_redacted",
                (
                    ContentRetention(tenant_id=TENANT, event_id=uid(41), retention="EXPIRED"),
                    ContentRetention(tenant_id=TENANT, event_id=uid(49), retention="REDACTED"),
                ),
                customer_viewer(),
                ("REDACTED", False, None),
            ),
            (
                "pii_and_expired_customer",
                (
                    ContentRetention(tenant_id=TENANT, event_id=uid(41), contains_pii=True),
                    ContentRetention(tenant_id=TENANT, event_id=uid(49), expires_at=NOW),
                ),
                customer_viewer(),
                None,
            ),
            (
                "pii_and_expired_operator",
                (
                    ContentRetention(tenant_id=TENANT, event_id=uid(41), contains_pii=True),
                    ContentRetention(tenant_id=TENANT, event_id=uid(49), expires_at=NOW),
                ),
                full_operator(),
                ("EXPIRED", False, None),
            ),
        ):
            for order_name, ordered in (("fwd", r_pair), ("rev", (r_pair[1], r_pair[0]))):
                with self.subTest(combined=label, order=order_name):
                    proj = project_workbench_timeline(
                        _make_alias_thread(),
                        viewer=viewer,
                        environment="MOCK",
                        now=NOW,
                        content_retentions=ordered,
                    )
                    by_id = _summary_map(proj)
                    self.assertEqual(by_id.get(uid(41)), expected)
                    self.assertEqual(by_id.get(uid(49)), expected)

        # 4: Out-of-order replay determinism
        for label, flag in (
            ("expires_at_now", dict(expires_at=NOW)),
            ("redacted", dict(retention="REDACTED")),
            ("contains_pii", dict(contains_pii=True)),
        ):
            with self.subTest(replay=label):
                base_thread = _make_alias_thread()
                retentions = [
                    ContentRetention(tenant_id=TENANT, event_id=uid(41), **flag),
                    ContentRetention(tenant_id=TENANT, event_id=uid(43), expires_at=LATER),
                ]
                baseline = project_workbench_timeline(
                    base_thread, viewer=customer_viewer(), environment="MOCK", now=NOW,
                    content_retentions=retentions,
                )
                shuffled = deepcopy(base_thread)
                shuffled["events"].reverse()
                shuffled["events"].append(deepcopy(base_thread["events"][0]))
                shuffled["sessions"].reverse()
                shuffled["conversations"].reverse()
                shuffled["cases"].reverse()
                rebuilt = project_workbench_timeline(
                    shuffled, viewer=customer_viewer(), environment="MOCK", now=NOW,
                    content_retentions=list(reversed(retentions)),
                )
                self.assertEqual(rebuilt, baseline)

        # 5: Authorized positive cases
        for label, viewer, retentions in (
            ("cust_unrestricted", customer_viewer(), []),
            ("op_unrestricted", full_operator(), []),
            ("cust_future_expiry", customer_viewer(), [ContentRetention(tenant_id=TENANT, event_id=uid(41), expires_at=LATER)]),
            ("op_future_expiry", full_operator(), [ContentRetention(tenant_id=TENANT, event_id=uid(41), expires_at=LATER)]),
            ("op_pii_authorized", full_operator(), [ContentRetention(tenant_id=TENANT, event_id=uid(41), contains_pii=True)]),
        ):
            with self.subTest(positive=label):
                proj = project_workbench_timeline(
                    _make_alias_thread(), viewer=viewer, environment="MOCK", now=NOW,
                    content_retentions=retentions,
                )
                by_id = _summary_map(proj)
                self.assertEqual(by_id[uid(41)], ("RETAINED", True, ref(61)))
                self.assertEqual(by_id[uid(49)], ("RETAINED", True, ref(61)))

        # 6: Different content_ref unaffected even with identical content_hash
        for label, flag, expected_41 in (
            ("expires_at_now", dict(expires_at=NOW), ("EXPIRED", False, None)),
            ("redacted", dict(retention="REDACTED"), ("REDACTED", False, None)),
            ("contains_pii", dict(contains_pii=True), None),
        ):
            with self.subTest(different_ref=label):
                t = _make_alias_thread(content_ref=ref(69))
                self.assertEqual(t["events"][0]["content_hash"], t["events"][-1]["content_hash"])
                proj = project_workbench_timeline(
                    t,
                    viewer=customer_viewer(),
                    environment="MOCK",
                    now=NOW,
                    content_retentions=[ContentRetention(tenant_id=TENANT, event_id=uid(41), **flag)],
                )
                by_id = _summary_map(proj)
                self.assertEqual(by_id.get(uid(41)), expected_41)
                self.assertEqual(by_id[uid(49)], ("RETAINED", True, ref(69)))
                self.assertEqual(by_id[uid(43)], ("RETAINED", True, ref(63)))
                self.assertEqual(by_id[uid(45)], ("RETAINED", True, ref(65)))

        # 7A: traveler_visible alias sharing ref(64) with internal event uid(44)
        t_internal = make_mixed_thread_11()
        internal_alias = deepcopy(t_internal["events"][0])
        internal_alias.update(
            event_id=uid(49),
            sequence=9,
            aggregate_version=9,
            channel_sequence=4,
            source_event_id="line-2",
            visibility="traveler_visible",
            content_ref=ref(64),
            content_hash="4" * 64,
        )
        t_internal["events"].append(internal_alias)
        t_internal["revision"] = 9

        cust_int = project_workbench_timeline(
            t_internal, viewer=customer_viewer(), environment="MOCK", now=NOW,
        )
        cust_int_ids = [e["event_id"] for e in cust_int["events"]]
        self.assertNotIn(uid(44), cust_int_ids)
        self.assertNotIn(uid(49), cust_int_ids)
        self.assertTrue(cust_int["has_omitted_items"])

        op_int = project_workbench_timeline(
            t_internal, viewer=full_operator(), environment="MOCK", now=NOW,
        )
        op_int_map = _summary_map(op_int)
        self.assertEqual(op_int_map[uid(44)], ("RETAINED", True, ref(64)))
        self.assertEqual(op_int_map[uid(49)], ("RETAINED", True, ref(64)))

        # 7B: Hidden out-of-case event uid(44) expired -> visible case 2 alias uid(49) still EXPIRED/null
        case_scoped = project_workbench_timeline(
            t_internal,
            viewer=full_operator(allowed_case_ids=frozenset({uid(2)})),
            environment="MOCK",
            now=NOW,
            content_retentions=[ContentRetention(tenant_id=TENANT, event_id=uid(44), expires_at=NOW)],
        )
        case_map = _summary_map(case_scoped)
        self.assertNotIn(uid(44), case_map)
        self.assertEqual(case_map[uid(49)], ("EXPIRED", False, None))

        # 7C: Alias sharing ref(65) with HUMAN_RESPONSE uid(45) + contains_pii on alias hides 45, 49, and DELIVERY 46/47
        t_del = make_mixed_thread_11()
        resp_alias = deepcopy(t_del["events"][0])
        resp_alias.update(
            event_id=uid(49),
            sequence=9,
            aggregate_version=9,
            channel_sequence=4,
            source_event_id="line-2",
            visibility="traveler_visible",
            content_ref=ref(65),
            content_hash="5" * 64,
        )
        t_del["events"].append(resp_alias)
        t_del["revision"] = 9

        cust_del = project_workbench_timeline(
            t_del,
            viewer=customer_viewer(),
            environment="MOCK",
            now=NOW,
            content_retentions=[ContentRetention(tenant_id=TENANT, event_id=uid(49), contains_pii=True)],
        )
        cust_del_ids = [e["event_id"] for e in cust_del["events"]]
        for hidden_id in (uid(45), uid(46), uid(47), uid(49)):
            self.assertNotIn(hidden_id, cust_del_ids)
        self.assertTrue(cust_del["has_omitted_items"])

    def test_cross_voice_session_shared_recording_restriction_consistency(self):
        def _make_two_voice_thread(s35_case=None):
            t = make_mixed_thread_11()
            s35 = dict(t["sessions"][-1], session=ref(35), provider_session_ref="voice-2")
            if s35_case is not None:
                s35["case"] = s35_case
            t["sessions"].append(s35)
            return t

        def _make_transcript_event(base_thread, *, event_id: int, session_id: int,
                                   source_event_id: str, content_ref_id: int, seg_seq: int = 2,
                                   turn_id: int | None = None):
            ev = deepcopy(base_thread["events"][1])
            ev.update(
                event_id=uid(event_id),
                session=ref(session_id),
                sequence=9,
                aggregate_version=9,
                channel_sequence=seg_seq,
                source_event_id=source_event_id,
                content_ref=ref(content_ref_id),
            )
            seg_update = dict(sequence=seg_seq, start_ms=1200, end_ms=2400)
            if turn_id is not None:
                seg_update["turn"] = ref(turn_id)
            ev["segment"].update(seg_update)
            return ev

        def _extract_audios(proj, *event_ids):
            sess_map = {s["session_id"]: s["audio"] for s in proj["sessions"] if "audio" in s}
            ev_map = {e["event_id"]: e["audio"] for e in proj["events"] if e["event_type"] == "TRANSCRIPT"}
            return sess_map, ev_map

        # 1. Codex minimal repro (forward & reverse input order)
        for label, flag, expected_status in (
            ("consent_revoked", dict(consent_revoked=True), "CONSENT_REQUIRED"),
            ("expires_at_now", dict(expires_at=NOW), "EXPIRED"),
            ("redacted", dict(retention="REDACTED"), "REDACTED"),
            ("metadata_only", dict(retention="METADATA_ONLY"), "METADATA_ONLY"),
            ("declined", dict(recording_status="DECLINED"), "NOT_RECORDED"),
            ("purpose_mismatch", dict(allowed_purposes=frozenset({"COMPLIANCE"})), "DENIED"),
        ):
            recs = [
                valid_recording(event_id=None, audio_ref=None, **flag),
                valid_recording(),
                valid_recording(session_id=uid(35), event_id=None),
            ]
            expected = {"playable": False, "audio_ref": None, "access_status": expected_status}
            projs = []
            for order_name, ordered in (("fwd", recs), ("rev", list(reversed(recs)))):
                with self.subTest(repro=label, order=order_name):
                    proj = project_workbench_timeline(
                        _make_two_voice_thread(), viewer=full_operator(), environment="MOCK",
                        now=NOW, recording_access=ordered,
                    )
                    sess_map, ev_map = _extract_audios(proj)
                    self.assertEqual(sess_map[uid(33)], expected)
                    self.assertEqual(ev_map[uid(42)], expected)
                    self.assertEqual(sess_map[uid(35)], expected)
                    projs.append(proj)
            self.assertEqual(projs[0], projs[1])

        # Independent consent on session 35 sharing the same audio_ref(802) is still blocked
        for label, flag, expected_status in (
            ("consent_revoked", dict(consent_revoked=True), "CONSENT_REQUIRED"),
            ("expires_at_now", dict(expires_at=NOW), "EXPIRED"),
            ("redacted", dict(retention="REDACTED"), "REDACTED"),
        ):
            recs = [
                valid_recording(event_id=None, audio_ref=None, **flag),
                valid_recording(),
                valid_recording(session_id=uid(35), event_id=None, recording_consent_ref=ref(809)),
            ]
            expected = {"playable": False, "audio_ref": None, "access_status": expected_status}
            for order_name, ordered in (("fwd", recs), ("rev", list(reversed(recs)))):
                with self.subTest(shared_audio_indep_consent=label, order=order_name):
                    proj = project_workbench_timeline(
                        _make_two_voice_thread(), viewer=full_operator(), environment="MOCK",
                        now=NOW, recording_access=ordered,
                    )
                    sess_map, ev_map = _extract_audios(proj)
                    self.assertEqual(sess_map[uid(33)], expected)
                    self.assertEqual(ev_map[uid(42)], expected)
                    self.assertEqual(sess_map[uid(35)], expected)

        # 2. Reverse direction: restriction on session 35 (with its own transcript uid(49))
        for label, flag, expected_status in (
            ("consent_revoked", dict(consent_revoked=True), "CONSENT_REQUIRED"),
            ("expires_at_now", dict(expires_at=NOW), "EXPIRED"),
            ("redacted", dict(retention="REDACTED"), "REDACTED"),
        ):
            t_rev = _make_two_voice_thread()
            t_rev["events"].append(
                _make_transcript_event(
                    t_rev, event_id=49, session_id=35, source_event_id="asr-v2-1",
                    content_ref_id=69, seg_seq=1, turn_id=71,
                )
            )
            t_rev["revision"] = 9
            recs = [
                valid_recording(session_id=uid(35), event_id=None, audio_ref=None, **flag),
                valid_recording(session_id=uid(35), event_id=uid(49)),
                valid_recording(event_id=None),
                valid_recording(),
            ]
            expected = {"playable": False, "audio_ref": None, "access_status": expected_status}
            for order_name, ordered in (("fwd", recs), ("rev", list(reversed(recs)))):
                with self.subTest(reverse_dir=label, order=order_name):
                    proj = project_workbench_timeline(
                        t_rev, viewer=full_operator(), environment="MOCK",
                        now=NOW, recording_access=ordered,
                    )
                    sess_map, ev_map = _extract_audios(proj)
                    self.assertEqual(sess_map[uid(33)], expected)
                    self.assertEqual(ev_map[uid(42)], expected)
                    self.assertEqual(sess_map[uid(35)], expected)
                    self.assertEqual(ev_map[uid(49)], expected)

        # 3. Same-session consent restriction without session-level (33, None)
        t_same_sess = _make_two_voice_thread()
        t_same_sess["events"].append(
            _make_transcript_event(
                t_same_sess, event_id=49, session_id=33, source_event_id="asr-2",
                content_ref_id=69, seg_seq=2,
            )
        )
        t_same_sess["revision"] = 9
        recs_no_sess_row = [
            valid_recording(event_id=uid(49), audio_ref=None, retention="REDACTED"),
            valid_recording(),
            valid_recording(session_id=uid(35), event_id=None),
        ]
        expected_red = {"playable": False, "audio_ref": None, "access_status": "REDACTED"}
        for order_name, ordered in (("fwd", recs_no_sess_row), ("rev", list(reversed(recs_no_sess_row)))):
            with self.subTest(same_session_no_session_row=order_name):
                proj = project_workbench_timeline(
                    t_same_sess, viewer=full_operator(), environment="MOCK",
                    now=NOW, recording_access=ordered,
                )
                sess_map, ev_map = _extract_audios(proj)
                self.assertEqual(ev_map[uid(42)], expected_red)
                self.assertEqual(ev_map[uid(49)], expected_red)
                self.assertEqual(sess_map[uid(35)], expected_red)

        # 4A. Different recording AND independent consent remain unaffected
        expected_803 = {"playable": True, "audio_ref": ref(803), "access_status": "PLAYABLE"}
        for label, flag, expected_status in (
            ("consent_revoked", dict(consent_revoked=True), "CONSENT_REQUIRED"),
            ("expires_at_now", dict(expires_at=NOW), "EXPIRED"),
            ("redacted", dict(retention="REDACTED"), "REDACTED"),
        ):
            recs = [
                valid_recording(event_id=None, audio_ref=None, **flag),
                valid_recording(),
                valid_recording(
                    session_id=uid(35), event_id=None,
                    audio_ref=ref(803), recording_consent_ref=ref(809),
                ),
            ]
            expected_33 = {"playable": False, "audio_ref": None, "access_status": expected_status}
            for order_name, ordered in (("fwd", recs), ("rev", list(reversed(recs)))):
                with self.subTest(different_audio_and_consent=label, order=order_name):
                    proj = project_workbench_timeline(
                        _make_two_voice_thread(), viewer=full_operator(), environment="MOCK",
                        now=NOW, recording_access=ordered,
                    )
                    sess_map, ev_map = _extract_audios(proj)
                    self.assertEqual(sess_map[uid(33)], expected_33)
                    self.assertEqual(ev_map[uid(42)], expected_33)
                    self.assertEqual(sess_map[uid(35)], expected_803)

        # 4B. Cross-session shared consent_ref(801) with different audio_ref(803)
        recs_shared_consent_revoked = [
            valid_recording(event_id=None, audio_ref=None, consent_revoked=True),
            valid_recording(),
            valid_recording(
                session_id=uid(35), event_id=None,
                audio_ref=ref(803), recording_consent_ref=ref(801),
            ),
        ]
        expected_consent = {"playable": False, "audio_ref": None, "access_status": "CONSENT_REQUIRED"}
        for order_name, ordered in (("fwd", recs_shared_consent_revoked), ("rev", list(reversed(recs_shared_consent_revoked)))):
            with self.subTest(shared_consent_revoked=order_name):
                proj = project_workbench_timeline(
                    _make_two_voice_thread(), viewer=full_operator(), environment="MOCK",
                    now=NOW, recording_access=ordered,
                )
                sess_map, ev_map = _extract_audios(proj)
                self.assertEqual(sess_map[uid(33)], expected_consent)
                self.assertEqual(ev_map[uid(42)], expected_consent)
                self.assertEqual(sess_map[uid(35)], expected_consent)

        recs_shared_consent_expired = [
            valid_recording(event_id=None, audio_ref=None, expires_at=NOW),
            valid_recording(),
            valid_recording(
                session_id=uid(35), event_id=None,
                audio_ref=ref(803), recording_consent_ref=ref(801),
            ),
        ]
        expected_exp = {"playable": False, "audio_ref": None, "access_status": "EXPIRED"}
        for order_name, ordered in (("fwd", recs_shared_consent_expired), ("rev", list(reversed(recs_shared_consent_expired)))):
            with self.subTest(shared_consent_expired_diff_audio=order_name):
                proj = project_workbench_timeline(
                    _make_two_voice_thread(), viewer=full_operator(), environment="MOCK",
                    now=NOW, recording_access=ordered,
                )
                sess_map, ev_map = _extract_audios(proj)
                self.assertEqual(sess_map[uid(33)], expected_exp)
                self.assertEqual(ev_map[uid(42)], expected_exp)
                self.assertEqual(sess_map[uid(35)], expected_803)

        # 5. Full-authorized positive cases
        recs_ok = [
            valid_recording(event_id=None),
            valid_recording(),
            valid_recording(session_id=uid(35), event_id=None),
        ]
        expected_802 = {"playable": True, "audio_ref": ref(802), "access_status": "PLAYABLE"}
        for order_name, ordered in (("fwd", recs_ok), ("rev", list(reversed(recs_ok)))):
            with self.subTest(all_authorized=order_name):
                proj = project_workbench_timeline(
                    _make_two_voice_thread(), viewer=full_operator(), environment="MOCK",
                    now=NOW, recording_access=ordered,
                )
                sess_map, ev_map = _extract_audios(proj)
                self.assertEqual(sess_map[uid(33)], expected_802)
                self.assertEqual(ev_map[uid(42)], expected_802)
                self.assertEqual(sess_map[uid(35)], expected_802)

        proj_tr_only = project_workbench_timeline(
            _make_two_voice_thread(), viewer=full_operator(can_play_audio=False),
            environment="MOCK", now=NOW, recording_access=recs_ok,
        )
        tr_ev = next(e for e in proj_tr_only["events"] if e["event_id"] == uid(42))
        self.assertEqual(tr_ev["content_ref"], ref(62))
        expected_denied = {"playable": False, "audio_ref": None, "access_status": "DENIED"}
        sess_map, ev_map = _extract_audios(proj_tr_only)
        self.assertEqual(sess_map[uid(33)], expected_denied)
        self.assertEqual(ev_map[uid(42)], expected_denied)
        self.assertEqual(sess_map[uid(35)], expected_denied)

        # 6. Hidden out-of-case session restriction still blocks visible session sharing audio_ref(802)
        for label, flag, expected_status in (
            ("consent_revoked", dict(consent_revoked=True), "CONSENT_REQUIRED"),
            ("expires_at_now", dict(expires_at=NOW), "EXPIRED"),
            ("redacted", dict(retention="REDACTED"), "REDACTED"),
        ):
            with self.subTest(hidden_out_of_case=label):
                t_case = _make_two_voice_thread(s35_case=ref(3))
                proj = project_workbench_timeline(
                    t_case,
                    viewer=full_operator(allowed_case_ids=frozenset({uid(3)})),
                    environment="MOCK",
                    now=NOW,
                    recording_access=[
                        valid_recording(event_id=None, audio_ref=None, **flag),
                        valid_recording(),
                        valid_recording(session_id=uid(35), event_id=None),
                    ],
                )
                sess_map, ev_map = _extract_audios(proj)
                self.assertNotIn(uid(33), sess_map)
                self.assertNotIn(uid(42), ev_map)
                self.assertEqual(
                    sess_map[uid(35)],
                    {"playable": False, "audio_ref": None, "access_status": expected_status},
                )
                self.assertTrue(proj["has_omitted_items"])


if __name__ == "__main__":
    unittest.main()
