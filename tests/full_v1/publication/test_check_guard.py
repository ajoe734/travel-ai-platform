"""只替代持久化邊界，核對 CHECK 拒絕時正式 worker 與事件分流。"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from connectors.types import Failed, SideEffectDisposition
from services.publication import schedule, worker


def test_guard_rejection_is_not_a_channel_observation(monkeypatch):
    now = datetime.now(timezone.utc)
    ctx = SimpleNamespace(conn=object(), tenant="tenant", actor="user", scope=SimpleNamespace(revision=1))
    claim = worker.Claim("task", "attempt", 1, "CHECK", None, None)
    task = dict(id="task", work_id="work", status="DONE", revision=1, lease_fence_token=1, lease_holder="owner",
                request_snapshot=dict(notify="EXCEPTIONS", interval_seconds=60, patch={"listed": True}, assets=[]))
    row = dict(status="LIVE", failure_reason=None, submitted_version=2)
    monkeypatch.setattr(worker, "load", lambda *_: (task, row, "ACTIVE", "DONE", now, now))
    events, notices, observations = Mock(return_value=1), Mock(), Mock()
    monkeypatch.setattr(worker.works, "append_work_event", events)
    monkeypatch.setattr(schedule.outbox, "append_next_outbox_event", notices)
    monkeypatch.setattr(worker.tasks, "append_observation", observations)
    for module, name in ((worker.tasks, "update_task_status"), (worker.tasks, "release_lease"),
                         (worker.repo, "advance_schedule"), (worker.engine, "aggregate_work")):
        monkeypatch.setattr(module, name, Mock())
    rejected = Failed("PUBLICATION_GUARD_REJECTED", "POLICY_DENIED", False,
                      SideEffectDisposition.NOT_APPLIED, (), now.isoformat())
    worker._save(ctx, claim, rejected)
    payload = events.call_args.kwargs["payload"]
    assert payload["reason"] == "POLICY_DENIED" and not payload.get("check")
    notices.assert_not_called()
    observations.assert_not_called()
    worker.tasks.release_lease.assert_called_once()
