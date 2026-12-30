"""FV1-APP-DEV-2 接回 FV1-APP 的工作總覽與詳情，只模擬渠道邊界。"""

from collections import Counter

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import Unknown
from services.workbench.errors import WorkNotFoundError
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository


TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
DUE = "2026-12-19T01:00:00Z"


class CountingChannel(OtaDelayedPublicationMock):
    """PARTNER 送出時遺失回覆，第一次查核也逾時，後續由原渠道模擬器查回。"""

    def __init__(self):
        super().__init__()
        self.submissions = Counter()
        self.lookups = Counter()
        self.lost = {}

    def submit_publication(
        self, tenant_id, business_key, channel, service_version, now, simulate_response_lost: bool = False
    ):
        key = (tenant_id, business_key)
        self.submissions[key] += 1
        result = super().submit_publication(
            tenant_id, business_key, channel, service_version, now,
            simulate_response_lost=simulate_response_lost or channel == "PARTNER",
        )
        if isinstance(result, Unknown):
            self.lost[key] = result
        return result

    def reconcile(self, tenant_id, business_key, reconciliation_token, now):
        key = (tenant_id, business_key)
        self.lookups[key] += 1
        if key in self.lost and self.lookups[key] == 1:
            dispatch = self.lost[key]
            assert reconciliation_token == dispatch.reconciliation_token
            return Unknown(
                reconciliation_token=reconciliation_token,
                reason_code="RESPONSE_LOST",
                dispatch_evidence_ref=dispatch.dispatch_evidence_ref,
                observed_at=now,
            )
        return super().reconcile(tenant_id, business_key, reconciliation_token, now)


def approve(service, channels):
    content = "平日兩點開放四人茶席，中文導覽。"
    work = service.propose_service_revision(
        TENANT,
        {"tenant_id": TENANT, "id": "00000000-0000-4000-8000-000000000001"},
        {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000002"},
        now="2026-12-18T01:00:00Z", due_at=DUE, merchant_text=content,
        fields={
            "name": "午後茶席", "content": content,
            "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
            "duration_minutes": 60, "capacity": 4, "available_times": "平日 14:00",
            "onsite_note": "中文導覽", "channels": channels,
        },
    )
    work_id = work["id"]
    service.submit_missing_input(
        TENANT, work_id, "2026-12-18T01:01:00Z", asset_ref="demo-tea", rights_confirmed=True,
    )
    _, decision = service.request_decision(TENANT, work_id, "2026-12-18T01:02:00Z", expires_at=DUE)
    service.submit_decision(
        TENANT, decision["id"], "2026-12-18T01:03:00Z", selected_option_id="approve",
        if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
    )
    return work_id


def check_views(service, connector, work_id, channels, reason=None, record=None):
    submissions = connector.submissions.copy()
    lookups = connector.lookups.copy()
    for _ in range(2):
        (home,) = service.get_home_view(TENANT)
        detail = service.get_work_status(TENANT, work_id)
        assert home["work_id"] == detail["work_id"] == work_id
        assert home["work_status"] == detail
        assert home["status"] == detail["status"] == ("WAITING_EXTERNAL" if reason else "COMPLETED")
        assert detail["channels"] == channels
        assert detail["completion_record"] == record
        if reason:
            assert detail["waiting_external"]["waiting_reason"] == reason
        else:
            assert detail["waiting_external"] is None
        assert service.get_home_view(OTHER) == []
        with pytest.raises(WorkNotFoundError):
            service.get_work_status(OTHER, work_id)
        assert connector.submissions == submissions
        assert connector.lookups == lookups


@pytest.mark.parametrize("channel, reason", [("WEB", "KNOWN_PENDING"), ("PARTNER", "RESULT_UNKNOWN")])
def test_external_wait_reason(channel, reason):
    connector = CountingChannel()
    service = WorkbenchService(repository=InMemoryWorkbenchRepository(), connector=connector)
    work_id = approve(service, [channel])
    service.run_worker_tick(TENANT, work_id, "2026-12-18T01:04:00Z")
    assert connector.submissions == {(TENANT, f"publication.update:{work_id}:{channel.lower()}"): 1}
    assert not connector.lookups
    check_views(service, connector, work_id, {channel: "pending"}, reason)


def test_mixed_channels_require_verified_readback_for_both():
    connector = CountingChannel()
    repo = InMemoryWorkbenchRepository()
    service = WorkbenchService(repository=repo, connector=connector)
    work_id = approve(service, ["WEB", "PARTNER"])
    tasks = {
        task["request_snapshot"]["channel"]: task
        for task in repo.list_tasks_for_work(TENANT, work_id)
        if task["kind"] == "ACTION" and task["operation"] == "publication.update"
    }
    assert set(tasks) == {"WEB", "PARTNER"}
    for channel_name, task in tasks.items():
        assert task["tenant_id"] == TENANT
        assert task["work_id"] == {"tenant_id": TENANT, "id": work_id}
        assert task["business_key"] == f"publication.update:{work_id}:{channel_name.lower()}"
    web = (TENANT, tasks["WEB"]["business_key"])
    partner = (TENANT, tasks["PARTNER"]["business_key"])
    service.run_worker_tick(TENANT, work_id, "2026-12-18T01:04:00Z")
    assert connector.submissions == {web: 1, partner: 1}
    assert not connector.lookups
    check_views(service, connector, work_id, {"WEB": "pending", "PARTNER": "pending"}, "RESULT_UNKNOWN")

    with pytest.raises(KeyError):
        connector.advance_review(OTHER, tasks["WEB"]["business_key"], "LIVE_VERIFIED")

    connector.advance_review(TENANT, tasks["WEB"]["business_key"], "LIVE_VERIFIED")
    waiting = service.run_worker_tick(TENANT, work_id, "2026-12-18T01:05:00Z")
    assert connector.lookups == {web: 1, partner: 1}
    check_views(service, connector, work_id, {"WEB": "live", "PARTNER": "pending"}, "RESULT_UNKNOWN")
    (web_evidence,) = waiting["completion_evidence"]

    connector.advance_review(TENANT, tasks["PARTNER"]["business_key"], "LIVE_VERIFIED")
    completed = service.run_worker_tick(TENANT, work_id, "2026-12-18T01:06:00Z")
    assert connector.submissions == {web: 1, partner: 1}
    assert connector.lookups == {web: 1, partner: 2}
    evidence = completed["completion_evidence"]
    assert web_evidence in evidence
    assert len(evidence) == len({item["external_ref"] for item in evidence}) == 2
    for item in evidence:
        assert item["work_id"] == {"tenant_id": TENANT, "id": work_id}
        assert item["evidence_type"] == "CHANNEL_PUBLICATION_READBACK"
    record = completed["completion_record"]
    refs = record["evidence_refs"]
    assert len(refs) == len({ref["id"] for ref in refs}) == 2
    assert {(ref["tenant_id"], ref["id"]) for ref in refs} == {(TENANT, item["id"]) for item in evidence}
    check_views(service, connector, work_id, {"WEB": "live", "PARTNER": "live"}, record=record)
