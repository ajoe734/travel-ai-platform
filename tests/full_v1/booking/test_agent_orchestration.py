"""FV1-EXECUTION-TOOLS／UCV-05。合成渠道與儲存邊界，走正式訂位首送與查核。"""
from contextlib import nullcontext
from copy import deepcopy
from unittest.mock import Mock

import pytest
from jsonschema import ValidationError

from services.conversations import agent, ownership
from services.conversations.context import ScopedEvent, ScopedReceipt
from services.conversations.identity_link import CurrentIdentityLink
from tests.full_v1.booking import test_quote_revision as booking
from tests.full_v1.booking.quote_revision_cases import SENT_AT, ACCEPTED_AT
from tests.full_v1.booking.test_agent_context import channel, events, receipt_for
from tests.full_v1.booking.test_shared_resource_dispatch import completion_storage
from tests.full_v1.contracts.test_thread_scope import TENANT, ref


def store(value):
    if isinstance(value, dict):
        return {k: store(v) for k, v in value.items()}
    if isinstance(value, list):
        return list(map(store, value))
    return booking.TENANT if value == TENANT else value


@pytest.fixture
def run(monkeypatch):
    svc, conn, connector, execution, task, _ = booking.approve(
        booking.make_pending_booking(monkeypatch), monkeypatch)
    completion_storage(execution, task)
    monkeypatch.setattr(agent, "execution_repository", execution)
    execution.list_attempts_for_task.return_value = [dict(id=ref(80)["id"], request_hash=task["request_hash"])]
    running = dict(task, status="EXECUTING", lease_fence_token=1)
    execution.claim_new_task_for_dispatch.return_value = running
    execution.get_execution_task.side_effect = [task, running]
    snapshot = task["request_snapshot"]
    state = {}
    writes = []

    def switch(voice):
        scope = store(channel(voice))
        b = scope["binding"]
        b.update(case=dict(b["case"], id=snapshot["case_id"]), work=dict(b["work"], id=task["work_id"]),
                 owner_revision=0, subject=dict(b["subject"], id=booking.ACTOR["actor_id"]))
        b["resource"] = b["work"]
        link = scope["link"]
        link.update(case=b["case"], resource=b["resource"])
        link["identity"].update(subject=b["subject"])
        link["challenge"].update(subject=b["subject"], issued_at="2026-12-01T00:00:00Z", verified_at=ACCEPTED_AT)
        row = receipt_for(b)
        proposal = dict(store(row.accepted), binding=b, request_hash=task["request_hash"])
        operation = store(row.operation)
        operation.update(task=dict(b["work"], id=task["id"]), business_key=task["business_key"],
                         request_hash=task["request_hash"], resource=b["resource"])
        operation["ownership"].update(case=b["case"], work=b["work"], owner_revision=0)
        rows = [ScopedEvent(b, dict(store(e), case=b["case"])) for e in events() if e["visibility"] == "traveler_visible"]
        state.update(scope=scope, view=agent.View(b, rows, [proposal], [], operation))

    switch(False)
    monkeypatch.setattr(agent.threads, "scope", lambda c: (booking.TENANT, "MOCK"))
    monkeypatch.setattr(ownership, "locked_lease", lambda c, t: state["scope"]["lease"])
    monkeypatch.setattr(ownership, "database_now", lambda c: SENT_AT)
    monkeypatch.setattr(agent, "PostgresIdentityLinkReader",
                        lambda c, b: lambda: CurrentIdentityLink(state["scope"]["link"], SENT_AT))
    monkeypatch.setattr(agent, "_append_receipt", lambda c, row: writes.append(row))

    def turn(output, change=lambda: None):
        def model(context):
            state["context"] = context
            change()
            return output

        return agent.run_turn(transaction=lambda: nullcontext(conn), read=lambda c: state["view"],
                              model=model, holder="worker", connector=connector, catalog=svc.catalog,
                              worker_connection_factory=lambda: conn)

    return turn, switch, state, writes, connector, execution, task


def test_line_voice_and_timeout(run):
    turn, switch, state, writes, connector, execution, task = run
    turn({"response": "請確認日期"})
    original = state["context"]["binding"]
    switch(True)
    connector.create_booking.side_effect = TimeoutError
    result = turn({"tool": "booking.propose"})
    assert result["status"] == "UNKNOWN"
    assert all(result["binding"][k] == original[k] for k in ("thread", "case", "work"))
    assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (1, 0)
