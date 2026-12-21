"""僅替換資料庫讀取，執行正式 Case 與 Thread 判定。"""
import logging
from dataclasses import replace
from unittest.mock import Mock

import pytest

from services.conversations import durable, ownership
from services.conversations.handoff import AiOutput, HandoffState
from tests.full_v1.test_conversation_ownership import AI, NOW, TENANT, ref

LOGGER = "services.ops.reply_fence_metrics"


@pytest.fixture
def reply(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    monkeypatch.setattr(ownership, "locked_lease", lambda *_: AI)
    monkeypatch.setattr(ownership, "database_now", lambda _: NOW)
    state = HandoffState(TENANT, ref(9)["id"])
    monkeypatch.setattr(durable, "read_handoff_state", lambda *a, **kw: state)
    return dict(conn=Mock(), output=AiOutput(TENANT, state.case_id, "REPLY", "private-turn", 0),
                thread=AI["thread"], owner=AI["owner"], expected_epoch=2, enqueue=Mock())


def records(caplog):
    return [r.msg for r in caplog.records if r.name == LOGGER]


def test_late_replay_and_current(reply, caplog):
    for _ in range(2):
        with pytest.raises(ValueError, match="stale thread or epoch"):
            ownership.commit_ai_reply(**reply)
    reply["enqueue"].assert_not_called()
    reply["expected_epoch"] = 3
    ownership.commit_ai_reply(**reply)
    reply["enqueue"].assert_called_once_with(reply["conn"], reply["output"])
    assert records(caplog) == [dict(event="ai_reply_fence", tenant_id=TENANT,
                                   outcome="STALE_OWNER_EPOCH")] * 2


@pytest.mark.parametrize("mode,reason", [("HUMAN", "HUMAN_HANDLING"), ("AI", "STALE_VERSION")])
def test_case_first(reply, caplog, monkeypatch, mode, reason):
    state = HandoffState(TENANT, reply["output"].case_id, mode, 1)
    monkeypatch.setattr(durable, "read_handoff_state", lambda *a, **kw: state)
    with pytest.raises(PermissionError, match="case reply"):
        ownership.commit_ai_reply(**reply)
    reply["enqueue"].assert_not_called()
    assert records(caplog) == [dict(event="ai_reply_fence", tenant_id=TENANT, outcome=reason)]


@pytest.mark.parametrize("change", [
    {"expected_epoch": 3, "owner": ref(8)}, {"thread": ref(8)},
    {"thread": dict(AI["thread"], tenant_id=ref(8)["id"])},
    *[{"expected_epoch": epoch} for epoch in (True, "2", 0, -1, 4)],
])
def test_other_rejections(reply, caplog, change):
    with pytest.raises(ValueError):
        ownership.commit_ai_reply(**(reply | change))
    reply["enqueue"].assert_not_called()
    assert records(caplog) == []


def test_tenant_mismatch_and_non_commit_checks(reply, caplog):
    with pytest.raises(PermissionError, match="case reply"):
        ownership.commit_ai_reply(**(reply | {"output": replace(reply["output"], tenant_id=ref(8)["id"])}))
    with pytest.raises(ValueError, match="stale thread or epoch"):
        ownership.check_ai_reply(AI, tenant_id=TENANT, now=NOW, thread=AI["thread"],
                                 owner=AI["owner"], expected_epoch=2)
    assert records(caplog) == []


def test_distinct_tenants(reply, monkeypatch, caplog):
    tenants = [TENANT, ref(8)["id"]]
    for tenant in tenants:
        thread = dict(AI["thread"], tenant_id=tenant)
        owner = dict(AI["owner"], tenant_id=tenant)
        lease = dict(AI, tenant_id=tenant, thread=thread, owner=owner)
        output = replace(reply["output"], tenant_id=tenant)
        monkeypatch.setattr(ownership, "locked_lease", lambda *_: lease)
        monkeypatch.setattr(durable, "read_handoff_state", lambda *a, **kw: HandoffState(tenant, output.case_id))
        with pytest.raises(ValueError, match="stale thread or epoch"):
            ownership.commit_ai_reply(**dict(reply, output=output, thread=thread, owner=owner))
    assert [r["tenant_id"] for r in records(caplog)] == tenants


def test_logger_failure_and_unrelated_exception(reply, monkeypatch):
    sink = Mock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(logging.getLogger(LOGGER), "info", sink)
    with pytest.raises(ValueError, match="stale thread or epoch"):
        ownership.commit_ai_reply(**reply)
    reply["enqueue"].assert_not_called()
    reply["expected_epoch"] = 3
    ownership.commit_ai_reply(**reply)
    reply["enqueue"].side_effect = ValueError("stale thread or epoch")
    with pytest.raises(ValueError, match="stale thread or epoch"):
        ownership.commit_ai_reply(**reply)
    assert reply["enqueue"].call_count == 2
    sink.assert_called_once()
