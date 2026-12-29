#!/usr/bin/env python3
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import watch_events


class WatcherBookkeepingTests(unittest.TestCase):
    def test_run_scan_updates_snapshot_without_queueing_when_runtime_enqueue_disabled(self) -> None:
        config = {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "status_field": "status",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
                "handoffs_path": "handoffs",
            },
            "events": {
                "enqueue_runtime_events": False,
                "review_statuses": ["review"],
                "pending_handoff_statuses": ["pending"],
            },
            "watcher": {"max_seen_events": 2000},
        }
        state = {
            "initialized_at": "2026-04-06T09:00:00Z",
            "last_scan_at": "2026-04-06T09:00:00Z",
            "tasks": {
                "P3-001": {
                    "id": "P3-001",
                    "status": "in_progress",
                    "owner": "Claude",
                    "reviewer": "Codex",
                }
            },
            "pending_handoff_keys": [],
            "seen_event_keys": {},
        }
        status = {
            "tasks": [
                {
                    "id": "P3-001",
                    "status": "review",
                    "owner": "Claude",
                    "reviewer": "Codex",
                }
            ],
            "handoffs": [],
        }

        with (
            mock.patch.object(watch_events, "load_status", return_value=status),
            mock.patch.object(watch_events, "queue_delivery_event", side_effect=AssertionError("watcher should not queue runtime events")),
            mock.patch.object(watch_events, "save_runtime_state"),
        ):
            changed = watch_events.run_scan(config, state, replay=False)

        self.assertTrue(changed)
        self.assertNotIn("tasks", state)
        self.assertEqual(
            state["watcher"]["task_snapshots"]["P3-001"]["status"],
            "review",
        )
        self.assertEqual(state["pending_handoff_keys"], [])
        self.assertIsNotNone(state["last_scan_at"])

    def test_queue_delivery_event_uses_task_brief_context_for_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            status_path = tmp / "ai-status.json"
            event_queue_path = tmp / "event-queue.jsonl"
            status_path.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "P3-002",
                                "title": "Execution slice",
                                "status": "review",
                                "owner": "Claude",
                                "reviewer": "Codex",
                                "artifacts": ["docs/example.md"],
                                "next": "Short reviewer handoff.",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            config = {
                "schema": {
                    "tasks_path": "tasks",
                    "task_id_field": "id",
                    "status_field": "status",
                    "assignee_field": "owner",
                    "reviewer_field": "reviewer",
                    "handoffs_path": "handoffs",
                },
                "paths": {
                    "status_file": str(status_path),
                    "event_queue": str(event_queue_path),
                    "activity_log": str(tmp / "activity.jsonl"),
                    "task_briefs_dir": str(tmp / "task-briefs"),
                },
                "agents": {
                    "codex": {
                        "id": "codex",
                        "display_name": "Codex",
                        "provider": "codex2",
                        "adapter": "codex",
                    }
                },
                "providers": {"codex2": {"delivery_mode": "codex"}},
            }
            event = {
                "key": "P3-002:status:review:Codex",
                "task_id": "P3-002",
                "target_agent": "Codex",
                "reason": "review_ready_dispatch",
                "task": {
                    "id": "P3-002",
                    "status": "review",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "artifacts": ["docs/example.md"],
                },
            }

            queued = watch_events.queue_delivery_event(config, event)

            self.assertTrue(queued)
            payload = json.loads(event_queue_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertNotIn(".orchestrator/generated/task-briefs/P3-002.md", payload["context_files"])
            self.assertIn("# Task Brief: P3-002", payload["message"])
            self.assertNotIn("current-work.md", payload["context_files"])
            self.assertNotIn("ai-activity-log.jsonl", payload["context_files"])
            self.assertNotIn("tools/development-orchestrator/dashboard/index.html", payload["context_files"])

    def test_queue_delivery_event_omits_repo_external_artifact_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            status_path = tmp / "ai-status.json"
            event_queue_path = tmp / "event-queue.jsonl"
            status_path.write_text('{"tasks": []}', encoding="utf-8")
            config = {
                "paths": {
                    "status_file": str(status_path),
                    "event_queue": str(event_queue_path),
                    "activity_log": str(tmp / "activity.jsonl"),
                    "task_briefs_dir": str(tmp / "task-briefs"),
                },
                "agents": {
                    "codex": {
                        "id": "codex",
                        "display_name": "Codex",
                        "provider": "codex",
                        "adapter": "codex",
                    }
                },
            }
            event = {
                "key": "P3-003:status:review:Codex",
                "task_id": "P3-003",
                "target_agent": "Codex",
                "reason": "review_ready_dispatch",
                "task": {
                    "id": "P3-003",
                    "artifacts": [
                        "docs/example.md",
                        "/home/edna/workspace/tenant-commute-hub/src",
                    ],
                },
            }

            queued = watch_events.queue_delivery_event(config, event)

            self.assertTrue(queued)
            payload = json.loads(event_queue_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(payload["target_files"], ["docs/example.md"])
            self.assertIn("## Repo-External Artifacts", payload["message"])
            self.assertIn("/home/edna/workspace/tenant-commute-hub/src", payload["message"])
            self.assertIn("do not stage repo-external paths from this repository", payload["message"])


class RenderWakeupMessageTests(unittest.TestCase):
    """Coverage for the branch-protocol block injected by OPS-GIT-WORKFLOW-005.

    The block must appear with concrete lane/task_id_kebab/base_branch values
    when all three facts are available, and degrade to a blank string when any
    are missing (e.g. planning baton dispatch with no task_id).
    """

    def _config(self, agent_id: str = "claude") -> dict:
        return {
            "agents": {
                agent_id: {
                    "id": agent_id,
                    "display_name": agent_id.capitalize(),
                    "provider": agent_id,
                    "adapter": "claude_cli",
                    "wake_template": "tools/development-orchestrator/templates/wakeup.txt",
                }
            },
            "providers": {agent_id: {"delivery_mode": "claude_cli"}},
        }

    def test_report_only_dispatch_has_no_source_commit_workflow(self) -> None:
        config = self._config(agent_id="gemini")
        event = {"task_id": "REPORT-001", "reason": "owned_in_progress_dispatch",
                 "task": {"id": "REPORT-001", "mutates_canonical": False}}
        with mock.patch.object(watch_events, "selected_shared_files", return_value=[]):
            rendered = watch_events.render_wakeup_message(config, event, "gemini")
        self.assertNotIn("git worktree list", rendered)
        self.assertNotIn("先 commit", rendered)
        self.assertIn("不建立 commit、branch 或 PR", rendered)
        event["reason"] = "review_ready_dispatch"
        event["task"]["candidate_sha"] = "not_applicable"
        with mock.patch.object(watch_events, "selected_shared_files", return_value=[]):
            rendered = watch_events.render_wakeup_message(config, event, "gemini")
        self.assertNotIn("git rev-parse HEAD", rendered)
        self.assertIn("REVIEWED_SHA=not_applicable", rendered)

    def test_backend_task_emits_concrete_branch_block(self) -> None:
        config = self._config(agent_id="claude")
        event = {
            "task_id": "BE-APR-NOTIFY-001",
            "target_agent": "claude",
            "reason": "owned_in_progress_dispatch",
            "task": {"id": "BE-APR-NOTIFY-001"},
            "target_files": [],
        }
        with mock.patch.object(watch_events, "selected_shared_files", return_value=[]):
            rendered = watch_events.render_wakeup_message(config, event, "claude")

        self.assertIn("`claude/be-apr-notify-001`", rendered)
        # v4: backend track now routes to the single `dev` trunk.
        self.assertIn("origin/dev", rendered)
        self.assertIn("git worktree list --porcelain", rendered)
        self.assertIn("git show-ref --verify --quiet refs/heads/claude/be-apr-notify-001", rendered)
        self.assertIn('LLM-Agent: claude', rendered)
        self.assertIn("Task-ID: BE-APR-NOTIFY-001", rendered)
        self.assertIn(str(watch_events.task_board_cli_path()), rendered)
        self.assertIn("tools/development-orchestrator/skills/worker-anchor-commit.md", rendered)
        self.assertNotIn("{{branch_protocol}}", rendered)

    def test_owner_protocol_preserves_published_branch_and_pending_candidate(self) -> None:
        config = self._config(agent_id="codex2")
        event = {
            "task_id": "UV-EXEC-015",
            "target_agent": "codex2",
            "reason": "owned_in_progress_dispatch",
            "task": {"id": "UV-EXEC-015", "execution_branch": "codex2/uv-exec-015"},
        }
        with mock.patch.object(watch_events, "selected_shared_files", return_value=[]):
            rendered = watch_events.render_wakeup_message(config, event, "codex2")

        self.assertIn("refs/remotes/origin/codex2/uv-exec-015", rendered)
        self.assertIn("--track origin/codex2/uv-exec-015", rendered)
        self.assertIn("正在 review 或 CI 的候選保留原 SHA 等待結果", rendered)
        self.assertIn("包括 anchor commit）不得 rebase/amend 或 force push", rendered)
        self.assertIn("git merge origin/dev", rendered)
        self.assertIn("只有確認從未發布、沒有 PR/candidate", rendered)
        self.assertNotIn("git fetch origin && git rebase", rendered)

    def test_branch_setup_recovers_remote_anchor_when_local_branch_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            remote, checkout = root / "remote.git", root / "checkout"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "dev", str(checkout)], check=True, capture_output=True)

            def git(*args: str) -> str:
                return subprocess.check_output(["git", "-C", str(checkout), *args], stderr=subprocess.PIPE, text=True).strip()

            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Test")
            git("commit", "--allow-empty", "-m", "base")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "dev")
            git("switch", "-c", "codex2/uv-exec-015")
            git("commit", "--allow-empty", "-m", "published anchor")
            anchor = git("rev-parse", "HEAD")
            git("push", "origin", "codex2/uv-exec-015")
            git("switch", "dev")
            git("branch", "-D", "codex2/uv-exec-015")
            block = watch_events.build_branch_protocol_block(
                task_id="UV-EXEC-015", lane="codex2", branch="codex2/uv-exec-015", base_branch="dev"
            )
            script = block.split("```bash\n", 1)[1].split("```", 1)[0]
            subprocess.run(["bash", "-e", "-c", script], cwd=checkout, check=True, capture_output=True)
            self.assertEqual(git("rev-parse", "HEAD"), anchor)
            self.assertEqual(git("branch", "--show-current"), "codex2/uv-exec-015")
            self.assertEqual(git("rev-parse", "@{upstream}"), anchor)
            git("switch", "dev")
            task_worktree = root / "task worktree"
            git("worktree", "add", str(task_worktree), "codex2/uv-exec-015")
            recovered = subprocess.run(
                ["bash", "-e", "-c", script + "\ngit rev-parse --show-toplevel\ngit rev-parse HEAD\n"],
                cwd=checkout, check=True, capture_output=True, text=True,
            )
            self.assertEqual(recovered.stdout.strip().splitlines()[-2:], [str(task_worktree), anchor])
            self.assertEqual(git("branch", "--show-current"), "dev")

    def test_frontend_task_routes_to_frontend_trunk(self) -> None:
        config = self._config(agent_id="gemini2")
        event = {
            "task_id": "UI-CANVAS-OC-PAGE-INCIDENTS-001",
            "target_agent": "gemini2",
            "reason": "owned_in_progress_dispatch",
            "task": {"id": "UI-CANVAS-OC-PAGE-INCIDENTS-001"},
            "target_files": [],
        }
        with mock.patch.object(watch_events, "selected_shared_files", return_value=[]):
            rendered = watch_events.render_wakeup_message(config, event, "gemini2")

        self.assertIn("`gemini2/ui-canvas-oc-page-incidents-001`", rendered)
        # v4: frontend track also routes to the single `dev` trunk.
        self.assertIn("origin/dev", rendered)
        # Lane substitution uses the agent id, not the display name.
        self.assertIn("LLM-Agent: gemini2", rendered)

    def test_execution_branch_override_is_rendered_for_gemini(self) -> None:
        config = self._config(agent_id="gemini")
        event = {
            "task_id": "IAM-SES-002",
            "target_agent": "gemini",
            "reason": "owned_in_progress_dispatch",
            "task": {
                "id": "IAM-SES-002",
                "execution_branch": "codex/iam-ses-002-post-p0",
            },
            "target_files": [],
        }
        with mock.patch.object(watch_events, "selected_shared_files", return_value=[]):
            rendered = watch_events.render_wakeup_message(config, event, "gemini")

        self.assertIn("`codex/iam-ses-002-post-p0`", rendered)
        self.assertIn("refs/heads/codex/iam-ses-002-post-p0", rendered)
        self.assertNotIn("gemini/iam-ses-002", rendered)

    def test_invalid_execution_branch_falls_back_to_lane_task_branch(self) -> None:
        config = self._config(agent_id="gemini")
        event = {
            "task_id": "IAM-SES-002",
            "target_agent": "gemini",
            "reason": "owned_in_progress_dispatch",
            "task": {"id": "IAM-SES-002", "execution_branch": "bad; branch"},
            "target_files": [],
        }
        with mock.patch.object(watch_events, "selected_shared_files", return_value=[]):
            rendered = watch_events.render_wakeup_message(config, event, "gemini")

        self.assertIn("`gemini/iam-ses-002`", rendered)
        self.assertNotIn("bad; branch", rendered)

    def test_missing_task_id_degrades_to_blank_block(self) -> None:
        """Planning-baton or other task-less dispatches must NOT print a
        garbage `git switch -c lane/` line. The block should collapse."""
        config = self._config(agent_id="claude")
        event = {
            "task_id": "",
            "target_agent": "claude",
            "reason": "planning",
            "task": {},
            "target_files": [],
        }
        with mock.patch.object(watch_events, "selected_shared_files", return_value=[]):
            rendered = watch_events.render_wakeup_message(config, event, "claude")

        self.assertNotIn("git switch -c claude/", rendered)
        self.assertNotIn("anchor commit", rendered)
        self.assertNotIn("{{branch_protocol}}", rendered)

    def test_build_branch_protocol_block_requires_all_facts(self) -> None:
        block = watch_events.build_branch_protocol_block(
            task_id="OPS-GIT-WORKFLOW-005",
            lane="claude",
            branch="claude/ops-git-workflow-005",
            base_branch="dev",
        )
        self.assertIn("claude/ops-git-workflow-005", block)
        self.assertIn("origin/dev", block)
        self.assertIn("worker-anchor-commit.md", block)

        # Missing any one fact → empty.
        for missing in [
            {"task_id": ""},
            {"lane": ""},
            {"branch": ""},
            {"base_branch": ""},
        ]:
            kwargs = {
                "task_id": "OPS-GIT-WORKFLOW-005",
                "lane": "claude",
                "branch": "claude/ops-git-workflow-005",
                "base_branch": "backend-dev",
            }
            kwargs.update(missing)
            self.assertEqual(watch_events.build_branch_protocol_block(**kwargs), "")


class WatcherPersistenceTests(unittest.TestCase):
    def _config(self, root: Path) -> dict:
        status_path = root / "ai-status.json"
        status_path.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "T-1", "status": "in_progress", "owner": "Claude", "reviewer": "Codex"}
                    ],
                    "handoffs": [],
                }
            ),
            encoding="utf-8",
        )
        return {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "status_field": "status",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
                "handoffs_path": "handoffs",
            },
            "paths": {
                "status_file": str(status_path),
                "state_file": str(root / "state.json"),
                "event_queue": str(root / "queue.jsonl"),
                "activity_log": str(root / "activity.jsonl"),
            },
            "events": {"enqueue_runtime_events": False},
            "watcher": {"max_seen_events": 2000},
        }

    def test_run_scan_with_persist_false_does_not_write_state_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._config(root)
            state_path = Path(config["paths"]["state_file"])
            state = {"initialized_at": "2027-01-01T00:00:00Z", "watcher": {"task_snapshots": {}}, "seen_event_keys": {}}

            watch_events.run_scan(config, state, replay=False, persist=False)

            self.assertFalse(state_path.exists())
            self.assertIn("T-1", state["watcher"]["task_snapshots"])

    def test_run_scan_persist_true_merges_without_overwriting_other_writers(self) -> None:
        from control_plane.infra.runtime_repo import load_runtime_state, save_runtime_state

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._config(root)
            stale = load_runtime_state(config)
            stale["initialized_at"] = "2027-01-01T00:00:00Z"
            stale["provider_pauses"] = {"old": {"kind": "auth", "scope": "lane", "lane_id": "old"}}
            save_runtime_state(config, stale)

            # Simulate another writer updating pauses and adding a worker while scan runs.
            external = load_runtime_state(config)
            external["provider_pauses"] = {"codex": {"kind": "auth", "scope": "lane", "lane_id": "codex"}}
            external["dispatch_pauses"] = [{"task_id": "T-1", "provider": "codex"}]
            external["workers"] = {"run-live": {"run_id": "run-live", "status": "running", "pid": 12345}}
            save_runtime_state(config, external)

            watch_events.run_scan(config, stale, replay=False, persist=True)

            saved = json.loads(Path(config["paths"]["state_file"]).read_text(encoding="utf-8"))
            self.assertEqual(set(saved["provider_pauses"]), {"codex"})
            self.assertEqual(saved["dispatch_pauses"], [{"task_id": "T-1", "provider": "codex"}])
            self.assertIn("run-live", saved["workers"])
            self.assertIn("T-1", saved["watcher"]["task_snapshots"])


if __name__ == "__main__":
    unittest.main()
