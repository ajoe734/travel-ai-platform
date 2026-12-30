"""FV1-APP-DEV-5：停止混合渠道工作後，總覽與詳情不得重啟已停止的操作。"""

from collections import Counter

import pytest

from services.workbench.errors import WorkNotFoundError, WorkPhaseMismatchError
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository
from tests.full_v1_application_views.test_external_result_consistency import (
    OTHER,
    TENANT,
    CountingChannel,
    approve,
)


class StopDuringFirstDispatchChannel(CountingChannel):
    """模擬 WEB 已被渠道受理時，商家立刻停止同一 Work。"""

    def __init__(self):
        super().__init__()
        self.service: WorkbenchService | None = None
        self.work_id: str | None = None
        self.stop_result: dict | None = None
        self._stop_once = True

    def submit_publication(self, tenant_id, business_key, channel, service_version, now, simulate_response_lost=False):
        result = super().submit_publication(
            tenant_id, business_key, channel, service_version, now, simulate_response_lost
        )
        if self._stop_once:
            self._stop_once = False
            assert self.service is not None and self.work_id is not None
            self.stop_result = self.service.stop_work(
                tenant_id, self.work_id, reason="merchant_requested_stop", now=now
            )
        return result


def assert_consistent_views(service, connector, work_id, status, channels, *, waiting_reason=None, task_refs=None):
    """兩個正式讀取入口必須反映同一停止後待查狀態，且不可跨租戶讀取。"""
    submissions = connector.submissions.copy()
    lookups = connector.lookups.copy()
    for _ in range(2):
        (home,) = service.get_home_view(TENANT)
        detail = service.get_work_status(TENANT, work_id)
        assert home["work_id"] == detail["work_id"] == work_id
        assert home["work_status"] == detail
        assert home["status"] == detail["status"] == status
        if waiting_reason is None:
            assert detail["waiting_external"] is None
        else:
            assert detail["waiting_external"]["waiting_reason"] == waiting_reason
            assert detail["waiting_external"]["task_refs"] == task_refs
        assert detail["channels"] == channels
        assert service.get_home_view(OTHER) == []
        with pytest.raises(WorkNotFoundError):
            service.get_work_status(OTHER, work_id)
        assert connector.submissions == submissions
        assert connector.lookups == lookups


def test_stop_mixed_channels_keeps_only_sent_operation_in_reconciliation():
    connector = StopDuringFirstDispatchChannel()
    repository = InMemoryWorkbenchRepository()
    service = WorkbenchService(repository=repository, connector=connector)
    connector.service = service
    work_id = approve(service, ["WEB", "PARTNER"])
    connector.work_id = work_id
    tasks = repository.list_tasks_for_work(TENANT, work_id)
    web_task = next(task for task in tasks if task.get("request_snapshot", {}).get("channel") == "WEB")
    partner_task = next(task for task in tasks if task.get("request_snapshot", {}).get("channel") == "PARTNER")
    for expected_channel, task in (("WEB", web_task), ("PARTNER", partner_task)):
        assert task["kind"] == "ACTION"
        assert task["operation"] == "publication.update"
        assert task["tenant_id"] == TENANT
        assert task["work_id"] == {"tenant_id": TENANT, "id": work_id}
        assert task["business_key"] == f"publication.update:{work_id}:{expected_channel.lower()}"
    web = (TENANT, web_task["business_key"])
    partner = (TENANT, partner_task["business_key"])
    partner_ref = [{"tenant_id": TENANT, "id": partner_task["id"]}]

    stopped = service.run_worker_tick(TENANT, work_id, "2026-12-18T01:04:00Z")
    assert connector.stop_result is not None
    assert connector.stop_result["reconcile"] == [partner_task["id"]]
    assert connector.stop_result["cancelled"] == [web_task["id"]]
    assert connector.submissions == Counter({partner: 1})
    assert stopped["status"] == "WAITING_EXTERNAL"
    assert_consistent_views(
        service, connector, work_id, "WAITING_EXTERNAL", {"WEB": "cancelled", "PARTNER": "pending"},
        waiting_reason="RESULT_UNKNOWN", task_refs=partner_ref,
    )

    # PARTNER's response was lost at dispatch, so the connector must read it back twice:
    # the first reconciliation remains unknown and the late verified result is observed on the second.
    connector.advance_review(TENANT, partner_task["business_key"], "LIVE_VERIFIED")
    waiting = service.run_worker_tick(TENANT, work_id, "2026-12-18T01:05:00Z")
    assert waiting["status"] == "WAITING_EXTERNAL"
    assert connector.submissions == Counter({partner: 1})
    assert connector.lookups == Counter({partner: 1})
    assert_consistent_views(
        service, connector, work_id, "WAITING_EXTERNAL", {"WEB": "cancelled", "PARTNER": "pending"},
        waiting_reason="RESULT_UNKNOWN", task_refs=partner_ref,
    )

    reconciled = service.run_worker_tick(TENANT, work_id, "2026-12-18T01:06:00Z")
    assert reconciled["status"] == "PARTIAL"
    assert reconciled["partial_summary"] == {
        "completed_items": ["PARTNER"],
        "incomplete_items": [{"item": "WEB", "reason": "CANCELLED"}],
        "as_of": "2026-12-18T01:06:00+00:00",
    }
    assert len(reconciled["completion_evidence"]) == 1
    assert reconciled["completion_evidence"][0]["task_id"] == {"tenant_id": TENANT, "id": partner_task["id"]}
    assert connector.submissions == Counter({partner: 1})
    assert connector.lookups == Counter({partner: 2})
    assert web not in connector.submissions
    assert_consistent_views(service, connector, work_id, "PARTIAL", {"WEB": "cancelled", "PARTNER": "live"})

    lookups_before_terminal_retries = connector.lookups.copy()
    for now in ("2026-12-18T01:06:00Z", "2026-12-18T01:07:00Z"):
        with pytest.raises(WorkPhaseMismatchError):
            service.run_worker_tick(TENANT, work_id, now)
    assert connector.submissions == Counter({partner: 1})
    assert connector.lookups == lookups_before_terminal_retries
    assert web not in connector.submissions
