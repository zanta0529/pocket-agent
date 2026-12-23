# CLI 操作與限制說明 (CLI Usage & Limitations)

本文件補充說明 PocketAgent CLI 介面在實際操作時的進階使用細節、邊界行為以及目前的系統限制。

## 附件與路徑解析

- **附加檔案**：可使用 `/file <完整路徑>` 附加一般檔案，路徑支援雙引號包覆。
- **行內引用**：在對話訊息內可使用 `@檔名` 或 `@路徑`。若路徑包含空白，必須加雙引號，例如：`@"D:\my project\說明.txt" 請幫我整理`。
- **剪貼簿快速貼上 (`Alt+V`)**：
  - **實體檔案複製**：支援從 Windows 檔案總管複製檔案後直接以 `Alt+V` 貼上為附件。
  - **記憶體截圖（免存檔）**：支援使用系統快捷鍵（如 Windows `Win+Shift+S`、macOS `Cmd+Ctrl+Shift+4`）截圖後，直接按下 `Alt+V` 自動擷取記憶體點陣圖、轉存為專屬暫存快取並登錄為待送附件，使用者無需手動另存實體檔案。
  - **去重防護**：內建 SHA-256 內容雜湊比對，連續多次貼上相同截圖會自動重用既有暫存檔案，避免產生重複檔案與重複待送項目。
  - **工作區授權豁免**：內部產生的截圖暫存檔自動具備內部信任，不會彈出干擾性的外部工作區權限請求。
- **讀取時機**：系統會對檔案路徑進行正規化與去重，並且**僅在送出訊息時**才會實際讀取內容。工具列上顯示的「待送 (Pending)」僅代表已加入佇列，不代表模型已經讀取。
- **清除行為**：
  - `/clear` 指令只會清除對話歷史，但會**保留**目前待送的附件。
  - 若要清空附件，請使用 `/attachments clear`。
- **目錄支援**：`/add-dir` 可授權額外工作目錄（例如供檔案工具與資料庫路徑檢索驗證），但不會自動遞迴讀取整個目錄內容加入對話；移除額外授權目錄請使用 `/rm-dir [路徑]`（僅自本次會話記憶體清單移除，不刪除磁碟檔案），檢視清單請使用 `/workspace`。

## 會話管理與歷史切換 (Session Management)

- **會話恢復與歷史回放 (`-c` / `--resume` / `/session`)**：
  - **指定與最近恢復**：可使用 `pocket -c <session_id>`（或 `--conversation <session_id>`）載入指定會話，或使用 `pocket --resume` 自動載入最近一次會話。兩者不可同時使用；`-c` 會在認證解鎖後、啟動 MCP 伺服器前預先檢查 Session ID 格式與 HMAC 簽章，無效或查無紀錄時直接報錯並以 exit code `1` 結束（fail-fast）。
  - **離開快速恢復提示**：透過 `/exit`、`/quit`、`Ctrl+D` 或雙擊 `Ctrl+C` 正常結束並實際存檔成功時，終端機最底端會依當前執行模式印出可直接複製的 `<cmd> -c <session_id>` 恢復指令。若為空對話、敏感會話（不落盤）、存檔失敗、`/logout` 登出或 `/update` 觸發自動重啟，則自動略過此提示。
  - **歷史對話回放格式**：`-c <session_id>`、`--resume`、`/session load <id>` 與 `/session` 互動載入皆共用同一套回放格式——保留完整問答脈絡，將附件／圖片（`[附件：...]`、`[圖片 × N]`）、壓縮摘要與 `/code-search` 上下文折疊為精簡標籤，`/goal` 訊息還原為 `/goal <目標>`，工具呼叫則濃縮為單行狀態軌跡，不展開原始工具輸出。
- **全新會話 (`/new`)**：
  - 比照 Antigravity CLI (agy)，`/new` 會結束當前會話並開啟全新對話。
  - **自動保存防護**：若當前對話已有歷史紀錄，系統會在背後自動調用原子性存檔將前次會話寫入 `~/.pocket-agent/sessions/`，防止使用者工作成果遺失。
  - **100% 乾淨上下文**：除了換發全新的 `session_id` 外，會徹底清空 Agent 歷程記憶 (`history`)、待送附件佇列 (`pending_files`)、輸入失敗重試緩衝、Token 累積計數器、指令授權白名單以及生圖／產檔暫存。
  - **與 `/clear` 之差異**：`/clear` 僅清空記憶體中的對話歷史，但保留原有附件、授權狀態與相同的 Session ID；`/new` 則是全方位的會話重置（Fresh Session）。
- **對話重新命名 (`/rename`)**：
  - 用法：`/rename <新標題>` 或直接輸入 `/rename` 觸發互動式提示輸入。
  - 系統會將標題長度正規化（上限 60 字元），並自動更新 HMAC-SHA256 數位簽章後寫入磁碟。
  - 當日後執行 `/session` 叫出互動式光棒選單時，即可直觀看見清晰的會話主題，大幅提升檢索與重新載入歷史對話的效率。
- **手動清理歷史對話 (`/prune` / `/session prune`)**：
  - `sessions/` 預設**永久保留**，不會納入啟動自動 Housekeeping，避免誤刪歷史對話資產。
  - 用法：
    - `/prune`：開啟互動式選單，選擇「清理超過 30 天之歷史對話」或「僅保留最近 20 筆歷史對話」。
    - `/prune <天數>`：清理最後更新時間超過指定天數的歷史對話（例如 `/prune 60`）。
    - `/prune --keep <筆數>`：依時間由新到舊僅保留最近 N 筆歷史對話（例如 `/prune --keep 15`）。
  - **安全防護**：永遠排除目前進行中的對話；刪除前必先顯示預估釋放空間與前 5 筆摘要，須經明確選擇「確認刪除」後才執行刪除。
- **回合回溯、分支與靜態分享 (`/rewind` / `/fork` / `/share`)**：
  - `/rewind`：支援互動式挑選回溯輪次並選擇還原「程式碼異動」、「對話歷史」或「兩者皆還原」（透過會話內 `TurnSnapshot` 追蹤，還原後同步清除 `read_file` 去重快取）。
  - `/fork [新標題]`：將目前對話深拷貝為獨立新分支（換發新 Session ID 並保存），原會話紀錄完整保留不受影響；敏感會話禁止分叉。
  - `/share [輸出路徑] [--json] [--no-redact]`：匯出離線靜態 HTML 頁面（無任何 `<script>` 標籤且內建嚴格 `Content-Security-Policy: default-src 'none'`）或確定性 JSON；預設自動去敏（可用 `--no-redact` 關閉），敏感會話禁止匯出。

## 非互動無頭執行 (`pocket run`)

- **指令語法**：`pocket run [PROMPT] [--system TEXT] [--json] [--json-schema PATH_OR_JSON] [--accept-edits] [--profile auto|full|minimal|nano] [--model MODEL] [-v|--verbose]`
- **輸入來源**：支援位置參數 `PROMPT`、管線 `stdin` 或兩者組合（`<stdin>` 超過 `100,000` 字元時自動截斷並於 `stderr` 警告）；兩者皆空時以結束碼 `1` 失敗退出。
- **結構化輸出驗證 (`--json-schema`)**：使用內建純 Python 零依賴驗證器檢查模型回覆，若格式不符將自動要求模型修正重試（預設最多重試 `2` 次）；通過後於 `stdout` 輸出純淨 JSON（搭配 `--json` 則包裝完整執行報告 `ok`、`exit_code`、`data`、`total_tokens`）。
- **即時進度與 MCP 啟動逾時**：互動終端機執行（`stderr.isatty()`）或指定 `-v`／`--verbose` 時，會於 `stderr` 即時輸出 `[headless]` 階段進度與安全白名單工具參數摘要（絕不污染 `stdout`）；MCP 啟動具備 `30` 秒逾時保護（逾時後警告並繼續執行），`--profile nano` 則直接略過 MCP 啟動。
- **結束碼契約**：`0` 表示成功；`1` 表示執行例外、參數錯誤或 Schema 驗證失敗；`2`（`HEADLESS_EXIT_APPROVAL_REQUIRED`）表示觸發非互動確認閘門而被安全攔截；`130`（`HEADLESS_EXIT_INTERRUPTED`）表示遭使用者 `Ctrl+C`（`SIGINT`）中斷（支援兩段式優雅收尾／強制退出）。

## 子代理與平行路由 (Subagent Routing)

- **動態捷徑攔截（前景單一）**：當您使用 `/<子代理名稱>`（例如 `/researcher 查資料`）或 `/subagent researcher 查資料` 時，系統會在 CLI 層級直接攔截指令，並直接在**前景**啟動子代理（阻塞本輪直到完成），而**不會讓主代理參與派發推論**。這能節省大量 Token，但這也意味著子代理**不知道**主對話歷史。
- **管線平行路由 (`/parallel`)**：
  - 用法：`/parallel researcher:任務A | coder:任務B`
  - 由於 CLI 原生解析機制的限制，請特別注意**必須使用直立的管線符號 `|`** 作為不同代理間的分隔，且各代理後方必須緊接冒號 `:` 加上任務內容。
  - **自動彙整 (Map-Reduce)**：本指令具備自動彙整功能。系統會在多個子代理各自完成任務後，於背景自動啟動一個輕量的「彙整者代理 (Summarizer)」，為您總結成一份清晰的最終報告，且完全不污染主代理的上下文記憶。
  - 提示：若您覺得符號難以記憶，也可以直接在對話框用自然語言向主代理說：「請派兩個子代理分別幫我做A與B並彙整」，主代理也會自行判斷並使用內建的平行工具完成相同的行為。
- **非阻塞背景子代理 (`/bg` 與 `/jobs`)**：
  - **派發背景任務**：輸入 `/bg <name> <任務>`（例如 `/bg researcher 整理 2026 資安趨勢`）即可在背景啟動**唯讀**子代理，終端機立即返回輸入提示符，您可繼續與主代理對話。
  - **管理與取回指令**：
    - `/jobs`（或 `/jobs list`）：預設僅列出執行中與尚未取回的活躍背景工作（含任務摘要）；若皆已取回則顯示歸檔計數摘要。
    - `/jobs all`：列出包含已取回歸檔在內的完整歷史紀錄（記憶體上限保留最近 20 筆已結束紀錄，執行 `/new` 時會自動清除舊會話的已結束紀錄）。
    - `/jobs show [id]`：僅在終端機預覽該工作報告（省略 `id` 時開啟互動光棒選單），**不寫入主對話歷史**也不消耗主代理 Token。
    - `/jobs collect [id|all]`：將指定（或透過互動選單挑選，或以 `all` 一次全部）已完成報告**注入主對話歷史 (`history`)**，同步合併 `/activity` 與敏感旗標，並自動收合底部「待取回」狀態列（無須再手動 `clear`），之後即可直接請主代理接續撰寫、分析或存檔。
    - `/jobs cancel <id|all>`：取消指定或全部執行中的背景工作。
    - `/jobs clear`：手動清除所有已結束（已完成／失敗／已取消）的背景紀錄，不影響執行中的背景工作。
  - **即時狀態可視化**：有背景任務執行或待取回時，底部狀態列會自動展開第二行顯示即時進度（Spinner、`job_id`、當前工具與經過秒數），完成時會顯示非侵入式提示，且主代理回覆頁尾會附帶背景計數徽章。
  - **唯讀與並發限制**：背景模式同時上限為 3 個工作，且僅限唯讀免確認工具（排除檔案寫入、Shell、`ask_question` 與 `browser`／`win_rdp` 等有狀態 MCP 工具），純寫入型子代理無法於背景啟動。

> 💡 **為何區分 `/jobs show` 與 `/jobs collect`？** 因主對話每輪會重送完整歷史：只想自己預覽（對後續主對話 0 Token 負擔）用 `/jobs show`，看完不需接手可用 `/jobs clear`；要讓主代理下一輪接手再用 `/jobs collect`。

### 四種子代理模式快速對照

| 執行模式          | 觸發方式                               | 是否阻塞前景 | 成果進入主代理方式                                    | 適用情境                                    |
| :---------------- | :------------------------------------- | :----------- | :---------------------------------------------------- | :------------------------------------------ |
| **前景單一**      | `run_subagent` / `/<name>`             | 阻塞本輪     | 完成後**自動注入**                                    | 單一明確任務、需立即接續處理或存檔          |
| **前景平行**      | `run_subagents_parallel` / `/parallel` | 阻塞本輪     | 完成後**自動注入／彙整**                              | 同時拆解多項子任務並馬上要整合結論          |
| **背景 LLM 控制** | `start_background_subagent`            | **非阻塞**   | 主代理呼叫 `check_background_subagent` 時**顯式拉取** | 由主代理自主派發背景研究，同時繼續前景對話  |
| **背景 CLI 控制** | `/bg <name> <task>`                    | **非阻塞**   | `/jobs show` 預覽；`/jobs collect` **顯式注入**       | 零派發 Token 在背景跑研究，需要時再匯入對話 |

> 完整架構、權限不變量與 `post_actions` 接手差異，請詳閱：[三層式路由、分層配置與子代理機制](../architecture/routing-and-subagents.md)。

## 會話內背景排程 (`/schedule`)

- **生命週期定位**：`/schedule` 僅於**目前 CLI 開啟期間**有效，關閉或 `/exit` 時自動收斂停止；不提供跨重啟或離線常駐 Daemon。
- **兩種觸發語法**：
  - **零 Token 結構化指令**：`/schedule in <時間> [--bg <子代理>] <內容>`（例如 `5m`、`1h30m`）與 `/schedule every "<5欄位Cron>" [--bg <子代理>] [--max <次數>] [--exact] <內容>`。
  - **自然語言轉交主代理**：直接輸入 `/schedule <自然語言描述>`（例如 `/schedule 每 10 分鐘派 verifier 檢查 CI`），由主代理自動呼叫 `schedule_task`／`manage_schedule` 工具建立。
- **兩種執行模式與安全邊界**：
  - **純提醒 (`notify`)**：預設模式，**0 Token**，時間到直接於終端機印出非侵入式提醒。
  - **背景唯讀子代理 (`--bg <subagent>`)**：到期時委派 `BackgroundSubagentManager` 執行唯讀研究或巡檢（沿用唯讀工具白名單與 `on_confirm=None`，且若前一次工作仍在執行中會自動略過本次觸發以防重疊）。
- **防護上限與 `/new` 切換**：單次計時限 `5` 秒至 `7` 天、Cron 預設最多執行 `10` 次（硬上限 `100` 次）、同時最多 `5` 個活躍／暫停排程。執行 `/new` 開新會話時若仍有進行中排程，系統會主動提示讓您選擇「保留繼續」或「全部停止」。

### `/schedule in <時間>` 語法詳解

```text
/schedule in <duration> [--bg <subagent>] <prompt>
  - <duration>: 時間長度，支援單位（s、m、h、d，如 30s、2m、1h30m）
  - [--bg <subagent>]: 選填，使用背景唯讀子代理而非純提醒
  - <prompt>: 要在指定時間後顯示的訊息或任務描述

範例：
  /schedule in 5m 檢查我的郵件
  /schedule in 1h --bg researcher 檢查專案狀態
```

### `/schedule every "<cron>"` 語法詳解

```text
/schedule every "<5欄位Cron>" [--bg <subagent>] [--max <次數>] [--exact] <prompt>
  - <cron>: 標準 5 欄位 Cron 表達式（分 時 日 月 週，如 "*/10 * * * *"）
  - [--bg <subagent>]: 選填，使用背景唯讀子代理
  - [--max <次數>]: 選填，最大執行次數（預設 10，上限 100）
  - [--exact]: 選填，關閉隨機抖動，準點觸發
  - <prompt>: 要週期性執行的任務描述

範例：
  /schedule every "*/10 * * * *" 每 10 分鐘檢查一次 CI
  /schedule every "0 9 * * 1-5" --bg verifier 每週一至五上午 9 點執行專案檢查
  /schedule every "0 0 * * *" --max 3 --exact 每天午夜準點執行 3 次
```

## 長期目標指令 (`/goal`)

- **用法**：`/goal <長期目標描述>`（未提供參數時會報錯並保留待送附件；支援搭配 `/file`、`Alt+V` 待送附件與行內 `@路徑` 引用）。
- **運作方式**：屬於**提示詞結構化包裝（Prompt Wrapper）**，不修改核心代理迴圈架構；會在目標前注入步驟拆解、自主排錯、沙盒筆記防遺忘、嚴守安全規範與固定收尾彙整等作業紀律。
- **顯示、標題與歷史回放**：送出當下畫面顯示為精簡的 `/goal <目標>`；若為新對話首句，自動會話標題亦會擷取 `/goal <實際目標>`（上限 40 字元），歷史回放（`-c`／`--resume`／`/session load`）同樣還原為 `/goal <目標>`，不暴露內部系統前綴。
- **執行邊界與限制**：仍為**前景單輪對話**，受 `system.max_tool_rounds`（單模型預設 `20` 輪；Auto-Route 模式下為 Planner `25` 輪／Executor `50` 輪與最多 `3` 次內部 Re-plan）、安全確認閘道（`on_confirm`、MCP Default-Deny；未隔離本機禁止自動執行測試，已啟用 `win-low-il`／`docker` 隔離沙盒且經確認閘門核准時可執行唯讀測試與靜態檢查）與防發散保護（`DivergenceGuard`、連續 2 輪工具全錯強制收斂）約束。一般工作區檔案在預設 `auto` 模式下可直接連續編輯（亦可用 `Shift+Tab` 或 `/edit-policy` 即時切換 `auto`／`ask`／`strict`）；若需背景非同步執行或定時巡檢，請改用 `/bg` 或 `/schedule`。

## 程式碼檢索與上下文注入 (Code Search)

- **隱式記憶寫入**：使用 `/code-search <關鍵字>` (或 `/cs`) 檢索出的程式碼片段，會直接以背景假訊息的方式寫入對話歷史 (`agent.history`) 中。這意味著檢索結果會成為對話的長期記憶，並佔用當次會話的 Context Token。
- **本地執行無請求**：該指令的檢索過程與上下文注入完全在本機端 (SQLite FTS5) 瞬間完成，不會觸發對大語言模型的 API 請求。您可以連續執行多次 `/cs` 來收集多份不同檔案的片段，最後再統一對 AI 提問。

## 影像生成與模型限制

- **圖像生成**：`/image <描述>` 支援利用待送佇列中的附加檔案作為「參考圖」進行圖生圖 (Image-to-Image)。
- **提供者限制**：目前僅 `openai` 後端支援影像生成指令。
- **狀態管理與持久化**：透過 `/model` 切換單一模型或 **Auto-Route（Planner／Executor 雙模型自動路由）**，以及透過 `/reasoning` 調整推理強度後，系統會即時套用並**自動持久化寫入 `~/.pocket-agent/config.json`**（同步維護 `active_provider`、`active_model`、`system.reasoning_effort` 與 `auto_route`），重啟程式後自動沿用。從 Auto-Route 切回單一模型時，仍會保留各供應商已設定的 Auto-Route Profile 供日後一鍵切回。

## 失敗、取消與交易限制 (核心限制)

- **自動還原**：當聊天或生圖過程中拋出例外錯誤時，系統會自動保留附件，並將原先的輸入文字預填回對話框供您修改，**不會自動重送**。
- **無交易回滾 (No Transaction Rollback)**：若執行中斷，本輪操作可能已經寫入了對話歷史或執行了部分外部工具 (Tools)。重送前請務必自行檢查執行結果。系統不提供核心交易回滾或 exactly-once 的執行保證。
- **狀態判定**：若核心引擎將錯誤包裝並轉為正常回覆，CLI 仍會將其視為成功並消耗本次附件。請勿僅依賴回覆的文字內容來猜測工具是否真正執行成功。
- **Shell 指令輸出與截斷**：當執行長時間運行或輸出龐大的 Shell 指令時，系統會對輸出進行動態分塊 (Chunking) 以保護記憶體，超過限制的部分將被截斷，並強制終止子進程。
- **中斷與取消行為**：
  - 輸入文字時按下 `Ctrl+C` 會清空當前輸入框文字，但不會清除待送附件。
  - 前景任務執行期間按下 `Ctrl+C` 會透過 `CancellationScope`（`src/pocket_agent/core/cancellation.py`）與 `drain()` 協作取消前景主代理／前景子代理；但**不會誤殺背景 `/bg` 或 `start_background_subagent` 工作**（背景工作運行於獨立 `CancellationScope`，須以 `/jobs cancel` 取消，或於 `/exit` 退出時自動收斂）。因不具交易回滾，中斷後仍請檢視既有歷史與外部工具狀態。

## 終端機渲染 (Terminal Rendering)

- **狀態顯示**：即使在無色彩輸出 (No-Color) 模式下，系統仍會提供文字狀態提示。
- **相容性**：在 Windows Terminal 的深色/淺色主題切換、多行文字貼上，以及終端機視窗極窄的情況下，排版可能不如預期，需由使用者人工檢視與適應。多行貼上時建議先將文字保留於外部編輯器中再貼入。

## 工作區沙盒與暫存生命週期 (Workspace Storage & Housekeeping)

- **專案目錄零污染 (Zero Project Pollution)**：
  借鑑 Claude Code 架構，執行期產生的所有暫存檔（Spillover 巨量日誌、筆記與剪貼簿截圖快取）集中隔離於全域 `~/.pocket-agent/scratch/<session_id>/`，系統執行日誌（`agent_YYYY-MM-DD.log`）集中於 `~/.pocket-agent/logs/`；而工作區專屬長期記憶（`memory.json`）與舊版清理路徑則位於 `~/.pocket-agent/workspaces/<workspace-slug>/`（`<workspace-slug>` 依工作區絕對路徑標準化轉換生成）。專案目錄內絕不自動建立任何 `.agents/logs` 或 `.agents/scratch` 暫存資料夾。
- **管家維護機制 (Housekeeping)**：
  - **自動清理**：預設每 24 小時於啟動時自動檢查並淘汰超過 TTL（預設 7 天）或超出容量上限（預設 50 MB / 100 檔）的暫存日誌與過期截圖。
  - **手動清理**：可隨時於 CLI 輸入 `/clean` 指令，系統將對全域 `~/.pocket-agent/logs/`、`~/.pocket-agent/scratch/`（含舊版 `workspaces/`）進行批次巡檢與空間釋放。

## 執行邊界與安全隔離對照 (Execution & Isolation Boundaries)

為了避免將「指令確認」、「行程清理」與「完整 OS 沙盒」混為一談，下表明確區分各類工具的實際執行位置與技術邊界：

| 工具／執行模式                                 | 使用者批准了什麼                                                           | 實際在哪裡執行                                                          | 技術上限制了什麼（與未限制什麼）                                                                                                              |
| :--------------------------------------------- | :------------------------------------------------------------------------- | :---------------------------------------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------- |
| **原生檔案工具 (`fs`)**                        | 依 `edit_policy`（`auto`／`ask`／`strict`）、結構性風險邊界（CWD 外／隱藏設定目錄／代理控制檔）與 `untrusted_epoch` 放行讀寫 | **本機主行程**（Python 直接 I/O）                                       | 限制工作區邊界、敏感路徑黑名單與編碼／大小上限；**不受 `system.use_sandbox`（`win-low-il`／`docker`／`wsl`）隔離**，因此啟用唯讀沙盒後修改程式碼**無須關閉沙盒**。 |
| **Shell (`run_command`)**                    | 單次指令、實際工作目錄及執行模式／權限／網路模式皆納入確認提示；仍受命令權限規則與硬底線限制 | `none` 為本機未隔離子行程；`win-low-il` 為 Windows Low-IL 核心唯讀沙盒；`wsl` 為非安全隔離的相容執行方式；`docker` 每次指令建立短生命週期容器 | `win-low-il` 免管理員阻擋寫入工作區、`~/.pocket-agent`、使用者設定與 HKCU（僅隔離暫存區可寫並自動重導向 `TEMP`／`pytest`／`ruff`／`mypy`／`npm`／`XDG` 快取），疊加 Job Object 資源／UI 隔離，但不防讀取與宿主網路；修改工作區或 `.git/` 的指令（如 `git commit`、`pip install`、`ruff format .`）會被核心唯讀阻擋，建議改由使用者於終端機手動執行。Docker 模式掛載目前工作目錄，根檔案系統唯讀、預設工作區唯讀、網路停用，並限制 capabilities、程序數、記憶體、CPU 與 `/tmp`。模式不可用或設定無效時拒絕執行，不退回本機。 |
| **內建／外部 MCP 伺服器**                      | Default-Deny 逐次確認（僅 `safe_read_tools` 免確認；寫入／高風險強制確認） | 本機 Stdio 子行程或遠端 HTTP／SSE 端點                                  | 受各伺服器自身策略約束（如唯讀 SQL Guard、`GITHUB_ALLOWED_REPOS`、URL 守衛、記憶機密攔截）；**不受 `system.use_sandbox` 隔離**。              |
| **唯讀子代理（前景 `/<name>` vs 背景 `/bg`）** | 前景共用確認橋接；背景模式**嚴格唯讀免確認**（`on_confirm=None`）          | 主程序獨立 `Agent` 會話（獨立 `CancellationScope`）                     | 上下文隔離、禁止無限遞迴再開子代理；背景模式自動排除寫入、Shell 與非 `safe_read_tools` 工具，**仍與主程序共用本機檔案系統檢視權限**。         |

Docker Shell 容器僅掛載所選工作目錄，因此該目錄中的檔案（包括其中的 `.env` 或其他秘密）仍可被命令讀取；唯讀只限制修改，不代表內容保密。此設定亦不隔離 PocketAgent 主行程中的 `fs` 工具或 MCP 伺服器。`bridge` 網路會允許容器網路流量；工具確認、資源上限與輸出截斷不能取代此隔離邊界。Docker 容器不是 VM；此方案仍信任 Docker Engine 與宿主核心，不適合作為對抗容器逃逸或惡意宿主管理員的安全邊界。

> **沙盒狀態可視化與受污染世代確認**：啟動歡迎畫面會顯示目前啟用的沙盒模式，底部狀態列亦會即時顯示對應徽章：`SB: NONE`（未隔離）、`SB: LOW-IL`（Windows 核心唯讀沙盒）、`SB: LOW-IL!`（非 Windows 主機誤設 `win-low-il`，執行時 fail-closed 拒絕）、`SB: DOCKER`、`SB: WSL`（非隔離相容模式）與 `SB: ERR`（無效模式設定）。在已啟用 `win-low-il`／`docker` 隔離沙盒且非 `CAUTION`、工作區內、不含 Shell 元字元的前提下，受污染會話的確認面板支援以 `a` 放行當前 `untrusted_epoch` 同類指令（不寫入永久白名單，亦不放寬檔案編輯世代確認），並於本世代確認後自動放行命中 `permissions.json` `allow` 的指令；一旦讀入新外部內容即立即失效。
>
> 若需了解 MCP 伺服器的專屬安全策略與參數注入機制，請參閱：[MCP 伺服器掛載與注入機制](../architecture/mcp-architecture.md)。

## 其他常用斜線指令補充

- **`/activity`（別名 `/changes`）**：列出本次會話由 `SessionActivityTracker` 追蹤的檔案異動清單（新增 `+`／修改 `~`／刪除 `-`）與上網查詢完整網址、成功／失敗狀態及查詢次數；`/clear`、`/new` 與 `/session load` 會同步重置或依歷史紀錄重建。
- **`/compact`**：當對話歷史達 6 則以上時執行高密度摘要壓縮（訊息數 `< 8` 保留最近 2 則，否則保留 4 則），自動維護成對工具呼叫並於壓縮後回報釋放的估算 Token 數；不接受任何參數。
- **`/mcp`（別名 `/tools`）**：無參數時依終端機寬度動態排欄顯示已連線服務與工具清單，以及待命（Lazy）與已停用服務；支援 `/mcp <server>` 查看該服務工具詳情、`/mcp enable|on <server>`、`/mcp disable|off <server>`、`/mcp toggle` 免重啟熱切換，以及 `/mcp sqlite <db_path>` 零 Token 切換 SQLite 資料庫（拒絕 UNC／網路路徑，工作區外須確認）。
- **`/undo [path]`**：無參數時以互動選單檢視 AI 修改前備份的 unified diff 並確認還原（支援指定路徑直接還原）。還原成功後會將該路徑自 `latest_backup_map.json` 移除（屬單次還原，不會為還原動作再建新備份）。
- **`/update`**：檢查並預載 GitHub 最新發佈更新，僅支援 Windows Modern Portable 打包版（原始碼開發模式會顯示不支援提示）；下載就緒後會自動儲存當前對話並結束程序以觸發重啟套用，無須手動執行 `/exit`。
- **其他設定、查詢與離開指令**：
  - `/config [set <key> <value>]`：互動式編輯全域設定或直接設定鍵值（機密欄位顯示時遮罩處理）。
  - `/permissions`（別名 `/perm`）：檢視與管理統一權限規則檔 `permissions.json`（支援 `mcp(server/tool)`、`mcp(server/*)` 與 `shell(prefix *)` 之 `allow`／`ask`／`deny` 規則，優先序為 `Deny > 硬底線 > Ask > Allow > Default`）。
  - `/edit-policy [auto|ask|strict]`（別名 `/edit`）：即時切換並持久化檔案編輯確認策略（預設 `auto` 自動放行 CWD 內一般檔案，`ask` 逐次確認，`strict` 永遠逐次確認且不提供會話記憶）。
  - `/skills [name]` 與 `/learn`：列出／檢視工作區、全域與內建技能，或從近期對話萃取並儲存為 `SKILL.md`（可直接使用 `/<技能名>` 觸發）。
  - `/pr [參數]`、`/ci [參數]`、`/issue [參數]`：內建於 `commands/` 的英文 GitHub 指令巨集（支援 Lazy `github` MCP 自動啟用、無長期記憶時自動推斷儲存庫，並相容 Auto-Route）；亦可於 `~/.pocket-agent/commands/*.md` 或 `.agents/commands/*.md` 新增或覆寫自訂巨集。
  - `/agents`：列出所有已註冊子代理的描述、指定模型、工具權限與最大輪次。
  - `/usage`（別名 `/quota`）：顯示累計 Token、上下文視窗水位、Auto-Route 狀態與供應商配額（若支援）。
  - `/reasoning`（別名 `/effort`）：調整推理強度（`auto`／`high`／`medium`／`low`／`none`），Auto-Route 模式下支援分別指定 `planner` 或 `executor`。
  - `/tune [auto|full|minimal|nano]`：切換並持久化工具表面與上下文精簡配置檔（`nano` 僅保留 6 個核心工作區工具並停用 MCP、Repo Map、技能索引與 Git 快照，專為小視窗或本機模型最佳化）。
  - `/help`、`/logout`、`/quit`（別名 `/exit`）：顯示目前註冊之指令與快捷鍵說明、清除本機認證並退出，或正常存檔離開。
