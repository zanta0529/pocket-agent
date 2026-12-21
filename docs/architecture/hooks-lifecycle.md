# Pocket Agent Hooks 生命週期機制

為了滿足高階使用者對於開發流程自動化的需求（例如：對話結束後自動 `git commit`、呼叫特定工具前通知外部系統），Pocket Agent 實作了基於事件驅動的 **Hooks 生命週期攔截機制**。

## 執行生命週期視覺化

Hooks 是在主對話迴圈（Main Loop）的特定節點觸發。所有 Hook 指令執行前一律透過 `system/env_guard.py` 的 `scrub_subprocess_env()` 清理 API Key、Token 與含帳密代理 URL 等敏感環境變數，並以獨立行程群組執行（預設逾時 30 秒，可自訂 `timeout`）。在 Windows 上共用 `system/process_containment.py` 的 `WindowsJobContainment`（支援記憶體、活躍程序數與 UI 隔離限制，失敗時降級 `taskkill /F /T`），POSIX 則以 `os.killpg` 強制終止整個子行程樹。預設採非阻斷觀察模式；當於 `before_send` 或 `before_tool` 明確設定 `"blocking": true` 時，非零結束碼可否決該次操作並將原因回報給模型。

```mermaid
flowchart TD
    User([使用者輸入訊息]) --> HookBeforeSend{Hook: before_send}
    HookBeforeSend -. 觸發本機腳本 .-> OS_Script1[執行 OS 命令]

    HookBeforeSend --> API[發送請求至 LLM]
    API --> Receive[接收串流回覆]

    Receive --> ToolCheck{是否需要呼叫工具?}
    ToolCheck -- 是 --> HookBeforeTool{Hook: before_tool}
    HookBeforeTool -. 觸發本機腳本 .-> OS_Script2[執行 OS 命令]
    HookBeforeTool --> ExecuteTool[執行 MCP / 內建工具]
    ExecuteTool --> HookAfterTool{Hook: after_tool}
    HookAfterTool -. 觸發本機腳本 .-> OS_Script3[執行 OS 命令]
    HookAfterTool --> API

    ToolCheck -- 否 --> Output[完成並輸出最終回覆]
    Output --> HookAfterResp{Hook: after_response}
    HookAfterResp -. 觸發本機腳本 .-> OS_Script4[執行 OS 命令]
    HookAfterResp --> Done([等待下一次輸入])
```

## 設定與環境變數注入

Hooks 設定檔位於 `~/.pocket-agent/hooks.json`。
Pocket Agent 會在觸發 Hook 時，將當下的上下文狀態（Context）透過**作業系統環境變數**注入到執行的 Process 中（以 `POCKETAGENT_` 為前綴）：

- **平台安全長度截斷**：為避免 `cmd.exe` 或 POSIX 環境超限，單一變數於 Windows 上限為 `8,191` 字元、POSIX 上限為 `16,384` 字元；`POCKETAGENT_TOOL_ARGS` 若超長會先截斷 JSON 葉節點字串以維持合法 JSON 語法（仍超限時略過該鍵），並設定 `POCKETAGENT_HOOK_CONTEXT_TRUNCATED="true"`。
- **模型輸出回饋（`inject_output`）**：當 `after_tool` 設定 `"inject_output": true` 時，非空輸出會包裹於 `<hook-output event="after_tool">` 並以 `4,000` 字元上限（`HOOK_OUTPUT_MAX_CHARS`）回饋給模型。

### 支援的事件與對應變數

| 事件名稱         | 觸發時機                            | 注入的環境變數                                                              |
| :--------------- | :---------------------------------- | :-------------------------------------------------------------------------- |
| `before_send`    | 送出使用者訊息給 LLM 之前           | `POCKETAGENT_USER_INPUT`、`POCKETAGENT_HOOK_EVENT`、`POCKETAGENT_CWD`       |
| `after_response` | LLM 回覆完全結束（含所有工具鏈）後  | `POCKETAGENT_USER_INPUT`、`POCKETAGENT_REPLY`、`POCKETAGENT_HOOK_EVENT`、`POCKETAGENT_CWD` |
| `before_tool`    | 即將呼叫任何內建或 MCP 工具前       | `POCKETAGENT_TOOL_NAME`、`POCKETAGENT_TOOL_ARGS`、`POCKETAGENT_FILE`（若可推導） |
| `after_tool`     | 工具執行完成並準備回傳結果給 LLM 前 | `POCKETAGENT_TOOL_NAME`、`POCKETAGENT_TOOL_RESULT`、`POCKETAGENT_FILE`（若可推導） |

### 可選控制欄位

| 欄位名稱 | 型別 | 適用事件 | 說明 |
| :--- | :--- | :--- | :--- |
| `match_tools` | `list[str] \| str` | `before_tool`、`after_tool` | 僅於符合指定工具名稱時觸發（同時比對完整名稱與剝除 `mcp__<server>__` 後之原名）。 |
| `match_paths` | `list[str] \| str` | `before_tool`、`after_tool` | 僅於工具參數含檔案路徑且符合 glob 模式時觸發（無路徑工具如 `run_command` 不觸發）。 |
| `blocking` | `boolean` | `before_tool`、`before_send` | 設為 `true` 時，非零結束碼或執行失敗將否決執行並回傳原因給模型／使用者。 |
| `inject_output` | `boolean` | `after_tool` | 設為 `true` 時，將非空 `stdout`／`stderr` 注入 `<hook-output>` 回饋模型。 |
| `timeout` | `number` | 全部事件 | 單一 Hook 逾時秒數（預設 `30` 秒）。 |

### 設定範例

```json
[
  {
    "name": "保護 .env 檔案",
    "event": "before_tool",
    "match_tools": ["write_to_file", "replace_file_content"],
    "match_paths": ["**/.env*"],
    "blocking": true,
    "command": "python -c \"import sys; print('禁止修改 .env'); sys.exit(1)\""
  },
  {
    "name": "改檔後執行檢查",
    "event": "after_tool",
    "match_tools": ["write_to_file", "replace_file_content"],
    "match_paths": ["**/*.py"],
    "inject_output": true,
    "timeout": 15,
    "command": "ruff check %POCKETAGENT_FILE%"
  }
]
```
