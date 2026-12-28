# PocketAgent 專案特定開發指南

本文件依版本庫現況整理開發與驗證準則，非完整安全稽核結論；變更技術棧前須重新確認。

## 1. 專案定位與技術棧

- PocketAgent 是本機 Python 3.14 AI 代理 CLI 應用（Click ＋ Rich／prompt_toolkit ＋ asyncio），支援 Windows、macOS、Linux。
- 模型供應商透過 `EngineFactory` 與統一轉接介面支援多軌 LLM（詳見 [llm-adapter-architecture.md](architecture/llm-adapter-architecture.md)）。
- 認證採 OpenAI／Google Gemini OAuth PKCE 與 GitHub Copilot OAuth Device Flow，敏感憑證優先存於 OS `keyring`，不支援時改用主密碼保護之 JWE 加密庫（`encrypted_provider`），**嚴禁明碼降級**。
- MCP 工具整合詳見 [mcp-architecture.md](architecture/mcp-architecture.md)；文件產出（`doc.py`）使用 python-docx／python-pptx／ReportLab，二進位讀取（`document.py`）支援 `.pdf`（`pymupdf4llm` 優先、失敗降級 `pypdf`）、`.docx`、`.pptx`。
- 會話以 HMAC-SHA256 簽章 JSON 存於 `~/.pocket-agent/sessions/*.json`，系統設定為 `config.json`／`.env`，外部 MCP 設定為 `mcp_config.yaml`。
- 核心本機索引與快取（統一工作區 FTS5 Trigram 索引、Skill 檢索、Repo Map AST 快取）一律使用標準庫 `sqlite3`，禁止在核心引入第三方資料庫或 ORM（`pymysql`／`pymssql`／`pymongo` 限 `mcp_servers/` 資料庫伺服器、`dnspython` 限 `mcp_servers/netdiag/` 與 `pymongo` SRV 解析）。

## 2. 目錄與責任邊界

| 路徑                           | 用途與修改原則                                                                                                                                                                              |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `src/pocket_agent/main.py`     | 啟動入口、`--internal-mcp-server` 轉發與 Click 命令；保留 Windows asyncio 相容處理。                                                                                                        |
| `src/pocket_agent/core/`       | 核心業務邏輯：`Agent` Facade、單階段對話迴圈（`turn_loop`）、工具目錄與確認閘門（`tool_catalog`）、編輯策略與污染狀態（`security_state`）、Auto-Route 雙模型路由（`routing`）、會話內背景排程（`scheduler`）、工具派發（`tool_registry`）、上下文／壓縮／落盤、會話、取消橋接與子代理（`subagents`）。 |
| `src/pocket_agent/engines/`    | LLM 引擎轉接器與 `EngineFactory`；協定差異保留於對應子類別。                                                                                                                                |
| `src/pocket_agent/frontend/`   | CLI 介面策略（`cli/` 渲染、輸入、確認、狀態與斜線指令）；僅負責互動與渲染，不放置業務規則。                                                                                                 |
| `src/pocket_agent/system/`     | 基礎設施：常數（`constants`）、日誌（`logging_setup`）、多語系（`i18n`／`locales/`）、認證、供應商策略（`providers/`）、路徑、設定、權限、環境清理（`env_guard`）、行程圍堵（`process_containment`）、Windows 核心唯讀沙盒（`win_low_il`）、`housekeeping`、更新與系統指令。 |
| `src/pocket_agent/extensions/` | 擴充功能：MCP 生命週期、Lazy 熱掛載與憑證安全落盤（`mcp`／`mcp_secrets`）、漸進式技能（`skills`）、鉤子（`hooks`）與外掛（`plugins`）。                                                     |
| `src/pocket_agent/tools/`      | 內建工具：`shell`、`fs`（含 `fs_security`、`fs_backup`、`fs_search`）、統一工作區 FTS5 索引引擎（`search_index`，供 `fs` 與 `rag` 共用）、`web`、`image`、`doc`、`document`、`rag`、`repo_map`。                                          |
| `mcp_servers/`                 | 本地 Stdio MCP 薄入口（`<name>_mcp.py`）、領域子套件與共用基礎設施（`_shared/`）；獨立啟動時須確保 `_shared` 在 `sys.path`。                                                                |
| `subagents/`                   | 隨附唯讀／專職子代理定義檔（`.md`，詳見 [routing-and-subagents.md](architecture/routing-and-subagents.md)）。                                                                               |
| `commands/`                    | 隨附內建斜線指令巨集（`.md`，如 `/pr`、`/ci`、`/issue`，須同步納入 `build_portable.py` 與 `updater.py` 打包清單；詳見 [routing-and-subagents.md](architecture/routing-and-subagents.md)）。 |
| `build_scripts/`、`scripts/`   | 可攜版打包腳本（`build_portable.py`）、依賴檢查工具（`check_imports.py`）與離線效能基準腳本（`benchmark_baseline.py`）。                                                                                                   |

_`.agents/skills/` 為開發代理技能，`tests/` 為回歸測試，`docs/` 為規範與架構文件。_

## 3. 核心開發準則：精簡修改、設計模式與多語系

> （**最高優先**）所有功能開發、缺陷修復與重構皆須同時遵循 **精簡修改（`minimal-change`）**、**設計模式解耦（Design Patterns）** 與 **多語系規範（i18n）** 三大準則，跨全專案所有套件與模組維持低維護成本、低耦合度與一致的國際化邊界。

### 3.1 精簡修改（`minimal-change`）

即使未安裝同名開發技能，亦須遵循下列精簡修改（YAGNI）精神：

- **衡量維護成本，而非行數**：以最低長期維護成本滿足已確認需求，評估重點是新增的行為、依賴與維護負擔而非程式碼行數。為求完整與清晰，多更新一個呼叫端、保留易讀寫法或補上回歸測試，優於留下半套修補、難讀單行程式或將複雜度推給每個呼叫端。
- **決策優先順序（由簡至繁）**：依序評估「無需改碼即滿足需求 → 複用專案既有實作 → 採用標準庫或平台能力 → 複用已安裝依賴 → 撰寫最小且清晰的新程式碼」。輕量結構驗證與多語法掃描優先以標準庫實作（確保通過 `scripts/check_imports.py`）；新增依賴、抽象層、Feature Flag 或資料遷移須有立即需求與明確依據。
- **先盤點影響並驗證契約**：變更、更名或刪除介面／行為前，先追查呼叫端、公開匯出、設定與測試，確認既有元件真正符合契約而非僅看名稱；不複製貼上共用邏輯。重構內部實作或私有符號（`_` 前綴）時，不為迎合過時白箱測試在主程式保留無用相容層或死碼，應同步更新受影響測試。
- **守住必要護欄與驗證誠信**：精簡修改不得刪減權限檢查、確認閘門、信任邊界驗證、資料保護、既有相容性或使用者既有修改；修復缺陷或非 trivial 邏輯須保留或新增能重現舊問題的回歸測試。未實際執行的命令不可充當驗證證據，應交付明確手動步驟。
- **可追蹤的延後折衷（`shortcut:`）**：僅於刻意延後且值得追蹤的限制處，留下 `shortcut: <目前限制>; <重訪條件與升級路徑>` 註解（逗號或分號分隔）；無法安全滿足當前需求的方案屬於阻礙而非 `shortcut`，須回報並釐清範圍。

### 3.2 設計模式與模組解耦（Design Patterns）

**跨全專案所有套件與模組**以「依賴抽象、封裝差異、共用流程集中維護」為目標，降低模組耦合度與分支複雜度（新增 LLM Provider 檢查清單見 [llm-adapter-architecture.md](architecture/llm-adapter-architecture.md#新增-llm-provider-開發規範檢查清單)）：

- **導入門檻與反過度設計**：僅於出現多變體且預期擴充（約 2～3 種以上）、共用防禦骨架、複雜狀態流轉或派發分支膨脹時導入模式；單一職責模組不硬造抽象基底，既有大型模組隨需求漸進拆出協作者。
- **輕量替代與延伸模式選型**：無狀態變體優先以表驅動（`dict[str, Callable]`，如 `document.py`）實作輕量 Strategy；除下方既有契約外，亦可依問題本質選用 **State**（狀態機）、**Chain of Responsibility**（多層回退／攔截）、**Pipeline**（階段處理）、**Observer**（事件通知）、**Facade**（簡化子系統入口）、**Composite**（巢狀組合）或 **Decorator**（橫切包裝）。
- **既有核心架構契約（下列既有模組須維持，非唯一適用範圍）**：
  - **Adapter**：引擎層統一為 `stream_chat` 契約（協定輔助保留於對應基底，不污染 `BaseEngine`）；核心工具派發、取消收尾（`on_cancel`）、敏感判定與調研上限集中於 `core/tool_registry.py`，禁止在對話迴圈（`core/turn_loop.py`／`Agent._run_loop`）散落硬編碼工具分類 `if/elif`。
  - **Strategy**：供應商優先繼承 `OpenAICompatibleProvider` 並使用 `PROVIDER_*` 常數；對話執行（`TurnExecutionStrategy`）與排程觸發（`ScheduleExecutionStrategy`）以策略封裝差異；`CliFrontend` 僅處理互動與渲染，共同業務流程與規則集中於核心層，MCP 動態參數註冊於 `CONN_PARAM_SPECS`；前端僅查詢能力旗標（如 `supports_image_generation`），不得硬編碼 provider 或繞過 `Agent` 公開介面（如 `Agent.spawn_background_task()`）。
  - **Factory**：`EngineFactory` 顯式依 `provider` 建置引擎，避免依賴 URL 推論後備。
  - **Command**：斜線指令透過 `CliCommandRegistry` 註冊獨立 `CliCommand`（參數補全透過 `ArgCompleterRegistry`），禁止單一巨型路由器。
  - **Template Method**：多實作共用固定流程骨架與防禦邏輯、僅差少數鉤子或屬性時使用（如 `MarkdownRegistry`、`OpenAICompatibleProvider`、`StandardChatCompletionsEngine`、`mcp_servers/_shared/db_base.py` 的網路資料庫唯讀執行與連線參數解析骨架），禁止複製貼上共用流程；無共用骨架時優先組合（如 Strategy）。共用網路資料庫骨架之呼叫端須傳入字串字面值語系鍵（滿足 `test_i18n.py` AST 檢查）與模組層級 `tty_prompt_*` 函式（維持測試既有 `patch` 目標相容）。
  - **狀態同步**：權限或狀態異動透過 `Agent._instructions()` 動態注入。
  - **MCP 模組化與命名空間**：複雜 MCP 伺服器採「`_shared/` ＋ `<domain>/` ＋ `<name>_mcp.py`」搭配 `create_mcp_server`；所有 MCP 工具強制冠上 `mcp__{normalized_server}__{tool}`（由 `extensions/mcp.py` 統一正規化與剝除），Lazy 伺服器透過 `activate_mcp_server` 按需熱掛載，`allowed_tools` 採嚴格完整名稱比對，`/mcp` 顯示精簡原名並依終端寬度動態排欄。
  - **隨附 MCP 工具設計契約**：工具 docstring 控制於 **1～3 句高資訊密度**（聚焦參數格式、枚舉、探索順序與容量上限，**禁寫死一刀切 `Do NOT retry`**）；連線／驅動錯誤先經遮罩再以表驅動附加雙語 i18n 排障建議，並**必保 `[CONN_AUTH]`／`[ERROR]` 前綴**；資料查詢工具預設精簡格式省 Token，按需以選填 `output_format` 支援結構化輸出（全格式嚴守 `max_chars` 與敏感遮罩，詳見 [mcp-architecture.md](architecture/mcp-architecture.md)）。
- **架構分層守衛（`test_architecture_layering.py`）**：底層模組**禁止**反向匯入高層——非 `frontend/` 禁匯入 `frontend`、`system` 禁跨業務層、`tools` 禁跨 `engines`/`extensions`；確有跨層需求須登記於 `ALLOWED_EXCEPTIONS` 並附理由，且**不可**遺留過期例外。

### 3.3 多語系開發規範（i18n）

- **語系檔與對稱檢查**：主程式可見文字維護於 `src/pocket_agent/locales/<locale>/**/*.json`（透過 `pocket_agent.system.i18n.t(key, **kwargs)` 讀取），各隨附 MCP 伺服器可見文字則維護於自身套件的 `mcp_servers/<domain>/locales/<locale>.json`（透過 `mcp_servers._shared.t(key, **kwargs)` 讀取）；**嚴禁寫死顯示文字或冗餘 `default` 文案**。異動時須維持所有語系檔相對路徑、鍵值集合與 `{佔位符}` 完全對稱，且**不可遺留孤兒鍵**（`tests/test_i18n.py` 以 AST 分別掃描 `src/` 與 `mcp_servers/` 驗證）。
- **解析順序**：`set_locale()` ＞ `POCKET_AGENT_LANG` ＞ `config.json` `locale` ＞ `zh_TW`（`setup` 精靈未設定時預設 `en_US`）。
- **不可翻譯邊界**：內部工具名稱、送往 LLM 的 System Prompt／Instructions、內部狀態前綴（如 `[CONN_AUTH]`、`[ERROR]`、`ConfirmationBridge._is_fs_edit`）及後台 `logging` 訊息不得納入 UI 多語系替換（安全與確認判定須依第 5 節採結構化欄位／常數，不可依賴顯示文案前綴）。
- **獨立模組與測試隔離**：`mcp_servers/` 一律匯入 `mcp_servers._shared.t`，由 `bootstrap.py` 自行載入 `mcp_servers/*/locales/<locale>.json`（整合模式透過 `pocket_agent.system.i18n.get_locale()` 同步主程式語系，獨立模式則降級讀取 `POCKET_AGENT_LANG`／`zh_TW`）；`tests/conftest.py` 透過 `autouse=True` 固定測試語系為 `zh_TW`。

## 4. 編碼風格、上下文與終端機實作規範

- **格式、常數與介面慣例**：
  - Python 3.14、4 空白縮排、UTF-8、LF、檔尾換行，行長嚴格 `<= 120` 字元；含中文字串／註解應預留雙倍寬度餘裕並以隱式字串拼接提早折行（Ruff 雙引號、`E/F/I`）。
  - 數值上限／逾時／水位常數統一維護於 `src/pocket_agent/system/constants.py`，新增介面補齊型別與錯誤處理，禁止失敗後偷自動重送。
  - 新增工具白名單或配置檔（如 `tool_profiles.py`）須以 `FS_TOOLS`／實際註冊名稱為準（例如原生搜尋為 `search_files` 而非 `grep_search`）。
- **上下文與草稿區**：送出前流程與 `ContextBudget`／`read_file` 雙重上限詳見 [context-management-architecture.md](architecture/context-management-architecture.md) 與 [configuration-specification.md](guides/configuration-specification.md)。關鍵紅線：`HistoryCompactor` 串流結束後須再次驗證 `cancel_check`（嚴禁取消後提交半截摘要）；外部筆記一律寫入集中沙盒 `~/.pocket-agent/scratch/<session_id>/notes.md` 或外部 `<artifact_dir>`。
- **終端機渲染限制（`render.py`）**：
  - **色彩語意**：`Read`／`Write`／`Action` 為 `bold yellow`；內建工具 `bold green`、MCP 工具 `bold cyan`；唯讀狀態圓點 `bold green`、寫入或風險操作 `bold red`；「【安全警告】」前綴 `bold red`。
  - **Spinner 防假死**：呼叫 `input()` 或阻塞標準輸入前，**嚴禁**在未 `status.stop()` 的狀態下進行。

## 5. 資料、安全與隔離邊界

- **資料與秘密隔離**：
  - 隨附資源經 `bundle_dir()` 存取，執行期資料集中於 `user_dir()`（`~/.pocket-agent/`）；**嚴禁**在專案工作目錄建立 `.agents/logs` 或 `.agents/scratch`。
  - `sessions/*.json`（HMAC-SHA256 簽章）須維持向下相容。
  - **禁止**讀取、列印或提交真實 `.env`、token、私人 session 或 `agent.log`。
- **確認回呼與指令白名單（`on_confirm`、`permissions.py`）**：
  - 檔案寫入與敏感操作**僅在 `decision is True`** 時放行，任何非 `True` 回傳均視為拒絕（`fail-closed`）。
  - `edit_policy`（`auto`／`ask`／`strict`）與 `Accept-edits` 須同步套用至 `active_subagents`；不可信外部內容採世代（`untrusted_epoch`）升級確認，受信任 MCP 豁免僅限本機 Stdio 伺服器，遠端或外部服務一律不可豁免。
  - 檔案寫入分級（`classify_fs_write_risk`）採**結構性邊界（CWD 外路徑、任意層級隱藏設定目錄）＋極小代理自身控制檔**原則，**禁止**列舉各程式語言／生態系建置檔名或腳本副檔名（程式碼執行風險統一由 `run_command` 閘門把關）。
  - `github_create_pr` 強制完整預覽確認，且不提供自動 Merge。
  - 新增安全或確認判定須採結構化欄位／常數，**禁止**依賴顯示文案前綴反推政策。
  - `permissions.py` 指令白名單須保留外層 `strip()` 後之參數與引號邊界（大小寫敏感），`shlex` 失敗時一律 `fail-closed` 拒絕。
- **背景子代理與會話內排程隔離**：
  - `/bg`（`BackgroundSubagentManager`）與 `/schedule`（`ScheduleManager`）觸發之背景子代理強制唯讀無互動（`on_confirm=None`、`accept_edits=False`、`_non_interactive=True`，限 `_readonly_safe_tool_set()`）。
  - 子代理**禁止**再建立排程或背景子代理。
  - 排程僅限會話內有效：`Agent.shutdown()` 時須先於 `background_jobs` 收斂，且取消排程須連帶終止進行中之關聯子代理。
- **Auto-Route 邊界**：
  - Planner 階段限用唯讀安全工具、唯讀子代理與控制／排程工具，**嚴禁**寫檔或執行 Shell。
  - Planner 階段明確排除 `write_scratch_note`（`routing.py` 與 `turn_loop.py` 工具刷新處須同步維持），其派發之唯讀子代理強制唯讀無互動（`on_confirm=None`、`accept_edits=False`），排除含寫入／執行／強制確認／有狀態 MCP 工具之子代理。
  - Planner 階段呼叫 `activate_mcp_server` 僅回報可呼叫之唯讀工具。
  - `handoff_to_executor` 須附帶非空 `steps` 與 `target_files`；潔淨交棒帳本僅列實際讀取成功之網頁 URL（不含搜尋引擎查詢 URL）。
  - Auto-Route **不可**跨供應商設定。
- **硬底線確認、敏感會話與協議／MCP 邊界**：
  - `ALWAYS_CONFIRM_MCP_TOOLS` **不可**因 `safe_read_tools` 豁免確認或進入背景唯讀白名單，並由 `Agent._build_tools()`（實作於 `core/tool_catalog.py`）自動於 Schema 副本注入 `[Runtime Confirmation Gate]` 註記（與 `instructions.py` `[確認閘門機制]` 同步）。
  - 敏感工具例外須標記 `is_sensitive_session = True`、遮罩原始例外且不落盤會話。
  - 資料庫 MCP 強制單一唯讀查詢、引號感知檢查與容量熔斷；RDP MCP 強制綁定可信視窗且失焦中止（見 [mcp-architecture.md](architecture/mcp-architecture.md)）。
  - Chat Completions **僅於 `finish_reason == "tool_calls"`** 時派發工具，且**嚴禁**於 `tools=[]` 時重新注入工具。

## 6. 開發環境、依賴發布與驗證規範

- **環境限制與操作審查（條件式沙盒自動驗證與修復閉環）**：
  - 開發環境預設為 Windows，**僅能執行 `cmd.exe`**（`PowerShell` 受群組原則封鎖，禁止繞過）；中文文件使用 UTF-8。
  - 僅當執行代理確認 `run_command` 處於已啟用之隔離沙盒（如 PocketAgent 的 `system.use_sandbox` 為 `win-low-il`／`docker`，或外部代理平台提供之隔離沙盒）**且**經使用者明確授權或確認閘門核准時，可於修改程式碼後主動執行本機離線唯讀驗證閉環（`ruff format --check`、`ruff check`、`check_imports.py`、受影響測試或 `pytest tests/`）；**隔離沙盒不等同於使用者授權**。
  - **沙盒內自動修復閉環**：驗證失敗時，代理應直接依錯誤輸出透過**原生檔案編輯工具**修正程式碼與測試，再重跑驗證至通過。於工作區唯讀沙盒（如 `win-low-il`）遇格式或 Lint 差異時，改跑唯讀的 `ruff format --diff .`／`ruff check --diff .` 取得差異後以原生工具套用，不直接執行會寫入工作區的 `ruff format .`／`ruff check --fix .`。同一問題自動修正並重驗上限為 **2～3 輪**，未收斂或涉及設計抉擇時應立即停止並回報。
  - **禁止**在未啟用隔離沙盒或未經使用者明確授權的本機環境自動執行測試、Lint、建置、安裝依賴、啟動服務或 Git 提交；亦不得將 `pip install`、`pip-compile`、`build_portable.py` 或 Git 提交／推送納入自動閉環。
  - 若未啟用隔離沙盒、非支援平台、遭 EDR／權限阻擋或沙盒相容受限，一律降級退回第 6.2 節交付手動命令。
- **依賴與發布維護**：
  - `requirements.in` 與 `requirements-dev.in` 為直接依賴來源，禁止手動修改 `pip-compile` 產出之 `.txt` 鎖定檔。
  - `.github/workflows/release.yml` 於 Windows／Python 3.14 執行 `build_scripts/build_portable.py`；修改打包路徑時須同時兼顧原始碼、Modern Portable 與 PyInstaller 三種模式。

### 6.1 測試原則與常見踩坑防護

- **不可放寬的邊界**：不得藉由刪除或弱化行為／安全斷言來強迫測試通過，且第 5 節所列持久化資料與設定格式仍須維持向下相容（內部實作或私有符號重構時，應依第 3.1 節原則同步更新受影響測試，而非在主程式保留死碼）。
- **靜態上下文與全域測試隔離**：
  - `tests/conftest.py` 已集中隔離 `user_dir()`、`hooks.HOOKS_PATH`、`default_repo_map.build_repo_map`、`agent.collect_git_snapshot`、`agent.skills_index_prompt`，並以 `TemporaryDirectory(..., ignore_cleanup_errors=True)` 防範 Windows 下 SQLite `WinError 32` 收尾鎖檔。
  - 單元測試操作檔案時須 `chdir(tmp_path)`；測重試時須設 `agent.stream_retry_base_sec = 0.0`。
  - 非專項測試避免啟動真實 `git.exe`／`python -c` 子行程（改 stub `_run_git_readonly`／`_run_hook_subprocess`）；專項測試則直接實例化目標類別或顯式覆寫。
- **精簡測試替身與 `MagicMock` 防護**：
  - 既有測試會以 `Agent.__new__(Agent)`、`object.__new__(ConfirmationBridge)` 或 `SimpleNamespace` 建構替身；主程式讀取新屬性須採 `getattr(..., default)` 或模組級輔助函式。
  - 安全／升級判定須採 **`is True` 嚴格比對**，避免 `MagicMock` 屬性誤判為真。
- **Monkeypatch 目標與效能／契約相容**：
  - `core/tool_registry.py` 優先透過 `pocket_agent.core.agent.*` 解析內建工具（覆寫 `call_fs_tool`／`call_web_tool`／`call_doc_tool`／`call_shell_tool` 應 patch `pocket_agent.core.agent.*`）；`core/turn_loop.py` 亦透過 `pocket_agent.core.agent.*` 動態解析 `collect_git_snapshot`、`skills_index_prompt`、`iter_stream_with_idle_timeout`、`save_image_b64`。跨模組呼叫會被測試 `monkeypatch` 的函式（如 `subagents.list_subagents`／`get_subagent`）須採模組屬性或共用解析函式（`resolve_get_subagent()`），避免於協作者頂層以 `from ... import func` 靜態值綁定。
  - 升級底層模組須維持快取命中前置（如 `repo_map.py` 命中 `_map_cache` 前不重跑 PageRank）、Token 預算早停與既定 `subprocess.run` patch 相容。
  - **效能與防退化契約**：
    - `src/pocket_agent/__init__.py` 須維持 PEP 562 `__getattr__` 延遲匯出（保留頂層 `_load_dotenv(_env_path())`），**禁止**於頂層急切匯入 `agent`／`mcp`／`openai`。
    - `iter_workspace_files()` 與 `rag.py` 須維持 `os.scandir()` 走訪、已解析路徑複用與 Top-K 延後摘要，**禁止**對非 symlink 檔案重複呼叫 `Path.resolve()`。
    - `WorkspaceSearchIndex` 刪除 `file_content_fts` 一律依 `file_meta.fts_rowid` 主鍵執行並維持 `last_seen` 節流（`SEARCH_FTS_LAST_SEEN_TOUCH_INTERVAL_SEC`）；`search_files` 小候選直接掃描，**嚴禁**將部分清單傳入索引同步。
    - `repo_map.py` 須維持 `_map_cache` 有界容量（`REPO_MAP_MEMORY_CACHE_MAX_ENTRIES`）、含 `cwd` 與 `mtime_ns` 之快取鍵，以及未命中時僅限當前 `root_paths` 範圍清理。
    - 串流工具參數一律以 `EventToolCallDone.full_args` 為單一真相來源：`core/turn_loop.py` 與 `OpenAIResponsesEngine` 不得對 `EventToolCallDelta` 做冗餘字串串接，`StandardChatCompletionsEngine` 須維持以 `list[str]` ＋ `"".join()` 緩衝組裝。

### 6.2 標準驗證命令與手動備用方案（`cmd.exe`）

提交與發布前應通過 Ruff、依賴掃描（`scripts/check_imports.py`）與 pytest（含 `test_i18n.py`、`test_architecture_layering.py`、`test_docs_links.py` 等全套回歸測試，隔離網路、OAuth 與使用者資料）。以下命令為標準驗證基準；在未啟用隔離沙盒、非支援平台或遭 EDR／權限阻擋時，請交由使用者於 `cmd.exe` 手動執行（前提為 `venv` 已安裝 `requirements-dev.txt`）：

```cmd
venv\Scripts\python.exe -m ruff format --check .
venv\Scripts\python.exe -m ruff check .
venv\Scripts\python.exe scripts\check_imports.py src scripts --req requirements.in --ignore tiktoken
venv\Scripts\python.exe scripts\check_imports.py tests --req requirements.in --req requirements-dev.in
venv\Scripts\python.exe -m pytest tests/
```

| 變更類型 | 建議驗證項目與指令 | 執行環境需求與邊界 |
| --- | --- | --- |
| **純文件變更** | 靜態回讀檢閱、`pytest tests/test_docs_links.py`，並留意 `.markdownlint-cli2.jsonc` 規則（CI `docs-lint`） | `test_docs_links.py` 為純本機離線；`markdownlint-cli2` 視本機是否已安裝 |
| **核心程式碼／工具／i18n／MCP 變更** | 上述 5 項 `cmd.exe` 標準驗證（含 `ruff`、`check_imports.py`、`pytest tests/`） | 純本機離線唯讀驗證（適合於已授權之隔離沙盒執行） |
| **效能最佳化或可攜版打包變更** | 上述標準驗證 ＋ `scripts/benchmark_baseline.py`（效能對照）或 `build_scripts/build_portable.py` 打包與解壓冒煙 | 基準腳本為純本機離線；打包會寫入 `dist/` 並可能下載可攜式 Python，須視網路與人工確認執行 |
| **依賴鎖定或外部整合驗證** | `pip-compile`、`pip install`、真實 OAuth／雲端 LLM／遠端 MCP／終端機互動（TUI、Spinner、快捷鍵）驗證 | **需要網路連線或真實終端機互動**，不得於斷網隔離沙盒自動執行，須由使用者手動操作驗證 |
