#!/usr/bin/env python3
"""Executable contract tests for backlog ENG-06 (商家工作台接真實工作狀態).

Each test maps to a line of docs/collaboration/backlog.md#eng-06's
acceptance list; the mapping is restated in
specs/workbench/acceptance-trace.md. These exercise the real
services/workbench/service.py against the ENG-01 domain schemas and the
ENG-04 connector mock (no re-implemented shadow logic, no database/browser).
"""
from __future__ import annotations

import importlib
import unittest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.authorization import canonical_json
from services.workbench import schema_validation
from services.workbench.errors import (
    AuthorizationStaleError,
    CrossTenantReferenceRejectedError,
    DecisionNotPendingError,
    InvalidServiceRevisionFieldError,
    MissingRequiredInputError,
    WorkNotFoundError,
    WorkPhaseMismatchError,
)
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository

TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER_TENANT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CASE_ID = {"tenant_id": TENANT, "id": "00000000-0000-4000-8000-000000000001"}
MERCHANT = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-0000000000e1"}

MERCHANT_TEXT = (
    "原本的完整體驗保留。另做60分鐘品飲，兩款茶和一份茶點，不含沖泡實作。"
    "平日14:00，每人680元，最多6人，和原活動共用老師。現場中文示範，搭配英文說明卡。"
)


def _valid_fields(**overrides) -> dict:
    fields = {
        "name": "60 分鐘品飲版",
        "content": MERCHANT_TEXT,
        "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
        "duration_minutes": 60,
        "capacity": 6,
        "available_times": "平日 14:00",
        "onsite_note": "中文示範＋英文說明卡",
        "channels": ["WEB", "PARTNER"],
    }
    fields.update(overrides)
    return fields


def _new_repository() -> InMemoryWorkbenchRepository:
    repository = InMemoryWorkbenchRepository(strict_cases=True)
    repository.seed_case(TENANT, CASE_ID["id"])
    return repository


def _new_service(connector: OtaDelayedPublicationMock | None = None) -> WorkbenchService:
    return WorkbenchService(repository=_new_repository(), connector=connector)


def _publication_business_key(
    repository: InMemoryWorkbenchRepository, tenant_id: str, work_id: str, channel: str
) -> str:
    tasks = [
        task for task in repository.list_tasks_for_work(tenant_id, work_id)
        if task["kind"] == "ACTION"
        and task["operation"] == "publication.update"
        and task["request_snapshot"]["channel"] == channel
    ]
    assert len(tasks) == 1
    task = tasks[0]
    assert task["tenant_id"] == tenant_id
    assert task["work_id"] == {"tenant_id": tenant_id, "id": work_id}
    assert task["business_key"] == f"publication.update:{work_id}:{channel.lower()}"
    return task["business_key"]


def _propose_and_approve(service: WorkbenchService, channels=("WEB", "PARTNER")) -> tuple[dict, dict]:
    """Walks the merchant-facing steps only: discuss -> material -> review ->
    approve. Returns (work, decision_as_approved)."""
    fields = _valid_fields(channels=list(channels))
    work = service.propose_service_revision(
        TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
        merchant_text=MERCHANT_TEXT, fields=fields,
    )
    service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="asset-demo-card", rights_confirmed=True)
    work, decision = service.request_decision(TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z")
    work = service.submit_decision(
        TENANT, decision["id"], now="2026-11-27T01:10:00Z", selected_option_id="approve",
        if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
    )
    decision = service._repo.get_decision(TENANT, decision["id"])
    return work, decision


class ProposalPreservesVerbatimContent(unittest.TestCase):
    """backlog ENG-06: 模型解析出的內容可核對且不被固定範例覆蓋."""

    def test_decision_card_content_equals_merchants_own_text_not_a_canned_example(self) -> None:
        service = _new_service()
        custom_text = "改成咖啡拉花體驗，兩杯咖啡，不含拉花教學。平日15:00，每人500元，最多4人。"
        custom_price = {"amount_minor_units": "50000", "currency": "TWD", "currency_scale_ref": "twd-v1"}
        fields = _valid_fields(name="咖啡拉花體驗", content=custom_text, capacity=4, duration_minutes=45, price=custom_price)
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=custom_text, fields=fields,
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_waived=True)
        _, decision = service.request_decision(TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z")

        self.assertEqual(decision["display_payload"]["content"], custom_text)
        self.assertNotIn("兩款茶", decision["display_payload"]["content"])
        self.assertEqual(decision["display_payload"]["price"], custom_price)

    def test_mismatched_content_field_is_rejected_before_any_work_is_created(self) -> None:
        service = _new_service()
        fields = _valid_fields(content="與 merchant_text 不符的內容，不得被服務自行改寫或代換成固定範例示意文字。")
        with self.assertRaises(InvalidServiceRevisionFieldError):
            service.propose_service_revision(
                TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
                merchant_text=MERCHANT_TEXT, fields=fields,
            )
        self.assertEqual(service._repo.list_works(TENANT), [])


class InvalidFieldsRejectedByBackend(unittest.TestCase):
    """backlog ENG-06: 容量等不合法值在前後端都被拒絕 (backend half; see
    tests/workbench_frontend_test.cjs for the matching frontend half)."""

    def test_zero_capacity_rejected(self) -> None:
        service = _new_service()
        with self.assertRaises(InvalidServiceRevisionFieldError):
            service.propose_service_revision(
                TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
                merchant_text=MERCHANT_TEXT, fields=_valid_fields(capacity=0),
            )

    def test_nine_capacity_rejected(self) -> None:
        service = _new_service()
        with self.assertRaises(InvalidServiceRevisionFieldError):
            service.propose_service_revision(
                TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
                merchant_text=MERCHANT_TEXT, fields=_valid_fields(capacity=9),
            )

    def test_one_and_eight_capacity_accepted(self) -> None:
        service = _new_service()
        for capacity in (1, 8):
            with self.subTest(capacity=capacity):
                work = service.propose_service_revision(
                    TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
                    merchant_text=MERCHANT_TEXT, fields=_valid_fields(capacity=capacity),
                )
                self.assertEqual(work["status"], "WAITING_INPUT")

    def test_zero_price_rejected(self) -> None:
        service = _new_service()
        with self.assertRaises(InvalidServiceRevisionFieldError):
            service.propose_service_revision(
                TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
                merchant_text=MERCHANT_TEXT,
                fields=_valid_fields(price={"amount_minor_units": "0", "currency": "TWD", "currency_scale_ref": "twd-v1"}),
            )

    def test_duration_under_15_minutes_rejected(self) -> None:
        service = _new_service()
        with self.assertRaises(InvalidServiceRevisionFieldError):
            service.propose_service_revision(
                TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
                merchant_text=MERCHANT_TEXT, fields=_valid_fields(duration_minutes=10),
            )


class PublicationChannelProjection(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = _new_repository()
        self.service = WorkbenchService(repository=self.repo)
        work, _ = _propose_and_approve(self.service, channels=("WEB",))
        self.work_id = work["id"]

    def add_action(self, task_id: str, operation: str, snapshot: dict) -> None:
        self.repo._tasks[(TENANT, task_id)] = {
            "id": task_id, "tenant_id": TENANT, "work_id": {"tenant_id": TENANT, "id": self.work_id},
            "kind": "ACTION", "operation": operation, "request_snapshot": snapshot, "status": "NEW",
        }

    def test_notification_only_has_no_publication_channels(self) -> None:
        self.repo._tasks.clear()
        self.add_action("notice", "notification.send", {"route": {"channel_id": "EMAIL"}})
        self.assertEqual(self.service.get_work_status(TENANT, self.work_id)["channels"], {})

    def test_only_publication_actions_contribute_channels(self) -> None:
        # 核准流程已建立 publication.update GROUP 及 WEB ACTION。
        self.service.run_worker_tick(TENANT, self.work_id, now="2026-11-27T01:11:00Z")
        self.add_action("notice", "notification.send", {"route": {"channel_id": "EMAIL"}})
        self.add_action("other", "order.create", {"channel": "DIRECT"})
        self.assertEqual(self.service.get_work_status(TENANT, self.work_id)["channels"], {"WEB": "pending"})

    def test_invalid_publication_data_still_raises(self) -> None:
        action = next(task for task in self.repo._tasks.values() if task["kind"] == "ACTION")
        del action["request_snapshot"]["channel"]
        with self.assertRaises(KeyError) as missing:
            self.service.get_work_status(TENANT, self.work_id)
        self.assertEqual(missing.exception.args, ("channel",))

        action["request_snapshot"]["channel"] = "WEB"
        action["status"] = "INVALID"
        with self.assertRaises(KeyError) as unknown:
            self.service.get_work_status(TENANT, self.work_id)
        self.assertEqual(unknown.exception.args, ("INVALID",))


class PendingNeverShownAsSuccess(unittest.TestCase):
    """backlog ENG-06: 後端仍 pending 時首頁不顯示已成功."""

    def test_channels_stay_not_started_until_dispatched(self) -> None:
        service = _new_service()
        work, _ = _propose_and_approve(service)
        status = service.get_work_status(TENANT, work["id"])
        self.assertEqual(status["status"], "RUNNING")
        self.assertEqual(status["channels"], {"WEB": "not_started", "PARTNER": "not_started"})

    def test_channel_stays_pending_through_async_submission_not_live(self) -> None:
        service = _new_service()
        work, _ = _propose_and_approve(service)
        work = service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")
        status = service.get_work_status(TENANT, work["id"])
        self.assertEqual(status["status"], "WAITING_EXTERNAL")
        self.assertEqual(status["channels"], {"WEB": "pending", "PARTNER": "pending"})
        self.assertNotIn("live", status["channels"].values())
        # a second reconcile tick without any external review event must still not claim success
        work = service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:12:00Z")
        status = service.get_work_status(TENANT, work["id"])
        self.assertEqual(status["channels"], {"WEB": "pending", "PARTNER": "pending"})

    def test_only_a_real_terminal_readback_turns_a_channel_live(self) -> None:
        connector = OtaDelayedPublicationMock()
        service = _new_service(connector=connector)
        work, _ = _propose_and_approve(service, channels=("WEB",))
        service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")  # dispatch -> WAITING
        status = service.get_work_status(TENANT, work["id"])
        self.assertEqual(status["channels"]["WEB"], "pending")

        web_key = _publication_business_key(service._repo, TENANT, work["id"], "WEB")
        connector.advance_review(TENANT, web_key, "LIVE_VERIFIED")
        work = service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:13:00Z")  # reconcile -> DONE
        status = service.get_work_status(TENANT, work["id"])
        self.assertEqual(status["channels"]["WEB"], "live")
        self.assertEqual(status["status"], "COMPLETED")
        self.assertTrue(status["completion_record"]["evidence_refs"])
        self.assertTrue(status["completion_evidence"])
        self.assertTrue(any(atts for atts in status["attempts"].values()))


class RefreshResumesWork(unittest.TestCase):
    """backlog ENG-06: 刷新可恢復工作."""

    def test_a_fresh_service_bound_to_the_same_store_reads_identical_state(self) -> None:
        shared_repo = _new_repository()
        service = WorkbenchService(repository=shared_repo)
        work, _ = _propose_and_approve(service)
        service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")

        # "refresh" == a brand new request-scoped service object re-reading the
        # same durable store; no client timer or localStorage snapshot is
        # involved, unlike the UX 2.1 prototype (docs/verification/prototype-audit.md §6.1).
        reloaded = WorkbenchService(repository=shared_repo)
        before = service.get_work_status(TENANT, work["id"])
        after = reloaded.get_work_status(TENANT, work["id"])
        self.assertEqual(before, after)
        self.assertEqual(after["status"], "WAITING_EXTERNAL")
        self.assertTrue(any(atts for atts in after["attempts"].values()))

    def test_home_view_after_refresh_still_shows_the_decision_card_pending(self) -> None:
        shared_repo = _new_repository()
        service = WorkbenchService(repository=shared_repo)
        fields = _valid_fields()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=fields,
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="a1", rights_confirmed=True)
        service.request_decision(TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z")

        reloaded = WorkbenchService(repository=shared_repo)
        home = reloaded.get_home_view(TENANT)
        self.assertEqual(len(home), 1)
        self.assertEqual(home[0]["status"], "WAITING_DECISION")
        self.assertEqual(home[0]["decision_card"]["display_payload"]["content"], MERCHANT_TEXT)

    def test_reloaded_service_reconciles_original_task_key_without_extra_dispatch(self) -> None:
        shared_repo = _new_repository()
        connector = OtaDelayedPublicationMock()
        submit_calls: list[str] = []
        orig_submit = connector.submit_publication

        def counted_submit(*args, **kwargs):
            submit_calls.append(args[1])
            return orig_submit(*args, **kwargs)

        connector.submit_publication = counted_submit  # type: ignore[method-assign]
        service = WorkbenchService(repository=shared_repo, connector=connector)
        work, _ = _propose_and_approve(service, channels=("WEB",))
        service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")
        web_key = _publication_business_key(shared_repo, TENANT, work["id"], "WEB")
        self.assertEqual(submit_calls, [web_key])

        reloaded = WorkbenchService(repository=shared_repo, connector=connector)
        self.assertEqual(reloaded.get_work_status(TENANT, work["id"])["channels"], {"WEB": "pending"})
        self.assertEqual(reloaded.get_home_view(TENANT)[0]["status"], "WAITING_EXTERNAL")
        self.assertEqual(submit_calls, [web_key])

        connector.advance_review(TENANT, web_key, "LIVE_VERIFIED")
        completed = reloaded.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:13:00Z")
        self.assertEqual(completed["status"], "COMPLETED")
        self.assertEqual(reloaded.get_work_status(TENANT, work["id"])["channels"], {"WEB": "live"})
        self.assertEqual(submit_calls, [web_key])
        self.assertTrue(reloaded.get_work_status(TENANT, work["id"])["completion_evidence"])


class HomeViewReflectsActualMissingFields(unittest.TestCase):
    """A merchant who already provided everything must never be told the
    asset is still missing -- docs/verification/prototype-audit.md §9:
    正式前端應讓文字與核准、工作、外部結果的實際狀態一致."""

    def test_missing_fields_clears_once_asset_is_waived_even_before_request_decision(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        home_before = service.get_home_view(TENANT)
        self.assertEqual(home_before[0]["missing_fields"], ["asset_ref", "rights_confirmed"])

        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_waived=True)
        home_after = service.get_home_view(TENANT)
        self.assertEqual(home_after[0]["status"], "WAITING_INPUT")
        self.assertEqual(home_after[0]["missing_fields"], [])

    def test_missing_fields_clears_once_asset_and_rights_are_both_provided(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="asset-demo-card")
        still_needs_rights = service.get_home_view(TENANT)[0]["missing_fields"]
        self.assertEqual(still_needs_rights, ["rights_confirmed"])

        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:06:00Z", rights_confirmed=True)
        self.assertEqual(service.get_home_view(TENANT)[0]["missing_fields"], [])


class PartialResultsAreHonest(unittest.TestCase):
    def test_one_channel_rejected_yields_partial_not_completed(self) -> None:
        connector = OtaDelayedPublicationMock()
        service = _new_service(connector=connector)
        work, _ = _propose_and_approve(service, channels=("WEB", "PARTNER"))
        service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")  # dispatch both

        web_key = _publication_business_key(service._repo, TENANT, work["id"], "WEB")
        partner_key = _publication_business_key(service._repo, TENANT, work["id"], "PARTNER")
        connector.advance_review(TENANT, web_key, "LIVE_VERIFIED")
        connector.advance_review(TENANT, partner_key, "REJECTED")
        work = service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:13:00Z")

        self.assertEqual(work["status"], "PARTIAL")
        status = service.get_work_status(TENANT, work["id"])
        self.assertEqual(status["channels"], {"WEB": "live", "PARTNER": "rejected"})
        self.assertEqual(status["partial_summary"]["completed_items"], ["WEB"])
        self.assertEqual(status["partial_summary"]["incomplete_items"][0]["item"], "PARTNER")
        self.assertIsNone(status["completion_record"])


class NormalFlowNeedsNoPerStepExecuteButton(unittest.TestCase):
    """backlog ENG-06: 正常工作不用商家逐步按執行按鈕."""

    def test_merchant_facing_calls_end_at_approval_execution_is_a_worker_tick(self) -> None:
        connector = OtaDelayedPublicationMock()
        service = _new_service(connector=connector)
        work, decision = _propose_and_approve(service, channels=("WEB", "PARTNER", ))
        # Exactly the UX 2.1 steps map 1:1 onto merchant-facing service calls:
        # discuss (propose) -> material (submit_missing_input) -> review
        # (request_decision) -> approve (submit_decision). None of them is a
        # per-channel "execute" action, and there were two channels.
        self.assertEqual(work["status"], "RUNNING")
        self.assertEqual(decision["status"], "APPROVED")

        # run_worker_tick delegates to the unified ExecutionWorker path.
        service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")  # dispatch both channels
        for channel in ("WEB", "PARTNER"):
            key = _publication_business_key(service._repo, TENANT, work["id"], channel)
            connector.advance_review(TENANT, key, "LIVE_VERIFIED")
        ticks = 0
        while service.get_work_status(TENANT, work["id"])["status"] not in ("COMPLETED", "PARTIAL", "FAILED"):
            service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:2%d:00Z" % ticks)
            ticks += 1
            self.assertLess(ticks, 10, "run_worker_tick should converge within a handful of ticks")
        self.assertEqual(service.get_work_status(TENANT, work["id"])["status"], "COMPLETED")


class TenantIsolation(unittest.TestCase):
    def test_other_tenant_cannot_read_this_tenants_work(self) -> None:
        service = _new_service()
        work, _ = _propose_and_approve(service)
        with self.assertRaises(WorkNotFoundError):
            service.get_work_status(OTHER_TENANT, work["id"])

    def test_other_tenant_cannot_advance_review_for_this_tenants_task(self) -> None:
        connector = OtaDelayedPublicationMock()
        service = _new_service(connector=connector)
        work, _ = _propose_and_approve(service, channels=("WEB",))
        service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")
        web_key = _publication_business_key(service._repo, TENANT, work["id"], "WEB")

        with self.assertRaises(KeyError):
            connector.advance_review(OTHER_TENANT, web_key, "LIVE_VERIFIED")
        self.assertEqual(service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:12:00Z")["status"], "WAITING_EXTERNAL")
        self.assertEqual(service.get_work_status(TENANT, work["id"])["channels"], {"WEB": "pending"})
        self.assertEqual(service.get_home_view(OTHER_TENANT), [])

        connector.advance_review(TENANT, web_key, "LIVE_VERIFIED")
        completed = service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:13:00Z")
        self.assertEqual(completed["status"], "COMPLETED")
        self.assertEqual(service.get_work_status(TENANT, work["id"])["channels"], {"WEB": "live"})
        with self.assertRaises(WorkNotFoundError):
            service.get_work_status(OTHER_TENANT, work["id"])


class DecisionLifecycleGuards(unittest.TestCase):
    def test_stale_if_match_is_rejected(self) -> None:
        service = _new_service()
        fields = _valid_fields()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=fields,
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="a1", rights_confirmed=True)
        _, decision = service.request_decision(TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z")

        with self.assertRaises(AuthorizationStaleError):
            service.submit_decision(
                TENANT, decision["id"], now="2026-11-27T01:10:00Z", selected_option_id="approve",
                if_match_revision=decision["revision"], if_match_payload_hash="0" * 64,
            )

    def test_deciding_twice_is_rejected(self) -> None:
        service = _new_service()
        work, decision = _propose_and_approve(service)
        with self.assertRaises(DecisionNotPendingError):
            service.submit_decision(
                TENANT, decision["id"], now="2026-11-27T01:20:00Z", selected_option_id="approve",
                if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
            )

    def test_declining_cancels_the_work_without_touching_execution(self) -> None:
        service = _new_service()
        fields = _valid_fields()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=fields,
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="a1", rights_confirmed=True)
        _, decision = service.request_decision(TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z")
        work = service.submit_decision(
            TENANT, decision["id"], now="2026-11-27T01:10:00Z", selected_option_id="defer",
            if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
        )
        self.assertEqual(work["status"], "CANCELLED")
        self.assertEqual(service._repo.list_tasks_for_work(TENANT, work["id"]), [])

    def test_submitting_input_while_already_waiting_on_decision_is_rejected(self) -> None:
        service = _new_service()
        work, _ = _propose_and_approve(service)
        with self.assertRaises(WorkPhaseMismatchError):
            service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:30:00Z", asset_waived=True)


class StoredEntitiesMatchDomainSchemas(unittest.TestCase):
    """Every persisted Work/ExecutionTask/DecisionRequest must independently
    re-validate against specs/domain/*.schema.json, not just at write time."""

    def test_completed_work_and_tasks_revalidate_against_domain_schemas(self) -> None:
        connector = OtaDelayedPublicationMock()
        service = _new_service(connector=connector)
        work, _ = _propose_and_approve(service, channels=("WEB",))
        service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")
        web_key = _publication_business_key(service._repo, TENANT, work["id"], "WEB")
        connector.advance_review(TENANT, web_key, "LIVE_VERIFIED")
        work = service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:13:00Z")

        schema_validation.validate_work(work)
        for task in service._repo.list_tasks_for_work(TENANT, work["id"]):
            schema_validation.validate_execution_task(task)


class CanonicalSnapshotBindings(unittest.TestCase):
    """Decision and task hashes must be those of the shared authorization encoder."""

    def _pending_decision(self) -> tuple[WorkbenchService, dict, dict]:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        service.submit_missing_input(
            TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="a1", rights_confirmed=True,
        )
        _, decision = service.request_decision(
            TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z",
        )
        return service, work, decision

    def _assert_stale_rejection_has_no_execution(
        self, service: WorkbenchService, work: dict, decision: dict, *, if_match_revision: int,
        if_match_payload_hash: str,
    ) -> None:
        with self.assertRaises(AuthorizationStaleError):
            service.submit_decision(
                TENANT, decision["id"], now="2026-11-27T01:10:00Z", selected_option_id="approve",
                if_match_revision=if_match_revision, if_match_payload_hash=if_match_payload_hash,
            )
        self.assertEqual(service.get_work_status(TENANT, work["id"])["status"], "WAITING_DECISION")
        self.assertEqual(service._repo.get_decision(TENANT, decision["id"])["status"], "PENDING")
        self.assertEqual(service._repo.list_tasks_for_work(TENANT, work["id"]), [])

    def test_decision_group_and_children_match_shared_canonical_hashes(self) -> None:
        service, work, decision = self._pending_decision()

        self.assertEqual(decision["canonicalization_version"], canonical_json.CANONICALIZATION_VERSION)
        self.assertEqual(decision["payload_hash"], canonical_json.payload_hash(decision["display_payload"]))

        service.submit_decision(
            TENANT, decision["id"], now="2026-11-27T01:10:00Z", selected_option_id="approve",
            if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
        )
        tasks = service._repo.list_tasks_for_work(TENANT, work["id"])
        group = next(task for task in tasks if task["kind"] == "GROUP")
        children = [task for task in tasks if task["kind"] == "ACTION"]
        self.assertEqual(group["request_hash"], canonical_json.payload_hash(group["request_snapshot"]))
        self.assertEqual(group["request_hash"], decision["payload_hash"])
        self.assertEqual(len(children), 2)
        for child in children:
            self.assertEqual(child["request_hash"], canonical_json.payload_hash(child["request_snapshot"]))

    def test_valid_hash_with_stale_revision_is_rejected_without_creating_tasks(self) -> None:
        service, work, decision = self._pending_decision()

        self._assert_stale_rejection_has_no_execution(
            service, work, decision, if_match_revision=decision["revision"] - 1,
            if_match_payload_hash=decision["payload_hash"],
        )

    def test_client_modified_display_payload_hash_is_rejected_without_creating_tasks(self) -> None:
        service, work, decision = self._pending_decision()
        modified_display_payload = dict(decision["display_payload"])
        modified_display_payload["content"] = "未重新核准的內容變更"
        modified_hash = canonical_json.payload_hash(modified_display_payload)
        self.assertNotEqual(modified_hash, decision["payload_hash"])

        self._assert_stale_rejection_has_no_execution(
            service, work, decision, if_match_revision=decision["revision"],
            if_match_payload_hash=modified_hash,
        )

    def test_retired_workbench_canonical_json_module_cannot_be_imported(self) -> None:
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("services.workbench.canonical_json")


class TenantAndApprovalTimingGuards(unittest.TestCase):
    """R1 review findings F1(a)/F1(b) (Antigravity, candidate d3aa041010e6):
    a Work must not be creatable against another tenant's case, and an
    expired decision must not still be approvable."""

    def test_proposing_against_another_tenants_case_id_is_rejected(self) -> None:
        service = _new_service()
        other_tenant_case = {"tenant_id": OTHER_TENANT, "id": "00000000-0000-4000-8000-000000000099"}
        with self.assertRaises(CrossTenantReferenceRejectedError):
            service.propose_service_revision(
                TENANT, other_tenant_case, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
                merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
            )
        self.assertEqual(service._repo.list_works(TENANT), [])

    def test_approving_an_expired_decision_is_rejected_not_run_into_running(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="a1", rights_confirmed=True)
        _, decision = service.request_decision(TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-27T01:30:00Z")

        with self.assertRaises(DecisionNotPendingError):
            service.submit_decision(
                TENANT, decision["id"], now="2026-11-27T02:00:00Z", selected_option_id="approve",
                if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
            )
        work = service.get_work_status(TENANT, work["id"])
        self.assertEqual(work["status"], "WAITING_DECISION")

    def test_proposing_against_unknown_case_is_rejected_when_strict(self) -> None:
        service = _new_service()
        unknown_case = {"tenant_id": TENANT, "id": "00000000-0000-4000-8000-000000000077"}
        with self.assertRaises(PermissionError):
            service.propose_service_revision(
                TENANT, unknown_case, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
                merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
            )
        self.assertEqual(service._repo.list_works(TENANT), [])

    def test_proposing_with_past_due_at_or_non_employee_is_rejected(self) -> None:
        service = _new_service()
        with self.assertRaises(InvalidServiceRevisionFieldError):
            service.propose_service_revision(
                TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-27T00:59:00Z",
                merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
            )
        with self.assertRaises(PermissionError):
            service.propose_service_revision(
                TENANT, CASE_ID, {"actor_kind": "PARTNER", "actor_id": MERCHANT["actor_id"]},
                now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
                merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
            )

    def test_reissued_decision_nonce_binds_actor_and_single_use(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_waived=True)
        work, decision, first_nonce = service.request_decision_with_nonce(
            TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z", actor=MERCHANT,
        )
        self.assertIsNotNone(first_nonce)
        binding = {
            "decision_id": decision["id"],
            "if_match_revision": decision["revision"],
            "if_match_payload_hash": decision["payload_hash"],
        }
        other_actor = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000088"}
        _, reissued, second_nonce = service.request_decision_with_nonce(
            TENANT, work["id"], now="2026-11-27T01:07:00Z", expires_at="2026-11-28T01:06:00Z",
            actor=other_actor, binding=binding,
        )
        self.assertEqual(reissued["id"], decision["id"])
        with self.assertRaises(Exception):
            service.submit_decision(
                TENANT, decision["id"], now="2026-11-27T01:08:00Z", selected_option_id="defer",
                if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
                approved_by=MERCHANT, nonce_id=second_nonce,
            )
        cancelled = service.submit_decision(
            TENANT, decision["id"], now="2026-11-27T01:08:00Z", selected_option_id="defer",
            if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
            approved_by=other_actor, nonce_id=second_nonce,
        )
        self.assertEqual(cancelled["status"], "CANCELLED")


class ExecutionPhaseGuards(unittest.TestCase):
    """R1 review finding F2 (Antigravity, candidate d3aa041010e6):
    run_worker_tick must reject Work phases it cannot tick (instead of an
    uncaught StopIteration) and must never rewrite a terminal Work's
    completion evidence/revision on a repeated tick."""

    def test_ticking_a_work_still_waiting_on_input_is_rejected_not_a_crash(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        with self.assertRaises(WorkPhaseMismatchError):
            service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:05:00Z")

    def test_ticking_a_waiting_decision_work_is_rejected_not_a_crash(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="a1", rights_confirmed=True)
        service.request_decision(TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z")
        with self.assertRaises(WorkPhaseMismatchError):
            service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:07:00Z")

    def test_ticking_a_cancelled_work_is_rejected(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="a1", rights_confirmed=True)
        _, decision = service.request_decision(TENANT, work["id"], now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z")
        service.submit_decision(
            TENANT, decision["id"], now="2026-11-27T01:10:00Z", selected_option_id="defer",
            if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
        )
        with self.assertRaises(WorkPhaseMismatchError):
            service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")

    def test_ticking_a_completed_work_again_does_not_rewrite_its_completion_evidence(self) -> None:
        connector = OtaDelayedPublicationMock()
        service = _new_service(connector=connector)
        work, _ = _propose_and_approve(service, channels=("WEB",))
        service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")
        web_key = _publication_business_key(service._repo, TENANT, work["id"], "WEB")
        connector.advance_review(TENANT, web_key, "LIVE_VERIFIED")
        work = service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:13:00Z")
        self.assertEqual(work["status"], "COMPLETED")
        first_completed_at = work["completion_record"]["completed_at"]
        first_revision = work["revision"]

        with self.assertRaises(WorkPhaseMismatchError):
            service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:30:00Z")
        unchanged = service.get_work_status(TENANT, work["id"])
        self.assertEqual(unchanged["completion_record"]["completed_at"], first_completed_at)
        self.assertEqual(service._repo.get_work(TENANT, work["id"])["revision"], first_revision)

    def test_legacy_advance_execution_removed_and_external_io_outside_tx(self) -> None:
        repo = InMemoryWorkbenchRepository()
        tx_states_during_io: list[int] = []
        service = WorkbenchService(repository=repo)
        orig_submit = service._connector.submit_publication

        def spy_submit(*args, **kwargs):
            tx_states_during_io.append(repo.active_tx_count)
            return orig_submit(*args, **kwargs)

        service._connector.submit_publication = spy_submit  # type: ignore[method-assign]
        self.assertFalse(hasattr(service, "advance_execution"))
        work, _ = _propose_and_approve(service, channels=("WEB",))
        service.run_worker_tick(TENANT, work["id"], now="2026-11-27T01:11:00Z")
        self.assertEqual(tx_states_during_io, [0])

    def test_channel_review_simulation_command_removed_from_workbench_service(self) -> None:
        service = _new_service()
        self.assertFalse(hasattr(WorkbenchService, "simulate_channel_review_result"))
        self.assertFalse(hasattr(service, "simulate_channel_review_result"))
        with self.assertRaises(AttributeError):
            getattr(service, "simulate_channel_review_result")


class RightsConfirmationIsPerAsset(unittest.TestCase):
    """R1 review finding F3(a) (Antigravity, candidate d3aa041010e6): a
    previously confirmed rights_confirmed=True must not silently carry over
    to a different, later-supplied asset_ref, and a submit_missing_input
    call must not accept contradictory or empty asset fields."""

    def test_invalid_material_cannot_change_work_or_create_a_decision(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        work_id = work["id"]
        draft = service._repo.get_draft(TENANT, work_id)
        for fields in (
            {"asset_ref": "card", "rights_confirmed": "false"},
            {"asset_ref": "card", "rights_confirmed": 1},
            {"asset_ref": "card", "rights_confirmed": None},
            {"asset_waived": "false"},
            {"asset_waived": 1},
            {"asset_ref": "card", "asset_waived": 0},
            {"asset_ref": " \t　", "rights_confirmed": True},
            {"asset_ref": ["card"], "rights_confirmed": True},
            {"rights_confirmed": True},
            {},
        ):
            with self.subTest(fields=fields):
                with self.assertRaises(InvalidServiceRevisionFieldError):
                    service.submit_missing_input(TENANT, work_id, now="2026-11-27T01:05:00Z", **fields)
                self.assertEqual(service._repo.get_work(TENANT, work_id), work)
                self.assertEqual(service._repo.get_draft(TENANT, work_id), draft)
                with self.assertRaises(MissingRequiredInputError):
                    service.request_decision(
                        TENANT, work_id, now="2026-11-27T01:06:00Z", expires_at="2026-11-28T01:06:00Z"
                    )

    def test_decision_schema_rejects_blank_or_waived_asset_references(self) -> None:
        for fields in ({"asset_ref": " \t　"}, {"asset_ref": "card", "asset_waived": True}):
            with self.subTest(fields=fields):
                revision = _valid_fields(rights_confirmed=True, **fields)
                self.assertFalse(schema_validation.SERVICE_REVISION_VALIDATOR.is_valid(revision))

    def test_replacing_the_asset_resets_rights_confirmation(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="asset-a", rights_confirmed=True)
        self.assertEqual(service.get_home_view(TENANT)[0]["missing_fields"], [])

        # A different asset is substituted without re-confirming rights --
        # the old confirmation must not leak onto the new asset.
        service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:06:00Z", asset_ref="asset-b")
        self.assertEqual(service.get_home_view(TENANT)[0]["missing_fields"], ["rights_confirmed"])

    def test_empty_asset_ref_is_rejected(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        with self.assertRaises(InvalidServiceRevisionFieldError):
            service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="")

    def test_asset_ref_and_asset_waived_together_is_rejected(self) -> None:
        service = _new_service()
        work = service.propose_service_revision(
            TENANT, CASE_ID, MERCHANT, now="2026-11-27T01:00:00Z", due_at="2026-11-28T01:00:00Z",
            merchant_text=MERCHANT_TEXT, fields=_valid_fields(),
        )
        with self.assertRaises(InvalidServiceRevisionFieldError):
            service.submit_missing_input(TENANT, work["id"], now="2026-11-27T01:05:00Z", asset_ref="asset-a", asset_waived=True)


class ExplicitRepositoryRequirement(unittest.TestCase):
    """FV1-EXECUTION: 禁止 __getattr__ 相容入口與測試脈絡隱性記憶體建構。"""

    def test_workbench_service_rejects_missing_or_none_repository_even_in_tests(self) -> None:
        with self.assertRaises(TypeError):
            WorkbenchService()  # type: ignore[call-arg]
        with self.assertRaises(TypeError):
            WorkbenchService(None)
        with self.assertRaises(TypeError):
            WorkbenchService(repository=None)

    def test_workbench_repository_module_exposes_no_getattr_or_inmemory_alias(self) -> None:
        import services.workbench.repository as wb_repo
        import services.workbench.service as wb_svc

        self.assertFalse(hasattr(wb_repo, "__getattr__"))
        self.assertFalse(hasattr(wb_repo, "WorkbenchRepository"))
        with self.assertRaises(AttributeError):
            getattr(wb_repo, "WorkbenchRepository")
        self.assertFalse(hasattr(wb_svc, "_called_from_tests"))


if __name__ == "__main__":
    unittest.main()
