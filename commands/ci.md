---
description: Diagnose GitHub Actions / CI failures via the built-in GitHub MCP
argument-hint: [optional PR \#number, branch, run_id, or repo]
---

Diagnose GitHub Actions / CI failures using the built-in GitHub MCP tools (`mcp__github__*`), following these steps in order:

1. **Activate GitHub MCP if needed**:
   - If `github_*` tools are not currently loaded and `github` is listed as an on-demand (lazy) MCP server, call `activate_mcp_server` with `server_name="github"` first.

2. **Resolve the target repository (`owner/repo`)**:
   - First check the user notes below (`$ARGUMENTS`) or the current conversation context.
   - If not specified there, check long-term memory (call `mcp__memory__memory_search` if the `memory` MCP server is available).
   - If still unknown (e.g., no `memory` MCP or no saved repository entry), inspect read-only workspace metadata files (`pyproject.toml`, `package.json`, `Cargo.toml`, `README.md`) for a GitHub repository URL (`https://github.com/<owner>/<repo>`). Do NOT attempt to read `.git/config`.
   - If `owner/repo` still cannot be determined reliably, call `ask_question` to ask the user for `owner/repo` instead of guessing.

3. **Locate the target PR, branch, or workflow run**:
   - If `$ARGUMENTS` specifies a PR number (e.g., `#42`), call `mcp__github__github_get_pr` to retrieve its `head.sha` and branch, then call `mcp__github__github_get_pr_checks` and `mcp__github__github_list_workflow_runs` with `head_sha`.
   - If `$ARGUMENTS` specifies a `run_id`, call `mcp__github__github_get_workflow_run_jobs` directly.
   - Otherwise, call `mcp__github__github_get_repo` and `mcp__github__github_list_branches` to locate the single non-default development branch (or inspect recent failing runs via `mcp__github__github_list_workflow_runs`). If multiple candidate branches or runs are ambiguous, call `ask_question` to confirm which target to inspect.

4. **Gather failure evidence and cross-check local code**:
   - Prefer read-only tools first: `mcp__github__github_get_workflow_run_jobs`, `mcp__github__github_get_pr_checks`, and `mcp__github__github_get_check_annotations` to pinpoint failing jobs, steps, file paths, and line numbers.
   - Inspect each job's `status` and `conclusion` first: if a job is still `queued` or `in_progress`, report its current step progress and do NOT call `mcp__github__github_get_workflow_job_logs` (GitHub returns HTTP 404 until the job finishes).
   - Inspect the referenced local source files and tests read-only (`read_file` / `search_files`) to analyze the root cause.
   - Only for `completed` failing jobs where annotations are insufficient and raw job logs are required, use `mcp__github__github_get_workflow_job_logs` (start with `errors_only=True`). In Auto-Route mode, because `mcp__github__github_get_workflow_job_logs` requires interactive confirmation outside Planner's read-only toolset, either report what is already confirmed or hand off via `handoff_to_executor` (`target_files: []`, ordered non-empty `steps`, and exact `job_id` in `plan`).

5. **Uphold evidence integrity and edit boundaries**:
   - Strictly tie every check status to its exact `head_sha` (clearly distinguish passed, failed, in-progress, and older-commit results).
   - Default to read-only diagnosis (failing summary, root cause, and minimal recommended fix) without modifying files. Only apply code fixes if `$ARGUMENTS` explicitly asks to fix the failure (and in Auto-Route mode, hand off the complete fix blueprint to Executor via `handoff_to_executor`).

Additional user instructions / target: $ARGUMENTS
