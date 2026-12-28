#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

STATUS_AUTHORITY_VERSION = "2026-08-02.v1"
STATUS_AUTHORITY_HANDSHAKE = "ORCH-STATUS-AUTHORITY-003"

ROOT = Path(
    os.environ.get("AI_STATUS_ROOT")
    or os.environ.get("ORCH_STATUS_ROOT")
    or Path(__file__).resolve().parents[3]
).resolve()

_SCRIPT_DIR = Path(__file__).resolve().parent
_TOOL_ROOT = _SCRIPT_DIR.parent
if str(_TOOL_ROOT) not in sys.path:
    sys.path.insert(0, str(_TOOL_ROOT))

from control_plane.usecases.task_board_commands import (  # noqa: E402
    TaskBoardCommandExecutor as BoardExecutor,
    TaskBoardCommandRuntime,
)
from control_plane.infra.review_source import task_is_dispatch_eligible_for_agent
from control_plane.domain.task_records import validate_task_eligibility
from control_plane.domain.handoff_context import validate_next_text
from control_plane.domain.bounded_continuation import (  # noqa: E402
    build_continuation_task_spec,
    continuation_task_id,
    plan_bounded_continuation,
    validate_continuation_gaps,
    validate_continuation_metadata,
)
from control_plane.domain.dispatch_policy import (
    ReadyDispatchPolicy,
    acceptance_review_snapshot,
    dependencies_satisfied,
    external_gate_idle_escalation,
    pending_acceptance_review,
)
from control_plane.usecases.chair_review_policy import (  # noqa: E402
    blocked_task_holds_delivery,
)
from control_plane.domain.unblock_resolution import (  # noqa: E402
    MERGED_RUNTIME_ACCEPTANCE_READY,
    merged_acceptance_resume_identity,
    parent_resume_blocker,
)
from control_plane.domain.chair_policy import (  # noqa: E402
    CANDIDATE_CI_RECOVERED,
    CANDIDATE_CI_REPAIR,
    CANDIDATE_CI_RECOVERY_IDENTITY_KEYS,
    HANDOFF_KEYS,
    blocked_reviewed_candidate as _blocked_reviewed_candidate,
    candidate_ci_recovery_identity,
    candidate_ci_repair_context,
    candidate_handoff_identity,
    open_blocker_fingerprint,
    repair_dispatch_current,
)


STATUS_FILE = ROOT / "ai-status.json"
LOG_FILE = ROOT / "ai-activity-log.jsonl"
TASK_ARCHIVE_FILE = ROOT / "ai-task-archive.jsonl"
CURRENT_WORK_FILE = ROOT / "current-work.md"
DASHBOARD_DIR = ROOT / "tools" / "development-orchestrator" / "dashboard"

# 只有外層管理器在該次 runtime 註冊 supervisor-plan。CLI 參數、環境變數及
# 直接呼叫 handler 都不能取代這筆有 revision 檢查的交易。
_board_command = ContextVar("board_command", default=None)


class TaskBoardCommandExecutor(BoardExecutor):
    def execute_with_result(self, command: str, args: list[str]) -> Any:
        token = _board_command.set(command)
        try:
            return super().execute_with_result(command, args)
        finally:
            _board_command.reset(token)


KNOWN_AGENTS = {
    "Antigravity2": {
        "capability_lane": ["spec-review", "acceptance", "api-implementation", "critique"],
        "default_branch": "feat/antigravity2-review",
        "target_workload": 0,
    },
    "Claude": {
        "capability_lane": ["governance-review", "architecture-arbitration", "control-plane"],
        "default_branch": "feat/claude-governance-review",
        "target_workload": 15,
    },
    "Claude2": {
        "capability_lane": ["integration", "api-implementation", "adapter-execution", "acceptance"],
        "default_branch": "feat/claude2-integration-slices",
        "target_workload": 20,
    },
    "Gemini": {
        "capability_lane": ["runtime-packaging", "ci-cd", "infra", "worker-ops"],
        "default_branch": "feat/gemini-runtime-infra",
        "target_workload": 20,
    },
    "Gemini2": {
        "capability_lane": ["runtime-packaging", "ci-cd", "infra", "worker-ops"],
        "default_branch": "feat/gemini2-runtime-infra",
        "target_workload": 20,
    },
    "Codex": {
        "capability_lane": ["contracts", "schema", "state-system", "acceptance"],
        "default_branch": "feat/codex-phase1-architecture",
        "target_workload": 30,
    },
    "Codex2": {
        "capability_lane": ["contracts", "schema", "state-system", "acceptance"],
        "default_branch": "feat/codex2-parallel-worker",
        "target_workload": 15,
    },
    "Copilot": {
        "capability_lane": ["research-ingest", "external-search", "spec-review", "critique"],
        "default_branch": "feat/copilot-spec-critique",
        "target_workload": 15,
    },
    "Pi": {
        "capability_lane": ["api-implementation", "contracts", "schema", "acceptance"],
        "default_branch": "feat/pi-parallel-worker",
        "target_workload": 15,
    },
    "Antigravity": {
        "capability_lane": ["spec-review", "acceptance", "api-implementation", "critique"],
        "default_branch": "feat/antigravity-review",
        "target_workload": 15,
    },
}

AGENT_ALIASES = {
    "agy2": "Antigravity2",
    "antigravity2": "Antigravity2",
    "copilot": "Copilot",
    "copilot host": "Copilot",
    "copilot_host": "Copilot",
    "claude2": "Claude2",
    "claude 2": "Claude2",
    "gemini2": "Gemini2",
    "gemini 2": "Gemini2",
    "codex2": "Codex2",
    "codex 2": "Codex2",
    "antigravity": "Antigravity",
    "agy": "Antigravity",
}

STATUS_LABELS = {
    "backlog": "backlog",
    "todo": "todo",
    "in_progress": "in_progress",
    "review": "review",
    "integrating": "integrating",
    "acceptance": "acceptance",
    "blocked": "blocked",
    "done": "done",
}

VALID_EXECUTION_MODES = {
    "discussion_planning",
    "supervisor_managed_execution",
}

DEPENDENCY_DONE_STATUSES = {"done"}
EXTERNAL_TASK_PREFIXES = {"OC", "RS", "LP", "OSS", "SPIKE"}
FIRST_PROMPT_PRIORITY = [
    "AI_COLLABORATION_GUIDE.md",
    "ai-status.json",
    "current-work.md",
    "SUPERVISOR_OPERATING_MODEL.md",
    "MULTI_LLM_CONSENSUS_WORKFLOW.md",
    "PHASE1_DISCUSSION_ASSIGNMENTS.md",
    "CANONICAL_DOCUMENT_MAP.md",
    "phase1_prd_detailed_v1.md",
    "phase1_system_analysis_v1.md",
    "phase1_service_contracts_v1.md",
    "phase1_migration_plan_v1.md",
]
OPTIONAL_CURRENT_WORK_REFERENCES = (
    ("SUPERVISOR_OPERATING_MODEL.md", "Supervisor operating model"),
    ("MULTI_LLM_CONSENSUS_WORKFLOW.md", "Consensus workflow"),
    ("PHASE1_DISCUSSION_ASSIGNMENTS.md", "Discussion assignments"),
    ("LLM_READOUT_TEMPLATE.md", "Readout template"),
    ("LLM_CROSS_REVIEW_TEMPLATE.md", "Cross-review template"),
    ("PHASE1_CONSENSUS_PACKET_TEMPLATE.md", "Consensus packet template"),
    ("CANONICAL_DOCUMENT_MAP.md", "Canonical map"),
    ("PHASE1_OPEN_QUESTIONS.md", "Open questions"),
)
NON_CANONICAL_LAYER_FILES = {
    "ai-activity-log.jsonl",
    "current-work.md",
    "tools/development-orchestrator/dashboard/index.html",
}
LOG_ENTRY_START_RE = re.compile(r'(?=\{"(?:ts|timestamp)"\s*:)')


def _jsonl_lock_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.lock")


@contextmanager
def _hold_jsonl_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = _jsonl_lock_path(path).open("a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _append_jsonl_line(path: Path, line: str) -> None:
    payload = (line + "\n").encode("utf-8")
    with _hold_jsonl_lock(path):
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            written = 0
            while written < len(payload):
                chunk = os.write(fd, payload[written:])
                if chunk == 0:
                    raise OSError(f"short write while appending {path}")
                written += chunk
        finally:
            os.close(fd)


def _normalize_log_entry(entry: dict[str, Any]) -> dict[str, Any]:
    if "ts" not in entry and entry.get("timestamp"):
        entry["ts"] = entry["timestamp"]
    if "message" not in entry and entry.get("summary"):
        entry["message"] = entry["summary"]
    if "type" not in entry and entry.get("action"):
        entry["type"] = entry["action"]
    return entry


def _decode_log_line(line: str) -> list[dict[str, Any]]:
    cleaned = line.replace("\x00", "").strip()
    if not cleaned:
        return []
    try:
        entry = json.loads(cleaned)
        return [_normalize_log_entry(entry)] if isinstance(entry, dict) else []
    except json.JSONDecodeError:
        starts = [match.start() for match in LOG_ENTRY_START_RE.finditer(cleaned)]
        if not starts:
            return []
        starts.append(len(cleaned))
        entries: list[dict[str, Any]] = []
        for index, start in enumerate(starts[:-1]):
            fragment = cleaned[start:starts[index + 1]].strip()
            try:
                entry = json.loads(fragment)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                entries.append(_normalize_log_entry(entry))
        return entries


def default_canonical_document_layers() -> dict[str, list[str]]:
    layers = _project_profile().get("canonical_document_layers")
    if layers:
        return {str(k): [str(x) for x in v] for k, v in layers.items()}
    return {
        "L0 Collaboration": [
            "AI_COLLABORATION_GUIDE.md",
            "ai-status.json",
        ],
        "L1 Product Truth": [
            "phase1_system_analysis_v1.md",
            "docs/02-architecture/phase1-operational-sa-gap-supplement-20260429.md",
            "phase1_prd_detailed_v1.md",
            "phase1_service_contracts_v1.md",
            "phase1_migration_plan_v1.md",
        ],
        "L1.5 Accepted System Design Decisions": [
            "docs/01-decisions/SD-DP-20260422-001-phase1-entry-and-receipt-topology.md",
            "docs/01-decisions/SD-DP-20260422-002-identity-cutover-topology.md",
            "docs/01-decisions/SD-DP-20260422-003-design-truth-supersession-rule.md",
            "docs/01-decisions/SD-DP-20260429-001-plane-separation-auth-matrix.md",
            "docs/02-architecture/phase1-operational-system-design-blueprint-20260429.md",
        ],
        "L2 Execution Rules": [
            "phase1_llm_dev_pack_extracted/phase1_llm_dev_pack/README.md",
            "phase1_llm_dev_pack_extracted/phase1_llm_dev_pack/00_source_of_truth_and_glossary.md",
            "phase1_llm_dev_pack_extracted/phase1_llm_dev_pack/01_decision_tables.md",
            "phase1_llm_dev_pack_extracted/phase1_llm_dev_pack/02_acceptance_scenarios_gherkin.md",
            "phase1_llm_dev_pack_extracted/phase1_llm_dev_pack/03_api_examples_and_error_contracts.md",
            "phase1_llm_dev_pack_extracted/phase1_llm_dev_pack/05_engineering_conventions_and_ai_dev_playbook.md",
            "phase1_db_migration_extracted/README.md",
        ],
    }


def flatten_canonical_document_layers(layers: dict[str, list[str]]) -> list[str]:
    flattened: list[str] = []
    for documents in layers.values():
        for document in documents:
            if document not in flattened:
                flattened.append(document)
    return flattened


def sync_canonical_document_metadata(state: dict[str, Any]) -> None:
    default_layers = default_canonical_document_layers()
    layers = state.get("canonical_document_layers")
    if not isinstance(layers, dict) or not layers:
        layers = default_layers
    else:
        normalized_layers: dict[str, list[str]] = {}
        for key, value in layers.items():
            if isinstance(value, list):
                normalized_layers[str(key)] = [
                    str(item)
                    for item in value
                    if str(item).strip() and str(item) not in NON_CANONICAL_LAYER_FILES
                ]
        if not normalized_layers:
            normalized_layers = default_layers
        merged_layers: dict[str, list[str]] = {}
        for key, documents in default_layers.items():
            merged_layers[key] = list(documents)
            for document in normalized_layers.get(key, []):
                if document not in merged_layers[key]:
                    merged_layers[key].append(document)
        for key, documents in normalized_layers.items():
            if key not in merged_layers:
                merged_layers[key] = list(documents)
        layers = merged_layers
    state["canonical_document_layers"] = layers
    state["canonical_files"] = flatten_canonical_document_layers(layers)


def canonical_file_set(state: dict[str, Any]) -> set[str]:
    sync_canonical_document_metadata(state)
    return {
        str(item)
        for item in state.get("canonical_files", [])
        if str(item).strip()
    }


def canonical_tier_labels(state: dict[str, Any]) -> list[str]:
    sync_canonical_document_metadata(state)
    layers = state.get("canonical_document_layers", {})
    return [f"`{name}`" for name in layers]


def human_join(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def build_onboarding_prompt(state: dict[str, Any]) -> str:
    canonical_files = canonical_file_set(state)
    prompt_files = [
        item
        for item in FIRST_PROMPT_PRIORITY
        if item in canonical_files or (ROOT / item).exists()
    ]
    if not prompt_files:
        prompt_files = FIRST_PROMPT_PRIORITY[:3]

    parts = [f"Read {human_join(prompt_files)} first."]
    parts.append("Use current-work.md only as a human summary view.")
    parts.append("Use ai-activity-log.jsonl only when you need recent history.")
    parts.append("Treat generated views as derived from machine-readable state.")
    if state.get("execution_mode") == "discussion_planning":
        discussion_artifacts = state.get("discussion_artifacts", {})
        starter_draft = discussion_artifacts.get(
            "starter_draft",
            "docs/02-architecture/consensus/phase1/starter-draft.md",
        )
        parts.append(
            "Before implementation fan-out, submit a structured readout covering non-negotiables, source of truth, "
            "state machine constraints, open questions, and implementation impact."
        )
        parts.append(
            f"Use {starter_draft} as the shared working draft, "
            "LLM_READOUT_TEMPLATE.md for your readout, and LLM_CROSS_REVIEW_TEMPLATE.md for cited review rounds."
        )
        parts.append("Do not create supervisor tasks until the consensus packet is accepted by the human.")
    else:
        parts.append("Follow the canonical lifecycle backlog/todo -> in_progress -> review -> integrating -> acceptance -> done.")
        parts.append("Use tools/development-orchestrator/bin/ai-status.sh for every state change.")
    return " ".join(parts)


def read_repo_text(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def has_required_snippets(path: str, snippets: list[str]) -> tuple[bool, list[str]]:
    full_text = read_repo_text(path)
    missing = [snippet for snippet in snippets if snippet not in full_text]
    return not missing, missing


def build_doc_sync_audit_report(state: dict[str, Any]) -> tuple[bool, list[str]]:
    checks = [
        (
            "Operational execution packet cites both accepted operational supplements",
            "docs/03-runbooks/phase1-operational-blueprint-execution-packet-20260429.md",
            [
                "docs/02-architecture/phase1-operational-sa-gap-supplement-20260429.md",
                "docs/02-architecture/phase1-operational-system-design-blueprint-20260429.md",
            ],
        ),
        (
            "Execution task board records the operational packet -> ai-status materialization path",
            "docs/03-runbooks/execution-next-wave-task-board.md",
            [
                "docs/03-runbooks/phase1-operational-blueprint-execution-packet-20260429.md",
                "materialized into `ai-status.json`",
                "`OPX-ID-*`",
                "`OPX-MD-*`",
                "`OPX-IN-*`",
                "`OPX-DP-*`",
                "`OPX-CM-*`",
                "`OPX-GV-*`",
            ],
        ),
        (
            "Canonical map links the controlled sync path from supplements to packet, task board, and code-backed audit",
            "CANONICAL_DOCUMENT_MAP.md",
            [
                "docs/01-decisions/SD-DP-20260429-001-plane-separation-auth-matrix.md",
                "## 6. Controlled Sync Path",
                "docs/03-runbooks/phase1-operational-blueprint-execution-packet-20260429.md",
                "docs/03-runbooks/execution-next-wave-task-board.md",
                "docs/00-context/current-system-blueprint-alignment-audit-20260421.md",
            ],
        ),
        (
            "Docs index exposes one entry point for truth docs, packets, and audits",
            "docs/README.md",
            [
                "docs/01-decisions/SD-DP-20260429-001-plane-separation-auth-matrix.md",
                "## Decision-To-Backlog Sync Path",
                "CANONICAL_DOCUMENT_MAP.md",
                "docs/03-runbooks/phase1-operational-blueprint-execution-packet-20260429.md",
                "docs/00-context/current-system-blueprint-alignment-audit-20260421.md",
            ],
        ),
    ]

    lines = ["Decision-to-backlog/code-to-doc sync audit"]
    success = True
    for label, path, snippets in checks:
        ok, missing = has_required_snippets(path, snippets)
        if ok:
            lines.append(f"OK   {label} [{path}]")
            continue
        success = False
        lines.append(f"FAIL {label} [{path}]")
        for snippet in missing:
            lines.append(f"  missing: {snippet}")

    sync_canonical_document_metadata(state)
    expected_canonical = {
        "docs/02-architecture/phase1-operational-sa-gap-supplement-20260429.md",
        "docs/02-architecture/phase1-operational-system-design-blueprint-20260429.md",
        "docs/01-decisions/SD-DP-20260429-001-plane-separation-auth-matrix.md",
    }
    canonical_files = canonical_file_set(state)
    missing_canonical = sorted(expected_canonical - canonical_files)
    if missing_canonical:
        success = False
        lines.append("FAIL Canonical document layers are missing operational supplements/decisions in ai-status metadata")
        for path in missing_canonical:
            lines.append(f"  missing: {path}")
    else:
        lines.append("OK   Canonical document layers include the operational supplements and accepted decision layer [ai-status.json]")

    return success, lines


def integration_trunk() -> str:
    """The branch a merged candidate must be reachable from."""
    for name in ("config.local.json", "config.json"):
        path = ROOT / ".orchestrator" / name
        try:
            if not path.exists():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            branch = ((data.get("github_bus") or {}) if isinstance(data, dict) else {}).get(
                "default_branch"
            )
            if branch:
                return str(branch)
        except (OSError, ValueError):
            continue
    return "dev"


def merge_reachability(commit_hash: str) -> str:
    """Is `commit_hash` reachable from the integration trunk?

    Returns `verified`, `unreachable`, or `unknown`.

    Recording a commit is not the same as landing it. Twenty of fifty recorded
    delivery SHAs were not ancestors of `dev` -- most from squash-merge, which
    rewrites the SHA, but at least one task was `done` with nothing on any
    branch. `git_commit_exists` cannot tell those apart: a commit on a deleted
    branch still exists as an object.

    `unknown` is a real answer and must not be treated as failure. The trunk ref
    is often absent in a worker's worktree, and blocking a completion on a ref
    that was simply never fetched would stall the fleet for a bookkeeping check.
    """
    sha = commit_hash.strip()
    if not sha or sha == "not_applicable":
        return "unknown"
    trunk = integration_trunk()
    for ref in (f"origin/{trunk}", trunk):
        probe = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=str(ROOT), text=True, capture_output=True,
        )
        if probe.returncode != 0:
            continue
        if not git_commit_exists(sha):
            return "unknown"
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, ref],
            cwd=str(ROOT), text=True, capture_output=True,
        )
        return "verified" if result.returncode == 0 else "unreachable"
    return "unknown"


def resolve_full_commit_sha(commit_hash: str) -> str | None:
    """Resolve any commit-ish to its full 40-character SHA, or None.

    `git rev-parse --verify` accepts abbreviations, and for years this module
    only asked it whether the commit existed and then stored whatever string
    the caller happened to pass. On 2026-09-16 a handoff passed a 9-character
    SHA, so `candidate_sha` was recorded as `e343eb582` while GitHub reports
    `headRefOid` as the full 40 characters. Every downstream comparison is an
    exact string equality, so the task's own pull request stopped matching it:
    `candidate_pr_for_task` returned None, and both candidate reconciliation
    and auto-merge skipped the task at `if not number: continue`. It sat in
    `integrating` with an approved candidate and a blank `ci_status` while its
    CI had in fact already run. It was the only one of 166 board tasks whose
    candidate SHA was not full length.

    Exact equality is the right comparison and must stay: it is what makes
    "the reviewed SHA is the merged SHA" provable, and loosening it to a
    prefix match would weaken the lineage guarantee the candidate transaction
    is built on. What was wrong is the write, not the comparison, so the fix
    belongs here, at the point the value enters machine truth.
    """
    text = str(commit_hash or "").strip()
    if not text:
        return None
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{text}^{{commit}}"],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        return None
    resolved = result.stdout.strip()
    return resolved or None


def git_commit_exists(commit_hash: str) -> bool:
    return resolve_full_commit_sha(commit_hash) is not None


def commit_sha_differs(candidate_sha: str, head_sha: str) -> bool:
    """Whether head_sha names a genuinely different commit than candidate_sha.

    The caller acts on a True by invalidating a completed review and clearing
    its evidence, so this answers False whenever the two cannot be compared
    with confidence. An abbreviation on either side, or a commit this clone
    has not fetched, must never be what destroys an approval.
    """
    left = str(candidate_sha or "").strip().lower()
    right = str(head_sha or "").strip().lower()
    if not left or not right or left == right:
        return False
    full_left = resolve_full_commit_sha(left) or left
    full_right = resolve_full_commit_sha(right) or right
    if full_left == full_right:
        return False
    if len(left) != len(right) and (
        full_right.startswith(full_left) or full_left.startswith(full_right)
    ):
        return False
    return True


CANDIDATE_CI_STATUSES = {"queued", "running", "success", "failure", "merge_conflict", "closed"}
LEGACY_INTEGRATION_FIELDS = {
    "integration_status",
    "integration_recorded_at",
    "required_integration_status",
    "required_evidence_fields",
    "merged_ref",
    "commit_hash",
    "commit_subject",
    "commit_agent",
    "commit_reviewer",
    "commit_recorded_at",
    "push_remote",
    "push_branch",
    "push_ref",
    "push_commit",
    "push_recorded_at",
    "dev_deploy_run_url",
    "dev_deploy_sha",
    "dev_deploy_source_ref",
}
RELEASE_ACCEPTANCE_FIELDS = frozenset(
    {
        "dev_deploy_run_url",
        "dev_deploy_sha",
        "operational_acceptance_run_url",
        "operational_acceptance_sha",
        "gap_g1_g8_evidence",
    }
)


def candidate_required(task: dict[str, Any]) -> bool:
    return task.get("mutates_canonical") is not False


def required_acceptance(task: dict[str, Any]) -> list[str]:
    values = task.get("required_acceptance") or []
    if not isinstance(values, list):
        return []
    return [str(value).strip() for value in values if str(value).strip()]


def acceptance_complete(task: dict[str, Any]) -> bool:
    evidence = task.get("acceptance_evidence") or {}
    if not isinstance(evidence, dict):
        return False
    return all(str(evidence.get(name) or "").strip() for name in required_acceptance(task))


def validate_task_spec(task: dict[str, Any]) -> None:
    """Reject task records that cannot safely enter the candidate lifecycle."""
    task_id = str(task.get("id") or "<unknown>")
    task_class = str(task.get("task_class") or "implementation").strip().lower()
    acceptance = set(required_acceptance(task))
    if task_class == "release":
        missing = sorted(RELEASE_ACCEPTANCE_FIELDS - acceptance)
        if missing:
            raise SystemExit(
                f"Release task {task_id} must require same-SHA acceptance evidence: {', '.join(missing)}"
            )
    if task_class == "documentation" and task.get("mutates_canonical") is False:
        raise SystemExit(
            f"Documentation task {task_id} edits canonical artifacts and cannot set mutates_canonical=false"
        )
    try:
        validate_continuation_gaps(task)
        validate_continuation_metadata(task)
    except ValueError as exc:
        raise SystemExit(f"Invalid continuation contract for {task_id}: {exc}") from exc


def validate_acceptance_evidence(task: dict[str, Any], evidence: dict[str, Any]) -> None:
    """Ensure deployment and operational evidence describe the merged commit."""
    merge_sha = str(task.get("merge_sha") or "").strip()
    if not merge_sha or merge_sha == "not_applicable":
        return
    combined_evidence = dict(task.get("acceptance_evidence") or {})
    combined_evidence.update(evidence)
    for key in ("dev_deploy_sha", "operational_acceptance_sha"):
        if key not in combined_evidence:
            continue
        evidence_sha = str(combined_evidence[key] or "").strip()
        if evidence_sha != merge_sha:
            raise SystemExit(
                f"Acceptance evidence {key} must exactly match merge SHA {merge_sha} for {task.get('id')}"
            )


def candidate_is_locked(task: dict[str, Any]) -> bool:
    candidate_sha = str(task.get("candidate_sha") or "").strip()
    return bool(candidate_sha and (candidate_sha == "not_applicable" or git_commit_exists(candidate_sha)))


def candidate_review_handoff_is_current(task: dict[str, Any]) -> bool:
    """CI recovery may restore an owner handoff, never create one.

    New handoffs retain their exact identity independently of bounded worker
    receipts. Legacy candidates (including C073) already have transactional
    owner handoff receipts; a CI failure only completed their routing entries,
    not that same-generation source handoff. An explicit invalidation marker
    must not fall back to those older receipts.
    """
    return candidate_handoff_identity(task, legacy=True) is not None


def clear_candidate_evidence(task: dict[str, Any], *, preserve_failed_sha: bool = False) -> None:
    request = task.get("acceptance_review_request")
    if request is not None and (not isinstance(request, dict) or request.get("state") not in ("declined", "reopened")):
        # A new candidate cannot inherit pending routing for invalidated source.
        # The original request remains in the append-only activity log.
        task.pop("acceptance_review_request", None)
    candidate_sha = task.get("candidate_sha") if preserve_failed_sha else None
    for key in (
        "candidate_sha",
        "candidate_branch",
        "candidate_review_handoff",
        CANDIDATE_CI_REPAIR,
        "reviewed_sha",
        "ci_sha",
        "ci_status",
        "ci_run_url",
        "pr_url",
        "merge_sha",
        "acceptance_evidence",
    ):
        task.pop(key, None)
    if candidate_sha:
        task["candidate_sha"] = candidate_sha


def transition_after_merge(state: dict[str, Any], task: dict[str, Any], *, message: str, timestamp: str) -> None:
    validate_completion_handoffs(state, task, message)
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("waiting_for", None)
    mark_blockers_resolved(state, str(task.get("id") or ""))
    mark_handoffs_done(state, str(task.get("id") or ""))
    if required_acceptance(task) and not acceptance_complete(task):
        task["status"] = "acceptance"
        return
    task["status"] = "done"
    # Say whether the recorded delivery actually landed, rather than leaving the
    # claim unqualified. Not a gate: `unknown` means the trunk ref was not
    # available here, which is a normal condition in a worker worktree and no
    # reason to hold up a completion. The scheduled audit reports `unreachable`.
    task["merge_reachability"] = merge_reachability(str(task.get("merge_sha") or ""))
    apply_unblock_parent_resolution(
        state,
        task,
        actor=current_actor("Supervisor"),
        timestamp=timestamp,
        message=message,
    )


def iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def canonical_agent_name(name: str | None) -> str:
    if name is None:
        return ""
    trimmed = str(name).strip()
    if not trimmed:
        return ""
    legacy_alias_match = re.fullmatch(r"(.+?)\s+\(legacy alias\)", trimmed, re.IGNORECASE)
    if legacy_alias_match:
        trimmed = legacy_alias_match.group(1).strip()
    canonical_by_lower = {agent.lower(): agent for agent in KNOWN_AGENTS}
    lowered = trimmed.lower()
    if lowered in canonical_by_lower:
        return canonical_by_lower[lowered]
    alias_target = AGENT_ALIASES.get(lowered)
    if alias_target:
        return alias_target
    return trimmed


def current_actor(default: str = "Codex") -> str:
    return canonical_agent_name(os.environ.get("AI_NAME", default))


def _bundle_default_state() -> dict[str, Any]:
    timestamp = iso_now()
    canonical_layers = default_canonical_document_layers()
    return {
        "project": "travel-ai-platform",
        "execution_mode": "discussion_planning",
        "consensus_status": "workflow_ready",
        "sprint": "2026-04-10-phase1-multi-llm-consensus",
        "objective": (
            "Run a two-mode supervisor workflow: first discussion and planning over the DRTS Phase 1 specifications, "
            "then supervisor-managed implementation, with automatic re-entry into discussion when execution finds unresolved design issues."
        ),
        "updated_at": timestamp,
        "canonical_document_layers": canonical_layers,
        "canonical_files": flatten_canonical_document_layers(canonical_layers),
        "seed_design_files": [
            "CANONICAL_DOCUMENT_MAP.md",
            "TARGET_ARCHITECTURE.md",
            "ROADMAP.md",
            "DEVELOPMENT_WORKBREAKDOWN.md",
            "PHASE1_DECISION_LEDGER.md",
            "PHASE1_OPEN_QUESTIONS.md",
            "SUPERVISOR_OPERATING_MODEL.md",
            "MULTI_LLM_CONSENSUS_WORKFLOW.md",
            "PHASE1_DISCUSSION_ASSIGNMENTS.md",
            "LLM_READOUT_TEMPLATE.md",
            "LLM_CROSS_REVIEW_TEMPLATE.md",
            "PHASE1_CONSENSUS_PACKET_TEMPLATE.md",
            "docs/02-architecture/consensus/phase1/README.md",
            "docs/02-architecture/consensus/phase1/consensus-packet.md",
        ],
        "discussion_mode": "supervisor_baton_review_loop",
        "discussion_workspace": "docs/02-architecture/consensus/phase1",
        "supervisor_modes": {
            "discussion_planning": {
                "purpose": "Read canonical specs, debate design, converge on planning, and produce an accepted consensus packet.",
                "entry_gate": "system analysis plus design and execution references are available in the repo",
                "exit_gate": "human accepts the consensus packet",
            },
            "supervisor_managed_execution": {
                "purpose": "Assign implementation work to owners and reviewers through the supervisor task lifecycle.",
                "entry_gate": "accepted consensus packet exists",
                "exit_gate": "execution discovers unresolved semantics, conflicting contracts, or wave changes that require renewed discussion",
            },
        },
        "mode_transition_rules": [
            "Supervisor stays running across both modes; only routing policy changes.",
            "discussion_planning -> supervisor_managed_execution after the consensus packet is accepted by the human.",
            "supervisor_managed_execution -> discussion_planning when implementation hits unresolved product semantics, contract conflicts, or major planning drift.",
            "After discussion resolves the issue, the supervisor may resume implementation mode without restarting the control plane.",
        ],
        "discussion_artifacts": {
            "starter_draft": "docs/02-architecture/consensus/phase1/starter-draft.md",
            "baton_log": "docs/02-architecture/consensus/phase1/baton-log.md",
            "supervisor_queue": "docs/02-architecture/consensus/phase1/supervisor-queue.md",
            "review_round_1": "docs/02-architecture/consensus/phase1/review-round-1.md",
            "review_round_2": "docs/02-architecture/consensus/phase1/review-round-2.md",
            "consensus_packet": "docs/02-architecture/consensus/phase1/consensus-packet.md",
        },
        "discussion_loop": {
            "supervisor": "Claude",
            "starter": "Codex",
            "current_owner": "Codex",
            "review_order": ["Claude2", "Gemini", "Gemini2", "Copilot", "Claude"],
            "loop_rule": "Only the current owner edits starter-draft.md. Reviewers write cited feedback. Supervisor advances the baton.",
            "promotion_gate": "human_accepts_consensus_packet",
        },
        "agents": [
            {
                "name": name,
                "capability_lane": meta["capability_lane"],
                "status": "idle",
                "current_task_ids": [],
                "branch": meta["default_branch"],
                "next": f"Produce docs/02-architecture/consensus/phase1/{name.lower()}-readout.md",
                "last_update": None,
            }
            for name, meta in KNOWN_AGENTS.items()
        ],
        "tasks": [],
        "handoffs": [],
        "blockers": [],
        "workload": {name: meta["target_workload"] for name, meta in KNOWN_AGENTS.items()},
        "status_authority_version": STATUS_AUTHORITY_VERSION,
        "status_authority_handshake": STATUS_AUTHORITY_HANDSHAKE,
    }


def _project_profile() -> dict[str, Any]:
    """Project-specific defaults written by orch-installer (config/project-profile.json)."""
    path = Path(__file__).resolve().parents[1] / "config" / "project-profile.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def default_state() -> dict[str, Any]:
    state = _bundle_default_state()
    profile = _project_profile()
    for key in ("project", "execution_mode", "sprint", "objective", "seed_design_files", "discussion_workspace"):
        if key in profile:
            state[key] = profile[key]
    return state


def load_state() -> dict[str, Any]:
    if not STATUS_FILE.exists() or STATUS_FILE.read_text(encoding="utf-8").strip() == "":
        state = default_state()
    else:
        state = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    state["status_authority_version"] = STATUS_AUTHORITY_VERSION
    state["status_authority_handshake"] = STATUS_AUTHORITY_HANDSHAKE
    sync_canonical_document_metadata(state)
    normalize_state_agents(state)
    return state


def load_logs() -> list[dict[str, Any]]:
    if not LOG_FILE.exists():
        return []
    logs: list[dict[str, Any]] = []
    for line_no, line in enumerate(LOG_FILE.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        entries = _decode_log_line(line)
        if entries:
            logs.extend(entries)
            continue
        if line.replace("\x00", "").strip():
            print(
                f"Warning: skipping malformed ai-activity-log.jsonl line {line_no}",
                file=sys.stderr,
            )
    return logs


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(path)


def _retention_keeps() -> dict[str, int]:
    """Resolve status-file retention keep counts from orchestrator config.

    ai_status.py owns every ai-status.json mutation (the worker
    ``ai-status.sh`` CLI invokes it for each transition), so retention is part
    of this canonical transaction. Without it, handoffs/tasks regrow unbounded
    (17.8k handoffs / 8.7 MB by the 2026-05-31 incident) and the file blows
    past the 256 KB cap the chair/coordination worker Read tool enforces,
    re-breaking machine-truth reads. Keeps are read from the orchestrator
    config (config.local.json overrides config.json). See
    feedback_ai_status_handoff_bloat.
    """
    supervisor_cfg: dict[str, Any] = {}
    for name in ("config.json", "config.local.json"):
        path = ROOT / ".orchestrator" / name
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                section = data.get("supervisor") if isinstance(data, dict) else None
                if isinstance(section, dict):
                    supervisor_cfg.update(section)
        except (OSError, ValueError):
            continue
    return {
        "handoffs": int(supervisor_cfg.get("handoff_keep_count", 200)),
        "tasks": int(supervisor_cfg.get("task_keep_count", 150)),
        "blockers": int(supervisor_cfg.get("blocker_keep_count", 100)),
    }


def _archive_bodies(handle: BinaryIO, wanted: set[str]) -> dict[str, dict[str, Any] | None]:
    """Ignore only archive metadata when comparing retries. None marks a conflict."""
    bodies = {}
    for number, line in enumerate(handle, 1):
        try:
            record = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            record = None
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            print(f"Malformed task archive line {number}", file=sys.stderr)
            continue
        key = record["id"]
        if key not in wanted:
            continue
        record.pop("_archived_at", None)
        record.pop("_archived_by", None)
        if str(record.get("status")).lower() != "done" or bodies.get(key, record) != record:
            bodies[key] = None
        else:
            bodies[key] = record
    return bodies


def archive_task_bodies(dropped: list[dict[str, Any]]) -> set[str]:
    """Confirm the batch before pruning. A failed board save can replay the batch."""
    confirmed = set()
    stamp = iso_now()
    try:
        with _hold_jsonl_lock(TASK_ARCHIVE_FILE), TASK_ARCHIVE_FILE.open("a+b") as handle:
            handle.seek(0)
            existing = _archive_bodies(handle, {task["id"] for task in dropped})
            # Preserve an interrupted final line without joining it to the next record.
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")
            for task in dropped:
                key = task["id"]
                if key in existing:
                    if existing[key] != task:
                        print(f"Task archive conflict: {key}", file=sys.stderr)
                        continue
                else:
                    record = dict(task, _archived_at=stamp, _archived_by="ai_status.py")
                    data = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
                    if handle.write(data) != len(data):
                        raise OSError("short task archive write")
                confirmed.add(key)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            directory = os.open(TASK_ARCHIVE_FILE.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except OSError as exc:
        print(f"Task archive unavailable, keeping tasks live: {exc}", file=sys.stderr)
        return set()
    return confirmed


def prune_state_for_size(state: dict[str, Any]) -> None:
    """Bound the unbounded audit tails (done handoffs, done tasks, resolved
    blockers) in place as part of the canonical status transaction. Pending
    handoffs and open blockers are never trimmed, and dropped done-task ids are
    recorded in ``archived_task_ids`` (dependency-safe because
    ``dependencies_satisfied`` treats a missing dep as archived/done).
    Dropped done-task bodies are appended to ``ai-task-archive.jsonl`` first so
    their detail stays auditable (see ``archive_task_bodies``)."""
    keeps = _retention_keeps()

    handoffs = state.get("handoffs")
    if isinstance(handoffs, list):
        keep = keeps["handoffs"]
        done = [x for x in handoffs if str(x.get("status") or "").lower() == "done"]
        if len(done) > keep:
            pending = [x for x in handoffs if str(x.get("status") or "").lower() != "done"]
            state["handoffs"] = pending + done[-keep:]

    tasks = state.get("tasks")
    if isinstance(tasks, list):
        keep = keeps["tasks"]
        done = [t for t in tasks if str(t.get("status") or "").lower() == "done"]
        if len(done) > keep:
            dropped = done[:-keep] if keep > 0 else done
            archived = state.get("archived_task_ids", [])
            if isinstance(archived, list) and all(isinstance(key, str) for key in archived):
                # Never prune another row sharing a candidate's ID.
                counts = Counter(t.get("id") for t in tasks)
                unique = [t for t in dropped if t.get("id") and counts[t["id"]] == 1]
                confirmed = archive_task_bodies(unique) if unique else set()
                if confirmed:
                    state["tasks"] = [t for t in tasks if t.get("id") not in confirmed]
                    new_ids = confirmed.difference(archived)
                    archived.extend(t["id"] for t in unique if t["id"] in new_ids)
                    state["archived_task_ids"] = archived

    blockers = state.get("blockers")
    if isinstance(blockers, list):
        keep = keeps["blockers"]
        resolved = [b for b in blockers if str(b.get("status") or "").lower() == "resolved"]
        if len(resolved) > keep:
            dropped = {id(b) for b in (resolved[:-keep] if keep > 0 else resolved)}
            state["blockers"] = [b for b in blockers if id(b) not in dropped]


def save_state(state: dict[str, Any]) -> None:
    prune_state_for_size(state)
    atomic_write_text(STATUS_FILE, json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def append_log(entry: dict[str, Any]) -> None:
    _append_jsonl_line(LOG_FILE, json.dumps(entry, ensure_ascii=False))


def ensure_agent(name: str) -> dict[str, Any]:
    canonical = canonical_agent_name(name)
    if canonical not in KNOWN_AGENTS:
        raise SystemExit(f"Unknown agent: {name}")
    return KNOWN_AGENTS[canonical]


def get_agent(state: dict[str, Any], name: str) -> dict[str, Any]:
    name = canonical_agent_name(name)
    ensure_agent(name)
    for agent in state["agents"]:
        if agent["name"] == name:
            return agent
    meta = KNOWN_AGENTS[name]
    agent = {
        "name": name,
        "capability_lane": meta["capability_lane"],
        "status": "idle",
        "current_task_ids": [],
        "branch": meta["default_branch"],
        "next": "",
        "last_update": None,
    }
    state["agents"].append(agent)
    return agent


def get_task(state: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    for task in state["tasks"]:
        if task["id"] == task_id:
            return task
    return None


def parse_csv_env(name: str) -> list[str]:
    value = os.environ.get(name, "").strip()
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def parse_str_list_env(json_name: str, csv_name: str) -> list[str]:
    if json_name in os.environ:
        raw = os.environ[json_name].strip()
        if not raw:
            return []
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{json_name} must decode to a JSON list of strings: {exc}") from exc
        if not isinstance(decoded, list) or any(not isinstance(item, str) for item in decoded):
            raise SystemExit(f"{json_name} must decode to a JSON list of strings")
        return [item.strip() for item in decoded if item.strip()]
    return parse_csv_env(csv_name)


def parse_delimited_env(name: str, delimiter: str = "||") -> list[str]:
    value = os.environ.get(name, "").strip()
    if not value:
        return []
    return [item.strip() for item in value.split(delimiter) if item.strip()]


def parse_json_env(name: str) -> dict[str, Any]:
    value = os.environ.get(name, "").strip()
    if not value:
        return {}
    payload = json.loads(value)
    if not isinstance(payload, dict):
        raise SystemExit(f"{name} must decode to a JSON object")
    return payload


def parse_bool_env(name: str) -> bool | None:
    value = os.environ.get(name)
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise SystemExit(f"{name} must be a boolean-like string")


def task_metadata_from_env() -> dict[str, Any]:
    metadata = parse_json_env("TASK_METADATA_JSON")
    explicit_fields = {
        "task_class": os.environ.get("TASK_CLASS", "").strip() or None,
        "helper_parent": os.environ.get("TASK_HELPER_PARENT", "").strip() or None,
        "helper_kind": os.environ.get("TASK_HELPER_KIND", "").strip() or None,
        "continuation_parent": os.environ.get("TASK_CONTINUATION_PARENT", "").strip() or None,
        "continuation_gap_id": os.environ.get("TASK_CONTINUATION_GAP_ID", "").strip() or None,
        "auto_created_by": os.environ.get("TASK_AUTO_CREATED_BY", "").strip() or None,
    }
    for key, value in explicit_fields.items():
        if value is not None:
            metadata[key] = value

    for env_name, field_name in (
        ("TASK_AUTO_GENERATED", "auto_generated"),
        ("TASK_MUTATES_CANONICAL", "mutates_canonical"),
    ):
        parsed = parse_bool_env(env_name)
        if parsed is not None:
            metadata[field_name] = parsed

    acceptance = parse_csv_env("TASK_REQUIRED_ACCEPTANCE")
    if acceptance:
        metadata["required_acceptance"] = acceptance

    for field in ("next", "resolved_parent_next"):
        if field in metadata:
            validate_next_text(metadata[field])

    return metadata


def dependency_is_satisfied(task_map: dict[str, dict[str, Any]], dep_id: str) -> bool:
    dependency = task_map.get(dep_id)
    if dependency is None:
        return True
    return dependency.get("status") in DEPENDENCY_DONE_STATUSES


def ensure_owner_resume_handoff(
    state: dict[str, Any],
    task: dict[str, Any],
    *,
    from_agent: str,
    timestamp: str,
    message: str,
) -> None:
    owner = canonical_agent_name(task.get("owner"))
    if not owner:
        return
    from_name = canonical_agent_name(from_agent)
    if from_name == owner:
        return
    pending_owner_handoff = next(
        (
            handoff
            for handoff in state.get("handoffs", [])
            if handoff.get("task_id") == task.get("id")
            and handoff.get("to") == owner
            and handoff.get("status") != "done"
        ),
        None,
    )
    if pending_owner_handoff:
        pending_owner_handoff["message"] = message
        return

    state.setdefault("handoffs", []).append(
        {
            "task_id": task.get("id"),
            "from": from_name,
            "to": owner,
            "message": message,
            "status": "pending",
            "created_at": timestamp,
        }
    )


def unblock_parent_resolution_fields(
    state: dict[str, Any],
    task: dict[str, Any],
    message: str,
) -> tuple[dict[str, Any], str, str, str] | None:
    """Resolve and validate only the parent fields this completion would write."""
    if str(task.get("task_class") or "").lower() != "unblock":
        return
    parent_id = str(task.get("helper_parent") or "").strip()
    if not parent_id:
        return
    parent = get_task(state, parent_id)
    if (parent is None or parent.get("status") != "blocked" or parent.get("external_gate")
            or _blocked_reviewed_candidate(parent)):
        return

    resume_status = (
        os.environ.get("PARENT_STATUS", "").strip().lower()
        or str(task.get("resolved_parent_status") or "todo").strip().lower()
    )
    if resume_status not in {"backlog", "todo", "in_progress", "blocked"}:
        raise SystemExit("PARENT_STATUS must be backlog, todo, in_progress, or blocked")
    parent_message = (
        os.environ.get("PARENT_NEXT", "").strip()
        or str(task.get("resolved_parent_next") or "").strip()
        or f"Unblock resolution complete via {task.get('id')}: {message}"
    )
    validate_next_text(parent_message)
    parent_waiting_for_raw = (
        os.environ.get("PARENT_WAITING_FOR", "").strip()
        or str(task.get("resolved_parent_waiting_for") or "").strip()
    )
    parent_waiting_for = canonical_agent_name(parent_waiting_for_raw) if parent_waiting_for_raw else ""
    if parent_waiting_for:
        ensure_agent(parent_waiting_for)
    elif resume_status == "blocked":
        parent_waiting_for = canonical_agent_name(parent.get("waiting_for")) or canonical_agent_name(parent.get("owner"))
    return parent, resume_status, parent_message, parent_waiting_for


def validate_completion_handoffs(state: dict[str, Any], task: dict[str, Any], message: str) -> None:
    validate_next_text(message)
    if not required_acceptance(task) or acceptance_complete(task):
        unblock_parent_resolution_fields(state, task, message)


def apply_unblock_parent_resolution(
    state: dict[str, Any],
    task: dict[str, Any],
    *,
    actor: str,
    timestamp: str,
    message: str,
) -> None:
    fields = unblock_parent_resolution_fields(state, task, message)
    if fields is None:
        return
    parent, resume_status, parent_message, parent_waiting_for = fields
    parent_id = str(parent["id"])

    task["resolved_parent_status"] = resume_status
    task["resolved_parent_at"] = timestamp
    task["resolved_parent_next"] = parent_message
    if parent_waiting_for:
        task["resolved_parent_waiting_for"] = parent_waiting_for
    else:
        task.pop("resolved_parent_waiting_for", None)

    parent["status"] = resume_status
    parent["last_update"] = timestamp
    parent["next"] = parent_message
    if parent_waiting_for and resume_status == "blocked":
        parent["waiting_for"] = parent_waiting_for
    else:
        parent.pop("waiting_for", None)

    if resume_status == "blocked":
        state.setdefault("blockers", []).append(
            {
                "task_id": parent_id,
                "owner": canonical_agent_name(parent.get("owner")),
                "waiting_for": parent_waiting_for,
                "message": parent_message,
                "status": "open",
                "created_at": timestamp,
            }
        )
        mark_handoffs_done(state, parent_id)
    else:
        mark_blockers_resolved(state, parent_id)
        mark_handoffs_done(state, parent_id)
        ensure_owner_resume_handoff(
            state,
            parent,
            from_agent=canonical_agent_name(task.get("owner")),
            timestamp=timestamp,
            message=parent_message,
        )
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "parent_resume",
            "task_id": parent_id,
            "message": parent_message,
        }
    )


def validate_state(state: dict[str, Any]) -> None:
    sync_canonical_document_metadata(state)
    normalize_state_agents(state)
    for task in state["tasks"]:
        ensure_agent(task["owner"])
        reviewer = canonical_agent_name(task.get("reviewer"))
        if reviewer:
            ensure_agent(reviewer)
        if reviewer and task["owner"] == reviewer:
            raise SystemExit(f"Task {task['id']} has identical owner and reviewer")
        waiting_for = canonical_agent_name(task.get("waiting_for"))
        if waiting_for:
            ensure_agent(waiting_for)

    for blocker in state.get("blockers", []):
        ensure_agent(blocker["owner"])
        ensure_agent(blocker["waiting_for"])

    for handoff in state.get("handoffs", []):
        ensure_agent(handoff["from"])
        ensure_agent(handoff["to"])


def normalize_state_agents(state: dict[str, Any]) -> None:
    for task in state.get("tasks", []):
        task["owner"] = canonical_agent_name(task.get("owner"))
        task["reviewer"] = canonical_agent_name(task.get("reviewer"))
        if task.get("waiting_for"):
            task["waiting_for"] = canonical_agent_name(task.get("waiting_for"))

    for blocker in state.get("blockers", []):
        blocker["owner"] = canonical_agent_name(blocker.get("owner"))
        blocker["waiting_for"] = canonical_agent_name(blocker.get("waiting_for"))

    for handoff in state.get("handoffs", []):
        handoff["from"] = canonical_agent_name(handoff.get("from"))
        handoff["to"] = canonical_agent_name(handoff.get("to"))

    for agent in state.get("agents", []):
        agent["name"] = canonical_agent_name(agent.get("name"))


def recompute_agents(state: dict[str, Any]) -> None:
    deduped_agents: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for agent in state.get("agents", []):
        name = agent.get("name")
        if not name or name not in KNOWN_AGENTS or name in seen_names:
            continue
        deduped_agents.append(agent)
        seen_names.add(name)
    state["agents"] = deduped_agents

    by_owner: dict[str, list[dict[str, Any]]] = {name: [] for name in KNOWN_AGENTS}
    task_map = {task["id"]: task for task in state["tasks"]}
    for task in state["tasks"]:
        if task["owner"] in by_owner:
            by_owner[task["owner"]].append(task)

    for name in KNOWN_AGENTS:
        agent = get_agent(state, name)
        owned = by_owner.get(name, [])
        active = [task for task in owned if task["status"] in {"in_progress", "review", "blocked"}]
        integrating = [task for task in owned if task["status"] in {"integrating", "acceptance"}]
        queued = [task for task in owned if task["status"] in {"todo", "backlog"}]
        ready = [
            task
            for task in queued
            if all(dependency_is_satisfied(task_map, dep_id) for dep_id in task.get("depends_on", []))
        ]
        waiting = [task for task in queued if task not in ready]

        if any(task["status"] == "blocked" for task in active):
            agent["status"] = "blocked"
            agent["current_task_ids"] = [task["id"] for task in active]
        elif any(task["status"] == "in_progress" for task in active):
            agent["status"] = "working"
            agent["current_task_ids"] = [task["id"] for task in active]
        elif any(task["status"] == "review" for task in active):
            agent["status"] = "reviewing"
            agent["current_task_ids"] = [task["id"] for task in active]
        elif integrating:
            agent["status"] = "integrating"
            agent["current_task_ids"] = [task["id"] for task in integrating]
        elif ready:
            agent["status"] = "ready"
            agent["current_task_ids"] = [task["id"] for task in ready]
        elif waiting:
            agent["status"] = "waiting"
            agent["current_task_ids"] = [task["id"] for task in waiting[:3]]
        else:
            agent["status"] = "idle"
            agent["current_task_ids"] = []

        current_task_ids = agent.get("current_task_ids", [])
        agent["current_task"] = current_task_ids[0] if current_task_ids else None

        if active:
            latest = sorted(
                active,
                key=lambda task: task.get("last_update") or "",
                reverse=True,
            )[0]
            agent["next"] = latest.get("next", "")
            agent["last_update"] = latest.get("last_update")
        elif integrating:
            agent["next"] = integrating[0].get("next", "")
            agent["last_update"] = integrating[0].get("last_update")
        elif ready:
            agent["next"] = ready[0].get("next", "")
            agent["last_update"] = ready[0].get("last_update")
        elif waiting:
            agent["next"] = waiting[0].get("next", "")
            if not agent.get("last_update"):
                agent["last_update"] = waiting[0].get("last_update")
        elif queued:
            agent["next"] = queued[0].get("next", "")
        else:
            agent["next"] = default_next_for_idle_agent(state, name)
            if not agent.get("last_update"):
                agent["last_update"] = None


def default_next_for_idle_agent(state: dict[str, Any], agent_name: str) -> str:
    execution_mode = str(state.get("execution_mode", "")).strip()
    discussion_loop = state.get("discussion_loop", {}) if isinstance(state.get("discussion_loop"), dict) else {}

    if execution_mode == "discussion_planning":
        return planning_next_for_idle_agent(state, agent_name, discussion_loop)

    if execution_mode == "supervisor_managed_execution":
        execution_defaults = {
            "Claude": "Review incoming implementation slices and route unresolved semantic conflicts back to discussion mode.",
            "Claude2": "Pick the next API or integration slice that is unblocked and ready to implement.",
            "Gemini": "Pick the next infra, rollout, or runtime slice that is ready for execution review.",
            "Gemini2": "Pick the next infra, rollout, or runtime slice that is ready for execution review.",
            "Codex": "Pick the next contracts, schema, or state-system slice that is unblocked and ready to implement.",
            "Copilot": "Critique active implementation slices for contradictions, testing gaps, and weak assumptions.",
        }
        return execution_defaults.get(agent_name, "Wait for the next execution slice.")

    return ""


def planning_next_for_idle_agent(
    state: dict[str, Any],
    agent_name: str,
    discussion_loop: dict[str, Any],
) -> str:
    starter = canonical_agent_name(str(discussion_loop.get("starter", "")).strip())
    supervisor = canonical_agent_name(str(discussion_loop.get("supervisor", "")).strip())
    current_owner = canonical_agent_name(str(discussion_loop.get("current_owner", "")).strip())
    review_order = [
        canonical_agent_name(str(name).strip())
        for name in discussion_loop.get("review_order", [])
        if str(name).strip()
    ]
    workspace = str(state.get("discussion_workspace", "")).strip()
    workspace_label = Path(workspace).name if workspace else "current planning session"

    review_focus = {
        "Claude2": "implementation-boundary review",
        "Gemini": "rollout, infra, and evidence review",
        "Gemini2": "rollout, infra, and evidence review",
        "Copilot": "scope-completeness and critique review",
        "Claude": "final synthesis and architecture arbitration",
    }

    if agent_name == current_owner:
        if agent_name == supervisor:
            return (
                f"CURRENT OWNER - synthesize cited reviews for {workspace_label}, "
                "resolve scope disagreements, and advance the consensus packet."
            )
        focus = review_focus.get(agent_name, "cited review")
        return (
            f"CURRENT OWNER - write the active {focus} for {workspace_label} "
            "and update the current review round."
        )

    if agent_name == starter:
        return (
            f"Starter draft already delivered for {workspace_label}; stay available "
            "for rebuttal, source-of-truth corrections, and synthesis support."
        )

    if agent_name == supervisor:
        owner_label = current_owner or "the active reviewer"
        return (
            f"Monitor {owner_label}'s active baton for {workspace_label}, arbitrate cited disagreements, "
            "and prepare the consensus packet once review quorum converges."
        )

    if agent_name in review_order:
        focus = review_focus.get(agent_name, "cited review")
        if current_owner in review_order:
            current_index = review_order.index(current_owner)
            agent_index = review_order.index(agent_name)
            if agent_index > current_index:
                return (
                    f"Stand by for the {focus} in {workspace_label} after {current_owner} "
                    "finishes the current baton pass."
                )
            if agent_index < current_index:
                return (
                    f"Your primary {focus} pass for {workspace_label} is behind the baton; "
                    "stay available for follow-up challenge, clarification, or synthesis."
                )
        return f"Prepare the next {focus} for {workspace_label}."

    return f"Read the canonical specs and contribute to the next discussion round for {workspace_label}."


def recompute_workload(state: dict[str, Any]) -> None:
    summary: dict[str, dict[str, int]] = {}
    for name in KNOWN_AGENTS:
        summary[name] = {
            "total": 0,
            "active": 0,
            "blocked": 0,
            "done": 0,
            "backlog": 0,
            "review": 0,
            "integrating": 0,
            "acceptance": 0,
            "todo": 0,
        }

    for task in state["tasks"]:
        owner = task["owner"]
        if owner not in summary:
            continue
        bucket = summary[owner]
        bucket["total"] += 1
        bucket[task["status"] if task["status"] in bucket else "todo"] += 1
        if task["status"] in {"in_progress", "review", "blocked"}:
            bucket["active"] += 1

    state["workload"] = {name: KNOWN_AGENTS[name]["target_workload"] for name in KNOWN_AGENTS}
    state["workload_summary"] = summary


def task_delivery_layer(task: dict[str, Any]) -> str:
    explicit = str(task.get("delivery_layer") or "").strip().lower()
    if explicit in {"primary", "project"}:
        return "primary"
    if explicit in {"external", "upstream"}:
        return "external"
    prefix = task["id"].split("-", 1)[0]
    if prefix in EXTERNAL_TASK_PREFIXES:
        return "external"
    return "primary"


def display_task_title(task: dict[str, Any]) -> str:
    return str(task.get("title") or "")


def write_current_work(state: dict[str, Any], logs: list[dict[str, Any]]) -> None:
    def cell(value: Any) -> str:
        text = "-" if value is None or value == "" else str(value)
        return text.replace("|", "\\|").replace("\n", "<br>")

    def append_layer_table(lines: list[str], tasks: list[dict[str, Any]]) -> None:
        lines.extend(
            [
                "| ID | Phase | Task | Owner | Status | Depends On | 中文說明 |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        if not tasks:
            lines.append("| _(none)_ | - | - | - | - | - | - |")
            return
        for task in tasks:
            depends = ", ".join(f"`{item}`" for item in task.get("depends_on", [])) or "-"
            lines.append(
                "| `{id}` | {phase} | {title} | {owner} | {status} | {depends} | {summary} |".format(
                    id=cell(task["id"]),
                    phase=cell(task["phase"]),
                    title=cell(display_task_title(task)),
                    owner=cell(task["owner"]),
                    status=cell(task["status"]),
                    depends=cell(depends),
                    summary=cell(task.get("summary_zh") or "-"),
                )
            )

    current_logs = logs[-20:]
    canonical_files = canonical_file_set(state)
    tier_labels = canonical_tier_labels(state)
    seed_design_files = [str(item) for item in state.get("seed_design_files", []) if str(item).strip()]
    discussion_mode = str(state.get("discussion_mode", "")).strip()
    discussion_workspace = str(state.get("discussion_workspace", "")).strip()
    execution_mode = str(state.get("execution_mode", "")).strip()
    supervisor_modes = state.get("supervisor_modes", {}) if isinstance(state.get("supervisor_modes"), dict) else {}
    mode_transition_rules = state.get("mode_transition_rules", [])
    discussion_loop = state.get("discussion_loop", {}) if isinstance(state.get("discussion_loop"), dict) else {}
    discussion_artifacts = (
        state.get("discussion_artifacts", {}) if isinstance(state.get("discussion_artifacts"), dict) else {}
    )
    active_tasks = [task for task in state["tasks"] if task.get("status") != "done"]
    primary_tasks = [task for task in active_tasks if task_delivery_layer(task) == "primary"]
    external_tasks = [task for task in active_tasks if task_delivery_layer(task) == "external"]
    current_sprint_lines = [
        f"- Sprint: `{state['sprint']}`",
        "- Canonical files: " + ", ".join(f"`{item}`" for item in state["canonical_files"]),
        "- Canonical tiers: " + (", ".join(tier_labels) if tier_labels else "-"),
    ]
    for path, label in OPTIONAL_CURRENT_WORK_REFERENCES:
        if path in canonical_files or path in seed_design_files:
            current_sprint_lines.append(f"- {label}: `{path}`")
    if seed_design_files:
        current_sprint_lines.append("- Seed design files: " + ", ".join(f"`{item}`" for item in seed_design_files))
    if discussion_mode:
        current_sprint_lines.append(f"- Discussion mode: `{discussion_mode}`")
    if execution_mode:
        current_sprint_lines.append(f"- Active supervisor mode: `{execution_mode}`")
    if supervisor_modes:
        current_sprint_lines.append(
            "- Supported supervisor modes: "
            + ", ".join(f"`{name}`" for name in supervisor_modes)
        )
    if discussion_workspace:
        current_sprint_lines.append(f"- Discussion workspace: `{discussion_workspace}`")
    if discussion_loop.get("supervisor"):
        current_sprint_lines.append(f"- Discussion supervisor: `{discussion_loop['supervisor']}`")
    if discussion_loop.get("starter"):
        current_sprint_lines.append(f"- Discussion starter: `{discussion_loop['starter']}`")
    if discussion_loop.get("current_owner"):
        current_sprint_lines.append(f"- Current baton owner: `{discussion_loop['current_owner']}`")
    review_order = discussion_loop.get("review_order")
    if isinstance(review_order, list) and review_order:
        current_sprint_lines.append("- Review order: " + ", ".join(f"`{item}`" for item in review_order))
    if discussion_artifacts:
        current_sprint_lines.append(
            "- Discussion artifacts: "
            + ", ".join(f"`{path}`" for path in discussion_artifacts.values() if str(path).strip())
        )
    if isinstance(mode_transition_rules, list) and mode_transition_rules:
        current_sprint_lines.append("- Mode transitions: " + " | ".join(str(rule) for rule in mode_transition_rules))
    current_sprint_lines.append("- Dashboard: `tools/development-orchestrator/dashboard/index.html`")

    lines: list[str] = [
        "# Current Work",
        "",
        "This file is generated from `ai-status.json` and `ai-activity-log.jsonl`.",
        "Do not treat this file as the machine-readable source of truth.",
        "",
        f"Last updated: {state['updated_at']}",
        "",
        "## Objective",
        "",
        state["objective"],
        "",
        "## Current Sprint",
        "",
        *current_sprint_lines,
        "",
        "## Active Slices",
        "",
    ]

    for agent in state["agents"]:
        next_text = (agent.get("next") or "No active assignment")[:200]
        lines.append(f"- `{agent['name']}`: {', '.join(agent['capability_lane'])}; next: {next_text}")

    lines.extend(
        [
            "",
            "## Delivery Layers",
            "",
            "### Primary Project Work",
            "",
        ]
    )
    append_layer_table(lines, primary_tasks)
    lines.extend(
        [
            "",
            "### External / Upstream Integration Work",
            "",
        ]
    )
    append_layer_table(lines, external_tasks)

    lines.extend(["", "## Task Board (active only)", "", "| ID | Phase | Task | Owner | Status | Depends On |", "|---|---|---|---|---|---|"])

    active_board_tasks = [t for t in state["tasks"] if t.get("status") != "done"]
    for task in active_board_tasks:
        depends = ", ".join(f"`{item}`" for item in task.get("depends_on", [])) or "-"
        lines.append(
            "| `{id}` | {phase} | {title} | {owner} | {status} | {depends} |".format(
                id=cell(task["id"]),
                phase=cell(task["phase"]),
                title=cell(display_task_title(task)),
                owner=cell(task["owner"]),
                status=cell(task["status"]),
                depends=cell(depends),
            )
        )

    lines.extend(["", "## Handoff Queue", "", "| Task | From | To | Message | Status | Created At |", "|---|---|---|---|---|---|"])
    pending_handoffs = [handoff for handoff in state.get("handoffs", []) if handoff.get("status") != "done"]
    if pending_handoffs:
        for handoff in pending_handoffs:
            lines.append(
                f"| `{handoff['task_id']}` | {handoff['from']} | {handoff['to']} | {handoff['message']} | {handoff['status']} | {handoff['created_at']} |"
            )
    else:
        lines.append("| _(none)_ | - | - | - | - | - |")

    lines.extend(["", "## Blockers", "", "| Task | Owner | Waiting For | Message | Status |", "|---|---|---|---|---|"])
    open_blockers = [blocker for blocker in state.get("blockers", []) if blocker.get("status") == "open"]
    if open_blockers:
        for blocker in open_blockers:
            message = blocker.get("message") or blocker.get("reason") or ""
            lines.append(
                f"| `{blocker['task_id']}` | {blocker['owner']} | {blocker['waiting_for']} | {message} | {blocker['status']} |"
            )
    else:
        lines.append("| _(none)_ | - | - | - | - |")

    lines.extend(["", "## Review Notes (active tasks)", "", "| Task | Reviewer | 修正重點 | Review File |", "|---|---|---|---|"])
    review_tasks = [task for task in state["tasks"] if task.get("review_notes_zh") and task.get("status") != "done"]
    if review_tasks:
        for task in review_tasks:
            note_html = "<br>".join(task.get("review_notes_zh", []))
            lines.append(
                f"| `{task['id']}` | {cell(task['reviewer'])} | {cell(note_html)} | {cell(task.get('review_file') or '-')} |"
            )
    else:
        lines.append("| _(none)_ | - | - | - |")

    lines.extend(["", "## Completion Evidence (last 10)", "", "| Task | Commit | Subject | LLM Agent | Reviewer | Recorded At |", "|---|---|---|---|---|---|"])
    completion_tasks = [task for task in state["tasks"] if task.get("status") == "done" and task.get("commit_hash")]
    if completion_tasks:
        for task in completion_tasks[-10:]:
            lines.append(
                "| `{task_id}` | {commit_hash} | {subject} | {agent} | {reviewer} | {recorded_at} |".format(
                    task_id=cell(task["id"]),
                    commit_hash=cell(task.get("commit_hash") or "-"),
                    subject=cell(task.get("commit_subject") or "-"),
                    agent=cell(task.get("commit_agent") or "-"),
                    reviewer=cell(task.get("commit_reviewer") or task.get("reviewer") or "-"),
                    recorded_at=cell(task.get("commit_recorded_at") or "-"),
                )
            )
    else:
        lines.append("| _(none)_ | - | - | - | - | - |")

    lines.extend(["", "## Latest Checkpoints", ""])
    if current_logs:
        for entry in current_logs:
            task_id = f" `{entry['task_id']}`" if entry.get("task_id") else ""
            lines.append(f"- {entry['ts']} {entry['agent']}:{task_id} {entry['message']}")
    else:
        lines.append("- No checkpoints yet.")

    atomic_write_text(CURRENT_WORK_FILE, "\n".join(lines) + "\n")


STALE_DASHBOARD_MIRRORS = (
    "ai-status.json",
    "ai-activity-log.jsonl",
    "current-work.md",
    "orchestrator-state.json",
    "approval-queue.json",
)


def sync_dashboard() -> None:
    """Ensure the dashboard directory exists, and clear the mirrors nobody reads.

    This used to copy five files into dashboard/ on every sync, one of which is
    the activity log -- 42.7 MB, re-copied every ~20s, about 180 GB/day of pure
    write amplification.

    Nothing consumed the copies. bin/dashboard_server.py registers exactly
    these five paths in `live_file_map` and serves each one from its source, so
    the frontend's `./ai-activity-log.jsonl` never reaches the mirror. It is
    also the only supported way to serve this directory: run-dashboard.sh ->
    launch-dashboard.sh -> dashboard_server.py. The copies survived a change
    that made the server read live sources, and kept being written.

    The stale files are removed rather than left in place, so nobody wires a
    plain static server at this directory and silently reads a snapshot from
    whenever the copying stopped.
    """
    DASHBOARD_DIR.mkdir(parents=True, exist_ok=True)
    for name in STALE_DASHBOARD_MIRRORS:
        try:
            (DASHBOARD_DIR / name).unlink()
        except FileNotFoundError:
            continue
        except OSError:
            continue


def sync_task_briefs(state: dict[str, Any]) -> None:
    orchestrator_dir = ROOT / ".orchestrator"
    if not orchestrator_dir.exists():
        return
    from common import ensure_task_brief, load_config

    config = load_config(orchestrator_dir / "config.json")
    for task in state.get("tasks", []):
        if isinstance(task, dict) and task.get("id"):
            ensure_task_brief(config, task=task, status=state, runtime_state=state)


def sync_all(state: dict[str, Any]) -> None:
    sync_canonical_document_metadata(state)
    normalize_state_agents(state)
    validate_state(state)
    normalize_handoffs(state)
    recompute_agents(state)
    recompute_workload(state)
    state["updated_at"] = iso_now()
    save_state(state)
    sync_task_briefs(state)
    logs = load_logs()
    write_current_work(state, logs)
    sync_dashboard()


def mark_blockers_resolved(state: dict[str, Any], task_id: str) -> None:
    for blocker in state.get("blockers", []):
        if blocker["task_id"] == task_id and blocker["status"] == "open":
            blocker["status"] = "resolved"
            blocker["resolved_at"] = iso_now()


def mark_handoffs_done(state: dict[str, Any], task_id: str) -> None:
    for handoff in state.get("handoffs", []):
        if handoff["task_id"] == task_id and handoff["status"] != "done":
            handoff["status"] = "done"
            handoff["resolved_at"] = iso_now()


def mark_handoffs_done_for_actor(state: dict[str, Any], task_id: str, actor: str) -> None:
    for handoff in state.get("handoffs", []):
        if handoff["task_id"] == task_id and handoff.get("to") == actor and handoff["status"] != "done":
            handoff["status"] = "done"
            handoff["resolved_at"] = iso_now()


def normalize_handoffs(state: dict[str, Any]) -> None:
    task_map = {task["id"]: task for task in state["tasks"]}
    pending_by_task: dict[str, list[dict[str, Any]]] = {}
    for handoff in state.get("handoffs", []):
        if handoff.get("status") == "done":
            continue
        pending_by_task.setdefault(handoff["task_id"], []).append(handoff)

    for task_id, pending in pending_by_task.items():
        task = task_map.get(task_id)
        if task:
            task_status = task.get("status")
            if task_status in {"in_progress", "integrating", "acceptance", "blocked", "done"}:
                for handoff in pending:
                    handoff["status"] = "done"
                    handoff["resolved_at"] = iso_now()
                continue

        for handoff in pending[:-1]:
            handoff["status"] = "done"
            handoff["resolved_at"] = iso_now()

def reviewer_eligible(task: dict[str, Any], reviewer: str) -> bool:
    """Read-only preflight shared by management and the locked board writer."""
    reviewer = canonical_agent_name(reviewer)
    return (reviewer in KNOWN_AGENTS and
            task_is_dispatch_eligible_for_agent(task, reviewer, "reviewer", root=ROOT))


def command_assign(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 3:
        raise SystemExit("Usage: assign <task-id> <owner> <reviewer> [title]")
    task_id, owner, reviewer = args[0], canonical_agent_name(args[1]), canonical_agent_name(args[2])
    title = args[3] if len(args) > 3 else os.environ.get("TASK_TITLE")
    summary_zh = os.environ.get("TASK_SUMMARY_ZH")
    metadata = task_metadata_from_env()
    ensure_agent(owner)
    ensure_agent(reviewer)
    if owner == reviewer:
        raise SystemExit("Reviewer cannot equal owner")

    task = get_task(state, task_id)
    timestamp = iso_now()
    if task is None:
        if task_id.strip() in _archived_ids(state):
            raise SystemExit(f"Cannot assign archived task: {task_id}")
        task = {
            "id": task_id,
            "title": title,
            "summary_zh": summary_zh,
            "phase": os.environ.get("TASK_PHASE", "Unassigned"),
            "owner": owner,
            "reviewer": reviewer,
            "status": "backlog",
            "depends_on": parse_str_list_env("TASK_DEPENDS_ON_JSON", "TASK_DEPENDS_ON"),
            "artifacts": parse_str_list_env("TASK_ARTIFACTS_JSON", "TASK_ARTIFACTS"),
            "acceptance": parse_str_list_env("TASK_ACCEPTANCE_JSON", "TASK_ACCEPTANCE"),
            "next": "Assignment created",
            "last_update": timestamp,
            "candidate_lifecycle_version": 1,
        }
        task.update(metadata)
        validate_task_spec(task)
        validate_task_eligibility(task)
        state["tasks"].append(task)
    else:
        if (task.get("status") == "review" or task.get(CANDIDATE_CI_REPAIR) or _blocked_reviewed_candidate(task)) and (
            task.get("reviewer") != reviewer or task.get("owner") != owner
        ):
            raise SystemExit("Use reassign to check the implementation owner and preserve the submitted candidate")
        task["owner"] = owner
        task["reviewer"] = reviewer
        if title:
            task["title"] = title
        if summary_zh:
            task["summary_zh"] = summary_zh
        for json_name, csv_name, field_name in (
            ("TASK_DEPENDS_ON_JSON", "TASK_DEPENDS_ON", "depends_on"),
            ("TASK_ARTIFACTS_JSON", "TASK_ARTIFACTS", "artifacts"),
            ("TASK_ACCEPTANCE_JSON", "TASK_ACCEPTANCE", "acceptance"),
        ):
            if json_name in os.environ or csv_name in os.environ:
                task[field_name] = parse_str_list_env(json_name, csv_name)
        if metadata:
            task.update(metadata)
        task["last_update"] = timestamp
        task.setdefault("next", "Ownership updated")
        task.setdefault("candidate_lifecycle_version", 1)
        validate_task_spec(task)
        validate_task_eligibility(task)

    agent = get_agent(state, owner)
    if os.environ.get("TASK_BRANCH"):
        agent["branch"] = os.environ["TASK_BRANCH"]

    append_log(
        {
            "ts": timestamp,
            "agent": current_actor(),
            "type": "assign",
            "task_id": task_id,
            "message": f"Assigned {task_id} to {owner} with reviewer {reviewer}",
        }
    )


def command_create_bounded_continuation(state: dict[str, Any], args: list[str]) -> dict[str, Any]:
    """Create-only continuation writer that re-verifies the latest locked board."""
    if len(args) < 3:
        raise SystemExit("Usage: create-bounded-continuation <task-id> <owner> <reviewer>")
    actor = current_actor()
    if actor != "Supervisor":
        raise SystemExit("Only Supervisor can create a bounded continuation task")
    task_id = args[0].strip()
    if not task_id:
        raise SystemExit("Continuation task id must be non-empty")
    owner, reviewer = canonical_agent_name(args[1]), canonical_agent_name(args[2])
    ensure_agent(owner)
    ensure_agent(reviewer)
    if owner == reviewer:
        raise SystemExit("Reviewer cannot equal owner")

    context = parse_json_env("TASK_CONTINUATION_CONTEXT_JSON")
    parent_id = context.get("parent_id")
    gap_id = context.get("gap_id")
    if not isinstance(parent_id, str) or not parent_id.strip():
        raise SystemExit("TASK_CONTINUATION_CONTEXT_JSON.parent_id must be a non-empty string")
    if not isinstance(gap_id, str) or not gap_id.strip():
        raise SystemExit("TASK_CONTINUATION_CONTEXT_JSON.gap_id must be a non-empty string")
    parent_id = parent_id.strip()
    gap_id = gap_id.strip()
    if continuation_task_id(parent_id, gap_id) != task_id:
        raise SystemExit(
            f"Stale bounded continuation snapshot: task id {task_id} does not match {parent_id}/{gap_id}"
        )

    max_consecutive_tasks = context.get("max_consecutive_tasks")
    if (
        not isinstance(max_consecutive_tasks, int)
        or isinstance(max_consecutive_tasks, bool)
        or max_consecutive_tasks <= 0
    ):
        raise SystemExit("TASK_CONTINUATION_CONTEXT_JSON.max_consecutive_tasks must be a positive integer")

    persisted_history = context.get("persisted_history")
    if persisted_history is None:
        persisted_history = {}
    elif not isinstance(persisted_history, dict):
        raise SystemExit("TASK_CONTINUATION_CONTEXT_JSON.persisted_history must be an object")

    raw_policy = context.get("ready_dispatch_policy")
    if raw_policy is not None and not isinstance(raw_policy, dict):
        raise SystemExit("TASK_CONTINUATION_CONTEXT_JSON.ready_dispatch_policy must be an object")
    policy = ReadyDispatchPolicy.from_config({"supervisor": {"ready_dispatch": raw_policy or {}}})

    if get_task(state, task_id) is not None:
        raise SystemExit(f"Stale bounded continuation snapshot: task already exists: {task_id}")
    archived_ids = _archived_ids(state)
    if task_id in archived_ids:
        raise SystemExit(f"Stale bounded continuation snapshot: task already archived: {task_id}")

    latest_tasks = [t for t in (state.get("tasks") or []) if isinstance(t, dict)]
    latest_task_map = {str(t.get("id") or "").strip(): t for t in latest_tasks if str(t.get("id") or "").strip()}
    latest_idle_summary = external_gate_idle_escalation(
        latest_tasks,
        latest_task_map,
        policy,
        holds_delivery=blocked_task_holds_delivery,
    )
    if latest_idle_summary is None:
        raise SystemExit("Stale bounded continuation snapshot: board is no longer idle on external_gate")

    latest_plan = plan_bounded_continuation(
        latest_idle_summary,
        latest_tasks,
        latest_task_map,
        archived_task_ids=archived_ids,
        persisted_history=persisted_history,
        max_consecutive_tasks=max_consecutive_tasks,
    )
    latest_candidate = latest_plan.candidate
    if latest_candidate is None:
        reasons = ", ".join(f"{item.parent_id}:{item.reason}" for item in latest_plan.assessments) or "no_candidate"
        raise SystemExit(f"Stale bounded continuation snapshot: no eligible candidate ({reasons})")
    if (
        latest_candidate.parent_id != parent_id
        or latest_candidate.gap.id != gap_id
        or latest_candidate.task_id != task_id
    ):
        raise SystemExit(
            f"Stale bounded continuation snapshot: candidate changed to "
            f"{latest_candidate.parent_id}/{latest_candidate.gap.id}"
        )

    latest_parent = latest_task_map[parent_id]
    spec = build_continuation_task_spec(latest_parent, latest_candidate)
    timestamp = iso_now()
    task = {
        "id": spec["task_id"],
        "title": spec["title"],
        "summary_zh": spec["summary_zh"],
        "phase": spec["phase"],
        "owner": owner,
        "reviewer": reviewer,
        "status": "backlog",
        "depends_on": list(spec["depends_on"]),
        "artifacts": list(spec["artifacts"]),
        "acceptance": list(spec["acceptance"]),
        "next": "Assignment created",
        "last_update": timestamp,
        "candidate_lifecycle_version": 1,
    }
    task.update(spec["metadata"])
    validate_task_spec(task)
    validate_task_eligibility(task)
    state["tasks"].append(task)
    get_agent(state, owner)
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "assign",
            "task_id": task["id"],
            "message": f"Assigned bounded continuation {task['id']} to {owner} with reviewer {reviewer}",
        }
    )
    return {
        "task_id": task["id"],
        "parent_id": parent_id,
        "gap_id": gap_id,
        "gap_title": latest_candidate.gap.title,
        "consecutive_count": latest_candidate.consecutive_count + 1,
    }


def command_reassign(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 4:
        raise SystemExit("Usage: reassign <task-id> <owner> <reviewer> <message>")
    task_id = args[0]
    owner = canonical_agent_name(args[1])
    reviewer = canonical_agent_name(args[2])
    message = args[3]
    validate_next_text(message)
    actor = current_actor()
    if actor != "Supervisor":
        raise SystemExit("Only Supervisor can reassign a task")
    ensure_agent(owner)
    ensure_agent(reviewer)
    if owner == reviewer:
        raise SystemExit("Reviewer cannot equal owner")
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")

    old_owner = canonical_agent_name(task.get("owner"))
    old_reviewer = canonical_agent_name(task.get("reviewer"))
    expected_owner = canonical_agent_name(os.environ.get("TASK_EXPECTED_OWNER"))
    expected_reviewer = canonical_agent_name(os.environ.get("TASK_EXPECTED_REVIEWER"))
    if expected_owner and expected_owner != old_owner:
        raise SystemExit(f"{task_id} owner changed before reassignment")
    if expected_reviewer and expected_reviewer != old_reviewer:
        raise SystemExit(f"{task_id} reviewer changed before reassignment")

    owner_changed = owner != old_owner
    reviewer_changed = reviewer != old_reviewer
    if task.get(CANDIDATE_CI_REPAIR) and (owner_changed or reviewer_changed):
        raise SystemExit("CI repair must retain the original owner and reviewer")
    status = str(task.get("status") or "").lower()
    if owner_changed and status not in {"backlog", "todo", "in_progress"}:
        raise SystemExit(f"Owner reassignment is not allowed while {task_id} is {status}")
    if reviewer_changed and status not in {"backlog", "todo", "in_progress", "review"}:
        raise SystemExit(f"Reviewer reassignment is not allowed while {task_id} is {status}")

    # Owner changes during review have already been refused above. Even
    # retaining a reviewer outside the old list requires current proof.
    check_review = not owner_changed and (status == "review" or reviewer_changed)
    if check_review and not reviewer_eligible(task, reviewer):
        raise SystemExit("Reviewer conflicts with implementation owner or eligibility")
    validate_task_eligibility({**task, "owner": owner, "reviewer": reviewer}, reviewer_checked=check_review)
    if status == "review" and reviewer_changed and candidate_review_handoff_is_current(task):
        task["candidate_review_handoff"] = {
            "owner": owner, "reviewer": reviewer, "candidate_sha": task["candidate_sha"],
            "candidate_branch": task["candidate_branch"], "candidate_generation": task["candidate_generation"],
        }
    timestamp = iso_now()
    task["owner"] = owner
    task["reviewer"] = reviewer
    if owner_changed and os.environ.get("TASK_REASSIGN_REOPEN") == "1":
        task["status"] = "todo"
        clear_candidate_evidence(task)
    task["last_update"] = timestamp
    task["next"] = message
    task.setdefault("candidate_lifecycle_version", 1)

    evidence_ref = os.environ.get("TASK_EVIDENCE_REF", "").strip()
    if evidence_ref:
        refs = list(task.get("evidence_refs", []) or [])
        if evidence_ref not in refs:
            refs.append(evidence_ref)
        task["evidence_refs"] = refs

    for handoff in state.get("handoffs", []) or []:
        if handoff.get("task_id") != task_id or handoff.get("status") == "done":
            continue
        target = canonical_agent_name(handoff.get("to"))
        if target in {old_owner, old_reviewer} and target not in {owner, reviewer}:
            handoff["status"] = "done"
            handoff["resolved_at"] = timestamp

    handoff_to = canonical_agent_name(os.environ.get("TASK_HANDOFF_TO"))
    if handoff_to:
        ensure_agent(handoff_to)
        state.setdefault("handoffs", []).append(
            {
                "task_id": task_id,
                "from": canonical_agent_name(os.environ.get("TASK_HANDOFF_FROM")) or old_owner or old_reviewer,
                "to": handoff_to,
                "message": message,
                "status": "pending",
                "created_at": timestamp,
            }
        )
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "reassign",
            "task_id": task_id,
            "message": message,
            "owner": owner,
            "reviewer": reviewer,
        }
    )


def _validate_managed_ci_repair(state: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    """外層管理已在 supervisor-plan 鎖內比對 revision。這裡核對原生事實，不採用呼叫端的 CI 結論。"""
    from common import config_path, load_config
    from control_plane.runtime.supervisor_runtime import candidate_repair_dispatch_held
    from github_bus import confirmed_candidate_failure
    from watch_events import _is_safe_execution_branch

    observed = candidate_ci_repair_context(state, task)
    if not observed or any(task.get(role) not in KNOWN_AGENTS for role in ("owner", "reviewer", "waiting_for")):
        raise SystemExit("Cannot verify the original reviewed CI failure and sole blocker")
    branch = observed["candidate_branch"]
    if not _is_safe_execution_branch(branch) or branch in ("dev", "main"):
        raise SystemExit("Invalid candidate repair branch")
    deps = set(observed["depends_on"])
    index = {row["id"]: row for row in state["tasks"]}
    index.update(_read_archived((deps - index.keys()) & _archived_ids(state)))
    if any(index.get(dep, {}).get("status") != "done" for dep in deps):
        raise SystemExit("CI repair requires completed dependencies")
    try:
        config = load_config(ROOT / ".orchestrator/config.json")
        if config_path(config, "status_file").resolve() != STATUS_FILE.resolve():
            raise SystemExit("CI repair runtime belongs to a different board")
        if candidate_repair_dispatch_held(config, task):
            raise SystemExit("CI repair is held by dispatch or an outstanding delivery")
        failed_job = confirmed_candidate_failure(config, observed)
        if not failed_job:
            raise SystemExit("Latest same-PR full CI does not confirm a completed failure")
        # 管理交易可包含其他編輯。不得拿編輯後的角色、代次或阻塞取代原始觀測。
        current = load_state()
        original = get_task(current, task["id"])
        if (not original or candidate_ci_repair_context(current, original) != observed
                or candidate_repair_dispatch_held(config, task)):
            raise SystemExit("Candidate, blocker or dispatch changed before repair")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        raise SystemExit(f"Cannot verify current CI repair evidence: {exc}") from exc
    return {**observed, "failed_job": failed_job, "ci_status": task["ci_status"],
            "ci_sha": task["ci_sha"], "reviewed_sha": task["reviewed_sha"]}


def command_resume_blocked(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 3:
        raise SystemExit("Usage: resume-blocked <task-id> <status> <message>")
    task_id, resume_status, message = args[0], str(args[1]).strip().lower(), args[2]
    validate_next_text(message)
    actor = current_actor()
    if actor != "Supervisor":
        raise SystemExit("Only Supervisor can resume a blocked task")
    if resume_status not in {"backlog", "todo", "in_progress", "acceptance"}:
        raise SystemExit(f"Unsupported resume status: {resume_status}")
    resume_basis = os.environ.get("TASK_RESUME_BASIS", "").strip()
    merged_acceptance = resume_basis == MERGED_RUNTIME_ACCEPTANCE_READY
    if (resume_status == "acceptance") != merged_acceptance:
        # Acceptance is reachable only for an already merged candidate.
        raise SystemExit(f"Unsupported resume status: {resume_status}")
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("status") != "blocked":
        raise SystemExit(f"{task_id} is not blocked")
    repair = None
    helper_id = os.environ.get("TASK_RESUME_HELPER_ID", "").strip()
    if merged_acceptance:
        validate_merged_acceptance_resume(state, task)
    elif resume_basis:
        # Every check runs before any mutation or log append: a rejected
        # recovery leaves neither board state nor activity-log residue.
        validate_candidate_ci_resume(state, task, resume_status, resume_basis)
    elif _blocked_reviewed_candidate(task):
        if (_board_command.get() != "supervisor-plan" or helper_id or resume_status != "in_progress"
                or os.environ.get("ORCH_RUN_ID")):
            raise SystemExit("Reviewed candidate repair requires the Supervisor management transaction")
        if os.environ.get("MERGE_SHA"):
            # 已合併的外層管理交易緊接著會以同一份證據走 reconcile-candidate。
            if (not re.fullmatch(r"[0-9a-f]{40}", os.environ["MERGE_SHA"])
                    or not required_acceptance(task) or acceptance_complete(task)
                    or os.environ.get("OBSERVED_CANDIDATE_GENERATION") != task.get("candidate_generation")
                    or os.environ.get("CANDIDATE_HEAD_SHA") != task.get("candidate_sha")
                    or task.get("reviewed_sha") != task.get("candidate_sha")
                    or os.environ.get("PR_URL") != task.get("pr_url")
                    or os.environ.get("CANDIDATE_BRANCH") != task.get("candidate_branch")
                    or os.environ.get("CANDIDATE_CI_STATUS") != "success"):
                raise SystemExit("Invalid merged candidate observation")
        else:
            repair = _validate_managed_ci_repair(state, task)
    if helper_id:
        reason = parent_resume_blocker(state, task, get_task(state, helper_id))
        if reason:
            raise SystemExit(f"Cannot resume {task_id} via {helper_id}: {reason}")
    if task.get("merge_sha") and candidate_required(task) and not merged_acceptance and task.get("reviewed_sha"):
        raise SystemExit("A merged candidate must retain its acceptance route")
    timestamp = iso_now()
    task["status"] = resume_status
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("waiting_for", None)
    task.setdefault("candidate_lifecycle_version", 1)
    # For candidate CI recovery this resolves exactly the fingerprinted set,
    # re-read under the same lock above.
    mark_blockers_resolved(state, task_id)
    if repair:
        # 保留舊核准與失敗。歷史交接只用來綁定退修，不復活 start 撤銷的送審。
        task[CANDIDATE_CI_REPAIR] = repair
        task["execution_branch"] = repair["candidate_branch"]
    elif merged_acceptance:
        # The phase the merge would have entered had the task not been
        # blocked; candidate, review, CI and merge evidence stay as recorded.
        transition_after_merge(state, task, message=message, timestamp=timestamp)
        if task.get("status") != "acceptance":
            raise SystemExit("Merged acceptance resume did not restore the acceptance phase")
    elif resume_basis:
        # Same locked transaction: restore the retained review route through
        # the canonical reconcile path. No new handoff or owner authoring.
        command_reconcile_candidate(state, [task_id, message])
        if task.get("status") != "review":
            raise SystemExit("Candidate CI recovery did not restore the original review route")
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "blocked_task_resumed",
            "task_id": task_id,
            "message": message,
            "resume_status": resume_status,
            "helper_task_id": helper_id or None,
            **({"resume_basis": CANDIDATE_CI_REPAIR, **repair} if repair else {}),
            **({"resume_basis": resume_basis, "candidate_sha": task.get("candidate_sha"),
                "candidate_generation": task.get("candidate_generation")} if resume_basis else {}),
            **({"merge_sha": task.get("merge_sha")} if merged_acceptance else {}),
        }
    )


def validate_merged_acceptance_resume(state: dict[str, Any], task: dict[str, Any]) -> None:
    """Admit a blocked, already merged task back into its acceptance phase.

    Only the structured board record decides: free-text next/messages never
    grant the route. Every check runs before any mutation or log append.
    """
    task_id = str(task.get("id") or "")
    if any(os.environ.get(name, "").strip() for name in (
        "TASK_RESUME_HELPER_ID", "MERGE_SHA", "CANDIDATE_HEAD_SHA", "CANDIDATE_CI_STATUS",
    )):
        raise SystemExit("Merged acceptance resume cannot use a helper or new candidate observations")
    if task.get("external_gate") or (task.get("task_class") == "release" and task.get("mutates_canonical") is False):
        raise SystemExit("Merged acceptance resume cannot resume an external release gate")
    identity = merged_acceptance_resume_identity(task)
    if identity is None:
        raise SystemExit(
            "Merged acceptance resume requires an independently reviewed, same-SHA green and merged candidate"
        )
    if not required_acceptance(task) or acceptance_complete(task):
        raise SystemExit("Merged acceptance resume requires outstanding required acceptance evidence")
    request = task.get("acceptance_review_request")
    if request is not None and (not isinstance(request, dict) or request.get("state") != "declined"):
        raise SystemExit("Merged acceptance resume cannot override an acceptance review request")
    if parse_json_env("TASK_RESUME_ACCEPTANCE_IDENTITY_JSON") != identity:
        raise SystemExit("Merged candidate identity changed before acceptance resume")
    try:
        observed_depends_on = json.loads(os.environ.get("TASK_RESUME_DEPENDS_ON_JSON", ""))
        done_statuses = set(json.loads(os.environ.get("TASK_RESUME_DEPENDENCY_DONE_STATUSES", "")))
    except (json.JSONDecodeError, TypeError) as exc:
        raise SystemExit("Merged acceptance resume requires the observed dependency snapshot") from exc
    if (
        not isinstance(observed_depends_on, list)
        or list(task.get("depends_on") or []) != observed_depends_on
        or not done_statuses
        or not dependencies_satisfied(task, {str(row.get("id")): row for row in state.get("tasks", [])}, done_statuses)
    ):
        raise SystemExit("Dependencies changed or are no longer complete")
    if any(
        isinstance(row, dict) and row.get("task_class") == "unblock"
        and row.get("helper_parent") == task_id and row.get("status") != "done"
        for row in state.get("tasks", [])
    ):
        raise SystemExit("Merged acceptance resume cannot bypass an unfinished unblock helper")
    fingerprint, open_count = open_blocker_fingerprint(state.get("blockers"), task_id)
    # Zero or one: with zero nothing is resolved and historical blockers stay
    # untouched; the exact fingerprint below still binds the observation.
    if open_count > 1:
        raise SystemExit("Merged acceptance resume allows at most one open blocker")
    if os.environ.get("TASK_RESUME_BLOCKER_FINGERPRINT", "").strip() != fingerprint:
        raise SystemExit("Open blockers changed after the Supervisor observation")


def validate_candidate_ci_resume(
    state: dict[str, Any], task: dict[str, Any], resume_status: str, resume_basis: str
) -> None:
    task_id = str(task.get("id") or "")
    if resume_basis != CANDIDATE_CI_RECOVERED or resume_status != "in_progress":
        raise SystemExit("Unsupported candidate CI recovery disposition")
    if os.environ.get("TASK_RESUME_HELPER_ID", "").strip() or os.environ.get("MERGE_SHA", "").strip():
        raise SystemExit("Candidate CI recovery cannot use a helper or merge observation")
    if task.get("external_gate") or (task.get("task_class") == "release" and task.get("mutates_canonical") is False):
        raise SystemExit("Candidate CI recovery cannot resume an external release gate")
    identity = {key: task.get(key) for key in CANDIDATE_CI_RECOVERY_IDENTITY_KEYS}
    if any(not isinstance(value, str) or not value.strip() for value in identity.values()):
        raise SystemExit("Candidate CI recovery requires a complete candidate identity")
    if parse_json_env("TASK_RESUME_CANDIDATE_IDENTITY_JSON") != identity:
        raise SystemExit("Candidate identity changed before CI recovery")
    if os.environ.get("TASK_RESUME_CHAIR_PR_URL", "").strip() != identity["pr_url"]:
        raise SystemExit("Bound candidate PR differs from the Chair-observed PR")
    try:
        observed_depends_on = json.loads(os.environ.get("TASK_RESUME_DEPENDS_ON_JSON", ""))
        done_statuses = set(json.loads(os.environ.get("TASK_RESUME_DEPENDENCY_DONE_STATUSES", "")))
    except (json.JSONDecodeError, TypeError) as exc:
        raise SystemExit("Candidate CI recovery requires the observed dependency snapshot") from exc
    if (
        not isinstance(observed_depends_on, list)
        or list(task.get("depends_on") or []) != observed_depends_on
        or not done_statuses
        or not dependencies_satisfied(task, {str(row.get("id")): row for row in state.get("tasks", [])}, done_statuses)
    ):
        raise SystemExit("Dependencies changed or are no longer complete")
    if candidate_ci_recovery_identity(task) != identity:
        raise SystemExit("Candidate CI recovery requires the original current owner handoff")
    fingerprint, open_count = open_blocker_fingerprint(state.get("blockers"), task_id)
    if open_count != 1:
        # Never resolve an unrelated co-existing blocker along with the CI one.
        raise SystemExit("Candidate CI recovery requires exactly one open blocker")
    if os.environ.get("TASK_RESUME_BLOCKER_FINGERPRINT", "").strip() != fingerprint:
        raise SystemExit("Open blockers changed after the Chair observation")
    if (
        os.environ.get("CANDIDATE_HEAD_SHA", "").strip() != identity["candidate_sha"]
        or os.environ.get("CANDIDATE_BRANCH", "").strip() != identity["candidate_branch"]
        or os.environ.get("PR_URL", "").strip() != identity["pr_url"]
        or os.environ.get("CANDIDATE_CI_STATUS", "").strip().lower() != "success"
    ):
        raise SystemExit("Candidate CI recovery requires matching successful PR observation")


def command_start(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: start <task-id> <message>")
    task_id, message = args[0], args[1]
    validate_next_text(message)
    actor = current_actor()
    ensure_agent(actor)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can start {task_id}")
    if _blocked_reviewed_candidate(task) or (task.get(CANDIDATE_CI_REPAIR) and not repair_dispatch_current(task)):
        raise SystemExit("Supervisor must resolve the reviewed candidate blocker before start")
    if task.get("status") in {"acceptance", "done"}:
        raise SystemExit(
            f"Cannot start {task_id} from {task['status']}; use note/progress for a status report, "
            "record-acceptance for evidence, or an explicit reviewer reopen for code changes"
        )
    timestamp = iso_now()
    if task.get("candidate_sha"):
        # Explicit owner work requires a fresh handoff, even at the same SHA.
        task["candidate_review_handoff"] = None
    task["status"] = "in_progress"
    task["last_update"] = timestamp
    task["next"] = message
    mark_handoffs_done_for_actor(state, task_id, actor)
    mark_blockers_resolved(state, task_id)
    append_log({"ts": timestamp, "agent": actor, "type": "start", "task_id": task_id, "message": message})


def command_progress(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: progress <task-id> <message>")
    task_id, message = args[0], args[1]
    validate_next_text(message)
    actor = current_actor()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can progress {task_id}")
    if task.get("status") in {"acceptance", "done"}:
        # Acceptance workers report verification progress without changing the
        # already merged candidate. Reopening implementation is a separate
        # reviewer action; a status report must never discard its provenance.
        command_note(state, args)
        return
    timestamp = iso_now()
    if task["status"] in {"backlog", "todo", "integrating"}:
        task["status"] = "in_progress"
        clear_candidate_evidence(task)
    task["last_update"] = timestamp
    task["next"] = message
    mark_handoffs_done_for_actor(state, task_id, actor)
    append_log({"ts": timestamp, "agent": actor, "type": "progress", "task_id": task_id, "message": message})


def command_note(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: note <task-id> <message>")
    task_id, message = args[0], args[1]
    validate_next_text(message)
    actor = current_actor()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    timestamp = iso_now()
    task["last_update"] = timestamp
    task["next"] = message
    append_log({"ts": timestamp, "agent": actor, "type": "note", "task_id": task_id, "message": message})


def _require_acceptance_review_snapshot(task: dict[str, Any]) -> dict[str, str]:
    snapshot = acceptance_review_snapshot(task)
    if snapshot is None:
        raise SystemExit("Acceptance review requires a locked acceptance candidate with same-SHA review/CI and merge")
    try:
        supplied_snapshot = parse_json_env("ACCEPTANCE_REVIEW_SNAPSHOT_JSON")
    except (ValueError, TypeError) as exc:
        raise SystemExit(f"Invalid ACCEPTANCE_REVIEW_SNAPSHOT_JSON: {exc}") from exc
    if supplied_snapshot != snapshot:
        raise SystemExit("ACCEPTANCE_REVIEW_SNAPSHOT_JSON must exactly match the current original-task snapshot")
    return snapshot


def command_request_acceptance_review(state: dict[str, Any], args: list[str]) -> None:
    if len(args) != 3 or any(not value.strip() for value in args):
        raise SystemExit("Usage: request-acceptance-review <task-id> <reason> <evidence-ref>")
    task_id, reason, evidence_ref = args
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    actor = current_actor()
    if actor not in {task.get("owner"), task.get("reviewer"), "Supervisor"}:
        raise SystemExit("Only the owner, reviewer, or Supervisor can request acceptance review")
    snapshot = _require_acceptance_review_snapshot(task)
    if pending_acceptance_review(task):
        raise SystemExit("An acceptance review request is already pending; await the assigned reviewer")
    request = {
        **snapshot, "request_id": uuid.uuid4().hex, "state": "pending",
        "requested_by": actor, "requested_at": iso_now(), "reason": reason, "evidence_ref": evidence_ref,
    }
    task["acceptance_review_request"] = request
    append_log({"ts": request["requested_at"], "agent": actor, "type": "acceptance_review_requested",
                "task_id": task_id, "message": reason, "request": dict(request)})


def _require_pending_acceptance_review(task: dict[str, Any], request_id: str) -> dict[str, Any]:
    _require_acceptance_review_snapshot(task)
    request = pending_acceptance_review(task)
    if request is None or request_id != request["request_id"]:
        raise SystemExit("Acceptance review request changed; discard stale decision")
    return dict(request)


def _resolve_acceptance_review(task: dict[str, Any], request: dict[str, Any], state: str, message: str) -> None:
    resolved = {**request, "state": state, "resolved_by": current_actor(), "resolved_at": iso_now(),
                "resolution": message}
    task["acceptance_review_request"] = resolved
    append_log({"ts": resolved["resolved_at"], "agent": current_actor(), "type": "acceptance_review_resolved",
                "task_id": task["id"], "message": message, "request": dict(resolved)})


def command_decline_acceptance_review(state: dict[str, Any], args: list[str]) -> None:
    if len(args) != 3 or any(not value.strip() for value in args):
        raise SystemExit("Usage: decline-acceptance-review <task-id> <request-id> <message>")
    task = get_task(state, args[0])
    if task is None:
        raise SystemExit(f"Unknown task: {args[0]}")
    if current_actor() != task.get("reviewer") or current_actor() == task.get("owner"):
        raise SystemExit("Only the assigned reviewer can decline acceptance review")
    request = _require_pending_acceptance_review(task, args[1])
    _resolve_acceptance_review(task, request, "declined", args[2])


def command_reopen(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: reopen <task-id> <message>")
    task_id, message = args[0], args[1]
    validate_next_text(message)
    actor = current_actor()
    ensure_agent(actor)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if actor not in {owner, reviewer}:
        raise SystemExit(f"Only the owner ({owner}) or reviewer ({reviewer}) can reopen {task_id}")
    if _blocked_reviewed_candidate(task) or task.get(CANDIDATE_CI_REPAIR):
        raise SystemExit("Cannot discard the blocked candidate or its CI repair history")
    if task.get("status") in {"acceptance", "done"} and actor != reviewer:
        raise SystemExit(f"Only the reviewer ({reviewer}) can reopen {task_id} from {task['status']}")
    reviewed_sha = os.environ.get("REVIEWED_SHA", "").strip()
    if reviewed_sha and reviewed_sha != str(task.get("candidate_sha") or ""):
        raise SystemExit("REVIEWED_SHA must match the candidate being reopened")
    request = task.get("acceptance_review_request")
    if task.get("status") == "acceptance" and request is not None:
        if not isinstance(request, dict) or request.get("state") not in ("declined", "reopened"):
            request = _require_pending_acceptance_review(task, os.environ.get("ACCEPTANCE_REVIEW_REQUEST_ID", ""))
            _resolve_acceptance_review(task, request, "reopened", message)
    timestamp = iso_now()
    task["status"] = "in_progress"
    clear_candidate_evidence(task)
    task.pop("acceptance_evidence", None)
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("waiting_for", None)
    mark_blockers_resolved(state, task_id)
    mark_handoffs_done(state, task_id)
    if actor == reviewer and owner and owner != reviewer:
        state.setdefault("handoffs", []).append(
            {
                "task_id": task_id,
                "from": reviewer,
                "to": owner,
                "message": message,
                "status": "pending",
                "created_at": timestamp,
            }
        )
    append_log({"ts": timestamp, "agent": actor, "type": "reopen", "task_id": task_id, "message": message})


def command_handoff(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 3:
        raise SystemExit("Usage: handoff <task-id> <to-agent> <message>")
    task_id, to_agent, message = args[0], canonical_agent_name(args[1]), args[2]
    validate_next_text(message)
    actor = current_actor()
    ensure_agent(actor)
    ensure_agent(to_agent)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can hand off {task_id} for review")
    if _blocked_reviewed_candidate(task):
        raise SystemExit("Resolve the reviewed candidate blocker before handing off new work")
    if task.get("reviewer") != to_agent:
        raise SystemExit(
            f"{task_id} handoff target must match the assigned reviewer ({task.get('reviewer')}); reassign reviewer first if needed"
        )
    candidate_sha = os.environ.get("CANDIDATE_SHA", "").strip()
    candidate_branch = os.environ.get("CANDIDATE_BRANCH", "").strip()
    if candidate_required(task):
        if not candidate_sha:
            raise SystemExit("handoff requires CANDIDATE_SHA for canonical tasks")
        resolved_sha = resolve_full_commit_sha(candidate_sha)
        if resolved_sha is None:
            raise SystemExit(f"CANDIDATE_SHA does not resolve to a local commit: {candidate_sha}")
        # Store the full SHA, never the abbreviation the caller typed. GitHub
        # reports full SHAs and every downstream check compares exactly.
        candidate_sha = resolved_sha
        if not candidate_branch:
            raise SystemExit("handoff requires CANDIDATE_BRANCH for canonical tasks")
    else:
        candidate_sha = "not_applicable"
        candidate_branch = "not_applicable"

    repair = task.get(CANDIDATE_CI_REPAIR)
    if repair and (not repair_dispatch_current(task) or candidate_sha == repair["candidate_sha"]
                   or candidate_branch != repair["candidate_branch"]
                   or os.environ.get("PR_URL", "").strip() != repair["pr_url"]):
        raise SystemExit("CI repair requires a new candidate on the original PR and branch")
    timestamp = iso_now()
    clear_candidate_evidence(task)
    task["candidate_generation"] = uuid.uuid4().hex
    task["candidate_sha"] = candidate_sha
    task["candidate_branch"] = candidate_branch
    task["candidate_review_handoff"] = {key: task[key] for key in HANDOFF_KEYS}
    pr_url = os.environ.get("PR_URL", "").strip()
    if pr_url:
        task["pr_url"] = pr_url
    task["status"] = "review"
    task["last_update"] = timestamp
    task["next"] = message
    mark_handoffs_done_for_actor(state, task_id, actor)
    mark_blockers_resolved(state, task_id)
    state.setdefault("handoffs", []).append(
        {
            "task_id": task_id,
            "from": actor,
            "to": to_agent,
            "message": message,
            "status": "pending",
            "created_at": timestamp,
        }
    )
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "candidate_handoff",
            "task_id": task_id,
            "candidate_sha": candidate_sha,
            "message": f"Candidate {candidate_sha[:12]} handed to {to_agent}: {message}",
        }
    )


def command_blocker(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 3:
        raise SystemExit("Usage: blocker <task-id> <message> <waiting-for>")
    task_id, message, waiting_for = args[0], args[1], canonical_agent_name(args[2])
    validate_next_text(message)
    actor = current_actor()
    ensure_agent(actor)
    ensure_agent(waiting_for)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can block {task_id}")
    timestamp = iso_now()
    task["status"] = "blocked"
    task["waiting_for"] = waiting_for
    task["last_update"] = timestamp
    task["next"] = message
    mark_handoffs_done_for_actor(state, task_id, actor)
    state.setdefault("blockers", []).append(
        {
            "task_id": task_id,
            "owner": actor,
            "waiting_for": waiting_for,
            "message": message,
            "status": "open",
            "created_at": timestamp,
        }
    )
    append_log({"ts": timestamp, "agent": actor, "type": "blocker", "task_id": task_id, "message": f"Blocked on {waiting_for}: {message}"})


def command_system_block(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: system-block <task-id> <message>")
    task_id, message = args[0], args[1]
    validate_next_text(message)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    timestamp = iso_now()
    task["status"] = "blocked"
    task["next"] = message
    task["last_update"] = timestamp
    evidence_ref = os.environ.get("EVIDENCE_REF", "").strip()
    if evidence_ref:
        refs = list(task.get("evidence_refs") or [])
        if evidence_ref not in refs:
            refs.append(evidence_ref)
        task["evidence_refs"] = refs
    append_log(
        {
            "ts": timestamp,
            "agent": current_actor("Supervisor"),
            "type": "system_block",
            "task_id": task_id,
            "message": message,
        }
    )


def command_done(state: dict[str, Any], args: list[str]) -> None:
    raise SystemExit(
        "done is derived by the candidate lifecycle. Owners hand off a locked candidate; "
        "reviewers approve it; the GitHub bus records same-SHA CI and merge; "
        "record-acceptance supplies any remaining external evidence."
    )


def command_approve(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: approve <task-id> <message>")
    task_id, message = args[0], args[1]
    validate_next_text(message)
    actor = current_actor()
    ensure_agent(actor)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("reviewer") != actor:
        raise SystemExit(f"Only the reviewer ({task.get('reviewer')}) can approve {task_id}")
    if task.get("status") != "review":
        raise SystemExit(f"{task_id} must be in review before it can move to integrating")
    if not candidate_is_locked(task):
        raise SystemExit(f"{task_id} has no locked candidate to approve")

    candidate_sha = str(task.get("candidate_sha") or "")
    reviewed_sha = os.environ.get("REVIEWED_SHA", "").strip() or candidate_sha
    # A reviewer naming the candidate in abbreviated form is naming the same
    # commit, so resolve both before rejecting. What gets recorded is always
    # candidate_sha itself: reviewed_sha has to stay byte-identical to it,
    # because every later gate compares the two with exact equality.
    if reviewed_sha != candidate_sha:
        resolved_reviewed = resolve_full_commit_sha(reviewed_sha)
        resolved_candidate = resolve_full_commit_sha(candidate_sha)
        if (
            resolved_reviewed is None
            or resolved_candidate is None
            or resolved_reviewed != resolved_candidate
        ):
            raise SystemExit("REVIEWED_SHA must exactly match CANDIDATE_SHA")
    reviewed_sha = candidate_sha

    if not candidate_required(task):
        validate_completion_handoffs(state, task, message)

    if not reviewer_eligible(task, actor):
        raise SystemExit("Reviewer is not independent for this candidate")
    timestamp = iso_now()
    task["reviewed_sha"] = reviewed_sha
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("waiting_for", None)

    review_notes = parse_delimited_env("REVIEW_NOTES_ZH")
    if review_notes:
        task["review_notes_zh"] = review_notes

    review_file = os.environ.get("REVIEW_FILE", "").strip()
    if review_file:
        task["review_file"] = review_file

    mark_blockers_resolved(state, task_id)
    mark_handoffs_done(state, task_id)
    if candidate_required(task):
        task["status"] = "integrating"
    else:
        task["merge_sha"] = "not_applicable"
        transition_after_merge(state, task, message=message, timestamp=timestamp)
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "candidate_approved",
            "task_id": task_id,
            "candidate_sha": reviewed_sha,
            "message": message,
        }
    )


def command_reconcile_candidate(state: dict[str, Any], args: list[str]) -> None:
    if not args:
        raise SystemExit("Usage: reconcile-candidate <task-id> [message]")
    task_id = args[0]
    if len(args) > 1:
        validate_next_text(args[1])
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("status") == "done":
        return
    generation = os.environ.get("OBSERVED_CANDIDATE_GENERATION")
    if (task.get(CANDIDATE_CI_REPAIR) or _blocked_reviewed_candidate(task)
            or (generation and generation != task.get("candidate_generation"))):
        raise SystemExit("Cannot reconcile a blocked, returned or superseded candidate")

    candidate_sha = str(task.get("candidate_sha") or "").strip()
    if not candidate_sha or candidate_sha == "not_applicable":
        return
    head_sha = os.environ.get("CANDIDATE_HEAD_SHA", "").strip()
    ci_status = os.environ.get("CANDIDATE_CI_STATUS", "").strip().lower()
    merge_sha = os.environ.get("MERGE_SHA", "").strip()
    timestamp = iso_now()

    if ci_status and ci_status not in CANDIDATE_CI_STATUSES:
        raise SystemExit(f"CANDIDATE_CI_STATUS must be one of: {', '.join(sorted(CANDIDATE_CI_STATUSES))}")
    if head_sha and commit_sha_differs(candidate_sha, head_sha):
        task["status"] = "in_progress"
        clear_candidate_evidence(task)
        task["last_update"] = timestamp
        task["next"] = "Candidate changed after review; previous review and CI evidence were invalidated."
        mark_handoffs_done(state, task_id)
        append_log(
            {
                "ts": timestamp,
                "agent": current_actor("Supervisor"),
                "type": "candidate_invalidated",
                "task_id": task_id,
                "candidate_sha": candidate_sha,
                "head_sha": head_sha,
                "message": task["next"],
            }
        )
        return

    observed_branch = os.environ.get("CANDIDATE_BRANCH", "").strip()
    if observed_branch and task.get("candidate_branch") and task["candidate_branch"] != observed_branch:
        raise SystemExit("CANDIDATE_BRANCH must match the frozen handoff branch")

    # Validate completion before copying candidate metadata into the live task.
    # Review/failure updates and incomplete acceptance do not resolve a parent.
    if (
        task.get("status") != "review"
        and ci_status not in {"failure", "merge_conflict", "closed"}
        and merge_sha
        and task.get("reviewed_sha") == candidate_sha
    ):
        effective_ci_sha = candidate_sha if ci_status else task.get("ci_sha")
        if effective_ci_sha != candidate_sha or (ci_status or task.get("ci_status")) != "success":
            raise SystemExit("Cannot record merge without successful CI for the same candidate SHA")
        validate_completion_handoffs(
            state, task,
            args[1] if len(args) > 1 else f"Candidate {candidate_sha[:12]} merged as {merge_sha[:12]}.",
        )

    for env_name, key in (("PR_URL", "pr_url"), ("CANDIDATE_BRANCH", "candidate_branch"), ("CI_RUN_URL", "ci_run_url")):
        value = os.environ.get(env_name, "").strip()
        if value:
            task[key] = value
    if ci_status:
        task["ci_status"] = ci_status
        task["ci_sha"] = candidate_sha

    if task.get("status") == "review" and ci_status not in {"failure", "merge_conflict", "closed"}:
        task["last_update"] = timestamp
        task["next"] = args[1] if len(args) > 1 else f"Candidate {candidate_sha[:12]} is ready for reviewer evidence."
    elif ci_status in {"failure", "merge_conflict", "closed"}:
        task["status"] = "in_progress"
        if ci_status in {"merge_conflict", "closed"}:
            # Unlike retryable CI, these observations require owner repair.
            task["candidate_review_handoff"] = None
        task["last_update"] = timestamp
        task["next"] = args[1] if len(args) > 1 else f"Candidate CI {ci_status}; owner must repair and hand off a new candidate."
        mark_handoffs_done(state, task_id)
    elif task.get("status") == "blocked":
        # CI/merge observations cannot resume an explicitly blocked task.
        pass
    elif merge_sha:
        if task.get("reviewed_sha") != candidate_sha:
            owner_continuation = (
                task.get("status") == "in_progress" or "candidate_review_handoff" in task
            ) and not candidate_review_handoff_is_current(task)
            task["status"] = "in_progress" if owner_continuation else "review"
            task["last_update"] = timestamp
            task["next"] = (
                f"Merged candidate {candidate_sha[:12]} requires owner continuation and a fresh review handoff."
                if owner_continuation else
                f"Merged candidate {candidate_sha[:12]} still requires independent same-SHA reviewer approval."
            )
            append_log({"ts": timestamp, "agent": current_actor("Supervisor"),
                        "type": "candidate_review_required", "task_id": task_id,
                        "candidate_sha": candidate_sha, "message": task["next"]})
            return
        if task.get("ci_sha") != candidate_sha or task.get("ci_status") != "success":
            raise SystemExit("Cannot record merge without successful CI for the same candidate SHA")
        task["merge_sha"] = merge_sha
        transition_after_merge(
            state,
            task,
            message=args[1] if len(args) > 1 else f"Candidate {candidate_sha[:12]} merged as {merge_sha[:12]}.",
            timestamp=timestamp,
        )
    elif task.get("status") in {"in_progress", "integrating"} and task.get("reviewed_sha") != candidate_sha:
        # Positive CI is not approval. Restore the original review route only
        # while its owner handoff still describes this exact generation.
        task["status"] = "review" if (
            task.get("ci_status") in {"queued", "running", "success"}
            and candidate_review_handoff_is_current(task)
        ) else "in_progress"
        task["last_update"] = timestamp
        task["next"] = (
            f"Candidate {candidate_sha[:12]} still requires independent same-SHA reviewer approval."
            if task["status"] == "review" else
            f"Candidate {candidate_sha[:12]} requires owner continuation and a fresh review handoff."
        )
    elif task.get("status") in {"in_progress", "integrating"}:
        task["status"] = "integrating"
        task["last_update"] = timestamp
        task["next"] = args[1] if len(args) > 1 else f"Candidate {candidate_sha[:12]} is awaiting same-SHA CI/merge evidence."

    append_log(
        {
            "ts": timestamp,
            "agent": current_actor("Supervisor"),
            "type": "candidate_reconciled",
            "task_id": task_id,
            "candidate_sha": candidate_sha,
            "ci_status": ci_status,
            "merge_sha": merge_sha,
            "message": task.get("next"),
        }
    )


def command_record_acceptance(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: record-acceptance <task-id> <message>")
    task_id, message = args[0], args[1]
    validate_next_text(message)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    actor = current_actor()
    allowed = {canonical_agent_name(task.get("owner")), canonical_agent_name(task.get("reviewer")), "Supervisor"}
    if actor not in allowed:
        raise SystemExit(f"Only the owner, reviewer, or Supervisor can record acceptance for {task_id}")
    if task.get("status") != "acceptance":
        raise SystemExit(f"{task_id} is not awaiting acceptance evidence")

    evidence = parse_json_env("ACCEPTANCE_EVIDENCE_JSON")
    allowed_keys = set(required_acceptance(task))
    unexpected = sorted(set(evidence) - allowed_keys)
    if unexpected:
        raise SystemExit(f"Acceptance evidence is not required for {task_id}: {', '.join(unexpected)}")
    if not evidence:
        raise SystemExit("ACCEPTANCE_EVIDENCE_JSON must include at least one required evidence key")
    validate_acceptance_evidence(task, evidence)
    projected = {**task, "acceptance_evidence": {**(task.get("acceptance_evidence") or {}), **evidence}}
    validate_completion_handoffs(state, projected, message)
    task.setdefault("acceptance_evidence", {}).update(evidence)
    timestamp = iso_now()
    transition_after_merge(state, task, message=message, timestamp=timestamp)
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "acceptance_recorded",
            "task_id": task_id,
            "message": message,
        }
    )


def command_migrate_candidate_lifecycle(state: dict[str, Any], _args: list[str]) -> None:
    """One-way conversion of pre-candidate state. It never trusts old approvals."""
    timestamp = iso_now()
    migrated = 0
    for task in state.get("tasks", []):
        if not isinstance(task, dict):
            continue
        if task.get("candidate_lifecycle_version") == 1:
            continue
        legacy_status = str(task.get("status") or "")
        legacy_required = str(task.get("required_integration_status") or "").strip().lower()
        required = required_acceptance(task)
        if legacy_required == "dev_deployed" and "dev_deployed" not in required:
            required.append("dev_deployed")
        for field in task.get("required_evidence_fields") or []:
            name = str(field).strip()
            if name and name not in required:
                required.append(name)
        if required:
            task["required_acceptance"] = required

        legacy_evidence = {
            key: task.get(key)
            for key in required
            if str(task.get(key) or "").strip()
        }
        if legacy_required == "dev_deployed" and all(
            str(task.get(key) or "").strip()
            for key in ("dev_deploy_run_url", "dev_deploy_sha", "dev_deploy_source_ref")
        ):
            legacy_evidence["dev_deployed"] = task.get("dev_deploy_run_url")
        if legacy_evidence:
            task.setdefault("acceptance_evidence", {}).update(legacy_evidence)

        if legacy_status == "review_approved":
            task["status"] = "in_progress"
            task["next"] = "Legacy review approval was not bound to a candidate SHA; owner must hand off a new candidate."
            mark_handoffs_done(state, str(task.get("id") or ""))
        if legacy_status != "done":
            for key in LEGACY_INTEGRATION_FIELDS:
                task.pop(key, None)
        task["candidate_lifecycle_version"] = 1
        task["candidate_lifecycle_migrated_at"] = timestamp
        migrated += 1
    append_log(
        {
            "ts": timestamp,
            "agent": current_actor("Supervisor"),
            "type": "candidate_lifecycle_migrated",
            "message": f"Migrated {migrated} task records to candidate lifecycle v1.",
        }
    )
    print(f"migrate-candidate-lifecycle: migrated {migrated} task record(s)")


CANDIDATE_SHA_FIELDS = ("candidate_sha", "reviewed_sha", "ci_sha", "merge_sha")


def command_normalize_candidate_shas(state: dict[str, Any], args: list[str]) -> None:
    """Rewrite abbreviated commit SHAs on the board to their full 40 characters.

    Repairs records written before `handoff` resolved the value it was given.
    Every gate downstream compares these fields with exact string equality
    against each other and against GitHub's full `headRefOid`, so a short SHA
    silently excludes the task from candidate reconciliation and auto-merge.

    Fields are normalised independently, which preserves the equalities that
    matter: two fields holding the same abbreviation resolve to the same full
    SHA, and two that differed still differ. A value that does not resolve in
    this clone is left exactly as it is rather than guessed at.
    """
    timestamp = iso_now()
    changed: list[str] = []
    for task in state.get("tasks", []) or []:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "")
        for field in CANDIDATE_SHA_FIELDS:
            value = str(task.get(field) or "").strip()
            if not value or value == "not_applicable" or len(value) == 40:
                continue
            resolved = resolve_full_commit_sha(value)
            if resolved is None or resolved == value:
                continue
            task[field] = resolved
            changed.append(f"{task_id}.{field}: {value} -> {resolved[:12]}")
            append_log(
                {
                    "ts": timestamp,
                    "agent": current_actor("Supervisor"),
                    "type": "candidate_sha_normalized",
                    "task_id": task_id,
                    "field": field,
                    "message": f"Expanded abbreviated {field} {value} to its full commit SHA.",
                }
            )
    for line in changed:
        print(f"normalize-candidate-shas: {line}")
    print(f"normalize-candidate-shas: normalized {len(changed)} field(s)")


def command_mode(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 1:
        raise SystemExit("Usage: mode <discussion_planning|supervisor_managed_execution> [message]")
    mode = args[0].strip()
    message = args[1] if len(args) > 1 else f"Switched supervisor mode to {mode}"
    if mode not in VALID_EXECUTION_MODES:
        raise SystemExit(f"Unsupported execution mode: {mode}")

    timestamp = iso_now()
    state["execution_mode"] = mode
    if mode == "supervisor_managed_execution":
        state["consensus_status"] = "accepted"
    else:
        state["consensus_status"] = "workflow_ready"

    append_log(
        {
            "ts": timestamp,
            "agent": current_actor(),
            "type": "mode",
            "message": message,
        }
    )


def command_sync(state: dict[str, Any], _args: list[str]) -> None:
    # Kept as a no-op entrypoint for the periodic supervisor call. Git history
    # is deliberately not a source of truth for task completion.
    return None


def command_prompt(state: dict[str, Any], _args: list[str]) -> None:
    print(build_onboarding_prompt(state))


def _archived_ids(state: dict[str, Any]) -> set[str]:
    index = state.get("archived_task_ids", [])
    if isinstance(index, dict):
        return {key for key, present in index.items() if present}
    if not isinstance(index, list) or not all(isinstance(key, str) for key in index):
        raise SystemExit("Invalid archived_task_ids")
    return set(index)


def _read_archived(ids: set[str]) -> dict[str, dict[str, Any]]:
    """Only resolve IDs committed in the board snapshot, never orphan appends."""
    if not ids:
        return {}
    try:
        with TASK_ARCHIVE_FILE.open("rb") as handle:
            bodies = _archive_bodies(handle, ids)
    except OSError as exc:
        raise SystemExit(f"Task archive unavailable: {exc}") from exc
    result = {}
    for key in sorted(ids):
        if key not in bodies:
            raise SystemExit(f"Missing task archive evidence: {key}")
        body = bodies[key]
        if body is None:
            raise SystemExit(f"Task archive conflict: {key}")
        result[key] = body
    return result


def command_show(state: dict[str, Any], args: list[str]) -> dict[str, Any]:
    """show <task-id> returns one live task or its committed archive body."""
    if not args:
        raise SystemExit("Usage: show <task-id>")
    task_id = args[0].strip()
    task = get_task(state, task_id)
    if task is None:
        if task_id not in _archived_ids(state):
            raise SystemExit(f"Task not found: {task_id}")
        task = _read_archived({task_id})[task_id]
    return task


def command_development_history(state: dict[str, Any], args: list[str]) -> list[dict[str, Any]]:
    """Read the contiguous DEV, DEV-2, ... delivery chain in one board snapshot."""
    if len(args) != 1 or not args[0].strip():
        raise SystemExit("Usage: development-history <parent-task-id>")
    parent = args[0].strip()
    pattern = re.compile(re.escape(parent) + r"-DEV(?:-([0-9]+))?")
    live = {}
    for task in state["tasks"]:
        key = task["id"]
        if pattern.fullmatch(key):
            if key in live:
                raise SystemExit(f"Duplicate live task: {key}")
            live[key] = task
    archived = {key for key in _archived_ids(state) if pattern.fullmatch(key)}
    children = {**_read_archived(archived - live.keys()), **live}
    if not children:
        raise SystemExit(f"No development history: {parent}")
    deliveries = []
    generations = set()
    merges = set()
    for n in range(1, len(children) + 1):
        key = f"{parent}-DEV" + (f"-{n}" if n > 1 else "")
        task = children.get(key)
        if task is None:
            raise SystemExit(f"Missing development generation: {key}")
        generation = task.get("candidate_generation")
        merge = task.get("merge_sha")
        if (
            task.get("development_for") != parent
            or task.get("status") != "done"
            or not isinstance(generation, str)
            or not generation.strip()
            or generation in generations
            or not isinstance(merge, str)
            or not re.fullmatch(r"[0-9a-fA-F]{40}", merge)
            or merge.lower() in merges
        ):
            raise SystemExit(f"Invalid development evidence: {key}")
        generations.add(generation)
        merges.add(merge.lower())
        deliveries.append(task)
    return deliveries


def command_list(state: dict[str, Any], args: list[str]) -> None:
    """Print compact one-line-per-task summary (id, status, owner, reviewer,
    last_update). Filterable by --status / --owner / --reviewer / --phase to
    keep output small. Usage:

      list                              # all tasks
      list --status in_progress         # only tasks in this status
      list --owner Codex2 --status todo # combine filters
    """
    filters = {}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--") and i + 1 < len(args):
            filters[a[2:]] = args[i + 1].strip()
            i += 2
        else:
            i += 1
    tasks = state.get("tasks", []) or []
    rows = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if any(str(t.get(k) or "") != v for k, v in filters.items()):
            continue
        rows.append(t)
    for t in rows:
        print(
            "{id:<32s} {status:<16s} owner={owner:<10s} reviewer={reviewer:<10s} {last}".format(
                id=str(t.get("id") or "")[:32],
                status=str(t.get("status") or "")[:16],
                owner=str(t.get("owner") or "-")[:10],
                reviewer=str(t.get("reviewer") or "-")[:10],
                last=str(t.get("last_update") or "")[:19],
            )
        )
    if not rows:
        print("(no matches)")


def command_audit(state: dict[str, Any], args: list[str]) -> None:
    audit_name = args[0].strip().lower() if args else "doc-sync"
    if audit_name != "doc-sync":
        raise SystemExit("Usage: audit [doc-sync]")
    success, lines = build_doc_sync_audit_report(state)
    print("\n".join(lines))
    if not success:
        raise SystemExit(1)


def _command_runtime() -> TaskBoardCommandRuntime:
    return TaskBoardCommandRuntime(
        status_file=STATUS_FILE,
        load_state=load_state,
        save_state=save_state,
        sync_all=sync_all,
        read_only_commands={
        "audit": command_audit,
        "prompt": command_prompt,
        "show": command_show,
        "development-history": command_development_history,
        "list": command_list,
        },
        mutation_commands={
        "assign": command_assign,
        "create-bounded-continuation": command_create_bounded_continuation,
        "reassign": command_reassign,
        "resume-blocked": command_resume_blocked,
        "start": command_start,
        "progress": command_progress,
        "note": command_note,
        "reopen": command_reopen,
        "request-acceptance-review": command_request_acceptance_review,
        "decline-acceptance-review": command_decline_acceptance_review,
        "handoff": command_handoff,
        "blocker": command_blocker,
        "system-block": command_system_block,
        "done": command_done,
        "approve": command_approve,
        "reconcile-candidate": command_reconcile_candidate,
        "record-acceptance": command_record_acceptance,
        "migrate-candidate-lifecycle": command_migrate_candidate_lifecycle,
        "normalize-candidate-shas": command_normalize_candidate_shas,
        "mode": command_mode,
        "sync": command_sync,
        },
    )


def execute_command(command: str, args: list[str]) -> Any:
    return TaskBoardCommandExecutor(_command_runtime()).execute_with_result(command, args)


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "sync"
    payload = execute_command(command, argv[2:])
    if command in {"show", "development-history"}:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
