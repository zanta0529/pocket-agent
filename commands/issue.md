---
description: Inspect, triage, or create a GitHub Issue via the built-in GitHub MCP
argument-hint: [\#number to inspect/triage \| description to create \| empty to list open issues]
---

Inspect, triage, or create a GitHub Issue using the built-in GitHub MCP tools (`mcp__github__*`), following these steps in order:

1. **Activate GitHub MCP if needed**:
   - If `github_*` tools are not currently loaded and `github` is listed as an on-demand (lazy) MCP server, call `activate_mcp_server` with `server_name="github"` first.

2. **Resolve the target repository (`owner/repo`)**:
   - First check the user notes below (`$ARGUMENTS`) or the current conversation context.
   - If not specified there, check long-term memory (call `mcp__memory__memory_search` if the `memory` MCP server is available).
   - If still unknown (e.g., no `memory` MCP or no saved repository entry), inspect read-only workspace metadata files (`pyproject.toml`, `package.json`, `Cargo.toml`, `README.md`) for a GitHub repository URL (`https://github.com/<owner>/<repo>`). Do NOT attempt to read `.git/config`.
   - If `owner/repo` still cannot be determined reliably, call `ask_question` to ask the user for `owner/repo` instead of guessing.

3. **Dispatch by user input (`$ARGUMENTS`)**:
   - **Empty arguments (List mode)**:
     - Call `mcp__github__github_list_issues` (`state="open"`) to summarize recent open issues (number, title, labels, author) and ask the user which issue to inspect or whether they want to create a new issue.
   - **Issue number provided (e.g., `#15` or `15`, Inspect / Triage mode)**:
     - Call `mcp__github__github_read_issue` and `mcp__github__github_read_comments` to read the full issue description and discussion thread.
     - Inspect relevant local files read-only (`search_files` / `read_file`) to locate affected components, verify the root cause, and present a concrete fix plan. Do NOT modify files unless the user explicitly asks to implement the fix.
   - **Text description provided (Create mode)**:
     - First call `mcp__github__github_search_issues` / `mcp__github__github_list_issues` to check for duplicates and `mcp__github__github_list_labels` to inspect available labels.
     - Draft a clear English title and structured body (Problem, Steps to Reproduce / Context, Expected vs. Actual Behavior, Proposed Direction — unless `$ARGUMENTS` requests another language).
     - Call `mcp__github__github_create_issue` (or in Auto-Route mode, hand off to Executor via `handoff_to_executor` with `target_files: []`, ordered non-empty `steps`, and complete `owner`, `repo`, `title`, `body`, and `labels` in `plan`) so PocketAgent CLI pauses for explicit user confirmation before creating the issue.

Additional user instructions / input: $ARGUMENTS
