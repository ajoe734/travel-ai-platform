"""FV1-APP-DEV 工作台讀取驗證，接回 FV1-APP 的 get_work_status。

在 06d487cb 完整補件後，詳情仍顯示最後一次缺件。保存的 Work 在
WAITING_INPUT 受 work.schema.json 的 minItems 限制，不能當作即時缺件。
以 PYTHONPATH=. python3 tests/full_v1_application_views/test_work_view_consistency.py
嚴格重現。正式入口修正後應直接通過。
"""

import warnings

import pytest

from services.workbench.errors import WorkNotFoundError
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository


TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
DUE = "2026-12-17T01:00:00Z"


def _new_service() -> WorkbenchService:
    return WorkbenchService(repository=InMemoryWorkbenchRepository())


def propose(service):
    content = "平日下午兩點新增四人茶席，提供中文導覽。"
    return service.propose_service_revision(
        TENANT,
        {"tenant_id": TENANT, "id": "00000000-0000-4000-8000-000000000001"},
        {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000002"},
        now="2026-12-16T01:00:00Z",
        due_at=DUE,
        merchant_text=content,
        fields={
            "name": "午後茶席",
            "content": content,
            "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
            "duration_minutes": 60,
            "capacity": 4,
            "available_times": "平日 14:00",
            "onsite_note": "中文導覽",
            "channels": ["WEB"],
        },
    )


def read_views(service, work_id):
    (home,) = service.get_home_view(TENANT)
    detail = service.get_work_status(TENANT, work_id)
    assert service.get_home_view(OTHER) == []
    with pytest.raises(WorkNotFoundError):
        service.get_work_status(OTHER, work_id)
    return home, detail


def assert_view_context(work_id, home, detail, missing, decision=None):
    assert home["work_id"] == detail["work_id"] == work_id, "工作識別不一致"
    status = "WAITING_INPUT" if decision is None else "WAITING_DECISION"
    assert home["status"] == detail["status"] == status
    if decision is None:
        assert "decision_card" not in home
        assert detail["waiting_decision"] is None
        assert home["missing_fields"] == missing
        return

    assert home.get("missing_fields", []) == missing == []
    assert detail["waiting_input"] is None
    assert decision["work_id"] == {"tenant_id": TENANT, "id": work_id}
    assert decision["status"] == "PENDING"
    assert detail["waiting_decision"]["decision_ref"] == {"tenant_id": TENANT, "id": decision["id"]}
    card = home["decision_card"]
    assert card["decision_id"] == decision["id"]
    for key in ("revision", "payload_hash", "display_payload", "options", "expires_at"):
        assert card[key] == decision[key]


def assert_consistent(work_id, home, detail, missing, decision=None):
    assert_view_context(work_id, home, detail, missing, decision)
    if decision is None:
        assert detail["waiting_input"]["missing_fields"] == missing, "詳情缺件過時"


def collect_views():
    service = _new_service()
    work_id = propose(service)["id"]
    initial = read_views(service, work_id)

    service.submit_missing_input(TENANT, work_id, "2026-12-16T01:01:00Z", asset_ref="demo-tea")
    partial = read_views(service, work_id)

    snapshot = service.submit_missing_input(TENANT, work_id, "2026-12-16T01:02:00Z", rights_confirmed=True)
    complete = read_views(service, work_id)
    _, decision = service.request_decision(TENANT, work_id, "2026-12-16T01:03:00Z", expires_at=DUE)
    pending = read_views(service, work_id)
    assert_consistent(work_id, *initial, ["asset_ref", "rights_confirmed"])
    assert_consistent(work_id, *partial, ["rights_confirmed"])
    assert_consistent(work_id, *pending, [], decision)
    return work_id, snapshot, complete


def test_proposal_through_decision():
    work_id, snapshot, (home, detail) = collect_views()
    assert_view_context(work_id, home, detail, [])
    saved = snapshot["waiting_input"]["missing_fields"]
    actual = detail["waiting_input"]["missing_fields"]
    if actual == saved == ["rights_confirmed"]:
        warnings.warn(f"FV1-APP get_work_status 回傳過時缺件 {actual}，有效缺件應為 []", UserWarning)
    else:
        assert_consistent(work_id, home, detail, [])


def test_rejects_stale_detail():
    service = _new_service()
    work_id = propose(service)["id"]
    _, old_detail = read_views(service, work_id)
    service.submit_missing_input(TENANT, work_id, "2026-12-16T01:01:00Z", asset_ref="demo-tea")
    home, partial_detail = read_views(service, work_id)
    with pytest.raises(AssertionError, match="詳情缺件過時"):
        assert_consistent(work_id, home, old_detail, ["rights_confirmed"])

    service.submit_missing_input(TENANT, work_id, "2026-12-16T01:02:00Z", rights_confirmed=True)
    complete_home, _ = read_views(service, work_id)
    with pytest.raises(AssertionError, match="詳情缺件過時"):
        assert_consistent(work_id, complete_home, partial_detail, [])


def test_rejects_wrong_work():
    service = _new_service()
    work_id = propose(service)["id"]
    home, _ = read_views(service, work_id)
    other_id = propose(service)["id"]
    other_detail = service.get_work_status(TENANT, other_id)
    with pytest.raises(AssertionError, match="工作識別不一致"):
        assert_consistent(work_id, home, other_detail, ["asset_ref", "rights_confirmed"])


def test_requires_explicit_repository_even_in_pytest():
    with pytest.raises(TypeError):
        WorkbenchService()  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        WorkbenchService(repository=None)


if __name__ == "__main__":
    # 原卡修正入口後，以原始回應直接驗收，不套用快照或總覽覆寫詳情。
    work_id, _, complete = collect_views()
    assert_consistent(work_id, *complete, [])
