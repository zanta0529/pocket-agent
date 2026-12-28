# Pocket Agent 設定檔規格說明書 (Configuration Specification)

本文件完整列出 Pocket Agent 所支援的所有設定檔鍵值、資料型態、預設行為、環境變數映射與自訂範例。

---

## 1. 設定檔架構與載入順序

Pocket Agent 採用階層式配置（Layered Configuration），載入優先順序如下（由高至低）：

1. **CLI 執行期即時指令**（例如 `/model <provider> <model>`、`/reasoning`、`/edit-policy`、`/config set <key> <value>`；其中 `/model`、`/reasoning` 與 `/edit-policy` 除即時套用外，亦會同步持久化寫回 `config.json`）
2. **環境變數 (Environment Variables)**（定義於系統環境或本機 `.env` 檔案中；`.env` 載入受 `env_guard.py` 保護，自動阻擋 `PATH`、`PYTHONPATH`、`LD_PRELOAD`、`HTTP(S)_PROXY` 等危險覆寫鍵）
3. **使用者全域設定檔 (`config.json`)**：
   - Windows：`%USERPROFILE%\.pocket-agent\config.json`（例如 `C:\Users\<username>\.pocket-agent\config.json`）
   - Linux / macOS：`~/.pocket-agent/config.json`
4. **系統預設值 (`DEFAULT_CONFIG`)**

---

## 2. 完整配置鍵值參考表

### 2.1 頂層設定 (Top-level Settings)

| 鍵值 (Key)        | 型別     | 預設值          | 環境變數                | 說明                                                                                                                     |
| :---------------- | :------- | :-------------- | :---------------------- | :----------------------------------------------------------------------------------------------------------------------- |
| `active_provider` | `string` | `"openai"`      | `POCKET_AGENT_PROVIDER` | 目前啟用的主要模型供應商（如 `openai`, `openai-api`, `openai_siwc`, `github-copilot`, `openrouter`, `opencode`, `azure`, `cerebras`, `ollama`, `ollamacloud`, `sambanova`, `groq`, `mistral`, `gemini`, `gemini_oauth`, `openai-compatible`） |
| `active_model`    | `string` | `"gpt-6-astra"` | `OPENAI_MODEL`          | 目前啟用的模型名稱                                                                                                       |
| `locale`          | `string` | `"zh_TW"`       | `POCKET_AGENT_LANG`     | 介面顯示語系（主程式對應 `src/pocket_agent/locales/<locale>/**/*.json`，各隨附 MCP 伺服器對應 `mcp_servers/<domain>/locales/<locale>.json`，如 `zh_TW`、`en_US`）；可透過 `setup` 或 `/config` 選單切換。 |
| `auto_route`      | `object` | `{"enabled": false, "max_replans": 3, "planner_max_rounds": 25, "executor_max_rounds": 50, "max_reviews": 2, "review_interval": 8, "final_review": "auto", "subagent_role": "executor", "profiles": {}}` | — | Auto-Route 雙模型自動路由設定（各供應商獨立儲存 `planner`／`executor` 的 `model` 與 `reasoning_effort`；透過 `/model` 切換時會同步持久化 `active_provider` 與 `active_model`。`max_replans`、`planner_max_rounds`、`executor_max_rounds`、`max_reviews`、`review_interval`、`final_review` 與 `subagent_role` 可於設定檔、`/config` 或環境變數 `POCKET_AGENT_AUTO_ROUTE_MAX_REPLANS`／`POCKET_AGENT_PLANNER_MAX_ROUNDS`／`POCKET_AGENT_EXECUTOR_MAX_ROUNDS`／`POCKET_AGENT_AUTO_ROUTE_MAX_REVIEWS`／`POCKET_AGENT_AUTO_ROUTE_REVIEW_INTERVAL`／`POCKET_AGENT_AUTO_ROUTE_FINAL_REVIEW`／`POCKET_AGENT_AUTO_ROUTE_SUBAGENT_ROLE` 調整；`subagent_role` 預設 `"executor"`，控制未在子代理 `.md` 覆寫模型時所沿用之角色）。 |

---

### 2.2 系統與核心行為設定 (`system`)

```json
{
  "system": {
    "max_tool_rounds": 20,
    "reasoning_effort": "auto",
    "log_level": "WARNING",
    "use_sandbox": "none",
    "sandbox_image": "pocket-agent-sandbox:python314",
    "sandbox_access": "read-only",
    "sandbox_network": "none",
    "subprocess_env_mode": "scrub",
    "subprocess_env_allowlist": [],
    "local_job_memory_mb": 2048,
    "local_job_active_processes": 128,
    "local_job_ui_restrictions": true,
    "auto_learn": false,
    "tool_profile": "auto",
    "edit_policy": "auto",
    "trusted_mcp_servers": ["memory", "sqlite"],
    "untrusted_content_escalate": true,
    "max_truncated_turns": 2,
    "git_snapshot_enabled": true,
    "stream_idle_timeout_sec": null,
    "http2": false,
    "context_window": null,
    "context_reserve_output": 4096,
    "context_safety_margin": 1024,
    "context_compact_target_ratio": 0.6,
    "spillover_threshold_chars": null,
    "spillover_head_chars": 1500,
    "spillover_tail_chars": 1500,
    "repo_map_budget": 1024,
    "housekeeping_enabled": true,
    "housekeeping_ttl_days": 7,
    "housekeeping_max_files": 100,
    "housekeeping_max_size_mb": 50,
    "auto_update": true,
    "update_repo": ""
  }
}
```

啟用 `docker` 模式前，請先安裝並啟動 Docker，再建置預設映像。原始碼版本於專案根目錄執行以下命令；Portable 版本的建置內容位於 `app/sandbox/`：

```text
# 原始碼版本（專案根目錄）
docker build -t pocket-agent-sandbox:python314 sandbox

# Portable 版本（解壓後的根目錄）
docker build -t pocket-agent-sandbox:python314 app/sandbox
```

預設映像包含 Python 3.14 與 Git；若需要其他工具或依賴，請以此 Dockerfile 建置自訂映像並設定 `system.sandbox_image`。透過 Python 套件安裝時，Dockerfile 隨附於 `pocket_agent/_bundled/sandbox/`。

之後將 `system.use_sandbox` 設為 `docker`。預設工作區唯讀、網路停用；需執行會產生工作區檔案的命令時，才將 `system.sandbox_access` 設為 `workspace-write`。需要容器網路時，另將 `system.sandbox_network` 明確設為 `bridge`。舊版 `system.sandbox_container`／`SANDBOX_CONTAINER` 不再指定既有容器，請改用映像設定。映像或 Docker 執行環境缺失時，命令會失敗，不會退回本機執行。

| 鍵值 (Key)                 | 型別      | 預設值             | 環境變數                        | 說明                                                                                                      |
| :------------------------- | :-------- | :----------------- | :------------------------------ | :-------------------------------------------------------------------------------------------------------- |
| `system.max_tool_rounds`   | `integer` | `20`               | `MAX_TOOL_ROUNDS`               | 單輪對話中允許 Agent 連續調用工具的最大輪次上限。                                                         |
| `system.reasoning_effort`  | `string`  | `"auto"`           | `POCKET_AGENT_REASONING_EFFORT` | 預設推理強度（`auto`, `high`, `medium`, `low`, `none`），可於 `pocket setup` 設定，對話中可用 `/reasoning` (或 `/effort`) 即時切換並持久化。 |
| `system.log_level`         | `string`  | `"WARNING"`        | `POCKET_AGENT_LOG_LEVEL`        | 終端機與檔案的日誌記錄等級（可設 `DEBUG`, `INFO`, `WARNING`, `ERROR`）。檔案儲存於全域 `~/.pocket-agent/logs/agent_YYYY-MM-DD.log`。 |
| `system.use_sandbox`       | `string`  | `"none"`                       | `USE_SANDBOX`      | 命令執行後端：`none` 為未隔離的本機執行；`win-low-il` 為 Windows 免管理員核心唯讀沙盒（Restricted Token ＋ Low IL `S-1-16-4096`，僅隔離暫存區可寫並自動重導向 `TEMP`／`TMP`／`pytest`／`ruff`／`mypy`／`npm`／`XDG` 快取，不防讀取與宿主網路；非 Windows 平台設定時可正常啟動，但呼叫 `run_command` 會採 fail-closed 拒絕執行）；`docker` 為每次指令建立受限短生命週期容器；`wsl` 僅為相容性執行方式，**不是安全沙盒**。無效值會拒絕執行。 |
| `system.sandbox_image`     | `string`  | `"pocket-agent-sandbox:python314"` | `SANDBOX_IMAGE` | Docker 沙盒映像名稱；需先由使用者建置或提供映像，不存在時拒絕執行，不會回退至本機。 |
| `system.sandbox_access`    | `string`  | `"read-only"`                  | `SANDBOX_ACCESS`   | Docker 工作區掛載權限：`read-only` 或 `workspace-write`；容器根檔案系統一律唯讀。 |
| `system.sandbox_network`   | `string`  | `"none"`                       | `SANDBOX_NETWORK`  | Docker 網路：`none` 預設停用網路；`bridge` 明確啟用容器網路。 |
| `system.subprocess_env_mode` | `string` | `"scrub"` | `POCKET_AGENT_SUBPROCESS_ENV_MODE` | 子行程環境變數清理模式：`scrub`（增強版黑名單，含敏感後綴與 URL 內嵌帳密剝除）或 `allowlist`（最小白名單模式）；無效值採 fail-closed 退回 `allowlist`。詳見 [企業受限環境沙盒強化與第 3 階段擴充藍圖](../architecture/enterprise-sandbox-roadmap.md)。 |
| `system.subprocess_env_allowlist` | `array` | `[]` | — | 顯式允許傳遞至子行程之環境變數名稱清單（不分大小寫）。 |
| `system.local_job_memory_mb` | `integer` | `2048` | `POCKET_AGENT_LOCAL_JOB_MEMORY_MB` | Windows 本機 Job Object 記憶體上限（MB）；設為 `0` 表示停用上限。 |
| `system.local_job_active_processes` | `integer` | `128` | `POCKET_AGENT_LOCAL_JOB_ACTIVE_PROCESSES` | Windows 本機 Job Object 同時活躍程序數上限；設為 `0` 表示停用上限。 |
| `system.local_job_ui_restrictions` | `boolean` | `true` | `POCKET_AGENT_LOCAL_JOB_UI_RESTRICTIONS` | Windows 本機 Job Object 是否啟用 UI／剪貼簿／桌面隔離限制。 |
| `system.auto_learn`        | `boolean` | `false`            | `POCKET_AGENT_AUTO_LEARN`       | 是否在對話結束後自動分析萃取共用技能。                                                                    |
| `system.tool_profile`      | `string`  | `"auto"`           | `POCKET_AGENT_TOOL_PROFILE`     | 工具表面與上下文精簡配置檔（`auto`、`full`、`minimal`、`nano`），亦可用 `/tune` 即時切換。               |
| `system.edit_policy`       | `string`  | `"auto"`           | `POCKET_AGENT_EDIT_POLICY`      | 檔案編輯確認策略（`auto`、`ask`、`strict`），預設自動放行工作區內一般檔案，亦可用 `/edit-policy` 或 `Shift+Tab` 即時切換。 |
| `system.trusted_mcp_servers` | `array` | `["memory", "sqlite"]` | `POCKET_AGENT_TRUSTED_MCP_SERVERS` | 視為受信任之本機自管型 Stdio MCP 伺服器名稱清單（可免觸發外部內容污染警報；遠端與高敏感伺服器仍固定視為不可信）。 |
| `system.untrusted_content_escalate` | `boolean` | `true`    | `POCKET_AGENT_UNTRUSTED_CONTENT_ESCALATE` | 讀入不可信網頁或外部 MCP 內容後，是否於新污染世代暫停自動放行並升級為人工確認（`strict` 模式下固定強制詢問）。 |
| `system.max_truncated_turns` | `integer` | `2`              | `POCKET_AGENT_MAX_TRUNCATED_TURNS` | 串流回覆因達輸出長度上限被截斷時（`EventIncomplete`），自動接續輸出的最大次數上限（設為 `0` 停用）。   |
| `system.git_snapshot_enabled` | `boolean` | `true`          | `POCKET_AGENT_GIT_SNAPSHOT`     | 會話啟動時是否於 Prompt 靜態前綴注入一次性唯讀 Git 快照（非 Git 目錄自動略過，不啟動子行程）。           |
| `system.stream_idle_timeout_sec` | `number` \| `null` | `null` | `POCKET_AGENT_STREAM_IDLE_TIMEOUT_SEC` | LLM 串流讀取與無實質事件閒置逾時秒數（有效範圍 `15`～`1800` 秒），同步套用於底層 HTTP Socket 讀取與事件流守衛。設為 `null` 時採用自動預設：雲端供應商 `120` 秒、本機 Ollama／loopback `300` 秒；當有效 `reasoning_effort` 為 `"high"` 且啟用推理參數時自動放寬至 `300` 秒。 |
| `system.http2` | `boolean` | `false` | `POCKET_AGENT_HTTP2` | 是否對 LLM API 連線啟用 HTTP/2。預設關閉並採用穩定的 HTTP/1.1 連線池（搭配 TCP Keep-Alive 與 `max_retries=0`，由核心統一控管串流重試），避免 `httpcore` HTTP/2 單連線多工於長思考期遭遇斷線放大；設為 `true` 時將於下次啟動或 `/model` 重建連線生效（未安裝 `h2` 時自動回退 HTTP/1.1）。 |
| `system.codex_websocket` | `boolean` | `true` | `POCKET_AGENT_CODEX_WEBSOCKET` | 是否對 OpenAI Codex OAuth（`chatgpt.com`）啟用 WebSocket（`wss://`）串流傳輸。預設啟用以繞過企業 SSL Proxy 對 HTTPS POST 的整包回應緩衝與 120 秒 TTFB 逾時，內建每 25 秒主動 Ping 保活；若握手失敗（如網路封鎖 `wss://`）將自動降級回 HTTP SSE。 |

#### 串流閒置逾時診斷（`last_event` 說明）

當串流等待超過 `system.stream_idle_timeout_sec` 未收到任何實質輸出事件時，終端機與日誌會顯示 `LLM stream idle timeout: no meaningful event received within <秒數>s (last_event=<階段>)` 並觸發自動重試。可依 `last_event` 快速判斷阻塞位置：

| `last_event` 值 | 含意 | 建議處置 |
| :-------------- | :--- | :------- |
| `none` | 尚未收到 HTTP 回應標頭或任何串流事件（常見於免費層排隊、網路阻塞或超大 Prompt Prefill 耗時過長）。 | 調高 `system.stream_idle_timeout_sec`（或 `POCKET_AGENT_STREAM_IDLE_TIMEOUT_SEC`）、切換低延遲路由或改以平行子代理拆分任務。 |
| `stream.opened` | Chat Completions 串流連線已建立，但逾時前皆未收到有效內容 chunk（例如僅收到 SSE 心跳或上游長時間靜默思考）。 | 降低 `system.reasoning_effort`、縮小單輪上下文或適度放寬 `system.stream_idle_timeout_sec`。 |
| `delta.unhandled:<欄位名>` | 串流有收到非空 `delta`，但內容落在未標準化的供應商擴充欄位（僅記錄欄位名稱，不記錄內容）。 | 開啟 `system.log_level` 為 `"DEBUG"` 檢視 `~/.pocket-agent/logs/agent_YYYY-MM-DD.log`，確認是否為特定供應商專屬推理／擴充欄位。 |
| `response.created`、`reasoning.added`、`reasoning.done` 等 | OpenAI Responses API 已回報生命週期或推理階段事件，但尚未進入正文或工具呼叫輸出即達逾時上限。 | 視需要調高 `system.stream_idle_timeout_sec` 或調整推理強度（`/reasoning`）。 |

#### 上下文預算控制 (Context Budget)

| 鍵值 (Key)                            | 型別                | 預設值 | 說明                                                                                       |
| :------------------------------------ | :------------------ | :----- | :----------------------------------------------------------------------------------------- |
| `system.context_window`               | `integer` \| `null` | `null` | 模型 Context 視窗總上限 Tokens。設為 `null` 時由引擎自動向端點探測或套用保底值 (128,000)。 |
| `system.context_reserve_output`       | `integer`           | `4096` | 預留給模型回答與生成內容的空間 Tokens。                                                    |
| `system.context_safety_margin`        | `integer`           | `1024` | 避免臨界抖動的系統防禦緩衝區 Tokens。                                                      |
| `system.context_compact_target_ratio` | `float`             | `0.6`  | 歷史對話壓縮與清理舊工具輸出時的目標水位比例（預留 40% 成長空間）。                        |

#### 大工具輸出落盤虛擬化 (Spill-to-Disk)

| 鍵值 (Key)                         | 型別                | 預設值 | 環境變數                           | 說明                                                                                                                             |
| :--------------------------------- | :------------------ | :----- | :--------------------------------- | :------------------------------------------------------------------------------------------------------------------------------- |
| `system.spillover_threshold_chars` | `integer` \| `null` | `null` | `POCKET_AGENT_SPILLOVER_THRESHOLD` | 啟動工具巨量輸出落盤的字元門檻。設為 `null` 時動態依模型輸入預算之 15% 計算（保底 6,000 字元）。儲存於會話暫存沙盒 `~/.pocket-agent/scratch/<session_id>/outputs/`。 |
| `system.spillover_head_chars`      | `integer`           | `1500` | `POCKET_AGENT_SPILLOVER_HEAD`      | 注入 Context 的頂部預覽字元長度（不超過門檻的 1/3）。                                                                            |
| `system.spillover_tail_chars`      | `integer`           | `1500` | `POCKET_AGENT_SPILLOVER_TAIL`      | 注入 Context 的尾部結論字元長度（通常包含測試/建置結論）。                                                                       |

#### 專案結構鳥瞰圖 (Pocket Repo Map)

| 鍵值 (Key)               | 型別      | 預設值 | 環境變數                       | 說明                                                    |
| :----------------------- | :-------- | :----- | :----------------------------- | :------------------------------------------------------ |
| `system.repo_map_budget` | `integer` | `1024` | `POCKET_AGENT_REPO_MAP_BUDGET` | 注入 Prompt 之多語言（Python AST ＋ 跨語言正規表示式）PageRank 簽名結構地圖最大 Token 上限。 |

#### 自動維護管家 (Housekeeping)

> 💡 **全域維護機制**：Housekeeper 會定時（或透過 `/clean` 手動觸發）掃描全域 `~/.pocket-agent/logs/` 與 `~/.pocket-agent/scratch/<session_id>/`（含舊版 `workspaces/`）下所有過期暫存與日誌。

| 鍵值 (Key)                        | 型別      | 預設值 | 環境變數                                | 說明                                                          |
| :-------------------------------- | :-------- | :----- | :-------------------------------------- | :------------------------------------------------------------ |
| `system.housekeeping_enabled`     | `boolean` | `true` | `POCKET_AGENT_HOUSEKEEPING_ENABLED`     | 是否啟用自動日誌與暫存清理機制。                              |
| `system.housekeeping_ttl_days`    | `integer` | `7`    | `POCKET_AGENT_HOUSEKEEPING_TTL_DAYS`    | 暫存落盤與舊備份日誌的保存天數（TTL），過期檔案自動淘汰。     |
| `system.housekeeping_max_files`   | `integer` | `100`  | `POCKET_AGENT_HOUSEKEEPING_MAX_FILES`   | 單一暫存目錄下的最大檔案數量上限，超出時由舊到新刪除。        |
| `system.housekeeping_max_size_mb` | `integer` | `50`   | `POCKET_AGENT_HOUSEKEEPING_MAX_SIZE_MB` | 暫存落盤目錄的容量配額上限（MB），超出時清理至 80% 安全水位。 |

#### 線上自動更新（僅限 Modern Portable 打包版）

> 💡 **環境隔離保護**：線上更新僅於 Modern Portable 打包版（含 `app/PORTABLE` 標記）生效，直接追蹤公開 GitHub 主分支最新 Commit SHA 並自動下載快照套用，無須手動建立 Release；開發人員使用 `run.bat` 執行原始碼時完全停用。

| 鍵值 (Key)             | 型別      | 預設值   | 環境變數                     | 說明                                                                               |
| :--------------------- | :-------- | :------- | :--------------------------- | :--------------------------------------------------------------------------------- |
| `system.auto_update`   | `boolean` | `true`   | `POCKET_AGENT_AUTO_UPDATE`   | 啟動時是否於背景自動檢查並預備最新 Commit 程式碼，並於關閉視窗時自動套用更新。     |
| `system.update_repo`   | `string`  | `""`     | `POCKET_AGENT_UPDATE_REPO`   | 公開 GitHub 儲存庫（格式 `owner/repo`）。留空時自動採用 `BUILD_INFO.json` 記錄值。 |
| `system.update_branch` | `string`  | `"main"` | `POCKET_AGENT_UPDATE_BRANCH` | 線上更新追蹤的 GitHub 分支名稱（預設為 `"main"`）。                                |

---

### 2.3 提供者設定 (`providers`)

#### 1. OpenAI (`providers.openai`)

- `api_key`: API 金鑰（或由 `OPENAI_API_KEY` 環境變數提供）。
- `base_url`: API 端點位置（預設連線官方端點）。
- `auth_url`, `token_url`, `redirect_uri`: OAuth 登入流程端點。
- `client_id`: OAuth Client ID。
- `image_wrapper_model`: 用於包裝圖片處理的中介模型。

#### 1.1 OpenAI Sign in with ChatGPT (`providers.openai_siwc`)

使用 OpenAI 官方 Sign in with ChatGPT 動態公開客戶端（PKCE ＋ OIDC）登入，推論計入 ChatGPT 方案額度（不支援生圖）：

- `agent_name_hint`: 首次動態註冊時顯示於授權畫面的應用程式名稱（預設 `"Pocket Agent"`）。
- `client_id`: 授權完成後由 OpenAI 配發並自動保存的客戶端 ID（`oaiapp_...`）。
- `host_id`: 首次使用時自動產生並保存的本機裝置識別碼（`urn:uuid:...`，非機密）。

#### 1.2 GitHub Copilot (`github-copilot`)

透過 GitHub OAuth Device Flow 登入；長效 GitHub OAuth Token 儲存於 OS Keyring，Keyring 不可用時使用主密碼保護的 JWE 加密庫。Copilot 短效 API Token 僅在記憶體快取，並於請求前更新；執行 `pocket logout` 可清除目前 Provider 的登入憑證。此整合不需設定 API Key。

- `providers.github_copilot.api_version`: Copilot API 的 `X-GitHub-Api-Version` 標頭，預設為 `"2026-08-01"`。一般使用者不需自行設定或更動；進階使用者可於 `config.json` 或環境變數 `GITHUB_COPILOT_API_VERSION` 覆寫。此版本只套用於 `api.githubcopilot.com`，不套用於 `api.github.com` OAuth Token 交換端點。
- 以下選填欄位預設皆為空字串（留空即沿用內建預設值），僅於 GitHub 調整標頭版本門檻時供進階覆寫（含控制字元或換行時會自動忽略並回退預設值）：
  - `providers.github_copilot.user_agent`（環境變數：`GITHUB_COPILOT_USER_AGENT`）：覆寫 `User-Agent` 標頭（預設 `"PocketAgent"`）。
  - `providers.github_copilot.editor_version`（環境變數：`GITHUB_COPILOT_EDITOR_VERSION`）：覆寫 `Editor-Version` 標頭（預設 `"vscode/1.99.0"`）。
  - `providers.github_copilot.editor_plugin_version`（環境變數：`GITHUB_COPILOT_EDITOR_PLUGIN_VERSION`）：覆寫 `Editor-Plugin-Version` 標頭（預設 `"copilot-chat/0.26.7"`）。
  - `providers.github_copilot.integration_id`（環境變數：`GITHUB_COPILOT_INTEGRATION_ID`）：覆寫 `Copilot-Integration-Id` 標頭（預設 `"vscode-chat"`）。

模型清單依 `/models` 回傳的 `supported_endpoints` 選擇 Chat Completions 或 Responses API；只提供 Anthropic Messages 的模型不列入清單。端點中繼資料缺漏或同時列出兩種 HTTP API 時，才以模型名稱規則作後備判斷。此外，系統會自動過濾目前帳號 `policy.state` 停用的模型、將預設／後備模型置頂，並提供 `auto` 選項自動追蹤帳戶預設模型。

> ⚠️ 推論使用 `api.githubcopilot.com` 與 GitHub Copilot 服務的非公開介面，並非 GitHub 文件化的通用 LLM API。端點、模型可用性與使用條款可能變更；使用前請確認符合您的 Copilot 方案及 GitHub 政策。

#### 2. OpenRouter (`providers.openrouter`)

- `api_key`: OpenRouter API 金鑰（環境變數: `OPENROUTER_API_KEY`）。
- `base_url`: 預設為 `"https://openrouter.ai/api/v1"`（環境變數: `OPENROUTER_BASE_URL`）。
- `referer`, `title`: 呼叫時夾帶的標頭資訊。

#### 3. Ollama 本地端 (`providers.ollama`)

- `base_url`: 本地端服務網址，預設為 `"http://localhost:11434"`（環境變數: `OLLAMA_BASE_URL`）。

#### 4. Ollama Cloud (`providers.ollama_cloud`)

- `api_key`: 雲端存取金鑰。
- `base_url`: 預設為 `"https://ollama.com/v1"`。

#### 5. SambaNova / Groq / Mistral / Gemini

- 可直接在 `providers` 下設定 `api_key` 與 `base_url`，或使用對應環境變數（如 `GROQ_API_KEY`, `MISTRAL_API_KEY`, `SAMBANOVA_API_KEY`, `GEMINI_API_KEY`）。

#### 6. Azure OpenAI / Azure AI Foundry (`providers.azure`)

同時支援微軟新一代 `/openai/v1` 統一介面與經典 `api-version` 部署模式（`active_model` 請填寫 Azure 上的 **Deployment Name 部署名稱**）：

- `endpoint`: Azure OpenAI 資源或 AI Foundry 端點位址（環境變數: `AZURE_OPENAI_ENDPOINT`，例如 `"https://<resource>.openai.azure.com"` 或 `"https://<project>.services.ai.azure.com/openai/v1"`）。
- `api_key`: Azure 存取金鑰（環境變數: `AZURE_OPENAI_API_KEY`，必填，儲存於 Keyring 或 JWE 加密庫）。
- `api_version`: 選填 API 版本字串（環境變數: `AZURE_OPENAI_API_VERSION`）：
  - **留空（預設推薦）**：自動採用新一代 `/openai/v1` 介面（`AsyncOpenAI`），若 `endpoint` 未帶 `/openai/v1` 會自動補齊，免維護日期版號。
  - **指定日期版本（如 `"2024-10-21"`）**：若 `endpoint` 未固定指向 `/openai/v1`，將自動切換為經典 `AsyncAzureOpenAI` 部署路由模式。

#### 7. 通用 OpenAI-Compatible 端點 (`providers.openai_compatible`)

適用於 LM Studio、vLLM、llama.cpp 或企業內部 AI Gateway（如 LiteLLM）：

- `base_url`: 完整 OpenAI 相容端點位址（環境變數: `OPENAI_COMPATIBLE_BASE_URL`，例如 `"http://localhost:1234/v1"` 或 `"https://gateway.corp.internal/v1"`）。不會自動補 `/v1`，請依目標服務實際路徑填寫。
- `api_key`: 選填存取金鑰（環境變數: `OPENAI_COMPATIBLE_API_KEY`）；若為免驗證之本機端點可留空。

> 💡 **`ollama` 與 `openai-compatible` 選型差異**：
>
> | 項目 | `ollama`（Ollama Local） | `openai-compatible`（Local / Gateway） |
> | :--- | :--- | :--- |
> | **路徑處理** | 自動補 `/v1`；模型清單走 Ollama 專屬 `/api/tags` | 保留原始 URL（連 Ollama 須自行加 `/v1`）；模型清單走標準 `/models` |
> | **API Key** | 不支援（固定使用本機佔位值） | 選填（支援 Keyring／JWE 保護之 Bearer Token） |
> | **Proxy 行為** | 固定略過系統 Proxy（`trust_env=False`） | 本機迴路（`localhost`／`127.0.0.1`／`::1`）略過 Proxy；其餘位址遵循系統 Proxy（若企業有全域 `HTTP_PROXY`，連內網伺服器請設定 `NO_PROXY`） |
> | **視窗探測** | 自動呼叫 `/api/show` 讀取實際 `context_length` | 不呼叫 `/api/show`，使用保底值（`128,000`）；小視窗模型建議手動設定 `system.context_window` |

#### 8. Cerebras Cloud (`providers.cerebras`)

- `api_key`: Cerebras Cloud API 金鑰（環境變數: `CEREBRAS_API_KEY`，儲存於 Keyring 或 JWE 加密庫）。
- `base_url`: 預設為 `"https://api.cerebras.ai/v1"`（環境變數: `CEREBRAS_BASE_URL`，可於 `setup` 精靈或設定檔自訂）。

#### 9. OpenCode (`providers.opencode`)

支援 **OpenCode Console**（付費額度）與 **OpenCode Go**（月費訂閱）之 API Key 存取：

- `api_key`: OpenCode Console API 金鑰（環境變數: `OPENCODE_API_KEY`，儲存於 Keyring 或 JWE 加密庫）。
- `base_url`: 預設為 `"https://opencode.ai/inference/openai/v1"`（環境變數: `OPENCODE_BASE_URL`）。
  - **OpenCode Console（預設）**：`https://opencode.ai/inference/openai/v1`（模型目錄自動對應 `/inference/v1/models`）。
  - **OpenCode Go 訂閱**：`https://opencode.ai/inference/go/openai/v1`（模型目錄自動對應 `/inference/go/v1/models`）。

> ⚠️ OpenCode 免費方案模型受官方伺服器端限制，僅限於官方 OpenCode 應用程式內呼叫；透過外部 API Key 呼叫免費模型會收到 HTTP 403（`FreeTierError`），請改用付費模型或 OpenCode Go 訂閱端點。

---

## 3. 常見配置範例

### 範例一：自訂大上下文與落盤參數

適用於大模型（例如 Gemini 1.5 Pro / Claude 3.5 Sonnet / GPT-4o）：

```json
{
  "active_provider": "openai",
  "active_model": "gpt-6.1-sol",
  "system": {
    "context_window": 128000,
    "spillover_threshold_chars": 8000,
    "spillover_head_chars": 2000,
    "spillover_tail_chars": 2000,
    "repo_map_budget": 1500
  }
}
```

### 範例二：自訂 Housekeeping 自動管家

適用於磁碟空間較緊湊的環境：

```json
{
  "system": {
    "housekeeping_enabled": true,
    "housekeeping_ttl_days": 3,
    "housekeeping_max_files": 50,
    "housekeeping_max_size_mb": 20
  }
}
```

### 範例三：Auto-Route 雙模型自動路由

適用於同一供應商內搭配高階規劃模型與高速執行模型（可透過 `pocket setup` 或 `/model` 自動產生並維護）：

```json
{
  "active_provider": "gemini",
  "active_model": "gemini-4-neon",
  "auto_route": {
    "enabled": true,
    "max_replans": 3,
    "planner_max_rounds": 25,
    "executor_max_rounds": 50,
    "profiles": {
      "gemini": {
        "planner": {
          "model": "gemini-4-neon",
          "reasoning_effort": "high"
        },
        "executor": {
          "model": "gemini-4-hydrogen",
          "reasoning_effort": "medium"
        }
      }
    }
  }
}
```

### 範例四：企業受限 Windows 環境（常駐 `win-low-il` 唯讀沙盒）

適用於無系統管理員權限、封鎖 PowerShell 且無 Docker 的 Windows 開發環境。此設定僅隔離 `run_command`，日常透過原生檔案工具修改程式碼無須關閉沙盒：

```json
{
  "system": {
    "use_sandbox": "win-low-il",
    "subprocess_env_mode": "scrub",
    "subprocess_env_allowlist": [],
    "local_job_memory_mb": 2048,
    "local_job_active_processes": 128,
    "local_job_ui_restrictions": true
  }
}
```

> 💡 若組織要求更嚴格的環境變數控管，可將 `subprocess_env_mode` 改為 `"allowlist"` 並於 `subprocess_env_allowlist` 顯式補齊所需開發工具變數。

---

## 4. MCP 伺服器掛載設定 (`mcp_config.yaml`)

外部與內建 MCP 伺服器的掛載與權限設定獨立存放於 `mcp_config.yaml`（範本見 `mcp_config.example.yaml`）。您可在各 `servers.<name>` 區塊中使用 `enabled` 屬性彈性切換程式啟動時是否載入該伺服器：

| 鍵值 (Key)                   | 型別                    | 預設值 | 說明                                                                                                 |
| :--------------------------- | :---------------------- | :----- | :--------------------------------------------------------------------------------------------------- |
| `servers.<name>.enabled`     | `boolean \| "lazy"`     | `true` | `true`（省略預設）：啟動立即連線並載入 Schema；`"lazy"`：啟動略過連線，於對話中由 AI 按需呼叫 `activate_mcp_server` 或手動 `/mcp enable` 熱掛載；`false`：停用（AI 不可自行啟用，僅限人類 `/mcp enable`）。誤填無效值時記錄警告並停用。 |
| `servers.<name>.description` | `string`                | `""`   | 選填簡短說明；設為 `enabled: lazy` 時注入系統提示詞目錄，協助 AI 判斷啟用時機（隨附伺服器另有內建預設說明）。 |
| `servers.<name>.trusted`     | `boolean`               | 依 `system.trusted_mcp_servers` | 選填，標記該本機非敏感 Stdio 伺服器是否受信任（免觸發不可信外部內容警報）；遠端傳輸（`streamable-http`／`sse`）與高敏感伺服器一律視為不可信。 |

```yaml
servers:
  sqlite:
    enabled: true # 可省略，預設即為啟用
    transport: stdio
    command: python
    args: ['mcp_servers/sqlite_mcp.py']

  mysql:
    enabled: lazy # 啟動不連線不佔 Schema Token，對話需要時按需自動熱掛載
    description: 'MySQL 唯讀查詢與健康診斷'
    transport: stdio
    command: python
    args: ['mcp_servers/mysql_mcp.py']

  github:
    enabled: false # 停用；AI 不可自行啟用，僅限人類手動 /mcp enable github 臨時開啟
    transport: stdio
    command: python
    args: ['mcp_servers/github_mcp.py']
```

> 💡 更多關於安全注入、白名單與連線參數設定，請參閱：[MCP 伺服器掛載與注入機制](../architecture/mcp-architecture.md)。

---

## 5. 統一權限規則檔 (`permissions.json`)

使用者全域目錄下的 `~/.pocket-agent/permissions.json` 提供 `deny`、`ask`、`allow` 三層權限規則（評估優先序：**`Deny > 系統硬底線 > Ask > Allow > Default`**），並持續向下相容舊版 `allowlist.json`：

```json
{
  "deny": [
    "mcp(notion/notion-delete-pages)"
  ],
  "ask": [
    "mcp(github/*)"
  ],
  "allow": [
    "mcp(notion/notion-create-pages)",
    "shell(git diff *)"
  ]
}
```

- **支援語法**：`mcp(<server>/<tool>)`、`mcp(<server>/*)`、`mcp(*)`、`shell(<prefix> *)`（僅限不含 `& | > < ; $ \` % ^` 之安全指令）與精確 `shell(<command>)`。
- **互動管理**：可於對話中使用 `/permissions`（別名 `/perm`）檢視、新增、移除規則或重設會話暫時核准，亦可在工具確認提示時按 `a`（本會話允許）或 `A`（永遠寫入 `permissions.json`）。
- **硬底線保護**：`ALWAYS_CONFIRM_MCP_TOOLS`（如 `github_create_pr`、`netdiag_diagnose`、`win_rdp_*`）與高風險 Git／毀滅性指令不可透過 `allow` 規則豁免。
