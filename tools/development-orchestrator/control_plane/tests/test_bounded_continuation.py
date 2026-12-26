from __future__ import annotations

import re
import unittest

from control_plane.domain import bounded_continuation


def _parent_task(task_id: str = "PARENT-01", **overrides):
    task = {
        "id": task_id,
        "status": "acceptance",
        "owner": "Codex",
        "reviewer": "Claude",
        "external_gate": True,
        "depends_on": [],
    }
    task.update(overrides)
    return task


def _idle_summary(parent_id: str = "PARENT-01", blocker: str = "external_gate"):
    return {
        "affected_tasks": [
            {
                "id": parent_id,
                "status": "acceptance" if blocker == "external_gate" else "blocked",
                "blocker": blocker,
                "blocking_reason": "waiting on external sign-off",
                "missing_required_acceptance": [],
            }
        ],
        "reason_categories": [blocker],
    }


def _gap(gap_id: str, *, status: str = "open", requires_external: bool = False, title: str | None = None, **extra):
    payload = {
        "id": gap_id,
        "title": title or f"Close {gap_id}",
        "status": status,
        "requires_external": requires_external,
    }
    payload.update(extra)
    return payload


class BoundedContinuationDomainTests(unittest.TestCase):
    def test_selects_single_self_completable_gap_when_board_idle_on_external_gate(self) -> None:
        parent = _parent_task(
            continuation_gaps=[
                _gap("gap-ext", status="open", requires_external=True),
                _gap("gap-1", status="open", requires_external=False),
                _gap("gap-2", status="open", requires_external=False),
            ]
        )
        plan = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent],
            {parent["id"]: parent},
            max_consecutive_tasks=3,
        )
        self.assertIsNotNone(plan.candidate)
        self.assertEqual(plan.candidate.parent_id, "PARENT-01")
        self.assertEqual(plan.candidate.gap.id, "gap-1")
        self.assertEqual(
            plan.candidate.task_id,
            bounded_continuation.continuation_task_id("PARENT-01", "gap-1"),
        )
        self.assertEqual(plan.candidate.consecutive_count, 0)
        self.assertEqual(plan.candidate.max_consecutive_tasks, 3)
        self.assertEqual(len(plan.assessments), 1)
        self.assertEqual(plan.assessments[0].decision, "continue")
        self.assertEqual(plan.assessments[0].reason, "eligible_gap")

    def test_never_guesses_gaps_from_free_text_or_malformed_fields(self) -> None:
        cases = [
            ("missing", {}),
            ("empty_list", {"continuation_gaps": []}),
            ("string_in_gaps", {"continuation_gaps": "finish remaining unit tests"}),
            ("free_text_fields_only", {
                "next": "TODO: add regression test for timeout",
                "summary_zh": "還有兩個可以自己做的缺口",
                "acceptance": ["Finish local verification"],
            }),
            ("non_bool_requires_external_str", {
                "continuation_gaps": [{"id": "gap-1", "title": "Fix", "status": "open", "requires_external": "false"}],
            }),
            ("non_bool_requires_external_int", {
                "continuation_gaps": [{"id": "gap-1", "title": "Fix", "status": "open", "requires_external": 0}],
            }),
            ("non_bool_requires_external_none", {
                "continuation_gaps": [{"id": "gap-1", "title": "Fix", "status": "open", "requires_external": None}],
            }),
        ]
        for label, extra in cases:
            with self.subTest(label=label):
                parent = _parent_task(**extra)
                plan = bounded_continuation.plan_bounded_continuation(
                    _idle_summary(),
                    [parent],
                    {parent["id"]: parent},
                )
                self.assertIsNone(plan.candidate)
                self.assertEqual(len(plan.assessments), 1)
                self.assertEqual(plan.assessments[0].decision, "stop")
                self.assertEqual(plan.assessments[0].reason, "no_structured_gaps")

    def test_skips_when_only_external_gaps_remain(self) -> None:
        parent = _parent_task(
            continuation_gaps=[
                _gap("gap-done", status="done", requires_external=False),
                _gap("gap-ext", status="open", requires_external=True),
            ]
        )
        plan = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent],
            {parent["id"]: parent},
        )
        self.assertIsNone(plan.candidate)
        self.assertEqual(plan.assessments[0].decision, "stop")
        self.assertEqual(plan.assessments[0].reason, "only_external_gaps_remaining")

    def test_returns_empty_plan_when_shared_idle_summary_is_none(self) -> None:
        parent = _parent_task(continuation_gaps=[_gap("gap-1")])
        plan = bounded_continuation.plan_bounded_continuation(
            None,
            [parent],
            {parent["id"]: parent},
        )
        self.assertIsNone(plan.candidate)
        self.assertEqual(plan.assessments, ())

    def test_enforces_at_most_one_open_continuation_per_parent(self) -> None:
        for child_status in ("in_progress", "blocked"):
            with self.subTest(child_status=child_status):
                parent = _parent_task(continuation_gaps=[_gap("gap-1"), _gap("gap-2")])
                child_id = bounded_continuation.continuation_task_id("PARENT-01", "gap-1")
                child = {
                    "id": child_id,
                    "status": child_status,
                    "owner": "Antigravity",
                    "reviewer": "Codex",
                    "auto_generated": True,
                    "continuation_parent": "PARENT-01",
                    "continuation_gap_id": "gap-1",
                }
                plan = bounded_continuation.plan_bounded_continuation(
                    _idle_summary(),
                    [parent, child],
                    {parent["id"]: parent, child_id: child},
                )
                self.assertIsNone(plan.candidate)
                self.assertEqual(plan.assessments[0].decision, "stop")
                self.assertEqual(plan.assessments[0].reason, "open_continuation_exists")

    def test_stops_on_no_progress_when_completed_continuation_leaves_gap_open(self) -> None:
        parent = _parent_task(continuation_gaps=[_gap("gap-1"), _gap("gap-2")])
        child_id = bounded_continuation.continuation_task_id("PARENT-01", "gap-1")
        child = {
            "id": child_id,
            "status": "done",
            "owner": "Antigravity",
            "reviewer": "Codex",
            "auto_generated": True,
            "continuation_parent": "PARENT-01",
            "continuation_gap_id": "gap-1",
        }
        plan_live = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent, child],
            {parent["id"]: parent, child_id: child},
        )
        self.assertIsNone(plan_live.candidate)
        self.assertEqual(plan_live.assessments[0].decision, "stop")
        self.assertEqual(plan_live.assessments[0].reason, "gap_no_progress")
        self.assertEqual(plan_live.assessments[0].gap_id, "gap-1")
        self.assertEqual(plan_live.assessments[0].task_id, child_id)

        plan_archived = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent],
            {parent["id"]: parent},
            archived_task_ids={child_id},
        )
        self.assertIsNone(plan_archived.candidate)
        self.assertEqual(plan_archived.assessments[0].decision, "stop")
        self.assertEqual(plan_archived.assessments[0].reason, "gap_no_progress")
        self.assertEqual(plan_archived.assessments[0].gap_id, "gap-1")
        self.assertEqual(plan_archived.assessments[0].task_id, child_id)

    def test_does_not_duplicate_same_gap_from_live_archive_or_persisted_state(self) -> None:
        parent = _parent_task(continuation_gaps=[_gap("gap-1")])
        child_id = bounded_continuation.continuation_task_id("PARENT-01", "gap-1")

        # Live superseded child prevents re-creating same gap.
        superseded_child = {
            "id": child_id,
            "status": "superseded",
            "owner": "Antigravity",
            "reviewer": "Codex",
            "auto_generated": True,
            "continuation_parent": "PARENT-01",
            "continuation_gap_id": "gap-1",
        }
        plan_live = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent, superseded_child],
            {parent["id"]: parent, child_id: superseded_child},
        )
        self.assertIsNone(plan_live.candidate)
        self.assertEqual(plan_live.assessments[0].decision, "stop")
        self.assertIn(plan_live.assessments[0].reason, {"duplicate_gap_already_attempted", "gap_no_progress"})

        # Archived ID prevents re-creating same gap.
        plan_arch = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent],
            {parent["id"]: parent},
            archived_task_ids={child_id},
        )
        self.assertIsNone(plan_arch.candidate)
        self.assertEqual(plan_arch.assessments[0].decision, "stop")

        # Persisted history prevents re-creating same gap even with empty live/archive.
        plan_persisted = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent],
            {parent["id"]: parent},
            persisted_history={
                "PARENT-01": {
                    "created_task_ids": [child_id],
                    "gaps": {"gap-1": child_id},
                }
            },
        )
        self.assertIsNone(plan_persisted.candidate)
        self.assertEqual(plan_persisted.assessments[0].decision, "stop")
        self.assertIn(plan_persisted.assessments[0].reason, {"duplicate_gap_already_attempted", "gap_no_progress"})

    def test_enforces_consecutive_cap_across_restarts_and_archive(self) -> None:
        parent = _parent_task(
            continuation_gaps=[
                _gap("gap-1", status="done"),
                _gap("gap-2", status="done"),
                _gap("gap-3", status="open", requires_external=False),
            ]
        )
        child1_id = bounded_continuation.continuation_task_id("PARENT-01", "gap-1")
        child2_id = bounded_continuation.continuation_task_id("PARENT-01", "gap-2")
        child2 = {
            "id": child2_id,
            "status": "done",
            "owner": "Antigravity",
            "reviewer": "Codex",
            "auto_generated": True,
            "continuation_parent": "PARENT-01",
            "continuation_gap_id": "gap-2",
        }
        plan = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent, child2],
            {parent["id"]: parent, child2_id: child2},
            archived_task_ids={child1_id},
            persisted_history=None,
            max_consecutive_tasks=2,
        )
        self.assertIsNone(plan.candidate)
        self.assertEqual(plan.assessments[0].decision, "stop")
        self.assertEqual(plan.assessments[0].reason, "consecutive_limit_reached")
        self.assertEqual(plan.assessments[0].consecutive_count, 2)
        self.assertEqual(plan.assessments[0].max_consecutive_tasks, 2)

    def test_refuses_auto_generated_parent_recursion(self) -> None:
        for label, extra in (
            ("auto_generated", {"auto_generated": True}),
            ("continuation_parent", {"continuation_parent": "ROOT-01", "continuation_gap_id": "gap-0"}),
            ("helper_parent", {"helper_parent": "ROOT-01"}),
        ):
            with self.subTest(label=label):
                parent = _parent_task(continuation_gaps=[_gap("gap-1")], **extra)
                plan = bounded_continuation.plan_bounded_continuation(
                    _idle_summary(),
                    [parent],
                    {parent["id"]: parent},
                )
                self.assertIsNone(plan.candidate)
                self.assertEqual(plan.assessments[0].decision, "stop")
                self.assertEqual(plan.assessments[0].reason, "auto_generated_parent_disallowed")

    def test_continuation_task_id_deterministic_and_collision_free(self) -> None:
        id_a = bounded_continuation.continuation_task_id("PARENT-01", "gap-1")
        id_a_repeat = bounded_continuation.continuation_task_id("PARENT-01", "gap-1")
        id_b = bounded_continuation.continuation_task_id("PARENT-01", "gap_1")
        self.assertEqual(id_a, id_a_repeat)
        self.assertNotEqual(id_a, id_b)
        self.assertIsNone(re.search(r"-DEV(-\d+)?$", id_a))
        self.assertIsNone(re.search(r"-DEV(-\d+)?$", id_b))

    def test_stops_on_no_progress_when_prior_gap_removed_or_child_superseded_but_allows_explicit_done(self) -> None:
        child_a_id = bounded_continuation.continuation_task_id("PARENT-01", "gap-A")

        # Case 1: live done child A, parent removes gap-A and leaves gap-B open.
        parent_removed = _parent_task(continuation_gaps=[_gap("gap-B", status="open", requires_external=False)])
        child_a_done = {
            "id": child_a_id,
            "status": "done",
            "owner": "Antigravity",
            "reviewer": "Codex",
            "auto_generated": True,
            "continuation_parent": "PARENT-01",
            "continuation_gap_id": "gap-A",
        }
        plan_removed_live = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent_removed, child_a_done],
            {parent_removed["id"]: parent_removed, child_a_id: child_a_done},
        )
        self.assertIsNone(plan_removed_live.candidate)
        self.assertEqual(plan_removed_live.assessments[0].decision, "stop")
        self.assertEqual(plan_removed_live.assessments[0].reason, "gap_no_progress")
        self.assertEqual(plan_removed_live.assessments[0].gap_id, "gap-A")
        self.assertEqual(plan_removed_live.assessments[0].task_id, child_a_id)

        # Case 2: archived child_a_id, empty persisted_history=None, parent removes gap-A and leaves gap-B open.
        plan_removed_archived = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent_removed],
            {parent_removed["id"]: parent_removed},
            archived_task_ids={child_a_id},
            persisted_history=None,
        )
        self.assertIsNone(plan_removed_archived.candidate)
        self.assertEqual(plan_removed_archived.assessments[0].decision, "stop")
        self.assertEqual(plan_removed_archived.assessments[0].reason, "gap_no_progress")
        self.assertEqual(plan_removed_archived.assessments[0].task_id, child_a_id)

        # Case 3: live superseded child A while gap-A remains open and gap-B open.
        parent_open_both = _parent_task(
            continuation_gaps=[
                _gap("gap-A", status="open", requires_external=False),
                _gap("gap-B", status="open", requires_external=False),
            ]
        )
        child_a_superseded = {
            "id": child_a_id,
            "status": "superseded",
            "owner": "Antigravity",
            "reviewer": "Codex",
            "auto_generated": True,
            "continuation_parent": "PARENT-01",
            "continuation_gap_id": "gap-A",
        }
        plan_superseded = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent_open_both, child_a_superseded],
            {parent_open_both["id"]: parent_open_both, child_a_id: child_a_superseded},
        )
        self.assertIsNone(plan_superseded.candidate)
        self.assertEqual(plan_superseded.assessments[0].decision, "stop")
        self.assertEqual(plan_superseded.assessments[0].reason, "gap_no_progress")
        self.assertEqual(plan_superseded.assessments[0].gap_id, "gap-A")
        self.assertEqual(plan_superseded.assessments[0].task_id, child_a_id)

        # Case 4 (positive): explicit done for gap-A allows advancing to gap-B for both live done and archived child.
        parent_explicit_done = _parent_task(
            continuation_gaps=[
                _gap("gap-A", status="done", requires_external=False),
                _gap("gap-B", status="open", requires_external=False),
            ]
        )
        plan_pos_live = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent_explicit_done, child_a_done],
            {parent_explicit_done["id"]: parent_explicit_done, child_a_id: child_a_done},
        )
        self.assertIsNotNone(plan_pos_live.candidate)
        self.assertEqual(plan_pos_live.candidate.gap.id, "gap-B")

        plan_pos_archived = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent_explicit_done],
            {parent_explicit_done["id"]: parent_explicit_done},
            archived_task_ids={child_a_id},
            persisted_history=None,
        )
        self.assertIsNotNone(plan_pos_archived.candidate)
        self.assertEqual(plan_pos_archived.candidate.gap.id, "gap-B")

    def test_rejects_ambiguous_duplicate_gap_ids_in_both_orders_and_allows_single_valid_gap(self) -> None:
        for order in ((False, True), (True, False)):
            with self.subTest(order=order):
                parent = _parent_task(
                    continuation_gaps=[
                        {"id": "A", "title": "A", "status": "open", "requires_external": v}
                        for v in order
                    ]
                )
                self.assertEqual(bounded_continuation.parse_structured_gaps(parent), ((), True))
                plan = bounded_continuation.plan_bounded_continuation(
                    _idle_summary(),
                    [parent],
                    {parent["id"]: parent},
                )
                self.assertIsNone(plan.candidate)
                self.assertEqual(plan.assessments[0].decision, "stop")
                self.assertEqual(plan.assessments[0].reason, "no_structured_gaps")

        malformed_sibling_cases = [
            (
                "duplicate_with_invalid_requires_external",
                [
                    {"id": "A", "title": "A", "status": "open", "requires_external": False},
                    {"id": "A", "title": "A", "status": "open", "requires_external": "true"},
                ],
            ),
            (
                "valid_with_invalid_sibling",
                [
                    {"id": "A", "title": "A", "status": "open", "requires_external": False},
                    {"id": "B", "title": "B", "status": "invalid", "requires_external": False},
                ],
            ),
        ]
        for label, gaps in malformed_sibling_cases:
            with self.subTest(label=label):
                parent = _parent_task(continuation_gaps=gaps)
                self.assertEqual(bounded_continuation.parse_structured_gaps(parent), ((), True))
                plan = bounded_continuation.plan_bounded_continuation(
                    _idle_summary(),
                    [parent],
                    {parent["id"]: parent},
                )
                self.assertIsNone(plan.candidate)
                self.assertEqual(plan.assessments[0].decision, "stop")
                self.assertEqual(plan.assessments[0].reason, "no_structured_gaps")

        parent_ok = _parent_task(
            continuation_gaps=[{"id": "A", "title": "A", "status": "open", "requires_external": False}]
        )
        parsed_gaps, had_invalid = bounded_continuation.parse_structured_gaps(parent_ok)
        self.assertFalse(had_invalid)
        self.assertEqual(len(parsed_gaps), 1)
        plan_ok = bounded_continuation.plan_bounded_continuation(
            _idle_summary(),
            [parent_ok],
            {parent_ok["id"]: parent_ok},
        )
        self.assertIsNotNone(plan_ok.candidate)
        self.assertEqual(plan_ok.candidate.gap.id, "A")
        self.assertEqual(
            plan_ok.candidate.task_id,
            bounded_continuation.continuation_task_id("PARENT-01", "A"),
        )
        self.assertEqual(plan_ok.assessments[0].decision, "continue")
        self.assertEqual(plan_ok.assessments[0].reason, "eligible_gap")


if __name__ == "__main__":
    unittest.main()
