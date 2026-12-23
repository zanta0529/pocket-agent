# PocketAgent 🤖

[![Latest GitHub Release](https://img.shields.io/badge/release-latest-blue)](https://github.com/zanta0529/pocket-agent/releases/latest)
[![CI on main](https://github.com/zanta0529/pocket-agent/actions/workflows/standard-ci.yml/badge.svg?branch=main)](https://github.com/zanta0529/pocket-agent/actions/workflows/standard-ci.yml?query=branch%3Amain)
[![Python Version](https://img.shields.io/badge/python-3.14%2B-blue.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)](#system-requirements)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Language**: [English](README.md) | [繁體中文](README.zh-TW.md)

## 📖 Introduction

**PocketAgent** is a local-first Python AI agent with enterprise-grade extensibility and security, offering a minimal, fast, developer-focused CLI experience.

Its key advantage is **OAuth PKCE authentication directly integrated with the ChatGPT backend (Codex API)** — if you have a ChatGPT Plus or Pro subscription, you can leverage advanced models and deep reasoning without needing or consuming an OpenAI API Key billing balance. It also seamlessly supports **OpenRouter API**, **OpenCode (API Key)** (Console / Go), **Gemini (Google AI Studio)** (both API Key and Google OAuth), **GitHub Copilot OAuth Device Flow**, cloud inference platforms with free developer tiers (**Cerebras Cloud**, **Groq Cloud**, **SambaNova Cloud**, **Mistral AI**), as well as local **Ollama** and **Ollama Cloud** for privacy-sensitive offline or hybrid workflows.

> ⚠️ **Important Disclaimer**: This tool (including the core agent and all built-in/external MCP servers) can execute local shell commands, read/write files, and interact with remote hosts and browsers, while LLM outputs are non-deterministic. Users must review every operation and assume all risks; any unintended behavior or resulting damage has no relation to the original author(s). Please read the full [Disclaimer](#️-disclaimer) section before use.

<p align="center">
  <img src="docs/assets/02-main-4.png" alt="PocketAgent live execution with workspace AGENTS.md, model switching, built-in tools, and MCP tool calls" width="760" />
</p>

### 📑 Table of Contents

- [🚀 Installation & First Run](#-installation--first-run)
  - [One-Line Install](#one-line-install)
  - [First-Time Setup](#first-time-setup)
- [💻 Quick Start & Usage](#-quick-start--usage)
  - [Terminal Shortcuts](#terminal-shortcuts)
  - [Core Slash Commands](#core-slash-commands)
- [⚡ Auto-Route Dual-Model Routing](#-auto-route-dual-model-routing)
  - [How It Works](#how-it-works)
  - [Setup and Live Controls](#setup-and-live-controls)
  - [Configuration and Tuning](#configuration-and-tuning)
- [✨ Architecture & Features](#-architecture--features)
  - [1. LLM Engine Adapter Architecture](#1-llm-engine-adapter-architecture)
  - [2. Native Document Generation](#2-native-document-generation)
  - [3. Extensibility & Multi-Agent](#3-extensibility--multi-agent)
  - [4. Enterprise Governance & Zero Project Pollution](#4-enterprise-governance--zero-project-pollution)
  - [5. Deep Dive Documentation](#5-deep-dive-documentation)
- [⚙️ Configuration & Customization](#️-configuration--customization)
  - [Global Configuration (`config.json`)](#global-configuration-configjson)
  - [Layered Instructions & Workspace Rules (`AGENTS.md`)](#layered-instructions--workspace-rules-agentsmd)
  - [External MCP Server Mounting & Injection](#external-mcp-server-mounting--injection)
- [🛠️ Development & Contributing](#️-development--contributing)
- [📦 Build & Deployment](#-build--deployment)
- [⚠️ Disclaimer](#️-disclaimer)
- [📜 License](#-license)

---

## 🚀 Installation & First Run

### System Requirements

- **Python 3.14 or higher** (not required on Windows when using One-Line Install or the Portable ZIP; on Linux/macOS, `uv` will also fetch Python 3.14 automatically if installed).
- Supported OS: Windows 10/11, macOS (Apple Silicon / Intel), Linux (Ubuntu, Debian, RHEL, etc.).

---

### One-Line Install

The installer automatically downloads the release, verifies SHA-256 checksums (when `SHA256SUMS.txt` is published), sets up an isolated runtime, and registers the `pocket` command (also aliased as `pocket-agent`):

- **🪟 Windows (PowerShell)**:

  ```powershell
  irm https://raw.githubusercontent.com/zanta0529/pocket-agent/main/build_scripts/install.ps1 | iex
  ```

- **🏢 Windows Enterprise CMD (No PowerShell Required)**:

  ```cmd
  curl -fsSLO https://raw.githubusercontent.com/zanta0529/pocket-agent/main/build_scripts/install.cmd && install.cmd
  ```

- **🐧 Linux / 🍎 macOS**:

  ```bash
  curl -fsSL https://raw.githubusercontent.com/zanta0529/pocket-agent/main/build_scripts/install.sh | sh
  ```

> 💡 **Upgrade, Security & Uninstall**: Re-run the install command above anytime to upgrade in-place (Windows users can also run `/update` inside the CLI); `~/.pocket-agent` is always preserved. Windows installs into `%LOCALAPPDATA%\PocketAgent` (preserving the Modern Portable layout); Linux/macOS installs into `~/.local/share/pocket-agent` with launchers at `~/.local/bin/pocket` (and `pocket-agent`). Set `POCKET_AGENT_VERSION` to pin a release or `POCKET_AGENT_REQUIRE_CHECKSUM=1` to require checksum verification. To uninstall while preserving `~/.pocket-agent`, set `$env:POCKET_AGENT_UNINSTALL="1"` before running `irm ... | iex` (PowerShell) or pass `--uninstall` (`install.cmd` / `install.sh`).

<details>
<summary><strong>Offline / Manual Install (Windows Portable ZIP, No Script or PATH Changes)</strong></summary>

Ideal for air-gapped or strictly managed Windows enterprise environments where running remote install scripts or modifying `PATH` is restricted:

1. Download the latest [**`PocketAgent-portable.zip`**](https://github.com/zanta0529/pocket-agent/releases/latest/download/PocketAgent-portable.zip) (or visit [**GitHub Releases**](https://github.com/zanta0529/pocket-agent/releases)).
2. Extract it to any folder (e.g., `D:\PocketAgent`).
3. Open the extracted folder and double-click **`pocket.bat`** to launch immediately!

> 💡 **Portable Highlights**: Bundles an officially signed standalone Python runtime and all dependencies without polluting system Python or triggering false positives from unsigned `.exe` binaries. You can update in-place via `/update` inside the CLI.

</details>

<details>
<summary><strong>Install via pip / pipx / uv tool (Git)</strong></summary>

Requires **Python 3.14+** and **Git** installed locally. Choose one of the following (isolated `uv tool` or `pipx` is recommended):

```bash
# uv tool (recommended)
uv tool install git+https://github.com/zanta0529/pocket-agent

# pipx
pipx install git+https://github.com/zanta0529/pocket-agent

# pip (inside a virtual environment or system Python)
pip install git+https://github.com/zanta0529/pocket-agent
```

> 💡 **Upgrade & Coexistence Notes**: Upgrade by re-running the corresponding tool's upgrade command (e.g., `uv tool upgrade pocket-agent`, `pipx upgrade pocket-agent`, or `pip install --upgrade git+https://github.com/zanta0529/pocket-agent`); `/update` inside the CLI applies only to Windows Modern Portable builds. Avoid mixing this method with the One-Line Install on the same machine so `PATH` does not contain duplicate `pocket` commands.

</details>

> 🛠️ **Installing from source for development?** See [Development & Contributing](#️-development--contributing).

---

### First-Time Setup

Regardless of installation method, **run the setup wizard on first use** to configure your language, model provider, and credentials (saved to `~/.pocket-agent/config.json`):

```bash
pocket setup
```

> If you are using the manual Windows Portable ZIP without registering `PATH`, run `pocket.bat setup` in the extracted folder.

The interactive wizard guides you through five steps (defaults to English if `locale` is not yet configured in `config.json`, or uses the configured locale):

1. **Select Language**:
   - Dynamically lists available locales under `locales/` (e.g., `en_US`, `zh_TW`), writes your selection to `config.json`, and immediately switches the remaining wizard steps to that language.
2. **Select Service Provider & Login**:
   - **ChatGPT Plus/Pro (OpenAI OAuth PKCE)**: _No API key needed_ — opens your browser to authorize and automatically returns the token to `http://localhost:1455`.
   - **OpenAI - Sign in with ChatGPT (`openai_siwc`)**: Uses OpenAI's official Sign in with ChatGPT preview flow (dynamic public client + PKCE); inference counts against your ChatGPT plan (image generation not supported).
   - **GitHub Copilot (`github-copilot`)**: Sign in without an API key using GitHub OAuth Device Flow. This integration relies on an undocumented service interface that may change; see the [configuration guide](docs/guides/configuration-specification.md#12-github-copilot-github-copilot).
   - **Gemini (Google AI Studio)**: Supports Google OAuth browser login or `GEMINI_API_KEY`.
   - **Cloud Inference (OpenAI API / Azure OpenAI / AI Foundry / OpenCode / Cerebras / OpenRouter / Groq / SambaNova / Mistral / Ollama Cloud)**: Enter your API Key (protected via OS Keyring or JWE encrypted vault; Cerebras also allows customizing its Base URL).
   - **Local Models (Ollama)**: Connects to `http://localhost:11434` by default, supporting offline execution.
   - **OpenAI-Compatible (Local / Gateway)**: Connect to LM Studio, vLLM, llama.cpp, or an internal enterprise AI gateway (custom Base URL with optional API Key; include `/v1` in the URL when required. For unauthenticated Ollama, prefer **Ollama (Local)** for automatic context-window detection).
3. **Select Default Model, Auto-Route & Reasoning Effort**:
   - Item 1 offers **Auto-Route** (configure separate `Planner` and `Executor` models and reasoning efforts within the same provider), followed by dynamically fetched models and custom model entry.
   - When choosing a single model on a provider that supports reasoning parameters, the wizard also prompts for the default reasoning effort (`auto` / `high` / `medium` / `low` / `none`).
4. **Optional External MCP Tools**:
   - Prompts whether to configure external Stdio / SSE / Streamable HTTP MCP servers (can be skipped and configured later).
5. **Launch Agent**:
   - Run `pocket` (or double-click `pocket.bat` for the portable ZIP) to start chatting!

| Language Selection (`pocket setup`) | 16 Built-in Model Providers |
| :---: | :---: |
| ![Setup wizard language selection](docs/assets/01-setup-1.png) | ![Setup wizard service provider list](docs/assets/01-setup-2.png) |

---

## 💻 Quick Start & Usage

Once started, the CLI displays an interactive conversation prompt with a live bottom toolbar showing the active model, reasoning effort, sandbox badge (`SB: NONE`, `SB: LOW-IL`, `SB: DOCKER`, etc.; the startup screen also displays the active sandbox mode), pending attachments, and cumulative token usage; when background subagents are running or ready to collect, a second highlighted status line automatically appears with live progress and collection hints.

| Launch & MCP Status (`pocket`) | Slash Commands & Skill Auto-Completion |
| :---: | :---: |
| ![PocketAgent interactive CLI startup screen](docs/assets/02-main-1.png) | ![Slash command and skill auto-completion](docs/assets/02-main-2.png) |

### Terminal Shortcuts

| Key Combination                 | Description                                                                                              |
| :------------------------------ | :------------------------------------------------------------------------------------------------------- |
| **Enter**                       | Submit current input.                                                                                    |
| **Esc then Enter** (Meta+Enter) | Insert a newline (multi-line paste is also preserved in the buffer).                                     |
| **Alt+V**                       | Smart clipboard paste: supports files selected in Explorer, text paths, and **in-memory screenshots**.   |
| **Tab / Arrow Keys**            | Auto-complete commands/paths and navigate interactive selection menus.                                   |
| **Shift+Tab**                   | Cycle file-edit confirmation policy (`auto` / `ask` / `strict`) on the fly, or acknowledge the current untrusted-content epoch at a file prompt. |
| **Ctrl+L**                      | Clear terminal screen while preserving conversation history.                                             |
| **Ctrl+C**                      | While typing: clear input buffer (keeps attachments); during execution: interrupt active foreground agent/subagent (does not cancel `/bg` jobs; use `/jobs cancel`). |
| **Ctrl+D** or `/exit`           | Safely close and exit the application (prints a `-c <session_id>` resume command when the session is saved). |

---

### Core Slash Commands

Type any of the following `/` commands at the prompt:

#### 🤖 Model & Session Management

- `/model [<provider>] [<model>|auto-route]`: Open an interactive selector to switch and persist providers and models (`openai`, `openai-api`, `openai_siwc`, `opencode`, `github-copilot`, `gemini`, `gemini_oauth`, `openrouter`, `azure`, `cerebras`, `groq`, `sambanova`, `mistral`, `ollama`, `ollamacloud`, `openai-compatible`). After picking a provider, the first item is **Auto-Route** to configure same-provider `Planner` (read-only planning) and `Executor` (execution) models with per-role reasoning efforts; selections are persisted to `config.json` across sessions.
- `/reasoning [planner|executor] [auto|high|medium|low|none]` (or `/effort`): Adjust and persist LLM reasoning effort on the fly (defaults to `auto`; in Auto-Route mode, adjusts `planner` or `executor` independently; opens an interactive menu when called without arguments).
- `/tune [auto|full|minimal|nano]`: Switch and persist the tool surface and context profile for small-window or local models (`auto` selects `nano` for `<= 16K`, `minimal` for `<= 32K`, and `full` otherwise).
- `/session`: Open a paginated interactive session manager to browse, load (replaying conversation history), or delete saved conversations.
- `/rewind`: Rewind workspace files and/or conversation history back to before a chosen turn.
- `/fork [title]`: Duplicate the current conversation into a new independent session branch while preserving the original session.
- `/share [path] [--json] [--no-redact]`: Export the current session as a zero-JS static HTML page (strict CSP) or deterministic JSON (secrets redacted by default).
- `/prune [<days> | --keep <count>]` (or `/session prune`): Clean up expired or excess session history (defaults to older than 30 days or keeping latest 20; protects active session and requires confirmation).
- `/new`: Start a clean new conversation (auto-saves the previous session and resets context, attachments, and counters).
- `/rename <new_title>`: Rename the current session title for easier identification in `/session`.
- `--resume` / `-c <session_id>` (CLI flags): Run `pocket --resume` to restore the latest session at startup, or `pocket -c <session_id>` (`--conversation <session_id>`) to load a specific session (mutually exclusive; `-c` fails fast on missing or invalid IDs). Both replay conversation history on screen, and normal exit prints a copy-ready `-c <session_id>` command when saved.
- `/compact`: Summarize and compact middle conversation history to reclaim context window space.
- `/clear`: Clear in-memory conversation history while keeping pending attachments and Session ID.
- `/usage` (or `/quota`): Display cumulative token usage, context window status, and provider quota (when supported).

#### 📂 Files, Workspace & Context

- `/file <path>`: Add a local file (text, code, PDF, etc.) to pending attachments. Inline `@filename` references are also supported.
- `/image <prompt>`: Generate an image (automatically switches to image-to-image / edit mode if image attachments are queued).
- `/code-search <query>` (or `/cs`): Search workspace code via local SQLite FTS5 and inject matching snippets into context.
- `/activity` (or `/changes`): Display files modified and web URLs queried in the current session.
- `/add-dir <path>`: Authorize and add an extra workspace directory for the current session.
- `/rm-dir [path]`: Remove an extra authorized directory (interactive menu if omitted).
- `/attachments`: List currently queued pending attachments.
- `/rm-file [index_or_path]`: Remove a pending attachment from the queue without deleting the file on disk.
- `/undo`: Inspect unified diffs of AI-modified file backups and restore interactively.

#### 👥 Subagents & Custom Skills

- `/subagent <name> <task>` or `/<name> <task>`: **Zero-Token Routing** — intercepts at the CLI layer and dispatches directly in the **foreground** to the named subagent without main-agent LLM overhead (e.g., `/researcher gather competitor info`).
- `/parallel <name:task> | <name:task>`: Run multiple subagents in parallel in the foreground (Map) and automatically synthesize their reports into one final summary (Reduce). _Separate tasks with `|`_.
- `/bg <name> <task>`: **Non-blocking Background Subagent** — launches a strictly read-only subagent in the background (up to 3 concurrent jobs) and immediately returns the prompt so you can keep chatting.
- `/jobs [list | all | show [id] | collect [id|all] | cancel <id|all> | clear]`: Manage background subagent jobs; defaults to active/uncollected jobs (`all` shows full history, `show`/`collect` open an interactive selector when `id` is omitted, `show` previews results without spending main-context tokens, `collect` injects completed reports into main conversation history or use `collect all`, and `clear` removes finished records).
- `/schedule [in <duration> [--bg <subagent>] <prompt> | every "<cron>" [--bg <subagent>] [--max <n>] [--exact] <prompt> | list | all | pause [id] | resume [id] | cancel [id|all] | clear | <natural language>]`: **Session-Scoped Background Scheduling** — create 0-token one-shot timers or 5-field Cron schedules (pure reminders or read-only background subagent runs), or describe a schedule in natural language for the agent to configure. Active schedules are bounded to the running CLI session and can be kept or stopped interactively on `/new`.
- `/goal <long_term_goal>`: **Long-Term Goal Prompt Wrapper** — wraps multi-step tasks with structured execution discipline (step-by-step checklist, autonomous error recovery, scratchpad note guidance against compaction drift, strict safety boundary compliance, and a standardized closing summary), supporting attachments, inline `@path` references, Auto-Route, and clean session titles/history replay.
- `/pr [args]`, `/ci [args]`, `/issue [args]`: **Built-in Command Macros** — GitHub workflow prompt templates bundled in `commands/*.md` (supporting lazy `github` MCP activation, repository inference without long-term memory, and Auto-Route). You can add or override custom macros under `~/.pocket-agent/commands/*.md` or `.agents/commands/*.md`.
- `/agents`: List registered subagents with their descriptions, models, tool permissions, and max rounds.
- `/skills [name]`: List all available global and workspace skills, or view a specific skill's SOP.
- `/learn`: Analyze recent conversation context and interactively extract a reusable skill.

<p align="center">
  <img src="docs/assets/02-main-3.png" alt="Background read-only subagent (/bg) with two-line live status bar" width="760" />
</p>

#### 🔧 System Settings & Maintenance

- `/config`: Launch the interactive global configuration editor (`locale` provides a live selector of available languages).
- `/permissions` (or `/perm`): Inspect and manage unified `permissions.json` rules (`mcp(server/tool)`, `mcp(server/*)`, `shell(prefix *)`).
- `/mcp` (or `/tools`): List connected, lazy, and disabled MCP servers and tools, hot-toggle servers (`/mcp enable|disable|toggle`), or switch the active SQLite database (`/mcp sqlite <path>`).
- `/edit-policy [auto|ask|strict]` (or `/edit`): Switch and persist the file-edit confirmation policy on the fly (`auto` default auto-allows normal CWD files while gating out-of-CWD paths, hidden config directories, and agent control files; `ask` prompts per edit/file; `strict` prompts every edit).
- `/clean`: Manually trigger Housekeeping to clean expired logs, temporary screenshots, and spillover files.
- `/update`: Check and apply the latest GitHub commit update with auto-save and restart (Windows Modern Portable only).
- `/logout`: Clear locally stored OAuth credentials.

> 💡 For path resolution rules, image-generation details, and system boundaries, see: [CLI Usage & Limitations](docs/guides/cli-usage-limitations.md).

#### 🖥️ Non-Interactive Headless Mode (`pocket run`)

Run single-turn tasks in CI/CD pipelines or shell scripts without interactive prompts:

```bash
pocket run "Summarize recent changes" --json
git diff | pocket run "Review this diff" --json-schema schema.json
```

- Supports positional prompt and/or piped `stdin` (bounded at `100,000` chars with truncation notice), `--json` structured report, `--json-schema` (zero-dependency schema validation with automatic retry), `--accept-edits`, `--profile`, `--model`, and `-v`/`--verbose` (auto-enabled on interactive TTY to stream progress to `stderr` without polluting `stdout`).
- Explicit exit codes: `0` success, `1` execution/validation error, `2` interactive approval required by confirmation gate, `130` interrupted by `Ctrl+C` (`SIGINT`).

---

## ⚡ Auto-Route Dual-Model Routing

**Auto-Route** separates read-only planning (`Planner`) and full-tool execution (`Executor`) into two configurable model/reasoning roles under the **same provider** (including pairing the same model with different `reasoning_effort` levels), balancing deep architectural reasoning with fast, cost-efficient execution.

### How It Works

```mermaid
flowchart LR
    User(["User Prompt"]) --> Planner["Planner (Read-Only)"]
    Planner -- "Pure Q&A / Analysis" --> DirectReply(["Direct Reply (P)"])
    Planner -- "Standalone handoff_to_executor<br/>(Clean Handoff)" --> Executor["Executor (Full Tools)"]
    Executor -- "Action Audit Passed" --> FinalReply(["Final Reply (P→E)"])
    Executor -- "Blocker / Soft-Fail Limit<br/>(report_to_planner)" --> Replan["Internal Re-plan<br/>(Evidence + Turn Ledger)"]
    Replan --> Planner
```

- **Same-Provider & Read-Only Boundary**: Locks both `Planner` and `Executor` to the same provider, sharing authentication and HTTP connection pools. `Planner` is strictly limited to read-only inspection tools plus `ask_question` and scheduling/control tools (explicitly excluding `write_scratch_note`, file writes, and shell commands; lazy MCP activation in `Planner` reports only callable read-only tools).
- **Atomic Handoff Guard**: Enforces that `handoff_to_executor` (and `report_to_planner`) must be called in a standalone round with non-empty `steps` and `target_files` validation; concurrent calls with `read_file` or `search_files` in the same round are blocked so `Planner` never hands off before reading tool outputs. Unauthorized-tool guidance, consecutive-error fallback narrowing, and a single-shot handoff audit prevent `Planner` from exiting with missing-tool excuses.
- **Clean Handoff & Clean History**: Passes only the structured blueprint (`target_files`, `steps`, `plan`, `replan_criteria`) and a concise read-only summary to `Executor`, eliminating duplicate plan prompts and raw exploration noise. All internal handoff and replan messages stay ephemeral in memory and are never persisted to `sessions/*.json`.
- **Execution Audit & Evidence-Backed Re-plan**: Before `Executor` finishes, an action audit verifies that planned `target_files` were actually touched via tools (preventing prose-only answers or skipped edits). When execution hits blockers, consecutive errors, or repeated recoverable edit mismatches (e.g., `TARGET_NOT_FOUND`), `Executor` hands back internally with real failure evidence and a turn-scoped operation ledger (bounded by `max_replans`).

### Setup and Live Controls

- **Wizard & `/model`**: Configure per-provider Auto-Route profiles during `pocket setup` or anytime via `/model` (or `/model <provider> auto-route`). Providers without `reasoning_effort` support (e.g., Ollama) automatically skip the reasoning prompt.
- **Per-Role Reasoning**: Run `/reasoning planner <effort>` or `/reasoning executor <effort>` (or `/reasoning` interactively) to tune `auto` / `high` / `medium` / `low` / `none` independently.
- **Live Observability**: The bottom toolbar displays the active pair (`⚡ provider · planner (H) → executor (M)`), phase banners surface the handoff `summary` and replan `reason`, `update_plan_steps` renders live step progress trees during `Executor` runs, and the reply footer appends the route trace (`P`, `P (limit)`, `P→E`, or `P→E, N replan`).

| Enable Auto-Route per Provider (`pocket setup` / `/model`) | Configure Planner / Executor & Reasoning Effort |
| :---: | :---: |
| ![Auto-Route selection in setup wizard](docs/assets/01-setup-auto_route-1.png) | ![Planner/Executor model and reasoning effort configuration](docs/assets/01-setup-auto_route-2.png) |

### Configuration and Tuning

| Config Key (`config.json`) | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `auto_route.enabled` | — | `false` | Enable or disable Auto-Route mode for the active provider. |
| `auto_route.profiles.<provider>` | — | `{}` | Saved `planner` and `executor` `{model, reasoning_effort}` pair per provider. |
| `auto_route.max_replans` | `POCKET_AGENT_AUTO_ROUTE_MAX_REPLANS` | `3` | Maximum internal `Executor -> Planner` replan cycles per turn. |
| `auto_route.planner_max_rounds` | `POCKET_AGENT_PLANNER_MAX_ROUNDS` | `25` | Maximum tool-call rounds for a single `Planner` phase (`>= 2`). |
| `auto_route.executor_max_rounds` | `POCKET_AGENT_EXECUTOR_MAX_ROUNDS` | `50` | Maximum tool-call rounds for a single `Executor` phase (`>= 2`). |
| `auto_route.max_reviews` | `POCKET_AGENT_AUTO_ROUTE_MAX_REVIEWS` | `2` | Maximum Planner review passes (mid-execution / final consistency review) per turn. |
| `auto_route.review_interval` | `POCKET_AGENT_AUTO_ROUTE_REVIEW_INTERVAL` | `8` | Trigger a mid-execution Planner review after N consecutive Executor tool rounds (`0` disables). |
| `auto_route.final_review` | `POCKET_AGENT_AUTO_ROUTE_FINAL_REVIEW` | `"auto"` | Post-execution consistency check comparing mutated vs. target files (`auto` / `always` / `off`). |
| `auto_route.subagent_role` | `POCKET_AGENT_AUTO_ROUTE_SUBAGENT_ROLE` | `"executor"` | Default role model inherited by subagents without explicit model overrides (`executor` / `planner`). |

```json
{
  "auto_route": {
    "enabled": true,
    "max_replans": 3,
    "planner_max_rounds": 25,
    "executor_max_rounds": 50,
    "profiles": {
      "openai": {
        "planner": { "model": "gpt-6-astra", "reasoning_effort": "high" },
        "executor": { "model": "gpt-6-astra-mini", "reasoning_effort": "medium" }
      }
    }
  }
}
```

> 📖 For architectural details on internal phase signals and subagent routing, see [Routing, Layered Config & Subagents](docs/architecture/routing-and-subagents.md).

---

## ✨ Architecture & Features

```mermaid
flowchart TB
    User(["👤 <b>User</b>"]) --> CLI["<b>CLI Frontend</b><br/>Rich · prompt_toolkit · Slash Commands"]

    CLI --> Agent
    CLI -.->|"Zero-Token Routing"| Extensions

    subgraph Core["🧠 Agent Core"]
        Agent["<b>Agent Loop</b><br/>Orchestration · Streaming · Cancellation"]
        Context["<b>Context Pipeline</b><br/>Budget · Compaction · Spillover"]
        Extensions["<b>Subagents, Skills & Hooks</b><br/>/parallel · /bg · SKILL.md · Lifecycle Hooks"]
        Agent <--> Context
        Agent <--> Extensions
    end

    subgraph Engines["🔌 LLM Engine Layer (Adapter)"]
        EngineAdapters["<b>EngineFactory & Adapters</b><br/>OpenAI · OpenRouter · Cerebras · Ollama · Standard"]
        LLMProviders["<b>Model Providers</b><br/>ChatGPT OAuth · GitHub Copilot · OpenCode · Azure · Cerebras · Gemini · Groq<br/>Mistral · SambaNova · Ollama · Custom v1"]
        EngineAdapters --> LLMProviders
    end

    subgraph Tools["🧰 Tools & MCP Layer"]
        ToolRegistry["<b>ToolRegistry & MCPManager</b><br/>Unified Dispatch · Namespace · Secret Inject"]
        BuiltinTools["<b>Built-in Tools</b><br/>FS · Shell · Web · Image<br/>Doc/PDF/PPTX · RAG FTS5"]
        MCPServers["<b>MCP Servers</b> (Stdio / SSE / HTTP)<br/>Browser · GitHub · SQLite/MySQL/MSSQL/MongoDB<br/>Memory · RHEL · Windows RDP · NetDiag"]
        ToolRegistry --> BuiltinTools
        ToolRegistry --> MCPServers
    end

    subgraph Infra["🛡️ Governance, Auth & Sandbox"]
        Security["<b>Security & Auth</b><br/>OAuth PKCE · OS Keyring / JWE<br/>Default-Deny Confirm Gate"]
        LocalState[("<b>Isolated Sandbox & State</b><br/>~/.pocket-agent/<br/>Signed Sessions · Logs · Spillover")]
    end

    Agent --> EngineAdapters
    Agent --> ToolRegistry
    Security -.->|"Credentials"| EngineAdapters
    Security -.->|"Confirm Gate"| ToolRegistry
    Agent -.->|"Config & Sessions"| LocalState
    Context -.->|"Spillover"| LocalState

    classDef entry fill:#1e293b,stroke:#64748b,stroke-width:1.5px,color:#f8fafc
    classDef hero fill:#1d4ed8,stroke:#60a5fa,stroke-width:2px,color:#ffffff
    classDef coreSub fill:#eff6ff,stroke:#3b82f6,stroke-width:1.5px,color:#1e3a8a
    classDef engine fill:#f5f3ff,stroke:#8b5cf6,stroke-width:1.5px,color:#4c1d95
    classDef tool fill:#ecfdf5,stroke:#10b981,stroke-width:1.5px,color:#065f46
    classDef infra fill:#fffbeb,stroke:#f59e0b,stroke-width:1.5px,color:#78350f

    class User,CLI entry
    class Agent hero
    class Context,Extensions coreSub
    class EngineAdapters,LLMProviders engine
    class ToolRegistry,BuiltinTools,MCPServers tool
    class Security,LocalState infra

    style Core fill:transparent,stroke:#3b82f6,stroke-width:1.5px,stroke-dasharray:5 3
    style Engines fill:transparent,stroke:#8b5cf6,stroke-width:1.5px,stroke-dasharray:5 3
    style Tools fill:transparent,stroke:#10b981,stroke-width:1.5px,stroke-dasharray:5 3
    style Infra fill:transparent,stroke:#f59e0b,stroke-width:1.5px,stroke-dasharray:5 3
```

> User prompts enter through the CLI frontend into the Agent Core, where the Context Pipeline manages token budgets while dispatching requests across LLM Engine Adapters, Built-in Tools, and MCP Servers (with `/<name>` shortcuts routing directly to subagents at zero main-agent token cost). Sensitive tool calls pass through the default-deny confirmation gate, credentials stay protected in the OS Keyring or JWE vault, and all runtime logs, sessions, and spillover files remain isolated under `~/.pocket-agent/`.

### 1. LLM Engine Adapter Architecture

- **OpenAI Core / OpenRouter Compatible**: Native support for ChatGPT Plus/Pro protocols and OpenRouter, with full Function Calling and reasoning integration.
- **Ollama Chat Completions**: Adapter pattern with a built-in `<think>` tag state-machine parser so local reasoning models (e.g., DeepSeek-R1) stream thoughts cleanly with accurate token accounting.
- **Dynamic Provider & Model Switching**: Switch and persist providers, models, or Auto-Route profiles mid-session in seconds using `/model`.

### 2. Native Document Generation

- **Automated Document Formatting**: Built-in `create_docx`, `create_pdf`, and `create_pptx` tools with zero external web dependencies.
- **Seamless Export**: Generate structured Word reports, PDF documentation, or PowerPoint decks directly from natural language instructions.

### 3. Extensibility & Multi-Agent

[![MCP Support](https://img.shields.io/badge/MCP-supported-blue)](docs/architecture/mcp-architecture.md)

- **Subagents & Background Multitasking**: Define specialized personas (e.g., researcher, architect, auditor) and run them across **four execution modes** — foreground single (`/<name>`, `run_subagent`), foreground parallel (`/parallel`, `run_subagents_parallel`), LLM-controlled background (`start_background_subagent` / `check_background_subagent`), and CLI-controlled background (`/bg` / `/jobs`). Background jobs run with strict read-only isolation without blocking foreground chat and feature a **preview-before-inject** workflow (`/jobs show` lets you read reports with zero ongoing main-context token overhead, while `/jobs collect` injects them into conversation history when you want the main agent to take over), surfaced via a live two-line status bar, non-intrusive completion notices, and a reply footer badge; see [Routing, Layered Config & Subagents](docs/architecture/routing-and-subagents.md) for the full mode comparison.
- **Hooks**: Attach local commands to `before_send`, `after_response`, `before_tool`, and `after_tool` lifecycle events with `match_tools`/`match_paths` filtering, `blocking` veto, `inject_output` context feedback, OS-safe env truncation, and process-tree timeout cleanup.
- **MCP (Model Context Protocol)**: Full support for Stdio, SSE, and Streamable HTTP. You can flexibly control how servers load at startup via `enabled: true/lazy/false` in `mcp_config.yaml` (defaults to `true` when omitted; `lazy` mounts servers on demand via `activate_mcp_server`) without commenting out configurations. Bundled MCP servers include:
  - `browser_mcp.py`: Pure-Python browser automation driving system Edge/Chrome with CDP and session reuse.
  - `github_mcp.py`: GitHub Issue / PR / Diff / Review / CI inspection, template-aware PR creation, and commenting.
  - `sqlite_mcp.py` / `mysql_mcp.py` / `mssql_mcp.py` / `mongodb_mcp.py`: Read-only schema inspection, querying (optional `output_format`: `text`/`jsonl`/`json`), bilingual troubleshooting hints, and `--standalone` mode for external MCP clients (e.g., Claude Desktop, Antigravity).
  - `memory_mcp.py`: Local JSON-based cross-session long-term memory search with workspace file-hash & Git `HEAD` staleness warnings on recall.
  - `rhel_mcp.py`: Structured read-only SSH diagnostics and log inspection for remote RHEL hosts.
  - `win_rdp_mcp.py`: Remote Windows RDP (Port 3389) visual control and read-only inspection.
  - `netdiag_mcp.py`: Opt-in, confirmation-gated staged website and network escalation diagnostics (`DNS -> TCP -> TLS -> HTTP` and multi-resolver DNS comparison).
- **CLI Dynamic Shortcuts (Zero-Token Routing)**: Invoke `/<name>` to dispatch directly to a subagent without main-agent token consumption.
- **Published Skills (Agensi Marketplace)**: PocketAgent natively follows the open `SKILL.md` specification—allowing reusable skills to work seamlessly across PocketAgent and other major AI coding agents (such as Claude Code, Cursor, and Codex-style workflows) without lock-in. The two reference skills below serve as drop-in examples demonstrating how PocketAgent handles both disciplined coding and technical presentation delivery:
  - [Plan-Build-Verify — Safe AI Coding with Approval & TDD](https://agensi.io/skills/plan-build-verify)
  - [Reveal.js Presentation — From Notes to HTML Slides](https://agensi.io/skills/reveal-js-presentation-from-notes-to-html-slides)

### 4. Enterprise Governance & Zero Project Pollution

- **CLI Execution Confirmation**: Shell commands prompt `[y: once | a: session | A: allowlist | c: custom | N: deny]`. File writes follow tiered `edit_policy` (`auto` default auto-allows normal workspace files, while escalating outside-CWD paths, hidden config directories, agent control files, and out-of-plan Auto-Route targets with `[y: once | a: this file for session | c: custom | N: deny]`, without adding file edits to the shell allowlist).
- **MCP Default-Deny Policy**: External MCP tools require explicit user confirmation unless listed in `safe_read_tools`.
- **Secret Injection & Interactive Prompting**: Passwords and API keys can be entered securely at runtime (in-memory only, never logged or sent to LLM context) or masked from LLM schemas via `inject`.
- **Shell Sandbox & Enterprise Hardening**: Supports Windows non-admin kernel read-only isolation via `USE_SANDBOX=win-low-il` (Restricted Token + Low Integrity Level `S-1-16-4096` with isolated temp/cache redirection for `pytest`, `ruff`, `mypy`, `npm`, and `XDG_CACHE_HOME`; applies only to `run_command` so native file-edit tools keep working without disabling the sandbox) and short-lived container isolation via `USE_SANDBOX=docker`. Hardens enterprise endpoints with `cwd` UNC/outside-workspace guards, Windows ADS/reserved-device-name blocking, tunable Job Object resource/UI containment, tiered subprocess env scrubbing (`scrub` / `allowlist`), and LOLBin caution alerts.
- **Safe `.env` & Untrusted Content Guard**: Blocks dangerous `.env` overrides (`PATH`, `PYTHONPATH`, `LD_PRELOAD`, proxies, etc.), and advances `untrusted_epoch` whenever untrusted web or external MCP content enters the session—requiring one-time confirmation per taint generation (`a` for a single file or `Shift+Tab` to acknowledge the current epoch). Trusted local Stdio MCP servers (such as `memory` and `sqlite`, configurable via `system.trusted_mcp_servers` or `trusted` in `mcp_config.yaml`) do not trigger false alarms, while remote and sensitive servers remain untrusted.
- **Context Budget & Recovery Pipeline**: Dynamically manages context window usage with tool-output spillover to disk (plus `Failure Capsule` error summaries), history compaction (`HistoryCompactor`), truncated-turn auto-continuation, `read_file` repeat-read deduplication, structured `[EDIT_RECOVERY]` mismatch hints, and a multi-language PageRank Repo Map.
- **Zero Project Pollution**: All runtime spillover files, screenshots, and notes are isolated under `~/.pocket-agent/scratch/<session_id>/` (with logs centralized in `~/.pocket-agent/logs/`), keeping your repository's `git status` clean.

### 5. Deep Dive Documentation

Technical architecture and specification documents are available under `docs/`:

- **Core Architecture (`docs/architecture/`)**:
  - [Security & Auth (OAuth 2.0 PKCE + OS Keyring)](docs/architecture/security-and-auth.md)
  - [Enterprise Sandbox Hardening & Phase 3 Roadmap](docs/architecture/enterprise-sandbox-roadmap.md)
  - [LLM Engine Adapter Architecture](docs/architecture/llm-adapter-architecture.md)
  - [Context Management Architecture (Budget & Compaction)](docs/architecture/context-management-architecture.md)
  - [Routing, Layered Config & Subagents](docs/architecture/routing-and-subagents.md)
  - [MCP Architecture & Secret Injection](docs/architecture/mcp-architecture.md)
  - [Hooks Lifecycle](docs/architecture/hooks-lifecycle.md)
  - [System Architecture Overview](docs/architecture/architecture-generated.md)
  - [Scheduled Jobs & Housekeeping](docs/architecture/scheduled-jobs-generated.md)
- **Guides (`docs/guides/`)**:
  - [Configuration Specification](docs/guides/configuration-specification.md)
  - [CLI Usage & Limitations](docs/guides/cli-usage-limitations.md)
  - [Developer Guide](docs/guides/developer-guide-generated.md)
  - [Operations Runbook](docs/guides/runbook-generated.md)
- **Research (`docs/research/`)**:
  - [Agent Workspace Isolation Report](docs/research/agent-workspace-architecture-report.md)
  - [BM25 Scoring & SQLite FTS5 Explained](docs/research/bm25-visual-explanation.md)
  - [Python Distribution Analysis (PyInstaller vs Bundled Python)](docs/research/python-distribution-analysis.md)

---

## ⚙️ Configuration & Customization

### Global Configuration (`config.json`)

The global config file lives at `~/.pocket-agent/config.json`. You can edit it manually or interactively via `/config`:

```json
{
  "active_provider": "openai",
  "active_model": "gpt-6-astra",
  "locale": "zh_TW",
  "system": {
    "max_tool_rounds": 20,
    "log_level": "WARNING",
    "use_sandbox": "none",
    "context_window": null,
    "context_reserve_output": 4096,
    "auto_update": true
  }
}
```

> For the full schema and environment variable mappings, see [Configuration Specification](docs/guides/configuration-specification.md).

---

### Layered Instructions & Workspace Rules (`AGENTS.md`)

PocketAgent merges instructions hierarchically so each project can define its own rules and skills:

```text
Load Order: Global Instructions (~/.pocket-agent/instructions.md)
            ⬇ Merged with
            Project Entry (target/AGENTS.md or .agents/AGENTS.md)
            ⬇ Skill Discovery (project skills override global skills of the same name)
            Project Skills (.agents/skills/*/SKILL.md)
```

1. **Global Instructions**: Place cross-project conventions in `~/.pocket-agent/instructions.md`.
2. **Project Entry (`AGENTS.md`)**: Place `AGENTS.md` (or `.agents/AGENTS.md`) in the project root; linked Markdown docs are expanded automatically up to `24,000` chars.
3. **Project Skills (`.agents/skills/`)**: Define project-local skills in `.agents/skills/<skill-name>/SKILL.md`.

---

### External MCP Server Mounting & Injection

Copy [`mcp_config.example.yaml`](mcp_config.example.yaml) to `mcp_config.yaml`:

- **Source / Dev Mode**: Place at repository root `mcp_config.yaml` (ignored by `.gitignore`).
- **Portable Mode**: Place at `~/.pocket-agent/mcp_config.yaml`.

```yaml
servers:
  browser:
    transport: stdio
    command: python
    args: ['mcp_servers/browser_mcp.py']

  github:
    transport: stdio
    command: python
    args: ['mcp_servers/github_mcp.py']
    safe_read_tools:
      - github_list_prs
      - github_read_issue
    env:
      GITHUB_TOKEN: '' # Leave blank to prompt securely at runtime
```

- **`safe_read_tools`**: Listed tools bypass the `[y/N]` interactive confirmation prompt.
- **Runtime Connection Prompting**: Empty or omitted credentials in `env` are prompted securely in-terminal on first use and kept in memory only.

---

## 🛠️ Development & Contributing

Contributions are welcome! Before submitting a Pull Request, please follow these guidelines:

### 1. Local Development Setup

```bash
# 1. Clone and enter the repository
git clone https://github.com/zanta0529/pocket-agent.git
cd pocket-agent

# 2. Create and activate a Python 3.14+ virtual environment
python -m venv venv
# Linux / macOS:
source venv/bin/activate
# Windows (CMD):
venv\Scripts\activate.bat

# 3. Upgrade pip and install runtime + dev dependencies
pip install --upgrade pip
pip install -r requirements.txt -r requirements-dev.txt

# 4. Install in editable mode
pip install -e .
```

> 💡 For quick local launches without manual `venv` setup, you can also run `run.bat` (Windows), `./run.sh` (Linux), or `./run.command` (macOS).

### 2. Dependency Management

- Direct dependencies are maintained in `requirements.in` and `requirements-dev.in`.
- **Never edit** `requirements.txt` or `requirements-dev.txt` manually; regenerate them with `pip-compile`:

  ```bash
  pip-compile requirements.in
  pip-compile requirements-dev.in
  ```

### 3. Linting & Formatting

[![Code style: Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

This project enforces **Ruff** with a **120-character line limit**, UTF-8 encoding, and LF line endings:

```bash
# Check formatting
python -m ruff format --check .

# Check lint rules
python -m ruff check .

# Check import integrity against requirements.in
python scripts/check_imports.py src scripts --req requirements.in --ignore tiktoken
python scripts/check_imports.py tests --req requirements.in --req requirements-dev.in
```

### 4. Run Automated Tests

```bash
# Run full test suite
python -m pytest tests/

# Run specific test file
python -m pytest tests/test_cli_flow.py
```

---

## 📦 Build & Deployment

Run the unified build script:

```cmd
build.bat
```

Select between:

1. **Legacy PyInstaller** (default): Compiles into a standalone executable (may trigger antivirus heuristics).
2. **Modern Portable [Recommended]**: Packages an official Python runtime and all dependencies into `dist/PocketAgent-portable.zip`, avoiding antivirus false positives and supporting in-place `/update`.

---

## ⚠️ Disclaimer

1. **Provided "AS IS" Without Warranty**: This software and all bundled or associated components (including, without limitation, the core agent engine, subagents, automation scripts, and all built-in or external MCP servers such as `browser_mcp`, `rhel_mcp`, `win_rdp_mcp`, database connectors, and local shell execution tools) are provided **"AS IS"** and **"AS AVAILABLE"**, without warranty of any kind, express or implied, including but not limited to the warranties of merchantability, fitness for a particular purpose, reliability, accuracy, or non-infringement.
2. **AI Non-Determinism & Assumption of Risk**: Large Language Models (LLMs) are inherently non-deterministic and may hallucinate, misinterpret instructions, or trigger unintended actions (including, without limitation, modifying or deleting local or remote files, altering system configurations, executing shell commands, interacting with browser sessions or remote desktops, mutating databases, or incurring third-party API usage charges). Users assume full responsibility for reviewing every permission prompt, maintaining proper backups, and running this tool solely within authorized and controlled environments.
3. **Third-Party Terms & Legal Compliance**: Users are solely responsible for ensuring that their use of this tool—including any OAuth flows, API integrations, remote host connections, or automated interactions—complies with all applicable laws, organizational security policies, and third-party Terms of Service (such as OpenAI, Google, OpenRouter, or other providers). Any account restrictions, suspensions, or policy violations resulting from the use of this software are strictly the user's own responsibility.
4. **Limitation of Liability**: To the maximum extent permitted by applicable law, in no event shall the original author(s) or contributors be liable for any direct, indirect, incidental, special, exemplary, or consequential damages (including, without limitation, data loss or corruption, security incidents, unauthorized operations, financial loss, or third-party claims) arising out of or in connection with the use, misuse, or inability to use this software or any of its built-in/external MCP tools, even if advised of the possibility of such damages. **All unintended behaviors and consequences rest solely with the user and have no relation to the original author(s).** By downloading, installing, running, or otherwise using this software, you acknowledge that you have read, understood, and agreed to this Disclaimer.

---

## 📜 License

Released under the [MIT License](LICENSE). See `LICENSE` in the repository root for details.
