"""PostgreSQL regression for isolating one late standing-rule rejection."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from db.repository import db, execution_repository, full_v1, work_repository
from services.authorization.errors import unverified_approval_rejected
from services.execution.worker import ExecutionWorker, PostgresExecutionStorage
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_execution._helpers import (
    create_store_case,
    make_mock_connector,
    record_publication_capability,
    setup_store,
)
from tests.db.full_v1_execution.test_inbox_schedule_and_obligations import (
    _create_approved_publication_work,
    _record_source_version,
)


class _LateStandingRulePauseStorage(PostgresExecutionStorage):
    """Make the formal dispatch recheck observe a pause after the read gate."""

    def __init__(self, *args, blocked_task_id: str, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._blocked_task_id = blocked_task_id

    def mark_dispatched_authorization(self, conn, *, tenant_id, work, task, now):
        if str(task["id"]) == self._blocked_task_id:
            raise unverified_approval_rejected("standing rule paused after schedule gate")
        return super().mark_dispatched_authorization(
            conn, tenant_id=tenant_id, work=work, task=task, now=now
        )


def test_late_standing_rule_rejection_blocks_only_its_due_schedule_in_pg(
    admin_database_url, app_database_url,
):
    """The savepoint must leave no claim/attempt while the other two dispatch."""
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id, source_id = (
        ctx["tenant_id"], ctx["actor"], ctx["account_id"], ctx["source_id"]
    )
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    dispatch_at = (now_dt + timedelta(seconds=5)).isoformat()
    observed_at = (now_dt - timedelta(minutes=5)).isoformat()
    connector = make_mock_connector(tenant_id, account_id, observed_at)
    submit_calls: list[str] = []
    original_submit = connector.submit_publication

    def counted_submit(*args, **kwargs):
        submit_calls.append(args[1])
        return original_submit(*args, **kwargs)

    connector.submit_publication = counted_submit  # type: ignore[method-assign]
    rows = []
    for channel in ("WEB", "PARTNER", "WEB"):
        case_id = create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id)
        rows.append(_create_approved_publication_work(
            app_database_url=app_database_url, tenant_id=tenant_id, case_id=case_id,
            actor_id=actor_id, connector=connector, now=now, due=due, channel=channel,
        ))

    repo = rows[0][0]
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(
            conn, tenant_id=tenant_id, account_id=account_id, checked_at=observed_at,
        )
        for _repo, _svc, work, task in rows:
            version_id = str(uuid.uuid4())
            _record_source_version(
                conn, tenant_id=tenant_id, account_id=account_id, source_id=source_id,
                version_id=version_id, revision=1, observed_at=observed_at,
            )
            conn.execute(
                "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
                (tenant_id, work["id"], task["id"], version_id, now),
            )

    blocked_task = rows[1][3]
    storage = _LateStandingRulePauseStorage(
        lambda: db.connect(app_database_url), actor_id=actor_id,
        authorization_factory=repo.build_auth_service, blocked_task_id=blocked_task["id"],
    )
    results = ExecutionWorker(storage, connector).run_due_schedules(
        tenant_id, as_of=dispatch_at, holder="schedule-pg", now=dispatch_at,
    )
    by_task = {item["task_id"]: item for item in results}
    assert by_task[rows[0][3]["id"]]["action"] == "DISPATCH"
    assert by_task[blocked_task["id"]]["action"] == "BLOCK"
    assert by_task[rows[2][3]["id"]]["action"] == "DISPATCH"
    assert set(submit_calls) == {rows[0][3]["business_key"], rows[2][3]["business_key"]}

    with repo.short_tx(tenant_id) as conn:
        current = execution_repository.get_execution_task(
            conn, tenant_id=tenant_id, task_id=blocked_task["id"]
        )
        assert current["status"] == "NEW"
        assert current["lease_holder"] is None and current["lease_until"] is None
        assert execution_repository.list_attempts_for_task(
            conn, tenant_id=tenant_id, task_id=blocked_task["id"]
        ) == []
        schedule = conn.execute(
            "SELECT state FROM operation_schedule WHERE tenant_id=%s AND task_id=%s",
            (tenant_id, blocked_task["id"]),
        ).fetchone()
        assert schedule[0] == "SCHEDULED"
        events = work_repository.list_work_events(conn, tenant_id=tenant_id, work_id=rows[1][2]["id"])
        assert any(event["event_type"] == "execution.schedule_blocked" for event in events)
