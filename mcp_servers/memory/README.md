# 長期記憶 MCP 伺服器（`memory`）

本套件為 PocketAgent 隨附之工作區／全域雙層隔離長期記憶 MCP 伺服器，採**純按需工具呼叫（不自動注入系統提示詞）**、雙向機密防護與原子 JSON 寫入設計，支援原始碼開發模式、Portable 免安裝版與 PyInstaller 單一執行檔（`--internal-mcp-server`）。

---

## 模組架構

遵循「共用基礎設施（`_shared/`）＋ 領域子套件（`memory/`）＋ 頂層薄入口（`memory_mcp.py`）」三層設計：

| 路徑 | 職責說明 |
| :--- | :--- |
| `mcp_servers/memory_mcp.py` | Stdio MCP 薄入口，維護啟動契約與對外匯出清單 |
| `mcp_servers/memory/__init__.py` | 領域子套件匯出介面與 `__all__` |
| `mcp_servers/memory/server.py` | 透過 `create_mcp_server("memory", [register])` 組裝、註冊 4 項工具、檢查過期警示與集中稽核（`[AUDIT] [MCP:memory]`） |
| `mcp_servers/memory/policy.py` | 範圍／鍵值／查詢驗證、`MEMORY_ENABLED` 停用檢查、`MemoryRedactionPolicy` 寫入攔截與讀取遮罩截斷策略 |
| `mcp_servers/memory/store.py` | `JsonMemoryStore` 儲存轉接器：`<slug>-<sha256_12>` 工作區隔離、提及檔案 SHA-256／純 Python Git `HEAD` 追蹤與原子寫入 |

---

## 快速開始與 `mcp_config.yaml` 設定

在專案設定檔 `mcp_config.yaml` 的 `servers:` 區段加入以下設定（僅建議將 `memory_search` 列入 `safe_read_tools`；寫入、刪除與整批讀取工具預設不列入以保留互動確認）：

```yaml
servers:
  memory:
    enabled: true
    transport: stdio
    command: python
    args: ["mcp_servers/memory_mcp.py"]
    safe_read_tools:
      - memory_search
    env:
      MEMORY_ENABLED: "true"               # 設為 "false" 可立即停用所有記憶讀寫（Opt-out）
      MEMORY_WORKSPACE: ""                 # 選填：覆寫工作區識別路徑（留空預設使用當前工作目錄）
      MEMORY_BASE_DIR: ""                  # 選填：覆寫記憶儲存根目錄（留空預設為 ~/.pocket-agent）
```

### 環境變數說明

| 參數名稱 | 預設值 | 說明 |
| :--- | :--- | :--- |
| `MEMORY_ENABLED` | `"true"` | 設為 `"false"`／`"0"`／`"no"`／`"off"` 時立即停用所有記憶讀寫（fail-closed，不讀寫磁碟） |
| `MEMORY_WORKSPACE` | `""` | 覆寫 `workspace` 範圍識別路徑；留空時使用當前工作目錄（拒絕 UNC／混合斜線與含 NUL 路徑） |
| `MEMORY_BASE_DIR` | `""` | 覆寫記憶儲存根目錄；留空時預設為 `~/.pocket-agent`（不可為符號連結） |

啟動 PocketAgent 後，可在 CLI 輸入 `/mcp` 確認 `memory` 已掛載 4 個工具，或輸入 `/mcp memory_search` 檢視單一工具說明。

---

## 工具清單速查（共 4 項：2 項唯讀 ＋ 2 項寫入／刪除）

### 1. 唯讀檢索工具

| 工具名稱 | 建議列入 `safe_read_tools` | 用途說明 | 主要參數 |
| :--- | :--- | :--- | :--- |
| `memory_search` | 是 | 依關鍵字命中數與範圍優先順序檢索記憶（`all` 僅搜尋當前 `workspace` 與 `global`，同名鍵以 `workspace` 優先；結果經機密遮罩與截斷） | `query`（必填，上限 `200` 字元）、`top_k`（`1`~`20`，預設 `5`）、`scope`（`"workspace"`／`"global"`／`"all"`，預設 `"all"`） |
| `memory_retrieve_context` | **否（整批讀取）** | 列出指定範圍的近期記憶清單（依 `updated_at` 新到舊排序，受筆數與 `12,000` 字元上限保護） | `scope`（`"workspace"`／`"global"`／`"all"`，預設 `"workspace"`）、`max_items`（`1`~`50`，預設 `50`） |

### 2. 寫入與刪除工具（不列入 `safe_read_tools`）

| 工具名稱 | 建議列入 `safe_read_tools` | 用途說明 | 主要參數 |
| :--- | :--- | :--- | :--- |
| `memory_store_fact` | **否（寫入操作）** | 新增或覆蓋指定範圍的記憶（寫入前阻斷敏感鍵名與憑證；單一範圍上限 `200` 筆） | `key`（必填，上限 `120` 字元）、`value`（必填，上限 `1,000` 字元）、`scope`（`"workspace"`／`"global"`，預設 `"workspace"`） |
| `memory_delete_fact` | **否（刪除操作）** | 從指定範圍刪除特定鍵名的記憶 | `key`（必填，上限 `120` 字元）、`scope`（`"workspace"`／`"global"`，預設 `"workspace"`） |

---

## 實務使用場景與建議提問範例

| 使用情境 | 對應工具 | 建議對 PocketAgent 提問方式 |
| :--- | :--- | :--- |
| **記錄專案專屬慣例** | `memory_store_fact` | 「幫我把這個專案的驗證指令 `venv\Scripts\python.exe -m pytest tests/` 記在工作區記憶裡。」 |
| **保存跨專案個人偏好** | `memory_store_fact` | 「把我的回覆偏好『一律使用台灣正體中文與條列摘要』存成 `global` 全域記憶。」 |
| **按需關鍵字檢索** | `memory_search` | 「搜尋記憶裡有沒有記錄這個專案的建置或測試指令。」 |
| **更新已過時的記憶** | `memory_store_fact` | 「把工作區記憶裡的 `api_version` 更新為 `v2`。」 |
| **檢視當前工作區記憶** | `memory_retrieve_context` | 「列出目前工作區已經儲存的長期記憶項目。」 |
| **刪除錯誤或過期記憶** | `memory_delete_fact` | 「把工作區記憶裡的 `old_endpoint` 刪掉。」 |
| **臨時停用記憶讀寫** | `MEMORY_ENABLED="false"` | 於 `mcp_config.yaml` 將 `MEMORY_ENABLED` 設為 `"false"`（或設 `enabled: false` 停用整組伺服器）。 |

---

## 建議使用工作流與安全邊界

1. **優先 `memory_search`、維持按需查詢**：日常對話建議優先讓模型呼叫 `memory_search(scope="all")` 以關鍵字精準取回少量相關條目，僅在需要盤點時才使用 `memory_retrieve_context`；所有記憶皆採顯式工具呼叫，絕不自動注入系統提示詞。
2. **工作區與全域雙層隔離**：`workspace` 記憶依路徑雜湊 `<slug>-<sha256_12>` 隔離存於 `~/.pocket-agent/workspaces/<slug>/memory.json`，`global` 記憶存於 `~/.pocket-agent/memory.json`；`scope="all"` 僅合併**當前工作區 ＋ 全域偏好**（同名鍵由當前工作區覆蓋），絕不跨工作區讀取其他專案記憶。
3. **雙向機密防護、容量上限與原子寫入**：`MemoryRedactionPolicy` 於寫入前攔截敏感欄位鍵名（`SENSITIVE_COL_RE`）與 PEM／Token／內嵌帳密 URL／敏感鍵值對；讀取結果必經遮罩與 `12,000` 字元截斷（零命中搜尋亦不回顯查詢字串）。單一範圍限制 `200` 筆、鍵 `120` 字元、值 `1,000` 字元、單檔 `512 KB`，寫入採同目錄暫存檔 ＋ `os.replace` 原子替換並拒絕 UNC／符號連結路徑，所有操作均寫入 `agent.log` `[AUDIT] [MCP:memory]` 稽核紀錄。僅記錄操作、狀態與適用的範圍標籤、結果代碼或筆數，不記錄記憶鍵值、搜尋字串、未驗證參數或例外訊息。
4. **工作區檔案雜湊與 Git `HEAD` 過期警示（Staleness Warning）**：寫入 `workspace` 範圍記憶時，系統會以純 Python 自動擷取內容提及的工作區檔案（上限 `8` 個檔案、單檔上限 `2 MB`，禁止符號連結與跨出工作區）計算 SHA-256 並記錄當前 Git `HEAD` 提交雜湊（完全向下相容無此欄位的舊版 `memory.json`）。透過 `memory_search` 或 `memory_retrieve_context` 召回時，若發現關聯檔案已被修改或刪除，將在該筆記憶尾端附上 `[STALE: modified/missing: ...]` 標記並於清單頂部插入過期警告橫幅。
