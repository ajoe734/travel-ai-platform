"""FV1-APP-DEV-4 接回 FV1-APP 的總覽、工作詳情與決策提交，僅模擬外部渠道。"""

from typing import NamedTuple
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.workbench.errors import (
    AuthorizationStaleError,
    DecisionNotPendingError,
    WorkNotFoundError,
)
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository


TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
BEFORE = "2026-12-19T00:59:59Z"
EXPIRES = "2026-12-19T01:00:00Z"


class Proposal(NamedTuple):
    work: dict
    decision: dict

    @property
    def work_id(self):
        return self.work["id"]


class Snapshot(NamedTuple):
    home: dict
    detail: dict
    work: dict
    decision: dict
    tasks: list


def propose(service, tenant, name):
    content = f"{name}，平日下午兩點開放四人，提供中文導覽。"
    work = service.propose_service_revision(
        tenant,
        {"tenant_id": tenant, "id": str(uuid4())},
        {"actor_kind": "EMPLOYEE", "actor_id": str(uuid4())},
        now="2026-12-18T01:00:00Z",
        due_at="2026-12-20T01:00:00Z",
        merchant_text=content,
        fields={
            "name": name,
            "content": content,
            "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
            "duration_minutes": 60,
            "capacity": 4,
            "available_times": "平日 14:00",
            "onsite_note": "中文導覽",
            "channels": ["WEB"],
        },
    )
    service.submit_missing_input(
        tenant, work["id"], "2026-12-18T01:01:00Z", asset_ref="demo-tea", rights_confirmed=True,
    )
    pending, decision = service.request_decision(
        tenant, work["id"], "2026-12-18T01:02:00Z", expires_at=EXPIRES,
    )
    assert pending["tenant_id"] == tenant
    assert pending["id"] == work["id"]
    assert decision["display_payload"]["name"] == name
    assert decision["expires_at"] == "2026-12-19T01:00:00+00:00"
    return Proposal(pending, decision)


@pytest.fixture
def scenario(monkeypatch):
    repo = InMemoryWorkbenchRepository()
    channel = OtaDelayedPublicationMock()
    submit = Mock(wraps=channel.submit_publication)
    reconcile = Mock(wraps=channel.reconcile)
    monkeypatch.setattr(channel, "submit_publication", submit)
    monkeypatch.setattr(channel, "reconcile", reconcile)
    service = WorkbenchService(repository=repo, connector=channel)
    sibling = propose(service, TENANT, "午後茶席")
    target = propose(service, TENANT, "茶園走讀")
    foreign = propose(service, OTHER, "茶器導覽")
    proposals = (sibling, target, foreign)
    assert len({work["id"] for work, _ in proposals}) == 3
    assert len({decision["payload_hash"] for _, decision in proposals}) == 3
    yield service, repo, proposals
    # 批准只排入執行，須等 run_worker_tick 才能對外送出。
    submit.assert_not_called()
    reconcile.assert_not_called()


def snapshot(scenario, running_id=None):
    service, repo, proposals = scenario
    result = {}
    for tenant in (TENANT, OTHER):
        rows = service.get_home_view(tenant)
        homes = {row["work_id"]: row for row in rows}
        assert len(homes) == len(rows)
        assert set(homes) == {w["id"] for w, _ in proposals if w["tenant_id"] == tenant}
        for original, requested in proposals:
            work_id = original["id"]
            if original["tenant_id"] != tenant:
                with pytest.raises(WorkNotFoundError):
                    service.get_work_status(tenant, work_id)
                assert repo.get_work(tenant, work_id) is None
                assert repo.get_decision(tenant, requested["id"]) is None
                assert repo.list_tasks_for_work(tenant, work_id) == []
                continue

            home = homes[work_id]
            detail = service.get_work_status(tenant, work_id)
            work = repo.get_work(tenant, work_id)
            decision = repo.get_decision(tenant, requested["id"])
            tasks = repo.list_tasks_for_work(tenant, work_id)
            result[work_id] = Snapshot(home, detail, work, decision, tasks)
            assert detail["work_id"] == work["id"] == work_id
            assert decision["tenant_id"] == work["tenant_id"] == tenant
            assert decision["work_id"] == {"tenant_id": tenant, "id": work_id}
            assert home["objective"] == work["objective"] == original["objective"]
            assert home["status"] == detail["status"] == work["status"]
            assert detail["waiting_input"] is None
            assert detail["waiting_decision"] == work.get("waiting_decision")

            if work_id != running_id:
                assert work == original
                assert decision == requested
                assert work["status"] == "WAITING_DECISION"
                assert decision["status"] == "PENDING"
                assert detail["waiting_decision"]["decision_ref"] == {"tenant_id": tenant, "id": decision["id"]}
                card = home["decision_card"]
                assert card["decision_id"] == decision["id"]
                for key in ("revision", "payload_hash", "options", "display_payload", "expires_at"):
                    assert card[key] == decision[key]
                assert detail["channels"] == {}
                assert not work.get("execution_task_refs")
                assert tasks == []
            else:
                assert work["status"] == "RUNNING"
                assert decision == dict(requested, status="APPROVED", selected_option_id="approve")
                assert "decision_card" not in home
                assert home["work_status"] == detail
                assert detail["waiting_decision"] is None
                assert detail["channels"] == {"WEB": "not_started"}
                assert sorted(task["kind"] for task in tasks) == ["ACTION", "GROUP"]
                assert len(work["execution_task_refs"]) == 2
                for task in tasks:
                    assert task["work_id"] == decision["work_id"]
                    assert {"tenant_id": tenant, "id": task["id"]} in work["execution_task_refs"]
                    if task["kind"] == "GROUP":
                        assert task["request_snapshot"]["name"] == requested["display_payload"]["name"]
                        assert task["request_snapshot"]["manifest_items"] == requested["display_payload"]["manifest_items"]
                    elif task["kind"] == "ACTION":
                        assert task["request_snapshot"] in requested["display_payload"]["manifest_items"]
                        assert task["request_snapshot"]["channel"] == "WEB"
                        assert task["request_snapshot"]["resource_ref"] == {"tenant_id": tenant, "id": work_id}
    return result


def approval(card):
    return {
        "decision_id": card["decision_id"],
        "now": BEFORE,
        "selected_option_id": "approve",
        "if_match_revision": card["revision"],
        "if_match_payload_hash": card["payload_hash"],
    }


@pytest.mark.parametrize("invalid", ["revision", "payload_hash"])
def test_stale_approval(scenario, invalid):
    service, _, (sibling, target, _) = scenario
    before = snapshot(scenario)
    request = approval(before[target.work_id].home["decision_card"])
    if invalid == "revision":
        request["if_match_revision"] += 1
    else:
        request["if_match_payload_hash"] = sibling.decision["payload_hash"]
    with pytest.raises(AuthorizationStaleError):
        service.submit_decision(TENANT, **request)
    assert snapshot(scenario) == before


def test_approval_at_expiry(scenario):
    service, _, (_, target, _) = scenario
    before = snapshot(scenario)
    request = approval(before[target.work_id].home["decision_card"])
    request["now"] = EXPIRES
    with pytest.raises(DecisionNotPendingError):
        service.submit_decision(TENANT, **request)
    assert snapshot(scenario) == before


def test_cross_tenant_approval(scenario):
    service, _, (_, target, foreign) = scenario
    before = snapshot(scenario)
    for caller, proposal in ((OTHER, target), (TENANT, foreign)):
        request = approval(before[proposal.work_id].home["decision_card"])
        with pytest.raises(WorkNotFoundError):
            service.submit_decision(caller, **request)
        assert snapshot(scenario) == before


def test_approval_before_expiry_and_replay(scenario):
    service, _, (_, target, _) = scenario
    work_id = target.work_id
    before = snapshot(scenario)
    request = approval(before[work_id].home["decision_card"])
    running = service.submit_decision(TENANT, **request)
    after = snapshot(scenario, running_id=work_id)
    assert running == after[work_id].work
    for other_id in before.keys() - {work_id}:
        assert after[other_id] == before[other_id]

    with pytest.raises(DecisionNotPendingError):
        service.submit_decision(TENANT, **request)
    assert snapshot(scenario, running_id=work_id) == after
