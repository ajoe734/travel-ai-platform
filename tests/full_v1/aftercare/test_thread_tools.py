"""共用售後提交守門，合成來自原試算與主線的投影。"""
from copy import deepcopy
from dataclasses import replace

import pytest

from services.aftercare.thread_tools import RemedySelection, check_selection
from services.authorization.canonical_json import payload_hash
from services.conversations.identity_link import CurrentIdentityLink
from tests.full_v1.booking.test_agent_context import channel, receipt_for
from tests.full_v1.contracts.test_thread_scope import END, NOW, TENANT, ref


@pytest.mark.parametrize("operation", ["REFUND", "RESCHEDULE", "CANCEL"])
def test_aftercare_must_match_both_owners_and_original_selection(operation):
    scope = channel(True)
    b = dict(scope["binding"], purpose=operation)
    owner = receipt_for(b).operation["ownership"]
    identity = CurrentIdentityLink(dict(scope["link"], purpose=operation), NOW)
    plan = dict(operation=operation, actor=b["owner"]["id"],
                order=dict(tenant_id=TENANT, work_id=b["work"]["id"], case_id=b["case"]["id"],
                           order_id=b["resource"]["id"], owner_revision=1, owner=owner["owner"]),
                source=dict(subject=dict(actor_kind="CUSTOMER", actor_id=b["subject"]["id"]),
                            operation=operation, policy_version="v2", expires_at=END))
    selection = RemedySelection(b, ref(80)["id"], payload_hash(plan), "v2")
    args = dict(current=selection, plan=plan, lease=scope["lease"], identity=identity,
                execution_owner=owner, channel_permitted=True, now=NOW)
    check_selection(selection, **args)
    for change in (dict(channel_permitted=False), dict(channel_permitted=1),
                   dict(current=replace(selection, policy_version="v3")),
                   dict(current=replace(selection, binding=dict(b, demand_revision=3))),
                   dict(plan=dict(plan, option="changed")), dict(now=END),
                   dict(identity=replace(identity, link=dict(identity.link, revoked_at=NOW))),
                   dict(lease=dict(scope["lease"], owner_epoch=5)),
                   dict(execution_owner=dict(owner, owner_revision=2))):
        with pytest.raises((PermissionError, ValueError)):
            check_selection(selection, **dict(args, **change))
    for field in ("case_id", "work_id", "order_id", "tenant_id", "subject"):
        other = deepcopy(plan)
        if field == "subject":
            other["source"]["subject"]["actor_id"] = ref(90)["id"]
        else:
            other["order"][field] = ref(90)["id"]
        wrong = replace(selection, digest=payload_hash(other))
        with pytest.raises(PermissionError):
            check_selection(wrong, **dict(args, current=wrong, plan=other))


@pytest.mark.parametrize("state,task_status", [("UNKNOWN", "UNKNOWN"), ("SUBMITTED", "EXECUTING")])
def test_lookup_after_resume_checks_current_execution_owner(monkeypatch, state, task_status):
    from types import SimpleNamespace
    from services.aftercare.thread_tools import AgentAftercare, RemedyRuntime
    from services.conversations import ownership

    scope = channel(True)
    original = dict(scope["binding"], purpose="CANCEL")
    receipt = receipt_for(original)
    operation = dict(receipt.operation, operation="aftercare.cancel", business_key="cancel:45",
                     source=dict(receipt.operation["source"], purpose="CANCEL"))
    current = dict(original, owner_revision=3, owner_epoch=6)
    owner = dict(operation["ownership"], owner_revision=current["owner_revision"])
    monkeypatch.setattr(ownership, "locked_lease", lambda *_: dict(scope["lease"], owner_epoch=6))
    monkeypatch.setattr(ownership, "database_now", lambda _: NOW)
    authority = SimpleNamespace(permits=lambda *_: True)
    runtime = RemedyRuntime(None, None, authority, None, lambda *_: (None, owner, True))
    checked = []
    proposal = dict(receipt.accepted, binding=original, output=dict(tool="aftercare.cancel.propose"))
    service = AgentAftercare(runtime, binding=current, proposal=proposal, operation=operation,
                             guard=lambda c, command: checked.append(command), record=None)
    service._check_lookup(None, operation, state, task_status)
    assert checked == [operation]
    owner.update(owner_revision=original["owner_revision"])
    with pytest.raises(ValueError, match="execution ownership"):
        service._check_lookup(None, operation, state, task_status)
