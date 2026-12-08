# Pocket Agent 上下文管理架構 (Context Budget & Compaction Architecture)

在處理大型程式庫或長對話任務時，語言模型容易遭遇上下文長度超載 (Context Overflow) 或因輸出被隨意裁減而引發重複重讀的惡性循環。為此，Pocket Agent 建立了與模型供應商解耦的**上下文預算機制 (`ContextBudget`)**、**巨量輸出落盤 (`Spillover`)** 與 **AI 歷史摘要壓縮 (`HistoryCompactor`)** 多層防護管線。

---

## 1. 核心設計架構與預算語意

上下文管理核心為 `pocket_agent.core.context_budget.ContextBudget`，數值常數集中維護於 `src/pocket_agent/system/constants.py`：

$$\text{可用輸入預算 (Effective Input Budget)} = \text{有效視窗} - \text{預留輸出空間} - \text{安全餘裕}$$

```mermaid
classDiagram
    class ContextBudget {
        +int window
        +str source
        +int reserve_output
        +int safety_margin
        +int effective_input_budget
        +int compact_threshold
        +int max_tool_output_chars
        +truncate_tool_output(text)
        +estimate_items(items, instructions, tools)
        +snapshot(items, ...) ContextUsage
        +compact(items, ...) int
    }

    class ContextUsage {
        +int used_tokens
        +int window
        +str source
        +bool is_estimate
        +int effective_budget
        +float ratio
        +str level
        +display_lines() list~str~
    }

    class HistoryCompactor {
        +int keep_recent_messages
        +find_safe_split_point(history) int
        +compact(...)
    }

    ContextBudget --> ContextUsage : 產出快照供 /usage 顯示
    ContextBudget ..> HistoryCompactor : 清理舊工具輸出後接手摘要壓縮
```

### 1.1 視窗來源優先級 (Window Resolution)

1. **使用者設定檔優先**：若在 `config.json` 或環境變數指定 `system.context_window`，則以其為最高優先級，**不觸發**外部網路端點查詢。
2. **供應商引擎查詢**：呼叫 `engine.context_window()` 取得模型上限。
3. **預設保底值 (Fallback)**：若皆未提供，採用 `DEFAULT_CONTEXT_WINDOW = 128,000` tokens（若目標模型實際視窗較小，可透過設定手動覆寫）。

### 1.2 預留空間與預設水位 (`constants.py`)

- **預留輸出空間 (`DEFAULT_RESERVE_OUTPUT_TOKENS`)**：預設保留 `4,096` tokens。
- **安全餘裕 (`DEFAULT_SAFETY_MARGIN_TOKENS`)**：預設保留 `1,024` tokens，吸收估算與 JSON 結構誤差（保守估算基準為 `CHARS_PER_TOKEN_ESTIMATE = 3`）。
- **觸發與目標水位**：工具輸出壓縮觸發門檻為有效預算之 `70%`（`DEFAULT_COMPACT_RATIO = 0.7`），目標降載水位為 `60%`（`DEFAULT_COMPACT_TARGET_RATIO = 0.6`），並保障最低輸入預算地板不小於 `1,000` tokens。

---

## 2. 送出前統一管理管線 (Pipeline Sequence)

在 Agent 主迴圈中，每一輪向 LLM 發出串流請求前，均依序執行統一的上下文縮減與防禦管線：

```mermaid
flowchart TD
    Start[準備發送 LLM 請求] --> BuildPayload[組裝 Payload<br>歷史 + 工具輸出 + 系統指示 + 工具綱要]
    BuildPayload --> CompactTools[1. 清除舊工具輸出 compact<br>降載至目標水位 60% / 保留最近 2 筆]
    CompactTools --> CheckStillOver{是否仍超出預算?}

    CheckStillOver -- 是 --> Summarize[2. HistoryCompactor 歷史摘要壓縮<br>保留最近 6 則訊息，串流後驗證 cancel_check]
    Summarize --> CheckSlide{壓縮後仍超限?}
    CheckSlide -- 是 --> SlideHistory[3. 安全歷史滑動視窗降級<br>嚴格防切斷 tool_call 與 output 對]
    SlideHistory --> CheckHard{仍不可縮減超限?}
    CheckHard -- 是 --> HardStop([強制停止並回報超限])
    CheckHard -- 否 --> UpdateSnapshot[4. 更新 ContextUsage 快照]

    CheckStillOver -- 否 --> UpdateSnapshot
    CheckSlide -- 否 --> UpdateSnapshot
    UpdateSnapshot --> StreamLLM[5. 發起 stream_chat 串流請求]
    StreamLLM --> ProcessUsage[6. 接收 EventUsage 更新實際用量]
```

### 2.1 關鍵階段保護原則

1. **附加時截斷與巨量落盤 (Append-time Truncation & Spillover ＋ Failure Capsule)**：
   單筆工具輸出超過有效視窗的 `8%`（`DEFAULT_TOOL_OUTPUT_RATIO = 0.08`）或落盤門檻時，會將完整輸出寫入會話暫存沙盒 `~/.pocket-agent/scratch/<session_id>/outputs/`，僅將頭尾預覽（預設各 `1,500` 字元）與檔案路徑注入 Context，避免單次工具結果撐爆預算。若非敏感輸出包含 `pytest`、`ruff` 或 Python Traceback 失敗訊息，`FailureCapsule` 策略模組（`core/failure_capsule.py`）會額外提煉關鍵失敗摘要（上限 `2,400` 字元）嵌入提示，減少重讀完整日誌的來回成本。
2. **優先清除舊工具輸出 (`compact`)**：
   達門檻時由舊至新將 `function_call_output` 置換為語意佔位符（保留最近 `2` 筆原樣輸出與所有對話原文）。
3. **AI 歷史摘要壓縮 (`HistoryCompactor`)**：
   當清理工具輸出仍不足時，呼叫無工具的單次 LLM 摘要較舊歷史，保留最近 `6` 則訊息（`DEFAULT_COMPACTION_KEEP_MESSAGES = 6`）。串流結束後須再次驗證 `cancel_check`，**嚴禁於使用者取消後提交半截摘要**。
4. **成對邊界防護**：
   無論 `HistoryCompactor.find_safe_split_point` 或降級的滑動視窗，皆嚴密檢查邊界，確保不拆散成對的 `function_call` 與 `function_call_output`。

---

## 3. 檔案讀取去重、雙重邊界防護與編輯復原

為防止單次 `read_file` 或重複讀寫消耗輸入預算，檔案工具層提供三層防護：

- **行數上限 (`DEFAULT_READ_FILE_LINES`)**：未指定範圍時預設讀取最多 `500` 行。
- **字元數硬上限 (`DEFAULT_TOOL_OUTPUT_CHARS`)**：單次讀取嚴格限制為 `12,000` 字元；遇壓縮或單行超長檔案時即時截斷並回傳續讀游標（`char_offset` / `start_line`）提示。
- **同區段重複讀取去重 (`ReadFileDeduplicator`)**：於會話內追蹤已讀取的 `(path, start_line, end_line, char_offset)`；若檔案未遭寫檔、`run_command`、歷史壓縮或 `/rewind` 異動，重複讀取同一區段時僅回傳精簡 stub，避免重複注入相同內容。
- **結構化編輯復原證據 (`[EDIT_RECOVERY]`)**：`replace_file_content` 遇 `[TARGET_NOT_FOUND]` 時，`tools/edit_recovery.py` 會在嚴格運算預算內進行唯讀候選行號與差異比對（不自動模糊改檔），附加結構化 JSON 線索協助模型一次精準修正。

---

## 4. Prompt Lanes、多語言 Repo Map 與小模型配置檔

- **Prompt Lanes ＋ 會話啟動 Git 快照**：`instructions.py` 將系統規範與會話啟動時擷取的一次性唯讀 Git 快照集中於靜態前綴以最大化供應商 Prefix Cache 命中；且擷取前先執行純 Python `.git` 目錄／worktree 檔案預檢，非 Git 目錄完全不啟動 `git` 子行程。
- **串流截斷自動續接**：當模型因輸出上限回傳 `EventIncomplete` 時，主迴圈可依 `system.max_truncated_turns`（預設 `2` 次）自動接續輸出並合併最終回覆。
- **多語言 PageRank Repo Map (`tools/repo_map.py`)**：於 Python 原生 `ast` 骨架萃取基礎上擴充 TS/JS、Go、Rust、Java/Kotlin/C#、C/C++、Ruby、PHP 表驅動簽名萃取，並建立跨檔引用圖執行輕量 PageRank 排序（且先檢查記憶體快取 `_map_cache`，命中即直接回傳不重算）。
- **小模型工具配置檔 (`/tune`)**：`core/tool_profiles.py` 提供 `auto`、`full`、`minimal`、`nano` 配置檔，依模型視窗自動或手動限縮工具數量並停用／縮減 Repo Map、技能索引與 Git 快照開銷。

---

## 5. 相關配置選項 (`config.json`)

使用者可在 `~/.pocket-agent/config.json` 的 `system` 區塊微調上下文預算與工具輪次上限；完整欄位與預設值請參閱 [設定檔規格說明書](../guides/configuration-specification.md)。
