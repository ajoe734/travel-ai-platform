"""FV1-APP-DEV-3 接回 FV1-APP 工作總覽與詳情，僅模擬渠道審核。"""

from unittest.mock import Mock

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.workbench.errors import WorkNotFoundError, WorkPhaseMismatchError
from services.workbench.repository import WorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.full_v1_application_views.test_external_result_consistency import OTHER, TENANT, approve


def check_views(service, work, status, channels, *, partial=None, failure=None):
    work_id = work["id"]
    (home,) = service.get_home_view(TENANT)
    detail = service.get_work_status(TENANT, work_id)
    assert home["work_id"] == detail["work_id"] == work_id
    assert home["work_status"] == detail
    assert home["status"] == detail["status"] == work["status"] == status
    assert detail["channels"] == channels
    assert detail["partial_summary"] == work.get("partial_summary") == partial
    assert detail["failure"] == work.get("failure") == failure
    assert detail["completion_record"] is work.get("completion_record") is None
    if status == "WAITING_EXTERNAL":
        assert detail["waiting_external"]["waiting_reason"] == "KNOWN_PENDING"
    else:
        assert detail["waiting_external"] is None
    assert service.get_home_view(OTHER) == []
    with pytest.raises(WorkNotFoundError):
        service.get_work_status(OTHER, work_id)


def check_evidence(work, expected):
    assert work.get("completion_evidence", []) == expected
    conditions = {
        item["condition_id"]: (item["satisfied"], item.get("evidence_ref"))
        for item in work["completion_conditions"]
    }
    assert conditions == {
        "channel_web_live": (bool(expected), expected[0]["id"] if expected else None),
        "channel_partner_live": (False, None),
    }


@pytest.mark.parametrize(
    "web_result, web_state, terminal_status",
    [("LIVE_VERIFIED", "live", "PARTIAL"), ("REJECTED", "rejected", "FAILED")],
)
def test_two_channel_rejection(monkeypatch, web_result, web_state, terminal_status):
    connector = OtaDelayedPublicationMock()
    submit = Mock(wraps=connector.submit_publication)
    monkeypatch.setattr(connector, "submit_publication", submit)
    repo = WorkbenchRepository()
    service = WorkbenchService(repository=repo, connector=connector)
    work_id = approve(service, ["WEB", "PARTNER"])
    pending = service.advance_execution(TENANT, work_id, "2026-12-18T01:04:00Z")
    check_views(service, pending, "WAITING_EXTERNAL", {"WEB": "pending", "PARTNER": "pending"})
    check_evidence(pending, [])
    assert sorted(call.args[:3] for call in submit.call_args_list) == [
        (TENANT, f"publication.update:{work_id}:partner", "PARTNER"),
        (TENANT, f"publication.update:{work_id}:web", "WEB"),
    ]

    service.simulate_channel_review_result(TENANT, work_id, "WEB", web_result)
    waiting = service.advance_execution(TENANT, work_id, "2026-12-18T01:05:00Z")
    check_views(service, waiting, "WAITING_EXTERNAL", {"WEB": web_state, "PARTNER": "pending"})
    evidence = []
    if web_result == "LIVE_VERIFIED":
        (item,) = waiting["completion_evidence"]
        web = next(task for task in repo.list_tasks_for_work(TENANT, work_id)
                   if task["kind"] == "ACTION" and task["request_snapshot"]["channel"] == "WEB")
        assert item["work_id"] == {"tenant_id": TENANT, "id": work_id}
        assert item["task_id"] == {"tenant_id": TENANT, "id": web["id"]}
        assert item["evidence_type"] == "CHANNEL_PUBLICATION_READBACK"
        assert item["external_ref"] == repo.get_task_context(TENANT, web["id"])["external_reference"]
        evidence.append(item)
    check_evidence(waiting, evidence)

    service.simulate_channel_review_result(TENANT, work_id, "PARTNER", "REJECTED")
    now = "2026-12-18T01:06:00Z"
    terminal = service.advance_execution(TENANT, work_id, now)
    channels = {"WEB": web_state, "PARTNER": "rejected"}
    partial = failure = None
    if terminal_status == "PARTIAL":
        partial = {
            "completed_items": ["WEB"],
            "incomplete_items": [{
                "item": "PARTNER",
                "reason": f"channel 'PARTNER' rejected submission for 'publication.update:{work_id}:partner'",
            }],
            "as_of": now,
        }
    else:
        failure = {"reason": "所有渠道發布均失敗", "irreversible_effects_resolved": True}

    check_views(service, terminal, terminal_status, channels, partial=partial, failure=failure)
    check_evidence(terminal, evidence)
    assert submit.call_count == 2
    for retry in ("2026-12-18T01:07:00Z", "2026-12-18T01:08:00Z"):
        with pytest.raises(WorkPhaseMismatchError):
            service.advance_execution(TENANT, work_id, retry)
        stored = repo.get_work(TENANT, work_id)
        assert stored == terminal
        check_views(service, stored, terminal_status, channels, partial=partial, failure=failure)
        assert submit.call_count == 2
