"""FV1-APP 工作總覽與詳情在渠道逾期後仍須保留查核責任。"""

import pytest

from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository
from tests.full_v1_application_views.test_external_result_consistency import (
    OTHER, TENANT, CountingChannel, approve, check_views,
)

DEADLINE = "2026-12-18T02:00:00+00:00"
DUE = "2026-12-18T03:00:00+00:00"
OWNER = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000003"}


@pytest.mark.parametrize("channel, state, reason", [
    ("WEB", "WAITING", "KNOWN_PENDING"),
    ("PARTNER", "UNKNOWN", "RESULT_UNKNOWN"),
])
def test_overdue_views_preserve_one_open_escalation(channel, state, reason):
    repo = InMemoryWorkbenchRepository()
    connector = CountingChannel()
    service = WorkbenchService(repository=repo, connector=connector)
    work_id = approve(service, [channel])
    action, = (t for t in repo.list_tasks_for_work(TENANT, work_id) if t["kind"] == "ACTION")
    task_id = action["id"]
    # 工作期限與任務查核期限相互獨立。沿用 execution 測試只補後者。
    repo._tasks[TENANT, task_id]["deadline"] = DEADLINE
    service.run_worker_tick(TENANT, work_id, "2026-12-18T01:04:00Z")

    def verify(expected):
        check_views(service, connector, work_id, {channel: "pending"}, reason)
        detail = service.get_work_status(TENANT, work_id)
        assert detail["escalations"] == expected
        assert len(detail["attempts"][task_id]) == 1
        assert repo.get_task(TENANT, task_id)["status"] == state
        assert connector.submissions == {(TENANT, f"publication.update:{work_id}:{channel.lower()}"): 1}
        assert not connector.lookups

    def scan(now, due=DUE):
        return service.check_overdue_deadlines(TENANT, now=now, owner=OWNER, escalation_due_at=due)

    verify([])
    assert scan("2026-12-18T01:59:59Z") == []
    assert service.check_overdue_deadlines(OTHER, now=DEADLINE, owner=OWNER) == []
    verify([])
    created, = scan(DEADLINE)
    assert created["id"] and created["task_id"] == task_id
    expected = [{"reason": created["reason"], "owner": OWNER, "due_at": DUE, "status": "OPEN"}]
    verify(expected)
    for now in (DEADLINE, "2026-12-18T02:01:00Z"):
        assert scan(now, due="2026-12-18T04:00:00Z") == []
        verify(expected)
        assert repo._escalations[TENANT, work_id] == [created]
