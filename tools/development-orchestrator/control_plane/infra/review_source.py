"""Use the submitted Git range for ordinary reviews. Never write board evidence."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from common import ROOT, load_config
from control_plane.domain.task_records import task_is_dispatch_eligible_for_agent as eligible


def _source_independent(task: dict[str, Any], reviewer: str, root: Path) -> bool | None:
    """None means source attribution is incomplete, so no expanded eligibility."""
    try:
        config = load_config()
        agents = config["agents"]
    except (OSError, KeyError, RuntimeError, ValueError):
        return None

    def identity(name: str) -> str | None:
        key = str(name or "").strip().casefold()
        matches = [(k, a) for k, a in agents.items()
                   if key and key in (k.casefold(), str(a.get("display_name") or "").strip().casefold())]
        if len(matches) != 1:
            return None
        lane, agent = matches[0]
        if agent.get("dispatch_slot_for") or agent.get("slot_id"):
            return None
        provider = agent.get("provider") or lane
        account = config.get("providers", {}).get(provider, {}).get("account")
        return str(agent.get("account_pool") or agent.get("account_id") or agent.get("account")
                   or account or provider).strip().casefold()

    # The outgoing reviewer may have left the roster. Their handoff must
    # still match the candidate, but their account is not the proposed signer.
    target = identity(reviewer)
    owner = identity(task.get("owner"))
    if target and target == owner:
        return False
    if not target or not owner:
        return False if task.get("candidate_review_handoff") else None

    handoff = task.get("candidate_review_handoff")
    fields = ("owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation")
    if "candidate_review_handoff" not in task:
        return None
    if not isinstance(handoff, dict) or any(
        not isinstance(task.get(k), str) or not task[k].strip() or task[k] != handoff.get(k) for k in fields
    ):
        return False
    sha = task["candidate_sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha):
        return False
    try:
        # Read all commits, not just the last agent to touch the branch.
        result = subprocess.run(
            ["git", "--no-replace-objects", "log", "--format=%H %P%x1f%B%x00", f"refs/remotes/origin/dev..{sha}"],
            cwd=root, capture_output=True, text=True, timeout=5, check=True,
        )
    except (OSError, KeyError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None

    complete = True
    attributed = False
    for entry in result.stdout.strip().rstrip("\0").split("\0"):
        parents, sep, message = entry.strip().partition("\x1f")
        commits = parents.split()
        tags = re.findall(r"^LLM-Agent:[ \t]*(.+?)\s*$", message, re.I | re.M)
        writers = {identity(tag.strip()) for tag in tags}
        if target in writers:
            return False
        if not sep or len(commits) not in (2, 3):
            complete = False
            continue
        if not tags and len(commits) == 3:
            # An automatic merge contributes no independent edits. A manual
            # resolution still needs its own attribution.
            try:
                delta = subprocess.run(
                    ["git", "--no-replace-objects", "show", "--remerge-diff", "--format=",
                     "--no-ext-diff", "--no-textconv", commits[0]],
                    cwd=root, capture_output=True, timeout=5, check=True,
                )
            except (OSError, subprocess.SubprocessError):
                complete = False
            else:
                if delta.stdout.strip() or delta.stderr.strip():
                    complete = False
            continue
        if not writers or None in writers:
            complete = False
        else:
            attributed = True
    return True if complete and attributed else None


def task_is_dispatch_eligible_for_agent(
    task: dict[str, Any], agent_name: str, role: str | None = None, *, root: Path = ROOT,
    reopening: bool = False,
) -> bool:
    if task.get("status") != "review" or role not in (None, "reviewer"):
        return eligible(task, agent_name, role)
    if not agent_name or agent_name.casefold() == str(task.get("owner")).casefold():
        return False
    if any(task.get(k) for k in (
        "human_hold", "waiting_for", "non_dispatchable", "approval_binding", "review_binding",
        "operator_hold", "operator_pause", "manual_hold", "dispatch_hold_reason",
        "pending_review_decision", "review_decision_intent",
    )):
        return False
    # Returning a submission for rework consumes prior review evidence.
    # It grants no authority to approve, dispatch, or replace the reviewer.
    if (task.get("reviewed_sha") or task.get("merge_sha")) and not (
        reopening and agent_name == task.get("reviewer")
    ):
        return False
    proof = _source_independent(task, agent_name, root)
    if proof is None and agent_name.strip().casefold() in {
        str(previous).strip().casefold() for previous in task.get("previous_owners") or ()
    }:
        return False
    return proof is not False and eligible(task, agent_name, "reviewer", independent=proof is True)
