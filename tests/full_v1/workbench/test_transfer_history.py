"""FV1-INTERACTION-TIMELINE-DEV-2 唯讀投影回歸：CLOSED 會話的可信接通歷史。

延續 tests/full_v1/workbench/test_timeline_projection.py 的既有投影回歸，專注在
``services.conversations.timeline_projection.project_workbench_timeline`` 如何
把「目前是否仍連線」和「已驗證的接通歷史收據」分開保留：CLOSED 會話永遠不再
顯示為目前連線（``connection_status`` 不會是 ``CONNECTED``），但已驗證的證據仍
須保留接通引用、供應商結果與時間；未驗證、空白引用、缺漏欄位、非
CLOSED/ACTIVE 狀態、時間超前與跨租戶資料皆不可冒充可信接通歷史。

以合成 UUID 與時間戳驗證投影純函式本身，不連接資料庫、HTTP 服務、瀏覽器或
外部供應商；``services/conversations/transfer_evidence.py`` 如何從持久化資料
組出可信 ``ConnectionEvidence`` 由 tests/db/full_v1_workbench/test_transfer_history.py
的 PostgreSQL 案例驗證。
"""
from dataclasses import replace
from datetime import datetime
from unittest.mock import Mock
from uuid import UUID

from psycopg.pq import TransactionStatus
from services.conversations.transfer_evidence import read_transfer_connection_evidence
import unittest

from services.conversations.timeline_projection import (
    ConnectionEvidence,
    TimelineAccessError,
    ViewerAccess,
    project_workbench_timeline,
)


def uid(n: int) -> str:
    return str(UUID(int=n))


TENANT = uid(1)
OTHER_TENANT = uid(999)
NOW = "2026-12-21T11:00:00Z"
CONNECTED_AT = "2026-12-21T10:45:00+00:00"
FUTURE = "2026-12-21T11:30:00Z"
BASE_10 = dict(schema_version="1.0", tenant_id=TENANT)
BASE_11 = dict(schema_version="1.1", tenant_id=TENANT)


def ref(n: int, tenant_id: str = TENANT) -> dict:
    return dict(tenant_id=tenant_id, id=uid(n))


def operator() -> ViewerAccess:
    return ViewerAccess(
        tenant_id=TENANT, viewer_id=uid(500), viewer_kind="EMPLOYEE", can_read=True,
        allowed_visibilities=frozenset({"traveler_visible", "internal", "restricted"}),
        can_view_internal_notes=True, can_view_pii=True, can_view_transcript=True,
    )


def make_voice_thread(session_status: str) -> dict:
    """單一 VOICE session 的最小合法主線，session 狀態由呼叫端指定。"""
    return dict(
        BASE_11,
        thread=ref(4),
        revision=1,
        environment="MOCK",
        cases=[ref(2)],
        conversations=[
            dict(BASE_10, conversation=ref(13), channel_type="VOICE",
                 external_ref="voice-room", account=ref(23)),
        ],
        sessions=[
            dict(BASE_10, session=ref(33), conversation=ref(13),
                 provider_session_ref="sess-voice", status=session_status, case=ref(2)),
        ],
        events=[
            dict(
                BASE_11, event_id=uid(41), session=ref(33), case=ref(2),
                sequence=1, aggregate_version=1, channel_sequence=1,
                occurred_at="2026-12-21T10:00:00Z", received_at=NOW,
                causation_id=None, correlation_id=uid(50),
                actor=dict(actor_kind="CUSTOMER", actor_id=uid(51)),
                visibility="traveler_visible", event_type="INBOUND_MESSAGE",
                producer="voice-gw", source_event_id="evidence-seed",
                content_ref=None, content_hash="0" * 64, retention="METADATA_ONLY",
            ),
        ],
    )


def trusted_evidence(*, initial=1, observed=1, ownership="TRANSFERRED",
                     snapshot=1, current=2, status="CLOSED", handed_back=False):
    """只模擬 PG 回傳列，逐筆核對與投影走正式入口。"""
    conn = Mock()
    conn.info.transaction_status = TransactionStatus.INTRANS
    payload = dict(session_id=uid(33), case_id=uid(2), ownership=ownership,
                   case_owner_revision=initial, owner_revision=observed)
    owner = dict(actor_kind="HUMAN_MERCHANT", actor_id="transfer:" + uid(913))
    if handed_back:
        owner = dict(actor_kind="AI_AGENT", actor_id=uid(71))
    row = (uid(33), "CONNECTED", "answered", uid(2), status, snapshot, "sess-voice",
           current, owner, 1, "1", uid(33), payload, datetime.fromisoformat(CONNECTED_AT),
           datetime.fromisoformat(NOW), handed_back)
    conn.execute.return_value.fetchone.return_value = (TENANT,)
    conn.execute.return_value.fetchall.return_value = [row]
    return read_transfer_connection_evidence(conn, tenant_id=TENANT, transfer_id=uid(913))


def _session(proj: dict) -> dict:
    (item,) = proj["sessions"]
    return item


class TrustedClosedHistoryTest(unittest.TestCase):
    def test_closed_session_preserves_trusted_history_without_live_connection(self):
        """驗收：可信 CLOSED 會話保留接通引用、供應商結果與時間，且不顯示為目前仍連線。"""
        thread = make_voice_thread("CLOSED")
        proj = project_workbench_timeline(
            thread, viewer=operator(), environment="MOCK", now=NOW,
            connection_evidences=[trusted_evidence()],
        )
        item = _session(proj)
        self.assertEqual(item["raw_status"], "CLOSED")
        self.assertEqual(item["connection_status"], "CLOSED")
        self.assertNotEqual(item["connection_status"], "CONNECTED")
        self.assertFalse(item["connected_confirmed"])
        self.assertEqual(item["connected_evidence_ref"], ref(913))
        self.assertEqual(item["provider_result_ref"], "answered")
        self.assertEqual(item["connected_at"], CONNECTED_AT)

    def test_handback_never_converts_history_to_live_connection(self):
        before = trusted_evidence()
        after = trusted_evidence(snapshot=3, current=3, status="ACTIVE", handed_back=True)
        self.assertEqual(before, after)
        item = _session(project_workbench_timeline(
            make_voice_thread("ACTIVE"), viewer=operator(), environment="MOCK", now=NOW,
            connection_evidences=[before, after],
        ))
        self.assertEqual(item["connection_status"], "UNKNOWN")
        self.assertFalse(item["connected_confirmed"])
        self.assertEqual(item["connected_evidence_ref"], ref(913))
        self.assertEqual(item["provider_result_ref"], "answered")

    def test_revision_and_handback_conflicts(self):
        skipped = "SKIPPED_OWNER_CHANGED"
        self.assertTrue(trusted_evidence(ownership=skipped, observed=2).verified)
        for options in (
            dict(ownership=skipped, observed=0), dict(ownership=skipped),
            dict(ownership=skipped, observed=3), dict(snapshot=0), dict(current=1),
            dict(snapshot=3, current=3, status="ACTIVE"), dict(status="ACTIVE"),
        ):
            with self.subTest(options=options):
                self.assertFalse(trusted_evidence(**options).verified)

    def test_history_requires_persisted_scope(self):
        evidence = trusted_evidence()
        thread = make_voice_thread("CLOSED")
        for mismatched in (replace(evidence, case_id=uid(99)),
                           replace(evidence, provider_session_ref="other"),
                           ConnectionEvidence(tenant_id=TENANT, session_id=uid(33),
                                              evidence_ref=evidence.evidence_ref,
                                              provider_result_ref=evidence.provider_result_ref,
                                              connected_at=evidence.connected_at, verified=evidence.verified)):
            item = _session(project_workbench_timeline(
                thread, viewer=operator(), environment="MOCK", now=NOW,
                connection_evidences=[mismatched],
            ))
            self.assertIsNone(item["connected_evidence_ref"])

    def test_rejections_never_produce_trusted_history(self):
        """未驗證、空白引用、缺漏欄位、時間超前及非 CLOSED/ACTIVE 狀態都不可信。"""
        cases = {
            "unverified": ("CLOSED", replace(trusted_evidence(), verified=False), "CLOSED"),
            "blank_provider_ref": ("CLOSED", replace(trusted_evidence(), provider_result_ref="   "), "CLOSED"),
            "missing_evidence_ref": ("CLOSED", replace(trusted_evidence(), evidence_ref=None), "CLOSED"),
            "missing_provider_ref": ("CLOSED", replace(trusted_evidence(), provider_result_ref=None), "CLOSED"),
            "missing_connected_at": ("CLOSED", replace(trusted_evidence(), connected_at=None), "CLOSED"),
            "future_connected_at": ("CLOSED", replace(trusted_evidence(), connected_at=FUTURE), "CLOSED"),
            "disconnected_not_closed": ("DISCONNECTED", trusted_evidence(), "DISCONNECTED"),
            "transferring_not_connected": ("TRANSFERRING", trusted_evidence(), "TRANSFERRING"),
            "no_evidence_at_all": ("CLOSED", None, "CLOSED"),
        }
        for label, (status, evidence, expected_status) in cases.items():
            with self.subTest(case=label):
                thread = make_voice_thread(status)
                proj = project_workbench_timeline(
                    thread, viewer=operator(), environment="MOCK", now=NOW,
                    connection_evidences=[evidence] if evidence is not None else (),
                )
                item = _session(proj)
                self.assertEqual(item["connection_status"], expected_status)
                self.assertFalse(item["connected_confirmed"])
                self.assertIsNone(item["connected_evidence_ref"])
                self.assertIsNone(item["provider_result_ref"])
                self.assertIsNone(item["connected_at"])

    def test_cross_tenant_evidence_rejected_for_closed_session(self):
        """跨租戶證據一律拒絕，不會被 CLOSED 歷史收據路徑放行。"""
        thread = make_voice_thread("CLOSED")
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=operator(), environment="MOCK", now=NOW,
                connection_evidences=[replace(trusted_evidence(), evidence_ref=ref(913, OTHER_TENANT))],
            )
        with self.assertRaises(TimelineAccessError):
            project_workbench_timeline(
                thread, viewer=operator(), environment="MOCK", now=NOW,
                connection_evidences=[ConnectionEvidence(tenant_id=OTHER_TENANT, session_id=uid(33))],
            )

    def test_reread_and_replay_is_deterministic_single_trusted_result(self):
        """驗收：重讀與重播同一筆可信證據只產生一筆一致的結果。"""
        thread = make_voice_thread("CLOSED")
        first = project_workbench_timeline(
            thread, viewer=operator(), environment="MOCK", now=NOW,
            connection_evidences=[trusted_evidence()],
        )
        second = project_workbench_timeline(
            thread, viewer=operator(), environment="MOCK", now=NOW,
            connection_evidences=[trusted_evidence()],
        )
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
