"""FV1-EXECUTION-TOOLS／UCV-05。合成渠道與儲存邊界，走正式訂位首送與查核。"""
from contextlib import nullcontext
from unittest.mock import Mock, call

from connectors.types import Pending
from specs.full_v1.shared.validation import validate
from tests.full_v1.contracts.test_conversation_event import thread

import pytest
from jsonschema import ValidationError

from services.authorization.errors import AuthorizationError
from services.conversations import agent, ownership
from services.execution import thread_receipts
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
    state = dict(conn=conn, service=svc, history=history, now=SENT_AT, read_tool=Mock())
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
    monkeypatch.setattr(ownership, "database_now", lambda c: state["now"])
    monkeypatch.setattr(agent, "PostgresIdentityLinkReader",
                        lambda c, b: lambda: CurrentIdentityLink(state["scope"]["link"], state["now"]))
    def append(c, *, thread_id, account_id, expected_revision, event):
        assert thread_id == history["thread"]["id"] and history["revision"] == expected_revision
        history["events"].append(event)
        history["revision"] += 1
        state["projection"] = validate(history, tenant_id=booking.TENANT, environment="MOCK")
        return "CREATED"

    monkeypatch.setattr(agent.threads, "lock_thread", lambda c, t: agent.threads.scope(c))
    monkeypatch.setattr(agent.threads, "_history", lambda *args: history)
    monkeypatch.setattr(agent.threads, "append_event", append)
    monkeypatch.setattr(thread_receipts.outbox_inbox_repository, "append_next_outbox_event",
                        lambda c, **kw: writes.append(kw["payload"]))

    def turn(output, change=lambda: None):
        def model(context):
            state["context"] = context
            change()
            return output

        return agent.run_turn(transaction=lambda: nullcontext(conn), read=lambda c: state["view"],
                              model=model, read_tool=state["read_tool"], holder="worker", connector=connector, catalog=svc.catalog,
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
    assert writes[0]["result"]["status"] == "ACCEPTED"
    assert writes[1]["result"] == result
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
    assert len(writes) == 2 and execution.record_attempt.call_count == 1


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
    assert len(writes) == 2 and execution.record_attempt.call_count == 1
    assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (1, 0)


LATER = "2026-12-01T00:10:00Z"


def test_model_delay_starts_fresh_lease(run):
    turn, _, state, _, connector, execution, _ = run
    connector.create_booking.side_effect = TimeoutError
    assert turn({"tool": "booking.propose"}, lambda: state.update(now=LATER))["status"] == "UNKNOWN"
    claim = execution.claim_new_task_for_dispatch.call_args.kwargs
    assert claim["now"] == LATER and claim["lease_until"] == "2026-12-01T00:10:30+00:00"
    assert execution.record_attempt.call_args.kwargs["started_at"] == LATER
    assert connector.create_booking.call_count == 1


@pytest.mark.parametrize("stage", ["model", "tx1"])
@pytest.mark.parametrize("reason", ["approval", "quote", "merchant", "grant"])
def test_dispatch_clock_rejects_stale_authority(run, stage, reason, monkeypatch):
    turn, _, state, writes, connector, execution, task = run
    repo = execution.auth_repo
    connector.create_booking.side_effect = TimeoutError
    delayed = LATER
    if reason == "approval":
        booking.service.approval_repository.get_approval_record.return_value["expires_at"] = LATER
    elif reason == "quote":
        # 正式 accept_order 會將決策截止時間縮至報價期限。
        delayed = "2026-12-01T01:05:00Z"
        monkeypatch.setattr(booking.service.approval_repository, "revoke_approval", Mock())
    elif reason == "merchant":
        merchant = store(ref(88))
        authorization = repo.get_authorization.return_value
        authorization.pop("grant_refs")
        authorization["approval_refs"] = [merchant]
        repo.is_approval_effective.side_effect = lambda tenant, key, at: key != merchant["id"] or at < LATER
    else:
        repo.get_grant.return_value["expiry"] = LATER

    def load(*args, **kwargs):
        if stage == "tx1":
            state.update(now=delayed)
        if execution.claim_new_task_for_dispatch.called:
            return execution.claim_new_task_for_dispatch.return_value
        return task

    execution.get_execution_task.side_effect = load

    def delay():
        if stage == "model":
            state.update(now=delayed)

    error = AuthorizationError if reason in ("merchant", "grant") else booking.WorkPhaseMismatchError
    with pytest.raises(error, match={"approval": "approval is expired", "quote": "approval is expired",
                                    "merchant": "revoked", "grant": "grant .* expired"}[reason]):
        turn({"tool": "booking.propose"}, delay)
    execution.claim_new_task_for_dispatch.assert_not_called()
    execution.record_attempt.assert_not_called()
    repo.mark_dispatched.assert_not_called()
    assert not writes and (connector.create_booking.call_count, connector.lookup_booking.call_count) == (0, 0)


@pytest.mark.parametrize("output", [{"tool": "knowledge.search", "query": "入住政策"}, {"tool": "quote.lookup"}])
def test_read_tool_rechecks_link_after_model(run, output):
    turn, _, state, writes, connector, execution, _ = run
    assert turn(output) is state["read_tool"].return_value
    state["read_tool"].assert_called_once_with(state["context"], output)
    with pytest.raises(PermissionError):
        turn(output, lambda: state["scope"]["link"].update(revoked_at=SENT_AT))
    assert state["read_tool"].call_count == 1
    assert not writes and not execution.record_attempt.called
    assert (connector.create_booking.call_count, connector.lookup_booking.call_count) == (0, 0)


def test_tx1_wait_exhausts_dispatch_lease(run):
    turn, _, state, writes, connector, execution, task = run

    def load(*args, **kwargs):
        state.update(now="2026-12-01T00:06:30Z")
        return task

    execution.get_execution_task.side_effect = load
    with pytest.raises(ValueError, match="dispatch lease elapsed"):
        turn({"tool": "booking.propose"})
    execution.claim_new_task_for_dispatch.assert_not_called()
    execution.record_attempt.assert_not_called()
    assert not writes and (connector.create_booking.call_count, connector.lookup_booking.call_count) == (0, 0)


@pytest.mark.parametrize("action", ["reschedule", "cancel", "refund"])
def test_aftercare_never_consumes_booking_authority(run, action):
    turn, switch, state, writes, connector, execution, _ = run
    switch(True)
    connector.create_booking.side_effect = TimeoutError
    with pytest.raises((ValueError, PermissionError)):
        turn({"tool": f"aftercare.{action}.propose"})
    connector.create_booking.assert_not_called()
    execution.claim_new_task_for_dispatch.assert_not_called()
    state["read_tool"].assert_not_called()
    assert not writes


def test_booking_crash_before_result_keeps_accepted_for_voice_lookup(run):
    turn, switch, state, writes, connector, execution, task = run
    connector.create_booking.side_effect = RuntimeError("worker interrupted")
    with pytest.raises(RuntimeError, match="worker interrupted"):
        turn({"tool": "booking.propose"})
    assert [w["result"]["status"] for w in writes] == ["ACCEPTED"]
    accepted = writes[0]["result"]
    assert accepted["receipt"] == accepted["task"]
    assert accepted["evidence_ref"]["id"] == execution.record_attempt.call_args.kwargs["attempt_id"]
    switch(True)
    state["now"] = LATER
    assert turn({"tool": "booking.propose"}) == accepted
    running = dict(task, status="EXECUTING", lease_fence_token=1)
    leased = dict(running, lease_fence_token=2)
    execution.acquire_lease.return_value = leased
    execution.get_execution_task.side_effect = [running, leased]
    execution.list_attempts_for_task.return_value.append(
        dict(fence_token=2, id=ref(81)["id"], request_hash=task["request_hash"]))
    connector.lookup_booking.side_effect = TimeoutError
    assert turn({"tool": "receipt.lookup"})["status"] == "UNKNOWN"
    assert connector.create_booking.call_count == 1
    assert connector.lookup_booking.call_args_list == [call(booking.TENANT, task["business_key"])]


def test_background_booking_lookup_projects_original_receipt(run, monkeypatch):
    turn, switch, state, writes, connector, execution, task = run
    connector.create_booking.side_effect = TimeoutError
    turn({"tool": "booking.propose"})
    original = writes[0]
    monkeypatch.setattr(thread_receipts.execution_repository, "accepted_thread_operation",
                        lambda *a, **kw: (thread_receipts.payload_hash(original["result"]), original))
    unknown = dict(task, status="UNKNOWN")
    leased = dict(unknown, lease_fence_token=2)
    execution.acquire_lease.return_value = leased
    execution.get_execution_task.side_effect = [unknown, leased]
    connector.lookup_booking.side_effect = TimeoutError
    state["service"].reconcile_booking(None, tenant_id=booking.TENANT, task_id=task["id"],
                                        holder="background", now=LATER)
    assert [w["result"]["status"] for w in writes] == ["ACCEPTED", "UNKNOWN", "UNKNOWN"]
    assert writes[-1]["result"]["receipt"]["id"] == execution.record_attempt.call_args.kwargs["attempt_id"]
    assert writes[-1]["accepted"] == original["accepted"]
    assert connector.create_booking.call_count == connector.lookup_booking.call_count == 1


@pytest.mark.parametrize("outcome, status", [("CONFIRMED", "SUCCEEDED"), ("REJECTED", "FAILED")])
def test_pending_booking_webhook_projects_terminal_receipt(run, monkeypatch, outcome, status):
    turn, switch, state, writes, connector, execution, task = run
    connector.create_booking.return_value = Pending("external", task["business_key"], "WAIT", ("ev",), SENT_AT)
    turn({"tool": "booking.propose"})
    original = writes[0]
    monkeypatch.setattr(thread_receipts.execution_repository, "accepted_thread_operation",
                        lambda *a, **kw: (thread_receipts.payload_hash(original["result"]), original))
    waiting = dict(task, status="WAITING", lease_fence_token=1)
    execution.get_execution_task.side_effect = [waiting]
    execution.acquire_lease.return_value = dict(waiting, lease_fence_token=2)
    inbox = booking.service.outbox_inbox_repository
    monkeypatch.setattr(inbox, "record_inbound_event",
                        Mock(return_value=inbox.InboxOutcome(inbox.InboxOutcome.CREATED, None)))
    monkeypatch.setattr(inbox, "mark_inbox_processed", Mock())
    booking.service.work_repository.create_completion_evidence.return_value = {"id": ref(91)["id"]}
    result = state["service"].process_booking_webhook(
        state["conn"], tenant_id=booking.TENANT, task_id=task["id"], event_id=ref(92)["id"],
        producer="supplier", source_event_id="event-1", outcome=outcome, external_ref="external", now=LATER)
    assert result["applied"]
    assert [w["result"]["status"] for w in writes] == ["ACCEPTED", "PENDING", status]
    assert writes[-1]["accepted"] == original["accepted"]
    if outcome == "CONFIRMED":
        assert writes[-1]["result"]["evidence_ref"]["id"] == ref(91)["id"]
    switch(True)
    assert turn({"tool": "receipt.lookup"}) == writes[-1]["result"]
    assert connector.create_booking.call_count == 1
    connector.lookup_booking.assert_not_called()
