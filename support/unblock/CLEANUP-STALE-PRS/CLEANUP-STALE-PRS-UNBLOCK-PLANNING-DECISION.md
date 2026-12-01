# CLEANUP-STALE-PRS planning-decision unblock record

Date: 2026-12-01

## Decision

There is no outstanding product, domain, or implementation-contract decision
for `CLEANUP-STALE-PRS`.  Its stated scope is the already-completed external
maintenance of GitHub PRs #9, #2, and #3: add explanatory comments where
needed and close the stale PRs without changing `main` or `dev`.

The parent must therefore be treated as a non-canonical, evidence-only task
(`mutates_canonical: false`).  It must use the report/verification candidate
identity `candidate_sha=not_applicable` and
`candidate_branch=not_applicable`; it must not manufacture a source commit or
PR merely to satisfy the canonical-candidate lifecycle.

This is a scope cut, not a relaxation of a product acceptance condition:
`CLEANUP-STALE-PRS` has no repository artifact to change after its external
GitHub actions, and it explicitly must not change `main`.

## Evidence inspected

| Parent acceptance / finding | Actual evidence | Conclusion |
| --- | --- | --- |
| #9 was superseded and should be closed | Parent task receipt records `CLOSED`, `CONFLICTING`, and comment [7299091101](https://github.com/ajoe734/travel-ai-platform/pull/9#issuecomment-7299091101), explaining that PR #10 replaced it. | Completed external maintenance; no source migration. |
| #2 has no still-valuable `dev` delta | Parent receipt records comment [7299092082](https://github.com/ajoe734/travel-ai-platform/pull/2#issuecomment-7299092082) and the current `dev` replacements: evolving `docs/sa`, `docs/sd`, migrations `0001`–`0010`, and PRs #10/#13/#14/#17/#18. | Do not revive or copy an obsolete contract branch. |
| #3 depends on #2 and should be closed | Parent receipt records comment [7299093189](https://github.com/ajoe734/travel-ai-platform/pull/3#issuecomment-7299093189); its local HerdR setup was superseded by `tools/development-orchestrator/`. | Completed external maintenance; no source migration. |
| Why parent is blocked | `ai-status.sh show CLEANUP-STALE-PRS` records all three PRs as `CLOSED`, but says the default `candidate_required=true` prevents its owner from handoff without a commit SHA. `ai_status.py:candidate_required` requires a candidate unless `mutates_canonical is False`; non-canonical handoff deliberately writes the `not_applicable` pair. | This is a control-plane classification mismatch, not a missing product/contract decision. |

## Required Supervisor follow-up for the parent

The Supervisor, which is the authority permitted to alter task metadata, must
reassign or otherwise update `CLEANUP-STALE-PRS` with
`TASK_MUTATES_CANONICAL=false` while preserving its existing evidence URLs and
external-maintenance scope.  The parent owner (`Claude`) can then hand off the
already-recorded evidence to its reviewer (`Codex`) with the non-canonical
candidate identity.  The reviewer must verify the three PR states and linked
comments, then approve the same `not_applicable` identity through the normal
candidate lifecycle.

Do not change `main`, reopen the three PRs, create a dummy repository commit,
or claim that a product/contract change was required.

## Helper verification and delivery boundary

| Acceptance item | Location / command | Result | Limitation |
| --- | --- | --- | --- |
| Resolve or route the decision | This record, **Decision** and **Required Supervisor follow-up** | Routed: scope cut is explicit and actionable. | Only the Supervisor can change the parent metadata. |
| Record the decision | `support/unblock/CLEANUP-STALE-PRS/CLEANUP-STALE-PRS-UNBLOCK-PLANNING-DECISION.md` | This canonical task artifact records it. | No product document changed because no product decision exists. |
| Update parent with next step | `AI_NAME=Codex .../ai-status.sh show CLEANUP-STALE-PRS` plus this record | Parent next step is the metadata reclassification and non-canonical handoff above. | Helper is not the parent owner and must not mutate its lifecycle. |
| Task-scoped canonical delivery | Branch `codex/cleanup-stale-prs-unblock-planning-decision`; PR #20 to `dev` | Commit and PR are published; the owner locks the final pushed SHA at handoff. | Candidate/CI/review are evaluated against that exact final SHA. |

