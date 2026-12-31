#!/usr/bin/env python3
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from common import parse_iso_utc as _parse_iso
from typing import Any, Callable

from common import (
    ROOT,
    SOURCE_ROOT,
    agent_config_for,
    command_exists,
    config_path,
    load_config,
    load_json,
    load_status,
    relpath,
    render_template,
    run_command,
    selected_shared_files,
    utc_now,
    write_activity_log,
    write_json,
)
from github_command_parser import GitHubCommand, parse_command
from control_plane.domain.chair_policy import CANCELLED_CI_RETRY, HANDOFF_KEYS, candidate_ci_recovery_identity
from control_plane.infra.queue_repo import enqueue_event
from control_plane.usecases.task_board_commands import run_task_board_command
from watch_events import render_wakeup_message

COMMENT_MARKER = "<!-- pantheon-bus -->"
MAX_PROCESSED_IDS = 2000
DEFAULT_WORKBENCH_BROWSER_PATHS = (
    "clients/full_v1/**",
    "tests/full_v1_browser/**",
    ".github/workflows/workbench-browser.yml",
    "services/**",
    "scripts/run_full_v1.py",
    "scripts/full_v1_recovery.py",
    "scripts/ragflow_holdout.py",
    "db/**",
    "docs/architecture/oss-inventory/environment.lock",
    "connectors/**",
    "specs/domain/**/*.schema.json",
    "specs/domain/error-codes.json",
    "specs/full_v1/shared/**",
    "specs/full_v1/voice/gateway/*.schema.json",
    "specs/workbench/service-revision.schema.json",
    "tests/db/**",
    "tests/full_v1/**",
)
DEFAULT_FULL_CI_GATE: dict[str, Any] = {
    "enabled": True,
    "unpassable_result_timeout_seconds": 60,
    "trigger": {
        "enabled": True,
        "method": "label",
        "label": "ci-full",
        "retry_backoff_seconds": [30, 60, 120, 300],
        "run_appearance_timeout_seconds": 120,
        "max_unobserved_retries": 1,
    },
    "workflows": [
        {
            "workflow": "Repository validation",
            "path": ".github/workflows/repository-validation.yml",
            "allowed_events": ["pull_request"],
            "required_jobs": [
                "validate",
                "db-migration-lifecycle",
                "db-repository-tests",
            ],
            "required": True,
        },
        {
            "workflow": "Workbench browser",
            "path": ".github/workflows/workbench-browser.yml",
            "allowed_events": ["pull_request"],
            "required_jobs": [
                "workbench-browser",
                "workbench-api-browser",
            ],
            "required": False,
            "paths": list(DEFAULT_WORKBENCH_BROWSER_PATHS),
        },
    ],
}
_FAILURE_CONCLUSIONS = frozenset(
    {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
)
_UNPASSABLE_COMPLETED_WORKFLOW_STATUSES = frozenset(
    {"skipped", "incomplete", "missing_jobs"}
)
# 比 observe_candidate_drift 的線索比對嚴格。大小寫、縮排或重複列都算一筆，才能確認唯一。
_TASK_ID_LINE_RE = re.compile(r"(?im)^[ \t]*task-id[ \t]*:[ \t]*(.*?)[ \t\r]*$")
_FULL_CI_GATE_TERMINAL_TRIGGER_STATES = frozenset(
    {"reused_existing", "run_observed", "unobserved_timeout"}
)


def full_ci_gate_settings(config: dict[str, Any]) -> dict[str, Any]:
    bus_cfg = config.get("github_bus", {}) or {}
    override = bus_cfg.get("full_ci_gate") or {}
    default_trigger = DEFAULT_FULL_CI_GATE["trigger"]
    override_trigger = override.get("trigger") or {}
    trigger = {
        "enabled": bool(override_trigger.get("enabled", default_trigger["enabled"])),
        "method": str(override_trigger.get("method") or default_trigger["method"]),
        "label": str(override_trigger.get("label") or default_trigger["label"]),
        "retry_backoff_seconds": list(
            override_trigger.get("retry_backoff_seconds")
            or default_trigger["retry_backoff_seconds"]
        ),
        "run_appearance_timeout_seconds": max(
            1,
            int(
                override_trigger.get(
                    "run_appearance_timeout_seconds",
                    default_trigger["run_appearance_timeout_seconds"],
                )
            ),
        ),
        "max_unobserved_retries": max(
            0,
            int(
                override_trigger.get(
                    "max_unobserved_retries",
                    default_trigger["max_unobserved_retries"],
                )
            ),
        ),
    }
    workflows = override.get("workflows")
    if not isinstance(workflows, list) or not workflows:
        workflows = [
            {
                **item,
                "allowed_events": list(item["allowed_events"]),
                "required_jobs": list(item["required_jobs"]),
                **({"paths": list(item["paths"])} if "paths" in item else {}),
            }
            for item in DEFAULT_FULL_CI_GATE["workflows"]
        ]
    return {
        "enabled": bool(override.get("enabled", DEFAULT_FULL_CI_GATE["enabled"])),
        "unpassable_result_timeout_seconds": max(
            0,
            int(
                override.get(
                    "unpassable_result_timeout_seconds",
                    DEFAULT_FULL_CI_GATE["unpassable_result_timeout_seconds"],
                )
            ),
        ),
        "trigger": trigger,
        "workflows": workflows,
    }


def _compile_github_path_pattern(pattern: str) -> re.Pattern[str]:
    normalized = str(pattern or "").strip().lstrip("./")
    parts: list[str] = ["^"]
    idx = 0
    length = len(normalized)
    while idx < length:
        if normalized.startswith("**/", idx):
            parts.append("(?:.*/)?")
            idx += 3
        elif normalized.startswith("/**", idx) and idx + 3 == length:
            parts.append("/.*")
            idx += 3
        elif normalized.startswith("**", idx):
            parts.append(".*")
            idx += 2
        elif normalized[idx] == "*":
            parts.append("[^/]*")
            idx += 1
        elif normalized[idx] == "?":
            parts.append("[^/]")
            idx += 1
        else:
            parts.append(re.escape(normalized[idx]))
            idx += 1
    parts.append("$")
    return re.compile("".join(parts))


def github_path_matches(file_path: str, pattern: str) -> bool:
    candidate = str(file_path or "").strip().lstrip("./")
    if not candidate or not pattern:
        return False
    return bool(_compile_github_path_pattern(pattern).fullmatch(candidate))


def matching_workflow_paths(changed_files: list[str], patterns: list[str]) -> list[str]:
    matched: list[str] = []
    for file_path in changed_files:
        if any(github_path_matches(file_path, pattern) for pattern in patterns):
            matched.append(file_path)
    return matched


def fetch_pr_changed_files_count(repo: str, number: int) -> int:
    payload = gh_json(["pr", "view", str(number), "--repo", repo, "--json", "changedFiles"])
    count = payload.get("changedFiles") if isinstance(payload, dict) else None
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise GitHubBusError(
            f"GitHub did not return authoritative changedFiles count for PR #{number}"
        )
    return count


def fetch_pr_changed_files(
    repo: str,
    number: int,
    *,
    expected_count: int | None = None,
) -> list[str]:
    if expected_count is None:
        expected_count = fetch_pr_changed_files_count(repo, number)
    if (
        not isinstance(expected_count, int)
        or isinstance(expected_count, bool)
        or expected_count < 0
    ):
        raise GitHubBusError(f"Invalid authoritative changedFiles count for PR #{number}")
    payload = gh_json([
        "api",
        f"repos/{repo}/pulls/{number}/files?per_page=100",
        "--paginate",
        "--slurp",
    ])
    if not isinstance(payload, list):
        raise GitHubBusError(f"GitHub did not return changed files for PR #{number}")
    if not payload:
        pages: list[list[Any]] = []
    elif all(isinstance(item, dict) for item in payload):
        pages = [payload]
    elif all(isinstance(page, list) for page in payload):
        pages = payload
    else:
        raise GitHubBusError(f"Invalid changed files page for PR #{number}")
    files: list[str] = []
    seen: set[str] = set()
    raw_row_count = 0
    for page in pages:
        for item in page:
            if not isinstance(item, dict):
                raise GitHubBusError(f"Invalid changed file entry for PR #{number}")
            filename = item.get("filename")
            if not isinstance(filename, str) or not filename.strip():
                raise GitHubBusError(f"Invalid changed file entry for PR #{number}")
            prev_filename = item.get("previous_filename")
            if prev_filename is not None and (
                not isinstance(prev_filename, str) or not prev_filename.strip()
            ):
                raise GitHubBusError(f"Invalid previous_filename entry for PR #{number}")
            raw_row_count += 1
            for value in (filename, prev_filename):
                if isinstance(value, str) and value not in seen:
                    seen.add(value)
                    files.append(value)
    if raw_row_count != expected_count:
        raise GitHubBusError(
            f"PR #{number} changed file count mismatch: fetched {raw_row_count} row(s), "
            f"expected authoritative changedFiles={expected_count}"
        )
    return files


def fetch_head_workflow_runs(repo: str, head_sha: str) -> list[dict[str, Any]]:
    payload = gh_json([
        "api",
        f"repos/{repo}/actions/runs?head_sha={head_sha}&per_page=100",
        "--paginate",
        "--slurp",
    ])
    pages = payload if isinstance(payload, list) else [payload]
    if not pages or any(
        not isinstance(page, dict) or not isinstance(page.get("workflow_runs"), list)
        for page in pages
    ):
        raise GitHubBusError("GitHub did not return workflow run metadata")
    return [run for page in pages for run in page["workflow_runs"]]


def fetch_pr_labels(repo: str, number: int) -> list[str]:
    payload = gh_json(["pr", "view", str(number), "--repo", repo, "--json", "labels"])
    if not isinstance(payload, dict) or not isinstance(payload.get("labels"), list):
        raise GitHubBusError(f"GitHub did not return labels for PR #{number}")
    names: list[str] = []
    for item in payload["labels"]:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
        elif isinstance(item, str):
            names.append(item)
    return names


class GitHubBusError(RuntimeError):
    pass


class GitHubBusOffline(GitHubBusError):
    pass


def _iso_now_dt() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def default_bus_state() -> dict[str, Any]:
    return {
        "version": 1,
        "repo": None,
        "last_sync_at": None,
        "offline_until": None,
        "last_error": None,
        "processed_review_ids": [],
        "processed_comment_ids": [],
        "processed_webhook_deliveries": [],
        "tasks": {},
    }


def load_bus_state(config: dict[str, Any]) -> dict[str, Any]:
    path = config_path(config, "github_bus_state")
    state = load_json(path, default=default_bus_state()) or {}
    merged = default_bus_state()
    merged.update(state)
    merged.setdefault("tasks", {})
    merged.setdefault("processed_review_ids", [])
    merged.setdefault("processed_comment_ids", [])
    merged.setdefault("processed_webhook_deliveries", [])
    return merged


def save_bus_state(config: dict[str, Any], state: dict[str, Any]) -> None:
    pruned_tasks: dict[str, Any] = {}
    for task_id, entry in (state.get("tasks") or {}).items():
        if any(
            (
                entry.get("review_pr"),
                entry.get("ops_issue"),
                entry.get("last_review_hash"),
                entry.get("last_issue_hash"),
                entry.get("full_ci_trigger"),
                entry.get("full_ci_gate"),
                entry.get("full_ci_observed"),
                entry.get("full_ci_unpassable"),
            )
        ):
            pruned_tasks[task_id] = entry
    state["tasks"] = pruned_tasks
    state["last_sync_at"] = utc_now()
    state["processed_review_ids"] = state.get("processed_review_ids", [])[-MAX_PROCESSED_IDS:]
    state["processed_comment_ids"] = state.get("processed_comment_ids", [])[-MAX_PROCESSED_IDS:]
    state["processed_webhook_deliveries"] = state.get("processed_webhook_deliveries", [])[-MAX_PROCESSED_IDS:]
    write_json(config_path(config, "github_bus_state"), state)


def _persist_bus_state_if_configured(config: dict[str, Any], state: dict[str, Any]) -> None:
    if (config.get("paths") or {}).get("github_bus_state"):
        save_bus_state(config, state)


def trim_text(value: str | None, limit: int = 400) -> str:
    if not value:
        return ""
    text = re.sub(r"\s+", " ", value).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def infer_repo_slug(config: dict[str, Any], bus_state: dict[str, Any]) -> str | None:
    configured = (config.get("github_bus", {}) or {}).get("repo")
    if configured:
        return str(configured)
    if bus_state.get("repo"):
        return str(bus_state["repo"])
    proc = run_command(["git", "remote", "get-url", "origin"], cwd=ROOT)
    if proc.returncode != 0:
        return None
    remote = (proc.stdout or "").strip()
    patterns = [
        re.compile(r"github\.com[:/](?P<owner>[^/]+)/(?P<repo>[^/.]+)(?:\.git)?$"),
    ]
    for pattern in patterns:
        match = pattern.search(remote)
        if match:
            return f"{match.group('owner')}/{match.group('repo')}"
    return None


def default_branch(config: dict[str, Any]) -> str:
    bus_cfg = config.get("github_bus", {}) or {}
    configured = bus_cfg.get("default_branch")
    if configured:
        return str(configured)
    proc = run_command(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=ROOT)
    if proc.returncode == 0:
        ref = (proc.stdout or "").strip()
        if "/" in ref:
            return ref.rsplit("/", 1)[-1]
    return "main"


def current_branch() -> str | None:
    proc = run_command(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT)
    if proc.returncode != 0:
        return None
    branch = (proc.stdout or "").strip()
    return branch or None


def branch_exists(branch: str) -> bool:
    proc = run_command(["git", "show-ref", "--verify", f"refs/heads/{branch}"], cwd=ROOT)
    return proc.returncode == 0


def branch_has_diff(base: str, branch: str) -> bool:
    proc = run_command(["git", "rev-list", "--count", f"{base}..{branch}"], cwd=ROOT)
    if proc.returncode != 0:
        return False
    try:
        return int((proc.stdout or '0').strip() or '0') > 0
    except ValueError:
        return False


def run_gh_process(args: list[str], *, timeout_seconds: float) -> subprocess.CompletedProcess[str]:
    # Avoid subprocess.run(..., timeout=...) here: if gh gets wedged in I/O,
    # subprocess.run waits on teardown and can stall the supervisor heartbeat.
    with tempfile.TemporaryFile() as stdout_handle, tempfile.TemporaryFile() as stderr_handle:
        process = subprocess.Popen(
            ["gh", *args],
            cwd=str(ROOT),
            stdout=stdout_handle,
            stderr=stderr_handle,
            start_new_session=True,
        )
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            raise exc

        stdout_handle.seek(0)
        stderr_handle.seek(0)
        stdout = stdout_handle.read().decode("utf-8", errors="replace")
        stderr = stderr_handle.read().decode("utf-8", errors="replace")
        return subprocess.CompletedProcess(["gh", *args], process.returncode or 0, stdout, stderr)


_SYNC_FAILURES: contextvars.ContextVar[list[tuple[str, str]] | None] = contextvars.ContextVar(
    "github_bus_sync_failures", default=None
)


def _record_sync_failure(exc: BaseException, *, kind: str | None = None) -> None:
    failures = _SYNC_FAILURES.get()
    if failures is None:
        return
    failure_kind = kind or ("offline" if isinstance(exc, GitHubBusOffline) else "error")
    failures.append((failure_kind, trim_text(str(exc), 600)))


def run_gh(args: list[str], *, allow_offline: bool = True) -> subprocess.CompletedProcess[str]:
    if not command_exists("gh"):
        raise GitHubBusError("GitHub CLI `gh` is not installed.")
    timeout_seconds = 8.0
    try:
        cfg = load_config()
        timeout_seconds = float((cfg.get("github_bus", {}) or {}).get("command_timeout_seconds", 8))
    except Exception:
        timeout_seconds = 8.0
    try:
        proc = run_gh_process(args, timeout_seconds=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        message = f"GitHub CLI timed out after {int(timeout_seconds)}s while running: gh {' '.join(args)}"
        if allow_offline:
            offline = GitHubBusOffline(message)
            _record_sync_failure(offline, kind="offline")
            raise offline from exc
        raise GitHubBusError(message) from exc
    if proc.returncode == 0:
        return proc
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    lowered = combined.lower()
    if allow_offline and (
        "error connecting to api.github.com" in lowered
        or "check your internet connection" in lowered
        or "dial tcp" in lowered
        or "no such host" in lowered
    ):
        offline = GitHubBusOffline(trim_text(combined, 600))
        _record_sync_failure(offline, kind="offline")
        raise offline
    raise GitHubBusError(trim_text(combined, 600))


def gh_json(args: list[str]) -> Any:
    proc = run_gh(args)
    text = (proc.stdout or "").strip()
    return json.loads(text) if text else None


def ensure_temp_body(text: str) -> Path:
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False)
    handle.write(text)
    handle.flush()
    handle.close()
    return Path(handle.name)


def task_bus_entry(bus_state: dict[str, Any], task_id: str) -> dict[str, Any]:
    return bus_state.setdefault("tasks", {}).setdefault(
        task_id,
        {
            "review_pr": None,
            "ops_issue": None,
            "last_review_hash": None,
            "last_issue_hash": None,
        },
    )


def build_template_body(config: dict[str, Any], template_key: str, variables: dict[str, Any]) -> str:
    template_rel = config.get("github_bus", {}).get("templates", {}).get(template_key)
    if not template_rel:
        raise GitHubBusError(f"Missing github_bus template config for {template_key}")
    template_path = SOURCE_ROOT / template_rel
    return render_template(template_path, variables).strip() + "\n"


def reviewer_handles(config: dict[str, Any], task: dict[str, Any]) -> list[str]:
    mapping = (config.get("github_bus", {}) or {}).get("reviewers", {}) or {}
    return list(mapping.get(task.get("reviewer"), []) or [])


def edit_label_args(labels: list[str]) -> list[str]:
    args: list[str] = []
    for label in labels:
        args.extend(["--add-label", label])
    return args


# repo -> labels this process gave up on, so it stops sending them
_LABELS_UNAVAILABLE: dict[str, set[str]] = {}
_MISSING_LABEL_RE = re.compile(r"'([^']+)' not found")


def usable_labels(repo: str, labels: list[str]) -> list[str]:
    """Drop labels this process already failed to create on `repo`.

    Pure filter, no API calls: the happy path must stay at one `gh` call, which
    is the ordering the bus tests pin -- create the PR or issue first, attach
    optional metadata second.
    """
    blocked = _LABELS_UNAVAILABLE.get(repo, set())
    return [label for label in labels if label not in blocked]


def repair_missing_label(
    config: dict[str, Any], repo: str, labels: list[str], exc: Exception
) -> bool:
    """Create the label `exc` complained about. True if the caller should retry.

    Every configured label was absent from this repository, so each sync failed
    the whole `gh pr edit` call and logged `'pantheon-bus' not found` -- twenty
    times in one hour, while every PR synced fine immediately afterwards without
    its labels. The noise mattered more than the labels did: it was twenty of the
    twenty-one failure events in that window, which is enough to bury a real one.

    So: create the label and retry once. If creation is impossible -- no
    permission, read-only token -- record that once and stop sending the label,
    which degrades to unlabelled PRs instead of a permanent error stream.
    """
    match = _MISSING_LABEL_RE.search(str(exc))
    if not match:
        return False
    label = match.group(1)
    if label not in labels:
        return False

    try:
        run_gh(["label", "create", label, "--repo", repo])
    except GitHubBusError as create_exc:
        _LABELS_UNAVAILABLE.setdefault(repo, set()).add(label)
        write_activity_log(
            config,
            {
                "type": "github_bus_label_unavailable",
                "message": (
                    f"label {label!r} is missing and could not be created; "
                    f"continuing without it: {create_exc}"
                ),
                "github_repo": repo,
            },
        )
        return False

    write_activity_log(
        config,
        {
            "type": "github_bus_label_created",
            "message": f"created missing bus label {label!r}",
            "github_repo": repo,
        },
    )
    return True


def review_branch_for_task(config: dict[str, Any], status: dict[str, Any], task: dict[str, Any]) -> str | None:
    candidate_branch = str(task.get("candidate_branch") or "").strip()
    if candidate_branch and candidate_branch != "not_applicable":
        return candidate_branch
    meta = task.get("github") or {}
    explicit = meta.get("head_branch")
    if explicit and branch_exists(str(explicit)):
        return str(explicit)

    owner = task.get("owner")
    for agent in status.get("agents", []):
        if agent.get("name") == owner:
            branch = agent.get("branch")
            if branch and branch_exists(str(branch)):
                return str(branch)

    branch = current_branch()
    if branch and branch != default_branch(config):
        return branch
    return None


def parse_number_from_url(url: str) -> int | None:
    match = re.search(r"/(issues|pull)/(\d+)$", url)
    if match:
        return int(match.group(2))
    return None


def find_existing_issue(repo: str, task_id: str) -> dict[str, Any] | None:
    data = gh_json(["issue", "list", "--repo", repo, "--state", "open", "--search", f'"[OpsBus] {task_id}" in:title', "--json", "number,title,url,state,labels"])
    if isinstance(data, list) and data:
        return data[0]
    return None


def find_existing_pr(repo: str, branch: str, base: str) -> dict[str, Any] | None:
    args = [
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--head",
        branch,
        "--base",
        base,
        "--json",
        "number,title,url,headRefName,headRefOid,state",
    ]
    data = gh_json(args)
    if isinstance(data, list) and data:
        return data[0]
    return None


def bound_task_pr(task: dict[str, Any], branch: str, candidate_sha: str) -> dict[str, Any] | None:
    """Return the immutable PR reference recorded with a candidate handoff."""
    url = str(task.get("pr_url") or "").strip()
    number = parse_number_from_url(url)
    if not number:
        return None
    return {
        "number": number,
        "url": url,
        "branch": branch,
        "head_sha": candidate_sha,
        "state": "bound",
    }


def cached_pr_matches_candidate(review_pr: Any, branch: str, candidate_sha: str) -> bool:
    if not isinstance(review_pr, dict) or not review_pr.get("number"):
        return False
    return (
        str(review_pr.get("branch") or "") == branch
        and str(review_pr.get("head_sha") or "") == candidate_sha
    )


def sync_optional_pr_metadata(
    config: dict[str, Any],
    repo: str,
    task: dict[str, Any],
    number: int,
    labels: list[str],
) -> None:
    effective_labels = usable_labels(repo, labels)
    args = ["pr", "edit", str(number), "--repo", repo]
    args.extend(edit_label_args(effective_labels))
    if (config.get("github_bus", {}) or {}).get("auto_request_reviewers", True):
        for handle in reviewer_handles(config, task):
            args.extend(["--add-reviewer", handle])
    if len(args) == 5:
        return
    try:
        run_gh(args)
    except GitHubBusError as exc:
        if repair_missing_label(config, repo, effective_labels, exc):
            try:
                run_gh(args)
                return
            except GitHubBusError as retry_exc:
                exc = retry_exc
        write_activity_log(
            config,
            {
                "type": "github_review_pr_metadata_failed",
                "task_id": task["id"],
                "message": str(exc),
                "github_pr": number,
            },
        )


def sync_optional_issue_metadata(
    config: dict[str, Any],
    repo: str,
    task: dict[str, Any],
    number: int,
    labels: list[str],
) -> None:
    effective_labels = usable_labels(repo, labels)
    args = [
        "issue",
        "edit",
        str(number),
        "--repo",
        repo,
        *edit_label_args(effective_labels),
    ]
    if len(args) == 5:
        return
    try:
        run_gh(args)
    except GitHubBusError as exc:
        if repair_missing_label(config, repo, effective_labels, exc):
            try:
                run_gh(args)
                return
            except GitHubBusError as retry_exc:
                exc = retry_exc
        write_activity_log(
            config,
            {
                "type": "github_ops_issue_metadata_failed",
                "task_id": task["id"],
                "message": str(exc),
                "github_issue": number,
            },
        )


def upsert_ops_issue(config: dict[str, Any], bus_state: dict[str, Any], repo: str, task: dict[str, Any], reason: str, details: str) -> bool:
    entry = task_bus_entry(bus_state, task["id"])
    issue_ref = entry.get("ops_issue")
    labels = list((config.get("github_bus", {}) or {}).get("labels", {}).get("ops", []))
    variables = {
        "marker": COMMENT_MARKER,
        "task_id": task["id"],
        "task_title": task.get("title") or task["id"],
        "task_summary": task.get("summary_zh") or task.get("title") or task["id"],
        "task_status": task.get("status") or "unknown",
        "task_owner": task.get("owner") or "-",
        "task_reviewer": task.get("reviewer") or "-",
        "depends_on": ", ".join(task.get("depends_on", [])) or "-",
        "next_step": task.get("next") or "-",
        "reason": reason,
        "details": details,
    }
    body = build_template_body(config, "ops_issue", variables)
    title = f"[OpsBus] {task['id']} blocked: {trim_text(reason, 60) or task['title']}"
    issue_hash = json.dumps({"title": title, "body": body, "labels": labels}, ensure_ascii=False, sort_keys=True)
    if entry.get("last_issue_hash") == issue_hash and issue_ref:
        return False

    body_file = ensure_temp_body(body)
    try:
        if issue_ref and issue_ref.get("number"):
            number = int(issue_ref["number"])
            run_gh(["issue", "edit", str(number), "--repo", repo, "--title", title, "--body-file", str(body_file)])
            issue = dict(issue_ref)
        else:
            found = find_existing_issue(repo, task["id"])
            if found:
                number = int(found["number"])
                run_gh(["issue", "edit", str(number), "--repo", repo, "--title", title, "--body-file", str(body_file)])
                issue = {"number": number, "url": found.get("url"), "title": title}
            else:
                proc = run_gh(["issue", "create", "--repo", repo, "--title", title, "--body-file", str(body_file)])
                url = (proc.stdout or "").strip().splitlines()[-1]
                issue = {"number": parse_number_from_url(url), "url": url, "title": title}
        if issue.get("number"):
            sync_optional_issue_metadata(config, repo, task, int(issue["number"]), labels)
    finally:
        body_file.unlink(missing_ok=True)

    entry["ops_issue"] = {
        "number": issue.get("number"),
        "url": issue.get("url"),
        "title": title,
        "last_comment_id": (issue_ref or {}).get("last_comment_id"),
        "state": "open",
    }
    entry["last_issue_hash"] = issue_hash
    write_activity_log(
        config,
        {
            "type": "github_ops_issue_synced",
            "task_id": task["id"],
            "message": f"GitHub ops issue synced for {task['id']}",
            "github_url": entry["ops_issue"].get("url"),
        },
    )
    return True


def close_ops_issue(config: dict[str, Any], entry: dict[str, Any], task_id: str, reason: str, repo: str) -> bool:
    issue_ref = entry.get("ops_issue")
    if not issue_ref or not issue_ref.get("number"):
        return False
    if issue_ref.get("state") == "closed":
        return False
    number = int(issue_ref["number"])
    comment = f"{COMMENT_MARKER}\nResolved locally: {reason}".strip()
    run_gh(["issue", "close", str(number), "--repo", repo, "--comment", comment])
    issue_ref["state"] = "closed"
    write_activity_log(
        config,
        {
            "type": "github_ops_issue_closed",
            "task_id": task_id,
            "message": reason,
            "github_url": issue_ref.get("url"),
        },
    )
    return True


def upsert_review_pr(config: dict[str, Any], bus_state: dict[str, Any], status: dict[str, Any], repo: str, task: dict[str, Any]) -> bool:
    entry = task_bus_entry(bus_state, task["id"])
    pr_ref = entry.get("review_pr")
    candidate_sha = str(task.get("candidate_sha") or "").strip()
    candidate_branch = str(task.get("candidate_branch") or "").strip()
    task_pr = bound_task_pr(task, candidate_branch, candidate_sha)
    if task_pr:
        # A handoff-bound PR is authoritative, even over a stale cached PR.
        # Never fall back to an owner/current branch or another PR when the
        # locked identity is absent or the live observation cannot confirm it.
        if (
            task_pr["url"] != f"https://github.com/{repo}/pull/{task_pr['number']}"
            or not re.fullmatch(r"[0-9a-f]{40}", candidate_sha)
            or not candidate_branch
            or candidate_branch == "not_applicable"
            or task.get("mutates_canonical") is False
        ):
            return False
        observation = candidate_pr_observation(repo, int(task_pr["number"]))
        if (
            observation.get("state") != "OPEN"
            or observation.get("headRefOid") != candidate_sha
            or observation.get("headRefName") != candidate_branch
            or not isinstance(observation.get("isDraft"), bool)
        ):
            return False
        # Cache equality is not freshness: observe on every tick, including
        # identical warm entries. Errors propagate to the normal outbound
        # defer/log path without overwriting previously valid metadata.
        readied = observation["isDraft"]
        if readied:
            run_gh(["pr", "ready", str(task_pr["number"]), "--repo", repo])
        changed = entry.get("review_pr") != task_pr or readied
        entry["review_pr"] = task_pr
        return changed
    if not candidate_sha or candidate_sha == "not_applicable":
        skip_hash = json.dumps(
            {"state": "skipped_no_candidate", "task_id": task["id"]},
            ensure_ascii=False,
            sort_keys=True,
        )
        if entry.get("last_review_hash") == skip_hash and (pr_ref or {}).get("state") == "skipped_no_candidate":
            return False
        entry["review_pr"] = {
            "number": None,
            "url": None,
            "title": f"[ReviewBus] {task['id']} {task['title']}",
            "branch": None,
            "state": "skipped_no_candidate",
        }
        entry["last_review_hash"] = skip_hash
        write_activity_log(
            config,
            {
                "type": "github_review_pr_skipped",
                "task_id": task["id"],
                "message": "Review task has no canonical candidate SHA; GitHub PR creation is not applicable.",
            },
        )
        return True
    branch = review_branch_for_task(config, status, task)
    if not branch:
        skip_hash = json.dumps({"state": "skipped_no_branch", "task_id": task["id"], "status": task.get("status")}, ensure_ascii=False, sort_keys=True)
        if entry.get("last_review_hash") == skip_hash and (entry.get("review_pr") or {}).get("state") == "skipped_no_branch":
            return False
        entry["review_pr"] = {
            "number": (pr_ref or {}).get("number"),
            "url": (pr_ref or {}).get("url"),
            "title": f"[ReviewBus] {task['id']} {task['title']}",
            "branch": None,
            "state": "skipped_no_branch",
        }
        entry["last_review_hash"] = skip_hash
        write_activity_log(
            config,
            {
                "type": "github_review_pr_skipped",
                "task_id": task["id"],
                "message": "Review task is in review, but no non-default local branch is available for PR creation.",
            },
        )
        return True

    base = default_branch(config)
    title = f"[ReviewBus] {task['id']} {task['title']}"
    head_sha = candidate_sha
    if not cached_pr_matches_candidate(pr_ref, branch, candidate_sha):
        pr_ref = None
        entry["review_pr"] = None
    variables = {
        "marker": COMMENT_MARKER,
        "task_id": task["id"],
        "task_title": task.get("title") or task["id"],
        "task_summary": task.get("summary_zh") or task.get("title") or task["id"],
        "task_status": task.get("status") or "review",
        "task_owner": task.get("owner") or "-",
        "task_reviewer": task.get("reviewer") or "-",
        "depends_on": ", ".join(task.get("depends_on", [])) or "-",
        "next_step": task.get("next") or "-",
        "artifacts": "\n".join(f"- `{item}`" for item in (task.get("artifacts") or [])) or "- (none listed)",
        "branch": branch,
        "base_branch": base,
    }
    body = build_template_body(config, "review_pr", variables)
    labels = list((config.get("github_bus", {}) or {}).get("labels", {}).get("review", []))
    pr_hash = json.dumps({"title": title, "body": body, "labels": labels, "branch": branch, "base": base, "head_sha": head_sha}, ensure_ascii=False, sort_keys=True)
    if entry.get("last_review_hash") == pr_hash and pr_ref:
        return False

    if not branch_has_diff(base, branch):
        entry["review_pr"] = {
            "number": (pr_ref or {}).get("number"),
            "url": (pr_ref or {}).get("url"),
            "title": title,
            "branch": branch,
            "state": "skipped_no_commits",
            "head_sha": head_sha,
        }
        entry["last_review_hash"] = pr_hash
        write_activity_log(
            config,
            {
                "type": "github_review_pr_skipped",
                "task_id": task["id"],
                "message": f"Review task is in review, but branch `{branch}` has no commits ahead of `{base}` yet.",
            },
        )
        return True

    body_file = ensure_temp_body(body)
    try:
        if pr_ref and pr_ref.get("number"):
            number = int(pr_ref["number"])
            run_gh(["pr", "edit", str(number), "--repo", repo, "--title", title, "--body-file", str(body_file)])
            pr = dict(pr_ref)
        else:
            found = find_existing_pr(repo, branch, base)
            if found:
                number = int(found["number"])
                if str(found.get("headRefOid") or "") != candidate_sha:
                    return False
                run_gh(["pr", "edit", str(number), "--repo", repo, "--title", title, "--body-file", str(body_file)])
                pr = {"number": number, "url": found.get("url"), "title": title, "headRefName": branch}
            else:
                create_args = ["pr", "create", "--repo", repo, "--draft", "--title", title, "--body-file", str(body_file), "--base", base, "--head", branch]
                proc = run_gh(create_args)
                url = (proc.stdout or "").strip().splitlines()[-1]
                pr = {"number": parse_number_from_url(url), "url": url, "title": title, "headRefName": branch}
    finally:
        body_file.unlink(missing_ok=True)

    # A PR only becomes ready once `handoff` locked the candidate SHA. Previous
    # owner checkpoints are never candidates, so they cannot start full CI.
    if pr.get("number"):
        observation = candidate_pr_observation(repo, int(pr["number"]))
        # 完整檢查之後才加的標籤會產生較新的略過執行，GitHub 可能因此不認先前的必要檢查。
        # 分類標籤只供瀏覽，同版已有完整檢查或無法確認時不再補加。
        if labels and _full_run_present_or_unknown(repo, observation):
            labels = []
        sync_optional_pr_metadata(config, repo, task, int(pr["number"]), labels)
        if observation.get("isDraft"):
            run_gh(["pr", "ready", str(pr["number"]), "--repo", repo])

    entry["review_pr"] = {
        "number": pr.get("number"),
        "url": pr.get("url"),
        "title": title,
        "branch": branch,
        "head_sha": candidate_sha,
        "state": "open",
    }
    entry["last_review_hash"] = pr_hash
    write_activity_log(
        config,
        {
            "type": "github_review_pr_synced",
            "task_id": task["id"],
            "message": f"GitHub review PR synced for {task['id']}",
            "github_url": entry["review_pr"].get("url"),
        },
    )
    return True


def run_ai_status(
    config: dict[str, Any],
    command: str,
    target: str,
    message: str,
    *,
    actor: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> None:
    env: dict[str, str] = {}
    if actor:
        env["AI_NAME"] = actor
    env.update({key: value for key, value in (extra_env or {}).items() if value})
    result = run_task_board_command(
        config,
        command,
        [target, message],
        environ=env,
    )
    if not result.ok:
        raise GitHubBusError(trim_text(result.error, 600))


def candidate_pr_observation(repo: str, number: int) -> dict[str, Any]:
    data = gh_json(
        [
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "url,state,isDraft,isCrossRepository,baseRefName,headRefName,headRefOid,mergeStateStatus,reviewDecision,autoMergeRequest,mergeCommit,statusCheckRollup,changedFiles",
        ]
    )
    if not isinstance(data, dict):
        raise GitHubBusError(f"GitHub did not return PR #{number} metadata")
    checks = data.get("statusCheckRollup") or []
    if str(data.get("state") or "").upper() == "OPEN" and isinstance(checks, list) and any(
        isinstance(check, dict) and action_run_id(check) is not None for check in checks
    ):
        head = str(data.get("headRefOid") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            data["workflowRunLookupFailed"] = True
            return data
        try:
            payload = gh_json([
                "api", f"repos/{repo}/actions/runs?head_sha={head}&per_page=100",
                "--paginate", "--slurp",
            ])
            pages = payload if isinstance(payload, list) else [payload]
            if not pages or any(not isinstance(page, dict) or not isinstance(page.get("workflow_runs"), list) for page in pages):
                raise GitHubBusError("GitHub did not return workflow run metadata")
            data["workflowRuns"] = [run for page in pages for run in page["workflow_runs"]]
        except GitHubBusError as exc:
            # Missing provenance cannot prove either supersession or a pass.
            _record_sync_failure(exc)
            data["workflowRunLookupFailed"] = True
    return data


def action_run_id(check: dict[str, Any]) -> int | None:
    match = re.fullmatch(
        r"https://github\.com/[^/]+/[^/]+/actions/runs/(\d+)(?:/job/\d+)?(?:\?[^#]*)?",
        str(check.get("detailsUrl") or ""),
    )
    return int(match.group(1)) if match else None


def _pr_run_kind(run: dict[str, Any], title: Any) -> str:
    """只認 pull_request 的完整 run-name，版本取自這次執行的 head_sha。"""
    sha = run.get("head_sha")
    if run.get("event") != "pull_request" or not isinstance(sha, str) or not sha:
        return ""
    for kind in ("pr-full", "pr-fast", "pr-label-only"):
        if title == f"{kind} {sha}":
            return kind
    return ""


def _non_full_run(run: dict[str, Any]) -> str:
    """快速檢查與無關標籤各自保留在 rollup，不能取代同工作流的完整檢查。"""
    for spec in DEFAULT_FULL_CI_GATE["workflows"]:
        if run.get("path") == spec["path"]:
            # REST 的 name 可能已是 run-name。只有靜態名稱吻合才採用 display_title。
            name = run.get("name")
            kind = _pr_run_kind(run, run.get("display_title") if name == spec["workflow"] else name)
            return kind if kind != "pr-full" else ""
    return ""


def _full_run_present_or_unknown(repo: str, observation: dict[str, Any]) -> bool:
    """同版是否已有完整檢查。查不到執行紀錄時也回 True。"""
    if observation.get("workflowRunLookupFailed"):
        return True
    head = str(observation.get("headRefOid") or "")
    runs = observation.get("workflowRuns")
    if runs is None:
        # rollup 沒有 Actions 網址時，觀測不會查執行紀錄。剛啟動的完整檢查就可能如此。
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            return True
        try:
            runs = fetch_head_workflow_runs(repo, head)
        except (GitHubBusError, ValueError):
            return True
    return any(
        isinstance(run, dict) and run.get("head_sha") == head
        and "pr-full" in {_pr_run_kind(run, run.get("name")), _pr_run_kind(run, run.get("display_title"))}
        for run in runs
    )


def _run_context(run: dict[str, Any], prs: list[dict[str, Any]]) -> tuple[Any, ...]:
    return (
        run.get("workflow_id"),
        run.get("event"),
        run.get("head_branch"),
        tuple(sorted(pr["number"] for pr in prs)),
        _non_full_run(run),
    )


def latest_workflow_checks(observation: dict[str, Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    """Discard an older run only with matching head and workflow context."""
    checks = observation.get("statusCheckRollup") or []
    if observation.get("workflowRunLookupFailed"):
        raise ValueError("Workflow run provenance unavailable")
    if "workflowRuns" not in observation:
        return checks, []
    rows = observation["workflowRuns"]
    if not isinstance(rows, list):
        raise ValueError("Invalid workflow run provenance")
    observed_ids = {action_run_id(check) for check in checks if isinstance(check, dict)} - {None}
    by_id: dict[int, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), int):
            raise ValueError("Invalid workflow run identity")
        if row["id"] in by_id and row != by_id[row["id"]]:
            raise ValueError("Conflicting workflow run snapshots")
        by_id[row["id"]] = row
    contexts: dict[int, tuple[Any, ...]] = {}
    latest: dict[tuple[Any, ...], dict[str, Any]] = {}
    for run_id in observed_ids:
        run = by_id.get(run_id)
        if not run or run.get("head_sha") != observation.get("headRefOid"):
            raise ValueError("Missing or foreign-head workflow run")
        if observation.get("headRefName") and run.get("head_branch") != observation["headRefName"]:
            raise ValueError("Foreign-branch workflow run")
        created = _parse_iso(run.get("created_at"))
        prs = run.get("pull_requests")
        if not created or not run.get("workflow_id") or not run.get("event") or not run.get("head_branch") or not isinstance(prs, list):
            raise ValueError("Incomplete workflow context")
        if any(not isinstance(pr, dict) or not isinstance(pr.get("number"), int) for pr in prs):
            raise ValueError("Incomplete pull-request context")
        context = _run_context(run, prs)
        contexts[run_id] = context
        previous = latest.get(context)
        if previous is None or (created, run_id) > (_parse_iso(previous["created_at"]), previous["id"]):
            latest[context] = run
    # A rerun may have been created before any of its CheckRuns appear.
    # Include equivalent newer runs from the head-specific API response too.
    for run_id, run in by_id.items():
        if run_id in observed_ids or run.get("head_sha") != observation.get("headRefOid"):
            continue
        if run.get("workflow_id") not in {context[0] for context in latest}:
            continue
        prs = run.get("pull_requests")
        created = _parse_iso(run.get("created_at"))
        if not created or not isinstance(prs, list) or any(not isinstance(pr, dict) or not isinstance(pr.get("number"), int) for pr in prs):
            raise ValueError("Incomplete newer workflow context")
        context = _run_context(run, prs)
        previous = latest.get(context)
        if previous is not None and (created, run_id) > (_parse_iso(previous["created_at"]), previous["id"]):
            latest[context] = run
    retained = [
        check for check in checks
        if not isinstance(check, dict) or action_run_id(check) is None
        or latest[contexts[action_run_id(check)]]["id"] == action_run_id(check)
    ]
    return retained, list(latest.values())


def latest_check_runs(checks: list[Any], *, separate_runs: bool = False) -> list[dict[str, Any]]:
    """Collapse GitHub's check rollup to one entry per (workflow, job) name.

    A concurrency-cancelled rerun leaves its CANCELLED entry in
    statusCheckRollup alongside the superseding run's entry for the same
    job name. Evaluating every entry treats that stale CANCELLED row as a
    real candidate failure even though the job that actually determines
    the outcome completed successfully. Keep only the most recently
    started entry per name so a superseded run cannot outvote its
    replacement.
    """
    latest: dict[tuple[str, str, int | None], dict[str, Any]] = {}
    for check in checks:
        if not isinstance(check, dict):
            continue
        key = (str(check.get("workflowName") or ""), str(check.get("name") or ""), action_run_id(check) if separate_runs else None)
        started = str(check.get("startedAt") or "")
        existing = latest.get(key)
        if existing is None or started >= str(existing.get("startedAt") or ""):
            latest[key] = check
    return list(latest.values())


def candidate_ci_status(observation: dict[str, Any]) -> tuple[str, str]:
    """Map GitHub's check rollup to the small lifecycle vocabulary."""
    if str(observation.get("state") or "").upper() == "MERGED":
        return "success", ""
    if str(observation.get("state") or "").upper() != "OPEN":
        return "closed", ""
    if str(observation.get("mergeStateStatus") or "").upper() == "DIRTY":
        return "merge_conflict", ""

    checks = observation.get("statusCheckRollup") or []
    if not isinstance(checks, list) or not checks:
        return "queued", ""
    details_url = ""
    pending = False
    try:
        checks, workflow_runs = latest_workflow_checks(observation)
    except (ValueError, TypeError):
        return "running", ""
    for check in latest_check_runs(checks, separate_runs=bool(workflow_runs)):
        conclusion = str(check.get("conclusion") or "").upper()
        status = str(check.get("status") or "").upper()
        details_url = details_url or str(check.get("detailsUrl") or "")
        if conclusion in {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}:
            return "failure", details_url
        if status != "COMPLETED" or not conclusion:
            pending = True
    for run in workflow_runs:
        conclusion = str(run.get("conclusion") or "").upper()
        if conclusion in {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}:
            return "failure", str(run.get("html_url") or details_url)
        # New dependent jobs may not have check rows yet. The workflow itself
        # must finish before its partial set of successful jobs can prove CI.
        if str(run.get("status") or "").upper() != "COMPLETED" or conclusion not in {"SUCCESS", "SKIPPED", "NEUTRAL"}:
            pending = True
    return ("running" if pending else "success"), details_url


def candidate_pr_for_task(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    repo: str,
    task: dict[str, Any],
) -> int | None:
    entry = task_bus_entry(bus_state, str(task.get("id") or ""))
    branch = str(task.get("candidate_branch") or "").strip()
    candidate_sha = str(task.get("candidate_sha") or "").strip()
    task_pr = bound_task_pr(task, branch, candidate_sha)
    if task_pr:
        if task_pr["url"] != f"https://github.com/{repo}/pull/{task_pr['number']}":
            return None
        entry["review_pr"] = task_pr
        return int(task_pr["number"])

    review_pr = entry.get("review_pr")
    if cached_pr_matches_candidate(review_pr, branch, candidate_sha):
        return int(review_pr["number"])
    if review_pr:
        # A task can be re-handed-off with a new candidate. Never let the
        # previous PR's head invalidate the replacement candidate.
        entry["review_pr"] = None

    if not branch or branch == "not_applicable":
        return None
    found = find_existing_pr(repo, branch, default_branch(config))
    if not found or not found.get("number") or str(found.get("headRefOid") or "") != candidate_sha:
        return None
    entry["review_pr"] = {
        "number": found["number"],
        "url": found.get("url"),
        "branch": branch,
        "head_sha": candidate_sha,
        "state": "open",
    }
    return int(found["number"])


def drift_identity(task: dict[str, Any], repo: str, number: int, head: str) -> dict[str, Any] | None:
    """只接受原 owner 正式交接、同版已審、綁定此 repo 的候選。"""
    identity = {key: task.get(key) for key in (
        "owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation"
    )}
    if any(not isinstance(value, str) or not value.strip() for value in identity.values()):
        return None
    candidate = identity["candidate_sha"]
    # 原交接保留當時的 reviewer，改派後只接受目前指定 reviewer 的接續指令。
    handoff = task.get("candidate_review_handoff")
    if not isinstance(handoff, dict):
        return None
    original = handoff.get("reviewer")
    if (not isinstance(original, str) or not original.strip() or original == identity["owner"]
            or handoff != {**identity, "reviewer": original}):
        return None
    if (task.get("status") != "integrating" or task.get("mutates_canonical") is False
            or task.get("merge_sha") or task.get("reviewed_sha") != candidate
            or identity["owner"] == identity["reviewer"]
            or task.get("pr_url") != f"https://github.com/{repo}/pull/{number}"
            or identity["candidate_branch"] == "not_applicable" or head == candidate
            or not all(re.fullmatch(r"[a-f0-9]{40}", sha) for sha in (candidate, head))):
        return None
    return {**identity, "task_id": task["id"], "pr": number, "head_sha": head, "repo": repo}


def verified_candidate_source(config, task, observation):
    return (observation.get("state") == "OPEN" and observation.get("isDraft") is False
            and observation.get("isCrossRepository") is False and observation.get("url") == task["pr_url"]
            and observation.get("headRefName") == task["candidate_branch"]
            and observation.get("baseRefName") == default_branch(config))


def observe_candidate_drift(config, entry, task, repo, number, observation):
    """差異是核實線索，不能用來替換候選、簽核或寫入範圍。"""
    head = str(observation.get("headRefOid") or "")
    identity = drift_identity(task, repo, number, head)
    previous = entry.get("owner_verification")
    if not identity or not verified_candidate_source(config, task, observation):
        return entry.pop("owner_verification", None) is not None
    if previous and previous.get("identity") == identity:
        return False
    entry.pop("owner_verification", None)
    candidate = identity["candidate_sha"]
    comparison = gh_json(["api", f"repos/{repo}/compare/{candidate}...{head}"])
    commits = comparison.get("commits") or []
    if (comparison.get("status") != "ahead" or (comparison.get("base_commit") or {}).get("sha") != candidate
            or not commits or commits[-1].get("sha") != head or len(commits) != comparison.get("total_commits")):
        return bool(previous)
    # 只從同一 PR 上可核對的提交取歸屬線索。一般同卡推送須另有明確接續請求。
    foreign = set()
    for commit in commits:
        message = (commit.get("commit") or {}).get("message") or ""
        ids = re.findall(r"(?m)^Task-ID: ([A-Za-z0-9_.-]+)[ \t]*$", message)
        if len(ids) == 1 and ids[0] != task["id"] and not re.match(r"(?i)^wip\b", message):
            foreign.add(ids[0])
    entry["owner_verification"] = {"identity": identity, "foreign_tasks": sorted(foreign)}
    return True


def awaiting_ci_recovery(task: dict[str, Any]) -> bool:
    """CI failure returned this candidate, and its owner has not taken it back.

    `start` voids the recorded handoff, so an exact match means the original
    review request still stands. A missing record is never inferred from older
    receipts here.
    """
    return (
        task.get("status") == "in_progress"
        and task.get("ci_status") == "failure"
        and candidate_ci_recovery_identity(task) is not None
    )


def _cancelled_full_ci_retry(task: dict[str, Any], entry: dict[str, Any]) -> bool:
    """只有原交審仍有效的已核准候選，才可重查取消或未觀測到執行的逾時。"""
    identity = candidate_ci_recovery_identity(task, purpose=CANCELLED_CI_RETRY)
    if task.get("status") != "in_progress" or not identity:
        return False
    sha = identity["candidate_sha"]
    number = parse_number_from_url(identity["pr_url"])
    gate = entry.get("full_ci_gate") or {}
    if not number or not isinstance(gate, dict) or gate.get("candidate_sha") != sha or gate.get("pr", number) != number:
        return False
    workflows = gate.get("workflows")
    if not isinstance(workflows, list) or not all(isinstance(item, dict) for item in workflows):
        return False
    statuses = {str(item.get("status")) for item in workflows if item.get("required")}
    if "cancelled" in statuses:
        # 首次輪詢可能已看見一個替代執行，另一個工作流仍是舊取消。
        return statuses <= {"success", "cancelled", "missing", "running"}
    trigger = entry.get("full_ci_trigger") or {}
    return (
        statuses == {"missing"} and isinstance(trigger, dict)
        and trigger.get("state") == "unobserved_timeout"
        and trigger.get("candidate_sha") == sha
        and trigger.get("pr", number) == number
    )


def _full_ci_replacement_is_current(previous: dict[str, Any], gate: dict[str, Any]) -> bool:
    """API 暫時漏列已見過的執行時，更早的綠燈不能推翻取消紀錄。"""
    current = {row["path"]: row for row in gate["workflows"] if row["required"]}
    for old in previous["workflows"]:
        if not old.get("required") or old.get("run_id") is None:
            continue
        new = current.get(old.get("path"))
        if not new or not isinstance(old["run_id"], int):
            return False
        # 和 evaluate_full_ci_gate 一樣先按建立時間、再按 id 排序。舊快照僅存 id。
        old_time, new_time = _parse_iso(old.get("created_at")), _parse_iso(new["created_at"])
        if not new_time or (new_time, new["run_id"]) < (old_time or new_time, old["run_id"]):
            return False
    return True


def _workflow_matches_spec(run: dict[str, Any], spec: dict[str, Any]) -> bool:
    expected_path = str(spec.get("path") or "").strip()
    expected_name = str(spec.get("workflow") or "").strip()
    if not expected_path and not expected_name:
        return False
    run_path = run.get("path")
    run_name = run.get("name")
    if expected_path and run_path != expected_path:
        return False
    if not expected_name or run_name == expected_name:
        return True
    # 動態名稱不含工作流身分，必須同時核對宣告的路徑與完整 run-name。
    return bool(_pr_run_kind(run, run_name)) and any(
        item["path"] == expected_path and item["workflow"] == expected_name
        for item in DEFAULT_FULL_CI_GATE["workflows"]
    )


def _latest_checks_by_run_job(checks: list[Any]) -> dict[tuple[int, str], dict[str, Any]]:
    latest: dict[tuple[int, str], dict[str, Any]] = {}
    for check in checks:
        if not isinstance(check, dict):
            continue
        run_id = action_run_id(check)
        job_name = str(check.get("name") or "").strip()
        if run_id is None or not job_name:
            continue
        key = (run_id, job_name)
        started = str(check.get("startedAt") or "")
        existing = latest.get(key)
        if existing is None or started >= str(existing.get("startedAt") or ""):
            latest[key] = check
    return latest


def _full_ci_gate_signature(gate: dict[str, Any]) -> str:
    return json.dumps(
        {
            "candidate_sha": gate.get("candidate_sha"),
            "satisfied": gate.get("satisfied"),
            "required_workflows_satisfied": gate.get("required_workflows_satisfied"),
            "failed": gate.get("failed"),
            "has_active_required_run": gate.get("has_active_required_run"),
            "has_unpassable_required_workflow": gate.get("has_unpassable_required_workflow"),
            "lookup_failed": gate.get("lookup_failed"),
            "rollup_status": gate.get("rollup_status"),
            "reason": gate.get("reason"),
            "workflows": [
                {
                    "workflow": item.get("workflow"),
                    "required": item.get("required"),
                    "status": item.get("status"),
                    "reason": item.get("reason"),
                    "run_id": item.get("run_id"),
                    "missing_jobs": item.get("missing_jobs"),
                    "failed_jobs": item.get("failed_jobs"),
                    "skipped_jobs": item.get("skipped_jobs"),
                    "pending_jobs": item.get("pending_jobs"),
                }
                for item in (gate.get("workflows") or [])
            ],
        },
        sort_keys=True,
        ensure_ascii=False,
    )


def _log_full_ci_gate_evaluation(
    config: dict[str, Any],
    entry: dict[str, Any],
    task_id: str | None,
    number: int,
    gate: dict[str, Any],
) -> None:
    sig = _full_ci_gate_signature(gate)
    if entry.get("last_full_ci_gate_signature") == sig:
        return
    entry["last_full_ci_gate_signature"] = sig
    write_activity_log(
        config,
        {
            "type": "candidate_full_ci_evaluated",
            "task_id": task_id,
            "candidate_sha": gate.get("candidate_sha"),
            "github_pr": number,
            "satisfied": gate.get("satisfied"),
            "reason": gate.get("reason"),
            "message": trim_text(str(gate.get("detail") or gate.get("reason") or ""), 600),
            "workflows": gate.get("workflows") or [],
        },
    )


def evaluate_full_ci_gate(
    config: dict[str, Any],
    repo: str,
    number: int,
    candidate_sha: str,
    observation: dict[str, Any],
    *,
    candidate_branch: str = "",
) -> dict[str, Any]:
    """Verify every required full-CI workflow and job is COMPLETED+SUCCESS for this SHA."""
    gate_cfg = full_ci_gate_settings(config)
    base: dict[str, Any] = {
        "satisfied": False,
        "required_workflows_satisfied": False,
        "failed": False,
        "has_active_required_run": False,
        "has_unpassable_required_workflow": False,
        "lookup_failed": False,
        "workflow_runs_verified": False,
        "rollup_provenance_failed": False,
        "rollup_status": "",
        "candidate_sha": candidate_sha,
        "pr": number,
        "reason": "",
        "detail": "",
        "ci_run_url": "",
        "workflows": [],
    }
    if not candidate_sha or candidate_sha == "not_applicable":
        return {**base, "reason": "missing_candidate_sha", "detail": "Candidate SHA is missing."}
    state = str(observation.get("state") or "").upper()
    if state != "OPEN":
        return {**base, "failed": state != "MERGED", "reason": "pr_not_open", "detail": f"PR #{number} state is {state or 'unknown'}."}
    head_oid = str(observation.get("headRefOid") or "")
    if head_oid != candidate_sha:
        return {
            **base,
            "reason": "head_sha_mismatch",
            "detail": f"PR #{number} head {head_oid[:12] or '-'} does not match candidate {candidate_sha[:12]}.",
        }
    expected_base = str(default_branch(config) or "").strip()
    base_ref = str(observation.get("baseRefName") or "").strip()
    if not expected_base or base_ref != expected_base:
        return {
            **base,
            "reason": "base_branch_mismatch",
            "detail": f"PR #{number} base branch '{base_ref or '-'}' does not match required base '{expected_base or '-'}'.",
        }
    if str(observation.get("mergeStateStatus") or "").upper() == "DIRTY":
        return {**base, "failed": True, "reason": "merge_conflict", "detail": f"PR #{number} has merge conflicts."}
    if observation.get("workflowRunLookupFailed"):
        return {
            **base,
            "lookup_failed": True,
            "reason": "workflow_run_lookup_failed",
            "detail": "Workflow run provenance lookup failed.",
        }

    raw_runs = observation.get("workflowRuns")
    if raw_runs is None:
        try:
            raw_runs = fetch_head_workflow_runs(repo, candidate_sha)
        except GitHubBusError as exc:
            _record_sync_failure(exc)
            return {
                **base,
                "lookup_failed": True,
                "reason": "workflow_run_lookup_failed",
                "detail": trim_text(f"Workflow run lookup failed: {exc}", 400),
            }
    if not isinstance(raw_runs, list):
        return {
            **base,
            "lookup_failed": True,
            "reason": "workflow_run_lookup_invalid",
            "detail": "Workflow run metadata is not a list.",
        }
    runs_by_id: dict[int, dict[str, Any]] = {}
    for row in raw_runs:
        if not isinstance(row, dict) or not isinstance(row.get("id"), int):
            return {
                **base,
                "lookup_failed": True,
                "reason": "workflow_run_lookup_invalid",
                "detail": "Workflow run metadata contains an invalid entry.",
            }
        existing = runs_by_id.get(row["id"])
        if existing is not None and existing != row:
            return {
                **base,
                "lookup_failed": True,
                "reason": "workflow_run_conflict",
                "detail": f"Conflicting snapshots for workflow run {row['id']}.",
            }
        runs_by_id[row["id"]] = row

    workflows_cfg = gate_cfg["workflows"]
    needs_changed_files = any(bool(spec.get("paths")) for spec in workflows_cfg)
    changed_files: list[str] = []
    if needs_changed_files:
        raw_files = observation.get("changedFiles")
        raw_count = observation.get("changedFilesCount")
        if raw_files is None:
            expected_count: int | None = None
            if raw_count is not None:
                if (
                    not isinstance(raw_count, int)
                    or isinstance(raw_count, bool)
                    or raw_count < 0
                ):
                    return {
                        **base,
                        "lookup_failed": True,
                        "reason": "pr_files_lookup_invalid",
                        "detail": "PR changedFilesCount metadata is invalid.",
                    }
                expected_count = raw_count
            try:
                changed_files = fetch_pr_changed_files(
                    repo, number, expected_count=expected_count
                )
            except GitHubBusError as exc:
                _record_sync_failure(exc)
                return {
                    **base,
                    "lookup_failed": True,
                    "reason": "pr_files_lookup_failed",
                    "detail": trim_text(f"PR changed files lookup failed: {exc}", 400),
                }
        elif isinstance(raw_files, int) and not isinstance(raw_files, bool):
            if raw_files < 0:
                return {
                    **base,
                    "lookup_failed": True,
                    "reason": "pr_files_lookup_invalid",
                    "detail": "PR changedFiles count is invalid.",
                }
            try:
                changed_files = fetch_pr_changed_files(
                    repo, number, expected_count=raw_files
                )
            except GitHubBusError as exc:
                _record_sync_failure(exc)
                return {
                    **base,
                    "lookup_failed": True,
                    "reason": "pr_files_lookup_failed",
                    "detail": trim_text(f"PR changed files lookup failed: {exc}", 400),
                }
        elif isinstance(raw_files, list) and all(
            isinstance(item, str) and bool(item.strip()) for item in raw_files
        ):
            if raw_count is not None:
                if (
                    not isinstance(raw_count, int)
                    or isinstance(raw_count, bool)
                    or raw_count < 0
                    or len(raw_files) != raw_count
                ):
                    return {
                        **base,
                        "lookup_failed": True,
                        "reason": "pr_files_lookup_invalid",
                        "detail": "PR changedFiles list does not match changedFilesCount.",
                    }
            elif not raw_files:
                return {
                    **base,
                    "lookup_failed": True,
                    "reason": "pr_files_lookup_invalid",
                    "detail": "Empty PR changedFiles list requires authoritative changedFilesCount=0.",
                }
            changed_files = list(raw_files)
        else:
            return {
                **base,
                "lookup_failed": True,
                "reason": "pr_files_lookup_invalid",
                "detail": "PR changedFiles metadata is invalid.",
            }

    expected_branch = str(candidate_branch or observation.get("headRefName") or "").strip()
    checks = observation.get("statusCheckRollup") or []
    if not isinstance(checks, list):
        return {
            **base,
            "lookup_failed": True,
            "reason": "status_checks_invalid",
            "detail": "statusCheckRollup is not a list.",
        }
    checks_by_run_job = _latest_checks_by_run_job(checks)

    workflow_results: list[dict[str, Any]] = []
    all_satisfied = True
    any_failed = False
    any_active = False
    first_reason = ""
    first_detail = ""
    ci_run_url = ""

    def record_block(reason: str, detail: str) -> None:
        nonlocal all_satisfied, first_reason, first_detail
        all_satisfied = False
        if not first_reason:
            first_reason = reason
            first_detail = detail

    for spec in workflows_cfg:
        wf_name = str(spec.get("workflow") or "").strip()
        wf_path = str(spec.get("path") or "").strip()
        allowed_events = {str(ev).strip() for ev in (spec.get("allowed_events") or ["pull_request"])}
        required_jobs = [str(job).strip() for job in (spec.get("required_jobs") or []) if str(job).strip()]
        patterns = list(spec.get("paths") or [])

        if patterns:
            matched_files = matching_workflow_paths(changed_files, patterns)
            if not matched_files:
                workflow_results.append({
                    "workflow": wf_name,
                    "path": wf_path,
                    "required": False,
                    "status": "not_required",
                    "reason": "no_matching_paths",
                    "checked_files_count": len(changed_files),
                    "matched_files": [],
                })
                continue
        else:
            matched_files = []

        matching_runs: list[dict[str, Any]] = []
        for run in runs_by_id.values():
            # 快速檢查不能證明完整檢查已觸發，也不可取代同版的正式 DB / 瀏覽器結果。
            if not _workflow_matches_spec(run, spec) or _non_full_run(run):
                continue
            if run.get("head_sha") != candidate_sha:
                continue
            if expected_branch and run.get("head_branch") != expected_branch:
                continue
            if str(run.get("event") or "") not in allowed_events:
                continue
            created = _parse_iso(run.get("created_at"))
            if not created:
                continue
            prs = run.get("pull_requests")
            if (
                not isinstance(prs, list)
                or not prs
                or any(
                    not isinstance(pr, dict) or not isinstance(pr.get("number"), int)
                    for pr in prs
                )
            ):
                continue
            matching_prs = [pr for pr in prs if pr["number"] == number]
            if not matching_prs:
                continue
            if not any(
                isinstance(pr.get("base"), dict)
                and str(pr["base"].get("ref") or "").strip() == expected_base
                for pr in matching_prs
            ):
                continue
            matching_runs.append(run)

        if not matching_runs:
            detail = f"Required workflow '{wf_name}' has no matching {sorted(allowed_events)} run for {candidate_sha[:12]}."
            record_block("missing_workflow_run", detail)
            workflow_results.append({
                "workflow": wf_name,
                "path": wf_path,
                "required": True,
                "status": "missing",
                "reason": "missing_workflow_run",
                "matched_files": matched_files,
                "required_jobs": required_jobs,
                "missing_jobs": required_jobs,
            })
            continue

        latest_run = max(matching_runs, key=lambda r: (_parse_iso(r["created_at"]), r["id"]))
        run_id = latest_run["id"]
        run_url = str(latest_run.get("html_url") or "")
        ci_run_url = ci_run_url or run_url
        run_status = str(latest_run.get("status") or "").upper()
        run_conclusion = str(latest_run.get("conclusion") or "").upper()

        if run_status != "COMPLETED":
            any_active = True
            detail = f"Required workflow '{wf_name}' run {run_id} is {run_status or 'pending'}."
            record_block("workflow_running", detail)
            workflow_results.append({
                "workflow": wf_name,
                "path": wf_path,
                "required": True,
                "status": "running",
                "reason": "workflow_running",
                "run_id": run_id,
                "run_url": run_url,
                "event": latest_run.get("event"),
                "head_sha": latest_run.get("head_sha"),
                "matched_files": matched_files,
            })
            continue

        if run_conclusion in _FAILURE_CONCLUSIONS:
            any_failed = True
            reason = "workflow_cancelled" if run_conclusion == "CANCELLED" else "workflow_failed"
            detail = f"Required workflow '{wf_name}' run {run_id} completed with {run_conclusion}."
            record_block(reason, detail)
            workflow_results.append({
                "workflow": wf_name,
                "path": wf_path,
                "required": True,
                "status": "cancelled" if run_conclusion == "CANCELLED" else "failure",
                "required_jobs": required_jobs,
                "reason": reason,
                "run_id": run_id,
                "run_url": run_url,
                "conclusion": run_conclusion,
                "event": latest_run.get("event"),
                "head_sha": latest_run.get("head_sha"),
                "matched_files": matched_files,
            })
            continue

        if run_conclusion != "SUCCESS":
            reason = "workflow_skipped" if run_conclusion in {"SKIPPED", "NEUTRAL"} else "workflow_incomplete"
            detail = f"Required workflow '{wf_name}' run {run_id} completed with {run_conclusion or 'empty'} (expected SUCCESS)."
            record_block(reason, detail)
            workflow_results.append({
                "workflow": wf_name,
                "path": wf_path,
                "required": True,
                "status": "skipped" if run_conclusion in {"SKIPPED", "NEUTRAL"} else "incomplete",
                "reason": reason,
                "run_id": run_id,
                "run_url": run_url,
                "conclusion": run_conclusion,
                "event": latest_run.get("event"),
                "head_sha": latest_run.get("head_sha"),
                "matched_files": matched_files,
            })
            continue

        missing_jobs: list[str] = []
        failed_jobs: list[str] = []
        skipped_jobs: list[str] = []
        pending_jobs: list[str] = []
        for job in required_jobs:
            check = checks_by_run_job.get((run_id, job))
            if check is None:
                missing_jobs.append(job)
                continue
            check_wf = str(check.get("workflowName") or "").strip()
            if check_wf and wf_name and check_wf != wf_name:
                missing_jobs.append(job)
                continue
            check_status = str(check.get("status") or "").upper()
            check_conclusion = str(check.get("conclusion") or "").upper()
            if check_status != "COMPLETED" or not check_conclusion:
                pending_jobs.append(job)
            elif check_conclusion in _FAILURE_CONCLUSIONS:
                failed_jobs.append(job)
            elif check_conclusion != "SUCCESS":
                skipped_jobs.append(job)

        if failed_jobs:
            any_failed = True
            detail = f"Required workflow '{wf_name}' run {run_id} has failed/cancelled jobs: {', '.join(failed_jobs)}."
            record_block("job_failed", detail)
            wf_status = "failure"
            wf_reason = "job_failed"
        elif pending_jobs:
            any_active = True
            detail = f"Required workflow '{wf_name}' run {run_id} has pending jobs: {', '.join(pending_jobs)}."
            record_block("job_pending", detail)
            wf_status = "running"
            wf_reason = "job_pending"
        elif missing_jobs:
            detail = f"Required workflow '{wf_name}' run {run_id} is missing required jobs: {', '.join(missing_jobs)}."
            record_block("missing_required_jobs", detail)
            wf_status = "missing_jobs"
            wf_reason = "missing_required_jobs"
        elif skipped_jobs:
            detail = f"Required workflow '{wf_name}' run {run_id} has non-SUCCESS jobs: {', '.join(skipped_jobs)}."
            record_block("job_skipped_or_neutral", detail)
            wf_status = "skipped"
            wf_reason = "job_skipped_or_neutral"
        else:
            wf_status = "success"
            wf_reason = "all_required_jobs_succeeded"

        workflow_results.append({
            "workflow": wf_name,
            "path": wf_path,
            "required": True,
            "status": wf_status,
            "reason": wf_reason,
            "run_id": run_id,
            "run_url": run_url,
            "event": latest_run.get("event"),
            "head_sha": latest_run.get("head_sha"),
            "matched_files": matched_files,
            "required_jobs": required_jobs,
            "missing_jobs": missing_jobs,
            "failed_jobs": failed_jobs,
            "skipped_jobs": skipped_jobs,
            "pending_jobs": pending_jobs,
        })

    for item in workflow_results:
        if "run_id" in item:
            item["created_at"] = runs_by_id[item["run_id"]]["created_at"]
    required_workflows_satisfied = all_satisfied
    effective_obs = (
        observation if "workflowRuns" in observation else {**observation, "workflowRuns": raw_runs}
    )
    rollup_provenance_failed = False
    try:
        latest_workflow_checks(effective_obs)
    except (ValueError, TypeError) as exc:
        rollup_provenance_failed = True
        record_block(
            "check_rollup_provenance_incomplete",
            f"PR #{number} check rollup provenance is incomplete: {exc}",
        )

    rollup_status, rollup_url = candidate_ci_status(effective_obs)
    if rollup_status in {"failure", "merge_conflict", "closed"}:
        any_failed = True
        record_block(f"check_rollup_{rollup_status}", f"PR #{number} check rollup reported {rollup_status}.")
        ci_run_url = ci_run_url or rollup_url
    elif rollup_status != "success":
        record_block(
            f"check_rollup_{rollup_status}",
            f"PR #{number} check rollup is {rollup_status} (expected success).",
        )
        ci_run_url = ci_run_url or rollup_url

    if all_satisfied and not first_reason:
        first_reason = "all_required_workflows_succeeded"
        first_detail = f"All required full-CI workflows succeeded for {candidate_sha[:12]}."

    has_unpassable = any(
        item.get("required") and item.get("status") in _UNPASSABLE_COMPLETED_WORKFLOW_STATUSES
        for item in workflow_results
    )

    return {
        "satisfied": all_satisfied,
        "required_workflows_satisfied": required_workflows_satisfied,
        "failed": any_failed,
        "has_active_required_run": any_active,
        "has_unpassable_required_workflow": has_unpassable,
        "lookup_failed": rollup_provenance_failed,
        "workflow_runs_verified": True,
        "rollup_provenance_failed": rollup_provenance_failed,
        "rollup_status": rollup_status,
        "candidate_sha": candidate_sha,
        "pr": number,
        "reason": first_reason,
        "detail": first_detail,
        "ci_run_url": ci_run_url or rollup_url,
        "workflows": workflow_results,
    }


def _is_owned_successor(config: dict[str, Any], repo: str, identity: dict[str, Any], head: str) -> bool:
    """head 須由候選沿第一父提交直系延伸，期間只有本卡提交與同步目標分支的合併。"""
    candidate, task_id = identity["candidate_sha"], identity.get("task_id")
    if not task_id or not re.fullmatch(r"[0-9a-f]{40}", head):
        return False
    pages = gh_json(["api", f"repos/{repo}/compare/{candidate}...{head}?per_page=100", "--paginate", "--slurp"])
    if not isinstance(pages, list) or not pages or not all(isinstance(page, dict) for page in pages):
        return False
    rows: list[Any] = []
    for page in pages:
        if (page.get("status") != "ahead" or page.get("behind_by") != 0
                or any((page.get(key) or {}).get("sha") != candidate for key in ("base_commit", "merge_base_commit"))
                or page.get("total_commits") != pages[0].get("total_commits")
                or not isinstance(page.get("commits"), list)):
            return False
        rows.extend(page["commits"])
    try:
        commits = {row["sha"]: ([parent["sha"] for parent in row["parents"]], row["commit"]["message"]) for row in rows}
        ids = {sha: _TASK_ID_LINE_RE.findall(message) for sha, (_, message) in commits.items()}
    except (KeyError, TypeError):
        return False
    if (not rows or rows[-1]["sha"] != head or not len(commits) == len(rows) == pages[0].get("total_commits")
            or not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
                       for key, (parents, _) in commits.items() for sha in (key, *parents))):
        return False

    # git 預設的同步訊息沒有 Task-ID。其他合併一律要標明本卡，不能只憑「merge」字樣放行。
    default_sync = re.compile(
        r"Merge (?:(?:remote-tracking )?branch '(?:origin/)?{0}'|origin/{0})(?: of \S+)? into '?{1}'?".format(
            re.escape(default_branch(config)), re.escape(identity["candidate_branch"])))
    own: set[str] = set()
    sync_tips: list[str] = []
    sha = head
    while sha != candidate:
        if sha not in commits or sha in own:
            return False
        own.add(sha)
        parents, message = commits[sha]
        is_merge = len(parents) == 2
        if ids[sha] != [task_id] and not (
                is_merge and not ids[sha] and default_sync.fullmatch(message.split("\n", 1)[0].rstrip())):
            return False
        if is_merge:
            sync_tips.append(parents[1])
        elif len(parents) != 1:
            return False
        sha = parents[0]

    # 合併帶入的提交可以屬於別卡，但每個同步點都須已在目標分支的歷史內。
    synced: set[str] = set()
    pending = list(sync_tips)
    while pending:
        sha = pending.pop()
        if sha in commits and sha not in synced:
            synced.add(sha)
            pending.extend(commits[sha][0])
    if own | synced != commits.keys():
        return False
    for tip in sync_tips:
        landed = gh_json(["api", f"repos/{repo}/compare/{tip}...{default_branch(config)}?per_page=1"])
        if (not isinstance(landed, dict) or landed.get("status") not in ("ahead", "identical")
                or landed.get("behind_by") != 0
                or any((landed.get(key) or {}).get("sha") != tip for key in ("base_commit", "merge_base_commit"))):
            return False
    return True


def _candidate_jobs_as_checks(repo: str, run: dict[str, Any], workflow: str) -> list[dict[str, Any]]:
    """把這次執行最新一輪的 REST 工作轉成 rollup 欄位。缺頁、換輪或版本不符時拋錯。"""
    pages = gh_json([
        "api", f"repos/{repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100", "--paginate", "--slurp",
    ])
    if (not isinstance(pages, list) or not pages
            or any(not isinstance(page, dict) or not isinstance(page.get("jobs"), list) for page in pages)):
        raise GitHubBusError(f"GitHub did not return jobs for workflow run {run['id']}")
    jobs = [job for page in pages for job in page["jobs"]]
    if (any(page.get("total_count") != len(jobs) for page in pages)
            or not isinstance(run.get("run_attempt"), int)
            or any(not isinstance(job, dict) or job.get("run_id") != run["id"]
                   or any(job.get(key) != run.get(key) for key in ("head_sha", "run_attempt")) for job in jobs)):
        raise GitHubBusError(f"Incomplete or mismatched jobs for workflow run {run['id']}")
    return [{
        # REST 的 workflow_name 可能是 run-name，工作流身分已由執行的路徑與名稱核對。
        "workflowName": workflow if job.get("workflow_name") == run.get("name") else job.get("workflow_name"),
        "name": job.get("name"),
        "status": str(job.get("status") or "").upper(),
        "conclusion": str(job.get("conclusion") or "").upper(),
        "startedAt": job.get("started_at"),
        "detailsUrl": job.get("html_url"),
    } for job in jobs]


def _superseded_candidate_observation(
    config: dict[str, Any], repo: str, identity: dict[str, Any], observation: dict[str, Any],
) -> dict[str, Any] | None:
    """PR 已推進到同卡後繼提交時，依候選 SHA 重建該版的觀測。

    目前 head 的 rollup、執行與合併狀態都不是舊候選的證據，一律不帶入。
    """
    candidate = identity["candidate_sha"]
    if not _is_owned_successor(config, repo, identity, str(observation.get("headRefOid") or "")):
        return None
    runs = fetch_head_workflow_runs(repo, candidate)
    checks: list[dict[str, Any]] = []
    for spec in full_ci_gate_settings(config)["workflows"]:
        for run in runs:
            if (isinstance(run, dict) and run.get("head_sha") == candidate
                    and _workflow_matches_spec(run, spec) and not _non_full_run(run)):
                checks.extend(_candidate_jobs_as_checks(repo, run, spec["workflow"]))
    # 必要工作流依該版自己的差異判定。compare 最多列 300 檔，達上限就無法確認完整。
    diff = gh_json(["api", f"repos/{repo}/compare/{default_branch(config)}...{candidate}?per_page=1"])
    files = diff.get("files") if isinstance(diff, dict) else None
    if (not isinstance(files, list) or not 0 < len(files) < 300
            or not all(isinstance(row, dict) and row.get("filename") for row in files)):
        return None
    return {
        **{key: observation[key] for key in (
            "url", "state", "isDraft", "isCrossRepository", "baseRefName", "headRefName")},
        "headRefOid": candidate,
        "statusCheckRollup": checks,
        "workflowRuns": runs,
        "changedFiles": [row[key] for row in files for key in ("filename", "previous_filename") if row.get(key)],
    }


def confirmed_candidate_failure(config: dict[str, Any], identity: dict[str, Any]) -> str | None:
    """只讀最新同 PR 完整檢查。一般 rollup 的 failure 也涵蓋取消和逾時，不能據此退修。

    負責人已推送同卡後繼提交時，仍以候選自己的完整檢查為準。
    """
    repo = infer_repo_slug(config, {})
    number = parse_number_from_url(identity["pr_url"])
    if (not repo or not number or identity["pr_url"] != f"https://github.com/{repo}/pull/{number}"
            or not full_ci_gate_settings(config)["enabled"]):
        return None
    observation = candidate_pr_observation(repo, number)
    if not verified_candidate_source(config, identity, observation) or observation.get("mergeCommit"):
        return None
    if observation.get("headRefOid") != identity["candidate_sha"]:
        observation = _superseded_candidate_observation(config, repo, identity, observation)
    if not observation or not observation.get("workflowRuns"):
        return None
    gate = evaluate_full_ci_gate(config, repo, number, identity["candidate_sha"], observation,
                                 candidate_branch=identity["candidate_branch"])
    if gate["lookup_failed"] or not gate["failed"] or gate["rollup_status"] != "failure":
        return None
    checks, runs = latest_workflow_checks(observation)
    if (any(str(run.get("status")).upper() != "COMPLETED" for run in runs)
            or any(job.get("status") != "COMPLETED" or not job.get("conclusion")
                   for job in latest_check_runs(checks, separate_runs=True))):
        return None
    jobs = _latest_checks_by_run_job(checks)
    required = [item for item in gate["workflows"] if item["required"]]
    observed_urls = set()
    failed_url = None
    for item in required:
        if item["status"] not in ("success", "failure"):
            return None
        run_id = item["run_id"]
        url = f"https://github.com/{repo}/actions/runs/{run_id}"
        if item["run_url"] != url or item["event"] != "pull_request":
            return None
        observed_urls.add(url)
        # 工作流、必要工作和原生失敗紀錄要能互相核對。取消與未完整結束均保留原狀。
        if item["status"] == "failure" and item.get("conclusion") != "FAILURE":
            return None
        failures = []
        for name in item["required_jobs"]:
            job = jobs.get((run_id, name), {})
            details = str(job.get("detailsUrl") or "")
            if (job.get("status") != "COMPLETED" or job.get("conclusion") not in ("FAILURE", "SUCCESS")
                    or job.get("workflowName") != item["workflow"]
                    or not re.fullmatch(re.escape(url) + r"/job/[1-9][0-9]*", details)):
                return None
            observed_urls.add(details)
            if job["conclusion"] == "FAILURE":
                failures.append(details)
        if bool(failures) != (item["status"] == "failure"):
            return None
        if failures:
            failed_url = failures[0]
    return failed_url if identity["ci_run_url"] in observed_urls else None


def _add_full_ci_label(repo: str, number: int, label: str) -> None:
    try:
        run_gh(["pr", "edit", str(number), "--repo", repo, "--add-label", label])
    except GitHubBusError as exc:
        match = _MISSING_LABEL_RE.search(str(exc))
        if not match or match.group(1) != label:
            raise
        run_gh([
            "label", "create", label, "--repo", repo,
            "--description", "Trigger full CI gate after review approval",
            "--color", "0e8a16",
        ])
        run_gh(["pr", "edit", str(number), "--repo", repo, "--add-label", label])


def _preserved_trigger_fields(existing: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key in (
        "operation_key",
        "had_stale_label",
        "dispatched_at",
        "unobserved_recovery_attempts",
        "required_workflows",
        "observed_workflows",
        "missing_workflows",
    ):
        if key in existing:
            fields[key] = existing[key]
    return fields


_INVALID_OBSERVATION_GATE_REASONS = frozenset(
    {
        "missing_candidate_sha",
        "pr_not_open",
        "head_sha_mismatch",
        "base_branch_mismatch",
        "merge_conflict",
    }
)


def _full_ci_operation_key(
    config: dict[str, Any], repo: str, number: int, candidate_sha: str
) -> str:
    trigger_cfg = full_ci_gate_settings(config)["trigger"]
    return f"{repo}#pr-{number}:{candidate_sha}:{trigger_cfg['method']}:{trigger_cfg['label']}"


def _extract_observed_required_workflows(gate: dict[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(gate, dict)
        or str(gate.get("reason") or "") in _INVALID_OBSERVATION_GATE_REASONS
        or (gate.get("lookup_failed") and not gate.get("workflow_runs_verified"))
    ):
        return {}
    observed: dict[str, Any] = {}
    for item in gate.get("workflows") or []:
        if not isinstance(item, dict) or not item.get("required"):
            continue
        if item.get("status") == "missing":
            continue
        wf_name = str(item.get("workflow") or "").strip()
        run_id = item.get("run_id")
        if wf_name and run_id is not None:
            observed[wf_name] = run_id
    return observed


def _same_full_ci_operation(
    record: dict[str, Any] | None,
    *,
    repo: str,
    number: int,
    candidate_sha: str,
    operation_key: str,
) -> bool:
    if not isinstance(record, dict) or not record:
        return False
    if record.get("candidate_sha") != candidate_sha:
        return False
    if record.get("pr") is not None and record.get("pr") != number:
        return False
    if record.get("repo") is not None and record.get("repo") != repo:
        return False
    if record.get("operation_key") and record.get("operation_key") != operation_key:
        return False
    return True


def _load_prior_observed_workflows(
    entry: dict[str, Any],
    *,
    repo: str,
    number: int,
    candidate_sha: str,
    operation_key: str,
    required_workflow_set: set[str] | None = None,
) -> dict[str, Any]:
    prior: dict[str, Any] = {}
    sources = (
        ("full_ci_trigger", "observed_workflows"),
        ("full_ci_observed", "workflows"),
    )
    for entry_key, map_key in sources:
        record = entry.get(entry_key)
        if not _same_full_ci_operation(
            record,
            repo=repo,
            number=number,
            candidate_sha=candidate_sha,
            operation_key=operation_key,
        ):
            continue
        wf_map = record.get(map_key)
        if not isinstance(wf_map, dict):
            continue
        for wf_key, wf_run_id in wf_map.items():
            wf_name = str(wf_key or "").strip()
            if not wf_name or wf_run_id is None:
                continue
            if required_workflow_set is not None and wf_name not in required_workflow_set:
                continue
            prior[wf_name] = wf_run_id
    return prior


def _record_full_ci_observed_workflows(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    entry: dict[str, Any],
    *,
    repo: str,
    number: int,
    candidate_sha: str,
    gate: dict[str, Any],
    sync_trigger: bool = True,
) -> bool:
    current_observed = _extract_observed_required_workflows(gate)
    if not current_observed:
        return False
    operation_key = _full_ci_operation_key(config, repo, number, candidate_sha)
    required_items = [
        item for item in (gate.get("workflows") or []) if isinstance(item, dict) and item.get("required")
    ]
    required_names = [
        str(item.get("workflow") or "").strip()
        for item in required_items
        if str(item.get("workflow") or "").strip()
    ]
    required_set = set(required_names)
    prior_observed = _load_prior_observed_workflows(
        entry,
        repo=repo,
        number=number,
        candidate_sha=candidate_sha,
        operation_key=operation_key,
        required_workflow_set=required_set or None,
    )
    merged_observed = {**prior_observed, **current_observed}
    changed = False
    existing_obs = entry.get("full_ci_observed")
    same_obs = _same_full_ci_operation(
        existing_obs,
        repo=repo,
        number=number,
        candidate_sha=candidate_sha,
        operation_key=operation_key,
    )
    created = dict(existing_obs.get("created_at") or {}) if same_obs else {}
    created.update({item["workflow"]: item["created_at"] for item in required_items if item.get("created_at")})
    if (not same_obs or existing_obs.get("workflows") != merged_observed
            or existing_obs.get("created_at") != created):
        entry["full_ci_observed"] = {
            "repo": repo,
            "pr": number,
            "candidate_sha": candidate_sha,
            "operation_key": operation_key,
            "workflows": merged_observed,
            "created_at": created,
            "updated_at": _iso_now_dt().isoformat().replace("+00:00", "Z"),
        }
        changed = True
    if sync_trigger:
        existing_trigger = entry.get("full_ci_trigger")
        if _same_full_ci_operation(
            existing_trigger,
            repo=repo,
            number=number,
            candidate_sha=candidate_sha,
            operation_key=operation_key,
        ) and str(existing_trigger.get("state") or "") in {
            "triggered",
            "dispatching",
            "unknown",
            "removing_stale_label",
        }:
            missing_names = [
                str(item.get("workflow") or "").strip()
                for item in required_items
                if item.get("status") == "missing" and str(item.get("workflow") or "").strip()
            ]
            if (
                existing_trigger.get("observed_workflows") != merged_observed
                or (required_names and existing_trigger.get("required_workflows") != required_names)
                or existing_trigger.get("missing_workflows") != missing_names
            ):
                entry["full_ci_trigger"] = {
                    **existing_trigger,
                    "required_workflows": required_names,
                    "observed_workflows": merged_observed,
                    "missing_workflows": missing_names,
                }
                changed = True
    if changed:
        _persist_bus_state_if_configured(config, bus_state)
    return changed


def _record_full_ci_trigger_retry(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    entry: dict[str, Any],
    task_id: str,
    number: int,
    candidate_sha: str,
    *,
    method: str,
    label: str,
    error: str,
    backoff_schedule: list[int],
    state: str = "retry_pending",
    outcome: str = "failed",
    operation_key: str = "",
    extra_fields: dict[str, Any] | None = None,
    increment_attempts: bool = True,
) -> None:
    previous = entry.get("full_ci_trigger") or {}
    same_sha = (
        previous.get("candidate_sha") == candidate_sha
        and (previous.get("pr") is None or previous.get("pr") == number)
        and (
            not operation_key
            or not previous.get("operation_key")
            or previous.get("operation_key") == operation_key
        )
    )
    prev_attempts = int(previous.get("attempts") or 0) if same_sha else 0
    attempts = (prev_attempts + 1) if increment_attempts else max(1, prev_attempts)
    schedule = [max(1, int(v)) for v in (backoff_schedule or [30, 60, 120, 300])]
    delay = schedule[min(max(attempts - 1, 0), len(schedule) - 1)]
    now = _iso_now_dt()
    payload: dict[str, Any] = {
        **(extra_fields or {}),
        "candidate_sha": candidate_sha,
        "pr": number,
        "method": method,
        "label": label,
        "state": state,
        "attempts": attempts,
        "last_attempt_at": now.isoformat().replace("+00:00", "Z"),
        "next_retry_at": (now + timedelta(seconds=delay)).isoformat().replace("+00:00", "Z"),
        "last_error": trim_text(error, 400),
    }
    if operation_key:
        payload["operation_key"] = operation_key
    entry["full_ci_trigger"] = payload
    write_activity_log(
        config,
        {
            "type": "candidate_full_ci_trigger_failed",
            "task_id": task_id,
            "candidate_sha": candidate_sha,
            "github_pr": number,
            "attempt": attempts,
            "state": state,
            "outcome": outcome,
            "operation_key": payload.get("operation_key", ""),
            "retry_after_seconds": delay,
            "message": trim_text(
                f"Full-CI trigger attempt {attempts} ({state}/{outcome}) for {candidate_sha[:12]}: {error}",
                600,
            ),
        },
    )
    _persist_bus_state_if_configured(config, bus_state)


def _candidate_full_ci_gate(
    config: dict[str, Any], entry: dict[str, Any], repo: str, number: int, task: dict[str, Any],
    observation: dict[str, Any],
) -> dict[str, Any]:
    """同步各入口共用同一排序，已觀測的新執行暫時漏列時不能退回較舊結果。"""
    sha = task["candidate_sha"]
    gate = evaluate_full_ci_gate(config, repo, number, sha, observation,
                                 candidate_branch=str(task.get("candidate_branch") or ""))
    prior = entry.get("full_ci_observed")
    if not _same_full_ci_operation(prior, repo=repo, number=number, candidate_sha=sha,
                                   operation_key=_full_ci_operation_key(config, repo, number, sha)):
        return gate
    for item in gate["workflows"]:
        name = item["workflow"]
        known = (prior.get("workflows") or {}).get(name)
        created = _parse_iso((prior.get("created_at") or {}).get(name))
        if not created or not isinstance(known, int) or not item.get("created_at"):
            continue
        if (_parse_iso(item["created_at"]), item["run_id"]) < (created, known):
            gate.update(satisfied=False, failed=False, lookup_failed=True, workflow_runs_verified=False,
                        reason="newer_workflow_not_visible",
                        detail=f"Missing previously observed '{name}' run {known}. Waiting for current evidence.")
            break
    return gate


def _current_approval(task: dict[str, Any], repo: str, number: int) -> bool:
    """看板已核准的原交接，包含可被 start 撤銷的世代。"""
    identity = {key: task.get(key) for key in HANDOFF_KEYS}
    return (
        all(isinstance(value, str) and value.strip() for value in identity.values())
        and task.get("candidate_review_handoff") == identity
        and identity["owner"].casefold() != identity["reviewer"].casefold()
        and task.get("status") == "integrating" and task.get("mutates_canonical") is not False
        and not task.get("merge_sha") and not task.get("candidate_ci_repair")
        and task.get("pr_url") == f"https://github.com/{repo}/pull/{number}"
        and task.get("ci_sha") == task.get("reviewed_sha") == identity["candidate_sha"]
    )


def _verified_pr_run(
    repo: str, number: int, observation: dict[str, Any], item: dict[str, Any], run: dict[str, Any], kind: str,
) -> bool:
    """將 Actions run 與同庫 PR、工作流和完整動態名稱一起核對。"""
    title = f"{kind} {observation['headRefOid']}"
    prs = run.get("pull_requests")
    if not isinstance(prs, list):
        return False
    matching = [pr for pr in prs if isinstance(pr, dict) and pr.get("number") == number]
    if len(matching) != 1:
        return False
    pr = matching[0]
    head = pr.get("head", {})
    if (not isinstance(head, dict) or head.get("sha", run.get("head_sha")) != observation.get("headRefOid")
            or head.get("ref", run.get("head_branch")) != observation.get("headRefName")):
        return False
    return (
        type(run.get("workflow_id")) is int and run["workflow_id"] > 0
        and run.get("path") == item["path"] and run.get("event") == "pull_request"
        and run.get("head_branch") == observation.get("headRefName") and run.get("head_sha") == observation["headRefOid"]
        and run.get("name") in (item["workflow"], title) and run.get("display_title") == title
        and run.get("html_url") == f"https://github.com/{repo}/actions/runs/{run['id']}"
        and all(key not in run or isinstance(run[key], dict) and run[key].get("full_name") == repo
                for key in ("repository", "head_repository"))
        and isinstance(pr.get("base"), dict) and pr["base"].get("ref") == observation["baseRefName"]
    )


def _verified_full_jobs(
    repo: str, number: int, observation: dict[str, Any], item: dict[str, Any], run: dict[str, Any],
) -> datetime | None:
    """完整閘門已判定成功，再核對每項實際來源與最後完成時間。"""
    if not _verified_pr_run(repo, number, observation, item, run, "pr-full"):
        return None
    checks = _latest_checks_by_run_job(observation["statusCheckRollup"])
    created = completed = _parse_iso(run["created_at"])
    for name in item["required_jobs"]:
        check = checks[(run["id"], name)]
        started, finished = _parse_iso(check.get("startedAt")), _parse_iso(check.get("completedAt"))
        if (check.get("__typename") != "CheckRun" or check.get("workflowName") != item["workflow"]
                or not check["detailsUrl"].startswith(run["html_url"] + "/job/")
                or not started or not finished or not created <= started <= finished):
            return None
        completed = max(completed, finished)
    return completed


def _shadow_recovery_proof(
    config: dict[str, Any], repo: str, number: int, task: dict[str, Any],
    observation: dict[str, Any], gate: dict[str, Any],
) -> dict[str, Any] | None:
    """只在本輪完整成功、保護仍受阻且唯一缺口為較晚的略過標籤時允許一次恢復。"""
    if (not gate["satisfied"] or not verified_candidate_source(config, task, observation)
            or observation.get("mergeStateStatus") != "BLOCKED" or observation.get("autoMergeRequest", True) is not None
            or not _current_approval(task, repo, number)):
        return None
    gaps = evaluate_merge_readiness(repo, number, observation).get("shadowed_checks")
    if not gaps:
        return None
    runs = {run["id"]: run for run in observation["workflowRuns"]}
    required = {item["run_id"]: item for item in gate["workflows"] if item["required"]}
    shadows = []
    for gap in gaps:
        item = required.get(gap["source_run_id"])
        newer = runs[gap["newer_run_id"]]
        if (not item or gap["context"] not in item["required_jobs"]
                or newer["workflow_id"] != runs[item["run_id"]]["workflow_id"]
                or not _verified_pr_run(repo, number, observation, item, newer, "pr-label-only")
                or newer.get("status") != "completed" or newer.get("conclusion") != "skipped"):
            return None
        skipped = [check for check in observation["statusCheckRollup"]
                   if isinstance(check, dict) and action_run_id(check) == newer["id"]]
        if not skipped or not all(
            check.get("__typename") == "CheckRun" and check.get("workflowName") == item["workflow"]
            and check.get("name") and check["name"] != gap["context"]
            and check.get("status") == "COMPLETED" and check.get("conclusion") == "SKIPPED"
            and check["detailsUrl"].startswith(newer["html_url"] + "/job/") for check in skipped
        ):
            return None
        shadows.append(_parse_iso(newer["created_at"]))
    first_shadow = min(shadows)
    baseline = {}
    for run_id, item in required.items():
        run = runs[run_id]
        completed = _verified_full_jobs(repo, number, observation, item, run)
        if not completed or completed >= first_shadow:
            return None
        baseline[item["workflow"]] = {"path": item["path"], "workflow_id": run["workflow_id"], "run_id": run_id}
    # 不能讓較晚的略過掩蓋另一個尚未產生 CheckRun 的在途或失敗執行。
    for run in runs.values():
        created = _parse_iso(run.get("created_at"))
        if (not created or run.get("status") != "completed"
                or (created >= first_shadow and run.get("conclusion") not in {"success", "skipped"})):
            return None
    # 查詢 GitHub 期間 owner 可能已撤銷或重交同一 SHA。每次寫入前均重讀看板。
    latest = next((row for row in load_status(config).get("tasks", []) if row.get("id") == task["id"]), {})
    if (not _current_approval(latest, repo, number)
            or latest["candidate_review_handoff"] != task["candidate_review_handoff"]):
        return None
    return {"handoff": task["candidate_review_handoff"], "checks": gaps, "baseline": baseline,
            "after": max(shadows).isoformat()}


def _shadow_trigger(entry: dict[str, Any], repo: str, number: int, sha: str) -> dict[str, Any] | None:
    trigger = entry.get("full_ci_trigger") or {}
    if (trigger.get("recovery") and trigger.get("repo") == repo and trigger.get("pr") == number
            and trigger.get("candidate_sha") == sha):
        return trigger
    return None


def _require_replacement_runs(
    config: dict[str, Any], entry: dict[str, Any], repo: str, number: int, task: dict[str, Any],
    observation: dict[str, Any], gate: dict[str, Any],
) -> None:
    """恢復後舊綠燈不得證明新執行。收據可用於去重，合併仍須本輪逐項查得。"""
    trigger = _shadow_trigger(entry, repo, number, task["candidate_sha"])
    if not trigger or gate["lookup_failed"]:
        return
    recovery = trigger["recovery"]
    baseline = recovery["baseline"]
    runs = {run["id"]: run for run in observation.get("workflowRuns") or [] if isinstance(run, dict) and "id" in run}
    observed = trigger.setdefault("observed_workflows", {})
    current = {}
    for item in gate["workflows"]:
        name = item["workflow"]
        run = runs.get(item.get("run_id"))
        old = baseline.get(name)
        if (not item["required"] or not run or not old or item["path"] != old["path"]
                or run.get("workflow_id") != old["workflow_id"] or run["id"] == old["run_id"]
                or _parse_iso(item["created_at"]) <= _parse_iso(recovery["after"])
                or not _verified_pr_run(repo, number, observation, item, run, "pr-full")
                or (gate["satisfied"] and not _verified_full_jobs(repo, number, observation, item, run))):
            continue
        current[name] = run["id"]
    observed.update(current)
    missing = sorted(baseline.keys() - current.keys())
    trigger["missing_workflows"] = missing
    deadline = _parse_iso(trigger.get("run_wait_deadline"))
    if missing and trigger["state"] == "triggered" and deadline and _iso_now_dt() >= deadline:
        trigger.update(state="unobserved_timeout", timed_out_at=utc_now(),
                       last_error=f"Missing replacement workflows: {missing}. Reconcile only, no label retry.")
        write_activity_log(config, {
            "type": "candidate_full_ci_trigger_unobserved", "task_id": task["id"], "github_pr": number,
            "candidate_sha": task["candidate_sha"], "operation_key": trigger["operation_key"],
            "missing_workflows": missing, "message": trigger["last_error"],
        })
    if not missing and trigger["state"] != "run_observed":
        trigger.update(state="run_observed", run_observed_at=utc_now(), reconciled_from=trigger["state"], last_error=None)
        write_activity_log(config, {
            "type": "candidate_full_ci_run_observed", "task_id": task["id"], "github_pr": number,
            "candidate_sha": task["candidate_sha"], "operation_key": trigger["operation_key"],
            "observed_workflows": current,
        })
    if gate["satisfied"] and (
        missing or not (_current_approval(task, repo, number) or _cancelled_full_ci_retry(task, entry))
        or not verified_candidate_source(config, task, observation)
    ):
        gate.update(satisfied=False, reason="required_check_recovery_pending",
                    detail=f"Waiting for full CI after {recovery['after']} on the approved PR. Missing: {missing}.")


def trigger_candidate_full_ci(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    status: dict[str, Any],
    repo: str,
) -> bool:
    """Trigger full CI at most once per approved candidate SHA with durable intent recovery."""
    gate_cfg = full_ci_gate_settings(config)
    trigger_cfg = gate_cfg["trigger"]
    if not gate_cfg["enabled"] or not trigger_cfg["enabled"]:
        return False
    method = trigger_cfg["method"]
    label = trigger_cfg["label"]
    backoff_schedule = trigger_cfg["retry_backoff_seconds"]
    run_appearance_timeout = int(trigger_cfg["run_appearance_timeout_seconds"])
    max_unobserved_retries = int(trigger_cfg["max_unobserved_retries"])
    changed = False
    for task in status.get("tasks", []):
        if task.get("status") != "integrating":
            continue
        if task.get("mutates_canonical") is False or task.get("merge_sha"):
            continue
        candidate_sha = str(task.get("candidate_sha") or "").strip()
        if not candidate_sha or candidate_sha == "not_applicable":
            continue
        if task.get("reviewed_sha") != candidate_sha:
            continue
        number = candidate_pr_for_task(config, bus_state, repo, task)
        if not number:
            continue
        task_id = str(task.get("id") or "")
        entry = task_bus_entry(bus_state, task_id)
        existing = entry.get("full_ci_trigger") or {}
        operation_key = _full_ci_operation_key(config, repo, number, candidate_sha)
        same_operation = _same_full_ci_operation(
            existing,
            repo=repo,
            number=number,
            candidate_sha=candidate_sha,
            operation_key=operation_key,
        )
        same_sha = same_operation
        existing_state = str(existing.get("state") or "") if same_operation else ""
        recovery_fields = {}
        previous = _shadow_trigger(entry, repo, number, candidate_sha)
        if previous and previous["state"] != "removing_stale_label":
            # 此操作只送一次。即使逾時後標籤已不在，也不能假設先前的 add 沒有生效。
            if previous["state"] in {"dispatching", "unknown"}:
                try:
                    present = previous["label"] in fetch_pr_labels(repo, number)
                except GitHubBusError as exc:
                    _record_sync_failure(exc)
                    continue
                if present:
                    started = _parse_iso(previous["dispatched_at"])
                    previous.update(state="triggered", reconciled_from=previous["state"], last_error=None,
                                    triggered_at=previous["dispatched_at"],
                                    run_wait_deadline=(started + timedelta(seconds=run_appearance_timeout)).isoformat())
                    write_activity_log(config, {
                        "type": "candidate_full_ci_trigger_reconciled", "task_id": task_id, "github_pr": number,
                        "candidate_sha": candidate_sha, "operation_key": previous["operation_key"],
                        "reconciled_from": previous["reconciled_from"],
                    })
                    _persist_bus_state_if_configured(config, bus_state)
                    changed = True
            continue
        # 合併判讀在觸發之後。上輪診斷只提示重查，不能當成送出依據。
        recheck = previous is not None or existing_state in _FULL_CI_GATE_TERMINAL_TRIGGER_STATES
        if recheck:
            if (not (entry.get("merge_readiness") or {}).get("shadowed_checks")
                    or not (config.get("github_bus", {}).get("auto_merge") or {}).get("enabled")
                    or not (config.get("paths") or {}).get("github_bus_state")
                    or not (config.get("paths") or {}).get("status_file")
                    or method != "label" or label != "ci-full" or not _current_approval(task, repo, number)
                    or (not previous and task.get("ci_status") != "success")):
                continue
            try:
                recovery_labels = fetch_pr_labels(repo, number)
            except GitHubBusError as exc:
                _record_sync_failure(exc)
                continue
            if previous and label in recovery_labels:
                # 移除回執不明，仍見原標籤時不得再移除一次。
                continue
        if existing_state in {"retry_pending", "unknown", "removing_stale_label"}:
            next_retry_at = _parse_iso(existing.get("next_retry_at"))
            if next_retry_at and _iso_now_dt() < next_retry_at:
                continue

        try:
            observation = candidate_pr_observation(repo, number)
        except GitHubBusError as exc:
            _record_sync_failure(exc)
            if recheck:
                continue
            if existing_state in {"triggered", "dispatching"}:
                continue
            if existing_state in {"unknown", "removing_stale_label"}:
                _record_full_ci_trigger_retry(
                    config, bus_state, entry, task_id, number, candidate_sha,
                    method=method, label=label, error=str(exc), backoff_schedule=backoff_schedule,
                    state=existing_state, outcome="unknown", operation_key=operation_key,
                    extra_fields=_preserved_trigger_fields(existing), increment_attempts=False,
                )
            else:
                _record_full_ci_trigger_retry(
                    config, bus_state, entry, task_id, number, candidate_sha,
                    method=method, label=label, error=str(exc), backoff_schedule=backoff_schedule,
                    state="retry_pending", outcome="failed", operation_key=operation_key,
                )
            changed = True
            continue

        if str(observation.get("state") or "").upper() != "OPEN":
            continue
        if str(observation.get("headRefOid") or "") != candidate_sha:
            continue

        gate = _candidate_full_ci_gate(config, entry, repo, number, task, observation)
        entry["full_ci_gate"] = gate
        _log_full_ci_gate_evaluation(config, entry, task_id, number, gate)

        expected_base = str(default_branch(config) or "").strip()
        if (
            not expected_base
            or str(observation.get("baseRefName") or "").strip() != expected_base
            or gate.get("reason") in {"base_branch_mismatch", "pr_not_open", "head_sha_mismatch", "merge_conflict"}
        ):
            continue

        if gate["lookup_failed"] and not gate.get("workflow_runs_verified"):
            if recheck:
                continue
            if existing_state in {"triggered", "dispatching"}:
                continue
            if existing_state in {"unknown", "removing_stale_label"}:
                _record_full_ci_trigger_retry(
                    config, bus_state, entry, task_id, number, candidate_sha,
                    method=method, label=label, error=gate["detail"], backoff_schedule=backoff_schedule,
                    state=existing_state, outcome="unknown", operation_key=operation_key,
                    extra_fields=_preserved_trigger_fields(existing), increment_attempts=False,
                )
            else:
                _record_full_ci_trigger_retry(
                    config, bus_state, entry, task_id, number, candidate_sha,
                    method=method, label=label, error=gate["detail"], backoff_schedule=backoff_schedule,
                    state="retry_pending", outcome="failed", operation_key=operation_key,
                )
            changed = True
            continue

        required_items = [item for item in (gate.get("workflows") or []) if item.get("required")]
        required_workflow_names = [str(item.get("workflow") or "") for item in required_items]
        required_workflow_set = set(required_workflow_names)
        current_observed_workflows = _extract_observed_required_workflows(gate)
        prior_observed_workflows = _load_prior_observed_workflows(
            entry,
            repo=repo,
            number=number,
            candidate_sha=candidate_sha,
            operation_key=operation_key,
            required_workflow_set=required_workflow_set,
        )
        merged_observed_workflows = {
            **prior_observed_workflows,
            **current_observed_workflows,
        }
        if current_observed_workflows:
            obs_changed = _record_full_ci_observed_workflows(
                config,
                bus_state,
                entry,
                repo=repo,
                number=number,
                candidate_sha=candidate_sha,
                gate=gate,
                sync_trigger=False,
            )
            changed = changed or obs_changed
        missing_workflows = [
            str(item.get("workflow") or "")
            for item in required_items
            if item.get("status") == "missing"
        ]
        all_required_observed = not missing_workflows

        if recheck:
            proof = _shadow_recovery_proof(config, repo, number, task, observation, gate)
            if not proof or (previous and previous["recovery"] != proof):
                continue
            recovery_fields = {"repo": repo, "recovery": proof}
            operation_key += ":shadow:" + _digest(proof)
            existing_state = "removing_stale_label" if previous else ""
            same_sha = False
            merged_observed_workflows = {}
            missing_workflows = required_workflow_names
        elif gate["satisfied"] or all_required_observed or gate["failed"]:
            if gate["satisfied"] and existing_state not in {
                "triggered",
                "dispatching",
                "unknown",
                "removing_stale_label",
            }:
                entry["full_ci_trigger"] = {
                    "operation_key": operation_key,
                    "candidate_sha": candidate_sha,
                    "pr": number,
                    "method": "existing",
                    "label": label,
                    "state": "reused_existing",
                    "required_workflows": required_workflow_names,
                    "observed_workflows": merged_observed_workflows,
                    "missing_workflows": [],
                    "triggered_at": _iso_now_dt().isoformat().replace("+00:00", "Z"),
                    "attempts": int(existing.get("attempts") or 0) if same_sha else 0,
                    "last_error": None,
                }
                write_activity_log(
                    config,
                    {
                        "type": "candidate_full_ci_reused",
                        "task_id": task_id,
                        "candidate_sha": candidate_sha,
                        "github_pr": number,
                        "operation_key": operation_key,
                        "required_workflows": required_workflow_names,
                        "observed_workflows": merged_observed_workflows,
                        "message": f"Reused existing passing full-CI results for approved candidate {candidate_sha[:12]}.",
                    },
                )
                _persist_bus_state_if_configured(config, bus_state)
                changed = True
                continue
            if all_required_observed:
                now_iso = _iso_now_dt().isoformat().replace("+00:00", "Z")
                from_existing = existing_state not in {
                    "triggered",
                    "dispatching",
                    "unknown",
                    "removing_stale_label",
                }
                trigger_payload: dict[str, Any] = {
                    **({} if from_existing else _preserved_trigger_fields(existing)),
                    "operation_key": operation_key,
                    "candidate_sha": candidate_sha,
                    "pr": number,
                    "method": "existing" if from_existing else method,
                    "label": label,
                    "state": "run_observed",
                    "required_workflows": required_workflow_names,
                    "observed_workflows": merged_observed_workflows,
                    "missing_workflows": [],
                    "triggered_at": (
                        now_iso
                        if from_existing
                        else (existing.get("triggered_at") or existing.get("dispatched_at") or now_iso)
                    ),
                    "run_observed_at": now_iso,
                    "attempts": (
                        (int(existing.get("attempts") or 0) if same_sha else 0)
                        if from_existing
                        else max(1, int(existing.get("attempts") or 1))
                    ),
                    "unobserved_recovery_attempts": (
                        int(existing.get("unobserved_recovery_attempts") or 0) if same_sha else 0
                    ),
                    "last_error": None,
                }
                if from_existing:
                    trigger_payload["reconciled_from"] = (
                        "existing_running" if gate.get("has_active_required_run") else "existing_observed"
                    )
                entry["full_ci_trigger"] = trigger_payload
                write_activity_log(
                    config,
                    {
                        "type": "candidate_full_ci_run_observed",
                        "task_id": task_id,
                        "candidate_sha": candidate_sha,
                        "github_pr": number,
                        "operation_key": operation_key,
                        "required_workflows": required_workflow_names,
                        "observed_workflows": merged_observed_workflows,
                        "message": f"Observed all required full-CI runs for approved candidate {candidate_sha[:12]}.",
                    },
                )
                _persist_bus_state_if_configured(config, bus_state)
                changed = True
            continue

        if merged_observed_workflows:
            now_dt = _iso_now_dt()
            now_iso = now_dt.isoformat().replace("+00:00", "Z")
            if existing_state in {"dispatching", "unknown", "removing_stale_label"}:
                triggered_at = existing.get("triggered_at") or existing.get("dispatched_at") or now_iso
                triggered_dt = _parse_iso(triggered_at) or now_dt
                attempts = max(1, int(existing.get("attempts") or 1))
                unobserved_retries = int(existing.get("unobserved_recovery_attempts") or 0)
                entry["full_ci_trigger"] = {
                    **_preserved_trigger_fields(existing),
                    "operation_key": operation_key,
                    "candidate_sha": candidate_sha,
                    "pr": number,
                    "method": method,
                    "label": label,
                    "state": "triggered",
                    "reconciled_from": existing_state,
                    "required_workflows": required_workflow_names,
                    "observed_workflows": merged_observed_workflows,
                    "missing_workflows": missing_workflows,
                    "triggered_at": triggered_at,
                    "run_wait_deadline": (
                        triggered_dt + timedelta(seconds=run_appearance_timeout)
                    ).isoformat().replace("+00:00", "Z"),
                    "attempts": attempts,
                    "unobserved_recovery_attempts": unobserved_retries,
                    "last_error": None,
                }
                write_activity_log(
                    config,
                    {
                        "type": "candidate_full_ci_trigger_reconciled",
                        "task_id": task_id,
                        "candidate_sha": candidate_sha,
                        "github_pr": number,
                        "label": label,
                        "operation_key": operation_key,
                        "reconciled_from": existing_state,
                        "attempt": attempts,
                        "required_workflows": required_workflow_names,
                        "observed_workflows": merged_observed_workflows,
                        "missing_workflows": missing_workflows,
                        "message": (
                            f"Reconciled full-CI trigger from '{existing_state}' for {candidate_sha[:12]}: "
                            f"observed {sorted(merged_observed_workflows)}, still waiting for {missing_workflows}."
                        ),
                    },
                )
                _persist_bus_state_if_configured(config, bus_state)
                changed = True
                continue
            if existing_state in {"", "retry_pending"}:
                entry["full_ci_trigger"] = {
                    "operation_key": operation_key,
                    "candidate_sha": candidate_sha,
                    "pr": number,
                    "method": method,
                    "label": label,
                    "state": "triggered",
                    "reconciled_from": "existing_partial",
                    "required_workflows": required_workflow_names,
                    "observed_workflows": merged_observed_workflows,
                    "missing_workflows": missing_workflows,
                    "triggered_at": now_iso,
                    "run_wait_deadline": (
                        now_dt + timedelta(seconds=run_appearance_timeout)
                    ).isoformat().replace("+00:00", "Z"),
                    "attempts": 0,
                    "unobserved_recovery_attempts": 0,
                    "last_error": None,
                }
                write_activity_log(
                    config,
                    {
                        "type": "candidate_full_ci_partial_run_observed",
                        "task_id": task_id,
                        "candidate_sha": candidate_sha,
                        "github_pr": number,
                        "operation_key": operation_key,
                        "required_workflows": required_workflow_names,
                        "observed_workflows": merged_observed_workflows,
                        "missing_workflows": missing_workflows,
                        "message": (
                            f"Observed partial full-CI run(s) for {candidate_sha[:12]}: "
                            f"observed {sorted(merged_observed_workflows)}, waiting for {missing_workflows}."
                        ),
                    },
                )
                _persist_bus_state_if_configured(config, bus_state)
                changed = True
                continue
            if existing_state == "triggered":
                deadline = _parse_iso(existing.get("run_wait_deadline"))
                if deadline is None:
                    triggered_dt = _parse_iso(existing.get("triggered_at"))
                    if triggered_dt is not None:
                        deadline = triggered_dt + timedelta(seconds=run_appearance_timeout)
                if (deadline is not None and now_dt < deadline) or gate["lookup_failed"]:
                    if (
                        existing.get("observed_workflows") != merged_observed_workflows
                        or existing.get("missing_workflows") != missing_workflows
                        or existing.get("required_workflows") != required_workflow_names
                    ):
                        entry["full_ci_trigger"] = {
                            **existing,
                            "required_workflows": required_workflow_names,
                            "observed_workflows": merged_observed_workflows,
                            "missing_workflows": missing_workflows,
                        }
                        write_activity_log(
                            config,
                            {
                                "type": "candidate_full_ci_partial_run_observed",
                                "task_id": task_id,
                                "candidate_sha": candidate_sha,
                                "github_pr": number,
                                "operation_key": operation_key,
                                "required_workflows": required_workflow_names,
                                "observed_workflows": merged_observed_workflows,
                                "missing_workflows": missing_workflows,
                                "message": (
                                    f"Updated partial full-CI observation for {candidate_sha[:12]}: "
                                    f"observed {sorted(merged_observed_workflows)}, waiting for {missing_workflows}."
                                ),
                            },
                        )
                        _persist_bus_state_if_configured(config, bus_state)
                        changed = True
                    continue
                try:
                    current_labels = fetch_pr_labels(repo, number)
                except GitHubBusError as exc:
                    _record_sync_failure(exc)
                    continue
                label_present = label in current_labels
                unobserved_retries = int(existing.get("unobserved_recovery_attempts") or 0)
                attempts = int(existing.get("attempts") or 0)
                write_activity_log(
                    config,
                    {
                        "type": "candidate_full_ci_run_missing",
                        "task_id": task_id,
                        "candidate_sha": candidate_sha,
                        "github_pr": number,
                        "operation_key": operation_key,
                        "label_present": label_present,
                        "partial_observation": True,
                        "required_workflows": required_workflow_names,
                        "observed_workflows": merged_observed_workflows,
                        "currently_observed_workflows": current_observed_workflows,
                        "missing_workflows": missing_workflows,
                        "attempts": attempts,
                        "unobserved_recovery_attempts": unobserved_retries,
                        "timeout_seconds": run_appearance_timeout,
                        "message": (
                            f"Required full-CI workflow(s) {missing_workflows} still missing for "
                            f"{candidate_sha[:12]} after {run_appearance_timeout}s "
                            f"(observed={sorted(merged_observed_workflows)}, "
                            f"currently_observed={sorted(current_observed_workflows)}, "
                            f"label_present={label_present})."
                        ),
                    },
                )
                error = (
                    f"Required full-CI workflow(s) {missing_workflows} did not appear for "
                    f"{candidate_sha[:12]} after {run_appearance_timeout}s while "
                    f"{sorted(merged_observed_workflows)} were already observed "
                    f"(label_present={label_present}); skipped label re-trigger to avoid "
                    "re-running already-started workflows."
                )
                entry["full_ci_trigger"] = {
                    **_preserved_trigger_fields(existing),
                    "operation_key": operation_key,
                    "candidate_sha": candidate_sha,
                    "pr": number,
                    "method": method,
                    "label": label,
                    "state": "unobserved_timeout",
                    "required_workflows": required_workflow_names,
                    "observed_workflows": merged_observed_workflows,
                    "currently_observed_workflows": current_observed_workflows,
                    "missing_workflows": missing_workflows,
                    "partial_timeout": True,
                    "recovery_skipped_reason": "already_started_workflows_present",
                    "triggered_at": existing.get("triggered_at"),
                    "timed_out_at": now_iso,
                    "label_present": label_present,
                    "attempts": attempts,
                    "unobserved_recovery_attempts": unobserved_retries,
                    "last_error": trim_text(error, 400),
                }
                write_activity_log(
                    config,
                    {
                        "type": "candidate_full_ci_trigger_unobserved",
                        "task_id": task_id,
                        "candidate_sha": candidate_sha,
                        "github_pr": number,
                        "operation_key": operation_key,
                        "label_present": label_present,
                        "partial_timeout": True,
                        "recovery_skipped_reason": "already_started_workflows_present",
                        "required_workflows": required_workflow_names,
                        "observed_workflows": merged_observed_workflows,
                        "currently_observed_workflows": current_observed_workflows,
                        "missing_workflows": missing_workflows,
                        "attempts": attempts,
                        "unobserved_recovery_attempts": unobserved_retries,
                        "message": trim_text(error, 600),
                    },
                )
                _persist_bus_state_if_configured(config, bus_state)
                changed = True
                continue
            continue

        if gate["lookup_failed"]:
            if existing_state in {"triggered", "dispatching"}:
                continue
            if existing_state in {"unknown", "removing_stale_label"}:
                _record_full_ci_trigger_retry(
                    config, bus_state, entry, task_id, number, candidate_sha,
                    method=method, label=label, error=gate["detail"], backoff_schedule=backoff_schedule,
                    state=existing_state, outcome="unknown", operation_key=operation_key,
                    extra_fields=_preserved_trigger_fields(existing), increment_attempts=False,
                )
            else:
                _record_full_ci_trigger_retry(
                    config, bus_state, entry, task_id, number, candidate_sha,
                    method=method, label=label, error=gate["detail"], backoff_schedule=backoff_schedule,
                    state="retry_pending", outcome="failed", operation_key=operation_key,
                )
            changed = True
            continue

        if method != "label":
            _record_full_ci_trigger_retry(
                config, bus_state, entry, task_id, number, candidate_sha,
                method=method, label=label,
                error=f"Unsupported full_ci_gate trigger method: {method}",
                backoff_schedule=backoff_schedule,
                state="retry_pending", outcome="failed", operation_key=operation_key,
            )
            changed = True
            continue

        labels_fetched = recheck
        current_labels: list[str] = recovery_labels if recheck else []
        had_stale_label = False
        unobserved_retries = int(existing.get("unobserved_recovery_attempts") or 0) if same_sha else 0
        next_attempts = (int(existing.get("attempts") or 0) + 1) if same_sha else 1
        skip_stale_removal = False

        if existing_state == "triggered":
            deadline = _parse_iso(existing.get("run_wait_deadline"))
            if deadline is None:
                triggered_dt = _parse_iso(existing.get("triggered_at"))
                if triggered_dt is not None:
                    deadline = triggered_dt + timedelta(seconds=run_appearance_timeout)
            if deadline is not None and _iso_now_dt() < deadline:
                continue
            try:
                current_labels = fetch_pr_labels(repo, number)
            except GitHubBusError as exc:
                _record_sync_failure(exc)
                continue
            labels_fetched = True
            label_present = label in current_labels
            write_activity_log(
                config,
                {
                    "type": "candidate_full_ci_run_missing",
                    "task_id": task_id,
                    "candidate_sha": candidate_sha,
                    "github_pr": number,
                    "operation_key": operation_key,
                    "label_present": label_present,
                    "attempts": int(existing.get("attempts") or 1),
                    "unobserved_recovery_attempts": unobserved_retries,
                    "timeout_seconds": run_appearance_timeout,
                    "message": (
                        f"Full-CI run still not observed for {candidate_sha[:12]} after "
                        f"{run_appearance_timeout}s (label_present={label_present})."
                    ),
                },
            )
            if unobserved_retries >= max_unobserved_retries:
                now_iso = _iso_now_dt().isoformat().replace("+00:00", "Z")
                error = (
                    f"No required full-CI run appeared for {candidate_sha[:12]} after "
                    f"{unobserved_retries} recovery attempt(s) (timeout={run_appearance_timeout}s, "
                    f"label_present={label_present})."
                )
                entry["full_ci_trigger"] = {
                    **_preserved_trigger_fields(existing),
                    "operation_key": operation_key,
                    "candidate_sha": candidate_sha,
                    "pr": number,
                    "method": method,
                    "label": label,
                    "state": "unobserved_timeout",
                    "required_workflows": required_workflow_names,
                    "observed_workflows": merged_observed_workflows,
                    "missing_workflows": missing_workflows,
                    "partial_timeout": False,
                    "triggered_at": existing.get("triggered_at"),
                    "timed_out_at": now_iso,
                    "label_present": label_present,
                    "attempts": max(1, int(existing.get("attempts") or 1)),
                    "unobserved_recovery_attempts": unobserved_retries,
                    "last_error": trim_text(error, 400),
                }
                write_activity_log(
                    config,
                    {
                        "type": "candidate_full_ci_trigger_unobserved",
                        "task_id": task_id,
                        "candidate_sha": candidate_sha,
                        "github_pr": number,
                        "operation_key": operation_key,
                        "label_present": label_present,
                        "partial_timeout": False,
                        "required_workflows": required_workflow_names,
                        "observed_workflows": merged_observed_workflows,
                        "missing_workflows": missing_workflows,
                        "attempts": max(1, int(existing.get("attempts") or 1)),
                        "unobserved_recovery_attempts": unobserved_retries,
                        "message": trim_text(error, 600),
                    },
                )
                _persist_bus_state_if_configured(config, bus_state)
                changed = True
                continue
            unobserved_retries += 1
            next_attempts = max(1, int(existing.get("attempts") or 1)) + 1

        elif existing_state in {"dispatching", "unknown"}:
            try:
                current_labels = fetch_pr_labels(repo, number)
            except GitHubBusError as exc:
                _record_sync_failure(exc)
                _record_full_ci_trigger_retry(
                    config, bus_state, entry, task_id, number, candidate_sha,
                    method=method, label=label, error=str(exc), backoff_schedule=backoff_schedule,
                    state="unknown", outcome="unknown", operation_key=operation_key,
                    extra_fields=_preserved_trigger_fields(existing), increment_attempts=False,
                )
                changed = True
                continue
            if label in current_labels:
                dispatched_at = (
                    existing.get("dispatched_at")
                    or existing.get("last_attempt_at")
                    or _iso_now_dt().isoformat().replace("+00:00", "Z")
                )
                dispatched_dt = _parse_iso(dispatched_at) or _iso_now_dt()
                attempts = max(1, int(existing.get("attempts") or 1))
                entry["full_ci_trigger"] = {
                    **_preserved_trigger_fields(existing),
                    "operation_key": operation_key,
                    "candidate_sha": candidate_sha,
                    "pr": number,
                    "method": method,
                    "label": label,
                    "state": "triggered",
                    "reconciled_from": existing_state,
                    "triggered_at": dispatched_at,
                    "run_wait_deadline": (
                        dispatched_dt + timedelta(seconds=run_appearance_timeout)
                    ).isoformat().replace("+00:00", "Z"),
                    "attempts": attempts,
                    "unobserved_recovery_attempts": unobserved_retries,
                    "last_error": None,
                }
                write_activity_log(
                    config,
                    {
                        "type": "candidate_full_ci_trigger_reconciled",
                        "task_id": task_id,
                        "candidate_sha": candidate_sha,
                        "github_pr": number,
                        "label": label,
                        "operation_key": operation_key,
                        "reconciled_from": existing_state,
                        "attempt": attempts,
                        "message": (
                            f"Reconciled full-CI trigger from '{existing_state}' for {candidate_sha[:12]}: "
                            f"label '{label}' is already present on PR #{number}."
                        ),
                    },
                )
                _persist_bus_state_if_configured(config, bus_state)
                changed = True
                continue
            labels_fetched = True
            had_stale_label = bool(existing.get("had_stale_label", False))
            skip_stale_removal = True
            next_attempts = (
                (int(existing.get("attempts") or 0) + 1)
                if existing_state == "unknown"
                else max(1, int(existing.get("attempts") or 1))
            )

        if not skip_stale_removal:
            if not labels_fetched:
                try:
                    current_labels = fetch_pr_labels(repo, number)
                except GitHubBusError as exc:
                    _record_sync_failure(exc)
                    if existing_state == "removing_stale_label":
                        _record_full_ci_trigger_retry(
                            config, bus_state, entry, task_id, number, candidate_sha,
                            method=method, label=label, error=str(exc), backoff_schedule=backoff_schedule,
                            state="removing_stale_label", outcome="unknown", operation_key=operation_key,
                            extra_fields=_preserved_trigger_fields(existing), increment_attempts=False,
                        )
                    else:
                        _record_full_ci_trigger_retry(
                            config, bus_state, entry, task_id, number, candidate_sha,
                            method=method, label=label, error=str(exc), backoff_schedule=backoff_schedule,
                            state="retry_pending", outcome="failed", operation_key=operation_key,
                        )
                    changed = True
                    continue
                if existing_state == "removing_stale_label":
                    next_attempts = max(1, int(existing.get("attempts") or 1))

            if label in current_labels:
                had_stale_label = True
                now_iso = _iso_now_dt().isoformat().replace("+00:00", "Z")
                entry["full_ci_trigger"] = {
                    **recovery_fields,
                    "operation_key": operation_key,
                    "candidate_sha": candidate_sha,
                    "pr": number,
                    "method": method,
                    "label": label,
                    "state": "removing_stale_label",
                    "had_stale_label": True,
                    "last_attempt_at": now_iso,
                    "attempts": next_attempts,
                    "unobserved_recovery_attempts": unobserved_retries,
                    "next_retry_at": None,
                    "last_error": None,
                }
                _persist_bus_state_if_configured(config, bus_state)
                try:
                    run_gh(["pr", "edit", str(number), "--repo", repo, "--remove-label", label])
                except GitHubBusError as exc:
                    _record_sync_failure(exc, kind="error")
                    _record_full_ci_trigger_retry(
                        config, bus_state, entry, task_id, number, candidate_sha,
                        method=method, label=label, error=str(exc), backoff_schedule=backoff_schedule,
                        state="removing_stale_label", outcome="unknown", operation_key=operation_key,
                        extra_fields={
                            **recovery_fields,
                            "had_stale_label": True,
                            "unobserved_recovery_attempts": unobserved_retries,
                        },
                        increment_attempts=False,
                    )
                    changed = True
                    continue
                if recheck:
                    # 兩次外部寫入之間可能有人推送新 head 或先啟動完整執行。
                    try:
                        fresh = candidate_pr_observation(repo, number)
                        fresh_gate = _candidate_full_ci_gate(config, entry, repo, number, task, fresh)
                    except GitHubBusError as exc:
                        _record_sync_failure(exc)
                        continue
                    if _shadow_recovery_proof(config, repo, number, task, fresh, fresh_gate) != proof:
                        continue
            elif existing_state == "removing_stale_label":
                had_stale_label = bool(existing.get("had_stale_label", True))

        now_dt = _iso_now_dt()
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        entry["full_ci_trigger"] = {
            **recovery_fields,
            "operation_key": operation_key,
            "candidate_sha": candidate_sha,
            "pr": number,
            "method": method,
            "label": label,
            "state": "dispatching",
            "had_stale_label": had_stale_label,
            "dispatched_at": now_iso,
            "last_attempt_at": now_iso,
            "attempts": next_attempts,
            "unobserved_recovery_attempts": unobserved_retries,
            "last_error": None,
        }
        _persist_bus_state_if_configured(config, bus_state)

        try:
            _add_full_ci_label(repo, number, label)
        except GitHubBusError as exc:
            _record_sync_failure(exc, kind="error")
            _record_full_ci_trigger_retry(
                config, bus_state, entry, task_id, number, candidate_sha,
                method=method, label=label, error=str(exc), backoff_schedule=backoff_schedule,
                state="unknown", outcome="unknown", operation_key=operation_key,
                extra_fields={
                    **recovery_fields,
                    "had_stale_label": had_stale_label,
                    "dispatched_at": now_iso,
                    "unobserved_recovery_attempts": unobserved_retries,
                },
                increment_attempts=False,
            )
            changed = True
            continue

        done_dt = _iso_now_dt()
        done_iso = done_dt.isoformat().replace("+00:00", "Z")
        entry["full_ci_trigger"] = {
            **recovery_fields,
            "operation_key": operation_key,
            "candidate_sha": candidate_sha,
            "pr": number,
            "method": method,
            "label": label,
            "state": "triggered",
            "had_stale_label": had_stale_label,
            "required_workflows": required_workflow_names,
            "observed_workflows": merged_observed_workflows,
            "missing_workflows": missing_workflows,
            "dispatched_at": now_iso,
            "triggered_at": done_iso,
            "run_wait_deadline": (
                done_dt + timedelta(seconds=run_appearance_timeout)
            ).isoformat().replace("+00:00", "Z"),
            "attempts": next_attempts,
            "unobserved_recovery_attempts": unobserved_retries,
            "last_error": None,
        }
        write_activity_log(
            config,
            {
                "type": "candidate_full_ci_triggered",
                **recovery_fields,
                "task_id": task_id,
                "candidate_sha": candidate_sha,
                "github_pr": number,
                "label": label,
                "operation_key": operation_key,
                "attempt": next_attempts,
                "unobserved_recovery_attempts": unobserved_retries,
                "message": f"Triggered full CI via label '{label}' for approved candidate {candidate_sha[:12]}.",
            },
        )
        _persist_bus_state_if_configured(config, bus_state)
        changed = True
    return changed


def _reconcile_unpassable_full_ci(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    entry: dict[str, Any],
    task_id: str,
    number: int,
    candidate_sha: str,
    gate: dict[str, Any],
    *,
    settle_timeout_seconds: int,
) -> tuple[str, str | None, bool]:
    """Converge completed-but-unpassable required workflows/jobs to failure after a bounded window."""
    unpassable_items = [
        item
        for item in (gate.get("workflows") or [])
        if item.get("required") and item.get("status") in _UNPASSABLE_COMPLETED_WORKFLOW_STATUSES
    ]
    run_ids = {str(item.get("workflow") or ""): item.get("run_id") for item in unpassable_items}
    reasons = {str(item.get("workflow") or ""): item.get("reason") for item in unpassable_items}
    details: list[str] = []
    for item in unpassable_items:
        wf_name = str(item.get("workflow") or "")
        run_id = item.get("run_id")
        reason = str(item.get("reason") or item.get("status") or "")
        if reason == "missing_required_jobs":
            missing_list = ", ".join(str(j) for j in (item.get("missing_jobs") or []))
            details.append(f"{wf_name} (run {run_id}): missing required jobs [{missing_list}]")
        elif reason == "job_skipped_or_neutral":
            skipped_list = ", ".join(str(j) for j in (item.get("skipped_jobs") or []))
            details.append(f"{wf_name} (run {run_id}): non-SUCCESS required jobs [{skipped_list}]")
        elif reason in {"workflow_skipped", "workflow_incomplete"}:
            conclusion = str(item.get("conclusion") or "empty")
            details.append(
                f"{wf_name} (run {run_id}): completed with conclusion={conclusion} (expected SUCCESS)"
            )
        else:
            details.append(f"{wf_name} (run {run_id}): {reason}")
    detail_summary = "; ".join(details)
    trimmed_error = trim_text(detail_summary, 400)

    existing = entry.get("full_ci_unpassable") or {}
    same_observation = (
        existing.get("candidate_sha") == candidate_sha
        and existing.get("pr") == number
        and existing.get("run_ids") == run_ids
    )
    now_dt = _iso_now_dt()
    now_iso = now_dt.isoformat().replace("+00:00", "Z")
    timeout = max(0, int(settle_timeout_seconds))

    if not same_observation:
        if timeout > 0:
            deadline_dt = now_dt + timedelta(seconds=timeout)
            entry["full_ci_unpassable"] = {
                "candidate_sha": candidate_sha,
                "pr": number,
                "run_ids": run_ids,
                "reasons": reasons,
                "state": "settling",
                "first_observed_at": now_iso,
                "deadline": deadline_dt.isoformat().replace("+00:00", "Z"),
                "last_error": trimmed_error,
            }
            write_activity_log(
                config,
                {
                    "type": "candidate_full_ci_unpassable_observed",
                    "task_id": task_id,
                    "candidate_sha": candidate_sha,
                    "github_pr": number,
                    "run_ids": run_ids,
                    "reasons": reasons,
                    "timeout_seconds": timeout,
                    "message": trim_text(
                        f"Observed completed-but-unpassable full-CI state on PR #{number} "
                        f"({candidate_sha[:12]}); waiting up to {timeout}s for delayed backfill: "
                        f"{detail_summary}.",
                        600,
                    ),
                },
            )
            _persist_bus_state_if_configured(config, bus_state)
            return "queued", None, True
        first_observed_at = now_iso
        deadline_iso = now_iso
    else:
        deadline = _parse_iso(existing.get("deadline"))
        if deadline is None:
            first_dt = _parse_iso(existing.get("first_observed_at"))
            deadline = (first_dt + timedelta(seconds=timeout)) if first_dt is not None else now_dt
        if now_dt < deadline:
            if existing.get("reasons") != reasons or existing.get("last_error") != trimmed_error:
                entry["full_ci_unpassable"] = {
                    **existing,
                    "reasons": reasons,
                    "last_error": trimmed_error,
                }
                _persist_bus_state_if_configured(config, bus_state)
                return "queued", None, True
            return "queued", None, False
        first_observed_at = str(existing.get("first_observed_at") or now_iso)
        deadline_iso = str(existing.get("deadline") or deadline.isoformat().replace("+00:00", "Z"))

    failure_msg = trim_text(
        f"Full-CI gate cannot pass on PR #{number} ({candidate_sha[:12]}) after {timeout}s settle window: "
        f"{detail_summary}.",
        600,
    )
    already_failed = same_observation and existing.get("state") == "failed"
    entry["full_ci_unpassable"] = {
        "candidate_sha": candidate_sha,
        "pr": number,
        "run_ids": run_ids,
        "reasons": reasons,
        "state": "failed",
        "first_observed_at": first_observed_at,
        "deadline": deadline_iso,
        "converged_at": str(existing.get("converged_at") or now_iso) if already_failed else now_iso,
        "last_error": trimmed_error,
    }
    if not already_failed:
        write_activity_log(
            config,
            {
                "type": "candidate_full_ci_unpassable_failed",
                "task_id": task_id,
                "candidate_sha": candidate_sha,
                "github_pr": number,
                "run_ids": run_ids,
                "reasons": reasons,
                "timeout_seconds": timeout,
                "message": failure_msg,
            },
        )
        _persist_bus_state_if_configured(config, bus_state)
    return "failure", failure_msg, not already_failed


def reconcile_candidate_lifecycle(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    status: dict[str, Any],
    repo: str,
) -> bool:
    """Write GitHub CI/merge evidence only through ai-status' candidate transaction."""
    if not (config.get("github_bus", {}) or {}).get("candidate_reconcile_enabled", True):
        return False

    gate_cfg = full_ci_gate_settings(config)
    changed = False
    for task in status.get("tasks", []):
        prior_entry = (bus_state.get("tasks") or {}).get(task.get("id")) or {}
        retrying_cancelled_full_ci = _cancelled_full_ci_retry(task, prior_entry)
        if (
            task.get("status") not in {"review", "integrating"}
            and not awaiting_ci_recovery(task)
            and not retrying_cancelled_full_ci
        ):
            continue
        candidate_sha = str(task.get("candidate_sha") or "").strip()
        if not candidate_sha or candidate_sha == "not_applicable":
            continue
        number = candidate_pr_for_task(config, bus_state, repo, task)
        if not number:
            continue
        entry = task_bus_entry(bus_state, str(task["id"]))
        observation = candidate_pr_observation(repo, number)
        if task.get("pr_url") and observation.get("url") and task["pr_url"] != observation["url"]:
            # 交審已綁定的 PR 不可經 reconcile-candidate 換成另一份觀測的來源。
            continue
        head_sha = str(observation.get("headRefOid") or "").strip()
        if head_sha != candidate_sha:
            # A PR branch remains mutable after handoff.  Its next ordinary
            # push is an owner checkpoint, not a new candidate: candidate
            # lineage changes only through a fresh handoff transaction.
            # Otherwise a WIP anchor can silently replace a reviewed SHA and
            # cause CI or auto-merge to describe the wrong commit.
            changed = observe_candidate_drift(config, entry, task, repo, number, observation) or changed
            mismatch = {"candidate_sha": candidate_sha, "head_sha": head_sha, "pr": number}
            if entry.get("candidate_head_mismatch") != mismatch:
                entry["candidate_head_mismatch"] = mismatch
                write_activity_log(
                    config,
                    {
                        "type": "github_candidate_head_mismatch",
                        "task_id": task.get("id"),
                        "candidate_sha": candidate_sha,
                        "message": (
                            f"PR #{number} head {head_sha[:12] or '-'} differs from handoff "
                            f"candidate {candidate_sha[:12]}; awaiting a fresh handoff."
                        ),
                        "github_pr": number,
                    },
                )
                changed = True
            continue
        # The head matches the handoff again: the drift marker, if any, is stale.
        for key in ("candidate_head_mismatch", "owner_verification"):
            changed = entry.pop(key, None) is not None or changed
        ci_status, ci_run_url = candidate_ci_status(observation)
        # 新觀測到的衝突或關閉交由看板撤銷交審，不可用舊 CI 結果蓋過。
        terminal = ci_status in {"merge_conflict", "closed"}
        if not terminal and task.get("ci_status") in {"merge_conflict", "closed"}:
            continue
        reconcile_msg = f"GitHub reconciled candidate {candidate_sha[:12]} from PR #{number}."
        if retrying_cancelled_full_ci and not terminal:
            # 取消後只能以同一 PR 的完整檢查恢復，不能沿用普通 rollup 的成功。
            if (not gate_cfg["enabled"] or task["pr_url"] != f"https://github.com/{repo}/pull/{number}"
                    or not verified_candidate_source(config, task, observation)):
                continue
        if (
            gate_cfg["enabled"]
            and (task.get("status") == "integrating" or retrying_cancelled_full_ci)
            and task.get("reviewed_sha") == candidate_sha
            and not terminal
            and str(observation.get("state") or "").upper() == "OPEN"
        ):
            gate = _candidate_full_ci_gate(config, entry, repo, number, task, observation)
            _require_replacement_runs(config, entry, repo, number, task, observation, gate)
            # gate.failed 也包含取消。部分重跑或缺資料時保留原證據，真正失敗才覆蓋並停止重查。
            if retrying_cancelled_full_ci:
                if gate["satisfied"]:
                    if not _full_ci_replacement_is_current(entry["full_ci_gate"], gate):
                        continue
                elif not any(item["required"] and item["status"] == "failure" for item in gate["workflows"]):
                    continue
            entry["full_ci_gate"] = gate
            _log_full_ci_gate_evaluation(config, entry, str(task.get("id") or ""), number, gate)
            observed_changed = _record_full_ci_observed_workflows(
                config,
                bus_state,
                entry,
                repo=repo,
                number=number,
                candidate_sha=candidate_sha,
                gate=gate,
                sync_trigger=True,
            )
            if retrying_cancelled_full_ci and not gate["satisfied"]:
                changed = True
                continue
            trigger_entry = entry.get("full_ci_trigger") or {}
            operation_key = _full_ci_operation_key(config, repo, number, candidate_sha)
            unpassable_changed = False
            if gate["failed"]:
                ci_status = "failure"
                if entry.pop("full_ci_unpassable", None) is not None:
                    _persist_bus_state_if_configured(config, bus_state)
                    unpassable_changed = True
            elif gate["satisfied"]:
                ci_status = "success"
                if entry.pop("full_ci_unpassable", None) is not None:
                    _persist_bus_state_if_configured(config, bus_state)
                    unpassable_changed = True
            elif gate["lookup_failed"]:
                ci_status = "running"
            elif gate["has_active_required_run"] or (
                ci_status == "running" and not gate["has_unpassable_required_workflow"]
            ):
                ci_status = "running"
                if gate["has_active_required_run"] and entry.pop("full_ci_unpassable", None) is not None:
                    _persist_bus_state_if_configured(config, bus_state)
                    unpassable_changed = True
            elif gate["has_unpassable_required_workflow"]:
                ci_status, failure_msg, unpassable_changed = _reconcile_unpassable_full_ci(
                    config,
                    bus_state,
                    entry,
                    str(task.get("id") or ""),
                    number,
                    candidate_sha,
                    gate,
                    settle_timeout_seconds=int(gate_cfg["unpassable_result_timeout_seconds"]),
                )
                if failure_msg:
                    reconcile_msg = failure_msg
            elif (
                _same_full_ci_operation(
                    trigger_entry,
                    repo=repo,
                    number=number,
                    candidate_sha=candidate_sha,
                    operation_key=operation_key,
                )
                and trigger_entry.get("state") == "unobserved_timeout"
                and any(
                    item.get("required") and item.get("status") == "missing"
                    for item in (gate.get("workflows") or [])
                )
            ):
                ci_status = "failure"
                reconcile_msg = trim_text(
                    f"Full-CI required workflow(s) missing after trigger timeout on PR #{number} "
                    f"({candidate_sha[:12]}): {trigger_entry.get('last_error') or gate.get('detail')}",
                    600,
                )
            else:
                ci_status = "queued"
            changed = changed or unpassable_changed or observed_changed
            if gate.get("ci_run_url"):
                ci_run_url = gate["ci_run_url"]
        if task.get("status") == "in_progress" and ci_status == "failure":
            # Still failed, whichever run says so: there is no transition to
            # make, and a transaction would overwrite the owner's progress.
            continue
        merge = observation.get("mergeCommit") or {}
        merge_sha = str(merge.get("oid") or "").strip() if isinstance(merge, dict) else ""
        env = {
            "CANDIDATE_HEAD_SHA": head_sha,
            "OBSERVED_CANDIDATE_GENERATION": str(task.get("candidate_generation") or ""),
            "CANDIDATE_CI_STATUS": ci_status,
            "CANDIDATE_BRANCH": str(observation.get("headRefName") or task.get("candidate_branch") or ""),
            "PR_URL": str(observation.get("url") or ""),
            "CI_RUN_URL": ci_run_url,
            "MERGE_SHA": merge_sha,
        }
        # Polling is intentionally frequent. Do not turn an unchanged GitHub
        # observation into a second state transaction or another worker wakeup.
        observed_fields = {
            "ci_sha": head_sha,
            "ci_status": ci_status,
            "candidate_branch": env["CANDIDATE_BRANCH"],
            "pr_url": env["PR_URL"],
            "ci_run_url": ci_run_url,
            "merge_sha": merge_sha,
        }
        if candidate_sha == head_sha and all(
            str(task.get(field) or "") == value
            for field, value in observed_fields.items()
        ):
            continue
        run_ai_status(
            config,
            "reconcile-candidate",
            str(task["id"]),
            reconcile_msg,
            actor="Supervisor",
            extra_env=env,
        )
        entry["review_pr"] = {
            "number": number,
            "url": observation.get("url"),
            "branch": observation.get("headRefName"),
            "head_sha": head_sha,
            "state": str(observation.get("state") or "").lower(),
        }
        changed = True
    return changed


# gh 只在這些狀態直接合併。其他狀態會改為申請自動合併，儲存庫未開放時必遭拒絕。
_DIRECT_MERGE_STATES = frozenset({"CLEAN", "HAS_HOOKS", "UNSTABLE"})
# 回執不明時，重新觀測仍未合併才可再送。相同條件最多送出這個次數。
_MAX_UNKNOWN_MERGE_RECEIPTS = 3
_MERGE_FACTS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    autoMergeAllowed squashMergeAllowed
    pullRequest(number: $number) {
      headRefOid baseRefName mergeStateStatus reviewDecision
      baseRef {
        branchProtectionRule {
          requiresStatusChecks requiredStatusCheckContexts requiresConversationResolution
          requiredStatusChecks { context app { slug } }
          requiresCommitSignatures requiresDeployments lockBranch requiresStrictStatusChecks
          requiresApprovingReviews requiredApprovingReviewCount requiresCodeOwnerReviews
          requiresLinearHistory restrictsPushes
        }
        rules(first: 100) {
          pageInfo { hasNextPage }
          nodes { type repositoryRuleset { updatedAt } parameters {
            ... on RequiredStatusChecksParameters {
              strictRequiredStatusChecksPolicy requiredStatusChecks { context integrationId }
            }
          } }
        }
      }
    }
  }
}
"""
_MERGE_REFUSALS = tuple(
    (reason, re.compile(pattern, re.IGNORECASE))
    for reason, pattern in (
        ("auto_merge_unsupported", r"auto[- ]merge is not allowed"),
        ("required_check_unsatisfied", r"required status check"),
        ("review_required", r"approving review|review is required|changes requested"),
        ("merge_conflict", r"merge conflict|cannot be cleanly created"),
        ("candidate_or_base_changed", r"(head|base) branch was modified|head sha|expected head"),
        ("draft", r"still a draft|in draft"),
        ("branch_protection", r"base branch policy prohibits|protected branch|repository rule"),
    )
)


def _merge_refusal_reason(text: str) -> str:
    """GitHub 明確拒絕才有原因。逾時、連線錯誤和未知訊息都回空字串。"""
    return next((reason for reason, pattern in _MERGE_REFUSALS if pattern.search(text)), "")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


_PROTECTION_FLAGS = (
    "requiresStatusChecks", "requiresConversationResolution", "requiresCommitSignatures", "requiresDeployments",
    "lockBranch", "requiresStrictStatusChecks", "requiresApprovingReviews", "requiresCodeOwnerReviews",
    "requiresLinearHistory", "restrictsPushes",
)


def _normal_protection(rule: Any) -> dict[str, Any] | None:
    """分支保護的可比對內容。None 代表回應殘缺，空字典代表確實沒有保護規則。"""
    if rule is None:
        return {}
    if not isinstance(rule, dict) or not all(isinstance(rule.get(flag), bool) for flag in _PROTECTION_FLAGS):
        return None
    known = {flag: rule[flag] for flag in _PROTECTION_FLAGS}
    # 次數與清單只有在對應規則啟用時才必須有值。
    if rule["requiresApprovingReviews"]:
        if not isinstance(rule.get("requiredApprovingReviewCount"), int):
            return None
        known["requiredApprovingReviewCount"] = rule["requiredApprovingReviewCount"]
    if rule["requiresStatusChecks"]:
        contexts = rule.get("requiredStatusCheckContexts")
        if not isinstance(contexts, list) or not all(isinstance(context, str) for context in contexts):
            return None
        known["requiredStatusCheckContexts"] = sorted(set(contexts))
    return known


def _normal_rule(rule: Any) -> dict[str, Any] | None:
    """ruleset 單一規則的可比對內容。None 代表回應殘缺。"""
    if not isinstance(rule, dict) or not isinstance(rule.get("type"), str):
        return None
    contexts: list[str] = []
    if rule["type"] == "REQUIRED_STATUS_CHECKS":
        checks = (rule.get("parameters") or {}).get("requiredStatusChecks")
        if not isinstance(checks, list) or not all(
            isinstance(check, dict) and isinstance(check.get("context"), str) for check in checks
        ):
            return None
        contexts = sorted({check["context"] for check in checks})
    return {
        "type": rule["type"], "contexts": contexts,
        "updated_at": (rule.get("repositoryRuleset") or {}).get("updatedAt"),
    }


def _only_check_requirements(base_ref: dict[str, Any], protection: dict[str, Any]) -> bool:
    """恢復需要完整的規則與來源。其餘限制可能另有阻礙，保留原本的唯讀診斷。"""
    rules = base_ref["rules"]
    if (rules.get("pageInfo") or {}).get("hasNextPage") is not False:
        return False
    if any(protection.get(flag) for flag in _PROTECTION_FLAGS if flag != "requiresStatusChecks"):
        return False
    if protection.get("requiresStatusChecks"):
        checks = base_ref["branchProtectionRule"].get("requiredStatusChecks")
        if not isinstance(checks, list) or not checks or not all(
            isinstance(check, dict) and isinstance(check.get("context"), str) and "app" in check
            and (check["app"] is None or isinstance(check["app"], dict) and check["app"].get("slug") == "github-actions")
            for check in checks
        ):
            return False
        if {check["context"] for check in checks} != set(protection["requiredStatusCheckContexts"]):
            return False
    for rule in rules["nodes"]:
        if rule["type"] != "REQUIRED_STATUS_CHECKS":
            return False
        params = rule["parameters"]
        # 規則集若限定 integration，僅靠動態工作流名稱不能證明該 App 身分。
        if (params.get("strictRequiredStatusChecksPolicy") is not False or not params["requiredStatusChecks"]
                or any(check.get("integrationId", "unknown") is not None for check in params["requiredStatusChecks"])):
            return False
    return True


def _merge_facts(repo: str, number: int) -> dict[str, Any]:
    owner, _, name = repo.partition("/")
    try:
        payload = gh_json([
            "api", "graphql", "-f", f"query={_MERGE_FACTS_QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}",
        ])
    except ValueError as exc:
        raise GitHubBusError(f"GitHub returned invalid merge requirements for PR #{number}") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    repository = data.get("repository") if isinstance(data, dict) else None
    pull = repository.get("pullRequest") if isinstance(repository, dict) else None
    if not isinstance(pull, dict) or not all(
        isinstance(repository.get(key), bool) for key in ("autoMergeAllowed", "squashMergeAllowed")
    ):
        raise GitHubBusError(f"GitHub did not return merge requirements for PR #{number}")
    base_ref = pull.get("baseRef")
    nodes = (base_ref.get("rules") or {}).get("nodes") if isinstance(base_ref, dict) else None
    ruleset = [_normal_rule(rule) for rule in nodes] if isinstance(nodes, list) else [None]
    # 沒有保護規則時 GitHub 明確回 null 與空清單。缺欄或殘缺的回應不能當成規則已移除。
    protection = (
        _normal_protection(base_ref["branchProtectionRule"])
        if isinstance(base_ref, dict) and "branchProtectionRule" in base_ref else None
    )
    if protection is None or None in ruleset:
        raise GitHubBusError(f"GitHub returned incomplete branch rules for PR #{number}")
    contexts = list(protection.get("requiredStatusCheckContexts") or [])
    rules = [
        label for field, label in (
            ("requiresConversationResolution", "conversation resolution"),
            ("requiresCommitSignatures", "signed commits"),
            ("requiresDeployments", "required deployments"),
            ("lockBranch", "locked branch"),
        ) if protection.get(field)
    ]
    for rule in ruleset:
        if rule["type"] == "REQUIRED_STATUS_CHECKS":
            contexts.extend(rule["contexts"])
        else:
            rules.append(f"ruleset {rule['type']}")
    return {
        "auto_merge_allowed": repository["autoMergeAllowed"],
        "head": pull.get("headRefOid"),
        "base": pull.get("baseRefName"),
        "merge_state": str(pull.get("mergeStateStatus") or "").upper(),
        "review_decision": str(pull.get("reviewDecision") or "").upper(),
        "contexts": sorted(set(contexts)),
        "rules": rules,
        "only_checks": (repository["squashMergeAllowed"] and "reviewDecision" in pull
                        and not payload.get("errors") and _only_check_requirements(base_ref, protection)),
        # 送出是否會被接受所依據的儲存庫設定與分支規則，用來判斷遭拒後條件是否改變。
        "eligibility": {
            "auto_merge_allowed": repository["autoMergeAllowed"],
            "squash_merge_allowed": repository["squashMergeAllowed"],
            "protection": _digest(protection),
            # 看不到規則集版本時無法確認內容是否改變。
            "ruleset": _digest(sorted(json.dumps(rule, sort_keys=True) for rule in ruleset))
            if all(rule["updated_at"] for rule in ruleset) else None,
        },
    }


def _required_check_gap(context: str, observation: dict[str, Any]) -> dict[str, Any] | None:
    """分支保護要求的檢查為何不算通過。None 代表看不出缺口。"""
    checks = [
        check for check in observation.get("statusCheckRollup") or []
        if isinstance(check, dict) and context in (check.get("name"), check.get("context"))
    ]
    if not checks:
        return {"reason": "required_check_missing", "detail": f"Required check '{context}' has no result for this head."}
    latest = max(checks, key=lambda check: str(check.get("startedAt") or ""))
    # commit status 只有 state，check run 分成 status 與 conclusion。
    outcome = str(latest.get("conclusion") or latest.get("state") or "").upper()
    if outcome in {"", "PENDING", "EXPECTED"}:
        return {"reason": "required_check_pending", "detail": f"Required check '{context}' has not completed."}
    if outcome not in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
        return {"reason": "required_check_failed", "detail": f"Required check '{context}' concluded {outcome}."}
    runs = {
        run["id"]: run for run in observation.get("workflowRuns") or []
        if isinstance(run, dict) and isinstance(run.get("id"), int) and _parse_iso(run.get("created_at"))
    }
    source = runs.get(action_run_id(latest))
    if not source:
        return None
    order = lambda run: (_parse_iso(run["created_at"]), run["id"])  # noqa: E731
    newest = max(
        (run for run in runs.values()
         if all(run.get(key) == source.get(key) for key in ("workflow_id", "event", "head_sha"))),
        key=order,
    )
    if newest is source:
        return None
    if str(newest.get("status") or "").upper() != "COMPLETED":
        return {"reason": "required_check_pending",
                "detail": f"Newer run {newest['id']} may still report required check '{context}'."}
    # GitHub 不公開判定細節。這是由執行順序和 BLOCKED 推得的原因。
    return {
        "reason": "required_check_superseded",
        "context": context, "source_run_id": source["id"], "newer_run_id": newest["id"],
        "detail": (
            f"Required check '{context}' succeeded in run {source['id']}, but newer run {newest['id']} "
            f"({newest.get('display_title') or newest.get('name')}, {newest.get('conclusion')}) of the same workflow "
            "reported no such check, which likely hides the earlier success from branch protection. "
            "A fresh full-CI run on this head is needed."
        ),
    }


def evaluate_merge_readiness(repo: str, number: int, observation: dict[str, Any]) -> dict[str, Any]:
    """判斷現在送出原生合併是否會被接受，並指出第一個未滿足的條件。只讀取，不送出。"""
    state = str(observation.get("mergeStateStatus") or "").upper()

    facts: dict[str, Any] = {}

    def result(reason: str, detail: str, *, ready: bool = False) -> dict[str, Any]:
        return {"ready": ready, "reason": reason, "detail": trim_text(detail, 600), "merge_state": state,
                "auto_merge_allowed": facts.get("auto_merge_allowed"), "eligibility": facts.get("eligibility")}

    if observation.get("isDraft"):
        return result("draft", f"PR #{number} is still a draft.")
    if state == "DIRTY":
        return result("merge_conflict", f"PR #{number} has merge conflicts.")
    if state in _DIRECT_MERGE_STATES:
        return result("mergeable", f"PR #{number} is {state}.", ready=True)
    if state not in {"BLOCKED", "BEHIND"}:
        return result("mergeability_unknown", f"GitHub reports merge state {state or 'missing'} for PR #{number}.")
    try:
        facts = _merge_facts(repo, number)
    except GitHubBusError as exc:
        _record_sync_failure(exc)
        return result("merge_requirements_lookup_failed", f"Cannot read merge requirements: {exc}")
    if facts["base"] != observation.get("baseRefName"):
        # 規則屬於另一個目標分支，不能當成這次觀測的資格。
        facts = {}
    if (facts.get("head"), facts.get("merge_state")) != (observation.get("headRefOid"), state):
        return result("observation_changed", f"PR #{number} changed while its merge requirements were read.")

    gaps = [gap for name in facts["contexts"] if (gap := _required_check_gap(name, observation))]
    if gaps:
        reason, detail = gaps[0]["reason"], gaps[0]["detail"]
    elif facts["review_decision"] in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}:
        reason, detail = "review_required", f"GitHub review decision is {facts['review_decision']}."
    elif state == "BEHIND":
        reason, detail = "branch_behind", f"PR #{number} must be up to date with its base branch."
    elif facts["rules"]:
        reason, detail = "branch_protection", f"Unmet rule is not reported. Enabled: {', '.join(facts['rules'])}."
    else:
        reason, detail = "blocked_unknown", f"PR #{number} is BLOCKED but no unmet requirement was found."
    allowed = facts["auto_merge_allowed"]
    if not allowed:
        detail += " Repository does not allow auto-merge, so nothing is submitted until this clears."
    superseded = [gap for gap in gaps if gap["reason"] == "required_check_superseded"]
    readiness = result(reason, detail, ready=allowed and not gaps)
    if (superseded and len(superseded) == len(gaps) and state == "BLOCKED" and facts["only_checks"]
            and facts["review_decision"] in {"", "APPROVED"}
            and "reviewDecision" in observation
            and facts["review_decision"] == str(observation["reviewDecision"] or "").upper()):
        readiness["shadowed_checks"] = [
            {key: gap[key] for key in ("context", "source_run_id", "newer_run_id")} for gap in superseded
        ]
    return readiness


def _integration_tip(config: dict[str, Any], integration_ref: str = "origin/dev") -> str:
    """合併前檢查所用的目標版本，查不到有效 commit 時為空字串。PR 的 baseRefOid 不隨目標分支前進，不能代替。"""
    try:
        found = _git(
            config_path(config, "status_file").parent,
            "rev-parse", "--verify", "--quiet", "--end-of-options", f"{integration_ref}^{{commit}}",
        )
    except (KeyError, OSError, subprocess.SubprocessError):
        return ""
    # 解析失敗時 stdout 可能仍有內容，須以退出碼為準。
    return found.stdout.strip() if found.returncode == 0 else ""


_CHECK_IDENTITY = ("workflowName", "name", "context", "startedAt", "detailsUrl")
_CHECK_RESULT = ("status", "conclusion", "state", "completedAt")


def _known_checks(rollup: Any) -> list[dict[str, Any]] | None:
    """各項檢查已查得的欄位。清單空白代表這輪沒有檢查證據，與查不到相同。"""
    checks = [
        # gh 以西元 1 年表示沒有時間。
        {key: check[key] for key in (*_CHECK_IDENTITY, *_CHECK_RESULT)
         if check.get(key) and not str(check[key]).startswith("0001-")}
        for check in (rollup if isinstance(rollup, list) else []) if isinstance(check, dict)
    ]
    return [check for check in checks if check] or None


def _checks_changed(recorded: list[dict[str, Any]], current: list[dict[str, Any]], attempted_at: Any) -> bool:
    """檢查結果是否在送出後改變。只少了項目或欄位是證據不全，之後補齊也不算改變，直接併入紀錄。"""
    def agrees(check: dict[str, Any], known: dict[str, Any], keys: tuple[str, ...]) -> bool:
        return all(check[key] == known[key] for key in keys if key in check and key in known)

    sent = _parse_iso(attempted_at)
    for check in current:
        same_run = [known for known in recorded if agrees(check, known, _CHECK_IDENTITY)]
        if same_run:
            known = next((known for known in same_run if agrees(check, known, _CHECK_RESULT)), None)
            if known is None:
                return True
            known.update(check)
            continue
        # 送出前就有結果的檢查，GitHub 拒絕時已納入，只是當時的觀測沒有列出。
        at = _parse_iso(check.get("completedAt") or check.get("startedAt"))
        if at and sent and at > sent:
            return True
        if at:
            recorded.append(check)
    return False


def _merge_conditions(
    number: int, base_sha: str, observation: dict[str, Any], eligibility: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """影響合併結果的條件。None 代表這輪沒有查得，不算改變。"""
    merge_state = str(observation.get("mergeStateStatus") or "").upper()
    return {
        "pr": number,
        "head": observation.get("headRefOid") or None,
        "base": observation.get("baseRefName") or None,
        "base_sha": base_sha or None,
        "state": observation.get("state") or None,
        "merge_state": merge_state if merge_state not in {"", "UNKNOWN"} else None,
        "draft": observation.get("isDraft"),
        "review_decision": observation.get("reviewDecision"),
        "checks": _known_checks(observation.get("statusCheckRollup")),
        **(eligibility or {}),
    }


def _comparable_attempt(entry: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """取回條件仍相同的上次送出紀錄。任一條件確認改變就清除，暫時查不到則保留。"""
    attempt = entry.get("auto_merge_attempt")
    if not attempt:
        return {}
    recorded = attempt["conditions"]
    for key, value in current.items():
        if value is None:
            continue
        if recorded.get(key) is None:
            # 送出時沒查到的條件，以首次查得的值為準。
            recorded[key] = value
        elif (
            _checks_changed(recorded[key], value, attempt["attempted_at"]) if key == "checks" else recorded[key] != value
        ):
            entry.pop("auto_merge_attempt")
            return {}
    return attempt


def _merge_eligibility(repo: str, number: int, base: Any) -> dict[str, Any] | None:
    try:
        facts = _merge_facts(repo, number)
    except GitHubBusError as exc:
        _record_sync_failure(exc)
        return None
    return facts["eligibility"] if facts["base"] == base else None


def _defer_auto_merge(
    config: dict[str, Any], entry: dict[str, Any], task: dict[str, Any], number: int,
    reason: str, detail: str, *, message: str = "", **extra: Any,
) -> None:
    """同一候選的相同原因只記一次。"""
    key = [str(task.get("candidate_sha") or ""), reason, detail]
    if entry.get("auto_merge_deferred_key") == key:
        return
    entry["auto_merge_deferred_key"] = key
    write_activity_log(
        config,
        {
            "type": "candidate_auto_merge_deferred",
            "task_id": task.get("id"),
            "candidate_sha": key[0],
            "reason": reason,
            "message": trim_text(message or detail, 600),
            "github_pr": number,
            **extra,
        },
    )


def request_candidate_auto_merge(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    status: dict[str, Any],
    repo: str,
) -> bool:
    settings = (config.get("github_bus", {}) or {}).get("auto_merge", {}) or {}
    if not settings.get("enabled", False):
        return False
    changed = False
    for task in status.get("tasks", []):
        if task.get("status") != "integrating":
            continue
        candidate_sha = str(task.get("candidate_sha") or "")
        if not candidate_sha or task.get("reviewed_sha") != candidate_sha:
            continue
        if task.get("ci_sha") != candidate_sha or task.get("ci_status") != "success":
            continue
        number = candidate_pr_for_task(config, bus_state, repo, task)
        if not number:
            continue
        entry = task_bus_entry(bus_state, str(task["id"]))
        try:
            observation = candidate_pr_observation(repo, number)
        except GitHubBusError as exc:
            _record_sync_failure(exc)
            _defer_auto_merge(config, entry, task, number, "pr_lookup_failed", f"Cannot verify PR head: {exc}")
            continue
        base_sha = _integration_tip(config)
        if str(observation.get("state") or "").upper() != "MERGED":
            # 先於各項門檻比對。被門檻擋下的這輪若已看到條件改變，恢復後仍要重新查核。
            _comparable_attempt(entry, _merge_conditions(number, base_sha, observation))
        if str(observation.get("headRefOid") or "") != candidate_sha:
            changed = observe_candidate_drift(config, entry, task, repo, number, observation) or changed
            if entry.get("candidate_head_mismatch") == {
                "candidate_sha": candidate_sha, "head_sha": observation.get("headRefOid"), "pr": number
            }:
                continue
            _defer_auto_merge(
                config, entry, task, number, "head_sha_mismatch",
                f"PR #{number} head no longer matches reviewed candidate "
                f"{candidate_sha[:12]}; awaiting a fresh handoff.",
            )
            continue
        changed = entry.pop("owner_verification", None) is not None or changed
        if str(observation.get("state") or "").upper() == "MERGED":
            # 合併結果由下一輪 reconcile_candidate_lifecycle 查回並寫入看板。
            continue
        recovery = _shadow_trigger(entry, repo, number, candidate_sha)
        if full_ci_gate_settings(config)["enabled"] or recovery:
            gate = _candidate_full_ci_gate(config, entry, repo, number, task, observation)
            _require_replacement_runs(config, entry, repo, number, task, observation, gate)
            entry["full_ci_gate"] = gate
            _log_full_ci_gate_evaluation(config, entry, str(task.get("id") or ""), number, gate)
            _record_full_ci_observed_workflows(
                config,
                bus_state,
                entry,
                repo=repo,
                number=number,
                candidate_sha=candidate_sha,
                gate=gate,
                sync_trigger=True,
            )
            if not gate["satisfied"]:
                _defer_auto_merge(
                    config, entry, task, number, gate["reason"], gate["detail"],
                    message=f"Full-CI gate blocked auto-merge: {gate['detail']}", full_ci_gate=gate,
                )
                continue
        else:
            expected_base = str(default_branch(config) or "").strip()
            base_ref = str(observation.get("baseRefName") or "").strip()
            if not expected_base or base_ref != expected_base:
                _defer_auto_merge(
                    config, entry, task, number, "base_branch_mismatch",
                    f"PR #{number} base branch '{base_ref or '-'}' does not match "
                    f"required base '{expected_base or '-'}'.",
                )
                continue
        if observation.get("autoMergeRequest"):
            _defer_auto_merge(
                config, entry, task, number, "auto_merge_queued",
                f"GitHub holds the auto-merge request for PR #{number}; waiting for its merge result.",
            )
            continue
        readiness = evaluate_merge_readiness(repo, number, observation)
        if recovery and readiness["merge_state"] not in _DIRECT_MERGE_STATES:
            readiness["ready"] = False
        entry["merge_readiness"] = readiness
        eligibility = readiness["eligibility"]
        if eligibility is None and readiness["ready"] and (
            (entry.get("auto_merge_attempt") or {}).get("outcome") in {"refused", "unknown"}
        ):
            # 可直接合併的狀態平時不查規則。先前送出未成功時才查，規則改變後即可重送。
            eligibility = _merge_eligibility(repo, number, observation.get("baseRefName"))
        conditions = _merge_conditions(number, base_sha, observation, eligibility)
        previous = _comparable_attempt(entry, conditions)
        if not readiness["ready"]:
            _defer_auto_merge(config, entry, task, number, readiness["reason"], readiness["detail"])
            continue
        if previous and previous["outcome"] == "accepted":
            _defer_auto_merge(
                config, entry, task, number, "merge_unconfirmed",
                f"GitHub accepted the merge request for PR #{number} but the PR is still open.",
            )
            continue
        if previous and (
            previous["outcome"] == "refused" or previous["attempts"] >= _MAX_UNKNOWN_MERGE_RECEIPTS
        ):
            continue
        # Everything above establishes that the candidate was green on its own
        # head. This asks the question those gates cannot: is it still green on
        # top of the dev it is about to land on?
        integrates, detail = integrates_cleanly_with_dev(config, candidate_sha)
        if not integrates:
            if entry.get("premerge_blocked_sha") != candidate_sha:
                entry["premerge_blocked_sha"] = candidate_sha
                write_activity_log(
                    config,
                    {
                        "type": "candidate_premerge_check_failed",
                        "task_id": task.get("id"),
                        "message": trim_text(detail, 600),
                        "github_pr": number,
                    },
                )
            continue
        entry.pop("premerge_blocked_sha", None)
        entry.pop("auto_merge_candidate_sha", None)
        entry.pop("auto_merge_deferred_key", None)
        attempt = {
            "candidate_sha": candidate_sha,
            # 重試時沿用已確認相同的條件，不以這輪可能不全的觀測覆寫。
            "conditions": previous["conditions"] if previous else conditions,
            "attempts": previous["attempts"] + 1 if previous else 1,
            "attempted_at": utc_now(),
        }
        try:
            run_gh(["pr", "merge", str(number), "--repo", repo, "--auto", "--squash", "--match-head-commit", candidate_sha])
        except GitHubBusError as exc:
            reason = _merge_refusal_reason(str(exc))
            if isinstance(exc, GitHubBusOffline) or not reason:
                _record_sync_failure(exc)
            entry["auto_merge_attempt"] = {
                **attempt,
                "outcome": "refused" if reason else "unknown",
                "reason": reason or "merge_receipt_unknown",
                "detail": trim_text(str(exc), 600),
            }
            if "protection" not in attempt["conditions"]:
                attempt["conditions"].update(_merge_eligibility(repo, number, observation.get("baseRefName")) or {})
            _defer_auto_merge(
                config, entry, task, number, reason or "merge_receipt_unknown", str(exc),
                attempts=attempt["attempts"],
            )
            continue
        entry["auto_merge_attempt"] = {**attempt, "outcome": "accepted"}
        entry["auto_merge_candidate_sha"] = candidate_sha
        merge_log: dict[str, Any] = {
            "type": "candidate_auto_merge_requested",
            "task_id": task.get("id"),
            "message": f"Requested auto-merge for reviewed, same-SHA candidate {candidate_sha[:12]}.",
            "github_pr": number,
        }
        if entry.get("full_ci_gate"):
            merge_log["full_ci_gate"] = entry["full_ci_gate"]
        write_activity_log(config, merge_log)
        changed = True
    return changed


def post_issue_comment(repo: str, issue_number: int, body: str) -> None:
    run_gh(["issue", "comment", str(issue_number), "--repo", repo, "--body", body])


def allowed_logins(config: dict[str, Any], task: dict[str, Any] | None = None) -> set[str]:
    mapping = (config.get("github_bus", {}) or {}).get("reviewers", {}) or {}
    values: set[str] = set()
    for handles in mapping.values():
        for handle in handles or []:
            values.add(handle)
    if task:
        for handle in mapping.get(task.get("reviewer"), []) or []:
            values.add(handle)
    return values


def comment_key(kind: str, item_id: int | str) -> str:
    return f"{kind}:{item_id}"


def resolve_task(
    status: dict[str, Any],
    task_id: str | None,
    fallback_task: dict[str, Any] | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    if task_id:
        normalized = task_id.strip()
        for item in status.get("tasks", []):
            if str(item.get("id")) == normalized:
                return str(item.get("id")), item
        lowered = normalized.lower()
        for item in status.get("tasks", []):
            if str(item.get("id") or "").lower() == lowered:
                return str(item.get("id")), item
    if fallback_task:
        return str(fallback_task.get("id")), fallback_task
    return task_id, None


def apply_bus_command(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    status: dict[str, Any],
    repo: str,
    command: GitHubCommand,
    actor: str,
    *,
    task: dict[str, Any] | None = None,
    issue_number: int | None = None,
) -> tuple[bool, str]:
    task_id, target_task = resolve_task(status, command.target or (task or {}).get("id"), fallback_task=task)
    changed = False
    reply = ""
    owner = str((target_task or task or {}).get("owner") or "").strip() or None
    reviewer = str((target_task or task or {}).get("reviewer") or "").strip() or None

    if command.verb == "approve" and target_task:
        if target_task.get("status") == "review":
            run_ai_status(
                config,
                "approve",
                task_id,
                f"GitHub approval bus approved via {'issue #' + str(issue_number) if issue_number else 'relay/webhook'} by @{actor}.",
                actor=reviewer,
                extra_env={"REVIEWED_SHA": str(target_task.get("candidate_sha") or "")},
            )
        else:
            run_ai_status(
                config,
                "reopen",
                task_id,
                f"GitHub approval bus approved via {'issue #' + str(issue_number) if issue_number else 'relay/webhook'} by @{actor}; resuming work.",
                actor=owner or reviewer,
            )
        reply = f"Applied `/approve` to `{task_id}`."
        changed = True
    elif command.verb == "deny" and target_task:
        if target_task.get("status") == "review":
            run_ai_status(
                config,
                "reopen",
                task_id,
                f"GitHub approval bus denied via {'issue #' + str(issue_number) if issue_number else 'relay/webhook'} by @{actor}; returning to implementation.",
                actor=reviewer or owner,
            )
        else:
            run_ai_status(
                config,
                "note",
                task_id,
                f"GitHub approval bus denial noted via {'issue #' + str(issue_number) if issue_number else 'relay/webhook'} by @{actor}.",
                actor=owner or reviewer,
            )
        reply = f"Recorded `/deny` for `{task_id}`."
        changed = True
    elif command.verb == "retry" and target_task:
        run_ai_status(
            config,
            "reopen",
            task_id,
            f"GitHub retry requested via {'issue #' + str(issue_number) if issue_number else 'relay/webhook'} by @{actor}.",
            actor=owner or reviewer,
        )
        queue_resume_for_task(config, target_task)
        reply = f"Queued retry for `{task_id}`."
        changed = True
    elif command.verb == "resume" and command.target:
        changed = queue_resume_for_agent(config, status, command.target)
        reply = f"Queued resume for `{command.target}`." if changed else f"No resumable task found for `{command.target}`."
    elif command.verb == "recheck" and target_task:
        entry = task_bus_entry(bus_state, task_id)
        entry["last_issue_hash"] = None
        entry["last_review_hash"] = None
        reply = f"Cleared cached GitHub sync hashes for `{task_id}`; it will be re-synced on the next poll."
        changed = True
    elif command.verb == "status":
        reply = task_summary_line(target_task or task or {"id": task_id or "-", "status": "unknown", "owner": "-", "reviewer": "-", "next": "-"})
    else:
        reply = f"Unsupported or incomplete command `{command.raw}`."

    if changed:
        write_activity_log(
            config,
            {
                "type": "github_issue_command_applied" if issue_number else "github_remote_command_applied",
                "task_id": task_id if target_task else (task or {}).get("id"),
                "message": f"Applied GitHub command `{command.raw}` from @{actor}.",
                "github_issue": issue_number,
            },
        )
    return changed, reply


def process_issue_command(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    status: dict[str, Any],
    repo: str,
    issue_number: int,
    task: dict[str, Any],
    command: GitHubCommand,
    actor: str,
) -> bool:
    changed, reply_text = apply_bus_command(
        config,
        bus_state,
        status,
        repo,
        command,
        actor,
        task=task,
        issue_number=issue_number,
    )
    reply = f"{COMMENT_MARKER}\n{reply_text}"

    if reply:
        post_issue_comment(repo, issue_number, reply)
    return changed


def task_summary_line(task: dict[str, Any]) -> str:
    return (
        f"Task `{task.get('id')}` is `{task.get('status')}`; "
        f"owner=`{task.get('owner')}`, reviewer=`{task.get('reviewer')}`, next={trim_text(task.get('next') or '-', 120)}"
    )


def queue_resume_for_task(config: dict[str, Any], task: dict[str, Any]) -> bool:
    target_agent = task.get("owner")
    if not target_agent:
        return False
    event = {
        "key": f"github-resume:{task['id']}:{target_agent}:{utc_now()}",
        "task_id": task.get("id"),
        "target_agent": target_agent,
        "reason": "github_retry",
        "task": {
            "id": task.get("id"),
            "artifacts": task.get("artifacts") or [],
            "next": task.get("next"),
        },
    }
    message = render_wakeup_message(config, event, target_agent)
    payload = {
        "event_id": f"github-{task['id']}-{_iso_now_dt().strftime('%Y%m%dT%H%M%SZ')}",
        "created_at": utc_now(),
        "event_key": event["key"],
        "task_id": task.get("id"),
        "target_agent": agent_config_for(config, target_agent)["id"],
        "target_display_name": target_agent,
        "provider": agent_config_for(config, target_agent).get("provider", target_agent),
        "reason": "github_retry",
        "message": message,
        "context_files": [relpath(path) for path in selected_shared_files(config)],
        "target_files": task.get("artifacts") or [],
        "metadata": {"task": {"id": task.get("id")}},
    }
    enqueue_event(config, payload)
    write_activity_log(
        config,
        {
            "type": "github_resume_queued",
            "task_id": task.get("id"),
            "target_agent": target_agent,
            "message": "Queued resume wake-up from GitHub approval bus.",
            "queue_event_id": payload["event_id"],
        },
    )
    return True


def queue_resume_for_agent(config: dict[str, Any], status: dict[str, Any], agent_name: str) -> bool:
    target = agent_name.strip().title()
    candidates = [
        task
        for task in status.get("tasks", [])
        if task.get("owner") == target and task.get("status") in {"todo", "in_progress", "review", "blocked"}
    ]
    if not candidates:
        return False
    prioritized = sorted(candidates, key=lambda task: (task.get("status") != "in_progress", task.get("last_update") or ""), reverse=False)
    return queue_resume_for_task(config, prioritized[0])


# A PR review can only move a task that is still inside the candidate
# lifecycle: approve needs `review`, reopen and notes act on a live candidate.
# Polling every PR the bus has ever tracked meant one serial `gh api
# .../pulls/<n>/reviews` per board task -- 147 of them for done tasks alone on
# 2026-09-22, ~2s each, inside the supervisor tick. That was the 104s stall the
# loop showed every poll interval, with nothing to act on at the end of it.
REVIEW_POLL_STATUSES = frozenset({"review", "integrating", "acceptance"})


COMMENT_POLL_SINCE_MARGIN = timedelta(minutes=10)


def comment_poll_since(bus_state: dict[str, Any]) -> str | None:
    """ISO `since` for the comments API, or None on the first sync.

    GitHub filters issue comments by `updated_at >= since`, so after the first
    full read each sync only has to look at what moved since the previous one.
    The margin covers clock skew between GitHub and this host and a comment
    updated during the previous sync; `processed_comment_ids` still de-dups
    anything the window re-delivers, so a generous margin costs nothing.
    """
    last = _parse_iso(bus_state.get("last_sync_at"))
    if last is None:
        return None
    return (last - COMMENT_POLL_SINCE_MARGIN).strftime("%Y-%m-%dT%H:%M:%SZ")


def poll_issue_comments(config: dict[str, Any], bus_state: dict[str, Any], status: dict[str, Any], repo: str) -> bool:
    changed = False
    seen = set(bus_state.get("processed_comment_ids", []))
    since = comment_poll_since(bus_state)
    since_query = f"&since={since}" if since else ""
    for task in status.get("tasks", []):
        # Issue commands (approve, reopen, note, resume) all act on a task that
        # is still open; a done task's issue thread is history.
        if str(task.get("status") or "").lower() == "done":
            continue
        entry = (bus_state.get("tasks", {}) or {}).get(task["id"]) or {}
        issue_ref = entry.get("ops_issue") or {}
        number = issue_ref.get("number")
        if not number:
            continue
        comments = gh_json(["api", f"repos/{repo}/issues/{number}/comments?per_page=100{since_query}"])
        if not isinstance(comments, list):
            continue
        allowed = allowed_logins(config, task)
        for comment in comments:
            comment_id = comment.get("id")
            if comment_id is None:
                continue
            key = comment_key("issue", comment_id)
            if key in seen:
                continue
            body = comment.get("body") or ""
            if COMMENT_MARKER in body:
                seen.add(key)
                continue
            actor = ((comment.get("user") or {}).get("login") or "").strip()
            if allowed and actor not in allowed:
                seen.add(key)
                continue
            command = parse_command(body)
            if not command:
                seen.add(key)
                continue
            process_issue_command(config, bus_state, status, repo, int(number), task, command, actor)
            seen.add(key)
            changed = True
    bus_state["processed_comment_ids"] = list(seen)
    return changed


def poll_pr_reviews(config: dict[str, Any], bus_state: dict[str, Any], status: dict[str, Any], repo: str) -> bool:
    changed = False
    seen = set(bus_state.get("processed_review_ids", []))
    for task in status.get("tasks", []):
        if str(task.get("status") or "").lower() not in REVIEW_POLL_STATUSES:
            continue
        entry = (bus_state.get("tasks", {}) or {}).get(task["id"]) or {}
        pr_ref = entry.get("review_pr") or {}
        number = pr_ref.get("number")
        if not number:
            continue
        reviews = gh_json(["api", f"repos/{repo}/pulls/{number}/reviews?per_page=100"])
        if not isinstance(reviews, list):
            continue
        allowed = allowed_logins(config, task)
        for review in reviews:
            review_id = review.get("id")
            if review_id is None:
                continue
            key = comment_key("review", review_id)
            if key in seen:
                continue
            actor = ((review.get("user") or {}).get("login") or "").strip()
            if allowed and actor not in allowed:
                seen.add(key)
                continue
            state_value = str(review.get("state") or "").upper()
            body = trim_text(review.get("body"), 240)
            # 只有對此 HEAD 的指定 reviewer 才能用既有 /resume 原負責人。
            # 一般 review 或對其他版本的裁決均不可改動原候選。
            if review.get("commit_id") != task.get("candidate_sha"):
                verification = entry.get("owner_verification") or {}
                identity = verification.get("identity") or {}
                command = parse_command(review.get("body") or "")
                if (state_value == "COMMENTED" and actor and actor in reviewer_handles(config, task)
                        and command and command.verb == "resume" and command.target == task.get("owner")
                        and identity and identity == drift_identity(task, repo, number, str(review.get("commit_id") or ""))):
                    verification.setdefault("requested_by", actor)
                    changed = True
                seen.add(key)
                continue
            if state_value == "APPROVED":
                if task.get("status") != "review" or not review.get("commit_id"):
                    seen.add(key)
                    continue
                run_ai_status(
                    config,
                    "approve",
                    task["id"],
                    f"GitHub PR approved via PR #{number} by @{actor}.",
                    actor=str(task.get("reviewer") or "").strip() or None,
                    extra_env={"REVIEWED_SHA": str(review["commit_id"])},
                )
                write_activity_log(config, {"type": "github_candidate_approved", "task_id": task["id"], "message": f"PR #{number} approved by @{actor}.", "github_pr": number})
                changed = True
            elif state_value == "CHANGES_REQUESTED":
                detail = f"GitHub PR requested changes via PR #{number} by @{actor}."
                if body:
                    detail += f" {body}"
                run_ai_status(
                    config,
                    "reopen",
                    task["id"],
                    detail,
                    actor=str(task.get("reviewer") or task.get("owner") or "").strip() or None,
                )
                write_activity_log(config, {"type": "github_review_changes_requested", "task_id": task["id"], "message": detail, "github_pr": number})
                changed = True
            elif state_value == "COMMENTED":
                note = f"GitHub PR comment via PR #{number} by @{actor}."
                if body:
                    note += f" {body}"
                run_ai_status(
                    config,
                    "note",
                    task["id"],
                    note,
                    actor=str(task.get("reviewer") or task.get("owner") or "").strip() or None,
                )
                changed = True
            seen.add(key)
    bus_state["processed_review_ids"] = list(seen)
    return changed


def sync_outbound(config: dict[str, Any], bus_state: dict[str, Any], status: dict[str, Any], runtime_state: dict[str, Any], repo: str) -> bool:
    changed = False
    blocked_tasks = {task.get("id"): task for task in status.get("tasks", []) if task.get("status") == "blocked"}
    candidate_tasks = [
        task for task in status.get("tasks", []) if task.get("status") in {"review", "integrating"}
    ]

    blocker_by_task = {item.get("task_id"): item for item in status.get("blockers", []) if item.get("status") == "open"}

    for task in candidate_tasks:
        try:
            changed = upsert_review_pr(config, bus_state, status, repo, task) or changed
        except GitHubBusError as exc:
            write_activity_log(
                config,
                {
                    "type": "github_review_pr_failed",
                    "task_id": task.get("id"),
                    "message": trim_text(str(exc), 600),
                    "github_repo": repo,
                },
            )
            _record_sync_failure(exc)
            if isinstance(exc, GitHubBusOffline) and _SYNC_FAILURES.get() is not None:
                raise

    for task_id, task in blocked_tasks.items():
        blocker = blocker_by_task.get(task_id)
        reason = blocker.get("message") if blocker else (task.get("next") or "Task is blocked")
        details = f"Waiting for: {blocker.get('waiting_for')}" if blocker else (task.get("waiting_for") or "-")
        try:
            changed = upsert_ops_issue(config, bus_state, repo, task, reason, details) or changed
        except GitHubBusError as exc:
            write_activity_log(
                config,
                {
                    "type": "github_ops_issue_failed",
                    "task_id": task.get("id"),
                    "message": trim_text(str(exc), 600),
                    "github_repo": repo,
                },
            )
            _record_sync_failure(exc)
            if isinstance(exc, GitHubBusOffline) and _SYNC_FAILURES.get() is not None:
                raise

    if (config.get("github_bus", {}) or {}).get("close_resolved_issues", True):
        for task_id, entry in bus_state.get("tasks", {}).items():
            if task_id in blocked_tasks:
                continue
            if entry.get("ops_issue") and entry["ops_issue"].get("state") != "closed":
                task = next((item for item in status.get("tasks", []) if item.get("id") == task_id), None)
                reason = f"Task status is now `{task.get('status')}`." if task else "Task no longer requires an ops issue."
                changed = close_ops_issue(config, entry, task_id, reason, repo) or changed

    return changed


def should_skip_for_offline_backoff(
    config: dict[str, Any],
    bus_state: dict[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    offline_until = _parse_iso(bus_state.get("offline_until"))
    if not offline_until:
        return False
    current = now if now is not None else _iso_now_dt()
    return current < offline_until


def mark_offline(config: dict[str, Any], bus_state: dict[str, Any], error: str) -> None:
    backoff = int((config.get("github_bus", {}) or {}).get("offline_backoff_seconds", 300))
    bus_state["offline_until"] = (_iso_now_dt() + timedelta(seconds=backoff)).isoformat().replace("+00:00", "Z")
    if bus_state.get("last_error") != error:
        write_activity_log(config, {"type": "github_bus_offline", "message": error})
    bus_state["last_error"] = error


def integrates_cleanly_with_dev(
    config: dict[str, Any], candidate_sha: str, integration_ref: str = "origin/dev"
) -> tuple[bool, str]:
    """Does this candidate still pass once it sits on top of current dev?

    The green CI recorded against a candidate describes that candidate's own
    head. dev moves underneath it, and the gates above cannot see that: on
    2026-08-17, #1461 (permission_broker.py) and #1462 (common.py) shared no
    changed file at all, each merged green 45 seconds apart, and together broke
    dev -- one's new test called a function whose contract the other had
    changed. No file-overlap heuristic sees that shape; only running the suite
    with both changes applied does.

    Reconstructed, it costs 13 seconds locally and no GitHub CI quota at all,
    which is why this is done here rather than by requiring every branch to be
    up to date -- that re-runs the full product suite per rebase, and this repo
    is already being rate-limited on action downloads.

    Scope is the orchestrator suite. Product changes are not covered and do not
    need to be: they go through the full pipeline on GitHub. This closes the
    tool-only fast path, which is where the collision happened.
    """
    try:
        repo_root = config_path(config, "status_file").parent
    except KeyError as exc:
        # A gate must never be the reason something else fails. If this check
        # cannot even locate the repository, it abstains rather than blocking.
        return True, f"pre-merge check skipped: {exc}"
    tools_dir = "tools/development-orchestrator"
    with tempfile.TemporaryDirectory(prefix="premerge-") as tmpdir:
        tree = Path(tmpdir) / "candidate"
        add = _git(repo_root, "worktree", "add", "--detach", str(tree), integration_ref)
        if add.returncode != 0:
            # Never block a merge because the check itself could not run.
            return True, f"pre-merge check skipped: {trim_text(add.stderr, 200)}"
        try:
            # core.hooksPath=/dev/null: this merge exists only to answer "does
            # the candidate integrate," inside a scratch worktree nobody pushes
            # from. The real merge to GitHub is `gh pr merge --squash`, which
            # runs server-side and never sees this repo's hooks at all. Without
            # this, the auto-generated "Merge <sha> into HEAD" commit message
            # (no Task-ID trailer) trips the repo's own commit-msg hook, and a
            # hook rejection reads back as "candidate does not merge cleanly" --
            # a false conflict on a candidate that never actually conflicted.
            merged = _git(tree, "-c", "core.hooksPath=/dev/null", "merge", "--no-edit", candidate_sha)
            if merged.returncode != 0:
                merge_output = f"{merged.stdout}\n{merged.stderr}"
                if "CONFLICT" in merge_output:
                    return False, f"candidate does not merge into {integration_ref} cleanly"
                # Some other failure (bad ref, git internal error, etc). This
                # is not evidence of a conflict, so the gate abstains rather
                # than reporting one that was never found.
                return True, f"pre-merge check skipped: merge into {integration_ref} failed: {trim_text(merge_output, 200)}"
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
                cwd=str(tree / tools_dir),
                capture_output=True,
                text=True,
                timeout=900,
                env={**os.environ, "ORCH_STATUS_ROOT": str(tree)},
            )
            if proc.returncode != 0:
                tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-8:])
                return False, f"orchestrator suite fails on top of {integration_ref}:\n{tail}"
            summary = next(
                (ln for ln in (proc.stderr or "").splitlines() if ln.startswith("Ran ")), "suite passed"
            )
            return True, f"{summary} on top of {integration_ref}"
        except (OSError, subprocess.SubprocessError) as exc:
            return True, f"pre-merge check skipped: {type(exc).__name__}: {exc}"
        finally:
            _git(repo_root, "worktree", "remove", "--force", str(tree))


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False, timeout=180
    )


@dataclass(frozen=True)
class GitHubSyncResult:
    changed: bool
    status: str  # "succeeded" | "skipped" | "offline" | "failed" | "disabled"
    reason: str | None = None
    error: str | None = None


def github_sync_skip_reason(config: dict[str, Any]) -> str | None:
    """Return why sync_github_bus_result will return without calling GitHub."""
    bus_cfg = config.get("github_bus", {}) or {}
    if not bus_cfg.get("enabled", False):
        return "disabled"
    try:
        bus_state = load_bus_state(config)
    except KeyError:
        return None
    if should_skip_for_offline_backoff(config, bus_state):
        return "offline_backoff"
    last_sync = _parse_iso(bus_state.get("last_sync_at"))
    interval = int(bus_cfg.get("poll_interval_seconds", 30))
    if last_sync and (_iso_now_dt() - last_sync).total_seconds() < interval:
        return "poll_interval"
    return None


def sync_github_bus_result(
    config: dict[str, Any],
    runtime_state: dict[str, Any],
    *,
    before_sync: Callable[[], None] | None = None,
) -> GitHubSyncResult:
    bus_cfg = config.get("github_bus", {}) or {}
    if not bus_cfg.get("enabled", False):
        return GitHubSyncResult(False, "disabled", reason="disabled")

    bus_state = load_bus_state(config)
    now = _iso_now_dt()
    if should_skip_for_offline_backoff(config, bus_state, now=now):
        return GitHubSyncResult(
            False,
            "skipped",
            reason="offline_backoff",
            error=bus_state.get("last_error"),
        )

    last_sync = _parse_iso(bus_state.get("last_sync_at"))
    interval = int(bus_cfg.get("poll_interval_seconds", 30))
    if last_sync and (now - last_sync).total_seconds() < interval:
        return GitHubSyncResult(False, "skipped", reason="poll_interval")

    if before_sync is not None:
        before_sync()

    repo = infer_repo_slug(config, bus_state)
    if not repo:
        error = "Could not infer GitHub repo slug from config or git remote."
        mark_offline(config, bus_state, error)
        save_bus_state(config, bus_state)
        return GitHubSyncResult(False, "offline", reason="missing_repo", error=error)

    status = load_status(config)
    bus_state["repo"] = repo

    failures: list[tuple[str, str]] = []
    token = _SYNC_FAILURES.set(failures)
    changed = False
    try:
        changed = sync_outbound(config, bus_state, status, runtime_state, repo) or changed
        status = load_status(config)
        changed = reconcile_candidate_lifecycle(config, bus_state, status, repo) or changed
        status = load_status(config)
        changed = poll_pr_reviews(config, bus_state, status, repo) or changed
        status = load_status(config)
        changed = reconcile_candidate_lifecycle(config, bus_state, status, repo) or changed
        status = load_status(config)
        changed = trigger_candidate_full_ci(config, bus_state, status, repo) or changed
        status = load_status(config)
        changed = request_candidate_auto_merge(config, bus_state, status, repo) or changed
        status = load_status(config)
        changed = poll_issue_comments(config, bus_state, status, repo) or changed
        status = load_status(config)
        offline_msgs = [msg for kind, msg in failures if kind == "offline"]
        error_msgs = [msg for kind, msg in failures if kind != "offline"]
        if offline_msgs:
            mark_offline(config, bus_state, offline_msgs[0])
            save_bus_state(config, bus_state)
            return GitHubSyncResult(changed, "offline", reason="offline", error=offline_msgs[0])
        if error_msgs:
            bus_state["offline_until"] = None
            bus_state["last_error"] = None
            save_bus_state(config, bus_state)
            return GitHubSyncResult(changed, "failed", reason="error", error=error_msgs[0])
        bus_state["offline_until"] = None
        bus_state["last_error"] = None
        save_bus_state(config, bus_state)
        return GitHubSyncResult(changed, "succeeded")
    except GitHubBusOffline as exc:
        error = str(exc)
        mark_offline(config, bus_state, error)
        save_bus_state(config, bus_state)
        return GitHubSyncResult(changed, "offline", reason="offline", error=error)
    except Exception as exc:  # pragma: no cover - defensive bus isolation
        error = f"GitHub bus error: {trim_text(str(exc), 600)}"
        mark_offline(config, bus_state, error)
        save_bus_state(config, bus_state)
        return GitHubSyncResult(changed, "offline", reason="error", error=error)
    finally:
        _SYNC_FAILURES.reset(token)


def sync_github_bus(config: dict[str, Any], runtime_state: dict[str, Any]) -> bool:
    return sync_github_bus_result(config, runtime_state).changed


if __name__ == "__main__":
    raise SystemExit("Use sync_github_bus() from tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py")
