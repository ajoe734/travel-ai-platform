{{marker}}

# Pantheon Review Bus

## Task

- ID: `{{task_id}}`
- Title: {{task_title}}
- Summary: {{task_summary}}
- Status: `{{task_status}}`
- Owner: `{{task_owner}}`
- Reviewer: `{{task_reviewer}}`
- Depends On: {{depends_on}}

## Review Scope

{{artifacts}}

## Branching

- Head Branch: `{{branch}}`
- Base Branch: `{{base_branch}}`

## Next Step

{{next_step}}

## Mobile Review Guidance

Use GitHub Mobile PR review actions:

- `Approve`
- `Request changes`
- `Comment`

The orchestrator polls review results and writes them back into `ai-status.json`.

## Full CI Gate

- Review and approval do not wait for full CI.
- After same-SHA approval, the orchestrator triggers full CI once via the `ci-full` label for the locked candidate SHA.
- Auto-merge is allowed only after every required full-CI workflow and job completes with `SUCCESS` for that exact SHA.
- If full CI fails, the task returns to its owner for repair, a new commit, and fresh review.
- PRs not bound to a task board card bypass the orchestrator; manually run and verify full CI before merging.
