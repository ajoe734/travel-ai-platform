"""Real candidate ranges exercised through the board writer and dispatch gate."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_ai_status import ai_status
from control_plane.infra import review_source


class ReviewSourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q")
        self.commit("base")
        self.git("update-ref", "refs/remotes/origin/dev", "HEAD")
        self.commit("change\n\nLLM-Agent: Claude\nTask-ID: T")
        self.commit("follow-up\n\nLLM-Agent: Codex")
        self.task = dict(id="T", owner="Codex", reviewer="Claude2", status="review",
                         eligible_agents=dict(owner=["Codex"], reviewer=["Claude2"]),
                         previous_owners=["Codex2", "Claude"], candidate_branch="feature",
                         candidate_sha=self.git("rev-parse", "HEAD"), candidate_generation="v1")
        self.task["candidate_review_handoff"] = {
            k: self.task[k] for k in ("owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation")
        }
        self.cfg = dict(agents={n.lower(): dict(display_name=n) for n in ("Claude", "Claude2", "Codex", "Codex2")})
        for ctx in (patch.object(ai_status, "ROOT", self.root),
                    patch.object(review_source, "load_config", return_value=self.cfg),
                    patch.object(ai_status, "append_log"), patch.dict(os.environ, AI_NAME="Supervisor")):
            ctx.start()
            self.addCleanup(ctx.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=self.root, text=True).strip()

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def test_independent_historical_owner_can_review_outside_list(self):
        state = dict(tasks=[self.task], blockers=[], handoffs=[], agents=[])
        self.assertTrue(ai_status.reviewer_eligible(self.task, "Codex2"))
        ai_status.command_reassign(state, ["T", "Codex", "Codex2", "Review current submission"])
        self.assertEqual(self.task["reviewer"], "Codex2")
        self.assertTrue(ai_status.candidate_review_handoff_is_current(self.task))
        self.assertTrue(review_source.task_is_dispatch_eligible_for_agent(self.task, "Codex2", root=self.root))

    def test_author_anywhere_in_range_and_same_account_are_excluded(self):
        self.task["eligible_agents"]["reviewer"].extend(["Claude", "Codex", "Codex2"])
        self.task["previous_owners"] = []
        self.assertFalse(ai_status.reviewer_eligible(self.task, "Claude"))
        self.assertFalse(ai_status.reviewer_eligible(self.task, "Codex"))
        self.cfg["agents"]["codex2"]["provider"] = "claude"
        self.assertFalse(ai_status.reviewer_eligible(self.task, "Codex2"))

    def test_no_expansion_on_hold_stale_invalid_or_acceptance(self):
        for changes in (dict(human_hold=True), dict(candidate_generation="v2"), dict(status="acceptance"),
                        dict(eligible_agents=dict(owner=["Codex"], reviewer=[])),
                        dict(eligible_agents={"reviewer": 1}), dict(candidate_sha="bad")):
            self.assertFalse(ai_status.reviewer_eligible(dict(self.task, **changes), "Codex2"), changes)
        self.assertFalse(review_source.task_is_dispatch_eligible_for_agent(self.task, "Codex2", "owner"))

    def test_unattributed_commit_cannot_expand_review(self):
        self.commit("unknown")
        self.task["candidate_sha"] = self.task["candidate_review_handoff"]["candidate_sha"] = self.git("rev-parse", "HEAD")
        self.assertFalse(ai_status.reviewer_eligible(self.task, "Codex2"))
        self.task["eligible_agents"]["reviewer"].append("Claude")
        self.task["previous_owners"] = []
        self.assertFalse(ai_status.reviewer_eligible(self.task, "Claude"))

    def test_clean_sync_merge_keeps_both_branches_attributed(self):
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-qb", "topic", "HEAD~1")
        self.commit("other branch\n\nLLM-Agent: Claude")
        self.git("merge", "-q", "--no-ff", head, "-m", "Sync")
        self.task["candidate_sha"] = self.task["candidate_review_handoff"]["candidate_sha"] = self.git("rev-parse", "HEAD")
        self.assertTrue(ai_status.reviewer_eligible(self.task, "Codex2"))
        self.assertFalse(ai_status.reviewer_eligible(self.task, "Claude"))

    def test_stale_proof_does_not_exempt_former_owner_even_if_listed(self):
        self.task["eligible_agents"]["reviewer"].append("Codex2")
        self.assertTrue(ai_status.reviewer_eligible(self.task, "Codex2"))
        self.task["candidate_generation"] = "stale"
        self.assertFalse(ai_status.reviewer_eligible(self.task, "Codex2"))

    def test_review_preferences_allow_new_registered_lanes_only(self):
        from control_plane.runtime import supervisor_runtime as runtime
        settings = {"reviewer_fallbacks": {"Claude": ["Codex2", "Gone", "Codex2"]}}
        names = runtime.reviewer_candidates_for(self.cfg, settings, "Claude")
        self.assertEqual(names, ["Codex2", "Claude2", "Codex"])
