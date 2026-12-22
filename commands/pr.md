---
description: Create a GitHub Pull Request via the built-in GitHub MCP
argument-hint: [optional repo, branch, language, or local test notes]
---
Create a GitHub Pull Request using the built-in GitHub MCP tools (`mcp__github__*`), following these steps in order:

1. **Activate GitHub MCP if needed**:
   - If `github_*` tools are not currently loaded and `github` is listed as an on-demand (lazy) MCP server, call `activate_mcp_server` with `server_name="github"` first.

2. **Resolve the target repository (`owner/repo`)**:
   - First check the user notes below (`$ARGUMENTS`) or the current conversation context.
   - If not specified there, check long-term memory (call `mcp__memory__memory_search` if the `memory` MCP server is available).
   - If still unknown (e.g., no `memory` MCP or no saved repository entry), inspect read-only workspace metadata files (`pyproject.toml`, `package.json`, `Cargo.toml`, `README.md`) for a GitHub repository URL (`https://github.com/<owner>/<repo>`). Do NOT attempt to read `.git/config`.
   - If `owner/repo` still cannot be determined reliably, call `ask_question` to ask the user for `owner/repo` instead of guessing.

3. **Resolve source (`head`) and target (`base`) branches**:
   - Call `mcp__github__github_get_repo` to identify the default `base` branch (e.g., `main`), and call `mcp__github__github_list_branches` to list remote branches.
   - If `$ARGUMENTS` does not specify a `head` branch, filter out the default `base` branch:
     - If exactly 1 non-default branch exists, use it as `head`.
     - If 0 non-default branches exist, stop and inform the user to push their development branch to GitHub first.
     - If multiple non-default branches exist, call `ask_question` listing those branches so the user can choose which branch to open a PR for.

4. **Check for existing PRs and prepare PR context**:
   - Call `mcp__github__github_list_prs` (`state="open"`) to verify no open PR already exists for `head -> base`. If one already exists, report its PR number and URL and ask before making changes.
   - Call `mcp__github__github_prepare_pr_context` to load the repository PR template and branch diff summary.
   - Wait for `mcp__github__github_prepare_pr_context` to return the PR template and branch diff before calling `mcp__github__github_create_pr` in a subsequent round; do NOT invoke them in the same tool-calling round.

5. **Draft and create the PR via the runtime confirmation gate**:
   - Follow the PR template strictly and uphold evidence honesty: only mark `[x]` for checks actually verified in this conversation or explicitly stated in `$ARGUMENTS`; leave unverified checks unchecked (`[ ]`) and note `Pending CI` / not run. Write the PR title and body in English by default unless `$ARGUMENTS` requests another language.
   - Ensure `body` is a complete, non-empty string filled according to the returned PR template before calling `mcp__github__github_create_pr` (never omit `body` or leave it blank).
   - Call `mcp__github__github_create_pr` directly (or in Auto-Route mode, once all read-only inspection is complete, hand off to Executor via `handoff_to_executor` with `target_files: []`, ordered non-empty `steps`, and the complete `owner`, `repo`, `head`, `base`, `title`, and `body` in `plan`) so PocketAgent CLI's `[Runtime Confirmation Gate]` pauses and displays the full preview for explicit user approval. Never auto-merge.

Additional user instructions / verification notes: $ARGUMENTS
