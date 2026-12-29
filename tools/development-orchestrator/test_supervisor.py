#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import copy
import json
import shutil
import signal
import subprocess
import tempfile
import types
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
import unittest
import os
from pathlib import Path
from unittest import mock

from adapters.base import DeliveryResult
from control_plane.runtime import supervisor_runtime as supervisor
from orchestrator_test_support import DispatchEnvironmentIsolation, EvidenceOutputIsolation
from common import load_rotation_cooldowns
from worker_tree_guard import _worker_tree_guard_matches, worker_tree_guard_settings


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=True,
    )


@contextlib.contextmanager
def _isolated_proc_dir(
    base: Path,
    *,
    name: str = "iso-proc",
    include_self: bool = True,
    live_pids: Iterable[int] = (),
    unreadable_pids: Iterable[int] = (),
):
    """Build a synthetic /proc tree so tests never depend on unrelated host PIDs."""
    proc_dir = base / name
    net_dir = proc_dir / "net"
    net_dir.mkdir(parents=True, exist_ok=True)
    (net_dir / "unix").write_text(
        "Num RefCount Protocol Flags Type St Inode Path\n",
        encoding="utf-8",
    )
    unreadable_set = {int(pid) for pid in unreadable_pids}
    locked_dirs: list[Path] = []
    try:
        own_pid = os.getpid()
        if include_self and own_pid not in unreadable_set:
            self_link = proc_dir / str(own_pid)
            if not os.path.lexists(self_link):
                self_link.symlink_to("/proc/self")
        for raw_pid in live_pids:
            pid = int(raw_pid)
            if pid in unreadable_set:
                continue
            pid_link = proc_dir / str(pid)
            if not os.path.lexists(pid_link):
                pid_link.symlink_to(f"/proc/{pid}")
        for pid in sorted(unreadable_set):
            pid_dir = proc_dir / str(pid)
            (pid_dir / "fd").mkdir(parents=True, exist_ok=True)
            pid_dir.chmod(0o000)
            locked_dirs.append(pid_dir)
        yield proc_dir
    finally:
        for pid_dir in locked_dirs:
            if pid_dir.exists():
                pid_dir.chmod(0o700)


@contextlib.contextmanager
def _patch_worktree_proc(proc_dir: Path):
    """Default worktree maintenance entry points to a synthetic proc tree."""
    from control_plane.infra import worktree_maintenance

    orig_sup_prune = supervisor.prune_stale_worker_worktrees
    orig_sup_cleanup = supervisor.cleanup_inactive_worker_worktrees
    orig_sup_archive = supervisor._prune_worktree_archive
    orig_wm_prune = worktree_maintenance.prune_stale_worker_worktrees
    orig_wm_release = worktree_maintenance.release_inactive_worker_worktrees
    orig_wm_cleanup = worktree_maintenance.cleanup_inactive_worker_worktrees
    orig_wm_archive = worktree_maintenance._prune_worktree_archive

    def _sup_prune(config, state, settings=None, *, proc: Path = proc_dir):
        return orig_sup_prune(config, state, settings, proc=proc)

    def _sup_cleanup(config, state, *, proc: Path = proc_dir):
        return orig_sup_cleanup(config, state, proc=proc)

    def _sup_archive(settings, *, config=None, state=None, proc: Path = proc_dir):
        return orig_sup_archive(settings, config=config, state=state, proc=proc)

    def _wm_prune(config, state, settings=None, *, proc: Path = proc_dir):
        return orig_wm_prune(config, state, settings, proc=proc)

    def _wm_release(config, state, settings=None, *, proc: Path = proc_dir):
        return orig_wm_release(config, state, settings, proc=proc)

    def _wm_cleanup(config, state, *, proc: Path = proc_dir):
        return orig_wm_cleanup(config, state, proc=proc)

    def _wm_archive(settings, *, config=None, state=None, proc: Path = proc_dir):
        return orig_wm_archive(settings, config=config, state=state, proc=proc)

    with (
        mock.patch.object(supervisor, "prune_stale_worker_worktrees", side_effect=_sup_prune),
        mock.patch.object(supervisor, "cleanup_inactive_worker_worktrees", side_effect=_sup_cleanup),
        mock.patch.object(supervisor, "_prune_worktree_archive", side_effect=_sup_archive),
        mock.patch.object(worktree_maintenance, "prune_stale_worker_worktrees", side_effect=_wm_prune),
        mock.patch.object(worktree_maintenance, "release_inactive_worker_worktrees", side_effect=_wm_release),
        mock.patch.object(worktree_maintenance, "cleanup_inactive_worker_worktrees", side_effect=_wm_cleanup),
        mock.patch.object(worktree_maintenance, "_prune_worktree_archive", side_effect=_wm_archive),
    ):
        yield


@contextlib.contextmanager
def _patch_artifact_proc(proc_dir: Path):
    """Default artifact and release retention entry points to a synthetic proc tree."""
    from control_plane.infra import artifact_retention

    orig_sup_artifacts = supervisor.prune_runtime_artifacts
    orig_sup_releases = supervisor.prune_stale_releases
    orig_ar_artifacts = artifact_retention.prune_runtime_artifacts
    orig_ar_releases = artifact_retention.prune_stale_releases

    def _sup_artifacts(config, state, settings=None, *, proc: Path = proc_dir):
        return orig_sup_artifacts(config, state, settings, proc=proc)

    def _sup_releases(config, settings=None, *, state=None, proc: Path = proc_dir):
        return orig_sup_releases(config, settings, state=state, proc=proc)

    def _ar_artifacts(config, state, settings=None, *, proc: Path = proc_dir):
        return orig_ar_artifacts(config, state, settings, proc=proc)

    def _ar_releases(config, settings=None, *, state=None, proc: Path = proc_dir):
        return orig_ar_releases(config, settings, state=state, proc=proc)

    with (
        mock.patch.object(supervisor, "prune_runtime_artifacts", side_effect=_sup_artifacts),
        mock.patch.object(supervisor, "prune_stale_releases", side_effect=_sup_releases),
        mock.patch.object(artifact_retention, "prune_runtime_artifacts", side_effect=_ar_artifacts),
        mock.patch.object(artifact_retention, "prune_stale_releases", side_effect=_ar_releases),
    ):
        yield


class CommandActivityLogSummaryTests(unittest.TestCase):
    def test_summarizes_codex_exec_prompt_without_logging_full_prompt(self) -> None:
        prompt = "read a very large task packet\n" + ("x" * 1000)
        summary = supervisor.summarize_command_for_activity_log(
            ["codex", "exec", "--model", "gpt-5.2", prompt]
        )

        self.assertEqual(summary["argv0"], "codex")
        self.assertEqual(summary["prompt_chars"], len(prompt))
        self.assertIn("prompt_sha256", summary)
        self.assertNotIn(prompt, summary["args_preview"])
        self.assertLessEqual(len(summary["prompt_preview"]), 243)

    def test_summarizes_flag_prompt_without_logging_argument_value(self) -> None:
        prompt = "dispatch worker context"
        summary = supervisor.summarize_command_for_activity_log(
            ["agent", "run", "--prompt", prompt, "--other", "value"]
        )

        self.assertEqual(summary["args_preview"], ["agent", "run", "--other", "value"])
        self.assertEqual(summary["prompt_chars"], len(prompt))


class ProviderPauseRetirementTests(unittest.TestCase):
    CONFIG = {
        "agents": {
            "claude": {"display_name": "Claude", "provider": "claude"},
            "codex2": {"display_name": "Codex2", "provider": "codex2"},
        }
    }

    def _report(self, **fingerprints: str) -> dict:
        return {
            "providers": {
                lane: {"auth_ready": True, "identity": {"fingerprint": fp}}
                for lane, fp in fingerprints.items()
            }
        }

    def _state(self, pause: dict) -> dict:
        return {"provider_pauses": {"identity:codex2:old-account": pause}}

    def test_a_pause_whose_account_no_longer_backs_any_lane_is_retired(self) -> None:
        """codex2 was repointed to a different account and the 401 recorded
        against the old one survived. It could no longer block dispatch, but it
        kept the probe warning about a fault that no longer existed and pinned
        the chair to provider_health_triage instead of ordinary review."""
        state = self._state({"kind": "auth", "scope": "identity", "lane_id": "codex2",
                             "identity_fingerprint": "old-account", "paused_at": "2026-08-15T04:51:02Z"})
        report = self._report(claude="claude-account", codex2="new-account")

        with mock.patch.object(supervisor, "write_activity_log") as log:
            changed = supervisor.prune_unmatched_provider_pauses({}, self.CONFIG, state, report)

        self.assertTrue(changed)
        self.assertEqual(state["provider_pauses"], {})
        self.assertEqual(log.call_args.args[1]["type"], "provider_pause_retired")

    def test_a_pause_still_covering_a_lane_is_kept(self) -> None:
        state = self._state({"kind": "auth", "scope": "identity", "lane_id": "codex2",
                             "identity_fingerprint": "shared-account", "paused_at": "2026-08-15T04:51:02Z"})
        report = self._report(claude="claude-account", codex2="shared-account")

        changed = supervisor.prune_unmatched_provider_pauses({}, self.CONFIG, state, report)

        self.assertFalse(changed)
        self.assertIn("identity:codex2:old-account", state["provider_pauses"])

    def test_an_unreadable_probe_never_retires_an_identity_pause(self) -> None:
        """The safeguard. A transient probe failure makes every identity look
        unresolvable, so every identity-scoped pause would look dead at once.
        Dropping a real pause because the account was momentarily invisible is
        far worse than carrying a stale one."""
        state = self._state({"kind": "auth", "scope": "identity", "lane_id": "codex2",
                             "identity_fingerprint": "old-account", "paused_at": "2026-08-15T04:51:02Z"})

        changed = supervisor.prune_unmatched_provider_pauses({}, self.CONFIG, state, {"providers": {}})

        self.assertFalse(changed)
        self.assertIn("identity:codex2:old-account", state["provider_pauses"])

    def test_a_lane_scoped_pause_for_a_configured_lane_is_kept(self) -> None:
        """Lane-scoped records need no identity, so they are judged on the lane
        alone and must survive a probe that cannot see accounts."""
        state = {"provider_pauses": {"claude": {"kind": "auth", "scope": "lane", "lane_id": "claude"}}}

        changed = supervisor.prune_unmatched_provider_pauses({}, self.CONFIG, state, {"providers": {}})

        self.assertFalse(changed)
        self.assertIn("claude", state["provider_pauses"])


class DetectWorkerFailureTests(unittest.TestCase):
    def _worker_for_log(self, content: str) -> dict[str, str]:
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False)
        handle.write(content)
        handle.flush()
        handle.close()
        self.addCleanup(Path(handle.name).unlink, missing_ok=True)
        return {"log_path": handle.name}

    def test_ignores_error_markers_inside_captured_log_output(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "codex",
                    "I am reading ai-activity-log.jsonl for context.",
                    '262-{"ts": "2026-04-05T13:36:01Z", "message": "Error: Model \\"grok-code-fast-1\\" from --model flag is not available."}',
                    'worker_retry_scheduled: {"message": "Transient worker failure detected; retry 1 scheduled at 2026-04-05T13:48:48Z: reason: \\"QUOTA_EXHAUSTED\\""}',
                    "No local failure happened in this session.",
                ]
            )
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_embedded_auth_error_from_ripgrep_context_line(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "Reviewing provider pause records.",
                    '7198-      "reason": "Failed to authenticate. API Error: 401 authentication_error: Invalid authentication credentials",',
                    '7890:      "summary": "\\"gemini2 auth is IneligibleTierError (permanent?) — consider reassigning ORX-GV-003 owner in next review.\\",",',
                    "No live auth error was emitted by this worker.",
                ]
            )
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_embedded_auth_error_from_log_context_line(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "Reviewing archived worker logs.",
                    ".orchestrator/logs/20260430T232445367572Z-codex-codex2-b9e02e.log:1888:"
                    '.orchestrator/evidence/codex-20260430T142635Z-221ee21d.json:11: "raw_message": '
                    '"Failed to authenticate. API Error: 401 authentication_error"',
                    "No live auth error was emitted by this worker.",
                ]
            )
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_i18n_error_label_object(self) -> None:
        worker = self._worker_for_log('error: { en: "Error", zh: "錯誤" },\n')

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_test_assertion_error_object_literal(self) -> None:
        worker = self._worker_for_log("error: expect.objectContaining({ message: 'expected copy' })\n")

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_embedded_auth_error_from_json_state_summary_field(self) -> None:
        worker = self._worker_for_log(
            '"summary": "7198- \\"reason\\": \\"Failed to authenticate. API Error: 401 authentication_error: Invalid authentication credentials\\",",\n'
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_embedded_auth_error_from_nested_json_state_summary_field(self) -> None:
        worker = self._worker_for_log(
            '"summary": "\\"summary\\": \\"\\\\\\"gemini2 auth is IneligibleTierError (permanent?) — consider reassigning ORX-GV-003 owner in next review.\\\\\\"\\",",\n'
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_markdown_table_that_mentions_old_ineligible_tier(self) -> None:
        worker = self._worker_for_log(
            "| codex2 | paused | auth | Garbled reason referencing gemini2 IneligibleTierError. |\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_recommendation_text_that_mentions_ineligible_tier(self) -> None:
        worker = self._worker_for_log(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "Verify gemini2 auth health before dispatching ORX-GV-002 because old notes mention IneligibleTierError.",
                            }
                        ]
                    },
                }
            )
            + "\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_chair_narrative_that_mentions_codex_refresh_reuse(self) -> None:
        worker = self._worker_for_log(
            '"Codex2 remains auth-paused after repeated 401 Unauthorized, '
            'token_invalidated, and refresh_token_reused failures and requires manual re-login '
            'before any further dispatch.",\n'
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_shell_search_command_that_mentions_auth_markers(self) -> None:
        worker = self._worker_for_log(
            "/bin/bash -lc \"rg -n 'dispatch_pauses|paused|quota|401 Unauthorized|"
            "token_invalidated|refresh_token_reused|Failed to authenticate' "
            "ai-status.json .orchestrator/state.json\" in /home/edna/workspace/travel-ai-platform\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_provider_error_inside_captured_exec_output(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "exec",
                    '/bin/bash -lc "cat .orchestrator/logs/old-worker.log" in /repo',
                    " succeeded in 0ms:",
                    "Failed to authenticate. API Error: 401 Invalid authentication credentials",
                    "",
                    "tokens used",
                    "Reviewed old logs; no live auth error happened in this worker.",
                ]
            )
            + "\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure_signal(worker))
        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_assistant_json_auth_text_as_state_authority(self) -> None:
        worker = self._worker_for_log(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "Failed to authenticate. API Error: 401 Invalid authentication credentials",
                            }
                        ]
                    },
                }
            )
            + "\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure_signal(worker))

    def test_ignores_embedded_auth_error_from_claude_tool_result_json(self) -> None:
        worker = self._worker_for_log(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "tool_use_id": "toolu_test",
                                "type": "tool_result",
                                "content": '7198-      "reason": "Failed to authenticate. API Error: 401 authentication_error: Invalid authentication credentials",',
                            }
                        ],
                    },
                }
            )
            + "\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_auth_error_mentions_from_assistant_thinking_json(self) -> None:
        worker = self._worker_for_log(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "thinking",
                                "thinking": "Provider notes mention claude had auth 401 and gemini2 had IneligibleTierError, but this is analysis, not a live worker failure.",
                            }
                        ]
                    },
                }
            )
            + "\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_detects_real_model_availability_failure(self) -> None:
        worker = self._worker_for_log('Error: Model "grok-code-fast-1" from --model flag is not available.\n')

        self.assertEqual(
            supervisor.detect_worker_failure(worker),
            'Error: Model "grok-code-fast-1" from --model flag is not available.',
        )

    def test_detects_real_gemini_quota_failure(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "retryDelayMs: 1807388.816191,",
                    "reason: 'QUOTA_EXHAUSTED'",
                    "An unexpected critical error occurred:[object Object]",
                ]
            )
            + "\n"
        )

        self.assertEqual(
            supervisor.detect_worker_failure(worker),
            "reason: 'QUOTA_EXHAUSTED'",
        )

    def test_detects_oauth_quota_failure_inside_json_result_log(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    '{"type":"assistant","message":{"content":[{"type":"text","text":"OAuth quota exceeded: Your free daily quota has been reached."}]}}',
                    '{"type":"result","subtype":"success","result":"OAuth quota exceeded: Your free daily quota has been reached."}',
                ]
            )
            + "\n"
        )

        self.assertEqual(
            supervisor.detect_worker_failure(worker),
            "OAuth quota exceeded: Your free daily quota has been reached.",
        )

    def test_detects_claude_auth_failure_inside_json_result_log(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    '{"type":"assistant","message":{"content":[{"type":"text","text":"Failed to authenticate. API Error: 401 {\\"type\\":\\"error\\",\\"error\\":{\\"type\\":\\"authentication_error\\",\\"message\\":\\"Invalid authentication credentials\\"}}"}]}}',
                    '{"type":"result","is_error":true,"result":"Failed to authenticate. API Error: 401 {\\"type\\":\\"error\\",\\"error\\":{\\"type\\":\\"authentication_error\\",\\"message\\":\\"Invalid authentication credentials\\"}}"}',
                ]
            )
            + "\n"
        )

        self.assertIn("Failed to authenticate", supervisor.detect_worker_failure(worker) or "")
        signal = supervisor.detect_worker_failure_signal(worker)
        self.assertIsNotNone(signal)
        self.assertTrue(signal.provider_pause_authorized)
        self.assertEqual(signal.source, "json_result_error")

    def test_detects_codex_refresh_token_reuse_as_auth_failure(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "Error: Your authentication token has been invalidated. Please log out and sign in again.",
                    "reason: refresh_token_reused",
                ]
            )
            + "\n"
        )

        detected = supervisor.detect_worker_failure(worker)
        self.assertEqual(detected, "reason: refresh_token_reused")
        signal = supervisor.detect_worker_failure_signal(worker)
        self.assertIsNotNone(signal)
        self.assertTrue(signal.provider_pause_authorized)
        self.assertEqual(signal.source, "raw_process_line")
        result = supervisor.classify_worker_failure({}, {"provider": "codex2"}, detected)
        self.assertEqual(result["kind"], "auth")

    def test_detects_codex_token_invalidated_error_line(self) -> None:
        worker = self._worker_for_log(
            "Error: Your authentication token has been invalidated. Please log out and sign in again.\n"
        )

        detected = supervisor.detect_worker_failure(worker)
        self.assertEqual(
            detected,
            "Error: Your authentication token has been invalidated. Please log out and sign in again.",
        )
        result = supervisor.classify_worker_failure({}, {"provider": "codex"}, detected)
        self.assertEqual(result["kind"], "auth")

    def test_detects_copilot_no_quota_plain_text_log(self) -> None:
        worker = self._worker_for_log("402 You have no quota (Request ID: test)\n")

        self.assertEqual(
            supervisor.detect_worker_failure(worker),
            "402 You have no quota (Request ID: test)",
        )

    def test_detects_gemini_ineligible_tier_auth_failure(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "Error authenticating: IneligibleTierError: Your current account is not eligible for Gemini Code Assist for individuals, the free version of Gemini Code Assist.",
                    "reasonCode: 'RESTRICTED_DASHER_USER'",
                    "An unexpected critical error occurred:IneligibleTierError: Your current account is not eligible for Gemini Code Assist for individuals.",
                ]
            )
            + "\n"
        )

        detected = supervisor.detect_worker_failure(worker)
        self.assertIsNotNone(detected)
        self.assertTrue("IneligibleTierError" in (detected or "") or "RESTRICTED_DASHER_USER" in (detected or ""))

    def test_ignores_json_artifact_listing_that_contains_unauthorized_path_names(self) -> None:
        worker = self._worker_for_log(
            '{"type":"result","result":"apps/platform-admin-web/.next/server/chunks/ssr/0ssi_next_dist_client_components_builtin_unauthorized_0to1781.js\\napps/platform-admin-web/.next/server/app/_not-found/page.js"}\n'
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_transcribed_limit_error_inside_review_notes(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "Reviewer note:",
                    'Auto-reassigned ownership from Claude to Copilot after repeated provider failure: {"type":"result","result":"You\'ve hit your limit · resets 12am (Asia/Taipei)","worker_run_id":"claude-123"}',
                    "No local failure happened in this session.",
                ]
            )
            + "\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_numbered_markdown_dump_that_mentions_quota_text(self) -> None:
        worker = self._worker_for_log(
            '{"type":"result","result":"39\\t- `Claude`: governance-review; next: Auto-reassigned ownership from Qwen to Claude after repeated Qwen quota/terminal: Qwen OAuth quota exceeded: Your free daily quota has been reached.\\n40\\tTo continue using Qwen Code without waiting, upgrade to the Alibaba Cloud Coding Plan."}\n'
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_diff_hunk_that_mentions_old_terminal_failure(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "codex",
                    '+**Status:** `review` — shared L0 currently keeps sidecar `GAP-P2S3-007-SIDECAR-ACCEPTANCE` at `status=review` with owner=`Codex`, reviewer=`Codex2`, `last_update=2026-04-18T04:32:26Z`, and `next=\"Auto-reassigned review from Qwen to Codex2 after repeated Qwen terminal: [API Error: 401 invalid access token or token expired]\"`.',
                    "+  - `2026-04-18T04:32:18Z` `Qwen` worker start 後，再於 `2026-04-18T04:32:31Z` 因 terminal `401 invalid access token or token expired` 被自動改派回 `Codex2`。",
                    "No local failure happened in this session.",
                ]
            )
            + "\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_ignores_current_work_excerpt_that_mentions_auto_reassignment(self) -> None:
        worker = self._worker_for_log(
            "current-work.md:145:- 2026-04-18T04:27:18Z Orchestrator: `GAP-P2S3-007-SIDECAR-ACCEPTANCE` Auto-reassigned review from Qwen to Codex2 after repeated Qwen terminal: [API Error: 401 invalid access token or token expired]\n"
        )

        self.assertIsNone(supervisor.detect_worker_failure(worker))

    def test_classifies_gemini_capacity_failure(self) -> None:
        config = {"worker_retry": {"transient_error_patterns": ["429", "resource_exhausted", "rate limit"]}}
        worker = {"provider": "gemini"}

        result = supervisor.classify_worker_failure(config, worker, "status: 429 RESOURCE_EXHAUSTED")

        self.assertEqual(result["kind"], "capacity")
        self.assertTrue(result["transient"])

    def test_classifies_gemini_auth_failure(self) -> None:
        config = {"worker_retry": {"transient_error_patterns": ["429", "resource_exhausted", "rate limit"]}}
        worker = {"provider": "gemini"}

        result = supervisor.classify_worker_failure(config, worker, "status: 401 unauthorized")

        self.assertEqual(result["kind"], "auth")
        self.assertFalse(result["transient"])

    def test_classifies_gemini_ineligible_tier_as_auth_failure(self) -> None:
        config = {"worker_retry": {"transient_error_patterns": ["429", "resource_exhausted", "rate limit"]}}
        worker = {"provider": "gemini2"}

        result = supervisor.classify_worker_failure(
            config,
            worker,
            "IneligibleTierError: Your current account is not eligible for Gemini Code Assist for individuals.",
        )

        self.assertEqual(result["kind"], "auth")
        self.assertFalse(result["transient"])

    def test_rejects_non_actionable_chair_auth_pause_reason(self) -> None:
        self.assertFalse(
            supervisor.chair_provider_pause_reason_is_actionable(
                "auth",
                "Investigate supervisor pause-propagation bug and cross-lane issue citing gemini2 IneligibleTierError.",
            )
        )

    def test_allows_concrete_chair_auth_pause_reason(self) -> None:
        self.assertTrue(
            supervisor.chair_provider_pause_reason_is_actionable(
                "auth",
                "Failed to authenticate. API Error: 401 authentication_error: Invalid authentication credentials",
            )
        )

    def test_classifies_claude_authentication_error(self) -> None:
        config = {"worker_retry": {"transient_error_patterns": ["429", "resource_exhausted", "rate limit"]}}
        worker = {"provider": "claude"}

        result = supervisor.classify_worker_failure(
            config,
            worker,
            'Failed to authenticate. API Error: 401 {"error":{"type":"authentication_error","message":"Invalid authentication credentials"}}',
        )

        self.assertEqual(result["kind"], "auth")
        self.assertFalse(result["transient"])

    def test_classifies_gemini_unknown_critical_failure(self) -> None:
        config = {"worker_retry": {"transient_error_patterns": ["429", "resource_exhausted", "rate limit"]}}
        worker = {"provider": "gemini"}

        result = supervisor.classify_worker_failure(config, worker, "An unexpected critical error occurred:[object Object]")

        self.assertEqual(result["kind"], "unknown_critical")
        self.assertFalse(result["transient"])

    def test_formats_runtime_timestamp_in_taipei_time(self) -> None:
        self.assertEqual(
            supervisor.format_runtime_timestamp_local("2026-04-06T14:35:42Z"),
            "2026-04-06 22:35:42",
        )


class CandidateLifecycleMigrationTests(unittest.TestCase):
    def test_migrates_only_unversioned_task_state(self) -> None:
        config = {"paths": {"status_file": "/tmp/ai-status.json"}}
        result = mock.MagicMock(ok=True)
        with mock.patch.object(supervisor, "run_task_board_command", return_value=result) as command:
            changed = supervisor.ensure_candidate_lifecycle_migration(
                config,
                {"tasks": [{"id": "LEGACY-001"}]},
            )
        self.assertTrue(changed)
        command.assert_called_once_with(config, "migrate-candidate-lifecycle")

    def test_skips_already_migrated_task_state(self) -> None:
        with mock.patch.object(supervisor, "run_task_board_command") as command:
            changed = supervisor.ensure_candidate_lifecycle_migration(
                {},
                {"tasks": [{"id": "CURRENT-001", "candidate_lifecycle_version": 1}]},
            )
        self.assertFalse(changed)
        command.assert_not_called()


class ExecutionWorkspaceTests(unittest.TestCase):
    def _repo_config(self, root: Path) -> dict:
        (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
        return {
            "paths": {
                "status_file": str(root / "ai-status.json"),
                "activity_log": str(root / "ai-activity-log.jsonl"),
            },
            "agents": {
                "codex2": {
                    "id": "codex2",
                    "display_name": "Codex2",
                    "provider": "codex2",
                    "adapter": "codex",
                }
            },
            "providers": {"codex2": {"delivery_mode": "codex"}},
            "branch_strategy": {
                "worker_worktrees": {
                    "enabled": True,
                    "root": ".artifacts/worktrees/auto",
                }
            },
        }

    def _init_repo(self, root: Path) -> None:
        _git(root, "init", "-b", "dev")
        _git(root, "config", "user.email", "test@example.com")
        _git(root, "config", "user.name", "Test User")
        (root / "README.md").write_text("test\n", encoding="utf-8")
        _git(root, "add", "README.md")
        _git(root, "commit", "-m", "init")

    def test_reuses_existing_worktree_for_task_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            existing = root / ".artifacts/worktrees/auto/codex2-pbk-ui-003"
            _git(root, "worktree", "add", "-b", "codex2/pbk-ui-003", str(existing), "dev")

            request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="PBK-UI-003",
                metadata={"mode": "execution"},
            )
            workspace, branch, base_branch, source = supervisor.ensure_execution_workspace(
                self._repo_config(root),
                request,
                supervisor.route_task("PBK-UI-003"),
            )

            self.assertEqual(workspace, existing.resolve())
            self.assertEqual(branch, "codex2/pbk-ui-003")
            self.assertEqual(base_branch, "dev")
            self.assertEqual(source, "existing_worktree")

    def test_reuses_existing_worktree_for_execution_branch_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            existing = root / ".artifacts/worktrees/auto/gemini-iam-ses-002"
            _git(root, "worktree", "add", "-b", "codex/iam-ses-002-post-p0", str(existing), "dev")

            request = supervisor.DeliveryRequest(
                agent_id="gemini",
                provider="gemini",
                delivery_mode="antigravity",
                message="wake",
                task_id="IAM-SES-002",
                metadata={
                    "mode": "execution",
                    "task": {"execution_branch": "codex/iam-ses-002-post-p0"},
                },
            )
            workspace, branch, base_branch, source = supervisor.ensure_execution_workspace(
                self._repo_config(root),
                request,
                supervisor.route_task("IAM-SES-002"),
            )

            self.assertEqual(workspace, existing.resolve())
            self.assertEqual(branch, "codex/iam-ses-002-post-p0")
            self.assertEqual(base_branch, "dev")
            self.assertEqual(source, "existing_worktree")

    def test_does_not_reuse_unmanaged_worktree_for_task_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            unmanaged = Path(tmpdir) / "pbk-ui-003"
            _git(root, "worktree", "add", "-b", "codex2/pbk-ui-003", str(unmanaged), "dev")

            request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="PBK-UI-003",
                metadata={"mode": "execution"},
            )
            workspace, branch, _base_branch, source = supervisor.ensure_execution_workspace(
                self._repo_config(root),
                request,
                supervisor.route_task("PBK-UI-003"),
            )

            self.assertEqual(branch, "codex2/pbk-ui-003")
            self.assertEqual(source, "created_worktree")
            self.assertNotEqual(workspace, unmanaged.resolve())
            self.assertEqual(workspace, (root / ".artifacts/worktrees/auto/codex2-pbk-ui-003").resolve())
            self.assertEqual(_git(workspace, "branch", "--show-current").stdout.strip(), "codex2/pbk-ui-003")

    def test_creates_isolated_worktree_for_new_task_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)

            request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="PBK-UI-004",
                metadata={"mode": "execution"},
            )
            workspace, branch, _base_branch, source = supervisor.ensure_execution_workspace(
                self._repo_config(root),
                request,
                supervisor.route_task("PBK-UI-004"),
            )

            self.assertEqual(branch, "codex2/pbk-ui-004")
            self.assertEqual(source, "created_worktree")
            self.assertEqual(workspace, (root / ".artifacts/worktrees/auto/codex2-pbk-ui-004").resolve())
            self.assertEqual(_git(workspace, "branch", "--show-current").stdout.strip(), "codex2/pbk-ui-004")

    def test_does_not_reuse_canonical_root_when_task_branch_is_checked_out_there(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            _git(root, "switch", "-c", "codex2/pbk-ui-003")

            request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="PBK-UI-003",
                metadata={"mode": "execution"},
            )
            workspace, branch, _base_branch, source = supervisor.ensure_execution_workspace(
                self._repo_config(root),
                request,
                supervisor.route_task("PBK-UI-003"),
            )

            self.assertEqual(branch, "codex2/pbk-ui-003")
            self.assertEqual(source, "created_worktree")
            self.assertNotEqual(workspace, root.resolve())
            self.assertEqual(workspace, (root / ".artifacts/worktrees/auto/codex2-pbk-ui-003").resolve())
            self.assertEqual(_git(workspace, "branch", "--show-current").stdout.strip(), "codex2/pbk-ui-003")

    def test_creates_isolated_worktree_for_coordination_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)

            request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="chair wake",
                task_id=None,
                reason="chair_review:provider_health_triage",
                metadata={"mode": "coordination", "workspace_key": "chair-provider_health_triage"},
            )
            workspace, branch, base_branch, source = supervisor.ensure_execution_workspace(
                self._repo_config(root),
                request,
                None,
            )
            supervisor.attach_workspace_metadata(
                self._repo_config(root),
                request,
                workspace,
                branch,
                base_branch,
                source,
            )

            self.assertIsNone(branch)
            self.assertEqual(base_branch, "dev")
            self.assertEqual(source, "created_coordination_worktree")
            self.assertEqual(
                workspace,
                (root / ".artifacts/worktrees/auto/codex2-coordination-chair-provider_health_triage").resolve(),
            )
            self.assertNotEqual(workspace, root.resolve())
            self.assertEqual(_git(workspace, "rev-parse", "--is-inside-work-tree").stdout.strip(), "true")
            self.assertEqual(_git(workspace, "branch", "--show-current").stdout.strip(), "")
            self.assertIn("isolated coordination worktree", request.message)
            self.assertIn("must not start product development servers", request.message)
            self.assertIn("pnpm exec playwright", request.message)
            self.assertEqual(request.metadata["workspace_root"], str(workspace))

    def test_provisions_node_modules_for_created_and_reused_coordination_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            (root / ".gitignore").write_text("node_modules\n.artifacts\n", encoding="utf-8")
            for rel_pkg in ("apps/api", "packages/contracts", "packages/control-plane-auth"):
                pkg_dir = root / rel_pkg
                pkg_dir.mkdir(parents=True, exist_ok=True)
                (pkg_dir / "package.json").write_text("{}\n", encoding="utf-8")
            _git(root, "add", ".gitignore", "apps/api/package.json", "packages/contracts/package.json", "packages/control-plane-auth/package.json")
            _git(root, "commit", "-m", "add workspace package manifests")

            (root / "node_modules" / ".bin").mkdir(parents=True)
            nest_dir = root / "apps" / "api" / "node_modules" / "@nestjs" / "common"
            nest_dir.mkdir(parents=True)
            (nest_dir / "index.js").write_text("module.exports = {};\n", encoding="utf-8")
            zod_dir = root / "packages" / "contracts" / "node_modules" / "zod"
            zod_dir.mkdir(parents=True)
            (zod_dir / "index.js").write_text("module.exports = {};\n", encoding="utf-8")
            (root / "packages" / "control-plane-auth" / "node_modules" / "jose").mkdir(parents=True)

            config = self._repo_config(root)
            root_status_before = _git(root, "status", "--porcelain").stdout
            request = supervisor.DeliveryRequest(
                agent_id="gemini",
                provider="gemini",
                delivery_mode="antigravity",
                message="coordination audit",
                task_id=None,
                reason="coordination:remaining34_driver_lifecycle",
                metadata={"mode": "coordination", "workspace_key": "remaining34-driver_lifecycle-f5"},
            )
            workspace, branch, base_branch, source = supervisor.ensure_execution_workspace(
                config,
                request,
                None,
            )

            self.assertIsNone(branch)
            self.assertEqual(base_branch, "dev")
            self.assertEqual(source, "created_coordination_worktree")
            self.assertTrue((workspace / "node_modules").is_symlink())
            self.assertEqual((workspace / "node_modules").resolve(), (root / "node_modules").resolve())
            self.assertTrue((workspace / "apps" / "api" / "node_modules").is_symlink())
            self.assertEqual(
                (workspace / "apps" / "api" / "node_modules").resolve(),
                (root / "apps" / "api" / "node_modules").resolve(),
            )
            self.assertTrue((workspace / "packages" / "contracts" / "node_modules").is_symlink())
            self.assertEqual(
                (workspace / "packages" / "contracts" / "node_modules").resolve(),
                (root / "packages" / "contracts" / "node_modules").resolve(),
            )
            self.assertTrue((workspace / "packages" / "control-plane-auth" / "node_modules").is_symlink())
            self.assertTrue((workspace / "apps" / "api" / "node_modules" / "@nestjs" / "common" / "index.js").is_file())
            self.assertTrue((workspace / "packages" / "contracts" / "node_modules" / "zod" / "index.js").is_file())
            self.assertEqual(_git(root, "status", "--porcelain").stdout, root_status_before)
            self.assertEqual(_git(workspace, "status", "--porcelain").stdout.strip(), "")

            # Simulate an existing coordination worktree missing one workspace link
            # and holding a real node_modules directory in another (no-clobber).
            (workspace / "packages" / "contracts" / "node_modules").unlink()
            (workspace / "apps" / "api" / "node_modules").unlink()
            custom_nm = workspace / "apps" / "api" / "node_modules"
            custom_nm.mkdir()
            (custom_nm / "local-marker.txt").write_text("keep\n", encoding="utf-8")

            reused_workspace, reused_branch, reused_base, reused_source = supervisor.ensure_execution_workspace(
                config,
                request,
                None,
            )
            self.assertEqual(reused_workspace, workspace)
            self.assertIsNone(reused_branch)
            self.assertEqual(reused_base, "dev")
            self.assertEqual(reused_source, "existing_coordination_worktree")
            self.assertTrue((workspace / "packages" / "contracts" / "node_modules").is_symlink())
            self.assertTrue((workspace / "packages" / "contracts" / "node_modules" / "zod" / "index.js").is_file())
            self.assertFalse((workspace / "apps" / "api" / "node_modules").is_symlink())
            self.assertTrue((workspace / "apps" / "api" / "node_modules" / "local-marker.txt").is_file())

            # Canonical fallback must be a no-op and never turn canonical node_modules into symlinks.
            bad_config = self._repo_config(root)
            bad_config["branch_strategy"]["worker_worktrees"]["coordination_base_branch"] = "nonexistent-base-branch"
            fallback_request = supervisor.DeliveryRequest(
                agent_id="gemini",
                provider="gemini",
                delivery_mode="antigravity",
                message="coordination fallback",
                task_id=None,
                reason="coordination:fallback_check",
                metadata={"mode": "coordination", "workspace_key": "fallback-check"},
            )
            fallback_workspace, _, _, fallback_source = supervisor.ensure_execution_workspace(
                bad_config,
                fallback_request,
                None,
            )
            self.assertEqual(fallback_workspace, root.resolve())
            self.assertEqual(fallback_source, "fallback_canonical")
            self.assertFalse((root / "node_modules").is_symlink())
            self.assertFalse((root / "apps" / "api" / "node_modules").is_symlink())

    def test_review_dispatch_ignores_owner_execution_branch_override(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 regression.

        Before the fix: a reviewer dispatch for a task carrying an owner-authored
        `execution_branch` successor override resolved to the exact same branch
        (and therefore the exact same, possibly-dirty, worktree) as the owner.
        A reviewer must always land in its own isolated, detached workspace
        (see `ensure_reviewer_review_workspace`), and the owner's existing
        worktree/WIP must be left untouched.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            dev_tip = _git(root, "rev-parse", "dev").stdout.strip()

            owner_worktree = root / ".artifacts/worktrees/auto/gemini-iam-ses-002"
            _git(root, "worktree", "add", "-b", "codex/iam-ses-002-post-p0-successor-4", str(owner_worktree), "dev")
            (owner_worktree / "README.md").write_text("owner wip\n", encoding="utf-8")
            owner_dirty_status_before = _git(owner_worktree, "status", "--porcelain").stdout

            task_metadata = {"execution_branch": "codex/iam-ses-002-post-p0-successor-4"}
            config = self._repo_config(root)

            owner_request = supervisor.DeliveryRequest(
                agent_id="gemini",
                provider="gemini",
                delivery_mode="antigravity",
                message="wake",
                task_id="IAM-SES-002",
                reason="owned_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            owner_workspace, owner_branch, owner_base_branch, owner_source = supervisor.ensure_execution_workspace(
                config, owner_request, supervisor.route_task("IAM-SES-002"),
            )
            self.assertEqual(owner_workspace, owner_worktree.resolve())
            self.assertEqual(owner_branch, "codex/iam-ses-002-post-p0-successor-4")
            self.assertEqual(owner_source, "existing_worktree")

            reviewer_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="review_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source = supervisor.ensure_execution_workspace(
                config, reviewer_request, supervisor.route_task("IAM-SES-002"),
            )

            # No candidate_sha is pinned yet, so the reviewer falls back to
            # the owner's branch tip -- which, since the owner made no new
            # commit (only a dirty working tree), is just the dev tip.
            self.assertNotEqual(reviewer_workspace, owner_worktree.resolve())
            self.assertNotEqual(reviewer_branch, "codex/iam-ses-002-post-p0-successor-4")
            self.assertEqual(reviewer_branch, dev_tip)
            self.assertEqual(reviewer_base_branch, "dev")
            self.assertEqual(reviewer_source, "created_review_worktree")
            self.assertEqual(
                reviewer_workspace,
                (root / ".artifacts/worktrees/auto/review" / f"codex2-iam-ses-002-{dev_tip[:12]}").resolve(),
            )
            self.assertEqual(_git(reviewer_workspace, "rev-parse", "--verify", "HEAD").stdout.strip(), dev_tip)
            self.assertEqual(_git(reviewer_workspace, "branch", "--show-current").stdout.strip(), "")

            # Owner worktree/WIP must be untouched by the reviewer dispatch.
            self.assertEqual(_git(owner_worktree, "status", "--porcelain").stdout, owner_dirty_status_before)
            self.assertEqual(
                _git(owner_worktree, "branch", "--show-current").stdout.strip(),
                "codex/iam-ses-002-post-p0-successor-4",
            )

            supervisor.attach_workspace_metadata(
                config, reviewer_request, reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source,
            )
            self.assertIn(f"`{reviewer_workspace}`", reviewer_request.message)
            self.assertIn(f"Reviewing candidate `{reviewer_branch}`", reviewer_request.message)
            self.assertIn("detached", reviewer_request.message)
            self.assertNotIn(str(owner_worktree.resolve()), reviewer_request.message)
            self.assertNotIn("codex/iam-ses-002-post-p0-successor-4", reviewer_request.message)

    def test_reviewer_default_branch_colliding_with_owner_override_gets_isolated(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 F1 regression (2nd rejection round).

        `_execution_branch` already refuses to hand the reviewer the owner's
        override *string*, but the reviewer's own deterministic default branch
        (`{agent}/{task_id}`) can coincidentally equal a branch the owner's
        override already put an active, dirty worktree on. Before this fix,
        `ensure_execution_workspace` then resolved that coincidental match via
        `_worktree_for_branch` straight back to the owner's mutable worktree.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)

            # Owner's execution_branch override happens to equal the reviewer's
            # own default branch for this task ("codex2/iam-ses-002").
            owner_worktree = root / ".artifacts/worktrees/auto/gemini-iam-ses-002"
            _git(root, "worktree", "add", "-b", "codex2/iam-ses-002", str(owner_worktree), "dev")
            (owner_worktree / "README.md").write_text("owner wip\n", encoding="utf-8")
            owner_dirty_status_before = _git(owner_worktree, "status", "--porcelain").stdout

            task_metadata = {"execution_branch": "codex2/iam-ses-002"}
            config = self._repo_config(root)

            owner_request = supervisor.DeliveryRequest(
                agent_id="gemini",
                provider="gemini",
                delivery_mode="antigravity",
                message="wake",
                task_id="IAM-SES-002",
                reason="owned_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            owner_workspace, owner_branch, _owner_base_branch, owner_source = supervisor.ensure_execution_workspace(
                config, owner_request, supervisor.route_task("IAM-SES-002"),
            )
            self.assertEqual(owner_workspace, owner_worktree.resolve())
            self.assertEqual(owner_branch, "codex2/iam-ses-002")
            self.assertEqual(owner_source, "existing_worktree")

            reviewer_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="review_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source = supervisor.ensure_execution_workspace(
                config, reviewer_request, supervisor.route_task("IAM-SES-002"),
            )

            # The reviewer must never land on the owner's branch/worktree, even
            # though its own default branch name collided with it.
            self.assertNotEqual(reviewer_workspace, owner_worktree.resolve())
            self.assertNotEqual(reviewer_branch, owner_branch)
            self.assertEqual(reviewer_base_branch, "dev")
            self.assertEqual((reviewer_workspace / "README.md").read_text(encoding="utf-8"), "test\n")

            # Owner worktree/WIP must be untouched by the reviewer dispatch.
            self.assertEqual(_git(owner_worktree, "status", "--porcelain").stdout, owner_dirty_status_before)
            self.assertEqual(
                _git(owner_worktree, "branch", "--show-current").stdout.strip(),
                "codex2/iam-ses-002",
            )

            supervisor.attach_workspace_metadata(
                config, reviewer_request, reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source,
            )
            self.assertIn(f"`{reviewer_workspace}`", reviewer_request.message)
            self.assertIn(f"Reviewing candidate `{reviewer_branch}`", reviewer_request.message)
            self.assertNotIn(str(owner_worktree.resolve()), reviewer_request.message)
            self.assertNotIn("codex2/iam-ses-002", reviewer_request.message)

    def test_owner_dispatch_still_resumes_execution_branch_override(self) -> None:
        """Owner-role regression guard alongside the reviewer isolation fix above."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            existing = root / ".artifacts/worktrees/auto/gemini-iam-ses-002"
            _git(root, "worktree", "add", "-b", "codex/iam-ses-002-post-p0", str(existing), "dev")

            request = supervisor.DeliveryRequest(
                agent_id="gemini",
                provider="gemini",
                delivery_mode="antigravity",
                message="wake",
                task_id="IAM-SES-002",
                reason="owned_ready_dispatch",
                metadata={
                    "mode": "execution",
                    "task": {"execution_branch": "codex/iam-ses-002-post-p0"},
                },
            )
            workspace, branch, base_branch, source = supervisor.ensure_execution_workspace(
                self._repo_config(root), request, supervisor.route_task("IAM-SES-002"),
            )

            self.assertEqual(workspace, existing.resolve())
            self.assertEqual(branch, "codex/iam-ses-002-post-p0")
            self.assertEqual(base_branch, "dev")
            self.assertEqual(source, "existing_worktree")

    def test_reviewer_workspace_pins_candidate_sha_despite_owner_drift(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923: reviewer sees the pinned candidate, not live drift.

        Production incident this task's brief traces the bug to: owner
        Gemini published a candidate, handed it to reviewer Codex, and then
        kept committing a concurrent CI repair on the same branch. A
        branch-based reviewer workspace (this task's earlier, since-reopened
        candidates) never actually checked out the owner's real content at
        all -- it just forked a fresh, empty branch off `dev`. This proves
        the fix actually delivers the *pinned* `candidate_sha` content, even
        while the owner's branch keeps moving past it.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)

            owner_worktree = root / ".artifacts/worktrees/auto/gemini-iam-ses-002"
            _git(root, "worktree", "add", "-b", "gemini/iam-ses-002-successor-4", str(owner_worktree), "dev")
            (owner_worktree / "candidate.txt").write_text("v1\n", encoding="utf-8")
            _git(owner_worktree, "add", "candidate.txt")
            _git(owner_worktree, "commit", "-m", "candidate v1")
            candidate_sha = _git(owner_worktree, "rev-parse", "HEAD").stdout.strip()

            # Owner keeps drifting after the handoff: a concurrent commit
            # plus uncommitted work, same as the Gemini CI-repair scenario.
            (owner_worktree / "candidate.txt").write_text("v2\n", encoding="utf-8")
            _git(owner_worktree, "add", "candidate.txt")
            _git(owner_worktree, "commit", "-m", "concurrent CI repair, post-handoff")
            (owner_worktree / "candidate.txt").write_text("v3-dirty\n", encoding="utf-8")
            owner_status_before = _git(owner_worktree, "status", "--porcelain").stdout
            owner_head_before = _git(owner_worktree, "rev-parse", "HEAD").stdout.strip()

            task_metadata = {
                "owner": "gemini",
                "reviewer": "codex2",
                "execution_branch": "gemini/iam-ses-002-successor-4",
                "candidate_sha": candidate_sha,
            }
            config = self._repo_config(root)

            reviewer_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="review_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source = supervisor.ensure_execution_workspace(
                config, reviewer_request, supervisor.route_task("IAM-SES-002"),
            )

            self.assertEqual(reviewer_branch, candidate_sha)
            self.assertEqual(reviewer_base_branch, "dev")
            self.assertEqual(reviewer_source, "created_review_worktree")
            self.assertNotEqual(reviewer_workspace, owner_worktree.resolve())
            self.assertEqual(_git(reviewer_workspace, "rev-parse", "HEAD").stdout.strip(), candidate_sha)
            self.assertEqual((reviewer_workspace / "candidate.txt").read_text(encoding="utf-8"), "v1\n")
            self.assertEqual(_git(reviewer_workspace, "branch", "--show-current").stdout.strip(), "")

            # The owner's post-handoff drift (both the CI-repair commit and
            # the further dirty write) must be completely untouched.
            self.assertEqual(_git(owner_worktree, "rev-parse", "HEAD").stdout.strip(), owner_head_before)
            self.assertEqual(_git(owner_worktree, "status", "--porcelain").stdout, owner_status_before)

            supervisor.attach_workspace_metadata(
                config, reviewer_request, reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source,
            )
            self.assertIn(f"Reviewing candidate `{candidate_sha}`", reviewer_request.message)
            self.assertIn("detached", reviewer_request.message)
            self.assertNotIn(str(owner_worktree.resolve()), reviewer_request.message)

    def test_reviewer_isolated_from_owner_workspace_wearing_reviewers_old_slug(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 F1.a regression (3rd rejection round).

        Codex F1.a: `_worktree_belongs_to_slug` matches by *directory name*,
        but a takeover does not rename the directory -- it only changes the
        task's `owner`/`reviewer`/`execution_branch` fields while the branch
        stays checked out wherever it already was. So when today's reviewer
        (codex2) was the *original* owner and its own slug ("codex2-iam-ses-002")
        named that directory, the slug check wrongly says "this is my own
        workspace" even though the directory is now the new owner's (gemini's)
        live, dirty tree -- because the branch that got handed over as
        gemini's `execution_branch` override happens to equal codex2's
        deterministic reviewer-default branch too.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            config = self._repo_config(root)

            # 1. codex2 is originally the owner: this creates branch
            #    codex2/iam-ses-002 at auto/codex2-iam-ses-002.
            original_owner_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="owned_ready_dispatch",
                metadata={
                    "mode": "execution",
                    "task": {"owner": "codex2", "reviewer": "gemini"},
                },
            )
            original_workspace, original_branch, _base, original_source = supervisor.ensure_execution_workspace(
                config, original_owner_request, supervisor.route_task("IAM-SES-002"),
            )
            self.assertEqual(original_branch, "codex2/iam-ses-002")
            self.assertEqual(original_source, "created_worktree")
            owner_worktree = original_workspace
            (owner_worktree / "README.md").write_text("owner wip\n", encoding="utf-8")
            owner_dirty_status_before = _git(owner_worktree, "status", "--porcelain").stdout

            # 2. Legitimate takeover: gemini becomes owner, codex2 becomes
            #    reviewer, and gemini's execution_branch override points at
            #    the exact branch codex2's old directory is still checked
            #    out on.
            handed_off_task = {
                "owner": "gemini",
                "reviewer": "codex2",
                "execution_branch": "codex2/iam-ses-002",
            }

            owner_request = supervisor.DeliveryRequest(
                agent_id="gemini",
                provider="gemini",
                delivery_mode="antigravity",
                message="wake",
                task_id="IAM-SES-002",
                reason="owned_ready_dispatch",
                metadata={"mode": "execution", "task": handed_off_task},
            )
            owner_workspace, owner_branch, _owner_base, owner_source = supervisor.ensure_execution_workspace(
                config, owner_request, supervisor.route_task("IAM-SES-002"),
            )
            self.assertEqual(owner_workspace, owner_worktree.resolve())
            self.assertEqual(owner_branch, "codex2/iam-ses-002")
            self.assertEqual(owner_source, "existing_worktree")

            reviewer_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="review_ready_dispatch",
                metadata={"mode": "execution", "task": handed_off_task},
            )
            reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source = supervisor.ensure_execution_workspace(
                config, reviewer_request, supervisor.route_task("IAM-SES-002"),
            )

            # The reviewer must land somewhere else entirely, despite its own
            # agent/task slug matching the owner's (inherited) directory name.
            self.assertNotEqual(reviewer_workspace, owner_worktree.resolve())
            self.assertNotEqual(reviewer_branch, "codex2/iam-ses-002")
            self.assertEqual(reviewer_base_branch, "dev")
            self.assertEqual((reviewer_workspace / "README.md").read_text(encoding="utf-8"), "test\n")

            # Owner worktree/WIP must be untouched by the reviewer dispatch.
            self.assertEqual(_git(owner_worktree, "status", "--porcelain").stdout, owner_dirty_status_before)
            self.assertEqual(
                _git(owner_worktree, "branch", "--show-current").stdout.strip(),
                "codex2/iam-ses-002",
            )

            supervisor.attach_workspace_metadata(
                config, reviewer_request, reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source,
            )
            self.assertIn(f"`{reviewer_workspace}`", reviewer_request.message)
            self.assertNotIn(f"`{owner_worktree.resolve()}`", reviewer_request.message)

    def test_reviewer_isolated_when_override_preempts_isolated_fallback_name(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 F1.b regression (3rd rejection round).

        Codex F1.b: once a reviewer's plain default branch is redirected to
        the deterministic `{slug}-isolated-review` fallback, nothing checked
        that fallback itself against the owner's `execution_branch` override.
        An override chosen (by design or coincidence) to equal that exact
        fallback name lets the reviewer's "isolated" branch resolve straight
        back to the owner's live worktree.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            config = self._repo_config(root)

            # A genuinely foreign worktree occupies the reviewer's plain
            # default branch (codex2/iam-ses-002), forcing the fallback path.
            foreign_worktree = root / ".artifacts/worktrees/auto/gemini-iam-ses-002-old"
            _git(root, "worktree", "add", "-b", "codex2/iam-ses-002", str(foreign_worktree), "dev")

            # The owner's execution_branch override is chosen to equal the
            # deterministic isolated-review fallback name codex2 (as
            # reviewer) would otherwise be redirected to.
            override_branch = "codex2-iam-ses-002-isolated-review"
            owner_worktree = root / ".artifacts/worktrees/auto/gemini-iam-ses-002"
            _git(root, "worktree", "add", "-b", override_branch, str(owner_worktree), "dev")
            (owner_worktree / "README.md").write_text("owner wip\n", encoding="utf-8")
            owner_dirty_status_before = _git(owner_worktree, "status", "--porcelain").stdout

            task_metadata = {
                "owner": "gemini",
                "reviewer": "codex2",
                "execution_branch": override_branch,
            }

            owner_request = supervisor.DeliveryRequest(
                agent_id="gemini",
                provider="gemini",
                delivery_mode="antigravity",
                message="wake",
                task_id="IAM-SES-002",
                reason="owned_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            owner_workspace, owner_branch, _owner_base, owner_source = supervisor.ensure_execution_workspace(
                config, owner_request, supervisor.route_task("IAM-SES-002"),
            )
            self.assertEqual(owner_workspace, owner_worktree.resolve())
            self.assertEqual(owner_branch, override_branch)
            self.assertEqual(owner_source, "existing_worktree")

            reviewer_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="review_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source = supervisor.ensure_execution_workspace(
                config, reviewer_request, supervisor.route_task("IAM-SES-002"),
            )

            # The reviewer's fallback must not land on the owner's branch,
            # even though the deterministic fallback name coincides with it.
            self.assertNotEqual(reviewer_branch, override_branch)
            self.assertNotEqual(reviewer_workspace, owner_worktree.resolve())
            self.assertNotEqual(reviewer_workspace, foreign_worktree.resolve())
            self.assertEqual(reviewer_base_branch, "dev")
            self.assertEqual((reviewer_workspace / "README.md").read_text(encoding="utf-8"), "test\n")

            # Owner worktree/WIP must be untouched by the reviewer dispatch.
            self.assertEqual(_git(owner_worktree, "status", "--porcelain").stdout, owner_dirty_status_before)
            self.assertEqual(
                _git(owner_worktree, "branch", "--show-current").stdout.strip(),
                override_branch,
            )

            supervisor.attach_workspace_metadata(
                config, reviewer_request, reviewer_workspace, reviewer_branch, reviewer_base_branch, reviewer_source,
            )
            self.assertIn(f"`{reviewer_workspace}`", reviewer_request.message)
            self.assertNotIn(str(owner_worktree.resolve()), reviewer_request.message)

    def test_reviewer_workspace_reuse_requires_detached_head(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 R3-N1 regression (4th rejection round).

        A reviewer workspace that satisfies the commit/clean checks but has
        since had a branch attached to it (e.g. a later owner dispatch whose
        `execution_branch` override happens to name a branch, checked out
        directly in the reviewer's own detached workspace by whatever put it
        there) is no longer a safe "existing_review_worktree" to hand back --
        that attached branch is exactly what let an owner's branch lookup
        claim the same path as its own worktree before this fix. Both
        directions of the bug are covered here: the owner dispatch must not
        resolve into the reviewer's namespace, and a later reviewer dispatch
        must not reuse the now-attached path either.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            dev_tip = _git(root, "rev-parse", "dev").stdout.strip()
            config = self._repo_config(root)
            task_metadata = {
                "owner": "gemini",
                "reviewer": "codex2",
                "execution_branch": "gemini/iam-ses-002-successor-4",
                # Pinned so the reviewer's candidate resolves independent of
                # dispatch order -- the owner's override branch doesn't exist
                # yet at the point of the first reviewer dispatch below.
                "candidate_sha": dev_tip,
            }

            first_reviewer_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="review_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            first_review_workspace, _branch, _base, first_source = supervisor.ensure_execution_workspace(
                config, first_reviewer_request, supervisor.route_task("IAM-SES-002"),
            )
            self.assertEqual(first_source, "created_review_worktree")
            self.assertEqual(_git(first_review_workspace, "branch", "--show-current").stdout.strip(), "")

            # Simulated drift: something attaches the owner's future
            # execution_branch to the reviewer's still-clean, still-on-candidate
            # workspace (no content change, no dirt -- only a branch ref).
            _git(first_review_workspace, "checkout", "-b", task_metadata["execution_branch"])

            owner_request = supervisor.DeliveryRequest(
                agent_id="gemini",
                provider="gemini",
                delivery_mode="antigravity",
                message="wake",
                task_id="IAM-SES-002",
                reason="owned_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            owner_workspace, owner_branch, _owner_base, owner_source = supervisor.ensure_execution_workspace(
                config, owner_request, supervisor.route_task("IAM-SES-002"),
            )
            # The owner must get its own workspace, never the reviewer's
            # namespace, even though the reviewer's workspace now carries
            # exactly the branch the owner's override names.
            self.assertNotEqual(owner_workspace, first_review_workspace)
            self.assertEqual(owner_branch, task_metadata["execution_branch"])
            self.assertEqual(owner_source, "created_worktree")
            self.assertEqual(_git(owner_workspace, "branch", "--show-current").stdout.strip(), owner_branch)

            second_reviewer_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="review_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            second_review_workspace, second_branch, second_base, second_source = supervisor.ensure_execution_workspace(
                config, second_reviewer_request, supervisor.route_task("IAM-SES-002"),
            )
            # A fresh reviewer dispatch must not reuse the now-attached path;
            # it must allocate another safe, still-detached workspace instead.
            self.assertNotEqual(second_review_workspace, first_review_workspace)
            self.assertNotEqual(second_review_workspace, owner_workspace)
            self.assertEqual(second_source, "created_review_worktree")
            self.assertEqual(second_branch, dev_tip)
            self.assertEqual(second_base, "dev")
            self.assertEqual(_git(second_review_workspace, "branch", "--show-current").stdout.strip(), "")
            self.assertEqual((second_review_workspace / "README.md").read_text(encoding="utf-8"), "test\n")

            # The first (now branch-attached) review workspace is left
            # completely untouched -- not reset, not reclaimed.
            self.assertEqual(
                _git(first_review_workspace, "branch", "--show-current").stdout.strip(),
                task_metadata["execution_branch"],
            )
            self.assertEqual(_git(first_review_workspace, "rev-parse", "HEAD").stdout.strip(), dev_tip)

            # Owner concurrent WIP after the fact must not leak into the
            # reviewer's actual (second) workspace.
            (owner_workspace / "README.md").write_text("owner concurrent wip\n", encoding="utf-8")
            self.assertEqual((second_review_workspace / "README.md").read_text(encoding="utf-8"), "test\n")

            supervisor.attach_workspace_metadata(
                config, second_reviewer_request, second_review_workspace, second_branch, second_base, second_source,
            )
            self.assertIn(f"`{second_review_workspace}`", second_reviewer_request.message)
            self.assertIn("no branch is checked out here", second_reviewer_request.message)
            self.assertNotIn(str(owner_workspace.resolve()), second_reviewer_request.message)
            self.assertNotIn(task_metadata["execution_branch"], second_reviewer_request.message)

    def test_reviewer_pinned_candidate_unresolvable_preserves_identity(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 R3-N2 regression (4th rejection round).

        A task can pin a `candidate_sha` that this repository's object
        database cannot resolve yet (e.g. it exists only in a not-yet-fetched
        clone). Before this fix, `_reviewer_candidate_commit` silently fell
        through to the owner branch tip and reported *that* commit as the
        reviewed candidate -- exactly the "present lock silently substituted"
        failure mode this task's brief called out, and a direct contradiction
        of `watch_events.render_wakeup_message`'s locked-candidate guardrail
        text, which always names the task's actual `candidate_sha`.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            config = self._repo_config(root)

            owner_worktree = root / ".artifacts/worktrees/auto/gemini-iam-ses-002"
            _git(root, "worktree", "add", "-b", "gemini/iam-ses-002", str(owner_worktree), "dev")
            owner_tip = _git(owner_worktree, "rev-parse", "HEAD").stdout.strip()

            # A distinct, valid candidate commit exists only in a separate
            # clone -- never fetched into the supervisor's own repo, so it is
            # genuinely unresolvable there (ordinary same-repo handoffs, as
            # covered by test_reviewer_workspace_pins_candidate_sha_despite_owner_drift,
            # remain resolvable and unaffected by this case).
            remote = Path(tmpdir) / "remote-clone"
            _git(root, "clone", str(root), str(remote))
            _git(remote, "config", "user.email", "test@example.com")
            _git(remote, "config", "user.name", "Test User")
            (remote / "README.md").write_text("remote pinned candidate\n", encoding="utf-8")
            _git(remote, "add", "README.md")
            _git(remote, "commit", "-m", "candidate available remotely only")
            pinned = _git(remote, "rev-parse", "HEAD").stdout.strip()

            task_metadata = {
                "owner": "gemini",
                "reviewer": "codex2",
                "execution_branch": "gemini/iam-ses-002",
                "candidate_sha": pinned,
            }
            reviewer_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="review_ready_dispatch",
                metadata={"mode": "execution", "task": task_metadata},
            )
            reviewer_workspace, reviewer_branch, _base, reviewer_source = supervisor.ensure_execution_workspace(
                config, reviewer_request, supervisor.route_task("IAM-SES-002"),
            )

            # The locked candidate's identity must be preserved and reported
            # -- never silently replaced by the owner's resolvable branch tip.
            self.assertEqual(reviewer_branch, pinned)
            self.assertNotEqual(reviewer_branch, owner_tip)
            self.assertEqual(reviewer_source, "unresolvable_pinned_candidate")
            self.assertEqual(reviewer_workspace, root.resolve())

            supervisor.attach_workspace_metadata(
                config, reviewer_request, reviewer_workspace, reviewer_branch, None, reviewer_source,
            )
            self.assertIn(pinned, reviewer_request.message)
            self.assertNotIn(owner_tip, reviewer_request.message)

    def _start_review_dispatch(self, config: dict, task: dict) -> tuple:
        """Drive the real `start_worker_for_request` review dispatch path.

        Mocks only the external delivery adapter and the machine-truth/
        artifact-IO boundaries (`load_status`, `ensure_task_brief`) -- Git,
        workspace allocation, metadata rendering and dispatch decision logic
        all run unmocked, matching the reviewer's R4 verification boundary.
        """
        request = supervisor.DeliveryRequest(
            agent_id="codex2",
            provider="codex2",
            delivery_mode="codex",
            message="wake",
            task_id="IAM-SES-002",
            reason="review_ready_dispatch",
            metadata={"mode": "execution", "task": dict(task)},
        )
        full_task = dict(
            task,
            id="IAM-SES-002",
            status="review",
            reviewer="Codex2",
            candidate_generation="fixture-generation",
        )
        request.metadata["task"] = full_task
        state: dict = {}
        result = DeliveryResult(
            ok=True,
            adapter="test_sink",
            mode="codex",
            target="Codex2",
            auto_delivered=True,
            manual_confirmation_required=False,
            run_id="fixture-review-run",
        )
        adapter = mock.Mock()
        adapter.deliver.return_value = result
        with mock.patch.object(supervisor, "load_status", return_value={"tasks": [full_task]}), \
             mock.patch.object(supervisor, "ensure_task_brief", return_value=None), \
             mock.patch.object(supervisor, "build_adapter", return_value=adapter):
            started = supervisor.start_worker_for_request(
                config, state, {}, request, queue_event_id=None,
                attempt_count=1, event_id_for_log=None,
            )
        return started, adapter, request, state

    def test_unresolvable_pinned_candidate_stops_reviewer_dispatch(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 R4-N1 regression (5th rejection round).

        An `unresolvable_pinned_candidate` workspace result is a fallback to
        the mutable canonical workspace, not a safe review. Before this fix,
        `start_worker_for_request` accepted it anyway: the adapter was
        called and a "running" worker record was created in the canonical
        workspace despite `ensure_reviewer_review_workspace`'s own comment
        saying "fail this dispatch".
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            config = self._repo_config(root)

            owner = root / ".artifacts/worktrees/auto/gemini-iam-ses-002-successor-4"
            _git(root, "worktree", "add", "-b", "gemini/iam-ses-002-successor-4", str(owner), "dev")
            (owner / "README.md").write_text("owner wip\n", encoding="utf-8")
            owner_status_before = _git(owner, "status", "--porcelain").stdout

            remote = Path(tmpdir) / "remote-clone"
            _git(root, "clone", str(root), str(remote))
            _git(remote, "config", "user.email", "test@example.com")
            _git(remote, "config", "user.name", "Test User")
            (remote / "README.md").write_text("remote pinned candidate\n", encoding="utf-8")
            _git(remote, "add", "README.md")
            _git(remote, "commit", "-m", "candidate available remotely only")
            pinned = _git(remote, "rev-parse", "HEAD").stdout.strip()

            # Concurrent dirty state in the canonical root, which the fix
            # must never deliver a review into.
            (root / "README.md").write_text("canonical concurrent wip\n", encoding="utf-8")

            task = {
                "owner": "gemini",
                "reviewer": "codex2",
                "execution_branch": "gemini/iam-ses-002-successor-4",
                "candidate_sha": pinned,
            }
            started, adapter, request, state = self._start_review_dispatch(config, task)

            self.assertFalse(started[0], "unprovisionable review was accepted as a running worker")
            self.assertEqual(started[1], "reviewer_workspace_unavailable:unresolvable_pinned_candidate")
            adapter.deliver.assert_not_called()
            self.assertNotIn("fixture-review-run", state.get("workers", {}))
            self.assertEqual(request.metadata["workspace_source"], "unresolvable_pinned_candidate")
            self.assertEqual(owner_status_before, _git(owner, "status", "--porcelain").stdout)

    def test_worktree_add_failure_stops_reviewer_dispatch(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 R4-N1 regression (5th rejection round).

        A `fallback_canonical` workspace result from a failed
        `git worktree add` (e.g. a stale registration for a manually-removed
        fixture directory) must also stop the dispatch rather than deliver a
        review into the canonical workspace.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            config = self._repo_config(root)
            sha = _git(root, "rev-parse", "HEAD").stdout.strip()

            owner = root / ".artifacts/worktrees/auto/gemini-iam-ses-002-successor-4"
            _git(root, "worktree", "add", "-b", "gemini/iam-ses-002-successor-4", str(owner), "dev")
            (owner / "README.md").write_text("owner wip\n", encoding="utf-8")
            owner_status_before = _git(owner, "status", "--porcelain").stdout

            task = {
                "owner": "gemini",
                "reviewer": "codex2",
                "execution_branch": "gemini/iam-ses-002-successor-4",
                "candidate_sha": sha,
            }

            # Create a normal detached reviewer workspace once, then remove
            # only the disposable fixture directory while Git keeps the
            # worktree registration -- simulating partial cleanup. The next
            # `git worktree add` for the same commit fails for real, with no
            # Git mocking involved.
            first_request = supervisor.DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="IAM-SES-002",
                reason="review_ready_dispatch",
                metadata={"mode": "execution", "task": dict(task)},
            )
            first_workspace, _branch, _base, first_source = supervisor.ensure_execution_workspace(
                config, first_request, supervisor.route_task("IAM-SES-002"),
            )
            self.assertEqual(first_source, "created_review_worktree")
            shutil.rmtree(first_workspace)

            (root / "README.md").write_text("canonical concurrent wip\n", encoding="utf-8")

            started, adapter, request, state = self._start_review_dispatch(config, task)

            self.assertFalse(started[0], "failed isolated worktree was accepted as a running worker")
            self.assertEqual(started[1], "reviewer_workspace_unavailable:fallback_canonical")
            adapter.deliver.assert_not_called()
            self.assertNotIn("fixture-review-run", state.get("workers", {}))
            self.assertEqual(request.metadata["workspace_source"], "fallback_canonical")
            self.assertEqual(owner_status_before, _git(owner, "status", "--porcelain").stdout)

    def test_retry_after_workspace_drift_refreshes_stale_notice(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 R6-N1 regression (7th rejection round).

        `retry_due_workers` reconstructs the retried `DeliveryRequest` from a
        worker's `request_snapshot` (`request_for_worker` ->
        `request_from_snapshot`), which carries forward whatever
        `Supervisor-assigned workspace:` notice was rendered for the
        *original* dispatch. If that original reviewer workspace has since
        drifted (a branch got attached -- see R3-N1/R4-N1's drift scenario),
        `ensure_execution_workspace` safely reallocates a fresh, still-
        detached workspace on retry, but before this fix
        `attach_workspace_metadata` refused to overwrite the notice because
        the heading was already present in the reconstructed message --
        leaving the dispatched prompt naming the stale, now-branch-attached
        old path/workspace instead of the one the worker is actually placed
        in.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            config = self._repo_config(root)
            sha = _git(root, "rev-parse", "HEAD").stdout.strip()

            task = {
                "owner": "gemini",
                "reviewer": "codex2",
                "candidate_sha": sha,
            }
            started, _adapter, request, _state = self._start_review_dispatch(config, task)
            self.assertTrue(started[0], f"initial review dispatch was refused: {started[1]}")
            first_workspace = Path(request.metadata["workspace_root"])
            self.assertEqual(request.metadata["workspace_source"], "created_review_worktree")
            self.assertIn(f"`{first_workspace}`", request.message)
            self.assertIn("no branch is checked out here", request.message)

            # Drift: a branch gets attached to the still-clean, still-on-
            # candidate workspace after delivery (mirrors R3-N1's scenario),
            # making it unsafe to reuse on retry.
            _git(first_workspace, "checkout", "-b", "drift-branch")

            # Reconstruct the retry request through the exact production
            # mechanism `retry_due_workers` uses -- carries the stale,
            # already-rendered notice for `first_workspace` forward.
            snapshot = supervisor.request_snapshot(request)
            retry_request = supervisor.request_from_snapshot(snapshot)
            self.assertIn(f"`{first_workspace}`", retry_request.message)

            full_task = dict(request.metadata["task"])
            state2: dict = {}
            result = DeliveryResult(
                ok=True, adapter="test_sink", mode="codex", target="Codex2",
                auto_delivered=True, manual_confirmation_required=False,
                run_id="fixture-review-retry",
            )
            adapter2 = mock.Mock()
            adapter2.deliver.return_value = result
            with mock.patch.object(supervisor, "load_status", return_value={"tasks": [full_task]}), \
                 mock.patch.object(supervisor, "ensure_task_brief", return_value=None), \
                 mock.patch.object(supervisor, "build_adapter", return_value=adapter2):
                retried = supervisor.start_worker_for_request(
                    config, state2, {}, retry_request, queue_event_id=None,
                    attempt_count=2, event_id_for_log=None,
                )

            self.assertTrue(retried[0], f"retry after safe reallocation was refused: {retried[1]}")
            second_workspace = Path(retry_request.metadata["workspace_root"])
            self.assertNotEqual(second_workspace, first_workspace)
            self.assertEqual(retry_request.metadata["workspace_source"], "created_review_worktree")

            # The rendered message must reflect the NEW allocation, not the
            # stale one carried over from the reconstructed snapshot.
            self.assertIn(f"`{second_workspace}`", retry_request.message)
            self.assertNotIn(f"`{first_workspace}`", retry_request.message)
            self.assertEqual(retry_request.message.count("Supervisor-assigned workspace:"), 1)

    def _start_report_review_dispatch(self, config: dict, extra_task: dict | None = None) -> tuple:
        """Same production path as `_start_review_dispatch`, for a report task.

        `mutates_canonical=false`, `candidate_sha`/`candidate_branch`
        `not_applicable` -- the `not_applicable` sentinel from
        `candidate_required()` (bin/ai_status.py), not a Git ref.
        """
        task = {
            "owner": "gemini",
            "reviewer": "codex2",
            "task_class": "report",
            "mutates_canonical": False,
            "candidate_sha": "not_applicable",
            "candidate_branch": "not_applicable",
        }
        if extra_task:
            task.update(extra_task)
        return self._start_review_dispatch(config, task)

    def test_report_review_without_owner_ref_still_delivers(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 R5-N1 regression.

        A `mutates_canonical=false` report review has no Git candidate to
        isolate at all, so `ensure_reviewer_review_workspace` resolving no
        commit (no owner branch exists, none is expected) must not be
        treated as the R4-N1 provisioning failure. Before this fix, the R4
        gate refused delivery unconditionally on `fallback_canonical`,
        deferring these reviews with `waiting_capacity` forever since no
        owner Git ref will ever appear.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            config = self._repo_config(root)

            # No owner worktree/branch is created -- report reviews never
            # require one.
            started, adapter, request, state = self._start_report_review_dispatch(config)

            self.assertTrue(started[0], f"report review was refused: {started[1]}")
            adapter.deliver.assert_called_once()
            self.assertEqual(request.metadata["workspace_source"], "fallback_canonical")
            self.assertEqual(Path(request.metadata["workspace_root"]), root.resolve())
            self.assertIn("report/evidence review", request.message)

    def test_report_review_with_owner_branch_still_delivers(self) -> None:
        """SR-ORCH-REVIEW-WORKTREE-ISOLATION-20260923 R5-N1 positive control,
        and R6-N2 regression (7th rejection round).

        Same report task, but the owner happens to have a branch too (e.g.
        a mixed-role owner who also does implementation work elsewhere), so
        `ensure_reviewer_review_workspace` resolves it as an ordinary Git
        commit and provisions an isolated worktree rather than falling back.
        Delivery must still succeed either way -- this path was never
        subject to the R4 gate (it isn't `fallback_canonical` or
        `unresolvable_pinned_candidate`), so this is a control confirming
        the R5-N1 fix does not disturb it.

        Before the R6-N2 fix, `attach_workspace_metadata` selected its
        "no Git candidate to isolate" notice for *any*
        `task_is_noncanonical_report` task regardless of what workspace was
        actually assigned, so this genuinely-isolated worktree was falsely
        labelled "(canonical workspace; ...)" even though
        `workspace_root != canonical_root`.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            config = self._repo_config(root)

            owner = root / ".artifacts/worktrees/auto/gemini-iam-ses-002"
            _git(root, "worktree", "add", "-b", "gemini/iam-ses-002", str(owner), "dev")

            started, adapter, request, state = self._start_report_review_dispatch(
                config, {"execution_branch": "gemini/iam-ses-002"},
            )

            self.assertTrue(started[0], f"report review was refused: {started[1]}")
            adapter.deliver.assert_called_once()
            self.assertNotIn(
                request.metadata["workspace_source"],
                ("unresolvable_pinned_candidate", "fallback_canonical"),
            )
            self.assertNotEqual(Path(request.metadata["workspace_root"]), root.resolve())
            self.assertIn("isolated, detached review workspace", request.message)
            self.assertNotIn("canonical workspace; this is a report/evidence review", request.message)

    def test_vm_restriction_notice_present_on_every_reviewer_workspace_branch(self) -> None:
        """ORCH-ORPHAN-PR-LAND-20260924 F2 regression.

        The VM-runtime restriction (no `pnpm dev`/Playwright/Docker Compose
        servers) was moved into `attach_workspace_metadata` for #2059, but
        the #2114 rewrite of this function only threaded it into the
        owner-isolated and coordination-isolated branches. Every
        `is_reviewer` branch -- isolated detached, canonical fallback,
        unresolvable pinned candidate, and the noncanonical-report canonical
        branch -- silently dropped it, so a reviewer VM dispatch carried no
        restriction at all. Assert it on every branch directly through the
        production function, not just the two that already had coverage.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "repo"
            root.mkdir()
            self._init_repo(root)
            config = self._repo_config(root)
            canonical_root = root.resolve()
            isolated = root / ".artifacts/worktrees/auto/codex2-review"
            isolated.mkdir(parents=True)

            def notice_present(message: str) -> bool:
                return "VM restriction" in message and "pnpm exec playwright" in message

            # isolated, detached review workspace
            r1 = supervisor.DeliveryRequest(
                agent_id="codex2", provider="codex2", delivery_mode="codex",
                message="wake", task_id="T-1", reason="review_ready_dispatch",
                metadata={"mode": "execution"},
            )
            supervisor.attach_workspace_metadata(
                config, r1, isolated, "deadbeefcafe", "dev", "created_review_worktree",
            )
            self.assertTrue(notice_present(r1.message), "isolated reviewer workspace missing VM restriction")

            # canonical fallback (isolated review workspace could not be created)
            r2 = supervisor.DeliveryRequest(
                agent_id="codex2", provider="codex2", delivery_mode="codex",
                message="wake", task_id="T-2", reason="review_ready_dispatch",
                metadata={"mode": "execution"},
            )
            supervisor.attach_workspace_metadata(
                config, r2, canonical_root, "deadbeefcafe", "dev", "fallback_canonical",
            )
            self.assertTrue(notice_present(r2.message), "reviewer canonical fallback missing VM restriction")

            # unresolvable pinned candidate
            r3 = supervisor.DeliveryRequest(
                agent_id="codex2", provider="codex2", delivery_mode="codex",
                message="wake", task_id="T-3", reason="review_ready_dispatch",
                metadata={"mode": "execution"},
            )
            supervisor.attach_workspace_metadata(
                config, r3, canonical_root, "deadbeefcafe", "dev", "unresolvable_pinned_candidate",
            )
            self.assertTrue(notice_present(r3.message), "unresolvable pinned candidate missing VM restriction")

            # noncanonical report/evidence review, no Git candidate to isolate
            r4 = supervisor.DeliveryRequest(
                agent_id="codex2", provider="codex2", delivery_mode="codex",
                message="wake", task_id="T-4", reason="review_ready_dispatch",
                metadata={
                    "mode": "execution",
                    "task": {"task_class": "report", "mutates_canonical": False},
                },
            )
            supervisor.attach_workspace_metadata(
                config, r4, canonical_root, None, None, "fallback_canonical",
            )
            self.assertTrue(notice_present(r4.message), "report/evidence review missing VM restriction")


class RunOnceSupervisorStateTests(unittest.TestCase):
    def test_mode_occupancy_does_not_count_active_queue_event_as_pending(self) -> None:
        state = {
            "workers": {
                "run-1": {
                    "status": "running",
                    "queue_event_id": "evt-active",
                    "request_snapshot": {
                        "reason": "owned_ready_dispatch",
                        "metadata": {"mode": "execution"},
                    },
                }
            },
            "queue": {
                "events": {
                    "evt-active": {"status": "started", "mode": "execution", "run_id": "run-1"},
                    "evt-queued": {"status": "queued", "mode": "execution"},
                    "evt-pending": {"status": "manual_pending", "mode": "coordination"},
                }
            },
            "supervisor": {},
        }

        supervisor.update_supervisor_mode_metadata(
            state,
            focus_mode="execution",
            heartbeat_at="2026-05-18T00:00:00Z",
        )

        self.assertEqual(
            state["supervisor"]["mode_occupancy"]["execution"],
            {"running": 1, "pending": 0, "queued": 1},
        )
        self.assertEqual(
            state["supervisor"]["mode_occupancy"]["coordination"],
            {"running": 0, "pending": 1, "queued": 0},
        )

    def test_heartbeat_lag_seconds_reports_gap(self) -> None:
        lag = supervisor.heartbeat_lag_seconds(
            "2026-04-06T12:00:00Z",
            "2026-04-06T12:00:12Z",
        )

        self.assertEqual(lag, 12.0)

    def test_mark_supervisor_stopped_clears_pid_workers_and_chair_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            state_path = root / "state.json"
            event_queue_path = root / "event-queue.jsonl"
            activity_log_path = root / "activity-log.jsonl"
            status_path = root / "ai-status.json"
            approval_path = root / "approval-queue.json"
            state_path.write_text(
                json.dumps(
                    {
                        "queue": {
                            "events": {
                                "evt-worker": {"status": "started", "run_id": "run-worker"},
                                "evt-chair": {"status": "started", "run_id": "run-chair"},
                            }
                        },
                        "workers": {
                            "run-worker": {
                                "run_id": "run-worker",
                                "status": "running",
                                "pid": 4242,
                                "queue_event_id": "evt-worker",
                                "task_id": "TASK-1",
                                "provider": "codex",
                                "request_snapshot": {
                                    "reason": "owned_in_progress_dispatch",
                                    "metadata": {"mode": "execution"},
                                },
                            },
                        },
                        "chair_review": {
                            "active_review": {
                                "agent": "Gemini2",
                                "agent_id": "gemini2",
                                "reason": "provider_health_triage",
                                "queue_event_id": "evt-chair",
                            }
                        },
                        "supervisor": {
                            "pid": 4241,
                            "focus_mode": "execution",
                            "mode_status": "active",
                            "lifecycle": "running",
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            event_queue_path.write_text(
                "\n".join(
                    [
                        json.dumps({"event_id": "evt-worker"}),
                        json.dumps({"event_id": "evt-chair"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            activity_log_path.write_text("", encoding="utf-8")
            status_path.write_text('{"tasks":[]}\n', encoding="utf-8")
            approval_path.write_text('{"pending":[],"history":[]}\n', encoding="utf-8")
            config = {
                "paths": {
                    "state_file": str(state_path),
                    "event_queue": str(event_queue_path),
                    "activity_log": str(activity_log_path),
                    "status_file": str(status_path),
                    "approval_queue": str(approval_path),
                },
                "ready_dispatcher": {
                    "active_worker_statuses": ["running", "stalled", "waiting_approval", "manual_pending"]
                },
            }

            with mock.patch.object(supervisor, "terminate_worker_pids", return_value={4242: True}) as terminate:
                changed = supervisor.mark_supervisor_stopped(
                    config,
                    reason="signal:SIGTERM",
                    signum=15,
                    terminate_workers=True,
                )

            self.assertTrue(changed)
            # Workers are signalled in one overlapped sweep, not one serial
            # grace period each, so the stop stays inside systemd's budget.
            terminate.assert_called_once_with([4242])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIsNone(saved["supervisor"]["pid"])
            self.assertEqual(saved["supervisor"]["last_pid"], 4241)
            self.assertEqual(saved["supervisor"]["lifecycle"], "stopped")
            self.assertEqual(saved["supervisor"]["mode_status"], "stopped")
            self.assertEqual(saved["supervisor"]["stop_reason"], "signal:SIGTERM")
            self.assertEqual(saved["workers"]["run-worker"]["status"], "interrupted")
            self.assertIsNone(saved["workers"]["run-worker"]["pid"])
            self.assertEqual(saved["workers"]["run-worker"]["stopped_pid"], 4242)
            self.assertEqual(saved["queue"]["events"]["evt-worker"]["status"], "failed")
            self.assertIn("Supervisor stopped", saved["queue"]["events"]["evt-worker"]["error"])
            self.assertEqual(saved["queue"]["events"]["evt-chair"]["status"], "failed")
            self.assertIsNone(saved["chair_review"]["active_review"])
            self.assertEqual(saved["chair_review"]["interrupted_review"]["agent_id"], "gemini2")
            self.assertEqual(saved["chair_review"]["interrupted_review"]["reason"], "provider_health_triage")
            self.assertEqual(
                saved["chair_review"]["interrupted_review"]["interruption_reason"],
                "signal:SIGTERM",
            )
            self.assertEqual(saved["supervisor"]["mode_occupancy"]["execution"]["running"], 0)

    def test_signal_handler_raises_controlled_shutdown(self) -> None:
        with self.assertRaises(supervisor.SupervisorShutdown) as ctx:
            supervisor.raise_supervisor_shutdown(signal.SIGTERM, None)

        self.assertEqual(ctx.exception.signum, signal.SIGTERM)
        self.assertEqual(ctx.exception.reason, "signal:SIGTERM")

    def test_run_once_re_stamps_current_pid_after_watch_reload(self) -> None:
        config = {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
            },
            "supervisor": {},
            "watcher": {},
            "ready_dispatcher": {},
            "providers": {},
            "agents": {},
        }
        initial_state = {
            "queue": {"events": {}},
            "workers": {},
            "approvals": {},
            "supervisor": {
                "pid": 61209,
                "started_at": "2026-04-05T12:44:57Z",
                "last_heartbeat_at": "2026-04-06T04:17:26Z",
            },
        }
        saved_state: dict[str, object] = {}

        def capture_save(_config: dict[str, object], state: dict[str, object]) -> None:
            saved_state.clear()
            saved_state.update(state)

        with (
            mock.patch.object(supervisor, "write_supervisor_pid"),
            mock.patch.object(supervisor, "load_runtime_state", side_effect=[dict(initial_state), dict(initial_state)]),
            mock.patch.object(supervisor, "load_status", return_value={"tasks": [], "execution_mode": "supervisor_managed_execution"}),
            mock.patch.object(supervisor, "prune_stale_approvals", return_value=False),
            mock.patch.object(supervisor, "load_provider_report", return_value={}),
            mock.patch.object(supervisor, "run_scan", return_value=False),
            mock.patch.object(supervisor, "poll_workers", return_value=False),
            mock.patch.object(supervisor, "reconcile_queue_records", return_value=False),
            mock.patch.object(supervisor, "prune_event_queue", return_value=False),
            mock.patch.object(supervisor, "dispatch_ready_tasks", return_value=False),
            mock.patch.object(supervisor, "process_queue", return_value=False),
            mock.patch.object(supervisor, "sync_github_bus", return_value=False),
            mock.patch.object(supervisor, "trim_worker_history"),
            mock.patch.object(supervisor, "trim_seen_events"),
            mock.patch.object(supervisor, "save_runtime_state", side_effect=capture_save),
        ):
            supervisor.run_once(config, watch=True, replay=False)

        self.assertEqual(saved_state["supervisor"]["pid"], os.getpid())
        self.assertIsNotNone(saved_state["supervisor"]["last_heartbeat_at"])
        self.assertEqual(saved_state["supervisor"]["started_at"], saved_state["supervisor"]["last_heartbeat_at"])

    def test_run_once_can_skip_pid_file_management(self) -> None:
        config = {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
            },
            "supervisor": {},
            "watcher": {},
            "ready_dispatcher": {},
            "providers": {},
            "agents": {},
        }

        with (
            mock.patch.object(supervisor, "write_supervisor_pid") as write_pid,
            mock.patch.object(supervisor, "load_runtime_state", return_value={"queue": {"events": {}}, "workers": {}, "approvals": {}, "supervisor": {}}),
            mock.patch.object(supervisor, "load_status", return_value={"tasks": [], "execution_mode": "supervisor_managed_execution"}),
            mock.patch.object(supervisor, "prune_stale_approvals", return_value=False),
            mock.patch.object(supervisor, "load_provider_report", return_value={}),
            mock.patch.object(supervisor, "run_scan", return_value=False),
            mock.patch.object(supervisor, "poll_workers", return_value=False),
            mock.patch.object(supervisor, "reconcile_queue_records", return_value=False),
            mock.patch.object(supervisor, "prune_event_queue", return_value=False),
            mock.patch.object(supervisor, "dispatch_ready_tasks", return_value=False),
            mock.patch.object(supervisor, "process_queue", return_value=False),
            mock.patch.object(supervisor, "sync_github_bus", return_value=False),
            mock.patch.object(supervisor, "trim_worker_history"),
            mock.patch.object(supervisor, "trim_seen_events"),
            mock.patch.object(supervisor, "save_runtime_state"),
        ):
            supervisor.run_once(config, watch=False, replay=False, once=True, manage_pid_file=False)

        write_pid.assert_not_called()

    def test_main_once_skips_daemon_pid_management(self) -> None:
        args = mock.Mock(
            quiet=False,
            config="config.json",
            poll_interval=None,
            no_watch=False,
            replay=False,
            verbose=False,
            once=True,
        )

        with (
            mock.patch.object(supervisor, "parse_args", return_value=args),
            mock.patch.object(supervisor, "load_config", return_value={"supervisor": {"poll_interval_seconds": 2.0}}),
            mock.patch.object(supervisor, "terminate_older_supervisors") as terminate_old,
            mock.patch.object(supervisor.atexit, "register") as register_exit,
            mock.patch.object(supervisor, "write_supervisor_pid") as write_pid,
            mock.patch.object(supervisor, "run_once", return_value=False) as run_once,
        ):
            result = supervisor.main()

        self.assertEqual(result, 0)
        terminate_old.assert_not_called()
        register_exit.assert_not_called()
        write_pid.assert_not_called()
        run_once.assert_called_once()
        self.assertFalse(run_once.call_args.kwargs["manage_pid_file"])

    def test_safe_load_approval_state_filters_non_pending_entries(self) -> None:
        config: dict[str, object] = {}

        with mock.patch.object(
            supervisor,
            "load_approval_state",
            return_value={
                "pending": [
                    {"approval_id": "apr-1", "status": "pending"},
                    {"approval_id": "apr-2", "status": "denied"},
                ],
                "history": [{"approval_id": "apr-old", "status": "resolved"}],
            },
        ):
            state = supervisor.safe_load_approval_state(config)

        self.assertEqual(state["pending"], [{"approval_id": "apr-1", "status": "pending"}])
        self.assertEqual(state["history"], [{"approval_id": "apr-old", "status": "resolved"}])


class WorkerProcessActivityTests(unittest.TestCase):
    def test_parses_proc_stat_with_spaces_in_process_name(self) -> None:
        parsed = supervisor.parse_proc_stat_process_accounting(
            "123 (worker with spaces) R 7 0 0 0 0 0 0 0 0 0 11 13"
        )

        self.assertEqual(parsed, (7, 24))




SUPERVISOR_SCRIPT_REL = "tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py"


class SingleSupervisorGuardTests(unittest.TestCase):
    """The cwd these pass is the one the gate compares against.

    They passed `supervisor.REPO_ROOT` -- where the code lives -- while the
    gate compares proc_cwd against CANONICAL_ROOT, where machine truth lives.
    In the canonical checkout the two are the same directory, so the mistake
    is invisible exactly where anyone would look, which is how the identical
    confusion has now surfaced five separate times in this module.

    It is not invisible to the pre-merge gate. That gate checks a candidate out
    under tempfile.TemporaryDirectory and runs this suite there, so REPO_ROOT
    is /tmp/premerge-*/candidate while CANONICAL_ROOT stays the real checkout.
    The assertion below then reads False and dev goes red under a gate that
    GitHub CI, which runs from the canonical checkout, reports green -- the
    same shape as ORCH-PREMERGE-ENV-001, arrived at by a different road.
    """

    def test_supervisor_cmdline_matches_actual_python_process(self) -> None:
        repo_root = str(supervisor.CANONICAL_ROOT)

        self.assertTrue(
            supervisor.supervisor_cmdline_matches_current_script(
                ["/usr/bin/python3", "tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py", "--config", "config.json"],
                repo_root,
            )
        )

    def test_supervisor_cmdline_ignores_timeout_parent_wrapper(self) -> None:
        repo_root = str(supervisor.CANONICAL_ROOT)

        self.assertFalse(
            supervisor.supervisor_cmdline_matches_current_script(
                ["timeout", "15", "/usr/bin/python3", "tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py", "--verbose"],
                repo_root,
            )
        )

    def test_supervisor_cmdline_ignores_shell_launcher(self) -> None:
        repo_root = str(supervisor.CANONICAL_ROOT)

        self.assertFalse(
            supervisor.supervisor_cmdline_matches_current_script(
                ["/bin/bash", "-lc", "python3 tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py --verbose"],
                repo_root,
            )
        )

    def test_the_gate_holds_when_the_code_lives_outside_the_canonical_root(self) -> None:
        """Reproduces the pre-merge gate's layout without needing its checkout.

        REPO_ROOT moves with the code; CANONICAL_ROOT does not. Pinning the
        two apart here means this file fails in the canonical checkout the
        next time a cwd argument is taken from the wrong one, instead of only
        under a gate nobody reads the output of.
        """
        with mock.patch.object(supervisor, "REPO_ROOT", Path("/tmp/premerge-abc123/candidate")):
            self.assertTrue(
                supervisor.supervisor_cmdline_matches_current_script(
                    ["/usr/bin/python3", SUPERVISOR_SCRIPT_REL, "--config", "config.json"],
                    str(supervisor.CANONICAL_ROOT),
                )
            )
            self.assertFalse(
                supervisor.supervisor_cmdline_matches_current_script(
                    ["/usr/bin/python3", SUPERVISOR_SCRIPT_REL, "--config", "config.json"],
                    "/tmp/premerge-abc123/candidate",
                )
            )

    def test_terminate_older_supervisors_kills_only_older_matching_processes(self) -> None:
        config = {"activity_log": "/tmp/fake-log.jsonl"}
        killed: list[tuple[int, int]] = []
        alive = {101: True, 202: True, 404: True}

        def fake_kill(pid: int, sig: int) -> None:
            killed.append((pid, sig))
            if sig in {supervisor.signal.SIGTERM, supervisor.signal.SIGKILL}:
                alive[pid] = False

        with (
            mock.patch.object(supervisor, "iter_matching_supervisor_pids", return_value=[101, 202, 404]),
            mock.patch.object(supervisor, "pid_is_alive", side_effect=lambda pid: alive.get(pid, False)),
            mock.patch.object(supervisor.os, "getpid", return_value=202),
            mock.patch.object(supervisor.os, "kill", side_effect=fake_kill),
            mock.patch.object(supervisor.time, "sleep"),
            mock.patch.object(supervisor, "write_activity_log") as write_activity_log,
        ):
            supervisor.terminate_older_supervisors(config)

        self.assertEqual(killed, [(101, supervisor.signal.SIGTERM)])
        write_activity_log.assert_called_once()
        payload = write_activity_log.call_args.args[1]
        self.assertEqual(payload["type"], "supervisor_replaced")
        self.assertEqual(payload["old_pid"], 101)
        self.assertEqual(payload["new_pid"], 202)


class WorkerReassignmentTests(EvidenceOutputIsolation, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.config = {
            "worker_reassignment": {
                "enabled": True,
                "after_attempts": 2,
                "reassign_on_terminal_failure": True,
                "owner_fallbacks": {
                    "Gemini": ["Codex", "Claude", "Claude2"],
                },
                "reviewer_fallbacks": {
                    "Gemini": ["Codex", "Claude", "Claude2"],
                },
            },
            "agents": {
                "claude": {"display_name": "Claude"},
                "gemini": {"display_name": "Gemini"},
                "codex": {"display_name": "Codex"},
                "claude2": {"display_name": "Claude2"},
            },
        }

    def test_default_reassignment_fallbacks_do_not_reintroduce_retired_lanes(self) -> None:
        settings = supervisor.worker_reassignment_settings({})

        serialized = json.dumps(settings.get("owner_fallbacks", {})) + json.dumps(settings.get("reviewer_fallbacks", {}))
        self.assertNotIn("Qwen", serialized)
        self.assertNotIn("Grok", serialized)
        self.assertIn("Claude2", serialized)
        self.assertIn("Gemini2", serialized)

    def test_reassigns_review_task_to_new_reviewer_after_repeated_failure(self) -> None:
        worker = {
            "task_id": "P3-001",
            "agent_id": "gemini",
            "retry_count": 1,
            "run_id": "gemini-run-1",
        }
        status = {
            "tasks": [
                {
                    "id": "P3-001",
                    "status": "review",
                    "owner": "Claude",
                    "reviewer": "Gemini",
                }
            ]
        }

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "persist_task_reassignment", return_value=True) as persist,
            mock.patch.object(supervisor, "write_activity_log") as write_activity_log,
        ):
            reassigned_to = supervisor.maybe_reassign_task_after_worker_failure(
                self.config,
                worker,
                "status: 429",
            )

        self.assertEqual(reassigned_to, "Codex")
        persist.assert_called_once()
        kwargs = persist.call_args.kwargs
        self.assertEqual(kwargs["task_id"], "P3-001")
        self.assertEqual(kwargs["new_owner"], "Claude")
        self.assertEqual(kwargs["new_reviewer"], "Codex")
        self.assertEqual(kwargs["handoff_to"], "Codex")
        write_activity_log.assert_called_once()
        self.assertEqual(write_activity_log.call_args.args[1]["type"], "task_reassigned")

    def test_reassigns_owned_task_to_new_owner_after_repeated_failure(self) -> None:
        worker = {
            "task_id": "LP-003",
            "agent_id": "gemini",
            "retry_count": 1,
            "run_id": "gemini-run-2",
        }
        status = {
            "tasks": [
                {
                    "id": "LP-003",
                    "status": "in_progress",
                    "owner": "Gemini",
                    "reviewer": "Claude",
                }
            ]
        }

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "persist_task_reassignment", return_value=True) as persist,
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            reassigned_to = supervisor.maybe_reassign_task_after_worker_failure(
                self.config,
                worker,
                "status: 429",
            )

        self.assertEqual(reassigned_to, "Codex")
        kwargs = persist.call_args.kwargs
        self.assertEqual(kwargs["task_id"], "LP-003")
        self.assertEqual(kwargs["new_owner"], "Codex")
        self.assertEqual(kwargs["new_reviewer"], "Claude")

    def test_reassigns_owner_task_to_new_owner_after_repeated_failure(self) -> None:
        config = {
            **self.config,
            "worker_reassignment": {
                **self.config["worker_reassignment"],
                "owner_fallbacks": {
                    **self.config["worker_reassignment"]["owner_fallbacks"],
                    "Claude": ["Claude2", "Gemini", "Codex"],
                },
                "reviewer_fallbacks": {
                    **self.config["worker_reassignment"]["reviewer_fallbacks"],
                    "Claude": ["Claude2", "Gemini", "Codex"],
                },
            },
            "agents": {
                **self.config["agents"],
            },
        }
        worker = {
            "task_id": "RUN-001",
            "agent_id": "claude",
            "retry_count": 5,
            "run_id": "claude-run-9",
        }
        status = {
            "tasks": [
                {
                    "id": "RUN-001",
                    "status": "in_progress",
                    "owner": "Claude",
                    "reviewer": "Codex",
                }
            ]
        }

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "persist_task_reassignment", return_value=True) as persist,
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            reassigned_to = supervisor.maybe_reassign_task_after_worker_failure(
                config,
                worker,
                "You've hit your limit · resets 1pm (Asia/Taipei)",
                terminal=True,
            )

        self.assertEqual(reassigned_to, "Claude2")
        kwargs = persist.call_args.kwargs
        self.assertEqual(kwargs["task_id"], "RUN-001")
        self.assertEqual(kwargs["new_owner"], "Claude2")
        self.assertEqual(kwargs["new_reviewer"], "Codex")

    def test_reassign_skips_quota_paused_fallback_agent(self) -> None:
        config = {
            **self.config,
            "worker_reassignment": {
                **self.config["worker_reassignment"],
                "owner_fallbacks": {
                    **self.config["worker_reassignment"]["owner_fallbacks"],
                    "Claude": ["Claude2", "Gemini", "Codex"],
                },
                "reviewer_fallbacks": {
                    **self.config["worker_reassignment"]["reviewer_fallbacks"],
                    "Claude": ["Claude2", "Gemini", "Codex"],
                },
            },
            "agents": {
                **self.config["agents"],
                "claude2": {"display_name": "Claude2"},
            },
        }
        worker = {
            "task_id": "RUN-PAUSED",
            "agent_id": "claude",
            "retry_count": 5,
            "run_id": "claude-run-paused",
        }
        status = {
            "tasks": [
                {
                    "id": "RUN-PAUSED",
                    "status": "in_progress",
                    "owner": "Claude",
                    "reviewer": "Codex",
                }
            ]
        }
        state = {
            "provider_pauses": {
                "claude2": {
                    "schema": 3,
                    "scope": "lane",
                    "lane_id": "claude2",
                    "kind": "quota",
                    "reason": "provider quota exhausted",
                    "paused_at": "2026-04-16T00:00:00Z",
                    "resume_at": 9999999999,
                }
            }
        }

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "persist_task_reassignment", return_value=True) as persist,
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            reassigned_to = supervisor.maybe_reassign_task_after_worker_failure(
                config,
                worker,
                "You've hit your limit · resets 1pm (Asia/Taipei)",
                terminal=True,
                state=state,
            )

        self.assertEqual(reassigned_to, "Gemini")
        kwargs = persist.call_args.kwargs
        self.assertEqual(kwargs["task_id"], "RUN-PAUSED")
        self.assertEqual(kwargs["new_owner"], "Gemini")
        self.assertEqual(kwargs["new_reviewer"], "Codex")

    def test_retry_wrapper_passes_state_into_reassignment(self) -> None:
        config = {
            **self.config,
            "worker_retry": {
                "max_attempts": 0,
                "fallback_mode": "none",
            },
        }
        state = {"provider_pauses": {}}
        worker = {
            "run_id": "gemini-run-wrapper",
            "task_id": "WRAP-001",
            "provider": "gemini",
            "agent_id": "gemini",
            "retry_count": 0,
            "queue_event_id": "evt-wrap-1",
        }

        with (
            mock.patch.object(supervisor, "request_for_worker", return_value={"task_id": "WRAP-001"}),
            mock.patch.object(supervisor, "maybe_reassign_task_after_worker_failure", return_value="Codex") as maybe_reassign,
            mock.patch.object(supervisor, "finalize_queue_event_record"),
        ):
            handled, changed = supervisor.maybe_trigger_retry_or_fallback(
                config,
                state,
                {},
                worker,
                "status: 429",
            )

        self.assertTrue(handled)
        self.assertTrue(changed)
        self.assertEqual(worker["status"], "reassigned")
        self.assertEqual(worker["reassigned_to"], "Codex")
        self.assertIs(maybe_reassign.call_args.kwargs["state"], state)

    def test_capacity_retry_respects_backoff_without_pausing_lane_early(self) -> None:
        """Verify that capacity errors under the max_attempts threshold only backoff the specific task, keeping the lane open."""
        config = {
            **self.config,
            "agents": {
                **self.config["agents"],
                "gemini2": {"display_name": "Gemini2", "provider": "gemini2"},
            },
            "worker_retry": {
                "max_attempts": 1,
                "backoff_schedule_seconds": [60],
                "jitter_seconds": 0,
                "fallback_mode": "none",
                "transient_error_patterns": ["429", "resource_exhausted", "no capacity available"],
            },
        }
        state = {}
        worker = {
            "run_id": "gemini2-run-capacity",
            "task_id": "CAP-001",
            "provider": "gemini2",
            "agent_id": "gemini2",
            "retry_count": 0,
            "queue_event_id": "evt-capacity-1",
            "log_path": "/tmp/gemini2-run-capacity.log",
        }

        with (
            mock.patch.object(supervisor, "request_for_worker", return_value={"task_id": "CAP-001"}),
            mock.patch.object(supervisor, "maybe_reassign_task_after_worker_failure", return_value=None),
            mock.patch.object(supervisor, "record_worker_evidence", return_value=".orchestrator/evidence/capacity.json"),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            handled, changed = supervisor.maybe_trigger_retry_or_fallback(
                config,
                state,
                {"providers": {"gemini2": {"auth_ready": True}}},
                worker,
                "status: 429 RESOURCE_EXHAUSTED No capacity available for model gemini-2.5-flash",
            )

        self.assertTrue(handled)
        self.assertTrue(changed)
        self.assertEqual(worker["status"], "retry_backoff")
        self.assertNotIn("gemini2", state.get("provider_pauses", {}))
        self.assertFalse(
            supervisor.is_agent_dispatch_paused(
                config,
                state,
                "gemini2",
                provider_report={"providers": {"gemini2": {"auth_ready": True}}},
            )
        )

    def test_live_capacity_failure_terminates_and_pauses_exact_lane(self) -> None:
        config = {
            "agents": {
                "gemini2": {"display_name": "Gemini2", "provider": "gemini2"},
            },
            "worker_retry": {
                "max_attempts": 1,
                "backoff_schedule_seconds": [60],
                "jitter_seconds": 0,
                "fallback_mode": "none",
                "transient_error_patterns": ["429", "resource_exhausted", "no capacity available"],
            },
            "ready_dispatch": {
                "active_worker_statuses": ["running", "retry_backoff", "stalled", "waiting_approval", "manual_pending"],
            },
        }
        state = {
            "queue": {"events": {"evt-live-capacity": {"status": "started"}}},
            "workers": {
                "gemini2-live-capacity": {
                    "run_id": "gemini2-live-capacity",
                    "provider": "gemini2",
                    "agent_id": "gemini2",
                    "task_id": None,
                    "pid": 4242,
                    "status": "running",
                    "mode": "coordination",
                    "request_snapshot": {"reason": "chair_review:reassignment_triage", "metadata": {"mode": "coordination"}},
                    "queue_event_id": "evt-live-capacity",
                    "last_event_at": "2026-04-30T13:33:00Z",
                    "retry_count": 0,
                }
            },
        }

        with (
            mock.patch.object(supervisor, "load_approval_state", return_value={"pending": [], "history": []}),
            mock.patch.object(supervisor, "load_status", return_value={"tasks": []}),
            mock.patch.object(supervisor, "load_provider_report", return_value={"providers": {"gemini2": {"auth_ready": True}}}),
            mock.patch.object(supervisor, "retry_due_workers", return_value=False),
            mock.patch.object(supervisor, "update_from_log"),
            mock.patch.object(supervisor, "pid_is_alive", return_value=True),
            mock.patch.object(
                supervisor,
                "detect_worker_failure_signal",
                return_value=supervisor.WorkerFailureSignal(
                    "status: 429 RESOURCE_EXHAUSTED No capacity available for model gemini-2.5-pro",
                    source="raw_process_line",
                    provider_pause_authorized=True,
                ),
            ),
            mock.patch.object(supervisor, "terminate_worker_pid", return_value=True) as terminate,
            mock.patch.object(supervisor, "request_for_worker", return_value={"task_id": None}),
            mock.patch.object(supervisor, "maybe_reassign_task_after_worker_failure", return_value=None),
            mock.patch.object(supervisor, "record_worker_evidence", return_value=".orchestrator/evidence/live-capacity.json"),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            changed = supervisor.poll_workers(config, state)

        self.assertTrue(changed)
        terminate.assert_called_once_with(4242)
        worker = state["workers"]["gemini2-live-capacity"]
        self.assertEqual(worker["status"], "failed")
        self.assertEqual(state["queue"]["events"]["evt-live-capacity"]["status"], "failed")
        self.assertEqual(state["provider_pauses"]["gemini2"]["kind"], "capacity")

    def test_live_coordination_log_excerpt_does_not_pause_provider(self) -> None:
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False)
        handle.write(
            "\n".join(
                [
                    "exec",
                    '/bin/bash -lc "cat .orchestrator/logs/old-worker.log" in /repo',
                    " succeeded in 0ms:",
                    "Failed to authenticate. API Error: 401 Invalid authentication credentials",
                    "",
                    "tokens used",
                    "Reviewed archived auth failures; no live auth error happened in this worker.",
                ]
            )
            + "\n"
        )
        handle.flush()
        handle.close()
        self.addCleanup(Path(handle.name).unlink, missing_ok=True)
        config = {
            "agents": {
                "codex2": {"display_name": "Codex2", "provider": "codex2"},
            },
            "ready_dispatch": {
                "active_worker_statuses": ["running", "retry_backoff", "stalled", "waiting_approval", "manual_pending"],
            },
        }
        state = {
            "queue": {"events": {"evt-chair": {"status": "started"}}},
            "workers": {
                "codex2-chair": {
                    "run_id": "codex2-chair",
                    "provider": "codex2",
                    "agent_id": "codex2",
                    "task_id": None,
                    "pid": 4243,
                    "status": "running",
                    "mode": "coordination",
                    "request_snapshot": {"reason": "chair_review:provider_health_triage", "metadata": {"mode": "coordination"}},
                    "queue_event_id": "evt-chair",
                    "last_event_at": "2999-01-01T00:00:00Z",
                    "retry_count": 0,
                    "log_path": handle.name,
                }
            },
        }

        with (
            mock.patch.object(supervisor, "load_approval_state", return_value={"pending": [], "history": []}),
            mock.patch.object(supervisor, "load_status", return_value={"tasks": []}),
            mock.patch.object(supervisor, "load_provider_report", return_value={"providers": {"codex2": {"auth_ready": True}}}),
            mock.patch.object(supervisor, "retry_due_workers", return_value=False),
            mock.patch.object(supervisor, "update_from_log"),
            mock.patch.object(supervisor, "pid_is_alive", return_value=True),
            mock.patch.object(supervisor, "terminate_worker_pid", return_value=True) as terminate,
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            supervisor.poll_workers(config, state)

        terminate.assert_not_called()
        self.assertNotIn("provider_pauses", state)
        self.assertEqual(state["workers"]["codex2-chair"]["status"], "running")

    def test_finalize_terminal_wrapper_passes_state_into_reassignment(self) -> None:
        config = dict(self.config)
        state = {"provider_pauses": {}}
        worker = {
            "run_id": "claude-run-wrapper",
            "task_id": "WRAP-002",
            "provider": "claude",
            "agent_id": "claude",
            "queue_event_id": "evt-wrap-2",
        }

        with (
            mock.patch.object(supervisor, "maybe_reassign_task_after_worker_failure", return_value="Grok") as maybe_reassign,
            mock.patch.object(supervisor, "finalize_queue_event_record"),
        ):
            handled = supervisor.finalize_terminal_worker_outcome(
                config,
                state,
                worker,
                "You've hit your limit",
            )

        self.assertTrue(handled)
        self.assertEqual(worker["status"], "reassigned")
        self.assertEqual(worker["reassigned_to"], "Grok")
        self.assertIs(maybe_reassign.call_args.kwargs["state"], state)




class WorkerTreeGuardSettingsTests(unittest.TestCase):
    def test_defaults_off_with_canonical_blocking_globs(self) -> None:
        settings = worker_tree_guard_settings({})
        self.assertFalse(settings["enabled"])
        self.assertFalse(settings["log_only"])
        # All fragile surfaces from branch-strategy.md §11.1.
        for needed in [
            "tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py",
            "tools/development-orchestrator/control_plane/**",
            "tools/development-orchestrator/skills/**",
            "tools/development-orchestrator/templates/*",
            ".orchestrator/config*.json",
            "tools/development-orchestrator/branch_routing.py",
            "docs/ops/branch-strategy.md",
            ".github/workflows/**",
            ".husky/**",
        ]:
            self.assertIn(needed, settings["blocking_globs"])

    def test_override_overrides_globs_completely(self) -> None:
        config = {
            "branch_strategy": {
                "worker_tree_guard": {
                    "enabled": True,
                    "blocking_globs": ["my-special-file.txt"],
                }
            }
        }
        settings = worker_tree_guard_settings(config)
        self.assertTrue(settings["enabled"])
        self.assertEqual(settings["blocking_globs"], ["my-special-file.txt"])

    def test_empty_globs_list_falls_back_to_defaults(self) -> None:
        config = {"branch_strategy": {"worker_tree_guard": {"blocking_globs": []}}}
        settings = worker_tree_guard_settings(config)
        self.assertIn("tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py", settings["blocking_globs"])


class WorkerTreeGuardMatchingTests(unittest.TestCase):
    GLOBS = [
        "tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py",
        "tools/development-orchestrator/skills/**",
        "tools/development-orchestrator/templates/*",
        ".orchestrator/config*.json",
        "docs/**",
        ".husky/**",
    ]

    def test_exact_file_matches(self) -> None:
        self.assertEqual(
            _worker_tree_guard_matches("tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py", self.GLOBS),
            "tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py",
        )

    def test_double_star_matches_direct_child(self) -> None:
        self.assertEqual(
            _worker_tree_guard_matches("tools/development-orchestrator/skills/task-closeout.md", self.GLOBS),
            "tools/development-orchestrator/skills/**",
        )

    def test_double_star_matches_nested_child(self) -> None:
        self.assertEqual(
            _worker_tree_guard_matches("docs/ops/branch-strategy.md", self.GLOBS),
            "docs/**",
        )

    def test_single_star_matches_one_level_only(self) -> None:
        self.assertEqual(
            _worker_tree_guard_matches("tools/development-orchestrator/templates/wakeup.txt", self.GLOBS),
            "tools/development-orchestrator/templates/*",
        )

    def test_runtime_state_files_do_not_match(self) -> None:
        for path in ["ai-status.json", "current-work.md", "tools/development-orchestrator/dashboard/index.html"]:
            with self.subTest(path=path):
                # docs-site is outside the docs/** blocking pattern when
                # treated as a separate top-level directory.
                self.assertIsNone(
                    _worker_tree_guard_matches(path, self.GLOBS)
                )

    def test_unrelated_paths_do_not_match(self) -> None:
        self.assertIsNone(
            _worker_tree_guard_matches("apps/driver/src/index.tsx", self.GLOBS)
        )


class CheckWorkerTreeGuardTests(unittest.TestCase):
    def _enabled_config(self, log_only: bool = False) -> dict:
        return {
            "branch_strategy": {
                "worker_tree_guard": {
                    "enabled": True,
                    "log_only": log_only,
                    "blocking_globs": [
                        "tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py",
                        "tools/development-orchestrator/skills/**",
                        "docs/**",
                    ],
                }
            }
        }

    def _porcelain(self, paths: list[str]) -> mock.MagicMock:
        proc = mock.MagicMock()
        proc.returncode = 0
        proc.stdout = "\n".join(f" M {p}" for p in paths)
        proc.stderr = ""
        return proc

    def test_disabled_returns_none(self) -> None:
        result = supervisor.check_worker_tree_guard({}, reason="owned_in_progress_dispatch")
        self.assertIsNone(result)

    def test_dirty_fragile_surface_returns_block_payload(self) -> None:
        with mock.patch.object(
            supervisor.subprocess, "run", return_value=self._porcelain(["tools/development-orchestrator/skills/foo.md"])
        ):
            result = supervisor.check_worker_tree_guard(
                self._enabled_config(), reason="owned_in_progress_dispatch"
            )
        self.assertIsNotNone(result)
        self.assertEqual(result["dirty_paths"], ["tools/development-orchestrator/skills/foo.md"])
        self.assertIn("tools/development-orchestrator/skills/**", result["matched_globs"])
        self.assertFalse(result["log_only"])

    def test_dirty_only_runtime_state_returns_none(self) -> None:
        with mock.patch.object(
            supervisor.subprocess,
            "run",
            return_value=self._porcelain(["ai-status.json", "current-work.md"]),
        ):
            result = supervisor.check_worker_tree_guard(
                self._enabled_config(), reason="owned_in_progress_dispatch"
            )
        self.assertIsNone(result)

    def test_log_only_mode_carries_flag_through(self) -> None:
        with mock.patch.object(
            supervisor.subprocess,
            "run",
            return_value=self._porcelain(["tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py"]),
        ):
            result = supervisor.check_worker_tree_guard(
                self._enabled_config(log_only=True), reason="owned_in_progress_dispatch"
            )
        self.assertIsNotNone(result)
        self.assertTrue(result["log_only"])

    def test_git_command_failure_fails_open(self) -> None:
        proc = mock.MagicMock()
        proc.returncode = 128
        proc.stdout = ""
        proc.stderr = "fatal: not a git repository"
        with mock.patch.object(supervisor.subprocess, "run", return_value=proc):
            result = supervisor.check_worker_tree_guard(
                self._enabled_config(), reason="owned_in_progress_dispatch"
            )
        self.assertIsNone(result, "guard must not block on its own diagnostic failure")

    def test_rename_porcelain_format_takes_new_path(self) -> None:
        proc = mock.MagicMock()
        proc.returncode = 0
        proc.stdout = "R  old/path.md -> tools/development-orchestrator/skills/renamed.md"
        proc.stderr = ""
        with mock.patch.object(supervisor.subprocess, "run", return_value=proc):
            result = supervisor.check_worker_tree_guard(
                self._enabled_config(), reason="owned_in_progress_dispatch"
            )
        self.assertIsNotNone(result)
        self.assertEqual(result["dirty_paths"], ["tools/development-orchestrator/skills/renamed.md"])




class CandidateDriftDispatchTests(unittest.TestCase):
    """PR #24 的兩版。只替換 GitHub、佇列輸出及日誌，保留同步與派工判斷。"""

    def setUp(self):
        import github_bus
        self.bus = github_bus
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = "ajoe734/travel-ai-platform"
        self.config = {
            "paths": {"github_bus_state": str(root / "bus.json"), "status_file": str(root / "board.json")},
            "github_bus": {"enabled": True, "repo": self.repo, "default_branch": "dev",
                           "poll_interval_seconds": 0, "auto_merge": {"enabled": True},
                           "reviewers": {"Claude": ["trusted"]}},
            "agents": {"codex": {"id": "codex", "display_name": "Codex", "provider": "codex"}},
        }
        self.old = "ff117ffffc38f431fe1b0b7f8daa52b173d81a2b"
        self.head = "5212b3728296a516634e14ceba3a246f75242afb"
        self.task = {
            "id": "FV1-REUSE", "owner": "Codex", "reviewer": "Claude", "status": "integrating",
            "candidate_sha": self.old, "candidate_branch": "codex/fv1-reuse", "candidate_generation": "g1",
            "reviewed_sha": self.old, "ci_sha": self.old, "ci_status": "success",
            "pr_url": f"https://github.com/{self.repo}/pull/24", "mutates_canonical": True,
            "write_scopes": ["docs/verification/oss/FV1-REUSE.md"],
        }
        self.task["candidate_review_handoff"] = {k: self.task[k] for k in (
            "owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation")}
        self.obs = {"state": "OPEN", "isDraft": False, "isCrossRepository": False, "baseRefName": "dev",
                    "url": self.task["pr_url"], "headRefName": self.task["candidate_branch"], "headRefOid": self.head}
        self.message = "ci: 核對 OSS 清冊與追蹤程式的一致性\n\nLLM-Agent: codex\nTask-ID: OSS-02\nReviewer: pending"
        self.state = {"workers": {}, "queue": {"events": {}}}
        self.queue = self.enterContext(mock.patch.object(supervisor, "queue_delivery_event", return_value=True))
        self.enterContext(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        self.enterContext(mock.patch.object(github_bus, "write_activity_log"))
        self.enterContext(mock.patch.object(github_bus, "gh_json", side_effect=self.github))
        self.transaction = self.enterContext(mock.patch.object(github_bus, "run_ai_status"))

    def github(self, args):
        if args[:2] == ["pr", "view"]:
            return self.obs
        if args == ["api", f"repos/{self.repo}/compare/{self.old}...{self.head}"]:
            return {"status": "ahead", "base_commit": {"sha": self.old}, "total_commits": 1,
                    "commits": [{"sha": self.head, "commit": {"message": self.message}}],
                    "files": [{"filename": path} for path in (
                        ".github/pull_request_template.md", ".github/workflows/repository-validation.yml",
                        "docs/verification/oss/FV1-REUSE.md", "tests/full_v1/inventory/test_inventory.py")]}
        if "/reviews?" in args[-1]:
            return getattr(self, "reviews", [])
        if args[0] == "api" and "/actions/runs?" in args[1]:
            return [{"workflow_runs": self.obs.get("workflowRuns", [])}]
        self.fail(args)

    def tick(self):
        board = {"tasks": [self.task]}
        Path(self.config["paths"]["status_file"]).write_text(json.dumps(board))
        self.bus.sync_github_bus(self.config, self.state)
        self.assertIsNone(self.bus.load_bus_state(self.config)["last_error"])
        supervisor.dispatch_ready_tasks(self.config, self.state, provider_report={"healthy": True})

    def test_cross_task_owner_once(self):
        # #24 交接給 Claude 後改派 Antigravity2，原 owner 與候選代次未變。
        self.task["reviewer"] = "Antigravity2"
        self.task.pop("mutates_canonical")
        original = copy.deepcopy(self.task)
        self.tick()
        self.state = json.loads(json.dumps(self.state))
        self.tick()
        self.queue.assert_called_once()
        event = self.queue.call_args.args[1]
        self.assertEqual((event["target_agent"], event["reason"]), ("Codex", "owned_in_progress_dispatch"))
        self.assertEqual(event["task"]["write_scopes"], original["write_scopes"])
        self.assertEqual(self.bus.load_status(self.config)["tasks"], [original])
        self.transaction.assert_not_called()

    def test_delivery_replay_after_restart_and_seen_cache_rotation(self):
        self.tick()
        raw = self.queue.call_args.args[1]
        event = dict(raw, event_id="resume-24", event_key=raw["key"], target_agent="codex",
                     target_display_name="Codex", message="核實原候選", context_files=["AGENTS.md"],
                     metadata={"task": raw["task"], "mode": "execution"})
        workspace = Path(self.config["paths"]["status_file"]).parent / "isolated"
        adapter = mock.Mock()
        adapter.deliver.return_value = DeliveryResult(
            ok=True, adapter="test_sink", mode="codex", target="Codex", auto_delivered=True,
            manual_confirmation_required=False, run_id="verification-run")
        with (mock.patch.object(supervisor, "load_event_queue", return_value=[event]),
              mock.patch.object(supervisor, "ensure_task_brief"),
              mock.patch.object(supervisor, "ensure_execution_workspace",
                                return_value=(workspace, self.task["candidate_branch"], "dev", "existing_worktree")),
              mock.patch.object(supervisor, "write_activity_log"),
              mock.patch.object(supervisor, "build_adapter", return_value=adapter)):
            supervisor.process_queue(self.config, self.state, {})
            self.state = json.loads(json.dumps(self.state))
            supervisor.process_queue(self.config, self.state, {})
            adapter.deliver.assert_called_once()
            request = adapter.deliver.call_args.args[0]
            self.assertIn(self.head, request.message)
            self.assertEqual(request.metadata["dispatch_role"], "owner")
        self.state["workers"].clear()
        self.state["seen_event_keys"].clear()
        self.tick()
        self.queue.assert_called_once()

    def test_receipt_on_disk_blocks_only_the_same_generation_and_head(self):
        root = Path(self.config["paths"]["status_file"]).parent
        self.config["paths"].update(state_file=str(root / "state.json"), event_queue=str(root / "events.jsonl"))

        def reload():
            supervisor.save_runtime_state(self.config, self.state)
            self.state = supervisor.load_runtime_state(self.config)
            # Leave the receipt as the only thing that can remember the delivery.
            self.state["workers"].clear()
            self.state["seen_event_keys"].clear()

        def deliver():
            raw = self.queue.call_args.args[1]
            event = dict(raw, event_id=raw["key"], event_key=raw["key"], target_agent="codex",
                         target_display_name="Codex", message="核實原候選", context_files=["AGENTS.md"],
                         metadata={"task": raw["task"], "mode": "execution"})
            adapter = mock.Mock()
            adapter.deliver.return_value = DeliveryResult(
                ok=True, adapter="test_sink", mode="codex", target="Codex", auto_delivered=True,
                manual_confirmation_required=False, run_id="run-" + raw["key"][-8:])
            with (mock.patch.object(supervisor, "load_event_queue", return_value=[event]),
                  mock.patch.object(supervisor, "ensure_task_brief"),
                  mock.patch.object(supervisor, "ensure_execution_workspace", return_value=(
                      root / "isolated", self.task["candidate_branch"], "dev", "existing_worktree")),
                  mock.patch.object(supervisor, "write_activity_log"),
                  mock.patch.object(supervisor, "build_adapter", return_value=adapter)):
                supervisor.process_queue(self.config, self.state, {})
            adapter.deliver.assert_called_once()

        def new_head():
            self.head = self.obs["headRefOid"] = "c" * 40

        def new_generation():
            self.task["candidate_generation"] = "g2"
            self.task["candidate_review_handoff"]["candidate_generation"] = "g2"

        for sent, change in enumerate((lambda: None, new_head, new_generation), start=1):
            with self.subTest(sent=sent):
                change()
                self.tick()
                self.assertEqual(self.queue.call_count, sent)
                deliver()
                for _ in range(4):
                    reload()
                    self.tick()
                self.assertEqual(self.queue.call_count, sent)
        receipt = self.state["ready_dispatcher"]["owner_verifications"][self.task["id"]]
        self.assertEqual((receipt["generation"], len(receipt["keys"])), ("g2", 1))

    def test_native_rehandoff_requires_fresh_review_and_ci(self):
        from test_ai_status import ai_status
        self.tick()
        self.queue.assert_called_once()
        board = {"tasks": [self.task], "handoffs": [], "blockers": []}
        key = self.task["id"]
        branch, url = self.task["candidate_branch"], self.task["pr_url"]
        # 用根提交而非 HEAD。工作分支若有 Claude 的提交，獨審檢查會正確拒絕 Claude 簽核，與本案例無關。
        new = subprocess.check_output(["git", "rev-list", "--max-parents=0", "-1", "HEAD"], text=True).strip()
        with mock.patch.object(ai_status, "append_log"), mock.patch.dict(os.environ, {
                "AI_NAME": "Codex", "CANDIDATE_SHA": new, "CANDIDATE_BRANCH": branch, "PR_URL": url
        }, clear=True):
            ai_status.command_progress(board, [key, "確認需重新交接"])
            self.assertEqual(self.task["status"], "in_progress")
            ai_status.command_handoff(board, [key, "Claude", "請獨審新版"])
            self.assertEqual(self.task["status"], "review")
            self.assertNotEqual(self.task["candidate_generation"], "g1")
            self.assertFalse({"reviewed_sha", "ci_sha", "ci_status"} & self.task.keys())
            os.environ.update(AI_NAME="Claude", REVIEWED_SHA=self.old)
            with self.assertRaisesRegex(SystemExit, "REVIEWED_SHA"):
                ai_status.command_approve(board, [key, "舊版"])
            os.environ["REVIEWED_SHA"] = new
            ai_status.command_approve(board, [key, "新版獨審"])
            self.assertEqual(self.task["status"], "integrating")
            os.environ.update(AI_NAME="Supervisor", CANDIDATE_HEAD_SHA=new, MERGE_SHA="b" * 40)
            with self.assertRaisesRegex(SystemExit, "successful CI"):
                ai_status.command_reconcile_candidate(board, [key])
            del os.environ["MERGE_SHA"]
            os.environ["CANDIDATE_CI_STATUS"] = "success"
            ai_status.command_reconcile_candidate(board, [key])
            self.assertEqual((self.task["ci_sha"], self.task["reviewed_sha"]), (new, new))

    def test_wip_requires_matching_reviewer_request(self):
        self.message = "wip(FV1-REUSE): anchor\n\nTask-ID: FV1-REUSE"
        self.reviews = [
            {"id": 1, "user": {"login": "untrusted"}, "commit_id": self.head,
             "state": "COMMENTED", "body": "/resume Codex"},
            {"id": 2, "user": {"login": "trusted"}, "commit_id": self.head,
             "state": "APPROVED"},
            {"id": 3, "user": {"login": "trusted"}, "commit_id": "a" * 40,
             "state": "COMMENTED", "body": "/resume Codex"},
        ]
        self.tick()
        self.tick()
        self.queue.assert_not_called()
        self.transaction.assert_not_called()
        self.reviews.append({"id": 4, "user": {"login": "trusted"}, "commit_id": self.head,
                             "state": "COMMENTED", "body": "/resume Codex"})
        self.tick()
        self.tick()
        self.queue.assert_called_once()
        self.transaction.assert_not_called()

    def test_unverified_source_never_dispatches(self):
        for field, value in (("headRefName", "other"), ("isCrossRepository", True),
                             ("isCrossRepository", None), ("isDraft", True), ("state", "CLOSED"),
                             ("baseRefName", "main"), ("url", "https://github.com/o/r/pull/24"),
                             ("headRefOid", "unknown")):
            with self.subTest(field=field), mock.patch.dict(self.obs, {field: value}):
                self.tick()
                self.queue.assert_not_called()
                self.transaction.assert_not_called()

    def test_incomplete_compare_and_invalid_handoff_do_not_dispatch(self):
        for change in ({"candidate_review_handoff": None}, {"candidate_generation": "stale"},
                       {"reviewed_sha": self.head}, {"owner": "Claude"}, {"merge_sha": self.old}):
            with self.subTest(change=change), mock.patch.dict(self.task, change):
                self.tick()
                self.queue.assert_not_called()
        for change in ({"status": "diverged"}, {"total_commits": 2}, {"base_commit": {"sha": self.head}},
                       {"commits": []}):
            def incomplete(args):
                result = self.github(args)
                return {**result, **change} if "/compare/" in args[-1] else result

            with self.subTest(change=change), mock.patch.object(self.bus, "gh_json", side_effect=incomplete):
                self.tick()
                self.queue.assert_not_called()
        self.transaction.assert_not_called()

    def test_pauses_leases_and_pending_decisions(self):
        task_id = self.task["id"]
        for held in ({"dispatch_pauses": [{"task_id": task_id}]},
                     {"workers": {"lease": {"status": "suspended_approval", "agent_id": "claude", "task_id": task_id}}},
                     {"workers": {"lease": {"status": "running", "agent_id": "codex", "task_id": task_id}}},
                     {"failure_streaks": {supervisor.failure_streak_key(task_id, "owner"):
                                          {"agent": "Codex", "awaiting_chair": True}}}):
            with self.subTest(held=held), mock.patch.dict(self.state, held):
                self.tick()
                self.queue.assert_not_called()
        with mock.patch.object(supervisor, "load_event_queue", return_value=[
                {"task_id": task_id, "target_agent": "claude", "event_id": "other"}]):
            self.tick()
            self.queue.assert_not_called()
        approvals = Path(self.config["paths"]["status_file"]).with_name("approvals.json")
        self.config["paths"]["approval_queue"] = str(approvals)
        approvals.write_text(json.dumps({"pending": [{"task_id": task_id, "status": "pending"}]}))
        self.tick()
        self.queue.assert_not_called()
        approvals.unlink()
        self.tick()
        self.queue.assert_called_once()

    def test_restored_head_expires_queued_work_and_resumes_merge(self):
        self.tick()
        raw = self.queue.call_args.args[1]
        event = dict(raw, metadata={"task": raw["task"]}, target_display_name="Codex", event_key=raw["key"])
        tasks = {self.task["id"]: self.task}
        self.task["next"] = "核實前收到一般備註"
        self.assertIsNone(supervisor.stale_dispatch_skip_message(self.config, event, tasks))
        with mock.patch.dict(self.task, write_scopes=["other"]):
            self.assertIsNotNone(supervisor.stale_dispatch_skip_message(self.config, event, tasks))
        self.obs["headRefOid"] = self.old
        self.obs["mergeStateStatus"] = "CLEAN"
        run_url = f"https://github.com/{self.repo}/actions/runs/777"
        self.obs["changedFiles"] = ["docs/verification/oss/FV1-REUSE.md"]
        self.obs["workflowRuns"] = [{
            "id": 777, "workflow_id": 100, "name": "Repository validation",
            "path": ".github/workflows/repository-validation.yml", "event": "pull_request",
            "head_branch": self.task["candidate_branch"], "head_sha": self.old,
            "pull_requests": [{"number": 24, "base": {"ref": "dev"}}], "created_at": "2026-12-27T01:00:00Z",
            "status": "completed", "conclusion": "success", "html_url": run_url,
        }]
        self.obs["statusCheckRollup"] = [
            {"workflowName": "Repository validation", "name": job, "status": "COMPLETED",
             "conclusion": "SUCCESS", "startedAt": "2026-12-27T01:00:05Z", "detailsUrl": f"{run_url}/job/{i}"}
            for i, job in enumerate(("validate", "db-migration-lifecycle", "db-repository-tests"), 1)
        ]
        with (mock.patch.object(self.bus, "integrates_cleanly_with_dev", return_value=(True, "")),
              mock.patch.object(self.bus, "run_gh") as gh):
            self.tick()
            self.assertEqual(gh.call_args.args[0][-2:], ["--match-head-commit", self.old])
        self.assertIsNotNone(supervisor.stale_dispatch_skip_message(self.config, event, tasks))
        self.assertNotIn("owner_verification", self.bus.load_bus_state(self.config)["tasks"][self.task["id"]])
        self.queue.assert_called_once()


class WorkerAttemptCooldownTests(unittest.TestCase):
    def test_ready_dispatch_skips_terminal_progress_attempt_before_redispatch(self) -> None:
        config = {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
            },
            "ready_dispatcher": {"enabled": True},
            "agents": {
                "codex": {"id": "codex", "display_name": "Codex", "provider": "codex"},
            },
        }
        state = {
            "queue": {"events": {}},
            "workers": {
                "codex-yield-001": {
                    "run_id": "codex-yield-001",
                    "task_id": "YIELD-001",
                    "agent_id": "codex",
                    "status": "completed",
                    "terminal_outcome": "progress",
                    "completed_at": "2026-08-14T12:00:00Z",
                    "redispatch_after": "2999-01-01T00:00:00Z",
                }
            },
        }
        status = {
            "tasks": [
                {
                    "id": "YIELD-001",
                    "status": "todo",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "depends_on": [],
                }
            ]
        }

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "queue_delivery_event") as queue_delivery_event,
        ):
            changed = supervisor.dispatch_ready_tasks(config, state, provider_report={})

        self.assertFalse(changed)
        queue_delivery_event.assert_not_called()

    def test_expired_progress_attempt_does_not_block_redispatch(self) -> None:
        workers = {
            "codex-yield-002": {
                "run_id": "codex-yield-002",
                "task_id": "YIELD-002",
                "agent_id": "codex",
                "status": "completed",
                "terminal_outcome": "progress",
                "completed_at": "2020-01-01T00:00:00Z",
                "redispatch_after": "2020-01-01T00:00:00Z",
            }
        }

        self.assertFalse(supervisor.redispatch_is_deferred(workers, "YIELD-002", "Codex"))


class ProgressRedispatchBackoffTests(unittest.TestCase):
    """An owner that can only report "still waiting" must not be woken every
    progress_retry_seconds forever: each unchanged attempt doubles the wait."""

    START = datetime(2026, 10, 7, 4, 0, 0, tzinfo=timezone.utc)

    @staticmethod
    def _task(**overrides: Any) -> dict[str, Any]:
        task = {
            "id": "WAIT-001",
            "status": "acceptance",
            "owner": "Codex",
            "reviewer": "Claude2",
            "depends_on": [],
            "candidate_sha": "a" * 40,
            "last_update": "2026-10-07T04:00:00Z",
            "next": "still waiting",
            "worker_outcomes": {},
        }
        task.update(overrides)
        return task

    def _attempt(
        self,
        state: dict[str, Any],
        index: int,
        task: dict[str, Any],
        now: datetime,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        worker = {"run_id": f"codex-wait-{index:03d}", "task_id": "WAIT-001", "agent_id": "codex"}
        consumed = supervisor.consume_progress_outcome(
            config or {},
            worker,
            {"outcome": "progress", "summary": f"still waiting #{index}"},
            now=now,
            state=state,
            task=task,
            task_map={task["id"]: task},
        )
        self.assertTrue(consumed)
        return worker

    def _wait_seconds(self, worker: dict[str, Any], now: datetime) -> int:
        resume_at = supervisor.parse_runtime_timestamp(worker["redispatch_after"])
        return int((resume_at - now).total_seconds())

    def test_unchanged_progress_doubles_the_wait(self) -> None:
        state: dict[str, Any] = {}
        now = self.START
        waits = []
        for index in range(4):
            # Each report rewrites only the bookkeeping fields.
            task = self._task(
                last_update=now.isoformat(),
                next=f"still waiting #{index}",
                worker_outcomes={f"codex-wait-{index:03d}": {"outcome": "progress"}},
            )
            worker = self._attempt(state, index, task, now)
            waits.append(self._wait_seconds(worker, now))
            self.assertEqual(worker["progress_streak"], index + 1)
            now += timedelta(seconds=waits[-1])
        self.assertEqual(waits, [120, 240, 480, 960])

    def test_material_change_starts_over(self) -> None:
        state: dict[str, Any] = {}
        self._attempt(state, 0, self._task(), self.START)
        self._attempt(state, 1, self._task(), self.START)
        for index, change in enumerate(
            (
                {"candidate_sha": "b" * 40},
                {"status": "in_progress"},
                {"resolved_parent_status": "blocked"},
                {"ci_status": "success"},
                {"acceptance_evidence": {"browser_map_render_live": "run 1"}},
            ),
            start=2,
        ):
            with self.subTest(change=change):
                worker = self._attempt(state, index, self._task(**change), self.START)
                self.assertEqual(worker["progress_streak"], 1)
                self.assertEqual(self._wait_seconds(worker, self.START), 120)

    def test_wait_is_capped(self) -> None:
        state: dict[str, Any] = {}
        config = {"supervisor": {"progress_retry_seconds": 120, "progress_retry_max_seconds": 600}}
        waits = [
            self._wait_seconds(self._attempt(state, index, self._task(), self.START, config), self.START)
            for index in range(5)
        ]
        self.assertEqual(waits, [120, 240, 480, 600, 600])

    def test_replayed_result_does_not_extend_the_streak(self) -> None:
        state: dict[str, Any] = {}
        task = self._task()
        worker = self._attempt(state, 0, task, self.START)
        replay = supervisor.consume_progress_outcome(
            {},
            worker,
            {"outcome": "progress", "summary": "still waiting #0"},
            now=self.START,
            state=state,
            task=task,
            task_map={task["id"]: task},
        )
        self.assertFalse(replay)
        self.assertEqual(state["progress_streaks"]["WAIT-001:codex"]["count"], 1)

    def test_without_task_context_the_flat_retry_applies(self) -> None:
        worker = {"run_id": "codex-wait-flat", "task_id": "WAIT-001", "agent_id": "codex"}
        self.assertTrue(
            supervisor.consume_progress_outcome({}, worker, {"outcome": "progress"}, now=self.START)
        )
        self.assertEqual(self._wait_seconds(worker, self.START), 120)
        self.assertNotIn("progress_streak", worker)

    def test_stale_streaks_are_dropped(self) -> None:
        state: dict[str, Any] = {
            "progress_streaks": {
                "OLD-001:codex": {"count": 9, "fingerprint": "x", "updated_at": "2026-10-01T00:00:00Z"},
                "BAD-001:codex": "not a record",
            }
        }
        self._attempt(state, 0, self._task(), self.START)
        self.assertEqual(sorted(state["progress_streaks"]), ["WAIT-001:codex"])

    def test_fingerprint_ignores_progress_bookkeeping(self) -> None:
        base = self._task()
        reported = self._task(
            last_update="2026-10-07T05:00:00Z",
            next="checked again, nothing changed",
            worker_outcomes={"codex-wait-009": {"outcome": "progress"}},
        )
        task_map = {base["id"]: base}
        self.assertEqual(
            supervisor.material_task_fingerprint(base, task_map),
            supervisor.material_task_fingerprint(reported, task_map),
        )
        self.assertNotEqual(
            supervisor.material_task_fingerprint(base, task_map),
            supervisor.material_task_fingerprint(self._task(external_gate=True), task_map),
        )


class DispatchCooldownTests(unittest.TestCase):
    """Cooldown protects freshly-dispatched workers from voluntary supersede.

    See `worker_in_dispatch_cooldown` in the Supervisor runtime. Cooldown is
    measured against the timestamp embedded in the worker run_id; for
    workers whose run_id has no parseable timestamp (legacy / synthetic
    fixtures), cooldown is bypassed so the historical supersede behaviour
    is preserved.
    """

    def test_parse_returns_none_for_short_slug(self) -> None:
        self.assertIsNone(supervisor.parse_worker_dispatched_at("run-1"))
        self.assertIsNone(supervisor.parse_worker_dispatched_at(None))
        self.assertIsNone(supervisor.parse_worker_dispatched_at(""))

    def test_parse_extracts_timestamp_from_production_run_id(self) -> None:
        dt = supervisor.parse_worker_dispatched_at("codex-20260526T043357Z-d168b9f0")
        self.assertIsNotNone(dt)
        from datetime import datetime, timezone
        self.assertEqual(
            dt, datetime(2026, 5, 26, 4, 33, 57, tzinfo=timezone.utc)
        )

    def test_cooldown_false_when_disabled(self) -> None:
        worker = {"status": "running", "run_id": "codex-20260526T043357Z-aaa"}
        self.assertFalse(supervisor.worker_in_dispatch_cooldown(worker, 0))
        self.assertFalse(supervisor.worker_in_dispatch_cooldown(worker, -1))

    def test_cooldown_false_for_non_running_worker(self) -> None:
        from datetime import datetime, timezone
        worker = {"status": "stalled", "run_id": "codex-20260526T043357Z-aaa"}
        now = datetime(2026, 5, 26, 4, 34, 0, tzinfo=timezone.utc)
        self.assertFalse(
            supervisor.worker_in_dispatch_cooldown(worker, 300, now=now),
            "stalled workers must remain recoverable via supersede",
        )

    def test_cooldown_true_for_fresh_running_worker(self) -> None:
        from datetime import datetime, timezone
        worker = {"status": "running", "run_id": "codex-20260526T043357Z-aaa"}
        now = datetime(2026, 5, 26, 4, 34, 0, tzinfo=timezone.utc)
        self.assertTrue(
            supervisor.worker_in_dispatch_cooldown(worker, 300, now=now),
            "running worker dispatched 3s ago is within 300s cooldown",
        )

    def test_cooldown_false_for_stale_worker(self) -> None:
        from datetime import datetime, timezone
        worker = {"status": "running", "run_id": "codex-20260526T043357Z-aaa"}
        now = datetime(2026, 5, 26, 5, 30, 0, tzinfo=timezone.utc)
        self.assertFalse(
            supervisor.worker_in_dispatch_cooldown(worker, 300, now=now),
            "running worker dispatched 56 min ago is outside 300s cooldown",
        )

    def test_cooldown_false_when_runid_has_no_timestamp(self) -> None:
        from datetime import datetime, timezone
        worker = {"status": "running", "run_id": "run-active"}
        now = datetime(2026, 5, 26, 4, 34, 0, tzinfo=timezone.utc)
        self.assertFalse(
            supervisor.worker_in_dispatch_cooldown(worker, 300, now=now),
            "synthetic test fixtures without timestamped run_ids must bypass cooldown",
        )

    def test_ready_dispatch_settings_default_cooldown(self) -> None:
        settings = supervisor.ready_dispatch_settings({})
        self.assertEqual(settings.get("dispatch_cooldown_seconds"), 300)

    def test_ready_dispatch_settings_honors_explicit_zero(self) -> None:
        settings = supervisor.ready_dispatch_settings({
            "ready_dispatcher": {"dispatch_cooldown_seconds": 0}
        })
        self.assertEqual(settings.get("dispatch_cooldown_seconds"), 0)




class SdNotifyTests(unittest.TestCase):
    """OPS-SUPERVISOR-SD-NOTIFY-001: _sd_notify must (a) no-op when
    NOTIFY_SOCKET is unset (covers interactive / --once usage), (b) deliver
    a WATCHDOG=1 datagram to the AF_UNIX socket systemd hands us when set,
    (c) swallow all OS errors (heartbeat must never take the supervisor
    down)."""

    def test_noop_when_notify_socket_unset(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOTIFY_SOCKET", None)
            with mock.patch.object(supervisor.socket, "socket") as sk:
                supervisor._sd_notify("WATCHDOG=1")
            sk.assert_not_called()

    def test_sends_datagram_when_notify_socket_set(self) -> None:
        fake_sock = mock.MagicMock()
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": "/run/systemd/notify"}):
            with mock.patch.object(supervisor.socket, "socket", return_value=fake_sock):
                supervisor._sd_notify("WATCHDOG=1")
        fake_sock.connect.assert_called_once_with("/run/systemd/notify")
        fake_sock.sendall.assert_called_once_with(b"WATCHDOG=1")
        fake_sock.close.assert_called_once()

    def test_abstract_namespace_socket_path_translated(self) -> None:
        # systemd uses @-prefix for abstract namespace; kernel wants \0-prefix.
        fake_sock = mock.MagicMock()
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": "@some-abstract"}):
            with mock.patch.object(supervisor.socket, "socket", return_value=fake_sock):
                supervisor._sd_notify("READY=1")
        fake_sock.connect.assert_called_once_with("\0some-abstract")
        fake_sock.sendall.assert_called_once_with(b"READY=1")

    def test_oserror_during_send_is_swallowed(self) -> None:
        # If the systemd socket disappears mid-supervisor (or perms drop),
        # _sd_notify must NOT raise — heartbeat is best-effort.
        fake_sock = mock.MagicMock()
        fake_sock.sendall.side_effect = OSError("broken pipe")
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": "/run/systemd/notify"}):
            with mock.patch.object(supervisor.socket, "socket", return_value=fake_sock):
                # MUST NOT raise.
                supervisor._sd_notify("WATCHDOG=1")
        fake_sock.close.assert_called_once()


class ProviderReportPreloadTests(unittest.TestCase):
    # OPS-PROVIDER-REPORT-PRELOAD: caller can pre-load provider_report once per
    # tick and thread it through first_viable_agent / poll_workers /
    # maybe_reassign_task_after_worker_failure instead of each of those
    # reloading it from disk independently.

    def _config(self) -> dict:
        return {
            "agents": [
                {"display_name": "Codex"},
                {"display_name": "Claude"},
            ],
            "provider_report_path": "/dev/null",
            "supervisor": {},
            "ready_dispatcher": {},
        }

    def test_first_viable_agent_uses_passed_provider_report(self) -> None:
        # When provider_report is passed, load_provider_report MUST NOT be called.
        sentinel = {"providers": {"Codex": {"auth_ready": True}}}
        with mock.patch.object(supervisor, "load_provider_report") as mock_load, \
             mock.patch.object(supervisor, "known_agent_display_names", return_value={"Codex", "Claude"}), \
             mock.patch.object(supervisor, "is_agent_dispatch_paused", return_value=False) as mock_paused:
            result = supervisor.first_viable_agent(
                self._config(),
                ["Codex", "Claude"],
                exclude=set(),
                state={"workers": {}},
                provider_report=sentinel,
            )
        mock_load.assert_not_called()
        # is_agent_dispatch_paused must receive the same sentinel.
        self.assertEqual(mock_paused.call_args.kwargs.get("provider_report"), sentinel)
        self.assertEqual(result, "Codex")

    def test_first_viable_agent_falls_back_to_load_when_none(self) -> None:
        # Backwards-compatible: if caller does not pass provider_report and
        # state is given, the function still loads one itself.
        loaded = {"providers": {"Codex": {"auth_ready": True}}}
        with mock.patch.object(supervisor, "load_provider_report", return_value=loaded) as mock_load, \
             mock.patch.object(supervisor, "known_agent_display_names", return_value={"Codex"}), \
             mock.patch.object(supervisor, "is_agent_dispatch_paused", return_value=False) as mock_paused:
            result = supervisor.first_viable_agent(
                self._config(),
                ["Codex"],
                exclude=set(),
                state={"workers": {}},
            )
        mock_load.assert_called_once()
        self.assertEqual(mock_paused.call_args.kwargs.get("provider_report"), loaded)
        self.assertEqual(result, "Codex")

    def test_poll_workers_accepts_provider_report_kwarg(self) -> None:
        # Verifies the new poll_workers signature accepts an optional 3rd
        # positional arg and threads it into retry_due_workers without
        # triggering a second load_provider_report call.
        config = self._config()
        state: dict = {"workers": {}, "queue": {"events": {}}}
        sentinel = {"providers": {}}
        with mock.patch.object(supervisor, "load_approval_state", return_value={"pending": [], "history": []}), \
             mock.patch.object(supervisor, "task_index_from_status", return_value={}), \
             mock.patch.object(supervisor, "load_status", return_value={}), \
             mock.patch.object(supervisor, "redispatch_candidate_statuses", return_value=set()), \
             mock.patch.object(supervisor, "ready_dispatch_settings", return_value={"active_worker_statuses": []}), \
             mock.patch.object(supervisor, "retry_due_workers", return_value=False) as mock_retry, \
             mock.patch.object(supervisor, "load_provider_report") as mock_load:
            # MUST NOT raise; signature accepts the 3rd positional arg.
            supervisor.poll_workers(config, state, sentinel)
        # When provider_report is given, load_provider_report MUST NOT be called.
        mock_load.assert_not_called()
        # retry_due_workers must receive the sentinel that was passed in.
        self.assertEqual(mock_retry.call_args[0][2], sentinel)


class WorkerProcessReaperTests(unittest.TestCase):
    def test_pid_is_alive_reaps_zombie_child(self) -> None:
        with mock.patch.object(supervisor.Path, "read_text", return_value="123 (codex) Z 1 1 1"), \
             mock.patch.object(supervisor.os, "waitpid", return_value=(123, 0)) as waitpid, \
             mock.patch.object(supervisor.os, "kill") as kill:
            alive = supervisor.pid_is_alive(123)

        self.assertFalse(alive)
        waitpid.assert_called_once_with(123, supervisor.os.WNOHANG)
        kill.assert_not_called()

    def test_reap_finished_children_reaps_until_empty(self) -> None:
        with mock.patch.object(
            supervisor.os,
            "waitpid",
            side_effect=[(111, 0), (222, 0), (0, 0)],
        ) as waitpid:
            count = supervisor.reap_finished_children()

        self.assertEqual(count, 2)
        self.assertEqual(waitpid.call_count, 3)
class BreakFullDeadlockTests(unittest.TestCase):
    CONFIG = {
        "agents": {"claude2": {"provider": "claude2"}},
        "supervisor": {"deadlock_breaker_cooldown_seconds": 1800},
        "ready_dispatcher": {},
    }

    def _wedged_state(self):
        return {
            "workers": {},
            "queue": {"events": {}},
            "chair_review": {"blocked": {"reason": "no lane"}},
            "provider_pauses": {
                "claude2": {
                    "schema": 3,
                    "scope": "lane",
                    "lane_id": "claude2",
                    "kind": "auth",
                    "resume_at": None,
                    "paused_at": supervisor.utc_now(),
                }
            },
        }

    _STATUS = {"tasks": [{"id": "T1", "status": "backlog"}]}

    def test_clears_lane_when_wedged_and_probe_healthy(self):
        state = self._wedged_state()
        report = {"providers": {"claude2": {"installed": True, "auth_ready": True}}}
        with mock.patch.object(supervisor, "_force_recovery_probe", return_value=report), \
             mock.patch.object(supervisor, "write_activity_log"):
            changed = supervisor.break_full_deadlock(self.CONFIG, state, self._STATUS)
        self.assertTrue(changed)
        self.assertNotIn("claude2", state["provider_pauses"])

    def test_escalates_operator_attention_when_unrecoverable(self):
        state = self._wedged_state()
        report = {"providers": {"claude2": {"installed": True, "auth_ready": False}}}
        with mock.patch.object(supervisor, "_force_recovery_probe", return_value=report), \
             mock.patch.object(supervisor, "write_activity_log") as wal:
            changed = supervisor.break_full_deadlock(self.CONFIG, state, self._STATUS)
        self.assertTrue(changed)
        self.assertIn("claude2", state["provider_pauses"])  # still paused
        self.assertIn("operator_attention", state["deadlock_recovery"])
        kinds = [c.args[1].get("type") for c in wal.call_args_list]
        self.assertIn("operator_attention_required", kinds)

    def test_recovered_lane_clears_stale_attention_while_workers_continue(self):
        config = {**self.CONFIG, "agents": {"claude2": {"provider": "claude2"},
                                          "gemini": {"provider": "gemini"}}}
        state = self._wedged_state()
        state["workers"] = {"w1": {"agent_id": "gemini", "status": "running"}}
        state["deadlock_recovery"] = {"operator_attention": {"reason": "All lanes paused"},
                                      "last_attempt_at": "2026-09-11T00:00:00Z"}
        report = {"providers": {"gemini": {"auth_ready": True}}}
        with (mock.patch.object(supervisor, "load_provider_report", return_value=report),
              mock.patch.object(supervisor, "_force_recovery_probe") as probe,
              mock.patch.object(supervisor, "write_activity_log") as activity):
            self.assertTrue(supervisor.break_full_deadlock(config, state, self._STATUS))
            self.assertFalse(supervisor.break_full_deadlock(config, state, self._STATUS))
        self.assertNotIn("operator_attention", state["deadlock_recovery"])
        self.assertEqual(state["workers"]["w1"]["status"], "running")
        self.assertIn("claude2", state["provider_pauses"])
        self.assertEqual(state["deadlock_recovery"]["last_attempt_at"], "2026-09-11T00:00:00Z")
        probe.assert_not_called()
        activity.assert_called_once()

    def test_cached_login_does_not_clear_attention_while_quota_is_paused(self):
        state = self._wedged_state()
        state["provider_pauses"]["claude2"].update(kind="quota", resume_at=4102444800)
        state["workers"] = {"inbox": {"agent_id": "claude2", "status": "manual_pending"}}
        attention = {"reason": "All lanes paused"}
        state["deadlock_recovery"] = {"operator_attention": attention.copy()}
        report = {"providers": {"claude2": {"auth_ready": True}}}
        with (mock.patch.object(supervisor, "load_provider_report", return_value=report),
              mock.patch.object(supervisor, "_force_recovery_probe") as probe):
            self.assertFalse(supervisor.break_full_deadlock(self.CONFIG, state, self._STATUS))
        self.assertEqual(state["deadlock_recovery"]["operator_attention"], attention)
        probe.assert_not_called()

    def test_noop_when_workers_active(self):
        state = self._wedged_state()
        state["workers"] = {"w1": {"agent_id": "claude2", "status": "running"}}
        probe = mock.Mock()
        with mock.patch.object(supervisor, "_force_recovery_probe", probe):
            changed = supervisor.break_full_deadlock(self.CONFIG, state, self._STATUS)
        self.assertFalse(changed)
        probe.assert_not_called()

    def test_noop_when_chair_not_blocked_and_no_paused_lanes(self):
        state = self._wedged_state()
        state["chair_review"] = {}
        state["provider_pauses"] = {}
        with mock.patch.object(supervisor, "_force_recovery_probe") as probe:
            changed = supervisor.break_full_deadlock(self.CONFIG, state, self._STATUS)
        self.assertFalse(changed)
        probe.assert_not_called()

    def test_recovery_runs_when_chair_not_blocked_but_pause_still_blocks(self):
        state = self._wedged_state()
        state["chair_review"] = {}
        report = {"providers": {"claude2": {"installed": True, "auth_ready": True}}}
        with mock.patch.object(supervisor, "_force_recovery_probe", return_value=report), \
             mock.patch.object(supervisor, "write_activity_log"):
            changed = supervisor.break_full_deadlock(self.CONFIG, state, self._STATUS)
        self.assertTrue(changed)
        self.assertNotIn("claude2", state["provider_pauses"])

class CodexRevokedTokenClassificationTests(unittest.TestCase):
    """Fix ①: codex CLI revoked/expired-session 401s only surface as runtime
    ERROR lines; before the fix they were classified as generic 'terminal' (not
    'auth') so the lane never auto-paused."""

    def _worker_for_log(self, content: str) -> dict[str, str]:
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False)
        handle.write(content)
        handle.flush()
        handle.close()
        self.addCleanup(Path(handle.name).unlink, missing_ok=True)
        return {"log_path": handle.name, "provider": "codex2", "agent_id": "Codex2"}

    def test_classifies_codex_revoked_refresh_token_as_auth(self) -> None:
        for reason in (
            "2026-06-14T14:31:58Z ERROR codex_api::endpoint::responses_websocket: "
            "failed to connect to websocket: HTTP error: 401 Unauthorized, url: wss://chatgpt.com/x",
            'Failed to refresh token: 401 Unauthorized: { "code": "refresh_token_invalidated" }',
            "ERROR: Your access token could not be refreshed because your refresh token "
            "was revoked. Please log out and sign in again.",
        ):
            with self.subTest(reason=reason):
                result = supervisor.classify_worker_failure({}, {"provider": "codex2"}, reason)
                self.assertEqual(result["kind"], "auth")
                self.assertFalse(result["transient"])

    def test_detects_codex_revoked_token_from_runtime_error_log(self) -> None:
        worker = self._worker_for_log(
            "\n".join(
                [
                    "codex",
                    "2026-06-14T14:31:56Z ERROR rmcp::transport::worker: worker quit",
                    "2026-06-14T14:31:58Z ERROR codex_api::endpoint::responses_websocket: "
                    "failed to connect to websocket: HTTP error: 401 Unauthorized, url: wss://chatgpt.com/x",
                    "ERROR: Your access token could not be refreshed because your refresh "
                    "token was revoked. Please log out and sign in again.",
                ]
            )
            + "\n"
        )
        detected = supervisor.detect_worker_failure(worker)
        self.assertIsNotNone(detected)
        self.assertEqual(supervisor.classify_worker_failure({}, worker, detected)["kind"], "auth")


class LaneFailureAutoPauseTests(unittest.TestCase):
    """Fix ②: a lane whose workers keep dying terminally across distinct tasks
    gets auto-paused (capacity), even when the failure text isn't classified as
    auth — so the availability-first scheduler stops re-selecting a dead lane."""

    def _worker(self, task_id: str) -> dict[str, Any]:
        return {"agent_id": "Codex2", "provider": "codex2", "task_id": task_id}

    def test_streak_counts_distinct_tasks_only(self) -> None:
        state: dict[str, Any] = {}
        # same task repeated must not inflate the streak
        results = [supervisor.record_lane_terminal_failure({}, state, "Codex2", "T1") for _ in range(3)]
        self.assertEqual(results, [False, False, False])
        self.assertEqual(state["lane_failure_streaks"]["codex2"]["count"], 1)

    def test_threshold_crossed_after_three_distinct_tasks(self) -> None:
        state: dict[str, Any] = {}
        results = [supervisor.record_lane_terminal_failure({}, state, "Codex2", t) for t in ("T1", "T2", "T3")]
        self.assertEqual(results, [False, False, True])

    def test_autopause_pauses_lane_on_streak(self) -> None:
        state: dict[str, Any] = {}
        for t in ("T1", "T2", "T3"):
            supervisor.maybe_autopause_unhealthy_lane(
                {}, state, self._worker(t), "Worker exited before the task reached a terminal status."
            )
        pauses = supervisor.provider_pause_registry(state)
        self.assertIn("codex2", pauses)
        self.assertEqual(pauses["codex2"]["kind"], "capacity")
        # streak cleared after pausing
        self.assertNotIn("codex2", state.get("lane_failure_streaks", {}))

    def test_clean_completion_resets_streak(self) -> None:
        state: dict[str, Any] = {}
        supervisor.record_lane_terminal_failure({}, state, "Codex2", "T1")
        supervisor.record_lane_terminal_failure({}, state, "Codex2", "T2")
        supervisor.clear_lane_failure(state, "Codex2")
        self.assertNotIn("codex2", state.get("lane_failure_streaks", {}))

    def test_disabled_via_config(self) -> None:
        cfg = {"ready_dispatcher": {"lane_failure_autopause": {"enabled": False}}}
        state: dict[str, Any] = {}
        for t in ("T1", "T2", "T3", "T4"):
            supervisor.maybe_autopause_unhealthy_lane(cfg, state, self._worker(t), "terminal boom")
        self.assertNotIn("codex2", supervisor.provider_pause_registry(state))

    def test_transient_failures_do_not_count(self) -> None:
        state: dict[str, Any] = {}
        # 429 rate-limit is transient/capacity → must not trip the lane-health pause
        for t in ("T1", "T2", "T3", "T4"):
            supervisor.maybe_autopause_unhealthy_lane({}, state, self._worker(t), "status: 429 rate limited")
        self.assertNotIn("codex2", supervisor.provider_pause_registry(state))

    def test_repeated_failures_on_two_tasks_pause_lane(self) -> None:
        # 2026-10-06: a rejected model failed the lane every few seconds, but
        # only ever on two tasks, so the distinct-task threshold never tripped.
        state: dict[str, Any] = {}
        reason = "status 400: The 'gpt-6.1-sol' model is not supported when using Codex with a ChatGPT account."
        for t in ("T1", "T2", "T1", "T2", "T1"):
            supervisor.maybe_autopause_unhealthy_lane({}, state, self._worker(t), reason)
        self.assertNotIn("codex2", supervisor.provider_pause_registry(state))
        supervisor.maybe_autopause_unhealthy_lane({}, state, self._worker("T2"), reason)
        pause = supervisor.provider_pause_registry(state)["codex2"]
        self.assertEqual(pause["kind"], "capacity")
        self.assertIn("6 terminal worker failures across 2 distinct tasks", pause["reason"])
        self.assertNotIn("codex2", state.get("lane_failure_streaks", {}))


class GovernanceRecursionGuardTests(unittest.TestCase):
    """Stop the self-reproducing repair lineage (X -> X-UNBLOCK -> X-UNBLOCK-UNBLOCK).

    The base case keys on `is_governance_artifact` plus a lineage-depth cap and
    escalates instead of creating repair-of-the-repair tasks.
    """

    def test_is_governance_artifact_detects_each_marker(self) -> None:
        self.assertTrue(supervisor.is_governance_artifact({"task_class": "unblock"}))
        self.assertTrue(supervisor.is_governance_artifact({"auto_generated": True}))
        self.assertTrue(supervisor.is_governance_artifact({"helper_parent": "X-001"}))
        # First-class product work is not a governance artifact.
        self.assertFalse(supervisor.is_governance_artifact({"id": "FEAT-001", "task_class": "execution"}))
        self.assertFalse(supervisor.is_governance_artifact({"id": "FEAT-001"}))
        self.assertFalse(supervisor.is_governance_artifact(None))

    def test_governance_lineage_depth_counts_helper_parent_chain(self) -> None:
        root = {"id": "X"}
        child = {"id": "X-UNBLOCK", "helper_parent": "X"}
        grandchild = {"id": "X-UNBLOCK-UNBLOCK", "helper_parent": "X-UNBLOCK"}
        task_map = {"X": root, "X-UNBLOCK": child, "X-UNBLOCK-UNBLOCK": grandchild}
        self.assertEqual(supervisor.governance_lineage_depth(root, task_map), 0)
        self.assertEqual(supervisor.governance_lineage_depth(child, task_map), 1)
        self.assertEqual(supervisor.governance_lineage_depth(grandchild, task_map), 2)

    def test_governance_lineage_depth_is_cycle_safe(self) -> None:
        a = {"id": "A", "helper_parent": "B"}
        b = {"id": "B", "helper_parent": "A"}
        task_map = {"A": a, "B": b}
        # Must terminate (and not blow the stack) on a corrupt cyclic chain.
        self.assertLessEqual(supervisor.governance_lineage_depth(a, task_map), 2)

    def test_chair_review_default_caps_unblock_lineage_depth(self) -> None:
        self.assertEqual(supervisor.chair_review_settings({})["max_unblock_lineage_depth"], 1)

    def test_create_chair_unblock_task_refuses_governance_parent(self) -> None:
        """A blocked unblock/repair task must NOT spawn a deeper repair child."""
        parent = {
            "id": "INVOICES-BILLING-UNBLOCK-HISTORY-REPAIR",
            "status": "blocked",
            "task_class": "unblock",
            "helper_parent": "INVOICES-BILLING",
            "owner": "Codex",
            "reviewer": "Codex2",
            "depends_on": [],
        }
        status = {"tasks": [parent]}
        config = {
            "agents": {
                "codex": {"display_name": "Codex", "provider": "codex"},
                "codex2": {"display_name": "Codex2", "provider": "codex2"},
            }
        }
        state: dict[str, Any] = {}
        action = {"task_id": parent["id"], "reason": "history repair still blocked"}
        with mock.patch.object(supervisor, "load_status", return_value=status), mock.patch.object(
            supervisor, "write_activity_log"
        ) as logged:
            result = supervisor.create_chair_unblock_task(config, state, action, {})

        self.assertFalse(result)
        # Escalated to a human instead of recursing.
        self.assertIn(parent["id"], state.get("governance_escalations", {}))
        logged_types = [call.args[1].get("type") for call in logged.call_args_list if len(call.args) > 1]
        self.assertIn("governance_recursion_blocked", logged_types)


class ArchivedUnblockGuardTests(unittest.TestCase):
    """Archived helpers must not be assigned again after leaving the live board."""

    def _create_helper(self, archived, kind="history_repair", *, live_helper=False):
        parent = {
            "id": "INVOICES-BILLING",
            "status": "blocked",
            "owner": "Codex",
            "reviewer": "Codex2",
            "depends_on": [],
        }
        helper_id = supervisor.chair_unblock_task_id(parent["id"], kind)
        tasks = [parent]
        if live_helper:
            tasks.append({"id": helper_id, "status": "done"})
        status = {"tasks": tasks, "archived_task_ids": archived}
        before = copy.deepcopy(status)
        state: dict[str, Any] = {}
        action = {"task_id": parent["id"], "unblock_kind": kind, "reason": "archive regression"}
        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "chair_unblock_agent", side_effect=["Codex", "Codex2"]),
            mock.patch.object(supervisor, "run_task_board_command", return_value=mock.Mock(ok=True)) as assign,
            mock.patch.object(supervisor, "queue_delivery_event") as dispatch,
            mock.patch.object(supervisor, "write_activity_log") as logged,
        ):
            result = supervisor.create_chair_unblock_task({}, state, action, {})
        self.assertEqual(status, before)
        self.assertEqual(state, {})
        dispatch.assert_not_called()
        return result, assign, logged, helper_id

    def test_archived_helper_is_never_reassigned(self) -> None:
        for kind in ("history_repair", "planning_decision", "manual_unblock"):
            helper_id = supervisor.chair_unblock_task_id("INVOICES-BILLING", kind)
            for archived in ([helper_id], (helper_id,), {helper_id}, {helper_id: True}):
                with self.subTest(kind=kind, archived=archived):
                    result, assign, logged, _ = self._create_helper(archived, kind)
                    self.assertFalse(result)
                    assign.assert_not_called()
                    logged.assert_not_called()

    def test_unarchived_helper_can_still_be_created(self) -> None:
        helper_id = supervisor.chair_unblock_task_id("INVOICES-BILLING", "history_repair")
        for archived in (None, [], {}, ["OTHER-HELPER"], {"OTHER-HELPER": True}, {helper_id: False}):
            with self.subTest(archived=archived):
                result, assign, logged, expected_id = self._create_helper(archived)
                self.assertTrue(result)
                assign.assert_called_once()
                self.assertEqual(assign.call_args.args[1:3], ("assign", [expected_id, "Codex", "Codex2"]))
                self.assertEqual(logged.call_args.args[1]["type"], "chair_unblock_task_created")

    def test_live_completed_helper_is_still_not_reassigned(self) -> None:
        result, assign, logged, _ = self._create_helper([], live_helper=True)
        self.assertFalse(result)
        assign.assert_not_called()
        logged.assert_not_called()


class ProactiveReassignmentAntiFlapTests(unittest.TestCase):
    """Stop the duplicate-empty-branch thrash without blocking the first claim.

    A genuine availability-first claim (owner busy on a *different* task) is
    productive and must still happen. The thrash is the *repeated* steal-back:
    claude -> claude2 -> codex -> codex2, each tick cutting a fresh empty
    `{agent}/{task}` branch off the same base SHA. The fix records a reassignment
    guard the moment a proactive claim lands, so the planner refuses to steal the
    task straight back off the lane it was just handed to (within
    `reassignment_guard_seconds`). The chair path already did this; the proactive
    path was the gap.
    """

    def _config(self):
        # Mirrors test_dispatcher_availability_first_claims_in_progress_when_owner_is_busy
        # (the productive-claim case) so we exercise the same path and assert the
        # anti-flap guard is recorded as a side effect.
        return {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
            },
            "ready_dispatcher": {
                "helper_claim": {
                    "enabled": True,
                    "task_statuses": ["in_progress", "review", "todo"],
                    "availability_first": True,
                    "allow_any_idle_lane": True,
                    "require_assigned_agent_busy": True,
                }
            },
            "agents": {
                "copilot": {"id": "copilot", "display_name": "Copilot", "provider": "copilot"},
                "codex": {"id": "codex", "display_name": "Codex", "provider": "codex"},
                "claude": {"id": "claude", "display_name": "Claude", "provider": "claude"},
            },
            "providers": {},
        }

    def _state(self):
        # Copilot is busy running BUSY-1; REG-100 is in_progress but unattended.
        return {
            "queue": {"events": {}},
            "workers": {
                "run-busy": {
                    "run_id": "run-busy",
                    "task_id": "BUSY-1",
                    "provider": "copilot",
                    "agent_id": "copilot",
                    "status": "running",
                    "request_snapshot": {"reason": "owned_in_progress_dispatch"},
                }
            },
        }

    def _status(self):
        return {
            "tasks": [
                {"id": "BUSY-1", "status": "in_progress", "owner": "Copilot", "reviewer": "Claude", "depends_on": []},
                {"id": "REG-100", "status": "in_progress", "owner": "Copilot", "reviewer": "Claude", "depends_on": []},
            ]
        }

    def test_first_proactive_claim_records_antiflap_guard(self) -> None:
        """The first availability claim still happens AND drops an anti-flap guard."""
        config = self._config()
        state = self._state()
        status = self._status()
        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "persist_task_reassignment", return_value=True) as persist,
            mock.patch.object(supervisor, "queue_delivery_event", return_value=True),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            changed = supervisor.dispatch_ready_tasks(config, state)

        # First claim is preserved (regression guard for the productive case).
        self.assertTrue(changed)
        persist.assert_called_once()
        self.assertEqual(persist.call_args.kwargs["task_id"], "REG-100")
        # And an anti-flap guard now protects REG-100 on its new owner.
        guard = state.get("chair_reassignment_guards", {}).get("REG-100:owner")
        self.assertIsNotNone(guard)
        self.assertEqual(guard["to"], persist.call_args.kwargs["new_owner"])

    def test_recorded_guard_blocks_the_resteal(self) -> None:
        """Once the guard exists, the planner refuses to steal the task back."""
        task = {"id": "REG-100", "status": "in_progress", "owner": "Codex", "reviewer": "Claude", "depends_on": []}
        # Guard from a prior claim: REG-100 was just handed to Codex.
        state = {
            "chair_reassignment_guards": {
                "REG-100:owner": {
                    "task_id": "REG-100",
                    "role": "owner",
                    "from": "Copilot",
                    "to": "Codex",
                    "expires_at": "2999-01-01T00:00:00Z",
                }
            }
        }
        plan = supervisor.proactive_claim_plan_for_idle_agent(
            {"agents": {"codex": {"display_name": "Codex", "provider": "codex"},
                        "codex2": {"display_name": "Codex2", "provider": "codex2"}}},
            task=task,
            task_map={"REG-100": task},
            idle_agent_name="Codex2",
            idle_agent_names=["Codex2"],
            agent_loads={"Codex": [0], "Codex2": [99]},
            helper_settings={
                "enabled": True,
                "task_statuses": ["in_progress", "review", "todo"],
                "availability_first": True,
                "allow_any_idle_lane": True,
                "require_assigned_agent_busy": True,
            },
            state=state,
        )
        self.assertIsNone(plan)


class WorktreeNodeModulesProvisioningTests(unittest.TestCase):
    """RCA fix: fresh task worktrees must get node_modules (symlinked from the
    canonical checkout) so workers can typecheck/build at closeout instead of
    stranding `blocked` on a missing/slow per-worktree install."""

    def _mk(self):
        import shutil
        root = Path(tempfile.mkdtemp()); self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        (root / "node_modules").mkdir()
        (root / "apps" / "foo").mkdir(parents=True); (root / "apps" / "foo" / "node_modules").mkdir()
        (root / "packages" / "bar").mkdir(parents=True); (root / "packages" / "bar" / "node_modules").mkdir()
        dest = Path(tempfile.mkdtemp()); self.addCleanup(lambda: shutil.rmtree(dest, ignore_errors=True))
        (dest / "apps" / "foo").mkdir(parents=True); (dest / "packages" / "bar").mkdir(parents=True)
        return root, dest

    def test_symlinks_root_and_workspace_node_modules(self):
        root, dest = self._mk()
        supervisor._provision_worktree_node_modules(root, dest)
        self.assertTrue((dest / "node_modules").is_symlink())
        self.assertEqual((dest / "node_modules").resolve(), (root / "node_modules").resolve())
        self.assertTrue((dest / "apps" / "foo" / "node_modules").is_symlink())
        self.assertTrue((dest / "packages" / "bar" / "node_modules").is_symlink())

    def test_noop_on_canonical_root(self):
        root, _ = self._mk()
        supervisor._provision_worktree_node_modules(root, root)
        self.assertFalse((root / "node_modules").is_symlink())

    def test_does_not_clobber_existing_node_modules(self):
        root, dest = self._mk()
        (dest / "node_modules").mkdir()
        supervisor._provision_worktree_node_modules(root, dest)
        self.assertFalse((dest / "node_modules").is_symlink())


class AntigravityModelRotationTests(unittest.TestCase):
    """Antigravity lanes auto-rotate Gemini <-> fallback model instead of pausing
    the whole lane when a single model exhausts its quota."""

    def setUp(self) -> None:
        self.rot_file = Path(tempfile.mkdtemp()) / "antigravity-rotation.json"
        self.config = {
            "paths": {"antigravity_rotation": str(self.rot_file)},
            "agents": {
                "gemini": {"display_name": "Gemini", "provider": "gemini", "adapter": "antigravity"},
                "codex": {"display_name": "Codex", "provider": "codex", "adapter": "codex"},
            },
            "providers": {
                "gemini": {
                    "antigravity": {
                        "cli": "agy",
                        "model_rotation": {
                            "enabled": True,
                            "primary": "",
                            "fallback": "Claude Sonnet 4.6 (Thinking)",
                            "cooldown_seconds": 900,
                        },
                    }
                },
                "codex": {"codex": {"cli": "codex"}},
            },
        }

    def _worker(self, *, slot="gemini"):
        return {
            "run_id": "gemini-run-1",
            "agent_id": "gemini",
            "provider": "gemini",
            "task_id": "T-1",
            "pid": None,
            "queue_event_id": "evt-1",
            "attempt_count": 0,
            "metadata": {"rotation_slot": slot},
        }

    def test_only_verified_warm_fallback_supersedes_stale_lane_quota(self):
        from common import record_rotation_cooldown
        model = "Claude Sonnet 4.6 (Thinking)"
        info = {"verified": "verified", "auth_ready": True, "identity": {"fingerprint": "account"},
                "supported_models": [model]}
        report = {"providers": {"gemini": info}}
        pause = {"scope": "lane", "kind": "quota", "lane_id": "gemini", "resume_at": None}
        state = {"provider_pauses": {"gemini": pause}}
        def paused():
            return supervisor.is_agent_dispatch_paused(self.config, state, "gemini", provider_report=report)

        self.assertTrue(paused())
        until = datetime.now(timezone.utc).timestamp() + 900
        record_rotation_cooldown(self.config, "gemini", "gemini", until)
        self.assertFalse(paused())
        for change in ({"auth_ready": False}, {"supported_models": []}, {"identity": {}}):
            with mock.patch.dict(info, change):
                self.assertTrue(paused())
        for change in ({"kind": "auth"}, {"kind": "capacity"}, {"resume_at": until},
                       {"scope": "identity", "identity_fingerprint": "account"}):
            with mock.patch.dict(pause, change):
                self.assertTrue(paused())
        record_rotation_cooldown(self.config, "gemini", "claude", until)
        self.assertTrue(paused())

    def test_group_quota_poll_rotation_and_review_recovery(self):
        import watch_events

        self.config["worker_reassignment"] = {"enabled": False}
        self.config["agents"].pop("codex")
        task = {"id": "T-1", "status": "review", "owner": "Codex", "reviewer": "Gemini",
                "candidate_sha": "a" * 40, "candidate_generation": 3, "next": "review original"}
        status = {"tasks": [task]}
        original = copy.deepcopy(task)
        report = {"providers": {"gemini": {"auth_ready": True}}}
        rotation = supervisor._antigravity_rotation_for_worker(self.config, self._worker())
        state = {"queue": {"events": {"evt-1": {"status": "running"}}}, "workers": {}}
        queue = []

        def failed_run(slot, run_id):
            log = self.rot_file.parent / run_id
            log.write_text(f"Model quota exhausted for {slot} group\n", encoding="utf-8")
            worker = dict(self._worker(slot=slot), run_id=run_id, status="running", log_path=str(log),
                          request_snapshot={"agent_id": "gemini", "provider": "gemini",
                                            "delivery_mode": "antigravity", "message": task["next"],
                                            "task_id": task["id"], "metadata": {"task": copy.deepcopy(task)}})
            state["workers"][run_id] = worker
            return worker

        primary = failed_run("gemini", "primary")
        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_approval_state", return_value={}),
            mock.patch.object(supervisor, "load_event_queue", return_value=queue),
            mock.patch.object(supervisor, "terminate_worker_pid"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "record_worker_evidence", return_value="ev") as evidence,
            mock.patch.object(supervisor, "start_worker_for_request", return_value=(True, "fallback", None)) as start,
            mock.patch.object(watch_events, "load_status", return_value=status),
            mock.patch.object(watch_events, "render_wakeup_message", return_value="review"),
            mock.patch.object(watch_events, "selected_shared_files", return_value=[]),
            mock.patch.object(watch_events, "write_activity_log"),
            mock.patch.object(watch_events, "enqueue_event", side_effect=lambda config, event: queue.append(event)),
        ):
            for _ in range(3):
                supervisor.poll_workers(self.config, state, report)
                self.assertEqual(supervisor.select_rotation_model(self.config, "gemini", rotation)[0], "claude")
            start.assert_called_once()
            self.assertEqual(start.call_args.args[3].metadata["task"], original)
            self.assertEqual(start.call_args.kwargs["queue_event_id"], "evt-1")
            self.assertEqual(primary["rotation_redispatch_run_id"], "fallback")
            self.assertEqual(primary["last_error_kind"], "quota/terminal")
            self.assertFalse(supervisor.is_agent_dispatch_paused(self.config, state, "gemini", provider_report=report))

            fallback = failed_run("claude", "fallback")
            for _ in range(3):
                supervisor.poll_workers(self.config, state, report)
                self.assertTrue(supervisor.is_agent_dispatch_paused(self.config, state, "gemini", provider_report=report))
                self.assertFalse(supervisor.dispatch_ready_tasks(self.config, state, report))
            self.assertEqual(queue, [])
            self.assertEqual(fallback["last_error_kind"], "quota/terminal")
            self.assertEqual(evidence.call_count, 2)
            start.assert_called_once()
            self.assertEqual(state["provider_pauses"]["gemini"]["kind"], "quota")

            after = datetime.now(timezone.utc) + timedelta(seconds=901)
            with (mock.patch.object(supervisor, "datetime", wraps=datetime) as runtime_clock,
                  mock.patch("common.datetime", wraps=datetime) as rotation_clock):
                runtime_clock.now.return_value = rotation_clock.now.return_value = after
                self.assertEqual(supervisor.expire_provider_pauses(self.config, state, report), ["gemini"])
                self.assertEqual(supervisor.select_rotation_model(self.config, "gemini", rotation)[0], "gemini")
                for _ in range(3):
                    supervisor.poll_workers(self.config, state, report)
                    supervisor.dispatch_ready_tasks(self.config, state, report)
            self.assertEqual(len(queue), 1)
            self.assertEqual(queue[0]["reason"], "review_ready_dispatch")
            self.assertEqual(queue[0]["target_agent"], "gemini")
            for key in ("id", "candidate_sha", "candidate_generation", "next"):
                self.assertEqual(queue[0]["metadata"]["task"][key], original[key])
            self.assertEqual(task, original)
            start.assert_called_once()
            self.assertEqual(evidence.call_count, 2)

    def test_rotation_flow(self) -> None:
        import contextlib
        # 1) Other pool warm -> cool gemini, redispatch, no lane pause.
        state: dict = {}
        worker = self._worker(slot="gemini")
        req = supervisor.DeliveryRequest(agent_id="gemini", provider="gemini", delivery_mode="antigravity", message="go")
        with contextlib.ExitStack() as es:
            request_for_worker = es.enter_context(
                mock.patch.object(supervisor, "request_for_worker", return_value=req)
            )
            es.enter_context(mock.patch.object(supervisor, "record_worker_evidence", return_value="ev"))
            es.enter_context(mock.patch.object(supervisor, "summarize_worker_failure", return_value=("capacity", "hit your limit")))
            es.enter_context(mock.patch.object(supervisor, "finalize_queue_event_record"))
            es.enter_context(mock.patch.object(supervisor, "terminate_worker_pid", return_value=True))
            es.enter_context(mock.patch.object(supervisor, "write_activity_log"))
            start = es.enter_context(mock.patch.object(supervisor, "start_worker_for_request", return_value=(True, "gemini-run-2", None)))
            handled = supervisor.maybe_rotate_antigravity_lane(
                self.config, state, {}, worker, {"kind": "capacity"}, "hit your limit", authorized=True
            )
            handled_again = supervisor.maybe_rotate_antigravity_lane(
                self.config, state, {}, worker, {"kind": "capacity"}, "hit your limit", authorized=True
            )
        self.assertTrue(handled)
        self.assertTrue(handled_again)
        self.assertEqual(worker["status"], "rotated")
        start.assert_called_once()
        request_for_worker.assert_called_once()
        # gemini slot recorded as cooling; lane NOT paused.
        cooldowns = load_rotation_cooldowns(self.config, "gemini")
        self.assertGreater(cooldowns["gemini_until"], 0)
        self.assertEqual(cooldowns["claude_until"], 0)
        self.assertNotIn("gemini", supervisor.provider_pause_registry(state))

        # 2) Now the fallback (claude) pool also exhausts -> both cooling -> pause lane.
        worker2 = self._worker(slot="claude")
        with contextlib.ExitStack() as es:
            es.enter_context(mock.patch.object(supervisor, "request_for_worker", return_value=req))
            es.enter_context(mock.patch.object(supervisor, "summarize_worker_failure", return_value=("capacity", "hit your limit")))
            es.enter_context(mock.patch.object(supervisor, "terminate_worker_pid", return_value=True))
            es.enter_context(mock.patch.object(supervisor, "write_activity_log"))
            fin = es.enter_context(mock.patch.object(supervisor, "finalize_terminal_worker_outcome"))
            start = es.enter_context(mock.patch.object(supervisor, "start_worker_for_request", return_value=(True, "x", None)))
            handled2 = supervisor.maybe_rotate_antigravity_lane(
                self.config, state, {}, worker2, {"kind": "capacity"}, "hit your limit", authorized=True
            )
        self.assertTrue(handled2)
        start.assert_not_called()  # both cooling: no redispatch, real pause instead
        fin.assert_called_once()   # delegates to normal terminal handling (reassign/finalize)
        self.assertIn("gemini", supervisor.provider_pause_registry(state))

    def test_skips_non_antigravity_lane(self) -> None:
        state: dict = {}
        worker = {"run_id": "c1", "agent_id": "codex", "provider": "codex", "task_id": "T", "metadata": {}}
        handled = supervisor.maybe_rotate_antigravity_lane(
            self.config, state, {}, worker, {"kind": "quota_terminal"}, "you have no quota", authorized=True
        )
        self.assertFalse(handled)

    def test_skips_when_rotation_disabled(self) -> None:
        cfg = json.loads(json.dumps(self.config))
        cfg["providers"]["gemini"]["antigravity"]["model_rotation"]["enabled"] = False
        state: dict = {}
        handled = supervisor.maybe_rotate_antigravity_lane(
            cfg, state, {}, self._worker(), {"kind": "capacity"}, "hit your limit", authorized=True
        )
        self.assertFalse(handled)

    def test_skips_unauthorized_and_wrong_kind(self) -> None:
        state: dict = {}
        self.assertFalse(
            supervisor.maybe_rotate_antigravity_lane(
                self.config, state, {}, self._worker(), {"kind": "capacity"}, "x", authorized=False
            )
        )
        self.assertFalse(
            supervisor.maybe_rotate_antigravity_lane(
                self.config, state, {}, self._worker(), {"kind": "auth"}, "401", authorized=True
            )
        )

    def test_h2_rotation_blocked_by_disk_guard_keeps_event_queued_without_pausing_lane(self) -> None:
        import contextlib
        from control_plane.infra.runtime_repo import _rebuild_queue_records

        root = self.rot_file.parent / "h2-repo"
        root.mkdir(parents=True, exist_ok=True)
        (root / "ai-status.json").write_text('{"tasks":[{"id":"T-1","status":"in_progress","owner":"Gemini"}]}', encoding="utf-8")
        (root / "ai-activity-log.jsonl").write_text("", encoding="utf-8")
        cfg = json.loads(json.dumps(self.config))
        cfg["paths"].update({
            "state_file": str(root / ".orchestrator/state.json"),
            "status_file": str(root / "ai-status.json"),
            "activity_log": str(root / "ai-activity-log.jsonl"),
        })
        cfg["supervisor"] = {"disk_guard": {"enabled": True, "min_free_gb": 5.0}}

        worker = self._worker(slot="gemini")
        req = supervisor.DeliveryRequest(
            agent_id="gemini", provider="gemini", delivery_mode="antigravity", message="go", task_id="T-1"
        )
        queue_event = {
            "event_id": "evt-1",
            "task_id": "T-1",
            "target_agent": "gemini",
            "target_display_name": "Gemini",
            "provider": "gemini",
            "reason": "owned_in_progress_dispatch",
            "message": "go",
            "metadata": {"task": {"id": "T-1", "status": "in_progress", "owner": "Gemini"}},
        }
        state: dict = {
            "workers": {"gemini-run-1": worker},
            "queue": {"events": {"evt-1": {"status": "started", "run_id": "gemini-run-1", "attempt_count": 1}}},
        }
        low_usage = types.SimpleNamespace(total=60 * 1024 ** 3, used=58 * 1024 ** 3, free=2 * 1024 ** 3)
        ok_usage = types.SimpleNamespace(total=60 * 1024 ** 3, used=30 * 1024 ** 3, free=30 * 1024 ** 3)
        adapter = mock.Mock()
        adapter.deliver.return_value = DeliveryResult(
            ok=True,
            adapter="test_sink",
            mode="antigravity",
            target="Gemini",
            auto_delivered=True,
            manual_confirmation_required=False,
            run_id="gemini-run-2",
        )

        with contextlib.ExitStack() as es:
            es.enter_context(mock.patch("shutil.disk_usage", return_value=low_usage))
            es.enter_context(mock.patch.object(supervisor, "request_for_worker", return_value=req))
            es.enter_context(mock.patch.object(supervisor, "record_worker_evidence", return_value="ev"))
            es.enter_context(mock.patch.object(supervisor, "summarize_worker_failure", return_value=("capacity", "hit your limit")))
            es.enter_context(mock.patch.object(supervisor, "terminate_worker_pid", return_value=True))
            es.enter_context(mock.patch.object(supervisor, "ensure_task_brief", return_value=None))
            es.enter_context(mock.patch.object(supervisor, "build_adapter", return_value=adapter))
            handled = supervisor.maybe_rotate_antigravity_lane(
                cfg, state, {}, worker, {"kind": "capacity"}, "hit your limit", authorized=True
            )

        self.assertTrue(handled)
        adapter.deliver.assert_not_called()
        cooldowns = load_rotation_cooldowns(cfg, "gemini")
        self.assertGreater(cooldowns["gemini_until"], 0)
        self.assertEqual(cooldowns["claude_until"], 0)
        self.assertNotIn("gemini", supervisor.provider_pause_registry(state))
        self.assertEqual(worker["status"], "rotated", worker)
        evt_rec = state["queue"]["events"]["evt-1"]
        self.assertEqual(evt_rec["status"], "queued", evt_rec)
        self.assertEqual(evt_rec.get("deferred_reason"), "disk_guard", evt_rec)
        self.assertEqual(evt_rec.get("blocked_reason"), "disk_guard:blocked", evt_rec)

        # Reloading runtime state must keep evt-1 queued (not overwrite to completed).
        _rebuild_queue_records(state, [queue_event])
        self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "queued", state["queue"]["events"]["evt-1"])

        # After disk recovery, process_queue dispatches the deferred event once.
        state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
        with (
            mock.patch("shutil.disk_usage", return_value=ok_usage),
            mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
            mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
            mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
            mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
            mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
            mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
            mock.patch.object(supervisor, "load_event_queue", return_value=[queue_event]),
            mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
            mock.patch.object(supervisor, "build_adapter", return_value=adapter),
        ):
            supervisor.maintain_disk_guard(cfg, state)
            supervisor.process_queue(cfg, state, {})
        self.assertFalse(state["disk_guard"]["dispatch_blocked"])
        adapter.deliver.assert_called_once()

    def test_h2_rotation_deferred_event_survives_full_tick_reconcile_and_prune(self) -> None:
        import contextlib
        from control_plane.infra.runtime_repo import _rebuild_queue_records

        for with_retried in (False, True):
            with self.subTest(with_retried=with_retried):
                root = self.rot_file.parent / f"h2-tick-{int(with_retried)}"
                orch = root / ".orchestrator"
                orch.mkdir(parents=True, exist_ok=True)
                (root / "ai-status.json").write_text(
                    '{"tasks":[{"id":"T-1","status":"in_progress","owner":"Gemini"}]}',
                    encoding="utf-8",
                )
                (root / "ai-activity-log.jsonl").write_text("", encoding="utf-8")
                cfg = json.loads(json.dumps(self.config))
                cfg["paths"].update({
                    "state_file": str(orch / "state.json"),
                    "status_file": str(root / "ai-status.json"),
                    "activity_log": str(root / "ai-activity-log.jsonl"),
                    "event_queue": str(orch / "event-queue.jsonl"),
                })
                cfg["supervisor"] = {"disk_guard": {"enabled": True, "min_free_gb": 5.0}}
                cfg["ready_dispatcher"] = {
                    "enabled": True,
                    "active_worker_statuses": ["running", "waiting_approval", "suspended_approval", "manual_pending", "retry_backoff", "stalled", "fallback"],
                }

                worker = self._worker(slot="gemini")
                worker["run_id"] = "gemini-run-1"
                worker["queue_event_id"] = "evt-1"
                workers: dict = {"gemini-run-1": worker}
                if with_retried:
                    workers["gemini-run-0"] = {
                        "run_id": "gemini-run-0",
                        "task_id": "T-1",
                        "agent_id": "gemini",
                        "provider": "gemini",
                        "queue_event_id": "evt-1",
                        "status": "retried",
                        "superseded_by_run_id": "gemini-run-1",
                        "last_event_at": "2026-12-27T00:00:00Z",
                    }
                queue_event = {
                    "event_id": "evt-1",
                    "task_id": "T-1",
                    "target_agent": "gemini",
                    "target_display_name": "Gemini",
                    "provider": "gemini",
                    "reason": "owned_in_progress_dispatch",
                    "message": "go",
                    "metadata": {"task": {"id": "T-1", "status": "in_progress", "owner": "Gemini"}},
                }
                supervisor.queue_repository(cfg).enqueue(queue_event)
                req = supervisor.DeliveryRequest(
                    agent_id="gemini", provider="gemini", delivery_mode="antigravity", message="go", task_id="T-1"
                )
                state: dict = {
                    "workers": workers,
                    "queue": {"events": {"evt-1": {"status": "started", "run_id": "gemini-run-1", "attempt_count": 1}}},
                }
                low_usage = types.SimpleNamespace(total=60 * 1024 ** 3, used=58 * 1024 ** 3, free=2 * 1024 ** 3)
                ok_usage = types.SimpleNamespace(total=60 * 1024 ** 3, used=30 * 1024 ** 3, free=30 * 1024 ** 3)
                adapter = mock.Mock()
                adapter.deliver.return_value = DeliveryResult(
                    ok=True,
                    adapter="test_sink",
                    mode="antigravity",
                    target="Gemini",
                    auto_delivered=True,
                    manual_confirmation_required=False,
                    run_id="gemini-run-2",
                )

                with contextlib.ExitStack() as es:
                    es.enter_context(mock.patch("shutil.disk_usage", return_value=low_usage))
                    es.enter_context(mock.patch.object(supervisor, "request_for_worker", return_value=req))
                    es.enter_context(mock.patch.object(supervisor, "record_worker_evidence", return_value="ev"))
                    es.enter_context(mock.patch.object(supervisor, "summarize_worker_failure", return_value=("capacity", "hit your limit")))
                    es.enter_context(mock.patch.object(supervisor, "terminate_worker_pid", return_value=True))
                    es.enter_context(mock.patch.object(supervisor, "ensure_task_brief", return_value=None))
                    es.enter_context(mock.patch.object(supervisor, "build_adapter", return_value=adapter))
                    handled = supervisor.maybe_rotate_antigravity_lane(
                        cfg, state, {}, worker, {"kind": "capacity"}, "hit your limit", authorized=True
                    )
                    self.assertTrue(handled)
                    _rebuild_queue_records(state, supervisor.load_event_queue(cfg))
                    self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "queued", state["queue"]["events"])
                    supervisor.reconcile_queue_records(cfg, state)
                    self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "queued", state["queue"]["events"])
                    supervisor.prune_event_queue(cfg, state)
                    disk_events = supervisor.load_event_queue(cfg)
                    self.assertEqual([e["event_id"] for e in disk_events], ["evt-1"], disk_events)
                    self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "queued", state["queue"]["events"])

                # Recover disk space and run maintain_disk_guard + process_queue twice.
                state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
                with (
                    mock.patch("shutil.disk_usage", return_value=ok_usage),
                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                    mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                    mock.patch.object(supervisor, "build_adapter", return_value=adapter),
                ):
                    supervisor.maintain_disk_guard(cfg, state)
                    supervisor.reconcile_queue_records(cfg, state)
                    supervisor.prune_event_queue(cfg, state)
                    supervisor.process_queue(cfg, state, {})
                    supervisor.process_queue(cfg, state, {})

                self.assertFalse(state["disk_guard"]["dispatch_blocked"])
                self.assertEqual(adapter.deliver.call_count, 1, f"with_retried={with_retried}")
                self.assertEqual(state["workers"]["gemini-run-1"].get("rotation_redispatch_run_id"), "gemini-run-2")

                # Once the redispatched worker completes, reconcile + prune clears the event.
                state["workers"]["gemini-run-2"]["status"] = "completed"
                state["workers"]["gemini-run-2"]["last_event_at"] = "2026-12-27T01:00:00Z"
                supervisor.reconcile_queue_records(cfg, state)
                supervisor.prune_event_queue(cfg, state)
                self.assertEqual(supervisor.load_event_queue(cfg), [])

                # Stale/done deferred event is still pruned even before recovery.
                stale_event = dict(queue_event, event_id="evt-stale")
                supervisor.queue_repository(cfg).enqueue(stale_event)
                state["workers"]["gemini-stale"] = {
                    "run_id": "gemini-stale",
                    "task_id": "T-1",
                    "agent_id": "gemini",
                    "provider": "gemini",
                    "queue_event_id": "evt-stale",
                    "status": "rotated",
                    "last_event_at": "2026-12-27T00:00:00Z",
                }
                state["queue"]["events"]["evt-stale"] = {"status": "queued", "deferred_reason": "disk_guard", "attempt_count": 1}
                (root / "ai-status.json").write_text('{"tasks":[{"id":"T-1","status":"done","owner":"Gemini"}]}', encoding="utf-8")
                supervisor.prune_event_queue(cfg, state)
                self.assertEqual(supervisor.load_event_queue(cfg), [])

    def test_h2_rotation_waiting_capacity_survives_reconcile_rebuild_and_prune(self) -> None:
        import contextlib
        from control_plane.infra.runtime_repo import _rebuild_queue_records

        for rebuild_mode in ("reconcile", "rebuild"):
            with self.subTest(rebuild_mode=rebuild_mode):
                root = self.rot_file.parent / f"h2-cap-{rebuild_mode}"
                orch = root / ".orchestrator"
                orch.mkdir(parents=True, exist_ok=True)
                (root / "ai-status.json").write_text(
                    '{"tasks":[{"id":"T-1","status":"in_progress","owner":"Gemini"}]}',
                    encoding="utf-8",
                )
                (root / "ai-activity-log.jsonl").write_text("", encoding="utf-8")
                cfg = json.loads(json.dumps(self.config))
                cfg["paths"].update({
                    "state_file": str(orch / "state.json"),
                    "status_file": str(root / "ai-status.json"),
                    "activity_log": str(root / "ai-activity-log.jsonl"),
                    "event_queue": str(orch / "event-queue.jsonl"),
                })
                cfg["supervisor"] = {
                    "disk_guard": {"enabled": True, "min_free_gb": 5.0},
                    "resource_guard": {"enabled": True, "worker_memory_hard_bytes": 2 * 1024 ** 3},
                }
                cfg["ready_dispatcher"] = {
                    "enabled": True,
                    "active_worker_statuses": [
                        "running", "waiting_approval", "suspended_approval",
                        "manual_pending", "retry_backoff", "stalled", "fallback",
                    ],
                }
                worker = self._worker(slot="gemini")
                worker["run_id"] = "gemini-run-1"
                worker["queue_event_id"] = "evt-1"
                queue_event = {
                    "event_id": "evt-1",
                    "task_id": "T-1",
                    "target_agent": "gemini",
                    "target_display_name": "Gemini",
                    "provider": "gemini",
                    "reason": "owned_in_progress_dispatch",
                    "message": "go",
                    "metadata": {"task": {"id": "T-1", "status": "in_progress", "owner": "Gemini"}},
                }
                supervisor.queue_repository(cfg).enqueue(queue_event)
                req = supervisor.DeliveryRequest(
                    agent_id="gemini", provider="gemini", delivery_mode="antigravity", message="go", task_id="T-1"
                )
                state: dict = {
                    "workers": {"gemini-run-1": worker},
                    "queue": {"events": {"evt-1": {"status": "started", "run_id": "gemini-run-1", "attempt_count": 1}}},
                }
                low_usage = types.SimpleNamespace(total=60 * 1024 ** 3, used=58 * 1024 ** 3, free=2 * 1024 ** 3)
                ok_usage = types.SimpleNamespace(total=60 * 1024 ** 3, used=30 * 1024 ** 3, free=30 * 1024 ** 3)
                adapter = mock.Mock()
                adapter.deliver.return_value = DeliveryResult(
                    ok=True,
                    adapter="test_sink",
                    mode="antigravity",
                    target="Gemini",
                    auto_delivered=True,
                    manual_confirmation_required=False,
                    run_id="gemini-run-2",
                )

                with contextlib.ExitStack() as es:
                    es.enter_context(mock.patch("shutil.disk_usage", return_value=low_usage))
                    es.enter_context(mock.patch.object(supervisor, "request_for_worker", return_value=req))
                    es.enter_context(mock.patch.object(supervisor, "record_worker_evidence", return_value="ev"))
                    es.enter_context(mock.patch.object(supervisor, "summarize_worker_failure", return_value=("capacity", "hit your limit")))
                    es.enter_context(mock.patch.object(supervisor, "terminate_worker_pid", return_value=True))
                    es.enter_context(mock.patch.object(supervisor, "ensure_task_brief", return_value=None))
                    es.enter_context(mock.patch.object(supervisor, "build_adapter", return_value=adapter))
                    handled = supervisor.maybe_rotate_antigravity_lane(
                        cfg, state, {}, worker, {"kind": "capacity"}, "hit your limit", authorized=True
                    )
                    self.assertTrue(handled)

                # Recover disk space, apply 3 GiB memory pressure -> waiting_capacity.
                state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
                state["resource_guard"] = {"worker_memory_current_bytes": 3 * 1024 ** 3}
                with (
                    mock.patch("shutil.disk_usage", return_value=ok_usage),
                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                    mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                    mock.patch.object(supervisor, "build_adapter", return_value=adapter),
                ):
                    supervisor.maintain_disk_guard(cfg, state)
                    supervisor.process_queue(cfg, state, {})
                    self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "waiting_capacity", state["queue"]["events"])
                    if rebuild_mode == "reconcile":
                        supervisor.reconcile_queue_records(cfg, state)
                    else:
                        _rebuild_queue_records(state, supervisor.load_event_queue(cfg))
                    supervisor.prune_event_queue(cfg, state)
                    self.assertEqual(state["queue"]["events"].get("evt-1", {}).get("status"), "waiting_capacity", state["queue"]["events"])
                    self.assertEqual([e["event_id"] for e in supervisor.load_event_queue(cfg)], ["evt-1"])

                    # Relieve memory pressure and expire retry timer -> delivered exactly once.
                    state["resource_guard"]["worker_memory_current_bytes"] = 1 * 1024 ** 3
                    state["queue"]["events"]["evt-1"]["next_retry_at"] = "2026-01-01T00:00:00Z"
                    supervisor.process_queue(cfg, state, {})
                    supervisor.process_queue(cfg, state, {})
                    self.assertEqual(adapter.deliver.call_count, 1, f"rebuild_mode={rebuild_mode}")

                # Completed redispatch clears the queue event.
                state["workers"]["gemini-run-2"]["status"] = "completed"
                state["workers"]["gemini-run-2"]["last_event_at"] = "2026-12-27T01:00:00Z"
                supervisor.reconcile_queue_records(cfg, state)
                supervisor.prune_event_queue(cfg, state)
                self.assertEqual(supervisor.load_event_queue(cfg), [])

                # Done/stale waiting_capacity event is pruned.
                stale_event = dict(queue_event, event_id="evt-stale-cap")
                supervisor.queue_repository(cfg).enqueue(stale_event)
                state["workers"]["gemini-stale-cap"] = {
                    "run_id": "gemini-stale-cap",
                    "task_id": "T-1",
                    "agent_id": "gemini",
                    "provider": "gemini",
                    "queue_event_id": "evt-stale-cap",
                    "status": "rotated",
                    "last_event_at": "2026-12-27T00:00:00Z",
                }
                state["queue"]["events"]["evt-stale-cap"] = {"status": "waiting_capacity", "attempt_count": 1}
                (root / "ai-status.json").write_text('{"tasks":[{"id":"T-1","status":"done","owner":"Gemini"}]}', encoding="utf-8")
                supervisor.prune_event_queue(cfg, state)
                self.assertEqual(supervisor.load_event_queue(cfg), [])


class ChairApprovalBoundaryTests(unittest.TestCase):
    """What the chairman may wave through.

    An approval only exists because `classify_command` said `defer` — "I cannot
    tell, ask someone". Gating the chairman on `classify_command(...) == "allow"`
    therefore let it approve only what would already have run unreviewed, and
    every gap in the pattern set became a permanent deadlock: 149 of 273
    recorded denials carry the chairman's own read-only justification.
    """

    def _bash(self, command: str) -> dict:
        return {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "risk_class": "needs_review",
        }

    def test_unrecognised_read_only_commands_are_the_chairs_to_approve(self) -> None:
        # Exactly the commands that had two workers suspended for 81 minutes.
        for command in (
            'git cat-file -t fc426709 2>&1; echo "---"; git branch -a --contains fc426709 | head',
            "timeout 900 pnpm exec vitest run tests/unit/tenant-partner.service.test.ts 2>&1 | tail -40",
            "./node_modules/.bin/vitest run tests/unit/x.test.ts",
        ):
            self.assertTrue(
                supervisor._approval_is_routine_safe(self._bash(command)), command
            )

    def test_denied_patterns_stay_beyond_the_chairs_reach(self) -> None:
        for command in (
            "sudo rm -rf /etc",
            "git reset --hard HEAD~5",
            "echo hi && git reset --hard HEAD~5",
            "rm -rf /",
        ):
            self.assertFalse(
                supervisor._approval_is_routine_safe(self._bash(command)), command
            )

    def test_writes_outside_the_workspace_stay_beyond_reach(self) -> None:
        self.assertFalse(
            supervisor._approval_is_routine_safe(
                self._bash("echo pwned > /home/lupin/.bashrc")
            )
        )

    def test_backticks_stay_beyond_reach(self) -> None:
        # Backticks do not nest and are rare in ordinary usage, so they stay
        # refused. `$(...)` is judged like `$VAR` — see
        # CommandSubstitutionBoundaryTest in test_provider_permissions.
        self.assertFalse(
            supervisor._approval_is_routine_safe(self._bash("echo `rm -rf /tmp/x`"))
        )

    def test_substitution_is_treated_the_same_as_a_plain_variable(self) -> None:
        # `rm` is not a denied pattern — it left the safe set, meaning "needs a
        # decision", not "nobody may permit it". Wrapping it in a substitution
        # must not change that, in either direction.
        self.assertEqual(
            supervisor._approval_is_routine_safe(self._bash("rm -rf /tmp/x")),
            supervisor._approval_is_routine_safe(self._bash("echo $(rm -rf /tmp/x)")),
        )

    def test_denied_patterns_inside_a_substitution_stay_beyond_reach(self) -> None:
        for command in ("echo $(rm -rf /)", "x=$(sudo cat /etc/shadow)"):
            self.assertFalse(
                supervisor._approval_is_routine_safe(self._bash(command)), command
            )

    def test_broad_git_push_stays_beyond_reach(self) -> None:
        self.assertFalse(
            supervisor._approval_is_routine_safe(
                self._bash("git push --force origin main")
            )
        )

    def test_ordinary_git_push_remains_approvable(self) -> None:
        self.assertTrue(
            supervisor._approval_is_routine_safe(
                self._bash("git push origin feature-branch")
            )
        )


class ChairDecisionMalformedJsonTests(unittest.TestCase):
    """A bad decision packet must fail the review, not the supervisor.

    A chairman wrote shell single-quote escaping straight into a JSON string.
    `load_json` raises on malformed content by design — right for machine truth,
    where substituting a default would lose state — but a decision packet is
    model output. The decoder escaped `refresh_chair_review_state`, killed the
    process a second after start, and since the file is re-read on every restart
    systemd burned its restart budget and gave up. The fleet was down nine hours
    with no alert.
    """

    # The packet that took the supervisor down: shell single-quote escaping
    # (backslash-apostrophe) written straight into a JSON string value, which
    # JSON does not accept as an escape.
    MALFORMED = (
        "{\n"
        '  "version": 1,\n'
        '  "reason": "Executing ' + chr(92) + chr(39) + 'test_*.py' + chr(92) + chr(39) + ' is read-only."\n'
        "}\n"
    )

    def test_load_json_still_raises_for_machine_truth(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "state.json"
            path.write_text(self.MALFORMED, encoding="utf-8")
            with self.assertRaises(json.JSONDecodeError):
                supervisor.load_json(path, default={})

    def test_a_malformed_packet_fails_the_review_and_not_the_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            review_dir = root / "chair-reviews"
            review_dir.mkdir(parents=True, exist_ok=True)
            markdown_path = review_dir / "20260805T150630Z-gemini2.md"
            json_path = review_dir / "20260805T150630Z-gemini2.json"
            markdown_path.write_text("# Review\n", encoding="utf-8")
            json_path.write_text(self.MALFORMED, encoding="utf-8")

            config = {
                "schema": {
                    "tasks_path": "tasks",
                    "task_id_field": "id",
                    "status_field": "status",
                    "assignee_field": "owner",
                    "reviewer_field": "reviewer",
                },
                "paths": {
                    "status_file": str(root / "ai-status.json"),
                    "state_file": str(root / "state.json"),
                    "approval_queue": str(root / "approval-queue.json"),
                    "activity_log": str(root / "activity-log.jsonl"),
                    "event_queue": str(root / "event-queue.jsonl"),
                },
                "chair_review": {"enabled": True, "cooldown_seconds": 900},
            }
            (root / "ai-status.json").write_text('{"tasks": []}\n', encoding="utf-8")
            (root / "activity-log.jsonl").write_text("", encoding="utf-8")
            (root / "event-queue.jsonl").write_text("", encoding="utf-8")
            state = {
                "queue": {"events": {"evt-chair": {"status": "completed"}}},
                "workers": {},
                "chair_review": {
                    "active_review": {
                        "agent_id": "gemini2",
                        "agent": "Gemini2",
                        "reason": "approval_triage",
                        "queue_event_id": "evt-chair",
                        "markdown_path": str(markdown_path),
                        "json_path": str(json_path),
                    }
                },
            }

            with mock.patch.object(
                supervisor,
                "safe_load_approval_state",
                return_value={"pending": [], "history": []},
            ):
                changed = supervisor.refresh_chair_review_state(
                    config, state, provider_report={}
                )

            # The review is discarded so the chairman can run again, rather than
            # the packet being re-read into the same crash on every tick.
            self.assertTrue(changed)
            self.assertIsNone(state["chair_review"].get("active_review"))

            logged = (root / "activity-log.jsonl").read_text(encoding="utf-8")
            self.assertIn("not valid JSON", logged)


class ReviewDispatchSkipTests(unittest.TestCase):
    """DEV-29 sat in review with nothing on record saying what held it.

    Board, event queue, activity log and runtime state are real files, and every
    tick loads, dispatches and saves as the supervisor does. No worker process
    is ever started.
    """

    SHA = "57ff3b4cd707f1f25964d5c0e09cdd39829a71d6"

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = {
            "paths": {
                "status_file": str(self.root / "board.json"),
                "event_queue": str(self.root / "events.jsonl"),
                "activity_log": str(self.root / "activity.jsonl"),
                "task_brief_dir": str(self.root / "briefs"),
                "state_file": str(self.root / "state.json"),
            },
            "agents": {
                name.lower(): {"id": name.lower(), "display_name": name, "provider": name.lower()}
                for name in ("Claude", "Claude2")
            },
            "providers": {},
            "ready_dispatcher": {"max_tasks_per_agent": 2},
        }
        self.card = {
            "id": "DEV-29", "status": "review", "owner": "Claude", "reviewer": "Claude2",
            "candidate_sha": self.SHA, "depends_on": [], "last_update": "2026-12-23T11:09:04Z",
        }
        self.tasks = [self.card]
        self.state = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}

    def tick(self, provider_report=None):
        Path(self.config["paths"]["status_file"]).write_text(json.dumps({"tasks": self.tasks}))
        supervisor.save_runtime_state(self.config, self.state)
        state = supervisor.load_runtime_state(self.config)
        supervisor.dispatch_ready_tasks(self.config, state, provider_report or {})
        supervisor.save_runtime_state(self.config, state)
        self.state = supervisor.load_runtime_state(self.config)
        return self.state["ready_dispatcher"].get("review_skips", {}).get("DEV-29")

    def logged(self, kind="review_dispatch_skipped"):
        path = Path(self.config["paths"]["activity_log"])
        lines = path.read_text().splitlines() if path.exists() else []
        return [entry for entry in map(json.loads, lines) if entry["type"] == kind]

    def queued(self):
        return supervisor.load_event_queue(self.config)

    def worker(self, run_id="run-1", task_id="DEV-29", status="waiting_approval", **extra):
        self.state["workers"][run_id] = {
            "run_id": run_id, "agent_id": "claude2", "task_id": task_id, "status": status, **extra,
        }

    def cooldown(self):
        self.worker("run-old", status="completed", terminal_outcome="progress",
                    completed_at="2026-01-01T00:00:00Z", redispatch_after="2998-01-01T00:00:00Z")
        self.worker("run-new", status="completed", terminal_outcome="progress",
                    completed_at="2026-01-02T00:00:00Z", redispatch_after="2999-01-01T00:00:00Z")

    def queue_event(self):
        Path(self.config["paths"]["event_queue"]).write_text(json.dumps({
            "event_id": "evt-1", "event_key": "k", "task_id": "DEV-29", "target_agent": "claude2",
        }) + "\n")

    def chair(self):
        self.state["failure_streaks"] = {"DEV-29:reviewer": {
            "agent": "Claude2", "awaiting_chair": True, "count": 2, "last_worker_run_id": "run-dead",
        }}

    def fill_lane(self):
        self.worker("run-a", "OTHER-A", "running")
        self.worker("run-b", "OTHER-B", "stalled")

    def pause_lane(self):
        self.state["provider_pauses"] = {"claude2": {
            "lane_id": "claude2", "scope": "lane", "kind": "quota", "resume_at": 32503680000.0,
        }}

    def test_every_skip_is_readable_from_state_with_its_own_reason(self) -> None:
        cases = {
            "redispatch_cooldown": (self.cooldown, {
                "run_id": "run-new", "worker_status": "completed", "expires_at": "2999-01-01T00:00:00Z"}),
            "worker_occupied": (self.worker, {"occupants": [
                {"run_id": "run-1", "worker_status": "waiting_approval", "task_id": "DEV-29"}]}),
            "pending_event": (self.queue_event, {"pending_events": [
                {"event_id": "evt-1", "status": "queued", "task_id": "DEV-29", "next_retry_at": None}]}),
            "reviewer_ineligible": (lambda: self.card.update(eligible_agents=["Claude"]), {}),
            "awaiting_chair": (self.chair, {"run_id": "run-dead", "failure_count": 2}),
            "lane_full": (self.fill_lane, {"capacity": 2, "pending_events": [], "occupants": [
                {"run_id": "run-a", "worker_status": "running", "task_id": "OTHER-A"},
                {"run_id": "run-b", "worker_status": "stalled", "task_id": "OTHER-B"}]}),
            "lane_paused": (self.pause_lane, {
                "auth_ready": None, "model_cooldowns": {},
                "pauses": [{"kind": "quota", "resume_at": 32503680000.0}]}),
        }
        for reason, (arrange, details) in cases.items():
            with self.subTest(reason=reason):
                self.setUp()
                arrange()
                before = self.queued()
                skip = self.tick()
                self.assertTrue(skip.pop("since"))
                self.assertEqual(skip, {
                    "task_id": "DEV-29", "reviewer": "Claude2", "candidate_sha": self.SHA,
                    "reason": reason, **details,
                })
                for _ in range(3):
                    self.tick()
                self.assertEqual(self.queued(), before)
                self.assertEqual([entry["reason"] for entry in self.logged()], [reason])

    def test_a_card_held_by_its_own_worker_says_so_even_when_the_lane_is_full(self) -> None:
        self.config["ready_dispatcher"]["max_tasks_per_agent"] = 1
        self.worker()
        self.assertEqual(self.tick()["reason"], "worker_occupied")

    def test_paused_antigravity_lane_reports_both_model_cooldowns(self) -> None:
        self.config["agents"]["claude2"]["adapter"] = "antigravity"
        self.config["providers"]["claude2"] = {"antigravity": {"model_rotation": {
            "enabled": True, "primary": "gemini", "fallback": "claude"}}}
        rotation = self.root / "antigravity-rotation.json"
        self.config["paths"]["antigravity_rotation"] = str(rotation)
        rotation.write_text(json.dumps(
            {"claude2": {"gemini_until": 32503680000, "claude_until": 32503680001}}))
        skip = self.tick()
        self.assertEqual(skip["reason"], "lane_paused")
        self.assertEqual(skip["model_cooldowns"],
                         {"gemini_until": 32503680000.0, "claude_until": 32503680001.0})

    def test_repeats_are_silent_until_the_reason_or_candidate_changes(self) -> None:
        self.worker()
        first = self.tick()
        state_file = Path(self.config["paths"]["state_file"])
        written = state_file.stat().st_mtime_ns
        for _ in range(3):
            self.assertEqual(self.tick(), first)
        # An idle tick must leave the document untouched, or it is rewritten every tick.
        self.assertEqual(state_file.stat().st_mtime_ns, written)
        self.state["workers"]["run-1"]["status"] = "stalled"
        self.assertEqual(self.tick()["occupants"][0]["worker_status"], "stalled")
        self.assertEqual(len(self.logged()), 1)

        self.state["workers"].clear()
        self.chair()
        self.tick()
        self.tick()
        self.card["candidate_sha"] = "a" * 40
        self.tick()
        self.assertEqual([(e["reason"], e["candidate_sha"]) for e in self.logged()], [
            ("worker_occupied", self.SHA), ("awaiting_chair", self.SHA), ("awaiting_chair", "a" * 40)])

    def test_dispatch_clears_the_skip_and_happens_once(self) -> None:
        self.worker()
        self.tick()
        self.state["workers"].clear()
        self.assertIsNone(self.tick())
        self.assertEqual([(e["task_id"], e["target_agent"], e["reason"]) for e in self.queued()],
                         [("DEV-29", "claude2", "review_ready_dispatch")])
        for _ in range(3):
            self.assertEqual(self.tick()["reason"], "pending_event")
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual(len(self.logged("wake_queued")), 1)

    def test_leaving_review_clears_the_skip(self) -> None:
        self.worker()
        self.assertIsNotNone(self.tick())
        self.card["status"] = "integrating"
        self.assertIsNone(self.tick())
        self.card["status"] = "review"
        self.assertIsNotNone(self.tick())
        self.tasks = []
        self.assertIsNone(self.tick())

    def test_a_card_no_lane_looked_at_is_still_accounted_for(self) -> None:
        self.card["reviewer"] = "Codex9"
        self.assertEqual(self.tick()["reason"], "reviewer_lane_missing")
        self.card["reviewer"] = "Claude2"
        self.config["ready_dispatcher"]["max_dispatches_per_tick"] = 1
        self.tasks = [{**self.card, "id": "FIRST"}, self.card]
        self.assertEqual(self.tick()["reason"], "tick_budget_exhausted")
        self.assertEqual([e["task_id"] for e in self.queued()], ["FIRST"])

    def test_next_tick_starts_after_the_lane_served_last(self) -> None:
        self.config["ready_dispatcher"]["max_dispatches_per_tick"] = 1
        self.tasks = [
            {**self.card, "id": task_id, "owner": "Ops", "reviewer": reviewer}
            for task_id, reviewer in (("A1", "Claude"), ("A2", "Claude"), ("B1", "Claude2"))
        ]
        cursors = []
        for _ in range(4):
            self.tick()
            cursors.append(self.state["ready_dispatcher"]["next_agent_cursor"])
        # Restarting from the first lane every tick would drain A2 before B1.
        self.assertEqual([e["task_id"] for e in self.queued()], ["A1", "B1", "A2"])
        self.assertEqual(cursors, [1, 0, 1, 1])

    def test_receipts_are_dropped_only_for_tasks_off_the_board(self) -> None:
        receipt = {"generation": "g1", "keys": ["k1"]}
        self.state["ready_dispatcher"] = {"owner_verifications": {
            "DEV-29": receipt, "FINISHED": receipt, "ARCHIVED": receipt}}
        board = [self.card, {**self.card, "id": "FINISHED", "status": "done"}]
        for tasks, kept in (([], {"DEV-29", "FINISHED", "ARCHIVED"}), (board, {"DEV-29", "FINISHED"})):
            self.tasks = tasks
            self.tick()
            self.assertEqual(self.state["ready_dispatcher"]["owner_verifications"],
                             dict.fromkeys(kept, receipt))


class ExternalGateIdleEscalationTests(unittest.TestCase):
    """A board that can only wait on people must not look like a quiet idle tick."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = {
            "paths": {
                "status_file": str(self.root / "board.json"),
                "event_queue": str(self.root / "events.jsonl"),
                "activity_log": str(self.root / "activity.jsonl"),
                "state_file": str(self.root / "state.json"),
            },
            "agents": {"codex": {"id": "codex", "display_name": "Codex", "provider": "codex"}},
            "providers": {},
        }
        self.card = {
            "id": "EXTERNAL-01", "status": "acceptance", "owner": "Codex", "reviewer": "Claude",
            "external_gate": True, "required_acceptance": ["hosted CI", "merchant sign-off"],
            "acceptance_evidence": {"merchant sign-off": "recorded"},
            "waiting_for": "hosted environment", "depends_on": [],
        }
        self.state = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}

    def tick(self) -> bool:
        Path(self.config["paths"]["status_file"]).write_text(json.dumps({"tasks": [self.card]}))
        return supervisor.dispatch_ready_tasks(self.config, self.state, provider_report={})

    def escalations(self) -> list[dict]:
        path = Path(self.config["paths"]["activity_log"])
        if not path.exists():
            return []
        return [entry for entry in map(json.loads, path.read_text().splitlines())
                if entry["type"] == "external_gate_idle_escalated"]

    def test_escalates_once_then_rearms_only_for_material_gate_change(self) -> None:
        self.assertTrue(self.tick())
        escalation = self.state["supervisor"]["idle_external_gate_escalation"]
        self.assertEqual(escalation["reason_categories"], ["external_gate"])
        self.assertEqual(escalation["affected_tasks"], [{
            "id": "EXTERNAL-01", "status": "acceptance", "blocker": "external_gate",
            "blocking_reason": "hosted environment", "missing_required_acceptance": ["hosted CI"],
        }])
        self.assertEqual(len(self.escalations()), 1)
        supervisor.save_runtime_state(self.config, self.state)
        digest = json.loads((self.root / "state-digest.json").read_text())
        self.assertEqual(digest["supervisor"]["idle_external_gate_escalation"]["signature"],
                         escalation["signature"])
        self.assertFalse(self.tick())
        self.assertEqual(len(self.escalations()), 1)

        self.card["waiting_for"] = "production credential approval"
        self.assertTrue(self.tick())
        self.assertEqual(len(self.escalations()), 2)
        self.assertIn("production credential approval", self.escalations()[-1]["message"])

    def test_external_gate_does_not_become_dispatchable(self) -> None:
        self.tick()
        self.assertEqual(supervisor.load_event_queue(self.config), [])

    def test_clears_stale_escalation_and_rearms_after_leaving_idle_gate(self) -> None:
        self.assertTrue(self.tick())
        self.assertIn("idle_external_gate_escalation", self.state["supervisor"])

        self.card["external_gate"] = False
        self.assertTrue(self.tick())
        self.assertNotIn("idle_external_gate_escalation", self.state["supervisor"])

        self.card["external_gate"] = True
        self.assertTrue(self.tick())
        self.assertEqual(len(self.escalations()), 2)


class BoundedContinuationTests(DispatchEnvironmentIsolation, unittest.TestCase):
    """Bounded auto-continuation creates at most one child task for structured self-completable gaps."""

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.status_file = self.root / "ai-status.json"
        self.config = {
            "paths": {
                "status_file": str(self.status_file),
                "event_queue": str(self.root / "events.jsonl"),
                "activity_log": str(self.root / "activity.jsonl"),
                "state_file": str(self.root / "state.json"),
            },
            "agents": {
                "antigravity": {"id": "antigravity", "display_name": "Antigravity", "provider": "antigravity"},
                "codex": {"id": "codex", "display_name": "Codex", "provider": "codex"},
            },
            "providers": {},
            "supervisor": {
                "bounded_continuation": {
                    "enabled": True,
                    "max_consecutive_tasks": 3,
                }
            },
        }
        self.state = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}

    def _write_board(self, tasks: list[dict], *, archived_task_ids: list[str] | None = None) -> None:
        payload = {
            "sprint": "test-sprint",
            "objective": "Test bounded continuation",
            "tasks": tasks,
            "handoffs": [],
            "blockers": [],
            "agents": [],
            "archived_task_ids": list(archived_task_ids or []),
        }
        self.status_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _read_board(self) -> dict:
        return json.loads(self.status_file.read_text(encoding="utf-8"))

    def _parent(self, **overrides) -> dict:
        parent = {
            "id": "PARENT-01",
            "title": "Held parent task",
            "phase": "Integration",
            "status": "acceptance",
            "owner": "Codex",
            "reviewer": "Antigravity",
            "external_gate": True,
            "depends_on": [],
            "next": "Waiting on external credential approval",
            "required_acceptance": ["real_channels"],
            "acceptance_evidence": {},
            "write_scopes": ["tests/sample/"],
        }
        parent.update(overrides)
        return parent

    def _activity_events(self, event_type: str) -> list[dict]:
        path = Path(self.config["paths"]["activity_log"])
        if not path.exists():
            return []
        return [
            entry for entry in map(json.loads, path.read_text(encoding="utf-8").splitlines())
            if entry.get("type") == event_type
        ]

    def _tick(self, *, config: dict | None = None, state: dict | None = None) -> bool:
        return supervisor.dispatch_ready_tasks(
            config if config is not None else self.config,
            state if state is not None else self.state,
            provider_report={},
        )

    def test_disabled_by_default_escalates_and_creates_no_task(self) -> None:
        example_config = json.loads(
            (Path(__file__).resolve().parent / "config" / "config.example.json").read_text(encoding="utf-8")
        )
        self.assertFalse(example_config["supervisor"]["bounded_continuation"]["enabled"])

        default_config = {k: v for k, v in self.config.items() if k != "supervisor"}
        parent = self._parent(
            continuation_gaps=[
                {"id": "gap-1", "title": "Add isolated unit check", "status": "open", "requires_external": False},
            ]
        )
        self._write_board([parent])

        self.assertTrue(self._tick(config=default_config))
        board = self._read_board()
        self.assertEqual([t["id"] for t in board["tasks"]], ["PARENT-01"])
        self.assertEqual(supervisor.load_event_queue(default_config), [])
        self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), 1)
        self.assertEqual(self._activity_events("bounded_continuation_task_created"), [])

    def test_enabled_creates_one_continuation_task_and_keeps_external_gate_undispatched(self) -> None:
        from control_plane.domain.bounded_continuation import continuation_task_id

        parent = self._parent(
            continuation_gaps=[
                {"id": "gap-ext", "title": "Carrier account sign-off", "status": "open", "requires_external": True},
                {"id": "gap-1", "title": "Add timeout unit test", "status": "open", "requires_external": False},
                {"id": "gap-2", "title": "Add retry unit test", "status": "open", "requires_external": False},
            ]
        )
        self._write_board([parent])

        expected_id = continuation_task_id("PARENT-01", "gap-1")
        self.assertTrue(self._tick())
        board = self._read_board()
        tasks_by_id = {t["id"]: t for t in board["tasks"]}
        self.assertEqual(set(tasks_by_id), {"PARENT-01", expected_id})
        child = tasks_by_id[expected_id]
        self.assertTrue(child["auto_generated"])
        self.assertEqual(child["continuation_parent"], "PARENT-01")
        self.assertEqual(child["continuation_gap_id"], "gap-1")
        self.assertTrue(child["mutates_canonical"])
        self.assertFalse(child["external_gate"])
        self.assertNotEqual(child["owner"], child["reviewer"])
        self.assertEqual(child["owner"], "Antigravity")
        self.assertEqual(len(self._activity_events("bounded_continuation_task_created")), 1)
        self.assertNotIn("idle_external_gate_escalation", self.state.get("supervisor", {}))

        # Tick 2 dispatches ONLY the child continuation task and does NOT open gap-2.
        self._tick()
        board_after = self._read_board()
        self.assertEqual({t["id"] for t in board_after["tasks"]}, {"PARENT-01", expected_id})
        queued = supervisor.load_event_queue(self.config)
        self.assertTrue(all(ev.get("task_id") == expected_id for ev in queued))
        self.assertFalse(any(ev.get("task_id") == "PARENT-01" for ev in queued))

    def test_no_structured_gaps_or_only_external_gaps_escalates_without_creating_task(self) -> None:
        # Case 1: free-text next without continuation_gaps
        self._write_board([self._parent(next="Still need to add tests for X")])
        self.assertTrue(self._tick())
        self.assertEqual([t["id"] for t in self._read_board()["tasks"]], ["PARENT-01"])
        supervisor.save_runtime_state(self.config, self.state)
        digest = json.loads((self.root / "state-digest.json").read_text(encoding="utf-8"))
        esc = digest["supervisor"]["idle_external_gate_escalation"]
        self.assertEqual(esc["bounded_continuation"]["assessments"][0]["reason"], "no_structured_gaps")
        self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), 1)

        # Case 2: only requires_external=True open gaps remain
        self._write_board([
            self._parent(
                continuation_gaps=[
                    {"id": "gap-ext", "title": "Real carrier credentials", "status": "open", "requires_external": True},
                ]
            )
        ])
        self.assertTrue(self._tick())
        self.assertEqual([t["id"] for t in self._read_board()["tasks"]], ["PARENT-01"])
        supervisor.save_runtime_state(self.config, self.state)
        digest2 = json.loads((self.root / "state-digest.json").read_text(encoding="utf-8"))
        esc2 = digest2["supervisor"]["idle_external_gate_escalation"]
        self.assertEqual(esc2["bounded_continuation"]["assessments"][0]["reason"], "only_external_gaps_remaining")
        self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), 2)

    def test_no_progress_after_continuation_done_stops_and_escalates(self) -> None:
        from control_plane.domain.bounded_continuation import continuation_task_id

        parent = self._parent(
            continuation_gaps=[
                {"id": "gap-1", "title": "Add timeout unit test", "status": "open", "requires_external": False},
                {"id": "gap-2", "title": "Add retry unit test", "status": "open", "requires_external": False},
            ]
        )
        self._write_board([parent])
        self.assertTrue(self._tick())
        child_id = continuation_task_id("PARENT-01", "gap-1")

        board = self._read_board()
        for task in board["tasks"]:
            if task["id"] == child_id:
                task["status"] = "done"
        self._write_board(board["tasks"])

        self.assertTrue(self._tick())
        board_after = self._read_board()
        self.assertEqual({t["id"] for t in board_after["tasks"]}, {"PARENT-01", child_id})
        esc = self.state["supervisor"]["idle_external_gate_escalation"]
        self.assertEqual(esc["bounded_continuation"]["assessments"][0]["reason"], "gap_no_progress")
        self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), 1)

        # Repeated idle tick must stay deduped.
        self.assertFalse(self._tick())
        self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), 1)

    def test_consecutive_cap_and_restart_idempotency(self) -> None:
        from control_plane.domain.bounded_continuation import continuation_task_id

        self.config["supervisor"]["bounded_continuation"]["max_consecutive_tasks"] = 2
        parent = self._parent(
            continuation_gaps=[
                {"id": "gap-1", "title": "Gap 1", "status": "open", "requires_external": False},
                {"id": "gap-2", "title": "Gap 2", "status": "open", "requires_external": False},
                {"id": "gap-3", "title": "Gap 3", "status": "open", "requires_external": False},
            ]
        )
        self._write_board([parent])

        # Tick 1 creates gap-1; save + reload runtime state (restart) does not duplicate while open.
        self.assertTrue(self._tick())
        child1_id = continuation_task_id("PARENT-01", "gap-1")
        supervisor.save_runtime_state(self.config, self.state)
        reloaded = supervisor.load_runtime_state(self.config)
        self._tick(state=reloaded)
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child1_id})

        # Complete child 1 and mark gap-1 done -> creates gap-2.
        board = self._read_board()
        for task in board["tasks"]:
            if task["id"] == child1_id:
                task["status"] = "done"
            if task["id"] == "PARENT-01":
                task["continuation_gaps"][0]["status"] = "done"
        self._write_board(board["tasks"])
        self.assertTrue(self._tick(state=reloaded))
        child2_id = continuation_task_id("PARENT-01", "gap-2")
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child1_id, child2_id})

        # Complete child 2, mark gap-2 done, archive child 1, wipe runtime state -> hits cap, no gap-3.
        board = self._read_board()
        remaining = []
        for task in board["tasks"]:
            if task["id"] == child1_id:
                continue
            if task["id"] == child2_id:
                task["status"] = "done"
            if task["id"] == "PARENT-01":
                task["continuation_gaps"][1]["status"] = "done"
            remaining.append(task)
        self._write_board(remaining, archived_task_ids=[child1_id])
        fresh_state = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}

        self.assertTrue(self._tick(state=fresh_state))
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child2_id})
        esc = fresh_state["supervisor"]["idle_external_gate_escalation"]
        self.assertEqual(esc["bounded_continuation"]["assessments"][0]["reason"], "consecutive_limit_reached")
        self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), 1)

    def test_external_gate_dispatch_eligibility_unchanged(self) -> None:
        from control_plane.domain.dispatch_policy import ReadyDispatchPolicy, resolve_dispatch_target

        parent = self._parent(
            continuation_gaps=[
                {"id": "gap-1", "title": "Gap 1", "status": "open", "requires_external": False},
            ]
        )
        decision = resolve_dispatch_target(parent, {parent["id"]: parent}, ReadyDispatchPolicy.from_config(self.config))
        self.assertIsNone(decision)
        self._write_board([parent])
        self._tick()
        queued = supervisor.load_event_queue(self.config)
        self.assertFalse(any(ev.get("task_id") == "PARENT-01" for ev in queued))

    def test_no_progress_when_gap_removed_archived_or_superseded_stops_and_escalates(self) -> None:
        from control_plane.domain.bounded_continuation import continuation_task_id

        child_a_id = continuation_task_id("PARENT-01", "gap-A")
        child_b_id = continuation_task_id("PARENT-01", "gap-B")

        # Sub-scenario 1a: child A done, parent removes gap-A instead of marking done -> stop & escalate, no gap-B.
        parent = self._parent(
            continuation_gaps=[
                {"id": "gap-A", "title": "Gap A", "status": "open", "requires_external": False},
                {"id": "gap-B", "title": "Gap B", "status": "open", "requires_external": False},
            ]
        )
        state_1a = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}
        self._write_board([parent])
        self.assertTrue(self._tick(state=state_1a))
        board = self._read_board()
        for task in board["tasks"]:
            if task["id"] == child_a_id:
                task["status"] = "done"
            if task["id"] == "PARENT-01":
                task["continuation_gaps"] = [
                    {"id": "gap-B", "title": "Gap B", "status": "open", "requires_external": False},
                ]
        self._write_board(board["tasks"])
        self.assertTrue(self._tick(state=state_1a))
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child_a_id})
        esc_1a = state_1a["supervisor"]["idle_external_gate_escalation"]
        self.assertEqual(esc_1a["bounded_continuation"]["assessments"][0]["reason"], "gap_no_progress")
        self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), 1)

        # Sub-scenario 1b: child A archived, empty runtime state, parent removed gap-A -> stop & escalate, no gap-B.
        parent_removed = self._parent(
            continuation_gaps=[
                {"id": "gap-B", "title": "Gap B", "status": "open", "requires_external": False},
            ]
        )
        state_1b = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}
        self._write_board([parent_removed], archived_task_ids=[child_a_id])
        self.assertTrue(self._tick(state=state_1b))
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01"})
        esc_1b = state_1b["supervisor"]["idle_external_gate_escalation"]
        self.assertEqual(esc_1b["bounded_continuation"]["assessments"][0]["reason"], "gap_no_progress")
        self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), 2)

        # Sub-scenario 1c: child A superseded while gap-A remains open -> stop & escalate, no gap-B.
        state_1c = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}
        self._write_board([parent])
        self.assertTrue(self._tick(state=state_1c))
        board = self._read_board()
        for task in board["tasks"]:
            if task["id"] == child_a_id:
                task["status"] = "superseded"
        self._write_board(board["tasks"])
        self.assertTrue(self._tick(state=state_1c))
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child_a_id})
        esc_1c = state_1c["supervisor"]["idle_external_gate_escalation"]
        self.assertEqual(esc_1c["bounded_continuation"]["assessments"][0]["reason"], "gap_no_progress")
        self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), 3)

        # Sub-scenario 1d (positive): explicit done for gap-A allows creating child B (live done and archived).
        parent_done_a = self._parent(
            continuation_gaps=[
                {"id": "gap-A", "title": "Gap A", "status": "done", "requires_external": False},
                {"id": "gap-B", "title": "Gap B", "status": "open", "requires_external": False},
            ]
        )
        board = self._read_board()
        for task in board["tasks"]:
            if task["id"] == child_a_id:
                task["status"] = "done"
            if task["id"] == "PARENT-01":
                task["continuation_gaps"] = parent_done_a["continuation_gaps"]
        self._write_board(board["tasks"])
        self.assertTrue(self._tick(state=state_1c))
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child_a_id, child_b_id})

        state_1d_arch = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}
        self._write_board([parent_done_a], archived_task_ids=[child_a_id])
        self.assertTrue(self._tick(state=state_1d_arch))
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child_b_id})

    def test_stale_snapshot_cannot_bypass_external_requirement_or_single_open_limit(self) -> None:
        from control_plane.domain.bounded_continuation import continuation_task_id
        from control_plane.domain.dispatch_policy import ReadyDispatchPolicy, external_gate_idle_escalation
        from control_plane.usecases.chair_review_policy import blocked_task_holds_delivery

        child_a_id = continuation_task_id("PARENT-01", "gap-A")
        child_b_id = continuation_task_id("PARENT-01", "gap-B")
        policy = ReadyDispatchPolicy.from_config(self.config)

        # Interleaving 2a: stale snapshot thinks gap-A is requires_external=False, on-disk board flips it to True.
        parent = self._parent(
            continuation_gaps=[
                {"id": "gap-A", "title": "Gap A", "status": "open", "requires_external": False},
                {"id": "gap-B", "title": "Gap B", "status": "open", "requires_external": False},
            ]
        )
        self._write_board([parent])
        old_status = supervisor.load_status(self.config)
        old_tasks = old_status["tasks"]
        old_task_map = supervisor.task_index_from_status(self.config, old_status)
        old_idle = external_gate_idle_escalation(
            old_tasks,
            old_task_map,
            policy,
            holds_delivery=blocked_task_holds_delivery,
        )
        self.assertIsNotNone(old_idle)

        updated_parent = self._parent(
            continuation_gaps=[
                {"id": "gap-A", "title": "Gap A", "status": "open", "requires_external": True},
                {"id": "gap-B", "title": "Gap B", "status": "open", "requires_external": False},
            ]
        )
        self._write_board([updated_parent])

        created, report = supervisor.maybe_create_bounded_continuation_task(
            self.config,
            self.state,
            old_status,
            old_tasks,
            old_task_map,
            old_idle,
            {},
        )
        self.assertFalse(created)
        self.assertIsNotNone(report)
        self.assertEqual(report["assessments"][0]["reason"], "stale_snapshot")
        self.assertEqual([t["id"] for t in self._read_board()["tasks"]], ["PARENT-01"])
        self.assertFalse(self.state.get("supervisor", {}).get("bounded_continuation"))

        # Fresh tick sees the latest board and creates child_B (not child_A).
        self.assertTrue(self._tick())
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child_b_id})

        # Interleaving 2b: save stale snapshot (A before B), reverse board to B before A and tick to open B,
        # then replay stale snapshot -> must NOT also open A.
        self._write_board([parent])
        old_status_2b = supervisor.load_status(self.config)
        old_tasks_2b = old_status_2b["tasks"]
        old_task_map_2b = supervisor.task_index_from_status(self.config, old_status_2b)
        old_idle_2b = external_gate_idle_escalation(
            old_tasks_2b,
            old_task_map_2b,
            policy,
            holds_delivery=blocked_task_holds_delivery,
        )
        reversed_parent = self._parent(
            continuation_gaps=[
                {"id": "gap-B", "title": "Gap B", "status": "open", "requires_external": False},
                {"id": "gap-A", "title": "Gap A", "status": "open", "requires_external": False},
            ]
        )
        self._write_board([reversed_parent])
        self.assertTrue(self._tick(state={"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}))
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child_b_id})

        fresh_state = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}
        created_2b, report_2b = supervisor.maybe_create_bounded_continuation_task(
            self.config,
            fresh_state,
            old_status_2b,
            old_tasks_2b,
            old_task_map_2b,
            old_idle_2b,
            {},
        )
        self.assertFalse(created_2b)
        self.assertIsNotNone(report_2b)
        self.assertEqual(report_2b["assessments"][0]["reason"], "stale_snapshot")
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", child_b_id})
        self.assertNotIn(child_a_id, {t["id"] for t in self._read_board()["tasks"]})

    def test_preserves_commas_in_gap_acceptance_and_artifacts(self) -> None:
        from control_plane.domain.bounded_continuation import continuation_task_id

        parent = self._parent(
            continuation_gaps=[
                {
                    "id": "gap-comma",
                    "title": "Handle commas in lists",
                    "status": "open",
                    "requires_external": False,
                    "acceptance": ["Check a,b", "Verify x, y"],
                    "artifacts": ["docs/a,b.md", "reports/r,1.json"],
                }
            ]
        )
        self._write_board([parent])
        self.assertTrue(self._tick())
        child_id = continuation_task_id("PARENT-01", "gap-comma")
        tasks_by_id = {t["id"]: t for t in self._read_board()["tasks"]}
        child = tasks_by_id[child_id]
        self.assertEqual(child["acceptance"], ["Check a,b", "Verify x, y"])
        self.assertEqual(child["artifacts"], ["docs/a,b.md", "reports/r,1.json"])

    def test_conflicting_duplicate_gap_ids_rejected_in_both_orders_and_in_locked_revalidation(self) -> None:
        from control_plane.domain.bounded_continuation import continuation_task_id
        from control_plane.domain.dispatch_policy import ReadyDispatchPolicy, external_gate_idle_escalation
        from control_plane.usecases.chair_review_policy import blocked_task_holds_delivery

        expected_child_id = continuation_task_id("PARENT-01", "A")

        # Sub-cases 1 & 2: both duplicate orders via _tick must reject and escalate without creating a child.
        for idx, order in enumerate(((False, True), (True, False)), start=1):
            with self.subTest(phase="tick", order=order):
                state = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}
                self._write_board([
                    self._parent(
                        continuation_gaps=[
                            {"id": "A", "title": "A", "status": "open", "requires_external": v}
                            for v in order
                        ]
                    )
                ])
                self.assertTrue(self._tick(state=state))
                self.assertEqual([t["id"] for t in self._read_board()["tasks"]], ["PARENT-01"])
                self.assertEqual(
                    state["supervisor"]["idle_external_gate_escalation"]["bounded_continuation"]["assessments"][0]["reason"],
                    "no_structured_gaps",
                )
                self.assertEqual(len(self._activity_events("external_gate_idle_escalated")), idx)

        # Sub-case 3: locked revalidation when snapshot changes from valid (False,) to conflicting duplicates.
        policy = ReadyDispatchPolicy.from_config(self.config)
        for order in ((False, True), (True, False)):
            with self.subTest(phase="locked_revalidation", order=order):
                self._write_board([
                    self._parent(
                        continuation_gaps=[
                            {"id": "A", "title": "A", "status": "open", "requires_external": False}
                        ]
                    )
                ])
                old_status = supervisor.load_status(self.config)
                old_tasks = old_status["tasks"]
                old_task_map = supervisor.task_index_from_status(self.config, old_status)
                old_idle = external_gate_idle_escalation(
                    old_tasks,
                    old_task_map,
                    policy,
                    holds_delivery=blocked_task_holds_delivery,
                )
                self.assertIsNotNone(old_idle)

                self._write_board([
                    self._parent(
                        continuation_gaps=[
                            {"id": "A", "title": "A", "status": "open", "requires_external": v}
                            for v in order
                        ]
                    )
                ])
                stale_state = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}
                created, report = supervisor.maybe_create_bounded_continuation_task(
                    self.config,
                    stale_state,
                    old_status,
                    old_tasks,
                    old_task_map,
                    old_idle,
                    {},
                )
                self.assertFalse(created)
                self.assertIsNotNone(report)
                self.assertEqual(report["assessments"][0]["reason"], "stale_snapshot")
                self.assertEqual([t["id"] for t in self._read_board()["tasks"]], ["PARENT-01"])
                self.assertFalse(stale_state.get("supervisor", {}).get("bounded_continuation"))

        # Sub-case 4: positive single valid entry (False,) still creates the continuation task.
        pos_state = {"queue": {"events": {}}, "workers": {}, "seen_event_keys": {}}
        self._write_board([
            self._parent(
                continuation_gaps=[
                    {"id": "A", "title": "A", "status": "open", "requires_external": False}
                ]
            )
        ])
        self.assertTrue(self._tick(state=pos_state))
        self.assertEqual({t["id"] for t in self._read_board()["tasks"]}, {"PARENT-01", expected_child_id})
        self.assertNotIn("idle_external_gate_escalation", pos_state.get("supervisor", {}))


class SupervisorTickContainmentTests(unittest.TestCase):
    """One bad tick must not stop the fleet, and a dead loop must not stay quiet.

    A tick touches every subsystem and reads files written by models, workers and
    other tools, so letting an exception leave the loop made availability equal
    to the least robust line on that path. A malformed decision packet stopped
    dispatch for nine hours: the file was re-read on each restart until systemd
    exhausted its restart budget and gave up.
    """

    def _args(self, **overrides):
        defaults = dict(
            config=None,
            poll_interval=0.0,
            once=False,
            no_watch=True,
            replay=False,
            quiet=True,
            verbose=False,
        )
        defaults.update(overrides)
        return types.SimpleNamespace(**defaults)

    def _run_main(self, tick_side_effects, *, config=None, max_ticks=None):
        """Drive main() with run_once replaced, returning (exit_code, call_count)."""
        calls = {"n": 0}

        def fake_run_once(_config, **_kwargs):
            calls["n"] += 1
            if max_ticks is not None and calls["n"] >= max_ticks:
                raise supervisor.SupervisorShutdown(15)
            effect = tick_side_effects(calls["n"])
            if effect is not None:
                raise effect
            return False

        cfg = config or {"paths": {}, "supervisor": {}}
        with (
            mock.patch.object(supervisor, "parse_args", return_value=self._args()),
            mock.patch.object(supervisor, "load_config", return_value=cfg),
            mock.patch.object(supervisor, "run_once", side_effect=fake_run_once),
            mock.patch.object(supervisor, "terminate_older_supervisors"),
            mock.patch.object(supervisor, "install_supervisor_signal_handlers"),
            mock.patch.object(supervisor, "write_supervisor_pid"),
            mock.patch.object(supervisor, "clear_supervisor_pid"),
            mock.patch.object(supervisor, "mark_supervisor_stopped"),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "time") as fake_time,
        ):
            fake_time.sleep.return_value = None
            code = supervisor.main()
        return code, calls["n"]

    def test_a_failing_tick_does_not_stop_the_loop(self) -> None:
        # The first tick raises exactly what took the supervisor down.
        def effects(n):
            if n == 1:
                return json.JSONDecodeError("Invalid \\escape", "{}", 0)
            return None

        code, calls = self._run_main(effects, max_ticks=5)

        self.assertGreater(calls, 1, "the loop stopped on the first failure")
        self.assertEqual(code, 128 + 15)

    def test_recovery_resets_the_failure_count(self) -> None:
        # Alternating failures never reach the limit, so the loop keeps running.
        def effects(n):
            return RuntimeError("boom") if n % 2 else None

        cfg = {"paths": {}, "supervisor": {"tick_failure_limit": 3}}
        code, calls = self._run_main(effects, config=cfg, max_ticks=12)

        self.assertEqual(calls, 12)
        self.assertEqual(code, 128 + 15)

    def test_consecutive_failures_stop_the_loop_deliberately(self) -> None:
        # Spinning silently forever is not better than stopping; stop with a
        # reason so the cause is visible rather than inferred from a crash loop.
        cfg = {"paths": {}, "supervisor": {"tick_failure_limit": 3}}
        code, calls = self._run_main(lambda n: RuntimeError("always"), config=cfg)

        self.assertEqual(calls, 3)
        self.assertEqual(code, 1)

    def test_shutdown_signal_is_still_honoured(self) -> None:
        code, calls = self._run_main(lambda n: None, max_ticks=1)

        self.assertEqual(calls, 1)
        self.assertEqual(code, 128 + 15)


class AntigravityLanePreferenceTests(EvidenceOutputIsolation, unittest.TestCase):
    """Ensure Antigravity and Antigravity2 are first-class preferred candidates."""

    ALL_LANES = (
        "Antigravity",
        "Antigravity2",
        "Claude",
        "Claude2",
        "Codex",
        "Codex2",
        "Gemini",
        "Gemini2",
        "Copilot",
    )

    def setUp(self) -> None:
        super().setUp()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.status_file = self.root / "ai-status.json"
        self.status_file.write_text('{"agents": [], "tasks": []}\n', encoding="utf-8")
        self.rotation_file = self.root / "antigravity-rotation.json"
        self.config: dict = {
            "paths": {
                "status_file": str(self.status_file),
                "antigravity_rotation": str(self.rotation_file),
            },
            "agents": {
                name.lower(): {
                    "id": name.lower(),
                    "display_name": name,
                    "provider": name.lower(),
                    "adapter": "antigravity" if name in {"Antigravity", "Antigravity2"} else name.lower(),
                }
                for name in self.ALL_LANES
            },
            "providers": {
                key: {
                    "antigravity": {
                        "cli": "agy",
                        "model_rotation": {
                            "enabled": True,
                            "primary": "",
                            "fallback": "Claude Sonnet 4.6 (Thinking)",
                            "cooldown_seconds": 900,
                        },
                    }
                }
                for key in ("antigravity", "antigravity2")
            },
        }

    def _provider_report(self, *, auth_ready_map: dict[str, bool] | None = None) -> dict:
        overrides = auth_ready_map or {}
        return {
            "providers": {
                name.lower(): {"auth_ready": overrides.get(name, True)}
                for name in self.ALL_LANES
            }
        }

    def _pause_entry(self, lane_name: str, *, kind: str = "auth") -> dict:
        return {
            "schema": 3,
            "scope": "lane",
            "lane_id": lane_name.lower(),
            "kind": kind,
            "reason": f"{lane_name} unavailable",
            "paused_at": "2026-12-26T00:00:00Z",
            "resume_at": None if kind == "auth" else 9999999999,
        }

    def _reassign(
        self,
        *,
        owner: str,
        reviewer: str,
        state: dict,
        provider_report: dict,
        config: dict | None = None,
    ) -> tuple[str | None, dict | None]:
        status = {
            "tasks": [
                {
                    "id": "ORCH-AGY-TEST-1",
                    "status": "in_progress",
                    "owner": owner,
                    "reviewer": reviewer,
                }
            ]
        }
        worker = {
            "task_id": "ORCH-AGY-TEST-1",
            "agent_id": owner.lower(),
            "provider": owner.lower(),
            "retry_count": 5,
            "run_id": f"{owner.lower()}-run-1",
        }
        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "persist_task_reassignment", return_value=True) as persist,
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            reassigned_to = supervisor.maybe_reassign_task_after_worker_failure(
                config or self.config,
                worker,
                "401 Unauthorized",
                terminal=True,
                state=state,
                provider_report=provider_report,
            )
        kwargs = persist.call_args.kwargs if persist.called else None
        return reassigned_to, kwargs

    def test_default_owner_fallbacks_include_antigravity_keys_and_preference_order(self) -> None:
        fallbacks = supervisor.worker_reassignment_settings({})["owner_fallbacks"]
        self.assertIn("Antigravity", fallbacks)
        self.assertIn("Antigravity2", fallbacks)
        self.assertEqual(fallbacks["Antigravity"][0], "Antigravity2")
        self.assertEqual(fallbacks["Antigravity2"][0], "Antigravity")
        for key in ("Claude", "Claude2", "Gemini", "Gemini2", "Codex", "Codex2", "Copilot"):
            self.assertEqual(fallbacks[key][:2], ["Antigravity", "Antigravity2"], key)
        for key in self.ALL_LANES:
            values = fallbacks[key]
            expected = set(self.ALL_LANES) - {key}
            self.assertEqual(len(values), len(set(values)), f"duplicates in {key}: {values}")
            self.assertEqual(set(values), expected, f"unexpected members in {key}: {values}")
            self.assertNotIn("Qwen", values)
            self.assertNotIn("Grok", values)

    def test_reassignment_picks_healthy_antigravity_when_other_lanes_unavailable(self) -> None:
        state = {
            "provider_pauses": {
                "claude2": self._pause_entry("Claude2", kind="auth"),
                "codex2": self._pause_entry("Codex2", kind="quota"),
            }
        }
        report = self._provider_report(
            auth_ready_map={
                "Claude2": False,
                "Codex": False,
                "Codex2": False,
                "Gemini": False,
                "Gemini2": False,
                "Copilot": False,
                "Antigravity": True,
                "Antigravity2": True,
            }
        )
        reassigned_to, kwargs = self._reassign(
            owner="Claude", reviewer="Codex", state=state, provider_report=report
        )
        self.assertEqual(reassigned_to, "Antigravity")
        self.assertIsNotNone(kwargs)
        self.assertEqual(kwargs["new_owner"], "Antigravity")
        self.assertEqual(kwargs["new_reviewer"], "Antigravity2")
        self.assertNotEqual(kwargs["new_owner"], kwargs["new_reviewer"])

        # When both Codex2 and Antigravity are healthy, Antigravity is preferred ahead of Codex2.
        reassigned_to, kwargs = self._reassign(
            owner="Claude",
            reviewer="Codex",
            state={"provider_pauses": {}},
            provider_report=self._provider_report(),
        )
        self.assertEqual(reassigned_to, "Antigravity")
        self.assertIsNotNone(kwargs)
        self.assertEqual(kwargs["new_owner"], "Antigravity")
        self.assertEqual(kwargs["new_reviewer"], "Codex")

    def test_reassignment_from_antigravity_and_antigravity2_owners(self) -> None:
        reassigned_to, kwargs = self._reassign(
            owner="Antigravity",
            reviewer="Codex",
            state={"provider_pauses": {}},
            provider_report=self._provider_report(),
        )
        self.assertEqual(reassigned_to, "Antigravity2")
        self.assertIsNotNone(kwargs)
        self.assertEqual(kwargs["new_owner"], "Antigravity2")
        self.assertEqual(kwargs["new_reviewer"], "Codex")

        reassigned_to, kwargs = self._reassign(
            owner="Antigravity2",
            reviewer="Codex",
            state={"provider_pauses": {}},
            provider_report=self._provider_report(),
        )
        self.assertEqual(reassigned_to, "Antigravity")
        self.assertIsNotNone(kwargs)
        self.assertEqual(kwargs["new_owner"], "Antigravity")
        self.assertEqual(kwargs["new_reviewer"], "Codex")

    def test_reassignment_enforces_owner_not_reviewer_paused_auth_ready_and_fallback_to_existing_lanes(self) -> None:
        # Never pick current reviewer as new owner.
        reassigned_to, kwargs = self._reassign(
            owner="Claude",
            reviewer="Antigravity",
            state={"provider_pauses": {}},
            provider_report=self._provider_report(),
        )
        self.assertEqual(reassigned_to, "Antigravity2")
        self.assertIsNotNone(kwargs)
        self.assertNotEqual(kwargs["new_owner"], kwargs["new_reviewer"])

        # Skip paused Antigravity lane.
        reassigned_to, kwargs = self._reassign(
            owner="Claude",
            reviewer="Codex",
            state={"provider_pauses": {"antigravity": self._pause_entry("Antigravity", kind="quota")}},
            provider_report=self._provider_report(),
        )
        self.assertEqual(reassigned_to, "Antigravity2")

        # Skip auth_ready=False Antigravity lane.
        reassigned_to, kwargs = self._reassign(
            owner="Claude",
            reviewer="Codex",
            state={"provider_pauses": {}},
            provider_report=self._provider_report(auth_ready_map={"Antigravity": False}),
        )
        self.assertEqual(reassigned_to, "Antigravity2")

        # Existing lanes remain reachable when both Agy lanes are unavailable.
        reassigned_to, kwargs = self._reassign(
            owner="Claude",
            reviewer="Codex",
            state={
                "provider_pauses": {
                    "antigravity": self._pause_entry("Antigravity", kind="auth"),
                }
            },
            provider_report=self._provider_report(auth_ready_map={"Antigravity2": False}),
        )
        self.assertEqual(reassigned_to, "Claude2")
        self.assertIsNotNone(kwargs)
        self.assertEqual(kwargs["new_owner"], "Claude2")
        self.assertEqual(kwargs["new_reviewer"], "Codex")

    def test_reassignment_respects_antigravity_model_rotation_cooldown(self) -> None:
        from common import record_rotation_cooldown

        future = datetime.now(timezone.utc).timestamp() + 3600

        # Only primary (gemini) cooling on Antigravity -> fallback (claude) warm, still selectable.
        record_rotation_cooldown(self.config, "antigravity", "gemini", future)
        reassigned_to, _ = self._reassign(
            owner="Claude",
            reviewer="Codex",
            state={"provider_pauses": {}},
            provider_report=self._provider_report(),
        )
        self.assertEqual(reassigned_to, "Antigravity")

        # Both pools cooling on Antigravity -> skipped, picks Antigravity2.
        record_rotation_cooldown(self.config, "antigravity", "claude", future)
        reassigned_to, _ = self._reassign(
            owner="Claude",
            reviewer="Codex",
            state={"provider_pauses": {}},
            provider_report=self._provider_report(),
        )
        self.assertEqual(reassigned_to, "Antigravity2")

        # Both pools cooling on both Antigravity and Antigravity2 -> falls back to existing lane.
        record_rotation_cooldown(self.config, "antigravity2", "gemini", future)
        record_rotation_cooldown(self.config, "antigravity2", "claude", future)
        reassigned_to, kwargs = self._reassign(
            owner="Claude",
            reviewer="Codex",
            state={"provider_pauses": {}},
            provider_report=self._provider_report(),
        )
        self.assertEqual(reassigned_to, "Claude2")
        self.assertIsNotNone(kwargs)
        self.assertEqual(kwargs["new_owner"], "Claude2")

    def test_external_gate_task_remains_ineligible_for_proactive_claim_by_antigravity(self) -> None:
        task = {
            "id": "EXT-GATE-001",
            "status": "acceptance",
            "owner": "Claude",
            "reviewer": "Codex",
            "depends_on": [],
            "merge_sha": "abc123",
            "external_gate": True,
        }
        helper_settings = {
            "enabled": True,
            "task_statuses": ["backlog", "todo", "in_progress", "review", "acceptance"],
            "availability_first": True,
            "allow_any_idle_lane": True,
            "require_assigned_agent_busy": True,
        }
        plan = supervisor.proactive_claim_plan_for_idle_agent(
            self.config,
            task=task,
            task_map={task["id"]: task},
            idle_agent_name="Antigravity",
            idle_agent_names=["Antigravity", "Antigravity2"],
            agent_loads={"Claude": [0]},
            helper_settings=helper_settings,
            state={"provider_pauses": {}},
        )
        self.assertIsNone(plan)

        # Positive control: releasing external_gate restores eligibility for Antigravity.
        task["external_gate"] = False
        released_plan = supervisor.proactive_claim_plan_for_idle_agent(
            self.config,
            task=task,
            task_map={task["id"]: task},
            idle_agent_name="Antigravity",
            idle_agent_names=["Antigravity", "Antigravity2"],
            agent_loads={"Claude": [0]},
            helper_settings=helper_settings,
            state={"provider_pauses": {}},
        )
        self.assertIsNotNone(released_plan)
        self.assertEqual(released_plan["claim_agent"], "Antigravity")
        self.assertEqual(released_plan["new_owner"], "Antigravity")


class FullCiPromptAndReviewDispatchTests(unittest.TestCase):
    def test_review_dispatch_does_not_wait_for_ci_success(self) -> None:
        from control_plane.domain.dispatch_policy import ReadyDispatchPolicy, resolve_dispatch_target

        task = {
            "id": "REVIEW-NO-WAIT",
            "status": "review",
            "owner": "Antigravity",
            "reviewer": "Codex",
            "candidate_sha": "a" * 40,
            "candidate_branch": "antigravity/review-no-wait",
            "ci_status": "queued",
            "mutates_canonical": True,
        }
        decision = resolve_dispatch_target(
            task,
            {"REVIEW-NO-WAIT": task},
            policy=ReadyDispatchPolicy(),
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.task_id, "REVIEW-NO-WAIT")
        self.assertEqual(decision.target_agent, "Codex")
        self.assertEqual(decision.reason.value, "review_ready_dispatch")

    def test_wakeup_prompt_aligns_fast_handoff_and_post_approval_full_ci(self) -> None:
        import watch_events

        config = {
            "agents": {
                "antigravity": {
                    "id": "antigravity",
                    "display_name": "Antigravity",
                    "provider": "antigravity",
                    "wake_template": "tools/development-orchestrator/templates/wakeup.txt",
                },
                "codex": {
                    "id": "codex",
                    "display_name": "Codex",
                    "provider": "codex",
                    "wake_template": "tools/development-orchestrator/templates/wakeup.txt",
                },
            },
            "branch_strategy": {"tracks": {"backend": "dev"}, "default_track": "backend"},
        }
        owner_event = {
            "task_id": "FULL-CI-PROMPT-001",
            "reason": "owned_in_progress_dispatch",
            "task": {"id": "FULL-CI-PROMPT-001", "mutates_canonical": True},
        }
        reviewer_event = {
            "task_id": "FULL-CI-PROMPT-001",
            "reason": "review_ready_dispatch",
            "task": {"id": "FULL-CI-PROMPT-001", "mutates_canonical": True, "candidate_sha": "a" * 40},
        }
        with mock.patch.object(watch_events, "selected_shared_files", return_value=[]):
            owner_msg = watch_events.render_wakeup_message(config, owner_event, "antigravity")
            reviewer_msg = watch_events.render_wakeup_message(config, reviewer_event, "codex")
        self.assertIn("不必等待完整檢查", owner_msg)
        self.assertIn("不需等待完整檢查", reviewer_msg)
        self.assertIn("完整檢查失敗時會退回 owner", reviewer_msg)


class DiskGuardActivationAndNotificationTests(unittest.TestCase):
    def _runtime_config(self, root: Path, *, disk_guard: object = "OMIT") -> dict:
        orch = root / ".orchestrator"
        orch.mkdir(parents=True, exist_ok=True)
        (root / "ai-status.json").write_text('{"tasks": []}\n', encoding="utf-8")
        supervisor_cfg: dict = {}
        if disk_guard != "OMIT":
            supervisor_cfg["disk_guard"] = disk_guard
        return {
            "paths": {
                "state_file": str(orch / "state.json"),
                "status_file": str(root / "ai-status.json"),
                "activity_log": str(root / "ai-activity-log.jsonl"),
                "event_queue": str(orch / "event-queue.jsonl"),
                "approval_queue": str(orch / "approval-queue.json"),
            },
            "supervisor": supervisor_cfg,
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "status_field": "status",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
            },
            "agents": {
                "codex": {
                    "id": "codex",
                    "display_name": "Codex",
                    "provider": "codex",
                    "adapter": "codex",
                }
            },
            "providers": {"codex": {"delivery_mode": "codex"}},
            "ready_dispatcher": {"enabled": True},
            "chair_review": {"enabled": True},
        }

    def _snapshot(self, *, free_gb: float, usage_percent: float) -> dict:
        return {
            "path": "/tmp",
            "total_bytes": 60 * 1024 ** 3,
            "used_bytes": int(60 * 1024 ** 3 * usage_percent / 100.0),
            "free_bytes": int(free_gb * 1024 ** 3),
            "usage_percent": usage_percent,
            "free_gb": free_gb,
        }

    def test_disk_guard_enabled_by_default_for_runtime_config_without_explicit_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config = self._runtime_config(Path(tmpdir))
            settings = supervisor.disk_guard_settings(config)
            self.assertTrue(settings["enabled"])

            state: dict = {}
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(
                    supervisor,
                    "disk_usage_snapshot",
                    return_value=self._snapshot(free_gb=25.0, usage_percent=58.0),
                ),
            ):
                changed = supervisor.maintain_disk_guard(config, state)
            self.assertTrue(changed)
            self.assertIsNotNone(state["disk_guard"]["last_check_at"])
            self.assertEqual(state["disk_guard"]["usage_percent"], 58.0)
            self.assertEqual(state["disk_guard"]["free_gb"], 25.0)
            self.assertFalse(state["disk_guard"]["dispatch_blocked"])

            disabled_cfg = self._runtime_config(Path(tmpdir), disk_guard={"enabled": False})
            self.assertFalse(supervisor.disk_guard_settings(disabled_cfg)["enabled"])

        example_path = Path(__file__).resolve().parent / "config" / "config.example.json"
        example = json.loads(example_path.read_text(encoding="utf-8"))
        self.assertTrue(example["supervisor"]["disk_guard"]["enabled"])

    def test_disk_guard_stops_new_dispatches_and_notifies_without_interrupting_running_workers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._runtime_config(root)
            ready_task = {
                "id": "TASK-DISK-LOW",
                "status": "in_progress",
                "owner": "Codex",
                "reviewer": "Claude",
                "depends_on": [],
            }
            (root / "ai-status.json").write_text(
                json.dumps({"tasks": [ready_task], "execution_mode": "supervisor_managed_execution"}),
                encoding="utf-8",
            )
            state: dict = {
                "queue": {"events": {}},
                "workers": {
                    "run-live": {
                        "run_id": "run-live",
                        "status": "running",
                        "pid": 99999,
                        "task_id": "TASK-LIVE",
                        "agent_id": "codex",
                    }
                },
            }

            low_snap = self._snapshot(free_gb=2.0, usage_percent=70.0)
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                mock.patch.object(supervisor, "_signal_worker_pid") as signal_worker,
            ):
                changed = supervisor.maintain_disk_guard(config, state)
                self.assertTrue(changed)
                signal_worker.assert_not_called()

            guard = state["disk_guard"]
            self.assertTrue(guard["dispatch_blocked"])
            self.assertIsNotNone(guard["last_check_at"])
            self.assertIsNotNone(guard["reason"])
            self.assertIsNotNone(guard["blocked_since"])
            self.assertIsNotNone(guard["last_notified_at"])
            self.assertEqual(state["workers"]["run-live"]["status"], "running")

            log_path = root / "ai-activity-log.jsonl"
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            blocked_events = [e for e in events if e.get("type") == "disk_guard_dispatch_blocked"]
            self.assertEqual(len(blocked_events), 1)
            self.assertIn("2.00GB", blocked_events[0]["message"])

            # Verify every dispatch entry point refuses new work while blocked.
            queued_event = supervisor.build_dispatch_event(
                ready_task, "Codex", "owned_in_progress_dispatch", {"TASK-DISK-LOW": ready_task}
            )
            queue_payload = {
                "event_id": "evt-disk-low",
                "event_key": queued_event["key"],
                "task_id": "TASK-DISK-LOW",
                "target_agent": "codex",
                "target_display_name": "Codex",
                "reason": "owned_in_progress_dispatch",
                "message": "wake",
            }
            with (
                mock.patch.object(supervisor, "load_event_queue", return_value=[queue_payload]),
                mock.patch.object(supervisor, "queue_delivery_event", side_effect=AssertionError("must not queue")),
                mock.patch.object(supervisor, "start_worker_for_request", side_effect=AssertionError("must not start")),
            ):
                supervisor.dispatch_ready_tasks(config, state)
                supervisor.process_queue(config, state, {})
            self.assertEqual(state["queue"]["events"]["evt-disk-low"]["deferred_reason"], "disk_guard")

            # queue_chair_review & ensure_planning_baton_dispatch
            with (
                mock.patch.object(supervisor, "chair_review_reason", return_value="failure_streak"),
                mock.patch.object(supervisor, "choose_chair_reviewer", side_effect=AssertionError("must not choose chair")),
            ):
                self.assertTrue(supervisor.queue_chair_review(config, state, {"tasks": [ready_task]}, {}))

            planning_dir = root / "planning"
            planning_dir.mkdir()
            planning_status = {
                "execution_mode": "discussion_planning",
                "discussion_workspace": str(planning_dir),
                "discussion_loop": {"current_owner": "Codex"},
            }
            with mock.patch.object(supervisor, "queue_delivery_event", side_effect=AssertionError("must not queue planning")):
                self.assertTrue(supervisor.ensure_planning_baton_dispatch(config, state, planning_status))

            # start_worker_for_request directly
            request = supervisor.DeliveryRequest(
                agent_id="codex",
                provider="codex",
                delivery_mode="codex",
                message="wake",
                task_id="TASK-DISK-LOW",
                reason="owned_in_progress_dispatch",
                metadata={},
            )
            ok, outcome, _ = supervisor.start_worker_for_request(
                config, state, {}, request, queue_event_id="evt-disk-low", attempt_count=1, event_id_for_log="evt-disk-low"
            )
            self.assertFalse(ok)
            self.assertEqual(outcome, "disk_guard:blocked")
            self.assertEqual(state["workers"]["run-live"]["status"], "running")

            # Disk recovery clears block and logs disk_guard_dispatch_resumed
            state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
            ok_snap = self._snapshot(free_gb=20.0, usage_percent=40.0)
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=ok_snap),
            ):
                changed = supervisor.maintain_disk_guard(config, state)
                self.assertTrue(changed)

            self.assertFalse(state["disk_guard"]["dispatch_blocked"])
            self.assertNotIn("blocked_since", state["disk_guard"])
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(any(e.get("type") == "disk_guard_dispatch_resumed" for e in events))

    def test_disk_guard_respects_disabled_cleanup_and_preserves_dirty_worktree_on_archive_failure(self) -> None:
        import errno
        import time

        for label, cleanup_enabled, fail_mode in (
            ("disabled_mkdir_enospc", False, "mkdir"),
            ("enabled_mkdir_enospc", True, "mkdir"),
            ("enabled_partial_copy_enospc", True, "copy2"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmpdir:
                base = Path(tmpdir).resolve()
                root = base / "repo"
                archive_root = base / "archive"
                root.mkdir()
                _git(root, "init", "-q", "-b", "dev")
                _git(root, "config", "user.email", "test@example.com")
                _git(root, "config", "user.name", "Test User")
                (root / "README.md").write_text("seed\n", encoding="utf-8")
                _git(root, "add", "README.md")
                _git(root, "commit", "-q", "-m", "init")
                (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")

                dirty = root / ".artifacts/worktrees/auto/codex-old-dirty"
                _git(root, "worktree", "add", "-q", "-b", "codex/old-dirty", str(dirty), "dev")
                untracked = dirty / "scratch.txt"
                untracked.write_text("only copy\n", encoding="utf-8")
                old = time.time() - 4 * 86400
                os.utime(dirty, (old, old))

                config = {
                    "paths": {
                        "status_file": str(root / "ai-status.json"),
                        "activity_log": str(root / "ai-activity-log.jsonl"),
                        "state_file": str(root / ".orchestrator/state.json"),
                    },
                    "branch_strategy": {
                        "worker_worktrees": {
                            "enabled": True,
                            "root": ".artifacts/worktrees/auto",
                        }
                    },
                    "supervisor": {
                        "worker_workspace_cleanup": {
                            "enabled": cleanup_enabled,
                            "archive_root": str(archive_root),
                        }
                    },
                }
                state: dict = {}
                low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
                real_mkdir = Path.mkdir

                def failing_mkdir(path_self: Path, *args, **kwargs):
                    if path_self == archive_root.resolve():
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return real_mkdir(path_self, *args, **kwargs)

                mkdir_patch = (
                    mock.patch.object(Path, "mkdir", failing_mkdir)
                    if fail_mode == "mkdir"
                    else mock.patch.object(shutil, "copy2", side_effect=OSError(errno.ENOSPC, "No space left on device"))
                )
                with (
                    _isolated_proc_dir(base) as iso_proc,
                    _patch_worktree_proc(iso_proc),
                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                    mkdir_patch,
                ):
                    supervisor.maintain_disk_guard(config, state)

                self.assertTrue(state["disk_guard"]["dispatch_blocked"])
                last_cleanup = state["disk_guard"]["last_cleanup"]
                self.assertEqual(last_cleanup["removed"], 0, last_cleanup)
                self.assertEqual(last_cleanup["archived"], 0, last_cleanup)
                self.assertTrue(dirty.exists())
                self.assertTrue(untracked.exists())
                self.assertEqual(untracked.read_text(encoding="utf-8"), "only copy\n")

                if not cleanup_enabled:
                    self.assertEqual(last_cleanup["failed"], 0, last_cleanup)
                    self.assertEqual(last_cleanup["errors"], ["worker workspace cleanup disabled"])
                    self.assertFalse(archive_root.exists())
                else:
                    self.assertEqual(last_cleanup["failed"], 1, last_cleanup)
                    joined_errors = " ".join(last_cleanup["errors"])
                    self.assertIn("archive", joined_errors.lower())
                    self.assertIn("no space left on device", joined_errors.lower())
                    log_path = root / "ai-activity-log.jsonl"
                    events = [
                        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()
                    ]
                    prune_events = [e for e in events if e.get("type") == "disk_guard_worktree_prune"]
                    self.assertEqual(len(prune_events), 1, events)
                    self.assertEqual(prune_events[0]["failed"], 1)
                    if fail_mode == "copy2":
                        self.assertEqual(list(archive_root.iterdir()), [])

    def test_disk_guard_deduplicates_dispatch_blocked_logs_per_source_across_ticks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._runtime_config(root, disk_guard={"enabled": True, "notification_cooldown_seconds": 300.0})
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            state: dict = {
                "disk_guard": {
                    "dispatch_blocked": True,
                    "reason": "free disk space 2.00GB < 5.00GB",
                    "usage_percent": 70.0,
                    "free_gb": 2.0,
                }
            }

            results = []
            for _ in range(3):
                results.append((
                    supervisor.queue_chair_review(config, state, {"tasks": []}, {}),
                    supervisor.dispatch_ready_tasks(config, state),
                ))

            self.assertEqual(results, [(True, True), (False, False), (False, False)])
            log_path = root / "ai-activity-log.jsonl"
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            blocked = [e for e in events if e.get("type") == "dispatch_blocked_disk_guard"]
            self.assertEqual(len(blocked), 2, blocked)
            self.assertEqual([e.get("source") for e in blocked], ["chair_review", "ready_dispatcher"])

            # After cooldown expires, each source logs once more.
            expired_at = (datetime.now(timezone.utc) - timedelta(seconds=301)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            for entry in state["disk_guard"]["last_dispatch_block_by_source"].values():
                entry["at"] = expired_at
            self.assertTrue(supervisor.queue_chair_review(config, state, {"tasks": []}, {}))
            self.assertTrue(supervisor.dispatch_ready_tasks(config, state))
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            blocked = [e for e in events if e.get("type") == "dispatch_blocked_disk_guard"]
            self.assertEqual(len(blocked), 4, blocked)

            # A new reason logs immediately without waiting for cooldown.
            state["disk_guard"]["reason"] = "disk usage 95.00% >= 85.00%"
            self.assertTrue(supervisor.queue_chair_review(config, state, {"tasks": []}, {}))
            self.assertTrue(supervisor.dispatch_ready_tasks(config, state))
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            blocked = [e for e in events if e.get("type") == "dispatch_blocked_disk_guard"]
            self.assertEqual(len(blocked), 6, blocked)

    def test_disk_guard_archives_unicode_and_trailing_space_paths_without_data_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            root.mkdir()
            _git(root, "init", "-q", "-b", "dev")
            _git(root, "config", "user.email", "test@example.com")
            _git(root, "config", "user.name", "Test User")
            _git(root, "config", "core.quotePath", "true")
            (root / "README.md").write_text("seed\n", encoding="utf-8")
            (root / "tracked-del.txt").write_text("will be deleted\n", encoding="utf-8")
            _git(root, "add", "README.md", "tracked-del.txt")
            _git(root, "commit", "-q", "-m", "init")
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")

            dirty = root / ".artifacts/worktrees/auto/codex-unicode-dirty"
            _git(root, "worktree", "add", "-q", "--detach", str(dirty), "dev")
            _git(dirty, "config", "core.quotePath", "true")
            (dirty / "待交接.md").write_text("handoff content\n", encoding="utf-8")
            (dirty / "draft.txt ").write_text("trailing space content\n", encoding="utf-8")
            (dirty / "normal.txt").write_text("normal content\n", encoding="utf-8")
            old = datetime.now(timezone.utc).timestamp() - 4 * 86400
            os.utime(dirty, (old, old))

            config = {
                "paths": {
                    "status_file": str(root / "ai-status.json"),
                    "activity_log": str(root / "ai-activity-log.jsonl"),
                    "state_file": str(root / ".orchestrator/state.json"),
                },
                "branch_strategy": {
                    "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"}
                },
                "supervisor": {
                    "worker_workspace_cleanup": {
                        "enabled": True,
                        "archive_root": str(archive_root),
                    }
                },
            }
            state: dict = {}
            low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
            with _isolated_proc_dir(base) as iso_proc, _patch_worktree_proc(iso_proc):
                with (
                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                ):
                    supervisor.maintain_disk_guard(config, state)

                last_cleanup = state["disk_guard"]["last_cleanup"]
                self.assertEqual((last_cleanup["removed"], last_cleanup["archived"], last_cleanup["failed"]), (1, 1, 0), last_cleanup)
                self.assertFalse(dirty.exists())
                bundles = sorted(archive_root.iterdir())
                self.assertEqual(len(bundles), 1)
                manifest = json.loads((bundles[0] / "manifest.json").read_text(encoding="utf-8"))
                copied_paths = {item["path"] for item in manifest["copied_files"]}
                self.assertEqual(copied_paths, {"待交接.md", "draft.txt ", "normal.txt"}, manifest)
                self.assertEqual(manifest["skipped_files"], [], manifest)
                self.assertEqual((bundles[0] / "files" / "待交接.md").read_text(encoding="utf-8"), "handoff content\n")
                self.assertEqual((bundles[0] / "files" / "draft.txt ").read_text(encoding="utf-8"), "trailing space content\n")
                self.assertEqual((bundles[0] / "files" / "normal.txt").read_text(encoding="utf-8"), "normal content\n")

                # Normal tracked deletion archives cleanly with deleted_files recorded.
                wt_del = root / ".artifacts/worktrees/auto/codex-tracked-del"
                _git(root, "worktree", "add", "-q", "--detach", str(wt_del), "dev")
                (wt_del / "tracked-del.txt").unlink()
                os.utime(wt_del, (old, old))
                del_archive = base / "archive-del"
                del_result = supervisor.prune_stale_worker_worktrees(
                    config, {"workers": {}}, {"archive_root": str(del_archive)}
                )
                self.assertEqual((del_result["removed"], del_result["archived"], del_result["failed"]), (1, 1, 0), del_result)
                del_bundle = next(del_archive.iterdir())
                del_manifest = json.loads((del_bundle / "manifest.json").read_text(encoding="utf-8"))
                self.assertIn("tracked-del.txt", del_manifest.get("deleted_files", []), del_manifest)
                self.assertEqual(del_manifest["skipped_files"], [], del_manifest)

                # Missing expected untracked file must fail archive and prevent --force removal.
                wt_missing = root / ".artifacts/worktrees/auto/codex-missing-expected"
                _git(root, "worktree", "add", "-q", "--detach", str(wt_missing), "dev")
                ghost = wt_missing / "vanished.txt"
                ghost.write_text("must not be lost\n", encoding="utf-8")
                os.utime(wt_missing, (old, old))
                miss_archive = base / "archive-miss"
                real_exists = Path.exists

                def fake_exists(path_self: Path) -> bool:
                    if path_self == ghost:
                        return False
                    return real_exists(path_self)

                with mock.patch.object(Path, "exists", fake_exists):
                    miss_result = supervisor.prune_stale_worker_worktrees(
                        config, {"workers": {}}, {"archive_root": str(miss_archive)}
                    )
                self.assertEqual((miss_result["removed"], miss_result["archived"], miss_result["failed"]), (0, 0, 1), miss_result)
                self.assertTrue(ghost.exists())
                self.assertEqual(ghost.read_text(encoding="utf-8"), "must not be lost\n")

    def test_disk_guard_isolates_activity_log_enospc_and_retries_notification(self) -> None:
        import errno

        # Case 1: ENOSPC during runtime_artifact_retention log write still blocks dispatch.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._runtime_config(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            old_log = root / ".orchestrator" / "logs" / "unreferenced.log"
            old_log.parent.mkdir(parents=True, exist_ok=True)
            old_log.write_text("old log\n", encoding="utf-8")
            old_ts = datetime.now(timezone.utc).timestamp() - 30 * 86400
            os.utime(old_log, (old_ts, old_ts))
            state: dict = {
                "workers": {
                    "run-live": {"run_id": "run-live", "status": "running", "pid": 99999}
                }
            }
            low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
            with (
                _isolated_proc_dir(root) as iso_proc,
                _patch_artifact_proc(iso_proc),
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                mock.patch.object(
                    supervisor, "write_activity_log",
                    side_effect=OSError(errno.ENOSPC, "No space left on device"),
                ),
            ):
                changed = supervisor.maintain_disk_guard(config, state)
            self.assertTrue(changed)
            self.assertTrue(state["disk_guard"]["dispatch_blocked"])
            self.assertNotIn("last_notified_at", state["disk_guard"])
            self.assertIn("last_notification_error", state["disk_guard"])
            self.assertEqual(state["workers"]["run-live"]["status"], "running")

        # Case 2: Notification failure does not arm cooldown; next tick after recovery notifies.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._runtime_config(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            state = {}
            low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                mock.patch.object(
                    supervisor, "write_activity_log",
                    side_effect=OSError(errno.ENOSPC, "No space left on device"),
                ),
            ):
                supervisor.maintain_disk_guard(config, state)
            self.assertTrue(state["disk_guard"]["dispatch_blocked"])
            self.assertNotIn("last_notified_at", state["disk_guard"])
            self.assertIn("last_notification_error", state["disk_guard"])

            # Backdate last_check_at by 31s and restore activity log writes.
            state["disk_guard"]["last_check_at"] = (
                datetime.now(timezone.utc) - timedelta(seconds=31)
            ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
            ):
                supervisor.maintain_disk_guard(config, state)
            self.assertIn("last_notified_at", state["disk_guard"])
            self.assertNotIn("last_notification_error", state["disk_guard"])
            log_path = root / "ai-activity-log.jsonl"
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            blocked = [e for e in events if e.get("type") == "disk_guard_dispatch_blocked"]
            self.assertEqual(len(blocked), 1, events)

    def test_disk_guard_compares_free_bytes_before_rounding_for_min_free_gb(self) -> None:
        gib = 1024 ** 3
        total = 16 * gib
        just_below = 5 * gib - 4 * 1024 * 1024
        exact = 5 * gib
        usage_below = types.SimpleNamespace(total=total, used=total - just_below, free=just_below)
        usage_exact = types.SimpleNamespace(total=total, used=total - exact, free=exact)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._runtime_config(root, disk_guard={"enabled": True, "min_free_gb": 5.0})
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")

            # Just below 5 GiB (rounds to 5.00 GB) must block in both paths.
            state_maintain: dict = {}
            state_direct: dict = {}
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch("shutil.disk_usage", return_value=usage_below),
            ):
                supervisor.maintain_disk_guard(config, state_maintain)
                direct_blocked = supervisor.disk_guard_dispatch_blocked(config, state_direct)

            self.assertTrue(state_maintain["disk_guard"]["dispatch_blocked"], state_maintain)
            self.assertNotIn("5.00GB < 5.00GB", str(state_maintain["disk_guard"].get("reason")))
            self.assertTrue(direct_blocked)
            self.assertTrue(state_direct["disk_guard"]["dispatch_blocked"])

            # Exactly 5 GiB must NOT block, and clears a prior block.
            state_maintain["disk_guard"]["last_check_at"] = (
                datetime.now(timezone.utc) - timedelta(seconds=31)
            ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            state_exact_direct: dict = {}
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch("shutil.disk_usage", return_value=usage_exact),
            ):
                supervisor.maintain_disk_guard(config, state_maintain)
                exact_blocked = supervisor.disk_guard_dispatch_blocked(config, state_exact_direct)

            self.assertFalse(state_maintain["disk_guard"]["dispatch_blocked"])
            self.assertFalse(exact_blocked)
            log_path = root / "ai-activity-log.jsonl"
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(any(e.get("type") == "disk_guard_dispatch_resumed" for e in events), events)

    def test_disk_guard_deduplicates_deferred_queue_event_logs_and_preserves_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._runtime_config(root, disk_guard={"enabled": True, "notification_cooldown_seconds": 300.0})
            ready_task = {
                "id": "TASK-DISK-DEFER",
                "status": "in_progress",
                "owner": "Codex",
                "reviewer": "Claude",
                "depends_on": [],
            }
            (root / "ai-status.json").write_text(
                json.dumps({"tasks": [ready_task], "execution_mode": "supervisor_managed_execution"}),
                encoding="utf-8",
            )
            queued_event = supervisor.build_dispatch_event(
                ready_task, "Codex", "owned_in_progress_dispatch", {"TASK-DISK-DEFER": ready_task}
            )
            queue_payload = {
                "event_id": "evt-disk-defer",
                "event_key": queued_event["key"],
                "task_id": "TASK-DISK-DEFER",
                "target_agent": "codex",
                "target_display_name": "Codex",
                "reason": "owned_in_progress_dispatch",
                "message": "wake",
            }
            state: dict = {
                "queue": {"events": {}},
                "disk_guard": {
                    "dispatch_blocked": True,
                    "reason": "free disk space 2.00GB < 5.00GB",
                    "usage_percent": 70.0,
                    "free_gb": 2.0,
                },
            }

            pq_results = []
            with (
                mock.patch.object(supervisor, "load_event_queue", return_value=[queue_payload]),
                mock.patch.object(supervisor, "queue_delivery_event", side_effect=AssertionError("must not queue")),
                mock.patch.object(supervisor, "start_worker_for_request", side_effect=AssertionError("must not start")),
            ):
                for _ in range(3):
                    supervisor.queue_chair_review(config, state, {"tasks": [ready_task]}, {})
                    supervisor.dispatch_ready_tasks(config, state)
                    pq_results.append(supervisor.process_queue(config, state, {}))

            self.assertEqual(pq_results, [True, False, False])
            rec = state["queue"]["events"]["evt-disk-defer"]
            self.assertEqual(rec.get("attempt_count", 0), 0)
            self.assertEqual(rec["deferred_reason"], "disk_guard")
            log_path = root / "ai-activity-log.jsonl"
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            deferred = [e for e in events if e.get("type") == "dispatch_deferred_disk_guard"]
            self.assertEqual(len(deferred), 1, deferred)

            # After cooldown expires, next process_queue logs once more.
            rec["last_deferred_log_at"] = (
                datetime.now(timezone.utc) - timedelta(seconds=301)
            ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            with (
                mock.patch.object(supervisor, "load_event_queue", return_value=[queue_payload]),
                mock.patch.object(supervisor, "queue_delivery_event", side_effect=AssertionError("must not queue")),
                mock.patch.object(supervisor, "start_worker_for_request", side_effect=AssertionError("must not start")),
            ):
                self.assertTrue(supervisor.process_queue(config, state, {}))
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            deferred = [e for e in events if e.get("type") == "dispatch_deferred_disk_guard"]
            self.assertEqual(len(deferred), 2, deferred)

            # A new reason logs immediately without waiting for cooldown.
            state["disk_guard"]["reason"] = "disk usage 95.00% >= 85.00%"
            with (
                mock.patch.object(supervisor, "load_event_queue", return_value=[queue_payload]),
                mock.patch.object(supervisor, "queue_delivery_event", side_effect=AssertionError("must not queue")),
                mock.patch.object(supervisor, "start_worker_for_request", side_effect=AssertionError("must not start")),
            ):
                self.assertTrue(supervisor.process_queue(config, state, {}))
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            deferred = [e for e in events if e.get("type") == "dispatch_deferred_disk_guard"]
            self.assertEqual(len(deferred), 3, deferred)

            # After recovery, process_queue dispatches normally with attempt_count=1.
            state["disk_guard"]["dispatch_blocked"] = False

            def fake_start(_cfg, st, _rep, _req, *, queue_event_id, attempt_count, **_kwargs):
                st.setdefault("workers", {})["run-recovered"] = {
                    "run_id": "run-recovered",
                    "status": "running",
                    "queue_event_id": queue_event_id,
                    "attempt_count": attempt_count,
                }
                return True, "run-recovered", None

            with (
                mock.patch.object(supervisor, "load_event_queue", return_value=[queue_payload]),
                mock.patch.object(supervisor, "disk_guard_dispatch_blocked", return_value=False),
                mock.patch.object(supervisor, "start_worker_for_request", side_effect=fake_start) as starter,
            ):
                self.assertTrue(supervisor.process_queue(config, state, {}))
            starter.assert_called_once()
            self.assertEqual(state["queue"]["events"]["evt-disk-defer"]["attempt_count"], 1)

    def _init_git_repo(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        _git(root, "init", "-q", "-b", "dev")
        _git(root, "config", "user.email", "test@example.com")
        _git(root, "config", "user.name", "Test User")
        (root / "README.md").write_text("seed\n", encoding="utf-8")
        _git(root, "add", "README.md")
        _git(root, "commit", "-q", "-m", "init")

    def _maintenance_config(self, root: Path, archive_root: Path) -> dict:
        return {
            "paths": {
                "status_file": str(root / "ai-status.json"),
                "activity_log": str(root / "ai-activity-log.jsonl"),
                "state_file": str(root / ".orchestrator/state.json"),
            },
            "branch_strategy": {
                "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"}
            },
            "supervisor": {
                "worker_workspace_cleanup": {
                    "enabled": True,
                    "archive_root": str(archive_root),
                }
            },
        }

    def test_disk_guard_and_inactive_cleanup_protect_in_use_active_run_and_open_task_worktrees(self) -> None:
        import sys
        from control_plane.infra import scratch_cleanup

        # Case 1: Live child process with cwd=wt
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            wt = base / "orch-0123456789" / "pytest-of-test" / "pytest-0" / "test_case0" / "wt"
            wt.parent.mkdir(parents=True)
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            (wt / "only-copy.txt").write_text("live cwd\n", encoding="utf-8")
            old = datetime.now(timezone.utc).timestamp() - 4 * 86400
            os.utime(wt, (old, old))
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                cwd=str(wt),
            )
            try:
                config = self._maintenance_config(root, archive_root)
                low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
                state: dict = {}
                with _isolated_proc_dir(base, live_pids=[child.pid]) as iso_proc, _patch_worktree_proc(iso_proc):
                    with (
                        mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                        mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                        mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                    ):
                        supervisor.maintain_disk_guard(config, state)
                    dg_cleanup = state["disk_guard"]["last_cleanup"]
                    self.assertEqual(dg_cleanup["removed"], 0, dg_cleanup)
                    self.assertEqual(dg_cleanup["archived"], 0, dg_cleanup)
                    self.assertEqual(dg_cleanup["failed"], 0, dg_cleanup)
                    self.assertEqual(dg_cleanup["errors"], [], dg_cleanup)
                    self.assertTrue((wt / "only-copy.txt").exists())
                    self.assertNotIn("(deleted)", os.readlink(f"/proc/{child.pid}/cwd"))

                    # cleanup_inactive_worker_worktrees also protects it
                    os.utime(wt, None)
                    supervisor.cleanup_inactive_worker_worktrees(config, state)
                    in_cleanup = state["maintenance"]["worker_workspace_cleanup"]["last_result"]
                    self.assertEqual(in_cleanup["removed"], 0, in_cleanup)
                    self.assertEqual(in_cleanup["archived"], 0, in_cleanup)
                    self.assertEqual(in_cleanup["failed"], 0, in_cleanup)
                    self.assertEqual(in_cleanup["errors"], [], in_cleanup)
                    self.assertTrue((wt / "only-copy.txt").exists())
                    self.assertNotIn("(deleted)", os.readlink(f"/proc/{child.pid}/cwd"))
            finally:
                child.terminate()
                child.wait(timeout=10)

        # Case 2: Running worker whose orch-<digest> run dir contains wt (workspace_root points to main repo)
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            run_id = "worker-running-d"
            run_dir = scratch_cleanup.run_scratch_dir(base, run_id)
            wt = run_dir / "pytest-of-test" / "pytest-0" / "test_case0" / "wt"
            wt.parent.mkdir(parents=True)
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            (wt / "only-copy.txt").write_text("active run\n", encoding="utf-8")
            old = datetime.now(timezone.utc).timestamp() - 4 * 86400
            os.utime(wt, (old, old))
            config = self._maintenance_config(root, archive_root)
            low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
            state = {"workers": {run_id: {"status": "running", "workspace_root": str(root)}}}
            with _isolated_proc_dir(base) as iso_proc, _patch_worktree_proc(iso_proc):
                with (
                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                ):
                    supervisor.maintain_disk_guard(config, state)
                dg_cleanup = state["disk_guard"]["last_cleanup"]
                self.assertEqual(dg_cleanup["removed"], 0, dg_cleanup)
                self.assertEqual(dg_cleanup["archived"], 0, dg_cleanup)
                self.assertEqual(dg_cleanup["failed"], 0, dg_cleanup)
                self.assertEqual(dg_cleanup["errors"], [], dg_cleanup)
                self.assertTrue((wt / "only-copy.txt").exists())

                # Even fresh wt is protected from cleanup_inactive_worker_worktrees
                os.utime(wt, None)
                supervisor.cleanup_inactive_worker_worktrees(config, state)
                in_cleanup = state["maintenance"]["worker_workspace_cleanup"]["last_result"]
                self.assertEqual(in_cleanup["removed"], 0, in_cleanup)
                self.assertEqual(in_cleanup["archived"], 0, in_cleanup)
                self.assertEqual(in_cleanup["failed"], 0, in_cleanup)
                self.assertEqual(in_cleanup["errors"], [], in_cleanup)
                self.assertTrue((wt / "only-copy.txt").exists())

        # Case 3: Open in_progress task referencing wt/only-copy.txt
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            wt = base / "orch-abcdef0123" / "pytest-of-test" / "pytest-0" / "test_case0" / "wt"
            wt.parent.mkdir(parents=True)
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            (wt / "only-copy.txt").write_text("open task\n", encoding="utf-8")
            old = datetime.now(timezone.utc).timestamp() - 4 * 86400
            os.utime(wt, (old, old))
            (root / "ai-status.json").write_text(
                json.dumps({"tasks": [{"id": "OPEN-D", "status": "in_progress", "next": f"Check {wt}/only-copy.txt"}]}),
                encoding="utf-8",
            )
            config = self._maintenance_config(root, archive_root)
            low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
            state = {}
            with _isolated_proc_dir(base) as iso_proc, _patch_worktree_proc(iso_proc):
                with (
                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                ):
                    supervisor.maintain_disk_guard(config, state)
                dg_cleanup = state["disk_guard"]["last_cleanup"]
                self.assertEqual(dg_cleanup["removed"], 0, dg_cleanup)
                self.assertEqual(dg_cleanup["archived"], 0, dg_cleanup)
                self.assertEqual(dg_cleanup["failed"], 0, dg_cleanup)
                self.assertEqual(dg_cleanup["errors"], [], dg_cleanup)
                self.assertTrue((wt / "only-copy.txt").exists())

                supervisor.cleanup_inactive_worker_worktrees(config, state)
                in_cleanup = state["maintenance"]["worker_workspace_cleanup"]["last_result"]
                self.assertEqual(in_cleanup["removed"], 0, in_cleanup)
                self.assertEqual(in_cleanup["archived"], 0, in_cleanup)
                self.assertEqual(in_cleanup["failed"], 0, in_cleanup)
                self.assertEqual(in_cleanup["errors"], [], in_cleanup)
                self.assertTrue((wt / "only-copy.txt").exists())

                # Positive control: closing the task allows idle wt to be reclaimed.
                (root / "ai-status.json").write_text(
                    json.dumps({"tasks": [{"id": "OPEN-D", "status": "done", "next": f"Done {wt}/only-copy.txt"}]}),
                    encoding="utf-8",
                )
                state_idle: dict = {}
                with (
                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                ):
                    supervisor.maintain_disk_guard(config, state_idle)
                idle_cleanup = state_idle["disk_guard"]["last_cleanup"]
                self.assertEqual(idle_cleanup["removed"], 1, idle_cleanup)
                self.assertEqual(idle_cleanup["archived"], 1, idle_cleanup)
                self.assertEqual(idle_cleanup["failed"], 0, idle_cleanup)
                self.assertEqual(idle_cleanup["errors"], [], idle_cleanup)
                self.assertFalse(wt.exists())

    def test_dirty_worktree_archive_preserves_staged_crlf_bytes_and_refuses_unverified_force_remove(self) -> None:
        from control_plane.infra import worktree_maintenance

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            _git(root, "config", "core.autocrlf", "false")
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            wt = root / ".artifacts/worktrees/auto/codex-staged-crlf"
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            payload = b"unsaved staged draft\r\nsecond line\r\n"
            (wt / "staged.txt").write_bytes(payload)
            _git(wt, "add", "staged.txt")
            expected_blob = _git(wt, "rev-parse", ":staged.txt").stdout.strip()
            (wt / "staged.txt").unlink()
            old = datetime.now(timezone.utc).timestamp() - 4 * 86400
            os.utime(wt, (old, old))

            config = self._maintenance_config(root, archive_root)
            low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
            state: dict = {}
            with _isolated_proc_dir(base) as iso_proc, _patch_worktree_proc(iso_proc):
                with (
                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                ):
                    supervisor.maintain_disk_guard(config, state)

                last_cleanup = state["disk_guard"]["last_cleanup"]
                self.assertEqual((last_cleanup["removed"], last_cleanup["archived"], last_cleanup["failed"]), (1, 1, 0), last_cleanup)
                self.assertFalse(wt.exists())
                bundle = next(archive_root.iterdir())
                cached_patch = bundle / "git-diff-cached.patch"
                self.assertEqual(cached_patch.read_bytes().count(b"\r\n"), 2)

                restore = base / "restore"
                _git(root, "worktree", "add", "-q", "--detach", str(restore), "dev")
                _git(restore, "apply", "--cached", str(cached_patch))
                restored_blob = _git(restore, "rev-parse", ":staged.txt").stdout.strip()
                self.assertEqual(restored_blob, expected_blob)

                # Negative control: if archive verification fails, refuse --force removal and preserve wt.
                wt2 = root / ".artifacts/worktrees/auto/codex-unverified-patch"
                _git(root, "worktree", "add", "-q", "--detach", str(wt2), "dev")
                (wt2 / "staged2.txt").write_bytes(payload)
                _git(wt2, "add", "staged2.txt")
                (wt2 / "staged2.txt").unlink()
                os.utime(wt2, (old, old))
                bad_archive = base / "archive-bad"
                real_write_bytes = Path.write_bytes

                def corrupt_patch(path_self: Path, data: bytes):
                    if path_self.name == "git-diff-cached.patch":
                        return real_write_bytes(path_self, data.replace(b"\r\n", b"\n"))
                    return real_write_bytes(path_self, data)

                with mock.patch.object(Path, "write_bytes", corrupt_patch):
                    res = worktree_maintenance.prune_stale_worker_worktrees(
                        config, {"workers": {}}, {"archive_root": str(bad_archive)}
                    )
                self.assertEqual((res["removed"], res["archived"], res["failed"]), (0, 0, 1), res)
                self.assertTrue(wt2.exists())
                self.assertEqual(_git(wt2, "rev-parse", ":staged2.txt").stdout.strip(), expected_blob)

    def test_big5_worktree_and_archive_exception_do_not_abort_disk_guard_block_or_notification(self) -> None:
        from control_plane.infra import worktree_maintenance

        # Part 1: real Big5 bytes in tracked README.md
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            wt = root / ".artifacts/worktrees/auto/codex-big5"
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            big5_bytes = "中文草稿\n".encode("big5")
            (wt / "README.md").write_bytes(big5_bytes)
            old = datetime.now(timezone.utc).timestamp() - 4 * 86400
            os.utime(wt, (old, old))
            config = self._maintenance_config(root, archive_root)
            low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
            state = {"workers": {"live": {"run_id": "live", "status": "running", "pid": 99999}}}
            with (
                _isolated_proc_dir(base) as iso_proc,
                _patch_worktree_proc(iso_proc),
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
            ):
                supervisor.maintain_disk_guard(config, state)
            self.assertTrue(state["disk_guard"]["dispatch_blocked"])
            self.assertIn("last_notified_at", state["disk_guard"])
            self.assertEqual(state["workers"]["live"]["status"], "running")
            last_cleanup = state["disk_guard"]["last_cleanup"]
            self.assertEqual((last_cleanup["removed"], last_cleanup["archived"], last_cleanup["failed"]), (1, 1, 0), last_cleanup)
            bundle = next(archive_root.iterdir())
            self.assertEqual((bundle / "files" / "README.md").read_bytes(), big5_bytes)

        # Part 2: injected unexpected UnicodeDecodeError inside archive is isolated
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            wt = root / ".artifacts/worktrees/auto/codex-archive-boom"
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            (wt / "README.md").write_bytes("中文草稿\n".encode("big5"))
            old = datetime.now(timezone.utc).timestamp() - 4 * 86400
            os.utime(wt, (old, old))
            config = self._maintenance_config(root, archive_root)
            low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
            state = {"workers": {"live": {"run_id": "live", "status": "running", "pid": 99999}}}
            real_capture_bytes = worktree_maintenance._git_capture_bytes

            def boom_on_diff(worktree: Path, args: list[str], *, timeout: float = 30.0):
                if "diff" in args and "--binary" in args:
                    raise UnicodeDecodeError("utf-8", b"\xa4\xa4", 0, 1, "invalid start byte")
                return real_capture_bytes(worktree, args, timeout=timeout)

            with (
                _isolated_proc_dir(base) as iso_proc,
                _patch_worktree_proc(iso_proc),
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                mock.patch.object(worktree_maintenance, "_git_capture_bytes", side_effect=boom_on_diff),
            ):
                supervisor.maintain_disk_guard(config, state)
            self.assertTrue(state["disk_guard"]["dispatch_blocked"])
            self.assertIn("last_notified_at", state["disk_guard"])
            self.assertEqual(state["workers"]["live"]["status"], "running")
            self.assertTrue(wt.exists())
            self.assertEqual(list(archive_root.iterdir()), [])
            self.assertEqual(state["disk_guard"]["last_cleanup"]["failed"], 1)

    def test_start_worker_rechecks_disk_guard_after_worktree_creation_and_defers_without_consuming_attempt(self) -> None:
        gib = 1024 ** 3
        total = 16 * gib
        before_free = 5 * gib + 4096
        after_free = 5 * gib - 4096

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve() / "repo"
            self._init_git_repo(root)
            config = self._runtime_config(root, disk_guard={"enabled": True, "min_free_gb": 5.0})
            config["branch_strategy"] = {
                "worker_worktrees": {
                    "enabled": True,
                    "root": ".artifacts/worktrees/auto",
                }
            }
            task = {
                "id": "TASK-DISK-H",
                "status": "in_progress",
                "owner": "Codex",
                "reviewer": "Claude",
                "depends_on": [],
            }
            (root / "ai-status.json").write_text(
                json.dumps({"tasks": [task], "execution_mode": "supervisor_managed_execution"}),
                encoding="utf-8",
            )
            queued_event = supervisor.build_dispatch_event(
                task, "Codex", "owned_in_progress_dispatch", {"TASK-DISK-H": task}
            )
            queue_payload = {
                "event_id": "evt-disk-h",
                "event_key": queued_event["key"],
                "task_id": "TASK-DISK-H",
                "target_agent": "codex",
                "target_display_name": "Codex",
                "reason": "owned_in_progress_dispatch",
                "message": "wake",
                "metadata": {"mode": "execution", "task": dict(task)},
            }
            state: dict = {"queue": {"events": {}}, "workers": {}}
            auto_dir = root / ".artifacts" / "worktrees" / "auto"
            disk_recovered = False

            def fake_disk_usage(_path):
                if disk_recovered:
                    free = 10 * gib
                elif any(auto_dir.glob("*/.git")):
                    free = after_free
                else:
                    free = before_free
                return types.SimpleNamespace(total=total, used=total - free, free=free)

            adapter = mock.Mock()
            adapter.deliver.return_value = DeliveryResult(
                ok=True,
                adapter="test_sink",
                mode="codex",
                target="Codex",
                auto_delivered=True,
                manual_confirmation_required=False,
                run_id="run-after-recovery",
            )
            with (
                mock.patch("shutil.disk_usage", side_effect=fake_disk_usage),
                mock.patch.object(supervisor, "load_event_queue", return_value=[queue_payload]),
                mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                mock.patch.object(supervisor, "build_adapter", return_value=adapter),
            ):
                supervisor.process_queue(config, state, {})

            adapter.deliver.assert_not_called()
            self.assertTrue(state["disk_guard"]["dispatch_blocked"])
            rec = state["queue"]["events"]["evt-disk-h"]
            self.assertEqual(rec.get("attempt_count", 0), 0, rec)
            self.assertEqual(rec.get("deferred_reason"), "disk_guard", rec)
            log_path = root / "ai-activity-log.jsonl"
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(any(e.get("type") == "dispatch_blocked_disk_guard" for e in events), events)

            # After space recovers, maintain_disk_guard clears the block and next process_queue dispatches.
            disk_recovered = True
            state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
            with (
                mock.patch("shutil.disk_usage", side_effect=fake_disk_usage),
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "load_event_queue", return_value=[queue_payload]),
                mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                mock.patch.object(supervisor, "build_adapter", return_value=adapter),
            ):
                supervisor.maintain_disk_guard(config, state)
                supervisor.process_queue(config, state, {})

            self.assertFalse(state["disk_guard"]["dispatch_blocked"])
            adapter.deliver.assert_called_once()
            self.assertEqual(state["queue"]["events"]["evt-disk-h"]["attempt_count"], 1)

    def test_disk_guard_new_block_episode_ignores_prior_cooldown_and_retries_after_enospc(self) -> None:
        import errno

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = self._runtime_config(root, disk_guard={"enabled": True, "notification_cooldown_seconds": 300.0})
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            state: dict = {}
            low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
            ok_snap = self._snapshot(free_gb=20.0, usage_percent=40.0)
            base_time = datetime(2026, 12, 27, 0, 0, 0, tzinfo=timezone.utc)
            current_time = [base_time]
            real_write_log = supervisor.write_activity_log
            fail_log = [False]

            class FakeDateTime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return current_time[0] if tz is None else current_time[0].astimezone(tz)

            def maybe_fail_log(cfg, event):
                if fail_log[0]:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real_write_log(cfg, event)

            def tick(seconds: int, snap: dict, *, fail: bool = False) -> None:
                current_time[0] = base_time + timedelta(seconds=seconds)
                fail_log[0] = fail
                with (
                    mock.patch.object(supervisor, "datetime", FakeDateTime),
                    mock.patch.object(supervisor, "utc_now", return_value=current_time[0].isoformat().replace("+00:00", "Z")),
                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                    mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=snap),
                    mock.patch.object(supervisor, "write_activity_log", side_effect=maybe_fail_log),
                ):
                    supervisor.maintain_disk_guard(config, state)

            # t=0: low -> blocked #1
            tick(0, low_snap)
            # t=31: recovered -> resumed
            tick(31, ok_snap)
            # t=62: low again, ENOSPC on activity log
            tick(62, low_snap, fail=True)
            self.assertTrue(state["disk_guard"]["dispatch_blocked"])
            self.assertIn("last_notification_error", state["disk_guard"])
            self.assertNotIn("last_notified_at", state["disk_guard"])
            # t=93: still low, log writable -> must retry and emit blocked #2
            tick(93, low_snap, fail=False)
            self.assertNotIn("last_notification_error", state["disk_guard"])
            self.assertEqual(
                state["disk_guard"]["last_notified_at"],
                (base_time + timedelta(seconds=93)).isoformat().replace("+00:00", "Z"),
            )
            # t=124: still low -> deduplicated inside cooldown
            tick(124, low_snap, fail=False)

            log_path = root / "ai-activity-log.jsonl"
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            types_seq = [e.get("type") for e in events if e.get("type", "").startswith("disk_guard_")]
            self.assertEqual(
                types_seq,
                ["disk_guard_dispatch_blocked", "disk_guard_dispatch_resumed", "disk_guard_dispatch_blocked"],
                events,
            )

    def test_b_cached_rm_ignored_file_and_concurrent_late_file_and_true_deletion_archive(self) -> None:
        real_copy2 = shutil.copy2
        old = datetime.now(timezone.utc).timestamp() - 4 * 86400
        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)

        # B1: modified tracked README.md, git rm --cached README.md, ignored in .gitignore
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            wt = root / ".artifacts/worktrees/auto/codex-cached-rm-ignored"
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            unique_draft = b"UNIQUE IGNORED DRAFT\nDO NOT DELETE\n"
            (wt / "README.md").write_bytes(unique_draft)
            _git(wt, "rm", "-q", "--cached", "README.md")
            (wt / ".gitignore").write_text("/README.md\n", encoding="utf-8")
            os.utime(wt, (old, old))
            config = self._maintenance_config(root, archive_root)
            state: dict = {}
            with (
                _isolated_proc_dir(base) as iso_proc,
                _patch_worktree_proc(iso_proc),
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
            ):
                supervisor.maintain_disk_guard(config, state)
            last_cleanup = state["disk_guard"]["last_cleanup"]
            self.assertEqual((last_cleanup["removed"], last_cleanup["archived"], last_cleanup["failed"]), (1, 1, 0), last_cleanup)
            bundles = list(archive_root.iterdir())
            self.assertEqual(len(bundles), 1, bundles)
            manifest = json.loads((bundles[0] / "manifest.json").read_text(encoding="utf-8"))
            self.assertNotIn("README.md", manifest.get("deleted_files") or [], manifest)
            archived_readme = bundles[0] / "files" / "README.md"
            self.assertTrue(archived_readme.is_file(), manifest)
            self.assertEqual(archived_readme.read_bytes(), unique_draft)

        # B2: late.txt created concurrently right after shutil.copy2 copies draft.txt
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            wt = root / ".artifacts/worktrees/auto/codex-late-file"
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            (wt / "draft.txt").write_text("first draft\n", encoding="utf-8")
            os.utime(wt, (old, old))
            late_written = [False]

            def copy_and_create_late(src, dst, *args, **kwargs):
                res = real_copy2(src, dst, *args, **kwargs)
                if not late_written[0] and Path(src).name == "draft.txt":
                    late_written[0] = True
                    (wt / "late.txt").write_text("created mid-archive\n", encoding="utf-8")
                return res

            config = self._maintenance_config(root, archive_root)
            state: dict = {}
            with (
                _isolated_proc_dir(base) as iso_proc,
                _patch_worktree_proc(iso_proc),
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                mock.patch("shutil.copy2", side_effect=copy_and_create_late),
            ):
                supervisor.maintain_disk_guard(config, state)
            last_cleanup = state["disk_guard"]["last_cleanup"]
            self.assertEqual((last_cleanup["removed"], last_cleanup["archived"], last_cleanup["failed"]), (0, 0, 1), last_cleanup)
            self.assertEqual(list(archive_root.iterdir()), [])
            self.assertTrue((wt / "draft.txt").exists())
            self.assertTrue((wt / "late.txt").exists())
            self.assertEqual((wt / "late.txt").read_text(encoding="utf-8"), "created mid-archive\n")

        # B3: positive control — genuine tracked deletion recorded in deleted_files
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            wt = root / ".artifacts/worktrees/auto/codex-true-delete"
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            (wt / "README.md").unlink()
            os.utime(wt, (old, old))
            config = self._maintenance_config(root, archive_root)
            state: dict = {}
            with (
                _isolated_proc_dir(base) as iso_proc,
                _patch_worktree_proc(iso_proc),
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
            ):
                supervisor.maintain_disk_guard(config, state)
            last_cleanup = state["disk_guard"]["last_cleanup"]
            self.assertEqual((last_cleanup["removed"], last_cleanup["archived"], last_cleanup["failed"]), (1, 1, 0), last_cleanup)
            self.assertFalse(wt.exists())
            bundle = next(archive_root.iterdir())
            manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest.get("deleted_files"), ["README.md"], manifest)

    def test_d1_open_task_relative_and_absolute_worktree_refs_protected_in_both_entry_points(self) -> None:
        import sys
        from common import canonical_relpath

        old = datetime.now(timezone.utc).timestamp() - 4 * 86400
        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)

        for entry_point in ("maintain_disk_guard", "cleanup_inactive_worker_worktrees"):
            with self.subTest(entry_point=entry_point):
                with tempfile.TemporaryDirectory() as tmpdir:
                    base = Path(tmpdir).resolve()
                    root = base / "repo"
                    archive_root = base / "archive"
                    self._init_git_repo(root)
                    wt = root / ".artifacts/worktrees/auto/note-task"
                    _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                    (wt / "only-copy.txt").write_text("relative ref protected\n", encoding="utf-8")
                    os.utime(wt, (old, old))
                    config = self._maintenance_config(root, archive_root)
                    rel_ref = canonical_relpath(config, wt / "only-copy.txt")
                    self.assertFalse(Path(rel_ref).is_absolute(), rel_ref)

                    def run_entry(proc_dir: Path, run_state: dict) -> dict:
                        with _patch_worktree_proc(proc_dir):
                            if entry_point == "maintain_disk_guard":
                                with (
                                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                                ):
                                    supervisor.maintain_disk_guard(config, run_state)
                                return run_state["disk_guard"]["last_cleanup"]
                            supervisor.cleanup_inactive_worker_worktrees(config, run_state)
                            return run_state["maintenance"]["worker_workspace_cleanup"]["last_result"]

                    # Phase 1: open task with clean synthetic /proc must protect without query errors.
                    (root / "ai-status.json").write_text(
                        json.dumps({
                            "tasks": [{
                                "id": "NOTE-TASK",
                                "status": "in_progress",
                                "artifacts": [rel_ref],
                                "next": f"Preserve {rel_ref}",
                            }]
                        }),
                        encoding="utf-8",
                    )
                    with _isolated_proc_dir(base, name="iso-proc-open") as clean_proc:
                        cleanup = run_entry(clean_proc, {})
                    self.assertEqual((cleanup["removed"], cleanup["archived"]), (0, 0), cleanup)
                    self.assertEqual(cleanup.get("failed", 0), 0, cleanup)
                    self.assertEqual(cleanup.get("errors", []), [], cleanup)
                    self.assertTrue((wt / "only-copy.txt").exists())

                    # Mark task done for subsequent fail-closed, live-process, and positive controls.
                    (root / "ai-status.json").write_text(
                        json.dumps({
                            "tasks": [{
                                "id": "NOTE-TASK",
                                "status": "done",
                                "artifacts": [rel_ref],
                                "next": f"Done {rel_ref}",
                            }]
                        }),
                        encoding="utf-8",
                    )

                    # Phase 2: unreadable unrelated process must fail closed and preserve note-task.
                    unrelated_child = subprocess.Popen(
                        [sys.executable, "-c", "import sys; sys.stdin.read()"],
                        cwd=str(base),
                        stdin=subprocess.PIPE,
                    )
                    try:
                        with _isolated_proc_dir(
                            base,
                            name="iso-proc-unreadable",
                            include_self=False,
                            unreadable_pids=[unrelated_child.pid],
                        ) as bad_proc:
                            bad_cleanup = run_entry(bad_proc, {})
                        self.assertEqual((bad_cleanup["removed"], bad_cleanup["archived"]), (0, 0), bad_cleanup)
                        bad_errors = " ".join(bad_cleanup.get("errors") or [])
                        self.assertIn("process query failed", bad_errors, bad_cleanup)
                        self.assertIn("Permission denied", bad_errors, bad_cleanup)
                        self.assertTrue((wt / "only-copy.txt").exists())
                    finally:
                        if unrelated_child.stdin is not None:
                            unrelated_child.stdin.close()
                        unrelated_child.terminate()
                        unrelated_child.wait(timeout=5)

                    # Phase 3: live child process with cwd=wt must protect note-task without query errors.
                    live_child = subprocess.Popen(
                        [sys.executable, "-c", "import sys; sys.stdin.read()"],
                        cwd=str(wt),
                        stdin=subprocess.PIPE,
                    )
                    try:
                        with _isolated_proc_dir(
                            base,
                            name="iso-proc-live",
                            live_pids=[live_child.pid],
                        ) as live_proc:
                            live_cleanup = run_entry(live_proc, {})
                        self.assertEqual((live_cleanup["removed"], live_cleanup["archived"]), (0, 0), live_cleanup)
                        self.assertEqual(live_cleanup.get("failed", 0), 0, live_cleanup)
                        self.assertEqual(live_cleanup.get("errors", []), [], live_cleanup)
                        self.assertTrue((wt / "only-copy.txt").exists())
                        self.assertNotIn("(deleted)", os.readlink(f"/proc/{live_child.pid}/cwd"))
                    finally:
                        if live_child.stdin is not None:
                            live_child.stdin.close()
                        live_child.terminate()
                        live_child.wait(timeout=5)

                    # Phase 4: positive control — task closed and clean /proc allows reclaim.
                    with _isolated_proc_dir(base, name="iso-proc-done") as done_proc:
                        done_cleanup = run_entry(done_proc, {})
                    self.assertEqual((done_cleanup["removed"], done_cleanup["archived"]), (1, 1), done_cleanup)
                    self.assertEqual(done_cleanup.get("failed", 0), 0, done_cleanup)
                    self.assertEqual(done_cleanup.get("errors", []), [], done_cleanup)
                    self.assertFalse(wt.exists())

    def test_b_nested_protected_worktree_prevents_ancestor_removal_in_both_entry_points(self) -> None:
        import sys
        from control_plane.infra import worktree_maintenance

        old = datetime.now(timezone.utc).timestamp() - 4 * 86400
        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)

        for entry_point in ("maintain_disk_guard", "cleanup_inactive_worker_worktrees"):
            with self.subTest(entry_point=entry_point):
                with tempfile.TemporaryDirectory() as tmpdir:
                    base = Path(tmpdir).resolve()
                    root = base / "repo"
                    archive_root = base / "archive"
                    self._init_git_repo(root)
                    (root / ".gitignore").write_text(".artifacts/\n", encoding="utf-8")
                    _git(root, "add", ".gitignore")
                    _git(root, "commit", "-q", "-m", "ignore artifacts")
                    (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
                    outer = root / ".artifacts/worktrees/auto/owner"
                    inner = outer / ".artifacts/worktrees/auto/verification"
                    _git(root, "worktree", "add", "-q", "--detach", str(outer), "dev")
                    _git(root, "worktree", "add", "-q", "--detach", str(inner), "dev")
                    (outer / "notes.txt").write_text("outer notes\n", encoding="utf-8")
                    (inner / "only-copy.txt").write_text("inner protected copy\n", encoding="utf-8")
                    os.utime(inner, (old, old))
                    os.utime(outer, (old, old))

                    config = self._maintenance_config(root, archive_root)

                    def run_entry(proc_dir: Path, run_state: dict) -> dict:
                        with _patch_worktree_proc(proc_dir):
                            if entry_point == "maintain_disk_guard":
                                with (
                                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                                ):
                                    supervisor.maintain_disk_guard(config, run_state)
                                return run_state["disk_guard"]["last_cleanup"]
                            supervisor.cleanup_inactive_worker_worktrees(config, run_state)
                            return run_state["maintenance"]["worker_workspace_cleanup"]["last_result"]

                    # Phase 1: suspended_approval on inner with clean synthetic /proc protects both trees with no errors.
                    state: dict = {
                        "workers": {
                            "suspended-verif": {
                                "status": "suspended_approval",
                                "workspace_root": str(inner),
                            }
                        }
                    }
                    with _isolated_proc_dir(base, name="iso-proc-suspended") as clean_proc:
                        cleanup = run_entry(clean_proc, state)

                    self.assertEqual((cleanup["removed"], cleanup["archived"]), (0, 0), cleanup)
                    self.assertEqual(cleanup.get("failed", 0), 0, cleanup)
                    self.assertEqual(cleanup.get("errors", []), [], cleanup)
                    self.assertTrue((outer / "notes.txt").exists())
                    self.assertTrue((inner / "only-copy.txt").exists())

                    completed_worker = {
                        "suspended-verif": {
                            "status": "completed",
                            "workspace_root": str(inner),
                        }
                    }

                    # Phase 2a & 2b: fail-closed on initial-scan and mid-cleanup unreadable unrelated process.
                    unrelated_child = subprocess.Popen(
                        [sys.executable, "-c", "import sys; sys.stdin.read()"],
                        cwd=str(base),
                        stdin=subprocess.PIPE,
                    )
                    try:
                        # Phase 2a: initial-scan query failure.
                        with _isolated_proc_dir(
                            base,
                            name="iso-proc-unreadable",
                            include_self=False,
                            unreadable_pids=[unrelated_child.pid],
                        ) as bad_proc:
                            bad_cleanup = run_entry(bad_proc, {"workers": dict(completed_worker)})
                        self.assertEqual((bad_cleanup["removed"], bad_cleanup["archived"]), (0, 0), bad_cleanup)
                        bad_errors = " ".join(bad_cleanup.get("errors") or [])
                        self.assertIn("process query failed", bad_errors, bad_cleanup)
                        self.assertIn("Permission denied", bad_errors, bad_cleanup)
                        self.assertTrue((outer / "notes.txt").exists())
                        self.assertTrue((inner / "only-copy.txt").exists())

                        # Phase 2b: mid-cleanup query failure reproduces exact pre-merge error.
                        mid_proc = base / "iso-proc-mid-unreadable"
                        mid_net = mid_proc / "net"
                        mid_net.mkdir(parents=True, exist_ok=True)
                        (mid_net / "unix").write_text(
                            "Num RefCount Protocol Flags Type St Inode Path\n",
                            encoding="utf-8",
                        )
                        mid_pid_dir = mid_proc / str(unrelated_child.pid)
                        (mid_pid_dir / "fd").mkdir(parents=True, exist_ok=True)
                        (mid_pid_dir / "cmdline").write_bytes(b"")
                        (mid_pid_dir / "environ").write_bytes(b"")
                        (mid_pid_dir / "maps").write_bytes(b"")
                        (mid_pid_dir / "cwd").symlink_to(base)
                        (mid_pid_dir / "exe").symlink_to(f"/proc/{unrelated_child.pid}/exe")
                        orig_safe_proc = worktree_maintenance._safe_process_reference_texts
                        calls = {"n": 0}

                        def fail_on_second_scan(proc: Path = Path("/proc")):
                            calls["n"] += 1
                            if calls["n"] == 2:
                                mid_pid_dir.chmod(0o000)
                            return orig_safe_proc(proc)

                        try:
                            with mock.patch.object(
                                worktree_maintenance,
                                "_safe_process_reference_texts",
                                side_effect=fail_on_second_scan,
                            ):
                                mid_cleanup = run_entry(mid_proc, {"workers": dict(completed_worker)})
                        finally:
                            if mid_pid_dir.exists():
                                mid_pid_dir.chmod(0o700)

                        self.assertGreaterEqual(calls["n"], 2, (entry_point, calls, mid_cleanup))
                        self.assertEqual((mid_cleanup["removed"], mid_cleanup["archived"]), (0, 0), mid_cleanup)
                        self.assertGreaterEqual(mid_cleanup.get("failed", 0), 1, mid_cleanup)
                        mid_errors = " ".join(mid_cleanup.get("errors") or [])
                        self.assertIn("worktree preserved: query failed: process query failed", mid_errors, mid_cleanup)
                        self.assertTrue((outer / "notes.txt").exists())
                        self.assertTrue((inner / "only-copy.txt").exists())
                    finally:
                        if unrelated_child.stdin is not None:
                            unrelated_child.stdin.close()
                        unrelated_child.terminate()
                        unrelated_child.wait(timeout=5)

                    # Phase 3: live child process with cwd=inner protects both trees without query errors.
                    live_child = subprocess.Popen(
                        [sys.executable, "-c", "import sys; sys.stdin.read()"],
                        cwd=str(inner),
                        stdin=subprocess.PIPE,
                    )
                    try:
                        with _isolated_proc_dir(
                            base,
                            name="iso-proc-live",
                            live_pids=[live_child.pid],
                        ) as live_proc:
                            live_cleanup = run_entry(live_proc, {"workers": dict(completed_worker)})
                        self.assertEqual((live_cleanup["removed"], live_cleanup["archived"]), (0, 0), live_cleanup)
                        self.assertEqual(live_cleanup.get("failed", 0), 0, live_cleanup)
                        self.assertEqual(live_cleanup.get("errors", []), [], live_cleanup)
                        self.assertTrue((outer / "notes.txt").exists())
                        self.assertTrue((inner / "only-copy.txt").exists())
                        self.assertNotIn("(deleted)", os.readlink(f"/proc/{live_child.pid}/cwd"))
                    finally:
                        if live_child.stdin is not None:
                            live_child.stdin.close()
                        live_child.terminate()
                        live_child.wait(timeout=5)

                    # Phase 4: positive control — once inner worker is completed and /proc is clean, deepest-first cleans inner then outer.
                    with _isolated_proc_dir(base, name="iso-proc-done") as done_proc:
                        done_cleanup = run_entry(done_proc, {"workers": dict(completed_worker)})
                    self.assertEqual((done_cleanup["removed"], done_cleanup["archived"]), (2, 2), done_cleanup)
                    self.assertEqual(done_cleanup.get("failed", 0), 0, done_cleanup)
                    self.assertEqual(done_cleanup.get("errors", []), [], done_cleanup)
                    self.assertFalse(outer.exists())
                    self.assertFalse(inner.exists())

    def test_d_archive_prune_protects_open_task_live_process_and_query_failure(self) -> None:
        import sys
        from control_plane.infra import worktree_maintenance

        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        two_days_ago = datetime.now(timezone.utc).timestamp() - 2 * 86400

        def make_archived_bundle(base: Path, *, name: str) -> tuple[Path, Path, dict, Path, Path]:
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            wt = root / ".artifacts/worktrees/auto" / name
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            (wt / "only-copy.txt").write_text("sole archive backup\n", encoding="utf-8")
            config = self._maintenance_config(root, archive_root)
            with _isolated_proc_dir(base, name="iso-proc-setup") as setup_proc:
                res = worktree_maintenance.release_inactive_worker_worktrees(
                    config, {"workers": {}}, None, proc=setup_proc
                )
            self.assertEqual((res["removed"], res["archived"]), (1, 1), res)
            bundles = list(archive_root.iterdir())
            self.assertEqual(len(bundles), 1)
            bundle = bundles[0]
            self.assertTrue((bundle / "files" / "only-copy.txt").exists())
            return root, archive_root, config, bundle, bundle / "files" / "only-copy.txt"

        for prune_mode in ("age", "size"):
            for scenario in ("open_task_abs", "open_task_rel", "live_process", "status_unreadable", "proc_unreadable", "unreferenced_control"):
                with self.subTest(prune_mode=prune_mode, scenario=scenario):
                    with tempfile.TemporaryDirectory() as tmpdir:
                        base = Path(tmpdir).resolve()
                        root, archive_root, config, bundle, backup_file = make_archived_bundle(base, name="wt-sole")
                        if prune_mode == "age":
                            os.utime(bundle, (two_days_ago, two_days_ago))
                        else:
                            config["supervisor"]["worker_workspace_cleanup"]["archive_retention_days"] = 30.0
                            config["supervisor"]["worker_workspace_cleanup"]["archive_max_total_bytes"] = 1

                        child = None
                        try:
                            if scenario == "open_task_abs":
                                (root / "ai-status.json").write_text(
                                    json.dumps({"tasks": [{"id": "ARCH-1", "status": "in_progress", "next": f"See {backup_file}", "artifacts": [str(backup_file)]}]}),
                                    encoding="utf-8",
                                )
                            elif scenario == "open_task_rel":
                                rel_archive_root = root / ".orchestrator" / "archive"
                                rel_archive_root.mkdir(parents=True, exist_ok=True)
                                moved = rel_archive_root / bundle.name
                                bundle.rename(moved)
                                bundle = moved
                                backup_file = bundle / "files" / "only-copy.txt"
                                if prune_mode == "age":
                                    os.utime(bundle, (two_days_ago, two_days_ago))
                                config["supervisor"]["worker_workspace_cleanup"]["archive_root"] = str(rel_archive_root)
                                rel_ref = str(backup_file.relative_to(root))
                                (root / "ai-status.json").write_text(
                                    json.dumps({"tasks": [{"id": "ARCH-REL", "status": "in_progress", "next": f"Keep {rel_ref}", "artifacts": [rel_ref]}]}),
                                    encoding="utf-8",
                                )
                            elif scenario == "live_process":
                                child = subprocess.Popen(
                                    [sys.executable, "-c", "import sys; sys.stdin.read()"],
                                    cwd=str(bundle / "files"),
                                    stdin=subprocess.PIPE,
                                )
                            elif scenario == "status_unreadable":
                                (root / "ai-status.json").write_text("{broken-json", encoding="utf-8")

                            state: dict = {}
                            proc_patch = (
                                mock.patch.object(
                                    worktree_maintenance,
                                    "_safe_process_reference_texts",
                                    return_value=(None, "process query failed: mocked"),
                                )
                                if scenario == "proc_unreadable"
                                else mock.patch.object(supervisor, "maintain_resource_guard", return_value=False)
                            )
                            with (
                                _isolated_proc_dir(
                                    base,
                                    name="iso-proc-run",
                                    live_pids=[child.pid] if child is not None else (),
                                ) as run_proc,
                                _patch_worktree_proc(run_proc),
                                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                                proc_patch,
                            ):
                                supervisor.maintain_disk_guard(config, state)

                            prune_rec = state["disk_guard"].get("last_archive_prune") or {"removed": 0}
                            if scenario == "unreferenced_control":
                                self.assertEqual(prune_rec["removed"], 1, prune_rec)
                                self.assertFalse(bundle.exists())
                            else:
                                self.assertEqual(prune_rec["removed"], 0, prune_rec)
                                if scenario in ("open_task_abs", "open_task_rel", "live_process"):
                                    self.assertEqual(prune_rec.get("errors", []), [], prune_rec)
                                self.assertTrue(backup_file.exists(), f"{prune_mode}/{scenario} deleted {backup_file}")
                        finally:
                            if child is not None:
                                if child.stdin is not None:
                                    child.stdin.close()
                                child.terminate()
                                child.wait(timeout=5)

    def test_b_nested_bare_repo_and_hidden_index_flags_are_preserved(self) -> None:
        from control_plane.infra import worktree_maintenance

        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        four_days_ago = datetime.now(timezone.utc).timestamp() - 4 * 86400

        for entrypoint in ("disk_guard", "inactive_cleanup"):
            for scenario in (
                "nested_bare_repo",
                "assume_unchanged_dirty",
                "assume_unchanged_clean_status",
                "skip_worktree_dirty",
                "skip_worktree_clean_status",
            ):
                with self.subTest(entrypoint=entrypoint, scenario=scenario):
                    with tempfile.TemporaryDirectory() as tmpdir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        archive_root = base / "archive"
                        self._init_git_repo(root)
                        (root / ".gitignore").write_text(".artifacts/\n", encoding="utf-8")
                        _git(root, "add", ".gitignore")
                        _git(root, "commit", "-q", "-m", "ignore artifacts")
                        (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
                        wt = root / ".artifacts/worktrees/auto/wt-b"
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                        include_notes = scenario in ("nested_bare_repo", "assume_unchanged_dirty", "skip_worktree_dirty")
                        if include_notes:
                            (wt / "notes.txt").write_text("notes backup\n", encoding="utf-8")

                        sole_ref = None
                        if scenario == "nested_bare_repo":
                            bare = wt / ".artifacts" / "local.git"
                            bare.mkdir(parents=True, exist_ok=True)
                            _git(bare, "init", "--bare", "-q")
                            src = base / "src"
                            self._init_git_repo(src)
                            (src / "sole.txt").write_text("sole commit\n", encoding="utf-8")
                            _git(src, "add", "sole.txt")
                            _git(src, "commit", "-q", "-m", "sole")
                            _git(src, "push", "-q", str(bare), "HEAD:refs/heads/sole")
                            sole_ref = _git(bare, "rev-parse", "refs/heads/sole").stdout.strip()
                        elif scenario.startswith("assume_unchanged"):
                            _git(wt, "update-index", "--assume-unchanged", "README.md")
                            (wt / "README.md").write_text("sole hidden draft assume-unchanged\n", encoding="utf-8")
                        else:
                            _git(wt, "update-index", "--skip-worktree", "README.md")
                            (wt / "README.md").write_text("sole hidden draft skip-worktree\n", encoding="utf-8")

                        os.utime(wt, (four_days_ago, four_days_ago))
                        config = self._maintenance_config(root, archive_root)
                        state: dict = {"workers": {}}
                        with _isolated_proc_dir(base) as iso_proc, _patch_worktree_proc(iso_proc):
                            if entrypoint == "disk_guard":
                                with (
                                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                                ):
                                    supervisor.maintain_disk_guard(config, state)
                                res = state["disk_guard"]["last_cleanup"]
                            else:
                                worktree_maintenance.cleanup_inactive_worker_worktrees(config, state)
                                res = state["maintenance"]["worker_workspace_cleanup"]["last_result"]

                        self.assertEqual((res["removed"], res["archived"]), (0, 0), res)
                        self.assertTrue(wt.exists(), f"{entrypoint}/{scenario} deleted {wt}")
                        if scenario == "nested_bare_repo":
                            bare = wt / ".artifacts" / "local.git"
                            self.assertTrue(bare.is_dir())
                            self.assertEqual(_git(bare, "rev-parse", "refs/heads/sole").stdout.strip(), sole_ref)
                        elif scenario.startswith("assume_unchanged"):
                            self.assertEqual((wt / "README.md").read_text(encoding="utf-8"), "sole hidden draft assume-unchanged\n")
                            self.assertEqual(res["failed"], 1, res)
                        else:
                            self.assertEqual((wt / "README.md").read_text(encoding="utf-8"), "sole hidden draft skip-worktree\n")
                            self.assertEqual(res["failed"], 1, res)

    def test_d_default_artifact_retention_protects_open_tasks_open_fds_and_query_failures(self) -> None:
        import sys
        import time
        from control_plane.infra import artifact_retention

        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        fifteen_days_ago = datetime.now(timezone.utc).timestamp() - 15 * 86400

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            orch = root / ".orchestrator"
            for sub in ("logs", "worker-results", "chair-reviews"):
                (orch / sub).mkdir(parents=True, exist_ok=True)

            log_ref = orch / "logs" / "task.log"
            result_ref = orch / "worker-results" / "only-copy.json"
            held_file = orch / "chair-reviews" / "held.txt"
            unref_log = orch / "logs" / "unreferenced.log"
            for fp, text in (
                (log_ref, "referenced log\n"),
                (result_ref, '{"sole": true}\n'),
                (held_file, "open fd file\n"),
                (unref_log, "unreferenced\n"),
            ):
                fp.write_text(text, encoding="utf-8")
                os.utime(fp, (fifteen_days_ago, fifteen_days_ago))

            rel_result = str(result_ref.relative_to(root))
            status_path = root / "ai-status.json"
            status_path.write_text(
                json.dumps({
                    "tasks": [
                        {
                            "id": "RET-1",
                            "status": "in_progress",
                            "next": f"Read {log_ref}",
                            "artifacts": [rel_result],
                        }
                    ]
                }),
                encoding="utf-8",
            )
            (root / "ai-activity-log.jsonl").write_text("", encoding="utf-8")
            config = {
                "paths": {
                    "state_file": str(orch / "state.json"),
                    "status_file": str(status_path),
                    "activity_log": str(root / "ai-activity-log.jsonl"),
                },
            }

            child = subprocess.Popen(
                [sys.executable, "-c", "import sys; f = open(sys.argv[1], 'r'); sys.stdin.read()", str(held_file)],
                stdin=subprocess.PIPE,
            )
            iso_proc = base / "iso-proc-ret"
            iso_proc.mkdir(parents=True, exist_ok=True)
            self.addCleanup(lambda: iso_proc.exists() and iso_proc.chmod(0o700))
            try:
                # Wait briefly until the child actually holds an open FD to held_file.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    fds = [
                        os.readlink(p)
                        for p in (Path("/proc") / str(child.pid) / "fd").iterdir()
                        if p.is_symlink()
                    ]
                    if str(held_file) in fds:
                        break
                    time.sleep(0.02)

                # Normal default maintain_disk_guard -> prune_runtime_artifacts: only unreferenced.log removed.
                state: dict = {}
                with (
                    _isolated_proc_dir(base, name="iso-proc-live", live_pids=[child.pid]) as live_proc,
                    _patch_artifact_proc(live_proc),
                ):
                    with (
                        mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                        mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                        mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                    ):
                        supervisor.maintain_disk_guard(config, state)

                    ret = state["disk_guard"].get("last_artifact_retention") or {}
                    self.assertEqual(ret.get("errors", []), [], ret)
                    self.assertEqual(ret.get("removed"), 1, ret)
                    self.assertFalse(unref_log.exists())
                    self.assertTrue(log_ref.exists())
                    self.assertTrue(result_ref.exists())
                    self.assertTrue(held_file.exists())
                    self.assertEqual(ret["directories"]["logs"]["skipped_referenced"], 1, ret)
                    self.assertEqual(ret["directories"]["worker-results"]["skipped_referenced"], 1, ret)
                    self.assertEqual(ret["directories"]["chair-reviews"]["skipped_referenced"], 1, ret)
                    child_fds = [os.readlink(p) for p in (Path("/proc") / str(child.pid) / "fd").iterdir() if p.is_symlink()]
                    self.assertIn(str(held_file), child_fds)
                    self.assertFalse(any("(deleted)" in fd for fd in child_fds), child_fds)

                    # Fail-closed when status_file is corrupt or proc is unreadable.
                    unref_log2 = orch / "logs" / "unreferenced2.log"
                    unref_log2.write_text("x\n", encoding="utf-8")
                    os.utime(unref_log2, (fifteen_days_ago, fifteen_days_ago))
                    valid_status = status_path.read_text(encoding="utf-8")
                    status_path.write_text("{corrupt", encoding="utf-8")
                    bad_board = artifact_retention.prune_runtime_artifacts(config, {})
                self.assertEqual(bad_board["removed"], 0, bad_board)
                self.assertTrue(bad_board["errors"], bad_board)
                self.assertTrue(unref_log2.exists())
                status_path.write_text(valid_status, encoding="utf-8")

                iso_proc.chmod(0o000)
                bad_proc = artifact_retention.prune_runtime_artifacts(config, {}, proc=iso_proc)
                iso_proc.chmod(0o700)
                self.assertEqual(bad_proc["removed"], 0, bad_proc)
                self.assertTrue(bad_proc["errors"], bad_proc)
                self.assertTrue(unref_log2.exists())
            finally:
                iso_proc.chmod(0o700)
                if child.stdin is not None:
                    child.stdin.close()
                child.terminate()
                child.wait(timeout=5)

            # After child exits (FD closed), held_file is eligible and pruned.
            with _isolated_proc_dir(base, name="iso-proc-clean") as clean_proc:
                after = artifact_retention.prune_runtime_artifacts(config, {}, proc=clean_proc)
            self.assertEqual(after.get("errors", []), [], after)
            self.assertFalse(held_file.exists(), after)
            self.assertTrue(log_ref.exists())
            self.assertTrue(result_ref.exists())

    def test_h3_disk_guard_suppresses_priority_preemption_until_recovery(self) -> None:
        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        ok_snap = self._snapshot(free_gb=30.0, usage_percent=50.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "ai-activity-log.jsonl").write_text("", encoding="utf-8")
            (root / "ai-status.json").write_text(
                json.dumps({
                    "tasks": [
                        {"id": "TASK-A", "status": "in_progress", "owner": "Codex", "reviewer": "Claude", "depends_on": []},
                        {"id": "TASK-B", "status": "review", "owner": "Claude", "reviewer": "Codex", "depends_on": []},
                    ]
                }),
                encoding="utf-8",
            )
            config = {
                "paths": {
                    "status_file": str(root / "ai-status.json"),
                    "activity_log": str(root / "ai-activity-log.jsonl"),
                    "state_file": str(root / ".orchestrator/state.json"),
                    "event_queue": str(root / ".orchestrator/event-queue.jsonl"),
                },
                "schema": {
                    "tasks_path": "tasks",
                    "task_id_field": "id",
                    "assignee_field": "owner",
                    "reviewer_field": "reviewer",
                },
                "supervisor": {"stall_after_seconds": 300, "disk_guard": {"enabled": True, "min_free_gb": 5.0}},
                "ready_dispatcher": {
                    "active_worker_statuses": [
                        "running", "started", "waiting_approval", "manual_pending",
                        "retry_backoff", "suspended_approval", "stalled", "fallback",
                    ],
                    "dependency_done_statuses": ["done"],
                    "dispatch_cooldown_seconds": 300,
                    "max_tasks_per_agent": 1,
                },
                "providers": {},
                "agents": {
                    "codex": {"id": "codex", "display_name": "Codex"},
                    "claude": {"id": "claude", "display_name": "Claude"},
                },
            }
            state: dict = {
                "queue": {"events": {"evt-a": {"status": "started"}, "evt-dead": {"status": "started"}}},
                "workers": {
                    "codex-20260101T000000Z-aaaa": {
                        "run_id": "codex-20260101T000000Z-aaaa",
                        "task_id": "TASK-A",
                        "provider": "codex",
                        "agent_id": "codex",
                        "status": "running",
                        "queue_event_id": "evt-a",
                        "pid": 12345,
                        "last_event_at": "2999-01-01T00:00:00Z",
                        "request_snapshot": {"reason": "owned_in_progress_dispatch"},
                    },
                    "claude-20260101T000000Z-dead": {
                        "run_id": "claude-20260101T000000Z-dead",
                        "task_id": "TASK-B",
                        "provider": "claude",
                        "agent_id": "claude",
                        "status": "running",
                        "queue_event_id": "evt-dead",
                        "pid": 54321,
                        "last_event_at": "2026-01-01T00:00:00Z",
                        "request_snapshot": {"reason": "owned_in_progress_dispatch"},
                    },
                },
            }

            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
            ):
                supervisor.maintain_disk_guard(config, state)
            self.assertTrue(state["disk_guard"]["dispatch_blocked"])

            def fake_alive(pid):
                return pid == 12345

            with (
                mock.patch.object(supervisor, "load_approval_state", return_value={"pending": [], "history": []}),
                mock.patch.object(supervisor, "load_provider_report", return_value={}),
                mock.patch.object(supervisor, "retry_due_workers", return_value=False),
                mock.patch.object(supervisor, "pid_is_alive", side_effect=fake_alive),
                mock.patch.object(supervisor, "terminate_worker_pid") as terminate_mock,
                mock.patch.object(supervisor, "detect_worker_failure", return_value=None),
                mock.patch.object(supervisor, "finalize_exited_worker", return_value=True) as finalize_mock,
            ):
                supervisor.poll_workers(config, state)

            terminate_mock.assert_not_called()
            self.assertEqual(state["workers"]["codex-20260101T000000Z-aaaa"]["status"], "running")
            self.assertEqual(state["queue"]["events"]["evt-a"]["status"], "started")
            # Dead worker fault/exit handling continues uninterrupted.
            finalize_mock.assert_called_once()
            self.assertEqual(finalize_mock.call_args.args[2]["run_id"], "claude-20260101T000000Z-dead")

            # After disk recovery, priority preemption resumes.
            state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
            state["workers"].pop("claude-20260101T000000Z-dead", None)
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=ok_snap),
            ):
                supervisor.maintain_disk_guard(config, state)
            self.assertFalse(state["disk_guard"]["dispatch_blocked"])

            with (
                mock.patch.object(supervisor, "load_approval_state", return_value={"pending": [], "history": []}),
                mock.patch.object(supervisor, "load_provider_report", return_value={}),
                mock.patch.object(supervisor, "retry_due_workers", return_value=False),
                mock.patch.object(supervisor, "pid_is_alive", side_effect=fake_alive),
                mock.patch.object(supervisor, "terminate_worker_pid") as terminate_mock,
                mock.patch.object(supervisor, "detect_worker_failure", return_value=None),
            ):
                supervisor.poll_workers(config, state)

            terminate_mock.assert_called_once_with(12345)
            self.assertEqual(state["workers"]["codex-20260101T000000Z-aaaa"]["status"], "superseded")
            self.assertEqual(state["queue"]["events"]["evt-a"]["status"], "completed")

    def test_h4_file_inbox_fallback_defers_before_worktree_creation_under_disk_guard(self) -> None:
        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        ok_snap = self._snapshot(free_gb=30.0, usage_percent=50.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            self._init_git_repo(root)
            inbox_dir = root / ".llm-inbox"
            activity_log = root / "ai-activity-log.jsonl"
            activity_log.write_text("", encoding="utf-8")
            status_path = root / "ai-status.json"
            status_path.write_text(
                json.dumps({"tasks": [{"id": "TASK-H4", "status": "in_progress", "owner": "Codex", "reviewer": "Claude"}]}),
                encoding="utf-8",
            )
            config = {
                "paths": {
                    "status_file": str(status_path),
                    "activity_log": str(activity_log),
                    "state_file": str(root / ".orchestrator/state.json"),
                    "event_queue": str(root / ".orchestrator/event-queue.jsonl"),
                    "worker_evidence_dir": str(root / ".orchestrator/evidence"),
                    "inbox_dir": str(inbox_dir),
                },
                "branch_strategy": {
                    "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                },
                "supervisor": {
                    "disk_guard": {"enabled": True, "min_free_gb": 5.0},
                },
                "worker_retry": {
                    "enabled": True,
                    "max_attempts": 2,
                    "fallback_mode": "file_inbox",
                },
                "ready_dispatcher": {
                    "max_tasks_per_agent": 2,
                    "active_worker_statuses": ["running", "manual_pending", "retry_backoff", "fallback"],
                },
                "providers": {"codex": {"adapter": "file_inbox", "delivery_mode": "file_inbox", "retry": {"max_attempts": 2, "fallback_mode": "file_inbox"}}},
                "agents": {
                    "codex": {"id": "codex", "display_name": "Codex", "provider": "codex", "adapter": "file_inbox"},
                    "claude": {"id": "claude", "display_name": "Claude", "provider": "claude", "adapter": "file_inbox"},
                },
            }
            worker = {
                "run_id": "codex-h4-1",
                "task_id": "TASK-H4",
                "provider": "codex",
                "agent_id": "codex",
                "status": "running",
                "queue_event_id": "evt-h4",
                "attempt_count": 2,
                "retry_count": 2,
                "request_snapshot": {
                    "agent_id": "codex",
                    "provider": "codex",
                    "delivery_mode": "codex_cli",
                    "task_id": "TASK-H4",
                    "reason": "owned_in_progress_dispatch",
                    "message": "Continue TASK-H4",
                    "metadata": {"task": {"id": "TASK-H4", "status": "in_progress", "owner": "Codex", "reviewer": "Claude"}},
                },
            }
            state: dict = {
                "workers": {"codex-h4-1": worker},
                "queue": {"events": {"evt-h4": {"status": "started", "run_id": "codex-h4-1", "attempt_count": 2}}},
            }

            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
            ):
                supervisor.maintain_disk_guard(config, state)
            self.assertTrue(state["disk_guard"]["dispatch_blocked"])

            wt_root = root / ".artifacts" / "worktrees" / "auto"
            with mock.patch.object(supervisor, "ensure_task_brief", return_value=None):
                handled, changed = supervisor.maybe_trigger_retry_or_fallback(
                    config, state, {}, worker, "connection timed out"
                )
            self.assertTrue(handled and changed)
            self.assertEqual(worker["status"], "retry_backoff", worker)
            self.assertEqual(worker.get("deferred_delivery_mode"), "file_inbox", worker)
            self.assertEqual(list(wt_root.iterdir()) if wt_root.exists() else [], [])
            inbox_files = list(inbox_dir.rglob("*")) if inbox_dir.exists() else []
            self.assertEqual([p for p in inbox_files if p.is_file()], [])
            manual_workers = [w for w in state["workers"].values() if w.get("status") == "manual_pending"]
            self.assertEqual(manual_workers, [], manual_workers)
            events = [json.loads(line) for line in activity_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertFalse(any(e.get("type") == "worker_fallback_started" for e in events), events)

            # Recover disk and run retry_due_workers twice -> delivered EXACTLY ONCE.
            state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=ok_snap),
                mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
            ):
                supervisor.maintain_disk_guard(config, state)
                self.assertFalse(state["disk_guard"]["dispatch_blocked"])
                now_dt = datetime.now(timezone.utc) + timedelta(seconds=60)
                supervisor.retry_due_workers(config, state, {}, now_dt)
                supervisor.retry_due_workers(config, state, {}, now_dt)

            self.assertEqual(worker["status"], "fallback", worker)
            self.assertEqual(len(list(wt_root.iterdir())), 1)
            inbox_files = [p for p in inbox_dir.rglob("*") if p.is_file()]
            self.assertEqual(len(inbox_files), 1, inbox_files)
            manual_workers = [w for w in state["workers"].values() if w.get("status") == "manual_pending"]
            self.assertEqual(len(manual_workers), 1, manual_workers)
            events = [json.loads(line) for line in activity_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            fb_events = [e for e in events if e.get("type") == "worker_fallback_started"]
            self.assertEqual(len(fb_events), 1, fb_events)

    def test_p_chmod_000_single_pid_dir_protects_worktree_and_artifact_retention(self) -> None:
        import sys
        import time
        from control_plane.infra import artifact_retention, worktree_maintenance

        four_days_ago = datetime.now(timezone.utc).timestamp() - 4 * 86400
        fifteen_days_ago = datetime.now(timezone.utc).timestamp() - 15 * 86400

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            self._init_git_repo(root)
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            wt = root / ".artifacts/worktrees/auto/wt-p"
            _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
            os.utime(wt, (four_days_ago, four_days_ago))

            orch = root / ".orchestrator"
            (orch / "logs").mkdir(parents=True, exist_ok=True)
            old_log = orch / "logs" / "old.log"
            old_log.write_text("old log\n", encoding="utf-8")
            os.utime(old_log, (fifteen_days_ago, fifteen_days_ago))

            config = self._maintenance_config(root, archive_root)
            child = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                cwd=str(wt),
                stdin=subprocess.PIPE,
            )
            iso_proc = base / "iso-proc-p-wm-ar"
            pid_dir = iso_proc / str(child.pid)
            pid_fd_dir = pid_dir / "fd"
            self.addCleanup(lambda: pid_dir.exists() and pid_dir.chmod(0o700))
            try:
                pid_fd_dir.mkdir(parents=True, exist_ok=True)
                (pid_dir / "cwd").symlink_to(wt)
                (pid_dir / "exe").symlink_to(f"/proc/{child.pid}/exe")
                (pid_fd_dir / "0").symlink_to(f"/proc/{child.pid}/fd/0")
                pid_dir.chmod(0o000)

                # WM: prune_stale_worker_worktrees & cleanup_inactive_worker_worktrees
                wm_stale = worktree_maintenance.prune_stale_worker_worktrees(config, {"workers": {}}, {}, proc=iso_proc)
                self.assertEqual(wm_stale["removed"], 0, wm_stale)
                self.assertTrue(wm_stale["errors"], wm_stale)
                self.assertTrue(wt.exists())

                wm_state: dict = {"workers": {}}
                worktree_maintenance.cleanup_inactive_worker_worktrees(config, wm_state, proc=iso_proc)
                wm_inactive = wm_state["maintenance"]["worker_workspace_cleanup"]["last_result"]
                self.assertEqual(wm_inactive["removed"], 0, wm_inactive)
                self.assertTrue(wm_inactive["errors"], wm_inactive)
                self.assertTrue(wt.exists())

                # AR: prune_runtime_artifacts
                ar_res = artifact_retention.prune_runtime_artifacts(config, {}, proc=iso_proc)
                self.assertEqual(ar_res["removed"], 0, ar_res)
                self.assertTrue(ar_res["errors"], ar_res)
                self.assertTrue(old_log.exists())
                self.assertNotIn("(deleted)", os.readlink(f"/proc/{child.pid}/cwd"))
            finally:
                pid_dir.chmod(0o700)
                if child.stdin is not None:
                    child.stdin.close()
                child.terminate()
                child.wait(timeout=5)

            # Positive control after child exits (remove exited PID dir from synthetic proc).
            import shutil
            shutil.rmtree(pid_dir)
            ar_after = artifact_retention.prune_runtime_artifacts(config, {}, proc=iso_proc)
            self.assertEqual(ar_after["removed"], 1, ar_after)
            self.assertEqual(ar_after["errors"], [], ar_after)
            self.assertFalse(old_log.exists())

            wm_after = worktree_maintenance.prune_stale_worker_worktrees(config, {"workers": {}}, {}, proc=iso_proc)
            self.assertEqual(wm_after["removed"], 1, wm_after)
            self.assertEqual(wm_after["errors"], [], wm_after)
            self.assertFalse(wt.exists())

    def test_b_nested_repo_in_ignored_node_modules_and_unreferenced_detached_commit_preserved(self) -> None:
        from control_plane.infra import worktree_maintenance

        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        four_days_ago = datetime.now(timezone.utc).timestamp() - 4 * 86400

        for entrypoint in ("disk_guard", "inactive_cleanup"):
            for scenario in (
                "node_modules_nested_repo",
                "detached_unreferenced_commit_dirty",
                "detached_unreferenced_commit_clean",
                "reachable_detached_with_notes",
            ):
                with self.subTest(entrypoint=entrypoint, scenario=scenario):
                    with tempfile.TemporaryDirectory() as tmpdir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        archive_root = base / "archive"
                        self._init_git_repo(root)
                        (root / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
                        _git(root, "add", ".gitignore")
                        _git(root, "commit", "-q", "-m", "ignore node_modules")
                        (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
                        wt = root / ".artifacts/worktrees/auto/wt-b2"
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")

                        if scenario in ("node_modules_nested_repo", "detached_unreferenced_commit_dirty", "reachable_detached_with_notes"):
                            (wt / "notes.txt").write_text("notes backup\n", encoding="utf-8")

                        if scenario == "node_modules_nested_repo":
                            nested = wt / "node_modules" / "local"
                            nested.mkdir(parents=True, exist_ok=True)
                            _git(nested, "init", "-q", "-b", "main")
                            (nested / "sole.txt").write_text("nested node_modules sole\n", encoding="utf-8")
                        elif scenario.startswith("detached_unreferenced_commit"):
                            (wt / "sole.txt").write_text("detached sole commit\n", encoding="utf-8")
                            _git(wt, "add", "sole.txt")
                            _git(wt, "commit", "-q", "-m", "detached sole commit")

                        os.utime(wt, (four_days_ago, four_days_ago))
                        config = self._maintenance_config(root, archive_root)
                        state: dict = {"workers": {}}
                        with _isolated_proc_dir(base) as iso_proc, _patch_worktree_proc(iso_proc):
                            if entrypoint == "disk_guard":
                                with (
                                    mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                                    mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                                    mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                                    mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                                    mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                                ):
                                    supervisor.maintain_disk_guard(config, state)
                                res = state["disk_guard"]["last_cleanup"]
                            else:
                                worktree_maintenance.cleanup_inactive_worker_worktrees(config, state)
                                res = state["maintenance"]["worker_workspace_cleanup"]["last_result"]

                        if scenario == "reachable_detached_with_notes":
                            self.assertEqual((res["removed"], res["archived"], res["failed"]), (1, 1, 0), res)
                            self.assertFalse(wt.exists())
                            manifests = list(archive_root.rglob("manifest.json"))
                            self.assertEqual(len(manifests), 1, manifests)
                            manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
                            expected_head = _git(root, "rev-parse", "dev").stdout.strip()
                            self.assertEqual(manifest.get("head_sha"), expected_head, manifest)
                        else:
                            self.assertEqual((res["removed"], res["archived"]), (0, 0), res)
                            self.assertTrue(wt.exists(), f"{entrypoint}/{scenario} deleted {wt}")
                            if scenario == "node_modules_nested_repo":
                                self.assertEqual(
                                    (wt / "node_modules" / "local" / "sole.txt").read_text(encoding="utf-8"),
                                    "nested node_modules sole\n",
                                )
                            else:
                                self.assertEqual(
                                    (wt / "sole.txt").read_text(encoding="utf-8"),
                                    "detached sole commit\n",
                                )

    def test_d_retention_protects_self_fd_late_child_fd_dir_ref_and_refuses_symlink_escape(self) -> None:
        import sys
        import time
        from control_plane.infra import artifact_retention

        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        fifteen_days_ago = datetime.now(timezone.utc).timestamp() - 15 * 86400

        for scenario in ("self_fd", "late_child_fd", "parent_dir_trailing_slash", "symlink_escape"):
            with self.subTest(scenario=scenario):
                with tempfile.TemporaryDirectory() as tmpdir:
                    base = Path(tmpdir).resolve()
                    root = base / "repo"
                    orch = root / ".orchestrator"
                    orch.mkdir(parents=True, exist_ok=True)
                    external_target = base / "outside-chair-reviews"

                    if scenario == "symlink_escape":
                        report_dir = external_target / "review-abc"
                        report_dir.mkdir(parents=True, exist_ok=True)
                        report = report_dir / "report.md"
                        report.write_text("outside secret\n", encoding="utf-8")
                        os.utime(report, (fifteen_days_ago, fifteen_days_ago))
                        (orch / "chair-reviews").symlink_to(external_target)
                        sibling = None
                    else:
                        report_dir = orch / "chair-reviews" / "review-abc"
                        report_dir.mkdir(parents=True, exist_ok=True)
                        report = report_dir / "report.md"
                        report.write_text("protected report\n", encoding="utf-8")
                        os.utime(report, (fifteen_days_ago, fifteen_days_ago))
                        sibling = None
                        if scenario == "parent_dir_trailing_slash":
                            sib_dir = orch / "chair-reviews" / "review-other"
                            sib_dir.mkdir(parents=True, exist_ok=True)
                            sibling = sib_dir / "other.md"
                            sibling.write_text("unreferenced sibling\n", encoding="utf-8")
                            os.utime(sibling, (fifteen_days_ago, fifteen_days_ago))

                    tasks = []
                    if scenario == "parent_dir_trailing_slash":
                        tasks.append({
                            "id": "RET-DIR-1",
                            "status": "in_progress",
                            "artifacts": [".orchestrator/chair-reviews/review-abc/"],
                        })
                    status_path = root / "ai-status.json"
                    status_path.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
                    (root / "ai-activity-log.jsonl").write_text("", encoding="utf-8")
                    config = {
                        "paths": {
                            "state_file": str(orch / "state.json"),
                            "status_file": str(status_path),
                            "activity_log": str(root / "ai-activity-log.jsonl"),
                        },
                    }
                    state: dict = {}
                    held_handle = None
                    child = None
                    try:
                        if scenario == "self_fd":
                            held_handle = report.open("r", encoding="utf-8")
                        elif scenario == "late_child_fd":
                            child = subprocess.Popen(
                                [
                                    sys.executable,
                                    "-c",
                                    "import sys; p = sys.stdin.readline().strip(); f = open(p, 'r'); "
                                    "print('OPENED', flush=True); sys.stdin.read()",
                                ],
                                stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                text=True,
                            )

                        def _run_disk_guard() -> dict:
                            live_pids = [child.pid] if child is not None else []
                            with (
                                _isolated_proc_dir(base, name=f"iso-proc-{scenario}", live_pids=live_pids) as iso_proc,
                                _patch_artifact_proc(iso_proc),
                                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                            ):
                                supervisor.maintain_disk_guard(config, state)
                            return state["disk_guard"].get("last_artifact_retention") or {"removed": 0, "errors": []}

                        if scenario == "late_child_fd":
                            assert child is not None and child.stdin is not None and child.stdout is not None
                            orig_candidates = artifact_retention._candidates
                            opened = [False]

                            def _hooked_candidates(cand_root: Path, glob: str):
                                if not opened[0] and cand_root.name == "chair-reviews":
                                    opened[0] = True
                                    child.stdin.write(f"{report}\n")
                                    child.stdin.flush()
                                    line = child.stdout.readline().strip()
                                    assert line == "OPENED", line
                                    deadline = time.monotonic() + 5.0
                                    while time.monotonic() < deadline:
                                        fds = [
                                            os.readlink(p)
                                            for p in (Path("/proc") / str(child.pid) / "fd").iterdir()
                                            if p.is_symlink()
                                        ]
                                        if str(report) in fds:
                                            break
                                        time.sleep(0.01)
                                return orig_candidates(cand_root, glob)

                            with mock.patch.object(artifact_retention, "_candidates", side_effect=_hooked_candidates):
                                ret = _run_disk_guard()
                            self.assertTrue(opened[0])
                        else:
                            ret = _run_disk_guard()

                        self.assertTrue(report.exists(), f"{scenario} deleted {report}: {ret}")
                        if scenario == "parent_dir_trailing_slash":
                            self.assertEqual(ret.get("removed"), 1, ret)
                            self.assertFalse(sibling.exists())
                            self.assertEqual(ret["directories"]["chair-reviews"]["skipped_referenced"], 1, ret)
                        else:
                            self.assertEqual(ret.get("removed"), 0, ret)
                        if scenario == "symlink_escape":
                            self.assertTrue(ret.get("errors"), f"expected symlink refusal error: {ret}")
                        else:
                            self.assertEqual(ret.get("errors", []), [], (scenario, ret))
                        if scenario == "self_fd":
                            own_fds = [os.readlink(p) for p in Path("/proc/self/fd").iterdir() if p.is_symlink()]
                            self.assertFalse(any("(deleted)" in fd and str(report) in fd for fd in own_fds), own_fds)
                        elif scenario == "late_child_fd":
                            child_fds = [os.readlink(p) for p in (Path("/proc") / str(child.pid) / "fd").iterdir() if p.is_symlink()]
                            self.assertIn(str(report), child_fds)
                            self.assertFalse(any("(deleted)" in fd for fd in child_fds), child_fds)
                    finally:
                        if held_handle is not None:
                            held_handle.close()
                        if child is not None:
                            if child.stdin is not None:
                                child.stdin.close()
                            if child.stdout is not None:
                                child.stdout.close()
                            child.terminate()
                            child.wait(timeout=5)

    def test_r_release_prune_protects_referenced_and_in_use_releases_and_fails_closed(self) -> None:
        import sys
        import time
        from control_plane.infra import artifact_retention

        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        now_ts = datetime.now(timezone.utc).timestamp()

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            self._init_git_repo(root)
            artifact_root = root / ".artifacts"
            releases_dir = artifact_root / "releases"
            releases_dir.mkdir(parents=True, exist_ok=True)
            orch = root / ".orchestrator"
            orch.mkdir(parents=True, exist_ok=True)

            # Create 6 clean detached releases aged 8, 7, 6, 5, 4, 3 days old.
            rels: list[Path] = []
            for idx, age_days in enumerate((8, 7, 6, 5, 4, 3), start=1):
                rel = releases_dir / f"orchestrator-rel{idx}"
                _git(root, "worktree", "add", "-q", "--detach", str(rel), "dev")
                stamp = now_ts - age_days * 86400
                os.utime(rel, (stamp, stamp))
                rels.append(rel)

            rel1, rel2, rel3 = rels[0], rels[1], rels[2]
            status_path = root / "ai-status.json"
            valid_status = json.dumps({
                "tasks": [
                    {
                        "id": "REL-1",
                        "status": "in_progress",
                        "artifacts": [str(rel1 / "README.md")],
                    }
                ]
            })
            status_path.write_text(valid_status, encoding="utf-8")
            (root / "ai-activity-log.jsonl").write_text("", encoding="utf-8")
            # Intentionally omit supervisor.disk_guard so default disk_guard runs.
            config = {
                "paths": {
                    "state_file": str(orch / "state.json"),
                    "status_file": str(status_path),
                    "activity_log": str(root / "ai-activity-log.jsonl"),
                },
            }
            child = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                cwd=str(rel2),
                stdin=subprocess.PIPE,
            )
            state: dict = {
                "workers": {
                    "run-rel2": {
                        "run_id": "run-rel2",
                        "status": "running",
                        "workspace_root": str(rel2),
                        "pid": child.pid,
                    }
                }
            }
            iso_proc = base / "iso-proc-rel"
            pid_dir = iso_proc / str(child.pid)
            self.addCleanup(lambda: pid_dir.exists() and pid_dir.chmod(0o700))
            try:
                with (
                    _isolated_proc_dir(base, name="iso-proc-live", live_pids=[child.pid]) as live_proc,
                    _patch_artifact_proc(live_proc),
                ):
                    with (
                        mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(artifact_root)}),
                        mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                        mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                        mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                    ):
                        supervisor.maintain_disk_guard(config, state)

                    rp = state["disk_guard"].get("last_release_prune") or {}
                    self.assertTrue(rp.get("ok"), rp)
                    self.assertEqual(rp.get("removed"), 1, rp)
                    self.assertFalse(rel3.exists(), rp)
                    self.assertTrue((rel1 / "README.md").exists(), rp)
                    self.assertTrue(rel2.exists(), rp)
                    self.assertNotIn("(deleted)", os.readlink(f"/proc/{child.pid}/cwd"))
                    for newer in rels[3:]:
                        self.assertTrue(newer.exists(), rp)

                    # Fail-closed when status_file is corrupt or single live PID dir is unreadable.
                    extra_old = releases_dir / "orchestrator-rel0"
                    _git(root, "worktree", "add", "-q", "--detach", str(extra_old), "dev")
                    stamp = now_ts - 9 * 86400
                    os.utime(extra_old, (stamp, stamp))

                    status_path.write_text("{corrupt", encoding="utf-8")
                    with mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(artifact_root)}):
                        bad_board = artifact_retention.prune_stale_releases(config, {}, state=state)
                self.assertFalse(bad_board.get("ok"), bad_board)
                self.assertEqual(bad_board.get("removed"), 0, bad_board)
                self.assertTrue(extra_old.exists(), bad_board)
                status_path.write_text(valid_status, encoding="utf-8")

                (pid_dir / "fd").mkdir(parents=True, exist_ok=True)
                (pid_dir / "cwd").symlink_to(rel2)
                pid_dir.chmod(0o000)
                with mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(artifact_root)}):
                    bad_proc = artifact_retention.prune_stale_releases(config, {}, state=state, proc=iso_proc)
                self.assertFalse(bad_proc.get("ok"), bad_proc)
                self.assertEqual(bad_proc.get("removed"), 0, bad_proc)
                self.assertTrue(extra_old.exists(), bad_proc)
            finally:
                if pid_dir.exists():
                    pid_dir.chmod(0o700)
                if child.stdin is not None:
                    child.stdin.close()
                child.terminate()
                child.wait(timeout=5)

    def test_h3_disk_guard_suppresses_chair_preemption_until_recovery(self) -> None:
        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        ok_snap = self._snapshot(free_gb=30.0, usage_percent=50.0)
        pending_approvals = {"pending": [{"approval_id": "ap-1", "status": "pending"}], "history": []}

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            (root / "chair-reviews").mkdir(parents=True, exist_ok=True)
            (root / "ai-status.json").write_text('{"tasks": []}\n', encoding="utf-8")
            (root / "activity-log.jsonl").write_text("", encoding="utf-8")
            (root / "approval-queue.json").write_text(json.dumps(pending_approvals), encoding="utf-8")
            md_path = root / "chair-reviews" / "x.md"
            json_path = root / "chair-reviews" / "x.json"
            valid_payload = {
                "version": 1,
                "decision": "blocked_task_triage",
                "approval_ttl_minutes": 45,
                "reason": "r",
                "blocked_by": [],
                "approval_actions": [],
                "reassignment_actions": [],
                "task_actions": [],
                "provider_actions": [],
                "recommended_focus": [],
            }
            json_path.write_text(json.dumps(valid_payload), encoding="utf-8")
            config = {
                "schema": {"tasks_path": "tasks", "task_id_field": "id"},
                "ready_dispatcher": {"active_worker_statuses": ["running", "started", "manual_pending"]},
                "chair_review": {"enabled": True, "cooldown_seconds": 900},
                "supervisor": {"disk_guard": {"enabled": True, "min_free_gb": 5.0}},
                "paths": {
                    "status_file": str(root / "ai-status.json"),
                    "state_file": str(root / "state.json"),
                    "approval_queue": str(root / "approval-queue.json"),
                    "activity_log": str(root / "activity-log.jsonl"),
                    "event_queue": str(root / "event-queue.jsonl"),
                },
            }
            state: dict = {
                "queue": {"events": {"evt-chair": {"status": "started"}}},
                "workers": {
                    "run-chair": {
                        "run_id": "run-chair",
                        "task_id": None,
                        "provider": "gemini2",
                        "agent_id": "gemini2",
                        "status": "running",
                        "pid": 999999,
                        "queue_event_id": "evt-chair",
                    }
                },
                "chair_review": {
                    "active_review": {
                        "agent": "Gemini2",
                        "reason": "blocked_task_triage",
                        "queue_event_id": "evt-chair",
                        "markdown_path": str(md_path),
                        "json_path": str(json_path),
                        "target_files": [str(md_path), str(json_path)],
                    }
                },
            }

            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
            ):
                supervisor.maintain_disk_guard(config, state)
            self.assertTrue(state["disk_guard"]["dispatch_blocked"])

            with (
                mock.patch.object(supervisor, "pid_is_alive", return_value=True),
                mock.patch.object(supervisor, "safe_load_approval_state", return_value=pending_approvals),
                mock.patch.object(supervisor, "terminate_worker_pid", return_value=True) as terminate,
                mock.patch.object(supervisor, "choose_chair_reviewer", side_effect=AssertionError("must not queue new triage")),
            ):
                supervisor.refresh_chair_review_state(config, state, provider_report={})
                supervisor.queue_chair_review(config, state, {"tasks": []}, provider_report={})

            terminate.assert_not_called()
            self.assertEqual(state["workers"]["run-chair"]["status"], "running")
            self.assertEqual(state["queue"]["events"]["evt-chair"]["status"], "started")
            self.assertIsNotNone(state["chair_review"]["active_review"])

            # Recovery restores normal approval_triage preemption.
            state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
            with (
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=ok_snap),
            ):
                supervisor.maintain_disk_guard(config, state)
            self.assertFalse(state["disk_guard"]["dispatch_blocked"])

            with (
                mock.patch.object(supervisor, "pid_is_alive", return_value=True),
                mock.patch.object(supervisor, "safe_load_approval_state", return_value=pending_approvals),
                mock.patch.object(supervisor, "terminate_worker_pid", return_value=True) as terminate,
            ):
                changed = supervisor.refresh_chair_review_state(config, state, provider_report={})
            self.assertTrue(changed)
            terminate.assert_called_once_with(999999)
            self.assertEqual(state["workers"]["run-chair"]["status"], "superseded")
            self.assertEqual(state["queue"]["events"]["evt-chair"]["status"], "completed")
            self.assertIsNone(state["chair_review"]["active_review"])

            # Fault handling control while disk guard is blocked: completed invalid JSON pair still fails.
            md_fault = root / "chair-reviews" / "fault.md"
            json_fault = root / "chair-reviews" / "fault.json"
            md_fault.write_text("# bad\n", encoding="utf-8")
            json_fault.write_text("{malformed", encoding="utf-8")
            state["disk_guard"]["dispatch_blocked"] = True
            state["workers"]["run-chair-fault"] = {
                "run_id": "run-chair-fault",
                "task_id": None,
                "provider": "gemini2",
                "agent_id": "gemini2",
                "status": "running",
                "pid": 888888,
                "queue_event_id": "evt-chair-fault",
            }
            state["queue"]["events"]["evt-chair-fault"] = {"status": "started"}
            state["chair_review"]["active_review"] = {
                "agent": "Gemini2",
                "reason": "blocked_task_triage",
                "queue_event_id": "evt-chair-fault",
                "markdown_path": str(md_fault),
                "json_path": str(json_fault),
                "target_files": [str(md_fault), str(json_fault)],
            }
            with (
                mock.patch.object(supervisor, "pid_is_alive", return_value=True),
                mock.patch.object(supervisor, "safe_load_approval_state", return_value=pending_approvals),
                mock.patch.object(supervisor, "terminate_worker_pid", return_value=True) as terminate_fault,
            ):
                changed_fault = supervisor.refresh_chair_review_state(config, state, provider_report={})
            self.assertTrue(changed_fault)
            terminate_fault.assert_called_once_with(888888)
            self.assertEqual(state["workers"]["run-chair-fault"]["status"], "failed")
            self.assertIsNone(state["chair_review"]["active_review"])

    def test_h4_recovery_retry_excludes_parent_capacity_keeps_other_load_and_skips_obsolete_tasks(self) -> None:
        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        ok_snap = self._snapshot(free_gb=30.0, usage_percent=50.0)

        cases = (
            ("lane_cap_1", 1, 4, None, "active"),
            ("total_cap_1", 2, 1, None, "active"),
            ("other_same_lane_blocks", 1, 4, "codex", "active"),
            ("other_other_lane_blocks", 2, 1, "claude", "active"),
            ("task_done_before_recovery", 2, 4, None, "done"),
            ("task_removed_before_recovery", 2, 4, None, "removed"),
            ("event_completed_before_recovery", 2, 4, None, "event_completed"),
            ("event_removed_before_recovery", 2, 4, None, "event_removed"),
        )
        for label, max_per_agent, max_total, other_lane, mutation in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmpdir:
                    base = Path(tmpdir).resolve()
                    root = base / "repo"
                    self._init_git_repo(root)
                    inbox_dir = root / ".llm-inbox"
                    activity_log = root / "ai-activity-log.jsonl"
                    activity_log.write_text("", encoding="utf-8")
                    status_path = root / "ai-status.json"
                    active_task = {"id": "TASK-H4B", "status": "in_progress", "owner": "Codex", "reviewer": "Claude"}
                    initial_tasks = [active_task]
                    if other_lane is not None:
                        other_owner = "Codex" if other_lane == "codex" else "Claude"
                        initial_tasks.append({
                            "id": "TASK-OTHER",
                            "status": "in_progress",
                            "owner": other_owner,
                            "reviewer": "Gemini",
                        })
                    status_path.write_text(json.dumps({"tasks": initial_tasks}), encoding="utf-8")
                    config = {
                        "paths": {
                            "status_file": str(status_path),
                            "activity_log": str(activity_log),
                            "state_file": str(root / ".orchestrator/state.json"),
                            "event_queue": str(root / ".orchestrator/event-queue.jsonl"),
                            "worker_evidence_dir": str(root / ".orchestrator/evidence"),
                            "inbox_dir": str(inbox_dir),
                        },
                        "branch_strategy": {
                            "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                        },
                        "supervisor": {
                            "disk_guard": {"enabled": True, "min_free_gb": 5.0},
                            "resource_guard": {"enabled": True, "max_total_workers": max_total},
                        },
                        "worker_retry": {
                            "enabled": True,
                            "max_attempts": 2,
                            "fallback_mode": "file_inbox",
                        },
                        "ready_dispatcher": {
                            "max_tasks_per_agent": max_per_agent,
                            "active_worker_statuses": ["running", "manual_pending", "retry_backoff", "fallback"],
                        },
                        "providers": {
                            "codex": {"adapter": "file_inbox", "delivery_mode": "file_inbox", "retry": {"max_attempts": 2, "fallback_mode": "file_inbox"}},
                            "claude": {"adapter": "file_inbox", "delivery_mode": "file_inbox"},
                        },
                        "agents": {
                            "codex": {"id": "codex", "display_name": "Codex", "provider": "codex", "adapter": "file_inbox"},
                            "claude": {"id": "claude", "display_name": "Claude", "provider": "claude", "adapter": "file_inbox"},
                        },
                    }
                    worker = {
                        "run_id": "codex-h4b-1",
                        "task_id": "TASK-H4B",
                        "provider": "codex",
                        "agent_id": "codex",
                        "status": "running",
                        "queue_event_id": "evt-h4b",
                        "attempt_count": 2,
                        "retry_count": 2,
                        "request_snapshot": {
                            "agent_id": "codex",
                            "provider": "codex",
                            "delivery_mode": "codex_cli",
                            "task_id": "TASK-H4B",
                            "reason": "owned_in_progress_dispatch",
                            "message": "Continue TASK-H4B",
                            "metadata": {"task": dict(active_task)},
                        },
                    }
                    workers_map: dict = {"codex-h4b-1": worker}
                    if other_lane is not None:
                        workers_map["other-active"] = {
                            "run_id": "other-active",
                            "task_id": "TASK-OTHER",
                            "provider": other_lane,
                            "agent_id": other_lane,
                            "status": "running",
                            "pid": 999991,
                            "queue_event_id": "evt-other",
                        }
                    state: dict = {
                        "workers": workers_map,
                        "queue": {
                            "events": {
                                "evt-h4b": {"status": "started", "run_id": "codex-h4b-1", "attempt_count": 2},
                                "evt-other": {"status": "started", "run_id": "other-active"},
                            }
                        },
                    }

                    with (
                        mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                        mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                        mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                        mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                    ):
                        supervisor.maintain_disk_guard(config, state)
                        handled, changed = supervisor.maybe_trigger_retry_or_fallback(
                            config, state, {}, worker, "connection timed out"
                        )
                    self.assertTrue(handled and changed)
                    self.assertEqual(worker["status"], "retry_backoff", worker)

                    # Apply pre-recovery mutation.
                    if mutation == "done":
                        status_path.write_text(
                            json.dumps({"tasks": [{**active_task, "status": "done"}]}),
                            encoding="utf-8",
                        )
                    elif mutation == "removed":
                        status_path.write_text(json.dumps({"tasks": []}), encoding="utf-8")
                    elif mutation == "event_completed":
                        state["queue"]["events"]["evt-h4b"]["status"] = "completed"
                    elif mutation == "event_removed":
                        state["queue"]["events"].pop("evt-h4b", None)

                    # Recover disk and expire next_retry_at 3 times running poll_workers.
                    state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
                    with (
                        mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                        mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                        mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "disk_usage_snapshot", return_value=ok_snap),
                        mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                        mock.patch.object(supervisor, "load_approval_state", return_value={"pending": [], "history": []}),
                        mock.patch.object(supervisor, "pid_is_alive", side_effect=lambda pid: pid == 999991),
                    ):
                        supervisor.maintain_disk_guard(config, state)
                        self.assertFalse(state["disk_guard"]["dispatch_blocked"])
                        for _ in range(3):
                            if worker.get("status") == "retry_backoff":
                                worker["next_retry_at"] = "2026-01-01T00:00:00Z"
                            supervisor.poll_workers(config, state, {})

                    inbox_files = [p for p in inbox_dir.rglob("*") if p.is_file()] if inbox_dir.exists() else []
                    if label in ("lane_cap_1", "total_cap_1"):
                        self.assertEqual(len(inbox_files), 1, (label, inbox_files, worker))
                        self.assertEqual(worker["status"], "fallback", (label, worker))
                        manual_workers = [w for w in state["workers"].values() if w.get("status") == "manual_pending"]
                        self.assertEqual(len(manual_workers), 1, (label, state["workers"]))
                    elif other_lane is not None:
                        self.assertEqual(len(inbox_files), 0, (label, inbox_files, worker))
                        self.assertEqual(worker["status"], "retry_backoff", (label, worker))
                    else:
                        self.assertEqual(len(inbox_files), 0, (label, inbox_files, worker))
                        self.assertEqual(worker["status"], "superseded", (label, worker))
                        if mutation in ("done", "removed"):
                            self.assertEqual(state["queue"]["events"]["evt-h4b"]["status"], "completed")

    def test_d_artifact_retention_race_consistent_board_and_file_replacement(self) -> None:
        from control_plane.infra import artifact_retention

        old_ts = datetime.now(timezone.utc).timestamp() - 15 * 86400
        scenarios = (
            "swap_board_after_open_task_texts_before_initial_stat",
            "swap_board_during_second_process_reference_texts",
            "replace_file_with_fresh_file_during_second_process_reference_texts",
            "unreferenced_old_control",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                with tempfile.TemporaryDirectory() as tmpdir:
                    root = Path(tmpdir).resolve()
                    orch = root / ".orchestrator"
                    report = orch / "chair-reviews" / "run-abc" / "report.md"
                    report.parent.mkdir(parents=True, exist_ok=True)
                    report.write_text("old report\n", encoding="utf-8")
                    os.utime(report, (old_ts, old_ts))
                    status_path = root / "ai-status.json"
                    status_path.write_text('{"tasks":[]}\n', encoding="utf-8")
                    config = {
                        "paths": {
                            "state_file": str(orch / "state.json"),
                            "status_file": str(status_path),
                        },
                        "supervisor": {"artifact_retention": {"enabled": True}},
                    }
                    rel_ref = str(report.relative_to(root))

                    def swap_board_with_ref() -> None:
                        tmp = status_path.with_suffix(".tmp")
                        tmp.write_text(
                            json.dumps({
                                "tasks": [
                                    {"id": "ART-RACE", "status": "in_progress", "artifacts": [rel_ref]}
                                ]
                            }),
                            encoding="utf-8",
                        )
                        os.replace(tmp, status_path)

                    def replace_with_fresh_file() -> None:
                        tmp = report.with_suffix(".tmp")
                        tmp.write_text("fresh report\n", encoding="utf-8")
                        os.replace(tmp, report)

                    real_open_task_texts = artifact_retention.open_task_texts
                    real_proc_texts = artifact_retention.process_reference_texts
                    open_calls = {"n": 0}
                    proc_calls = {"n": 0}

                    def wrapped_open_task_texts(board: dict) -> tuple[str, ...]:
                        result = real_open_task_texts(board)
                        open_calls["n"] += 1
                        if scenario == "swap_board_after_open_task_texts_before_initial_stat" and open_calls["n"] == 1:
                            swap_board_with_ref()
                        return result

                    def wrapped_proc_texts(proc: Path = Path("/proc")) -> list[str]:
                        proc_calls["n"] += 1
                        if proc_calls["n"] == 2:
                            if scenario == "swap_board_during_second_process_reference_texts":
                                swap_board_with_ref()
                            elif scenario == "replace_file_with_fresh_file_during_second_process_reference_texts":
                                replace_with_fresh_file()
                        return real_proc_texts(proc)

                    with (
                        mock.patch.object(artifact_retention, "open_task_texts", side_effect=wrapped_open_task_texts),
                        mock.patch.object(artifact_retention, "process_reference_texts", side_effect=wrapped_proc_texts),
                    ):
                        iso_proc = root / "iso-proc"
                        iso_proc.mkdir(parents=True, exist_ok=True)
                        res = artifact_retention.prune_runtime_artifacts(config, {}, proc=iso_proc)

                    self.assertEqual(res.get("errors"), [], (scenario, res))
                    if scenario == "unreferenced_old_control":
                        self.assertEqual(res["removed"], 1, (scenario, res))
                        self.assertFalse(report.exists())
                    else:
                        self.assertEqual(res["removed"], 0, (scenario, res))
                        self.assertTrue(report.exists(), (scenario, res))
                        if scenario == "replace_file_with_fresh_file_during_second_process_reference_texts":
                            self.assertEqual(report.read_text(encoding="utf-8"), "fresh report\n")

    def test_br_release_prune_protects_nested_repo_unreachable_head_and_assume_unchanged(self) -> None:
        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        now_ts = datetime.now(timezone.utc).timestamp()

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            self._init_git_repo(root)
            artifact_root = root / ".artifacts"
            releases_dir = artifact_root / "releases"
            releases_dir.mkdir(parents=True, exist_ok=True)
            orch = root / ".orchestrator"
            orch.mkdir(parents=True, exist_ok=True)

            rels: list[Path] = []
            for idx, age_days in enumerate((10, 9, 8, 7, 6, 5, 4), start=1):
                rel = releases_dir / f"orchestrator-rel{idx}"
                _git(root, "worktree", "add", "-q", "--detach", str(rel), "dev")
                rels.append(rel)

            rel1, rel2, rel3, rel4 = rels[0], rels[1], rels[2], rels[3]
            # rel1: ignored node_modules/local independent repo + sole.txt
            nested = rel1 / "node_modules" / "local"
            nested.mkdir(parents=True, exist_ok=True)
            _git(nested, "init", "-q", "-b", "main")
            (nested / "sole.txt").write_text("sole nested repo copy\n", encoding="utf-8")
            common_dir = Path(_git(rel1, "rev-parse", "--git-common-dir").stdout.strip())
            if not common_dir.is_absolute():
                common_dir = (rel1 / common_dir).resolve()
            info_exclude = common_dir / "info" / "exclude"
            info_exclude.parent.mkdir(parents=True, exist_ok=True)
            info_exclude.write_text("node_modules/\n", encoding="utf-8")

            # rel2: detached commit not reachable from any ref
            (rel2 / "detached-only.txt").write_text("unique detached commit\n", encoding="utf-8")
            _git(rel2, "add", "detached-only.txt")
            _git(rel2, "commit", "-q", "-m", "detached sole commit")
            detached_sha = _git(rel2, "rev-parse", "HEAD").stdout.strip()

            # rel3: assume-unchanged modified draft
            _git(rel3, "update-index", "--assume-unchanged", "README.md")
            (rel3 / "README.md").write_text("sole assume-unchanged draft\n", encoding="utf-8")

            for rel, age_days in zip(rels, (10, 9, 8, 7, 6, 5, 4)):
                self.assertEqual(_git(rel, "status", "--porcelain").stdout.strip(), "", rel)
                stamp = now_ts - age_days * 86400
                os.utime(rel, (stamp, stamp))

            status_path = root / "ai-status.json"
            status_path.write_text('{"tasks":[]}\n', encoding="utf-8")
            (root / "ai-activity-log.jsonl").write_text("", encoding="utf-8")
            config = {
                "paths": {
                    "state_file": str(orch / "state.json"),
                    "status_file": str(status_path),
                    "activity_log": str(root / "ai-activity-log.jsonl"),
                },
            }
            state: dict = {}
            with (
                _isolated_proc_dir(base) as iso_proc,
                _patch_artifact_proc(iso_proc),
                mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(artifact_root)}),
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
            ):
                supervisor.maintain_disk_guard(config, state)

            rp = state["disk_guard"].get("last_release_prune") or {}
            self.assertTrue(rp.get("ok"), rp)
            self.assertEqual(rp.get("removed"), 1, rp)
            self.assertGreaterEqual(int(rp.get("skipped_protected") or 0), 3, rp)
            self.assertFalse(rel4.exists(), rp)
            self.assertTrue((nested / "sole.txt").exists(), rp)
            self.assertEqual(_git(rel2, "rev-parse", "HEAD").stdout.strip(), detached_sha)
            self.assertEqual((rel3 / "README.md").read_text(encoding="utf-8"), "sole assume-unchanged draft\n")
            for newer in rels[4:]:
                self.assertTrue(newer.exists(), rp)

    def test_r2_release_prune_holds_activation_lock_and_protects_newly_activated_release(self) -> None:
        from control_plane.infra import artifact_retention

        now_ts = datetime.now(timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            self._init_git_repo(root)
            artifact_root = root / ".artifacts"
            releases_dir = artifact_root / "releases"
            releases_dir.mkdir(parents=True, exist_ok=True)
            orch = root / ".orchestrator"
            orch.mkdir(parents=True, exist_ok=True)

            rels: list[Path] = []
            for idx, age_days in enumerate((8, 7, 6, 5, 4), start=1):
                rel = releases_dir / f"orchestrator-rel{idx}"
                _git(root, "worktree", "add", "-q", "--detach", str(rel), "dev")
                stamp = now_ts - age_days * 86400
                os.utime(rel, (stamp, stamp))
                rels.append(rel)

            rel1, rel2, rel5 = rels[0], rels[1], rels[4]
            active_link = releases_dir / "active"
            active_link.symlink_to(rel5.name)

            status_path = root / "ai-status.json"
            status_path.write_text('{"tasks":[]}\n', encoding="utf-8")
            config = {
                "paths": {
                    "state_file": str(orch / "state.json"),
                    "status_file": str(status_path),
                },
            }
            real_run = artifact_retention.subprocess.run
            switched = {"done": False}

            def wrapped_run(cmd, *args, **kwargs):
                res = real_run(cmd, *args, **kwargs)
                if not switched["done"] and isinstance(cmd, list) and "release-lifecycle.py" in " ".join(str(c) for c in cmd):
                    switched["done"] = True
                    tmp_link = releases_dir / ".active.switch.tmp"
                    tmp_link.symlink_to(rel1.name)
                    os.replace(tmp_link, active_link)
                return res

            with (
                _isolated_proc_dir(base) as iso_proc,
                mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(artifact_root)}),
                mock.patch.object(artifact_retention.subprocess, "run", side_effect=wrapped_run),
            ):
                rp = artifact_retention.prune_stale_releases(config, {}, state={}, proc=iso_proc)

            self.assertTrue(switched["done"])
            self.assertTrue(rp.get("ok"), rp)
            self.assertEqual(rp.get("removed"), 1, rp)
            self.assertTrue(rel1.exists(), rp)
            self.assertFalse(rel2.exists(), rp)
            self.assertEqual(active_link.resolve(), rel1.resolve())
            self.assertTrue((releases_dir / ".activation.lock").exists())

    def test_d2_archive_prune_rejects_unmanaged_repo_and_symlink_archive_root(self) -> None:
        from control_plane.infra import worktree_maintenance

        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        two_days_ago = datetime.now(timezone.utc).timestamp() - 2 * 86400

        for prune_mode in ("age", "size"):
            for scenario in ("unmanaged_independent_repo", "symlink_archive_root"):
                with self.subTest(prune_mode=prune_mode, scenario=scenario):
                    with tempfile.TemporaryDirectory() as tmpdir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        self._init_git_repo(root)
                        (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
                        real_archive = base / "other" if scenario == "symlink_archive_root" else base / "archive"
                        wt = root / ".artifacts/worktrees/auto/wt-expired"
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                        (wt / "only-copy.txt").write_text("genuine archive backup\n", encoding="utf-8")
                        config = self._maintenance_config(root, real_archive)
                        with _isolated_proc_dir(base) as iso_proc, _patch_worktree_proc(iso_proc):
                            res = worktree_maintenance.release_inactive_worker_worktrees(config, {"workers": {}}, None)
                            self.assertEqual((res["removed"], res["archived"]), (1, 1), res)
                            bundles = list(real_archive.iterdir())
                            self.assertEqual(len(bundles), 1)
                            bundle = bundles[0]

                            project = real_archive / "project"
                            project.mkdir(parents=True, exist_ok=True)
                            _git(project, "init", "-q", "-b", "main")
                            only_txt = project / "only.txt"
                            only_txt.write_text("sole unmanaged\n", encoding="utf-8")

                            if prune_mode == "age":
                                os.utime(bundle, (two_days_ago, two_days_ago))
                                os.utime(project, (two_days_ago, two_days_ago))
                            else:
                                config["supervisor"]["worker_workspace_cleanup"]["archive_retention_days"] = 30.0
                                config["supervisor"]["worker_workspace_cleanup"]["archive_max_total_bytes"] = 1

                            if scenario == "symlink_archive_root":
                                link_root = base / "archive-link"
                                link_root.symlink_to(real_archive)
                                config["supervisor"]["worker_workspace_cleanup"]["archive_root"] = str(link_root)

                            state: dict = {}
                            with (
                                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                            ):
                                supervisor.maintain_disk_guard(config, state)

                        prune_rec = state["disk_guard"].get("last_archive_prune") or {"removed": 0}
                        self.assertTrue(only_txt.exists(), (prune_mode, scenario, prune_rec))
                        self.assertEqual(only_txt.read_text(encoding="utf-8"), "sole unmanaged\n")
                        if scenario == "unmanaged_independent_repo":
                            self.assertEqual(prune_rec.get("removed"), 1, prune_rec)
                            self.assertGreaterEqual(int(prune_rec.get("skipped") or 0), 1, prune_rec)
                            self.assertFalse(bundle.exists(), prune_rec)
                        else:
                            self.assertEqual(prune_rec.get("removed"), 0, prune_rec)
                            self.assertTrue(prune_rec.get("errors"), prune_rec)
                            self.assertTrue(bundle.exists(), prune_rec)

    def test_h4_recovery_skips_obsolete_depends_on_and_external_gate_via_full_dispatch_decision(self) -> None:
        low_snap = self._snapshot(free_gb=2.0, usage_percent=96.67)
        ok_snap = self._snapshot(free_gb=30.0, usage_percent=50.0)

        cases = (
            ("in_progress_unsatisfied_depends_on", "in_progress", "owned_in_progress_dispatch"),
            ("acceptance_external_gate", "acceptance", "acceptance_ready_dispatch"),
            ("valid_control", "in_progress", "owned_in_progress_dispatch"),
            ("done_control", "in_progress", "owned_in_progress_dispatch"),
        )
        for label, init_status, reason in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmpdir:
                    base = Path(tmpdir).resolve()
                    root = base / "repo"
                    self._init_git_repo(root)
                    inbox_dir = root / ".llm-inbox"
                    activity_log = root / "ai-activity-log.jsonl"
                    activity_log.write_text("", encoding="utf-8")
                    status_path = root / "ai-status.json"
                    active_task = {"id": "TASK-H4D", "status": init_status, "owner": "Codex", "reviewer": "Claude"}
                    status_path.write_text(json.dumps({"tasks": [active_task]}), encoding="utf-8")
                    config = {
                        "paths": {
                            "status_file": str(status_path),
                            "activity_log": str(activity_log),
                            "state_file": str(root / ".orchestrator/state.json"),
                            "event_queue": str(root / ".orchestrator/event-queue.jsonl"),
                            "worker_evidence_dir": str(root / ".orchestrator/evidence"),
                            "inbox_dir": str(inbox_dir),
                        },
                        "branch_strategy": {
                            "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                        },
                        "supervisor": {
                            "disk_guard": {"enabled": True, "min_free_gb": 5.0},
                            "resource_guard": {"enabled": True, "max_total_workers": 1},
                        },
                        "worker_retry": {"enabled": True, "max_attempts": 2, "fallback_mode": "file_inbox"},
                        "ready_dispatcher": {
                            "max_tasks_per_agent": 1,
                            "active_worker_statuses": ["running", "manual_pending", "retry_backoff", "fallback"],
                        },
                        "providers": {
                            "codex": {"adapter": "file_inbox", "delivery_mode": "file_inbox", "retry": {"max_attempts": 2, "fallback_mode": "file_inbox"}},
                        },
                        "agents": {
                            "codex": {"id": "codex", "display_name": "Codex", "provider": "codex", "adapter": "file_inbox"},
                        },
                    }
                    worker = {
                        "run_id": "codex-h4d-1",
                        "task_id": "TASK-H4D",
                        "provider": "codex",
                        "agent_id": "codex",
                        "status": "running",
                        "queue_event_id": "evt-h4d",
                        "attempt_count": 2,
                        "retry_count": 2,
                        "request_snapshot": {
                            "agent_id": "codex",
                            "provider": "codex",
                            "delivery_mode": "codex_cli",
                            "task_id": "TASK-H4D",
                            "reason": reason,
                            "message": "Continue TASK-H4D",
                            "metadata": {"task": dict(active_task)},
                        },
                    }
                    state: dict = {
                        "workers": {"codex-h4d-1": worker},
                        "queue": {"events": {"evt-h4d": {"status": "running", "task_id": "TASK-H4D"}}},
                    }
                    with (
                        mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                        mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                        mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                        mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                    ):
                        supervisor.maintain_disk_guard(config, state)
                        self.assertTrue(state["disk_guard"]["dispatch_blocked"])
                        handled, changed = supervisor.maybe_trigger_retry_or_fallback(
                            config, state, {}, worker, "connection timed out",
                        )
                        self.assertTrue(handled and changed)
                        self.assertEqual(worker["status"], "retry_backoff")
                        self.assertEqual(worker.get("deferred_delivery_mode"), "file_inbox")

                    if label == "in_progress_unsatisfied_depends_on":
                        mutated = [
                            {**active_task, "depends_on": ["DEP-OPEN"]},
                            {"id": "DEP-OPEN", "status": "in_progress", "owner": "Claude", "reviewer": "Codex"},
                        ]
                        status_path.write_text(json.dumps({"tasks": mutated}), encoding="utf-8")
                    elif label == "acceptance_external_gate":
                        mutated = [{**active_task, "external_gate": "waiting manual signoff"}]
                        status_path.write_text(json.dumps({"tasks": mutated}), encoding="utf-8")
                    elif label == "done_control":
                        mutated = [{**active_task, "status": "done"}]
                        status_path.write_text(json.dumps({"tasks": mutated}), encoding="utf-8")

                    state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
                    with (
                        mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                        mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                        mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "disk_usage_snapshot", return_value=ok_snap),
                        mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                        mock.patch.object(supervisor, "load_approval_state", return_value={"pending": [], "history": []}),
                        mock.patch.object(supervisor, "pid_is_alive", return_value=False),
                    ):
                        supervisor.maintain_disk_guard(config, state)
                        self.assertFalse(state["disk_guard"]["dispatch_blocked"])
                        for _ in range(3):
                            if worker.get("status") == "retry_backoff":
                                worker["next_retry_at"] = "2026-01-01T00:00:00Z"
                            supervisor.poll_workers(config, state, {})

                    inbox_files = [p for p in inbox_dir.rglob("*") if p.is_file()] if inbox_dir.exists() else []
                    if label == "valid_control":
                        self.assertEqual(len(inbox_files), 1, (label, inbox_files, worker))
                        self.assertEqual(worker["status"], "fallback", (label, worker))
                    else:
                        self.assertEqual(len(inbox_files), 0, (label, inbox_files, worker))
                        self.assertEqual(worker["status"], "superseded", (label, worker))


class OwnerVerificationRetryTests(CandidateDriftDispatchTests):
    def test_h4_owner_verification_retry_excludes_only_parent_and_keeps_other_guards(self) -> None:
        cases = (
            "recovers_after_disk_guard_block",
            "other_active_worker_still_holds",
            "changed_candidate_supersedes_retry",
        )
        for case in cases:
            with self.subTest(case=case):
                self.setUp()
                self.state = {"workers": {}, "queue": {"events": {}}}
                self.queue.reset_mock()
                self.tick()
                raw = self.queue.call_args.args[1]
                event = dict(
                    raw,
                    event_id=f"resume-{case}",
                    event_key=raw["key"],
                    target_agent="codex",
                    target_display_name="Codex",
                    message="核實原候選",
                    context_files=["AGENTS.md"],
                    metadata={"task": raw["task"], "mode": "execution"},
                )
                root = Path(self.config["paths"]["status_file"]).parent
                workspace = root / "isolated"
                run_seq = {"n": 0}
                adapter = mock.Mock()

                def _deliver(_req):
                    run_seq["n"] += 1
                    return DeliveryResult(
                        ok=True,
                        adapter="test_sink",
                        mode="codex",
                        target="Codex",
                        auto_delivered=True,
                        manual_confirmation_required=False,
                        run_id=f"ver-run-{case}-{run_seq['n']}",
                    )

                adapter.deliver.side_effect = _deliver
                with (
                    mock.patch.object(supervisor, "load_event_queue", return_value=[event]),
                    mock.patch.object(supervisor, "ensure_task_brief"),
                    mock.patch.object(
                        supervisor,
                        "ensure_execution_workspace",
                        return_value=(workspace, self.task["candidate_branch"], "dev", "existing_worktree"),
                    ),
                    mock.patch.object(supervisor, "write_activity_log"),
                    mock.patch.object(supervisor, "build_adapter", return_value=adapter),
                ):
                    supervisor.process_queue(self.config, self.state, {})
                    self.assertEqual(adapter.deliver.call_count, 1)
                    worker = next(iter(self.state["workers"].values()))
                    supervisor.schedule_worker_retry(
                        self.config, worker, "transient",
                    )
                    self.assertEqual(worker["status"], "retry_backoff")
                    if case == "other_active_worker_still_holds":
                        self.state["workers"]["other-active"] = {
                            "run_id": "other-active",
                            "task_id": self.task["id"],
                            "provider": "codex",
                            "agent_id": "codex",
                            "status": "running",
                            "queue_event_id": "evt-other",
                        }
                    elif case == "changed_candidate_supersedes_retry":
                        self.head = self.obs["headRefOid"] = "d" * 40
                        self.task["candidate_generation"] = "g2"
                        self.task["candidate_review_handoff"]["candidate_generation"] = "g2"
                        Path(self.config["paths"]["status_file"]).write_text(
                            json.dumps({"tasks": [self.task]}), encoding="utf-8",
                        )

                    # Block once via disk guard, then recover and run retry_due_workers 3 times.
                    worker["next_retry_at"] = "2026-01-01T00:00:00Z"
                    with mock.patch.object(supervisor, "_final_disk_guard_blocks_launch", return_value=True):
                        supervisor.retry_due_workers(
                            self.config, self.state, {}, datetime.now(timezone.utc),
                        )
                    if case == "changed_candidate_supersedes_retry":
                        self.assertEqual(worker["status"], "superseded")
                        self.assertEqual(adapter.deliver.call_count, 1)
                        continue
                    self.assertEqual(worker["status"], "retry_backoff")
                    self.assertEqual(adapter.deliver.call_count, 1)

                    with mock.patch.object(supervisor, "_final_disk_guard_blocks_launch", return_value=False):
                        for _ in range(3):
                            if worker.get("status") == "retry_backoff":
                                worker["next_retry_at"] = "2026-01-01T00:00:00Z"
                            supervisor.retry_due_workers(
                                self.config, self.state, {}, datetime.now(timezone.utc),
                            )

                if case == "recovers_after_disk_guard_block":
                    self.assertEqual(adapter.deliver.call_count, 2, worker)
                    self.assertEqual(worker["status"], "retried", worker)
                    new_run = self.state["workers"][worker["superseded_by_run_id"]]
                    self.assertEqual(new_run["status"], "running", new_run)
                else:
                    self.assertEqual(adapter.deliver.call_count, 1, worker)
                    self.assertEqual(worker["status"], "retry_backoff", worker)

    def test_r_custom_orch_artifact_root_active_release_survives_worktree_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            root = base / "repo"
            archive_root = base / "archive"
            release_store = base / "release-store"
            releases_dir = release_store / "releases"
            default_releases_dir = root / ".artifacts" / "releases"
            releases_dir.mkdir(parents=True)
            default_releases_dir.mkdir(parents=True)
            root.mkdir(parents=True, exist_ok=True)
            _git(root, "init", "-q", "-b", "dev")
            _git(root, "config", "user.email", "test@example.com")
            _git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("seed\n", encoding="utf-8")
            _git(root, "add", "README.md")
            _git(root, "commit", "-q", "-m", "init")
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")

            active_rel = releases_dir / "orchestrator-active-1"
            default_rel = default_releases_dir / "orchestrator-default-1"
            stale_wt = base / "stale-worker-wt"
            _git(root, "worktree", "add", "-q", "--detach", str(active_rel), "dev")
            _git(root, "worktree", "add", "-q", "--detach", str(default_rel), "dev")
            _git(root, "worktree", "add", "-q", "--detach", str(stale_wt), "dev")
            old = datetime.now(timezone.utc).timestamp() - 4 * 86400
            for target in (active_rel, default_rel, stale_wt):
                os.utime(target, (old, old))
            active_link = releases_dir / "active"
            active_link.symlink_to("orchestrator-active-1")
            (release_store / "orchestrator-release.json").write_text(
                json.dumps({"active": "orchestrator-active-1"}), encoding="utf-8"
            )

            # Omit supervisor.disk_guard intentionally so auto-enable path is exercised.
            config = {
                "paths": {
                    "status_file": str(root / "ai-status.json"),
                    "activity_log": str(root / "ai-activity-log.jsonl"),
                    "state_file": str(root / ".orchestrator/state.json"),
                },
                "branch_strategy": {
                    "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                },
                "supervisor": {
                    "worker_workspace_cleanup": {
                        "enabled": True,
                        "archive_root": str(archive_root),
                    }
                },
            }
            state: dict = {"workers": {}}
            low_snap = {
                "path": str(root),
                "total_bytes": 60 * 1024**3,
                "used_bytes": 58 * 1024**3,
                "free_bytes": 2 * 1024**3,
                "usage_percent": 96.67,
                "free_gb": 2.0,
            }
            with (
                _isolated_proc_dir(base) as iso_proc,
                _patch_worktree_proc(iso_proc),
                mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(release_store)}),
                mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
            ):
                supervisor.maintain_disk_guard(config, state)

            # Only the non-release stale worktree may be removed.
            self.assertEqual(state["disk_guard"]["last_cleanup"]["removed"], 1, state["disk_guard"]["last_cleanup"])
            self.assertTrue(active_rel.exists(), "custom ORCH_ARTIFACT_ROOT active release was deleted")
            self.assertEqual(active_link.resolve(), active_rel.resolve())
            self.assertTrue(default_rel.exists(), "default .artifacts/releases worktree was deleted")
            self.assertFalse(stale_wt.exists(), "genuinely stale non-release worktree should be removed")

            # Direct release_inactive_worker_worktrees must also keep both release roots.
            from control_plane.infra import worktree_maintenance

            with (
                _isolated_proc_dir(base, name="iso-proc-direct") as direct_proc,
                mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(release_store)}),
            ):
                res = worktree_maintenance.release_inactive_worker_worktrees(config, state, proc=direct_proc)
            self.assertEqual(res["removed"], 0, res)
            self.assertEqual(res["errors"], [], res)
            self.assertTrue(active_rel.exists())
            self.assertEqual(active_link.resolve(), active_rel.resolve())
            self.assertTrue(default_rel.exists())

    def test_h4_card_mutated_during_ensure_execution_workspace_is_not_delivered(self) -> None:
        low_snap = {
            "path": "/tmp",
            "total_bytes": 60 * 1024**3,
            "used_bytes": 58 * 1024**3,
            "free_bytes": 2 * 1024**3,
            "usage_percent": 96.67,
            "free_gb": 2.0,
        }
        ok_snap = {
            "path": "/tmp",
            "total_bytes": 60 * 1024**3,
            "used_bytes": 30 * 1024**3,
            "free_bytes": 30 * 1024**3,
            "usage_percent": 50.0,
            "free_gb": 30.0,
        }
        cases = (
            ("in_progress_unsatisfied_depends_on", "in_progress", "owned_in_progress_dispatch"),
            ("acceptance_external_gate", "acceptance", "acceptance_ready_dispatch"),
            ("valid_control", "in_progress", "owned_in_progress_dispatch"),
        )
        for label, init_status, reason in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmpdir:
                    base = Path(tmpdir).resolve()
                    root = base / "repo"
                    root.mkdir(parents=True, exist_ok=True)
                    _git(root, "init", "-q", "-b", "dev")
                    _git(root, "config", "user.email", "test@example.com")
                    _git(root, "config", "user.name", "Test User")
                    (root / "README.md").write_text("seed\n", encoding="utf-8")
                    _git(root, "add", "README.md")
                    _git(root, "commit", "-q", "-m", "init")
                    inbox_dir = root / ".llm-inbox"
                    activity_log = root / "ai-activity-log.jsonl"
                    activity_log.write_text("", encoding="utf-8")
                    status_path = root / "ai-status.json"
                    active_task = {"id": "TASK-H4WS", "status": init_status, "owner": "Codex", "reviewer": "Claude"}
                    status_path.write_text(json.dumps({"tasks": [active_task]}), encoding="utf-8")
                    config = {
                        "paths": {
                            "status_file": str(status_path),
                            "activity_log": str(activity_log),
                            "state_file": str(root / ".orchestrator/state.json"),
                            "event_queue": str(root / ".orchestrator/event-queue.jsonl"),
                            "worker_evidence_dir": str(root / ".orchestrator/evidence"),
                            "inbox_dir": str(inbox_dir),
                        },
                        "branch_strategy": {
                            "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                        },
                        "supervisor": {
                            "disk_guard": {"enabled": True, "min_free_gb": 5.0},
                            "resource_guard": {"enabled": True, "max_total_workers": 1},
                        },
                        "worker_retry": {"enabled": True, "max_attempts": 2, "fallback_mode": "file_inbox"},
                        "ready_dispatcher": {
                            "max_tasks_per_agent": 1,
                            "active_worker_statuses": ["running", "manual_pending", "retry_backoff", "fallback"],
                        },
                        "providers": {
                            "codex": {"adapter": "file_inbox", "delivery_mode": "file_inbox", "retry": {"max_attempts": 2, "fallback_mode": "file_inbox"}},
                        },
                        "agents": {
                            "codex": {"id": "codex", "display_name": "Codex", "provider": "codex", "adapter": "file_inbox"},
                        },
                    }
                    worker = {
                        "run_id": "codex-h4ws-1",
                        "task_id": "TASK-H4WS",
                        "provider": "codex",
                        "agent_id": "codex",
                        "status": "running",
                        "queue_event_id": "evt-h4ws",
                        "attempt_count": 2,
                        "retry_count": 2,
                        "request_snapshot": {
                            "agent_id": "codex",
                            "provider": "codex",
                            "delivery_mode": "codex_cli",
                            "task_id": "TASK-H4WS",
                            "reason": reason,
                            "message": "Continue TASK-H4WS",
                            "metadata": {"task": dict(active_task)},
                        },
                    }
                    state: dict = {
                        "workers": {"codex-h4ws-1": worker},
                        "queue": {"events": {"evt-h4ws": {"status": "running", "task_id": "TASK-H4WS"}}},
                    }
                    with (
                        mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                        mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                        mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "disk_usage_snapshot", return_value=low_snap),
                        mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                    ):
                        supervisor.maintain_disk_guard(config, state)
                        self.assertTrue(state["disk_guard"]["dispatch_blocked"])
                        handled, changed = supervisor.maybe_trigger_retry_or_fallback(
                            config, state, {}, worker, "connection timed out",
                        )
                        self.assertTrue(handled and changed)
                        self.assertEqual(worker["status"], "retry_backoff")
                        self.assertEqual(worker.get("deferred_delivery_mode"), "file_inbox")

                    real_ensure = supervisor.ensure_execution_workspace

                    def mutate_after_ensure(*args, **kwargs):
                        result = real_ensure(*args, **kwargs)
                        if label == "in_progress_unsatisfied_depends_on":
                            mutated = [
                                {**active_task, "depends_on": ["DEP-OPEN"]},
                                {"id": "DEP-OPEN", "status": "in_progress", "owner": "Claude", "reviewer": "Codex"},
                            ]
                            status_path.write_text(json.dumps({"tasks": mutated}), encoding="utf-8")
                        elif label == "acceptance_external_gate":
                            mutated = [{**active_task, "external_gate": "waiting manual signoff"}]
                            status_path.write_text(json.dumps({"tasks": mutated}), encoding="utf-8")
                        return result

                    state["disk_guard"]["last_check_at"] = "2026-01-01T00:00:00Z"
                    with (
                        mock.patch.object(supervisor, "maintain_resource_guard", return_value=False),
                        mock.patch.object(supervisor, "maintain_scratch_cleanup", return_value=False),
                        mock.patch.object(supervisor, "prune_stale_worker_worktrees", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "_prune_worktree_archive", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_runtime_artifacts", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "prune_stale_releases", return_value={"removed": 0}),
                        mock.patch.object(supervisor, "disk_usage_snapshot", return_value=ok_snap),
                        mock.patch.object(supervisor, "ensure_task_brief", return_value=None),
                        mock.patch.object(supervisor, "ensure_execution_workspace", side_effect=mutate_after_ensure),
                        mock.patch.object(supervisor, "load_approval_state", return_value={"pending": [], "history": []}),
                        mock.patch.object(supervisor, "pid_is_alive", return_value=False),
                    ):
                        supervisor.maintain_disk_guard(config, state)
                        self.assertFalse(state["disk_guard"]["dispatch_blocked"])
                        for _ in range(3):
                            if worker.get("status") == "retry_backoff":
                                worker["next_retry_at"] = "2026-01-01T00:00:00Z"
                            supervisor.poll_workers(config, state, {})

                    inbox_files = [p for p in inbox_dir.rglob("*") if p.is_file()] if inbox_dir.exists() else []
                    if label == "valid_control":
                        self.assertEqual(len(inbox_files), 1, (label, inbox_files, worker))
                        self.assertEqual(worker["status"], "fallback", (label, worker))
                    else:
                        self.assertEqual(len(inbox_files), 0, (label, inbox_files, worker))
                        self.assertEqual(worker["status"], "superseded", (label, worker))

    def test_d_other_project_process_cwd_does_not_block_artifact_retention_while_same_root_and_card_rel_still_protect(self) -> None:
        import sys
        import time
        from control_plane.infra import artifact_retention

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir).resolve()
            proj_a = base / "proj-a"
            proj_b = base / "other-project"
            orch_a = proj_a / ".orchestrator"
            orch_b = proj_b / ".orchestrator"
            for sub in ("logs", "chair-reviews", "worker-results"):
                (orch_a / sub).mkdir(parents=True)
                (orch_b / sub).mkdir(parents=True)

            def make_old(target: Path, age_days: float) -> Path:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("x" * 64, encoding="utf-8")
                stamp = time.time() - age_days * 86400
                os.utime(target, (stamp, stamp))
                return target

            old_log = make_old(orch_a / "logs" / "old.log", 30)
            old_review = make_old(orch_a / "chair-reviews" / "run-1" / "report.md", 30)
            old_result = make_old(orch_a / "worker-results" / "run-1.json", 30)
            five_log = make_old(orch_a / "logs" / "five.log", 5)
            card_rel_log = make_old(orch_a / "logs" / "card-rel.log", 30)
            same_fd_log = make_old(orch_a / "logs" / "same-root-fd.log", 30)

            (proj_a / "ai-status.json").write_text(
                json.dumps(
                    {
                        "tasks": [
                            {
                                "id": "TASK-REL",
                                "status": "in_progress",
                                "artifacts": [".orchestrator/logs/card-rel.log"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            config_a = {
                "paths": {
                    "state_file": str(orch_a / "state.json"),
                    "status_file": str(proj_a / "ai-status.json"),
                }
            }

            def sweep(child_pid: int, *, fail_read: bool = False) -> dict:
                # 僅採用測試自己的 fd 和這一輪子行程的實際 cwd，避免混入其他行程的參照。
                name = "proc-error" if fail_read else f"proc-{child_pid}"
                with _isolated_proc_dir(base, name=name, include_self=False) as proc:
                    own = proc / str(os.getpid())
                    own.mkdir()
                    (own / "fd").symlink_to("/proc/self/fd")
                    child = proc / str(child_pid)
                    child.mkdir()
                    (child / "cwd").symlink_to(os.readlink(f"/proc/{child_pid}/cwd"))
                    if fail_read:
                        # 用目錄模擬 maps 讀取失敗，避免依賴執行帳號的檔案權限。
                        (own / "maps").mkdir()
                    return artifact_retention.prune_runtime_artifacts(
                        config_a, {}, {"worker_log_retention_days": 3.0}, proc=proc
                    )

            other_proc = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                cwd=str(orch_b / "logs"),
                stdin=subprocess.PIPE,
            )
            same_fd_handle = same_fd_log.open("rb")
            try:
                failed = sweep(other_proc.pid, fail_read=True)
                self.assertEqual(failed["removed"], 0, failed)
                self.assertTrue(any("process query failed" in e for e in failed["errors"]), failed)
                for held in (old_log, old_review, old_result, five_log, card_rel_log, same_fd_log):
                    self.assertTrue(held.is_file(), held)

                res = sweep(other_proc.pid)
            finally:
                same_fd_handle.close()
                if other_proc.stdin:
                    other_proc.stdin.close()
                other_proc.wait(timeout=10)

            self.assertEqual(res["errors"], [], res)
            self.assertEqual(res["removed"], 4, res)
            for gone in (old_log, old_review, old_result, five_log):
                self.assertFalse(gone.exists(), f"{gone} was wrongly blocked by other project cwd")
            self.assertFalse((orch_a / "chair-reviews" / "run-1").exists())
            self.assertTrue(card_rel_log.exists(), "open card relative path must remain protected")
            self.assertTrue(same_fd_log.exists(), "same-root live fd must remain protected")

            # Positive control: a child process whose cwd IS proj-a/.orchestrator/logs protects logs there.
            protected_log = make_old(orch_a / "logs" / "same-cwd.log", 30)
            same_proc = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                cwd=str(orch_a / "logs"),
                stdin=subprocess.PIPE,
            )
            try:
                res_same = sweep(same_proc.pid)
            finally:
                if same_proc.stdin:
                    same_proc.stdin.close()
                same_proc.wait(timeout=10)

            self.assertEqual(res_same["errors"], [], res_same)
            self.assertEqual(res_same["removed"], 0, res_same)
            self.assertEqual(res_same["directories"]["logs"]["skipped_referenced"], 3, res_same)
            self.assertTrue(card_rel_log.is_file())
            self.assertTrue(same_fd_log.is_file(), "same-root cwd must protect the now-closed log")
            self.assertTrue(protected_log.exists(), "same-root cwd must protect logs directory")

    def test_p_worktree_and_release_cleanup_protect_bound_unix_sockets_and_query_failures(self) -> None:
        import socket
        import time
        from control_plane.infra import artifact_retention, scratch_cleanup, worktree_maintenance

        def init_repo(root: Path) -> None:
            root.mkdir(parents=True, exist_ok=True)
            _git(root, "init", "-q", "-b", "dev")
            _git(root, "config", "user.email", "test@example.com")
            _git(root, "config", "user.name", "Test User")
            (root / "README.md").write_text("seed\n", encoding="utf-8")
            _git(root, "add", "README.md")
            _git(root, "commit", "-q", "-m", "init")

        def make_wm_config(root: Path, archive_root: Path) -> dict:
            (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
            return {
                "paths": {
                    "status_file": str(root / "ai-status.json"),
                    "activity_log": str(root / "ai-activity-log.jsonl"),
                    "state_file": str(root / ".orchestrator/state.json"),
                },
                "branch_strategy": {
                    "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                },
                "supervisor": {
                    "disk_guard": {
                        "enabled": True,
                        "worktree_retention_days": 3,
                        "max_worktrees_removed_per_tick": 20,
                        "remove_dirty_worktrees": False,
                    }
                },
            }

        def connect_accept(sock_dir: Path, sock_name: str, listener: socket.socket) -> None:
            orig_cwd = os.getcwd()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                os.chdir(sock_dir)
                client.connect(sock_name)
                conn, _ = listener.accept()
                conn.close()
            finally:
                os.chdir(orig_cwd)
                client.close()

        # Part 1: worktree_maintenance (both prune_stale_worker_worktrees & release_inactive_worker_worktrees)
        for entrypoint in ("prune_stale", "release_inactive"):
            for scenario in ("relative_bind", "external_bind_renamed", "netlink_unavailable", "proc_net_unreadable"):
                with self.subTest(wm_entry=entrypoint, scenario=scenario):
                    with tempfile.TemporaryDirectory(prefix="wm-p-") as tmpdir, tempfile.TemporaryDirectory(prefix="sk-") as ext_dir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        archive_root = base / "archive"
                        init_repo(root)
                        wt = base / "orch-1234567890" / "pytest-of-test" / "pytest-0" / "test_case0" / "wt"
                        wt.parent.mkdir(parents=True, exist_ok=True)
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                        old = time.time() - 4 * 86400
                        os.utime(wt, (old, old))
                        cfg = make_wm_config(root, archive_root)
                        settings = {
                            "worktree_retention_days": 3,
                            "max_worktrees_removed_per_tick": 20,
                            "archive_root": str(archive_root),
                        }
                        iso_proc = base / "iso-proc"
                        net_dir = iso_proc / "net"
                        net_dir.mkdir(parents=True, exist_ok=True)
                        (iso_proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")
                        sock_path = wt / "service.sock"
                        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        orig_cwd = os.getcwd()

                        def run_entry(proc_dir: Path = Path("/proc")) -> dict:
                            if entrypoint == "prune_stale":
                                return worktree_maintenance.prune_stale_worker_worktrees(
                                    cfg, {"workers": {}}, settings, proc=proc_dir,
                                )
                            return worktree_maintenance.release_inactive_worker_worktrees(
                                cfg, {"workers": {}}, settings, proc=proc_dir,
                            )

                        try:
                            if scenario == "relative_bind":
                                try:
                                    os.chdir(wt)
                                    listener.bind("service.sock")
                                    listener.listen(1)
                                finally:
                                    os.chdir(orig_cwd)
                            else:
                                ext_sock = Path(ext_dir) / "s"
                                listener.bind(str(ext_sock))
                                listener.listen(1)
                                ext_sock.rename(sock_path)
                            os.utime(wt, (old, old))
                            connect_accept(wt, "service.sock", listener)
                            (net_dir / "unix").write_text(Path("/proc/net/unix").read_text(encoding="utf-8"), encoding="utf-8")

                            if scenario == "netlink_unavailable":
                                with mock.patch.object(scratch_cleanup, "_bound_unix_vfs_ids", return_value=None):
                                    res = run_entry(iso_proc)
                            elif scenario == "proc_net_unreadable":
                                net_dir.chmod(0o000)
                                try:
                                    res = run_entry(iso_proc)
                                finally:
                                    net_dir.chmod(0o700)
                            else:
                                res = run_entry(iso_proc)

                            self.assertEqual(res["removed"], 0, (entrypoint, scenario, res))
                            self.assertTrue(wt.exists(), (entrypoint, scenario, res))
                            self.assertTrue(sock_path.exists(), (entrypoint, scenario, res))
                            if scenario == "proc_net_unreadable":
                                self.assertTrue(res.get("errors"), (entrypoint, scenario, res))
                        finally:
                            os.chdir(orig_cwd)
                            if net_dir.exists():
                                net_dir.chmod(0o700)
                            listener.close()

                        # Positive control: closing the listener lets cleanup remove the worktree.
                        (net_dir / "unix").write_text(Path("/proc/net/unix").read_text(encoding="utf-8"), encoding="utf-8")
                        res_after = run_entry(iso_proc)
                        self.assertEqual(res_after["removed"], 1, (entrypoint, scenario, res_after))
                        self.assertFalse(wt.exists(), (entrypoint, scenario, res_after))

        # Part 2: artifact_retention.prune_stale_releases
        for scenario in ("external_bind_renamed", "netlink_unavailable", "proc_net_unreadable"):
            with self.subTest(release_scenario=scenario):
                with tempfile.TemporaryDirectory(prefix="rel-p-") as tmpdir, tempfile.TemporaryDirectory(prefix="sk-") as ext_dir:
                    base = Path(tmpdir).resolve()
                    root = base / "repo"
                    init_repo(root)
                    artifact_root = root / ".artifacts"
                    releases_dir = artifact_root / "releases"
                    releases_dir.mkdir(parents=True, exist_ok=True)
                    orch = root / ".orchestrator"
                    orch.mkdir(parents=True, exist_ok=True)
                    rels: list[Path] = []
                    now_ts = time.time()
                    for idx, age_days in enumerate((5, 4, 3, 2), start=1):
                        rel = releases_dir / f"orchestrator-rel{idx}"
                        _git(root, "worktree", "add", "-q", "--detach", str(rel), "dev")
                        stamp = now_ts - age_days * 86400
                        os.utime(rel, (stamp, stamp))
                        rels.append(rel)
                    oldest = rels[0]
                    status_path = root / "ai-status.json"
                    status_path.write_text('{"tasks": []}\n', encoding="utf-8")
                    config = {
                        "paths": {
                            "state_file": str(orch / "state.json"),
                            "status_file": str(status_path),
                        }
                    }
                    iso_proc = base / "iso-proc-rel"
                    net_dir = iso_proc / "net"
                    net_dir.mkdir(parents=True, exist_ok=True)
                    (iso_proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")

                    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock_path = oldest / "service.sock"
                    try:
                        ext_sock = Path(ext_dir) / "s"
                        listener.bind(str(ext_sock))
                        listener.listen(1)
                        ext_sock.rename(sock_path)
                        oldest_stamp = now_ts - 5 * 86400
                        os.utime(oldest, (oldest_stamp, oldest_stamp))
                        connect_accept(oldest, "service.sock", listener)
                        (net_dir / "unix").write_text(Path("/proc/net/unix").read_text(encoding="utf-8"), encoding="utf-8")

                        with mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(artifact_root)}):
                            if scenario == "netlink_unavailable":
                                with mock.patch.object(scratch_cleanup, "_bound_unix_vfs_ids", return_value=None):
                                    res = artifact_retention.prune_stale_releases(config, {}, state={}, proc=iso_proc)
                            elif scenario == "proc_net_unreadable":
                                net_dir.chmod(0o000)
                                try:
                                    res = artifact_retention.prune_stale_releases(config, {}, state={}, proc=iso_proc)
                                finally:
                                    net_dir.chmod(0o700)
                            else:
                                res = artifact_retention.prune_stale_releases(config, {}, state={}, proc=iso_proc)

                        self.assertEqual(res["removed"], 0, (scenario, res))
                        self.assertTrue(oldest.exists(), (scenario, res))
                        self.assertTrue(sock_path.exists(), (scenario, res))
                        if scenario == "proc_net_unreadable":
                            self.assertFalse(res.get("ok"), (scenario, res))
                            self.assertTrue(res.get("error"), (scenario, res))
                    finally:
                        if net_dir.exists():
                            net_dir.chmod(0o700)
                        listener.close()

                    (net_dir / "unix").write_text(Path("/proc/net/unix").read_text(encoding="utf-8"), encoding="utf-8")
                    with mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(artifact_root)}):
                        res_after = artifact_retention.prune_stale_releases(config, {}, state={}, proc=iso_proc)
                    self.assertTrue(res_after.get("ok"), (scenario, res_after))
                    self.assertEqual(res_after["removed"], 1, (scenario, res_after))
                    self.assertFalse(oldest.exists(), (scenario, res_after))

    def test_d_worktree_cleanup_rechecks_board_and_session_claim_before_remove(self) -> None:
        import time
        from control_plane.infra import worktree_maintenance

        for entrypoint in ("prune_stale", "release_inactive"):
            for scenario in ("card_added_on_3rd_proc_scan", "session_claim_added_on_2nd_proc_scan", "unreferenced_control"):
                with self.subTest(wm_entry=entrypoint, scenario=scenario):
                    with tempfile.TemporaryDirectory(prefix="wm-d-") as tmpdir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        archive_root = base / "archive"
                        root.mkdir(parents=True, exist_ok=True)
                        _git(root, "init", "-q", "-b", "dev")
                        _git(root, "config", "user.email", "test@example.com")
                        _git(root, "config", "user.name", "Test User")
                        (root / "README.md").write_text("seed\n", encoding="utf-8")
                        _git(root, "add", "README.md")
                        _git(root, "commit", "-q", "-m", "init")

                        wt = base / "orch-1234567890" / "pytest-of-test" / "pytest-0" / "test_case0" / "wt"
                        wt.parent.mkdir(parents=True, exist_ok=True)
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                        only_copy = wt / "only-copy.txt"
                        only_copy.write_text("unique draft content\n", encoding="utf-8")
                        old = time.time() - 4 * 86400
                        os.utime(wt, (old, old))

                        status_path = root / "ai-status.json"
                        status_path.write_text('{"tasks":[]}\n', encoding="utf-8")
                        cfg = {
                            "paths": {
                                "status_file": str(status_path),
                                "activity_log": str(root / "ai-activity-log.jsonl"),
                                "state_file": str(root / ".orchestrator/state.json"),
                            },
                            "branch_strategy": {
                                "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                            },
                            "supervisor": {
                                "disk_guard": {
                                    "enabled": True,
                                    "worktree_retention_days": 3,
                                    "max_worktrees_removed_per_tick": 20,
                                    "remove_dirty_worktrees": False,
                                }
                            },
                        }
                        settings = {
                            "worktree_retention_days": 3,
                            "max_worktrees_removed_per_tick": 20,
                            "archive_root": str(archive_root),
                        }

                        orig_proc_texts = worktree_maintenance._safe_process_reference_texts
                        calls = {"n": 0}

                        def wrapped_proc_texts(proc: Path = Path("/proc")):
                            calls["n"] += 1
                            if scenario == "card_added_on_3rd_proc_scan" and calls["n"] == 3:
                                tmp_status = status_path.with_suffix(".tmp")
                                tmp_status.write_text(
                                    json.dumps({
                                        "tasks": [
                                            {
                                                "id": "TASK-WM-D",
                                                "status": "in_progress",
                                                "artifacts": [str(only_copy)],
                                            }
                                        ]
                                    }),
                                    encoding="utf-8",
                                )
                                os.replace(tmp_status, status_path)
                            elif scenario == "session_claim_added_on_2nd_proc_scan" and calls["n"] == 2:
                                (wt / ".orchestrator-session").write_text("active\n", encoding="utf-8")
                            return orig_proc_texts(proc)

                        with (
                            _isolated_proc_dir(base) as iso_proc,
                            mock.patch.object(
                                worktree_maintenance, "_safe_process_reference_texts", side_effect=wrapped_proc_texts
                            ),
                        ):
                            if entrypoint == "prune_stale":
                                res = worktree_maintenance.prune_stale_worker_worktrees(
                                    cfg, {"workers": {}}, settings, proc=iso_proc
                                )
                            else:
                                res = worktree_maintenance.release_inactive_worker_worktrees(
                                    cfg, {"workers": {}}, settings, proc=iso_proc
                                )

                        if scenario == "card_added_on_3rd_proc_scan":
                            self.assertGreaterEqual(calls["n"], 3, (entrypoint, scenario, calls, res))
                            self.assertEqual((res["removed"], res["archived"]), (0, 0), (entrypoint, scenario, res))
                            self.assertTrue(only_copy.exists(), (entrypoint, scenario, res))
                            leftover_bundles = list(archive_root.iterdir()) if archive_root.exists() else []
                            self.assertEqual(leftover_bundles, [], (entrypoint, scenario, leftover_bundles))
                        elif scenario == "session_claim_added_on_2nd_proc_scan":
                            self.assertGreaterEqual(calls["n"], 2, (entrypoint, scenario, calls, res))
                            self.assertEqual((res["removed"], res["archived"]), (0, 0), (entrypoint, scenario, res))
                            self.assertTrue(only_copy.exists(), (entrypoint, scenario, res))
                        else:
                            self.assertEqual((res["removed"], res["archived"]), (1, 1), (entrypoint, scenario, res))
                            self.assertFalse(wt.exists(), (entrypoint, scenario, res))
                            restored = list(archive_root.glob("*/files/only-copy.txt"))
                            self.assertEqual(len(restored), 1, restored)
                            self.assertEqual(restored[0].read_text(encoding="utf-8"), "unique draft content\n")

    def test_b_worktree_cleanup_refuses_archive_root_inside_worktree_direct_and_symlink(self) -> None:
        import time
        from control_plane.infra import worktree_maintenance

        for entrypoint in ("prune_stale", "release_inactive"):
            for scenario in ("direct_inside_wt", "external_symlink_into_wt", "external_archive_control"):
                with self.subTest(wm_entry=entrypoint, scenario=scenario):
                    with tempfile.TemporaryDirectory(prefix="wm-b-") as tmpdir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        root.mkdir(parents=True, exist_ok=True)
                        _git(root, "init", "-q", "-b", "dev")
                        _git(root, "config", "user.email", "test@example.com")
                        _git(root, "config", "user.name", "Test User")
                        (root / "README.md").write_text("seed\n", encoding="utf-8")
                        (root / ".gitignore").write_text(".artifacts/\n", encoding="utf-8")
                        _git(root, "add", "README.md", ".gitignore")
                        _git(root, "commit", "-q", "-m", "init")

                        wt = base / "wt"
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                        draft = wt / "draft.txt"
                        draft.write_text("only draft copy\n", encoding="utf-8")
                        old = time.time() - 4 * 86400
                        os.utime(wt, (old, old))

                        if scenario == "direct_inside_wt":
                            archive_root = wt / ".artifacts" / "archive"
                        elif scenario == "external_symlink_into_wt":
                            ext_link = base / "ext-archive-link"
                            ext_link.symlink_to(wt / ".artifacts" / "archive")
                            archive_root = ext_link
                        else:
                            archive_root = base / "ext-archive"

                        (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
                        # Omit supervisor.disk_guard to match the reproduced configuration.
                        cfg = {
                            "paths": {
                                "status_file": str(root / "ai-status.json"),
                                "activity_log": str(root / "ai-activity-log.jsonl"),
                                "state_file": str(root / ".orchestrator/state.json"),
                            },
                            "branch_strategy": {
                                "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                            },
                            "supervisor": {
                                "worker_workspace_cleanup": {
                                    "archive_root": str(archive_root),
                                }
                            },
                        }
                        with _isolated_proc_dir(base) as iso_proc:
                            if entrypoint == "prune_stale":
                                res = worktree_maintenance.prune_stale_worker_worktrees(
                                    cfg, {"workers": {}}, None, proc=iso_proc
                                )
                            else:
                                res = worktree_maintenance.release_inactive_worker_worktrees(
                                    cfg, {"workers": {}}, None, proc=iso_proc
                                )

                        if scenario == "external_archive_control":
                            self.assertEqual(
                                (res["removed"], res["archived"], res["failed"]),
                                (1, 1, 0),
                                (entrypoint, scenario, res),
                            )
                            self.assertFalse(wt.exists(), (entrypoint, scenario, res))
                            restored = list(archive_root.glob("*/files/draft.txt"))
                            self.assertEqual(len(restored), 1, restored)
                            self.assertEqual(restored[0].read_text(encoding="utf-8"), "only draft copy\n")
                        else:
                            self.assertEqual((res["removed"], res["archived"]), (0, 0), (entrypoint, scenario, res))
                            self.assertGreaterEqual(res["failed"], 1, (entrypoint, scenario, res))
                            self.assertTrue(res.get("errors"), (entrypoint, scenario, res))
                            self.assertTrue(draft.exists(), (entrypoint, scenario, res))

    def test_b_worktree_cleanup_preserves_late_write_after_archive_during_final_proc_scan(self) -> None:
        import time
        from control_plane.infra import worktree_maintenance

        for entrypoint in ("prune_stale", "release_inactive"):
            for scenario in (
                "overwrite_same_length_during_3rd_proc_scan",
                "create_late_file_during_3rd_proc_scan",
                "no_concurrent_write_control",
            ):
                with self.subTest(wm_entry=entrypoint, scenario=scenario):
                    with tempfile.TemporaryDirectory(prefix="wm-b-late-") as tmpdir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        root.mkdir(parents=True, exist_ok=True)
                        _git(root, "init", "-q", "-b", "dev")
                        _git(root, "config", "user.email", "test@example.com")
                        _git(root, "config", "user.name", "Test User")
                        (root / "README.md").write_text("seed\n", encoding="utf-8")
                        _git(root, "add", "README.md")
                        _git(root, "commit", "-q", "-m", "init")

                        wt = base / "wt"
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                        draft = wt / "draft.txt"
                        draft.write_text("first", encoding="utf-8")
                        old = time.time() - 4 * 86400
                        os.utime(wt, (old, old))

                        archive_root = base / "ext-archive"
                        (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
                        # Omit supervisor.disk_guard to match the reproduced configuration.
                        cfg = {
                            "paths": {
                                "status_file": str(root / "ai-status.json"),
                                "activity_log": str(root / "ai-activity-log.jsonl"),
                                "state_file": str(root / ".orchestrator/state.json"),
                            },
                            "branch_strategy": {
                                "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                            },
                        }
                        settings = {
                            "worktree_retention_days": 3,
                            "max_worktrees_removed_per_tick": 20,
                            "archive_root": str(archive_root),
                        }

                        orig_proc_texts = worktree_maintenance._safe_process_reference_texts
                        calls = {"n": 0}

                        def wrapped_proc_texts(proc: Path = Path("/proc")):
                            calls["n"] += 1
                            if calls["n"] == 3:
                                if scenario == "overwrite_same_length_during_3rd_proc_scan":
                                    draft.write_text("final", encoding="utf-8")
                                elif scenario == "create_late_file_during_3rd_proc_scan":
                                    (wt / "late.txt").write_text("final", encoding="utf-8")
                            return orig_proc_texts(proc)

                        with (
                            _isolated_proc_dir(base) as iso_proc,
                            mock.patch.object(
                                worktree_maintenance, "_safe_process_reference_texts", side_effect=wrapped_proc_texts
                            ),
                        ):
                            if entrypoint == "prune_stale":
                                res = worktree_maintenance.prune_stale_worker_worktrees(
                                    cfg, {"workers": {}}, settings, proc=iso_proc
                                )
                            else:
                                res = worktree_maintenance.release_inactive_worker_worktrees(
                                    cfg, {"workers": {}}, settings, proc=iso_proc
                                )

                        if scenario == "no_concurrent_write_control":
                            self.assertEqual(
                                (res["removed"], res["archived"], res["failed"]),
                                (1, 1, 0),
                                (entrypoint, scenario, res),
                            )
                            self.assertFalse(wt.exists(), (entrypoint, scenario, res))
                            restored = list(archive_root.glob("*/files/draft.txt"))
                            self.assertEqual(len(restored), 1, restored)
                            self.assertEqual(restored[0].read_text(encoding="utf-8"), "first")
                        else:
                            self.assertGreaterEqual(calls["n"], 3, (entrypoint, scenario, calls, res))
                            self.assertEqual(
                                (res["removed"], res["archived"], res["failed"]),
                                (0, 0, 1),
                                (entrypoint, scenario, res),
                            )
                            self.assertTrue(wt.exists(), (entrypoint, scenario, res))
                            if scenario == "overwrite_same_length_during_3rd_proc_scan":
                                self.assertEqual(draft.read_text(encoding="utf-8"), "final", (entrypoint, scenario, res))
                            else:
                                self.assertEqual(draft.read_text(encoding="utf-8"), "first", (entrypoint, scenario, res))
                                self.assertEqual(
                                    (wt / "late.txt").read_text(encoding="utf-8"),
                                    "final",
                                    (entrypoint, scenario, res),
                                )
                            leftover_bundles = list(archive_root.iterdir()) if archive_root.exists() else []
                            self.assertEqual(leftover_bundles, [], (entrypoint, scenario, leftover_bundles))

    def test_d_worktree_cleanup_preserves_open_task_parent_dir_and_symlink_alias(self) -> None:
        import getpass
        import time
        from control_plane.infra import worktree_maintenance

        for entrypoint in ("prune_stale", "release_inactive"):
            for scenario in (
                "open_parent_dir_trailing_slash",
                "open_symlink_alias_file",
                "open_symlink_alias_parent_dir",
                "open_direct_real_file_control",
                "open_sibling_other_control",
                "done_task_control",
            ):
                with self.subTest(wm_entry=entrypoint, scenario=scenario):
                    with tempfile.TemporaryDirectory(prefix="wm-d-ref-") as tmpdir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        root.mkdir(parents=True, exist_ok=True)
                        _git(root, "init", "-q", "-b", "dev")
                        _git(root, "config", "user.email", "test@example.com")
                        _git(root, "config", "user.name", "Test User")
                        (root / "README.md").write_text("seed\n", encoding="utf-8")
                        _git(root, "add", "README.md")
                        _git(root, "commit", "-q", "-m", "init")

                        run_dir = base / "orch-1234567890"
                        pytest_of = run_dir / f"pytest-of-{getpass.getuser()}"
                        pytest_run = pytest_of / "pytest-0"
                        case_dir = pytest_run / "test_session0"
                        case_dir.mkdir(parents=True, exist_ok=True)
                        run_link = pytest_of / "pytest-current"
                        run_link.symlink_to(pytest_run)
                        case_link = pytest_run / "test_sessioncurrent"
                        case_link.symlink_to(case_dir)

                        wt = case_dir / "wt"
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                        only_copy = wt / "only-copy.txt"
                        only_copy.write_text("unique draft content\n", encoding="utf-8")
                        sibling_other = pytest_run / "other"
                        sibling_other.mkdir(parents=True, exist_ok=True)
                        (sibling_other / "keep.txt").write_text("other\n", encoding="utf-8")
                        inner_other = case_dir / "other"
                        inner_other.mkdir(parents=True, exist_ok=True)
                        (inner_other / "keep.txt").write_text("inner other\n", encoding="utf-8")

                        alias_file = case_link / "wt" / "only-copy.txt"
                        self.assertTrue(os.path.samefile(alias_file, only_copy))

                        old = time.time() - 4 * 86400
                        os.utime(wt, (old, old))

                        if scenario == "open_parent_dir_trailing_slash":
                            tasks = [{"id": "TASK-D1", "status": "in_progress", "artifacts": [f"{case_dir}/"]}]
                            expect_keep = True
                        elif scenario == "open_symlink_alias_file":
                            tasks = [{"id": "TASK-D2", "status": "in_progress", "artifacts": [str(alias_file)]}]
                            expect_keep = True
                        elif scenario == "open_symlink_alias_parent_dir":
                            tasks = [{"id": "TASK-D3", "status": "in_progress", "artifacts": [f"{case_link}/"]}]
                            expect_keep = True
                        elif scenario == "open_direct_real_file_control":
                            tasks = [{"id": "TASK-D4", "status": "in_progress", "artifacts": [str(only_copy)]}]
                            expect_keep = True
                        elif scenario == "open_sibling_other_control":
                            tasks = [
                                {
                                    "id": "TASK-D5",
                                    "status": "in_progress",
                                    "artifacts": [f"{sibling_other}/", f"{inner_other}/"],
                                }
                            ]
                            expect_keep = False
                        else:
                            tasks = [
                                {
                                    "id": "TASK-D6",
                                    "status": "done",
                                    "artifacts": [f"{case_dir}/", str(alias_file)],
                                }
                            ]
                            expect_keep = False

                        archive_root = base / "ext-archive"
                        status_path = root / "ai-status.json"
                        status_path.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
                        cfg = {
                            "paths": {
                                "status_file": str(status_path),
                                "activity_log": str(root / "ai-activity-log.jsonl"),
                                "state_file": str(root / ".orchestrator/state.json"),
                            },
                            "branch_strategy": {
                                "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                            },
                            "supervisor": {
                                "disk_guard": {
                                    "enabled": True,
                                    "worktree_retention_days": 3,
                                    "max_worktrees_removed_per_tick": 20,
                                    "remove_dirty_worktrees": False,
                                }
                            },
                        }
                        settings = {
                            "worktree_retention_days": 3,
                            "max_worktrees_removed_per_tick": 20,
                            "archive_root": str(archive_root),
                        }

                        with _isolated_proc_dir(base) as iso_proc:
                            if entrypoint == "prune_stale":
                                res = worktree_maintenance.prune_stale_worker_worktrees(
                                    cfg, {"workers": {}}, settings, proc=iso_proc
                                )
                            else:
                                res = worktree_maintenance.release_inactive_worker_worktrees(
                                    cfg, {"workers": {}}, settings, proc=iso_proc
                                )

                        if expect_keep:
                            self.assertEqual((res["removed"], res["archived"]), (0, 0), (entrypoint, scenario, res))
                            self.assertTrue(only_copy.exists(), (entrypoint, scenario, res))
                            leftover_bundles = list(archive_root.iterdir()) if archive_root.exists() else []
                            self.assertEqual(leftover_bundles, [], (entrypoint, scenario, leftover_bundles))
                        else:
                            self.assertEqual((res["removed"], res["archived"]), (1, 1), (entrypoint, scenario, res))
                            self.assertFalse(wt.exists(), (entrypoint, scenario, res))
                            restored = list(archive_root.glob("*/files/only-copy.txt"))
                            self.assertEqual(len(restored), 1, restored)
                            self.assertEqual(restored[0].read_text(encoding="utf-8"), "unique draft content\n")

    def test_b_worktree_cleanup_preserves_late_write_during_4th_board_read_both_entries(self) -> None:
        import time
        from control_plane.infra import worktree_maintenance

        for entrypoint in ("prune_stale", "release_inactive"):
            for scenario in (
                "overwrite_same_length_during_4th_board_read",
                "create_late_file_during_4th_board_read",
                "no_concurrent_write_control",
            ):
                with self.subTest(wm_entry=entrypoint, scenario=scenario):
                    with tempfile.TemporaryDirectory(prefix="wm-b-4th-") as tmpdir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        root.mkdir(parents=True, exist_ok=True)
                        _git(root, "init", "-q", "-b", "dev")
                        _git(root, "config", "user.email", "test@example.com")
                        _git(root, "config", "user.name", "Test User")
                        (root / "README.md").write_text("seed\n", encoding="utf-8")
                        _git(root, "add", "README.md")
                        _git(root, "commit", "-q", "-m", "init")

                        wt = base / "wt"
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                        draft = wt / "draft.txt"
                        draft.write_text("first", encoding="utf-8")
                        old = time.time() - 4 * 86400
                        os.utime(wt, (old, old))

                        archive_root = base / "ext-archive"
                        (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
                        # Omit supervisor.disk_guard to match the reproduced configuration.
                        cfg = {
                            "paths": {
                                "status_file": str(root / "ai-status.json"),
                                "activity_log": str(root / "ai-activity-log.jsonl"),
                                "state_file": str(root / ".orchestrator/state.json"),
                            },
                            "branch_strategy": {
                                "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                            },
                        }
                        settings = {
                            "worktree_retention_days": 3,
                            "max_worktrees_removed_per_tick": 20,
                            "archive_root": str(archive_root),
                        }

                        orig_load = worktree_maintenance._load_open_task_texts
                        calls = {"n": 0}

                        def wrapped_load(c: dict):
                            calls["n"] += 1
                            if calls["n"] == 4:
                                if scenario == "overwrite_same_length_during_4th_board_read":
                                    draft.write_text("final", encoding="utf-8")
                                elif scenario == "create_late_file_during_4th_board_read":
                                    (wt / "late.txt").write_text("final", encoding="utf-8")
                            return orig_load(c)

                        with (
                            _isolated_proc_dir(base) as iso_proc,
                            mock.patch.object(worktree_maintenance, "_load_open_task_texts", side_effect=wrapped_load),
                        ):
                            if entrypoint == "prune_stale":
                                res = worktree_maintenance.prune_stale_worker_worktrees(
                                    cfg, {"workers": {}}, settings, proc=iso_proc
                                )
                            else:
                                res = worktree_maintenance.release_inactive_worker_worktrees(
                                    cfg, {"workers": {}}, settings, proc=iso_proc
                                )

                        leftover_staging = list(base.glob(".orch-wt-removing-*"))
                        self.assertEqual(leftover_staging, [], (entrypoint, scenario, leftover_staging))

                        if scenario == "no_concurrent_write_control":
                            self.assertEqual(
                                (res["removed"], res["archived"], res["failed"]),
                                (1, 1, 0),
                                (entrypoint, scenario, res),
                            )
                            self.assertFalse(wt.exists(), (entrypoint, scenario, res))
                            restored = list(archive_root.glob("*/files/draft.txt"))
                            self.assertEqual(len(restored), 1, restored)
                            self.assertEqual(restored[0].read_text(encoding="utf-8"), "first")
                        else:
                            self.assertGreaterEqual(calls["n"], 4, (entrypoint, scenario, calls, res))
                            self.assertEqual(
                                (res["removed"], res["archived"], res["failed"]),
                                (0, 0, 1),
                                (entrypoint, scenario, res),
                            )
                            self.assertTrue(wt.exists(), (entrypoint, scenario, res))
                            if scenario == "overwrite_same_length_during_4th_board_read":
                                self.assertEqual(draft.read_text(encoding="utf-8"), "final", (entrypoint, scenario, res))
                            else:
                                self.assertEqual(draft.read_text(encoding="utf-8"), "first", (entrypoint, scenario, res))
                                self.assertEqual((wt / "late.txt").read_text(encoding="utf-8"), "final", (entrypoint, scenario, res))
                            leftover_bundles = list(archive_root.iterdir()) if archive_root.exists() else []
                            self.assertEqual(leftover_bundles, [], (entrypoint, scenario, leftover_bundles))

    def test_p_worktree_cleanup_preserves_newly_opened_file_during_2nd_head_check_both_entries(self) -> None:
        import time
        from control_plane.infra import scratch_cleanup, worktree_maintenance

        for entrypoint in ("prune_stale", "release_inactive"):
            with self.subTest(wm_entry=entrypoint):
                with tempfile.TemporaryDirectory(prefix="wm-p-head-") as tmpdir:
                    base = Path(tmpdir).resolve()
                    root = base / "repo"
                    root.mkdir(parents=True, exist_ok=True)
                    _git(root, "init", "-q", "-b", "dev")
                    _git(root, "config", "user.email", "test@example.com")
                    _git(root, "config", "user.name", "Test User")
                    (root / "README.md").write_text("seed\n", encoding="utf-8")
                    _git(root, "add", "README.md")
                    _git(root, "commit", "-q", "-m", "init")

                    wt = base / "wt"
                    _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                    draft = wt / "draft.txt"
                    draft.write_text("first", encoding="utf-8")
                    old = time.time() - 4 * 86400
                    os.utime(wt, (old, old))

                    archive_root = base / "ext-archive"
                    (root / "ai-status.json").write_text('{"tasks":[]}\n', encoding="utf-8")
                    cfg = {
                        "paths": {
                            "status_file": str(root / "ai-status.json"),
                            "activity_log": str(root / "ai-activity-log.jsonl"),
                            "state_file": str(root / ".orchestrator/state.json"),
                        },
                        "branch_strategy": {
                            "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                        },
                    }
                    settings = {
                        "worktree_retention_days": 3,
                        "max_worktrees_removed_per_tick": 20,
                        "archive_root": str(archive_root),
                    }
                    iso_proc = base / "iso-proc"
                    iso_proc.mkdir()
                    (iso_proc / str(os.getpid())).symlink_to("/proc/self")
                    (iso_proc / "net").symlink_to("/proc/net")

                    orig_head = worktree_maintenance._worktree_head_unreachable_reason
                    calls = {"n": 0}
                    held: list = []

                    def wrapped_head(rr: Path, w: Path):
                        calls["n"] += 1
                        if calls["n"] == 2:
                            handle = open(draft, "r", encoding="utf-8")
                            held.append(handle)
                        return orig_head(rr, w)

                    try:
                        with mock.patch.object(worktree_maintenance, "_worktree_head_unreachable_reason", side_effect=wrapped_head):
                            if entrypoint == "prune_stale":
                                res = worktree_maintenance.prune_stale_worker_worktrees(cfg, {"workers": {}}, settings, proc=iso_proc)
                            else:
                                res = worktree_maintenance.release_inactive_worker_worktrees(cfg, {"workers": {}}, settings, proc=iso_proc)

                        self.assertGreaterEqual(calls["n"], 2, (entrypoint, calls, res))
                        self.assertEqual(len(held), 1, (entrypoint, calls, res))
                        proc_refs = scratch_cleanup.process_reference_texts(iso_proc)
                        self.assertTrue(any(str(draft) in t for t in proc_refs), (entrypoint, str(draft)))
                        self.assertEqual((res["removed"], res["archived"], res["failed"]), (0, 0, 0), (entrypoint, res))
                        self.assertGreaterEqual(res["skipped"], 1, (entrypoint, res))
                        self.assertTrue(draft.exists(), (entrypoint, res))
                        fd_target = os.readlink(f"/proc/self/fd/{held[0].fileno()}")
                        self.assertNotIn("(deleted)", fd_target, (entrypoint, fd_target))
                        leftover_bundles = list(archive_root.iterdir()) if archive_root.exists() else []
                        self.assertEqual(leftover_bundles, [], (entrypoint, leftover_bundles))
                        leftover_staging = list(base.glob(".orch-wt-removing-*"))
                        self.assertEqual(leftover_staging, [], (entrypoint, leftover_staging))
                    finally:
                        for handle in held:
                            handle.close()

                    # Positive control: closing the file handle allows cleanup to proceed.
                    if entrypoint == "prune_stale":
                        res_after = worktree_maintenance.prune_stale_worker_worktrees(cfg, {"workers": {}}, settings, proc=iso_proc)
                    else:
                        res_after = worktree_maintenance.release_inactive_worker_worktrees(cfg, {"workers": {}}, settings, proc=iso_proc)
                    self.assertEqual((res_after["removed"], res_after["archived"], res_after["failed"]), (1, 1, 0), (entrypoint, res_after))
                    self.assertFalse(wt.exists(), (entrypoint, res_after))
                    restored = list(archive_root.glob("*/files/draft.txt"))
                    self.assertEqual(len(restored), 1, restored)
                    self.assertEqual(restored[0].read_text(encoding="utf-8"), "first")

    def test_bp_worktree_cleanup_real_concurrent_inotify_late_open_and_write(self) -> None:
        import ctypes
        import select
        import struct
        import sys
        import threading
        import time
        from control_plane.infra import worktree_maintenance

        if not sys.platform.startswith("linux"):
            self.skipTest("inotify is Linux-only")
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        IN_CLOSE_NOWRITE = 0x00000010
        IN_NONBLOCK = 0x00000800
        IN_CLOEXEC = 0x00080000

        for entrypoint in ("prune_stale", "release_inactive"):
            for mode in ("open_on_3rd", "overwrite_on_4th", "create_on_4th"):
                with self.subTest(wm_entry=entrypoint, mode=mode):
                    with tempfile.TemporaryDirectory(prefix="wm-bp-ino-") as tmpdir:
                        base = Path(tmpdir).resolve()
                        root = base / "repo"
                        root.mkdir(parents=True, exist_ok=True)
                        _git(root, "init", "-q", "-b", "dev")
                        _git(root, "config", "user.email", "test@example.com")
                        _git(root, "config", "user.name", "Test User")
                        (root / "README.md").write_text("seed\n", encoding="utf-8")
                        _git(root, "add", "README.md")
                        _git(root, "commit", "-q", "-m", "init")

                        wt = base / "wt"
                        _git(root, "worktree", "add", "-q", "--detach", str(wt), "dev")
                        draft = wt / "draft.txt"
                        draft.write_text("first", encoding="utf-8")
                        old = time.time() - 4 * 86400
                        os.utime(wt, (old, old))

                        archive_root = base / "ext-archive"
                        status_path = root / "ai-status.json"
                        board = {
                            "tasks": [
                                {
                                    "id": "TASK-UNRELATED",
                                    "status": "review",
                                    "artifacts": [f"docs/results/report-{i}.txt" for i in range(250)],
                                }
                            ]
                        }
                        status_path.write_text(json.dumps(board), encoding="utf-8")
                        cfg = {
                            "paths": {
                                "status_file": str(status_path),
                                "activity_log": str(root / "ai-activity-log.jsonl"),
                                "state_file": str(root / ".orchestrator/state.json"),
                            },
                            "branch_strategy": {
                                "worker_worktrees": {"enabled": True, "root": ".artifacts/worktrees/auto"},
                            },
                        }
                        settings = {
                            "worktree_retention_days": 3,
                            "max_worktrees_removed_per_tick": 20,
                            "archive_root": str(archive_root),
                        }
                        iso_proc = base / "iso-proc"
                        iso_proc.mkdir()
                        (iso_proc / str(os.getpid())).symlink_to("/proc/self")
                        (iso_proc / "net").symlink_to("/proc/net")

                        in_fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
                        self.assertGreaterEqual(in_fd, 0)
                        wd = libc.inotify_add_watch(in_fd, os.fsencode(status_path), IN_CLOSE_NOWRITE)
                        self.assertGreaterEqual(wd, 0)

                        target_read = 3 if mode == "open_on_3rd" else 4
                        stop_evt = threading.Event()
                        done_evt = threading.Event()
                        held: list = []
                        info: dict = {"reads": 0, "acted": False, "error": None}

                        def watcher() -> None:
                            try:
                                while not stop_evt.is_set() and not info["acted"]:
                                    readable, _, _ = select.select([in_fd], [], [], 0.05)
                                    if not readable:
                                        continue
                                    data = os.read(in_fd, 4096)
                                    pos = 0
                                    while pos + 16 <= len(data):
                                        _wd, mask, _cookie, name_len = struct.unpack_from("iIII", data, pos)
                                        pos += 16 + name_len
                                        if mask & IN_CLOSE_NOWRITE:
                                            info["reads"] += 1
                                            if info["reads"] == target_read:
                                                if mode == "open_on_3rd":
                                                    held.append(open(draft, "r", encoding="utf-8"))
                                                elif mode == "overwrite_on_4th":
                                                    draft.write_text("final", encoding="utf-8")
                                                else:
                                                    (wt / "late.txt").write_text("final", encoding="utf-8")
                                                info["acted"] = True
                                                break
                            except Exception as exc:
                                info["error"] = exc
                            finally:
                                done_evt.set()

                        thread = threading.Thread(target=watcher, daemon=True)
                        thread.start()
                        try:
                            if entrypoint == "prune_stale":
                                res = worktree_maintenance.prune_stale_worker_worktrees(cfg, {"workers": {}}, settings, proc=iso_proc)
                            else:
                                res = worktree_maintenance.release_inactive_worker_worktrees(cfg, {"workers": {}}, settings, proc=iso_proc)
                            stop_evt.set()
                            thread.join(timeout=5)
                            self.assertIsNone(info["error"], info)
                            self.assertTrue(info["acted"], (entrypoint, mode, info, res))
                            self.assertEqual(res["removed"], 0, (entrypoint, mode, info, res))
                            self.assertTrue(wt.exists(), (entrypoint, mode, info, res))
                            leftover_staging = list(base.glob(".orch-wt-removing-*"))
                            self.assertEqual(leftover_staging, [], (entrypoint, mode, leftover_staging))
                            if mode == "open_on_3rd":
                                self.assertEqual(len(held), 1)
                                fd_target = os.readlink(f"/proc/self/fd/{held[0].fileno()}")
                                self.assertNotIn("(deleted)", fd_target, (entrypoint, mode, fd_target))
                            elif mode == "overwrite_on_4th":
                                self.assertEqual(draft.read_text(encoding="utf-8"), "final", (entrypoint, mode, res))
                            else:
                                self.assertEqual((wt / "late.txt").read_text(encoding="utf-8"), "final", (entrypoint, mode, res))
                        finally:
                            stop_evt.set()
                            thread.join(timeout=5)
                            for handle in held:
                                handle.close()
                            os.close(in_fd)

                        if mode == "open_on_3rd":
                            if entrypoint == "prune_stale":
                                res_after = worktree_maintenance.prune_stale_worker_worktrees(cfg, {"workers": {}}, settings, proc=iso_proc)
                            else:
                                res_after = worktree_maintenance.release_inactive_worker_worktrees(cfg, {"workers": {}}, settings, proc=iso_proc)
                            self.assertEqual((res_after["removed"], res_after["archived"], res_after["failed"]), (1, 1, 0), (entrypoint, mode, res_after))

    def test_d_artifact_and_release_retention_protect_symlink_aliases_and_prune_siblings(self) -> None:
        import time
        from control_plane.infra import artifact_retention

        for alias_mode in ("abs_symlink", "rel_symlink", "bare_symlink", "rel_dotdot_real", "direct_real", "done_task"):
            with self.subTest(alias_mode=alias_mode):
                with tempfile.TemporaryDirectory(prefix="ar-d-alias-") as tmpdir:
                    base = Path(tmpdir).resolve()
                    root = base / "repo"
                    root.mkdir(parents=True, exist_ok=True)
                    _git(root, "init", "-q", "-b", "dev")
                    _git(root, "config", "user.email", "test@example.com")
                    _git(root, "config", "user.name", "Test User")
                    (root / "README.md").write_text("seed\n", encoding="utf-8")
                    _git(root, "add", "README.md")
                    _git(root, "commit", "-q", "-m", "init")

                    orch = root / ".orchestrator"
                    logs_dir = orch / "logs"
                    logs_dir.mkdir(parents=True, exist_ok=True)
                    only_log = logs_dir / "only.log"
                    other_log = logs_dir / "other.log"
                    only_log.write_text("only log\n", encoding="utf-8")
                    other_log.write_text("other log\n", encoding="utf-8")
                    old_log_ts = time.time() - 21 * 86400
                    os.utime(only_log, (old_log_ts, old_log_ts))
                    os.utime(other_log, (old_log_ts, old_log_ts))

                    artifact_root = root / ".artifacts"
                    releases_dir = artifact_root / "releases"
                    releases_dir.mkdir(parents=True, exist_ok=True)
                    rels: list[Path] = []
                    now_ts = time.time()
                    for idx, age_days in enumerate((5, 4, 3, 2), start=1):
                        rel = releases_dir / f"orchestrator-rel{idx}"
                        _git(root, "worktree", "add", "-q", "--detach", str(rel), "dev")
                        stamp = now_ts - age_days * 86400
                        os.utime(rel, (stamp, stamp))
                        rels.append(rel)
                    oldest = rels[0]

                    links_dir = root / "links"
                    links_dir.mkdir(parents=True, exist_ok=True)
                    rel_link_abs = links_dir / "rel-readme"
                    rel_link_abs.symlink_to(oldest / "README.md")
                    log_link_abs = links_dir / "only-log"
                    log_link_abs.symlink_to(only_log)
                    bare_rel_link = root / "bare-rel-readme"
                    bare_rel_link.symlink_to(oldest / "README.md")
                    bare_log_link = root / "bare-only-log"
                    bare_log_link.symlink_to(only_log)

                    if alias_mode == "abs_symlink":
                        task_status = "review"
                        artifacts = [str(rel_link_abs), str(log_link_abs)]
                        expect_protect = True
                    elif alias_mode == "rel_symlink":
                        task_status = "review"
                        artifacts = ["links/rel-readme", "links/only-log"]
                        expect_protect = True
                    elif alias_mode == "bare_symlink":
                        task_status = "review"
                        artifacts = ["bare-rel-readme", "bare-only-log"]
                        expect_protect = True
                    elif alias_mode == "rel_dotdot_real":
                        task_status = "review"
                        # Path traverses a sibling dir using `..` to reach the real paths.
                        artifacts = [
                            "links/../.artifacts/releases/orchestrator-rel1/README.md",
                            "links/../.orchestrator/logs/only.log",
                        ]
                        expect_protect = True
                    elif alias_mode == "direct_real":
                        task_status = "review"
                        artifacts = [str(oldest / "README.md"), str(only_log)]
                        expect_protect = True
                    else:
                        task_status = "done"
                        artifacts = [str(rel_link_abs), str(log_link_abs)]
                        expect_protect = False

                    status_path = root / "ai-status.json"
                    status_path.write_text(
                        json.dumps({"tasks": [{"id": "TASK-AR-D", "status": task_status, "artifacts": artifacts}]}),
                        encoding="utf-8",
                    )
                    config = {
                        "paths": {
                            "state_file": str(orch / "state.json"),
                            "status_file": str(status_path),
                        }
                    }

                    with (
                        _isolated_proc_dir(base) as iso_proc,
                        mock.patch.dict(os.environ, {"ORCH_ARTIFACT_ROOT": str(artifact_root)}),
                    ):
                        rel_res = artifact_retention.prune_stale_releases(config, {}, state={}, proc=iso_proc)
                        log_res = artifact_retention.prune_runtime_artifacts(
                            config, {}, {"worker_log_retention_days": 3.0}, proc=iso_proc
                        )

                    self.assertTrue(rel_res.get("ok"), (alias_mode, rel_res))
                    self.assertEqual(log_res.get("errors", []), [], (alias_mode, log_res))
                    self.assertFalse(other_log.exists(), (alias_mode, log_res))
                    if expect_protect:
                        self.assertEqual(rel_res["removed"], 0, (alias_mode, rel_res))
                        self.assertGreaterEqual(rel_res["skipped_protected"], 1, (alias_mode, rel_res))
                        self.assertTrue(oldest.exists(), (alias_mode, rel_res))
                        self.assertEqual(log_res["directories"]["logs"]["removed"], 1, (alias_mode, log_res))
                        self.assertGreaterEqual(
                            log_res["directories"]["logs"]["skipped_referenced"], 1, (alias_mode, log_res)
                        )
                        self.assertTrue(only_log.exists(), (alias_mode, log_res))
                    else:
                        self.assertEqual(rel_res["removed"], 1, (alias_mode, rel_res))
                        self.assertFalse(oldest.exists(), (alias_mode, rel_res))
                        self.assertEqual(log_res["directories"]["logs"]["removed"], 2, (alias_mode, log_res))
                        self.assertFalse(only_log.exists(), (alias_mode, log_res))


if __name__ == "__main__":
    unittest.main()
