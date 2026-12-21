"""FV1-EXECUTION-TOOLS／UCV-05。合成渠道與儲存邊界，走正式訂位首送與查核。"""
from contextlib import nullcontext
from unittest.mock import Mock, call

from connectors.types import Pending
from specs.full_v1.shared.validation import validate
from tests.full_v1.contracts.test_conversation_event import thread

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
    execution.list_attempts_for_task.return_value = [dict(fence_token=1, id=ref(80)["id"], request_hash=task["request_hash"])]
    running = dict(task, status="EXECUTING", lease_fence_token=1)
    execution.claim_new_task_for_dispatch.return_value = running
    execution.get_execution_task.side_effect = [task, running]
    snapshot = task["request_snapshot"]
    history = store(thread())
    case = dict(history["cases"][0], id=snapshot["case_id"])
    history.update(schema_version="1.1", cases=[case], events=store(events()))
    history["sessions"][2]["case"] = case
    for event in history["events"]:
        event["case"] = case
    state = dict(history=history)
    writes = []
    db_execute = conn.execute.side_effect
    session = Mock()
    session.fetchone.return_value = (1,)
    state["session"] = session
    conn.execute.side_effect = lambda sql, *a: session if "FROM channel_session" in sql else db_execute(sql, *a)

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
        operation.update(target_revision=snapshot["target_revision"], task=dict(b["work"], id=task["id"]), business_key=task["business_key"],
                         request_hash=task["request_hash"], resource=b["resource"])
        operation["ownership"].update(case=b["case"], work=b["work"], owner_revision=0)
        b["thread_revision"] = history["revision"] if voice or writes else 2
        rows = [ScopedEvent(b, e) for e in history["events"]]
        receipts = [ScopedReceipt(b, **writes[-1])] if writes else []
        state.update(scope=scope, view=agent.View(b, rows, [proposal], receipts, operation))

    switch(False)
    monkeypatch.setattr(agent.threads, "scope", lambda c: (booking.TENANT, "MOCK"))
    monkeypatch.setattr(ownership, "locked_lease", lambda c, t: state["scope"]["lease"])
    monkeypatch.setattr(ownership, "database_now", lambda c: SENT_AT)
    monkeypatch.setattr(agent, "PostgresIdentityLinkReader",
                        lambda c, b: lambda: CurrentIdentityLink(state["scope"]["link"], SENT_AT))
    def append(c, *, thread_id, account_id, expected_revision, event):
        assert thread_id == history["thread"]["id"] and history["revision"] == expected_revision
        history["events"].append(event)
        history["revision"] += 1
        state["projection"] = validate(history, tenant_id=booking.TENANT, environment="MOCK")
        return "CREATED"

    monkeypatch.setattr(agent.threads, "lock_thread", lambda c, t: agent.threads.scope(c))
    monkeypatch.setattr(agent.threads, "_history", lambda *args: history)
    monkeypatch.setattr(agent.threads, "append_event", append)
    monkeypatch.setattr(agent.outbox_inbox_repository, "append_next_outbox_event",
                        lambda c, **kw: writes.append(kw["payload"]))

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
    assert state["context"]["latest_events"] == [ref(41)["id"], ref(43)["id"]]
    assert writes[0]["result"] == result
    switch(False)
    assert turn({"tool": "booking.propose"}) == result
    assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (1, 0)
    unknown = dict(task, status="UNKNOWN")
    leased = dict(unknown, lease_fence_token=2)
    execution.acquire_lease.return_value = leased
    execution.get_execution_task.side_effect = [unknown, leased]
    execution.list_attempts_for_task.return_value.append(
        dict(fence_token=2, id=ref(81)["id"], request_hash=task["request_hash"]))
    connector.lookup_booking.side_effect = TimeoutError
    again = turn({"tool": "receipt.lookup"})
    assert again["status"] == "UNKNOWN" and again["binding"] == result["binding"]
    assert again["receipt"] != result["receipt"]
    assert connector.lookup_booking.call_args_list == [call(booking.TENANT, task["business_key"])]
    assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (1, 1)
    assert [a.kwargs["attempt_kind"] for a in execution.record_attempt.call_args_list] == ["DISPATCH", "RECONCILE"]
    assert state["projection"]["operations"] == [dict(operation="booking.create", business_key=task["business_key"],
                                                       task_id=task["id"], request_hash=task["request_hash"])]
    for event, row in zip(state["history"]["events"][3:], writes, strict=True):
        assert event["case"] == original["case"] and event["work"] == original["work"]
        assert event["content_ref"] == row["result"]["receipt"]
        assert event["session"] == result["binding"]["session"]


@pytest.mark.parametrize("pending", [True, False])
def test_replay_never_resends_or_probes_known_result(run, pending):
    turn, switch, state, writes, connector, execution, task = run
    if pending:
        connector.create_booking.return_value = Pending("external", task["business_key"], "WAIT", ("ev",), SENT_AT)
    else:
        booking.service.work_repository.create_completion_evidence.return_value = {"id": ref(91)["id"]}
    result = turn({"tool": "booking.propose"})
    assert result["status"] == ("PENDING" if pending else "SUCCEEDED")
    if not pending:
        assert result["evidence_ref"]["id"] == ref(91)["id"]
    switch(True)
    for name in ("booking.propose", "receipt.lookup"):
        assert turn({"tool": name}) == result
        assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (1, 0)
    assert len(writes) == 1 and execution.record_attempt.call_count == 1


@pytest.mark.parametrize("field", ["tenant_id", "subject", "identity_grant", "owner_epoch", "confirmed",
                                   "resource", "task", "business_key", "approval"])
def test_model_cannot_supply_authority(run, field):
    turn, _, _, writes, connector, execution, _ = run
    with pytest.raises(ValidationError):
        turn({"tool": "booking.propose", field: True})
    assert not writes and not execution.record_attempt.called
    assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (0, 0)


@pytest.mark.parametrize("change", ["revoke", "reschedule", "handoff", "owner", "proposal", "resource", "key", "session"])
def test_delayed_turn_rechecks_before_claim(run, change):
    turn, switch, state, writes, connector, execution, _ = run
    switch(True)

    def interrupt():
        view = state["view"]
        if change == "revoke":
            state["scope"]["link"]["revoked_at"] = SENT_AT
        elif change == "reschedule":
            view.binding["demand_revision"] += 1
        elif change == "handoff":
            state["scope"]["lease"].update(owner_epoch=4, state="HUMAN_ACTIVE")
        elif change == "owner":
            view.operation["ownership"]["owner_revision"] += 1
        elif change == "proposal":
            view.proposals[0]["proposal_revision"] += 1
        elif change == "session":
            state["session"].fetchone.return_value = None
        elif change == "resource":
            view.operation["resource"] = store(ref(99))
        else:
            view.operation["business_key"] += ":new"

    with pytest.raises((PermissionError, ValueError)):
        turn({"tool": "booking.propose"}, interrupt)
    execution.claim_new_task_for_dispatch.assert_not_called()
    execution.record_attempt.assert_not_called()
    assert not writes
    assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (0, 0)


def test_matching_grant_for_unrelated_resource_cannot_dispatch(run):
    turn, _, state, writes, connector, execution, _ = run
    view = state["view"]
    view.binding["resource"] = view.operation["resource"] = state["scope"]["link"]["resource"] = store(ref(98))
    with pytest.raises(ValueError, match="booking scope"):
        turn({"tool": "booking.propose"})
    assert not writes and not execution.claim_new_task_for_dispatch.called
    assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (0, 0)


def test_outstanding_receipt_blocks_changed_proposal_and_revoked_read(run):
    turn, switch, state, writes, connector, execution, _ = run
    connector.create_booking.side_effect = TimeoutError
    result = turn({"tool": "booking.propose"})
    switch(True)
    state["view"].proposals[0].update(proposal=store(ref(90)))
    assert turn({"tool": "booking.propose"}) == result
    with pytest.raises(PermissionError):
        turn({"tool": "receipt.lookup"}, lambda: state["scope"]["link"].update(revoked_at=SENT_AT))
    assert len(writes) == 1 and execution.record_attempt.call_count == 1
    assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (1, 0)
