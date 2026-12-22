# PocketAgent 效能優化與最小修改重構規劃書

> **文件狀態**：已完成全部核准之 9 項工作包並通過驗證（第一、二批 `WP-1.0`～`WP-1.5`、`WP-2.3`；第三批 `WP-2.2`、`WP-3.1`）；`WP-2.1` 依 Phase 0 實測略過，`WP-3.2` 暫不執行。
> **規範依據**：[PROJECT_INSTRUCTIONS.md](../PROJECT_INSTRUCTIONS.md) 第 3 節（`minimal-change`、設計模式與分層守衛、i18n）、第 5 節（安全與隔離邊界）與第 6 節（驗證規範）。

---

## 1. 文件屬性與總體決策摘要

| 項目 | 內容 |
| :--- | :--- |
| 文件識別 | `PA-PERF-MINIMAL-PLAN` |
| 版本 | 2.0（經原始碼實地核對修訂版） |
| 目標 | 消除經原始碼確認的本機效能熱路徑與真實重複邏輯，並補齊規範缺口 |
| 變更範圍 | 第一批依序實作：`WP-1.2` → `WP-1.1` → `WP-1.5` → `WP-1.4` → `WP-1.0` |
| 相關架構文件 | [context-management-architecture.md](../architecture/context-management-architecture.md)、[llm-adapter-architecture.md](../architecture/llm-adapter-architecture.md)、[mcp-architecture.md](../architecture/mcp-architecture.md) |
| 驗證狀態 | Phase 0 基線已由使用者於 Windows 11 完成；各工作包採單包獨立驗證節奏 |

### 1.1 目標優先順序

發生取捨時，一律依下列順序決策：

```text
安全與資料完整性
        > 功能正確性與相容性
        > 專案開發規範
        > 長期維護成本
        > 執行效能
        > 程式碼行數
```

### 1.2 務實目標定位

- **執行效能**：聚焦「可量測之本機關鍵熱路徑」，不籠統承諾端到端對話提升 10 倍。依 Amdahl's Law，若一次對話大部分時間都在等待遠端 LLM 回應與網路傳輸，即使完全消除本機運算開銷，端到端加速倍率仍有嚴格上限。因此應將「本機子系統耗時」與「端到端對話耗時」分開驗收。
- **程式碼精簡**：以「降低長期維護成本、消除真實重複邏輯」為準，**不設定強制 40% 刪除配額**。若精簡行數導致可讀性下降、過度抽象、破壞獨立執行邊界或削弱護欄，一律判定為不合格。

### 1.3 修訂後整體路線圖

```mermaid
flowchart LR
    P0["Phase 0: 前置基準量測"] --> P1["Phase 1: P1 高報酬本機效能"]
    P1 --> P2["Phase 2: P2 次要效能與規範補齊"]
    P2 --> P3["Phase 3: P2/P3 可選共用流程精簡"]
    P3 --> V["全套回歸與跨平台驗收"]
```

---

## 2. Phase 0：前置基準量測（不修改主程式）

在動手修改任何程式碼之前，應先確認各本機子系統的真實時間占比與操作次數，避免優化非瓶頸。

### 2.1 固定量測條件

量測時須完整記錄下列條件，並確保使用合成隔離資料集（**嚴禁**使用真實 `.env`、Token、私人 session 或 `agent.log`）：

- 原始碼 Commit SHA 與工作區變更狀態。
- Python 完整版本（專案基準為 Python 3.14）、SQLite 版本與 FTS5 Trigram 支援狀態。
- 作業系統版本（Windows／macOS／Linux）、CPU、RAM、儲存裝置與端點防護／沙盒狀態。
- 嚴格分離「冷快取／冷啟動」與「暖快取／暖啟動」。
- 建議使用標準庫：`time.perf_counter_ns()`、`cProfile`、`tracemalloc` 與 SQLite `EXPLAIN QUERY PLAN`。

### 2.2 基準量測清單

| 編號 | 量測標的 | 資料規模／情境 | 重點觀察指標 |
| :--- | :--- | :--- | :--- |
| `B01` | 共用檔案走訪 `iter_workspace_files()` | 1,000 / 10,000 檔 | 總耗時；Windows 下 `Path.resolve()` 與 `stat()` 占比 |
| `B02` | FTS5 索引冷建立與局部異動 | 1,000 / 10,000 檔；0%／1%／10% 異動 | `DELETE ... WHERE path = ?` 查詢計畫、冷建耗時、`UPDATE last_seen` 寫入量 |
| `B03` | `search_files` 精準 `file_pattern` 篩選 | 大型工作區、僅命中少量檔案 | 是否觸發全量 FTS5 同步、總耗時 |
| `B04` | `indexed_search`（RAG）檢索 | 高命中率／低命中率、FTS5 開啟／關閉 | 讀檔次數、摘要產生次數、評分與摘要耗時 |
| `B05` | `RepoMapGenerator.build_repo_map()` | 快取命中、單檔異動未命中（含跨專案 DB 歷史資料） | `_prune_stale_in_conn()` 耗時與 `Path.exists()` 次數、PageRank 次數 |
| `B06` | `ContextPipeline` 預算估算與救援 | 一般輪次（含 `tools` Schema）與 Pass B／Pass C 超限救援 | `estimate_items()` 呼叫次數、快取命中率與總耗時 |
| `B07` | CLI 啟動時間剖析 | 全新行程（`src/pocket_agent/main.py` 頂層已採延遲匯入） | 重點落在 `CliFrontend` 與 `Agent` 初始化鏈路之模組載入與建構耗時 |
| `B08` | 程式碼規模與重複度基準 | 主程式 `src/pocket_agent/` 與 `mcp_servers/` | 排除空白、純註解與測試之有效行數、重複邏輯區塊數 |

### 2.3 驗收紀錄表（Phase 0 基線 vs 第一批完成後 `full` 實測）

基線環境：`Commit b09a7959e5a4`；第一批驗收環境：`Commit 523c97aabe78` ／ Python `3.15.2` ／ SQLite `3.53.4`（FTS5 Trigram: `True`）／ Windows 11 ／ 24 核心；規模 `10,000` 檔、暖機 `5` 次、重複 `30` 次（`B08` 最新有效程式碼：`src/pocket_agent` 38,351 行／127 檔、`mcp_servers` 22,308 行／123 檔、`tests` 31,708 行／65 檔、`scripts + build_scripts` 1,446 行／5 檔）。

| 基準編號 | 原始 P50 (ms) | 改善 P50 (ms) | 加速倍率 (P50) | 原始 P95 (ms) | 改善 P95 (ms) | 關鍵指標／實測觀察 |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `B01_walk` | 3,304.934 | 78.944 | **41.86x** | 6,052.872 | 85.209 | `os.scandir` ＋消除重複 `resolve()` |
| `B02_cold_build` | 10,608.448 | 1,905.912 | **5.57x** | 10,608.448 | 1,905.912 | 新檔跳過無效 `DELETE`、`fts_rowid` |
| `B02_warm_noop` | 50.655 | 20.532 | **2.47x** | 61.275 | 22.080 | `last_seen` 節流（3,600 秒） |
| `B02_update_1pct` | 3,749.877 | 297.228 | **12.62x** | 3,906.653 | 325.018 | 修改 100 檔 |
| `B02_update_10pct` | 8,217.290 | 2,692.919 | **3.05x** | 8,265.221 | 2,799.910 | 修改 1,000 檔 |
| `B03_pattern_warm_fts` | 3,399.782 | 101.608 | **33.46x** | 3,489.292 | 109.101 | 僅 8 檔命中，直掃跳過 FTS |
| `B03_pattern_cold_fts` | 11,793.856 | 101.575 | **116.11x** | 11,793.856 | 101.575 | 僅 8 檔命中，直掃跳過冷建 |
| `B04_high_hit_direct` | 8,391.443 | 2,161.731 | **3.88x** | 14,457.994 | 3,843.171 | `snippets: 10001 → 5` |
| `B04_high_hit_fts` | 7,295.542 | 1,461.248 | **4.99x** | 8,321.071 | 1,873.714 | `snippets: 8202 → 5` |
| `B04_low_hit_fts` | 3,368.456 | 132.068 | **25.51x** | 3,422.769 | 151.970 | `reads=11, snippets=5` |
| `B05_cache_hit` | 665.010 | 21.281 | **31.25x** | 673.554 | 22.282 | `other_proj_rows=1500`（`WP-1.2`＋`WP-1.3`） |
| `B05_cache_miss_1file` | 730.849 | 70.417 | **10.38x** | 763.673 | 72.247 | 範圍內主鍵清理＋有界快取＋`cwd`/`mtime_ns` 鍵 |
| `B06_normal_estimate` | 0.148 | 0.140 | 1.06x | 0.156 | 0.144 | 非瓶頸（已略過 `WP-2.1`） |
| `B06_rescue_pass_bc` | 15.847 | 15.943 | 0.99x | 16.069 | 16.236 | 非瓶頸（已略過 `WP-2.1`） |
| `B07_import_main` | 1,714.839 | 515.195 | **3.33x** | 2,073.171 | 521.708 | PEP 562 延遲匯出 |
| `B07_import_frontend` | 1,681.559 | 500.710 | **3.36x** | 1,726.651 | 502.765 | PEP 562 延遲匯出 |

---

## 3. 分階段最小修改工作包

每個工作包皆設計為**獨立、可單獨驗證與回退**，不綁定為單一大型重構。

### 3.1 Phase 1：P1 高報酬本機效能最小修改

> **核准第一批實作順序**：`WP-1.2` → `WP-1.1` → `WP-1.5` → `WP-1.4` → `WP-1.0`（每包完成後以 `--compare` 與對應 `pytest` 單獨驗證）。

#### WP-1.0：`pocket_agent` 套件頂層 PEP 562 延遲匯出（Phase 0 新發現）— ✅ 已完成

- **優先級與階段**：P1 ／ Phase 1（排於第一批第 5 順位）
- **修改範圍**：`src/pocket_agent/__init__.py`
- **已確認根因**：`B07` 實測顯示 `import pocket_agent.main`（`1,714.839 ms`）與 `import pocket_agent.frontend`（`1,681.559 ms`）幾乎同速；`src/pocket_agent/__init__.py` 頂層急切匯入 `Agent`、`MCPManager`、`FileUploader`、`auth`、`wizard`、`image`，導致 `--help`、`setup`、`logout`、`update` 與 `--internal-mcp-server` 子行程被迫載入 `openai.types`（`406 ms`）與 `mcp.client`（`374 ms`），總計浪費約 `1,190 ms`。
- **最小修改設計**：完整保留頂層 `_load_dotenv(_env_path())`，將 9 個公開匯出符號（`Agent`、`get_provider_client`、`get_model`、`get_access_token`、`logout`、`MCPManager`、`FileUploader`、`run_setup`、`generate_image`）改以 PEP 562 `__getattr__` 按需延遲匯入，維持 100% 公開 API 與 `__all__` 相容。
- **不做事項**：不變更模組公開名稱或匯入路徑；不移除 `_load_dotenv(_env_path())` 前置順序。
- **安全與相容性防護**：確保 `.env` 仍於任何子模組讀取環境變數前載入，且支援 `from pocket_agent import Agent` 等既有匯入語法。
- **對應回歸測試**：全套 `pytest` 與 `B07_import_main` 前後比對。

#### WP-1.1：FTS5 索引同步與寫入放大優化 — ✅ 已完成

- **優先級與階段**：P1 ／ Phase 1
- **修改範圍**：`src/pocket_agent/tools/search_index.py`（視需要於 `src/pocket_agent/system/constants.py` 新增節流常數）
- **已確認根因**：
  1. `file_content_fts` 將 `path` 宣告為 `UNINDEXED`，`_delete_paths()` 與 `_sync_files_in_conn()` 皆以 `WHERE path = ?` 刪除；且 `_sync_files_in_conn()` 第 216 行對全新檔案（`prev is None`）或未進 FTS 之檔案亦無條件執行 `DELETE FROM file_content_fts WHERE path = ?`，在冷建索引時容易形成近似 `O(N^2)` 掃描。既有 `_delete_paths()` 已使用 `executemany`，單靠批次刪除無法解決 `UNINDEXED` 掃描。
  2. `_sync_files_in_conn()` 第 278–279 行在每次搜尋即使零異動時，仍將所有未變更檔案加入 `seen_to_touch` 並執行逐筆 `UPDATE file_meta SET last_seen = ?`，造成大量磁碟寫入與 WAL 膨脹。
- **最小修改設計**：
  1. 在 `file_meta` 新增 `fts_rowid INTEGER` 欄位，並將 `_SEARCH_INDEX_SCHEMA_VERSION` 由 `2` 升為 `3`，直接沿用 `_ensure_schema()` 既有機制自動重建快取，零資料遷移程式碼。
  2. `_sync_files_in_conn()` 僅在舊紀錄存在有效 `fts_rowid` 時，才執行 `DELETE FROM file_content_fts WHERE rowid = ?`；在 `INSERT INTO file_content_fts` 後記錄 `cursor.lastrowid` 存入 `file_meta.fts_rowid`。`_delete_paths()` 亦改依 `fts_rowid` 批次刪除。
  3. `last_seen` 改為節流更新（例如距離上次紀錄超過指定間隔才寫入，或以 `root` 條件搭配閾值單條 SQL 批次更新，門檻常數集中於 `src/pocket_agent/system/constants.py`），避免每次唯讀查詢觸發萬筆寫入。
- **不做事項**：不引入第三方搜尋引擎、ORM 或外部資料庫；不調整或取消既有 `SEARCH_FTS_*` 容量與時間預算限制。
- **安全與相容性防護**：保留 `mtime_ns` 奈秒精度判斷、大檔／逾時標記 `indexed_complete = 0` 之補掃聯集、敏感會話禁止落盤與 `CancellationScope` 中斷檢查。
- **對應回歸測試**：`tests/test_search_index_and_finder.py`、`tests/test_rag_unified_index.py`。

#### WP-1.2：共用工作區檔案走訪熱路徑優化 — ✅ 已完成

- **優先級與階段**：P1 ／ Phase 1
- **修改範圍**：`src/pocket_agent/tools/fs_search.py`（`iter_workspace_files()`、`_is_ignored_by_specs()`）
- **已確認根因**：`iter_workspace_files()` 是 `search_files`、`rag`、`repo_map` 三者共用的底層入口。目前在 `os.walk(..., followlinks=False)` 內，對每個檔案與目錄重複呼叫 `Path.resolve()`（`_is_ignored_by_specs()` 內部一次、主迴圈一次；在 Windows 上屬高開銷系統呼叫），並重複檢驗已驗證之祖先目錄區段。
- **最小修改設計**：
  1. 進入 `os.walk` 前先對 `root` 執行一次 `resolve()`；因 `followlinks=False`，非 symlink 子目錄與檔案之接合路徑本身已為正規路徑，僅對 `is_symlink()` 項目執行 `resolve()` 與 `validate_safe_path()`。
  2. 讓 `_is_ignored_by_specs()` 支援接受已正規化路徑（以選填參數維持既有呼叫相容），免除每檔重複 `resolve(strict=False)`。
  3. 目錄層級已確認非敏感且位於允許範圍時，檔案層級僅檢查檔名本身敏感性與 symlink 逃逸。
  4. 若 Phase 0 `B01` 量測顯示 `stat()` 系統呼叫仍為主導瓶頸，再於後續獨立步驟評估改用標準庫 `os.scandir()`（維持 `followlinks=False`、不分大小寫排序決定性與取消檢查）。
- **不做事項**：不引入第三方 watcher 或檔案系統監控常駐服務；不放寬任何路徑安全檢查。
- **安全與相容性防護**：完整保留 `is_sensitive_part`、`is_path_visible_in_global`、工作區外 symlink 阻擋、多層 `.gitignore`、`SEARCH_MAX_SCAN_FILES` 與 `CancellationScope`。
- **對應回歸測試**：`tests/test_search_index_and_finder.py`、`tests/test_rag_unified_index.py`、`tests/test_repo_map.py`。

#### WP-1.3：Repo Map 快取未命中全庫掃描與快取鍵修正 — ✅ 已完成

- **優先級與階段**：P1 ／ Phase 1
- **修改範圍**：`src/pocket_agent/tools/repo_map.py`、`src/pocket_agent/system/constants.py`
- **已確認根因**：
  1. `build_repo_map()` 快取未命中時（第 549 行）呼叫 `_prune_stale_in_conn(conn)`，讀出 `file_ast_cache` 中跨所有歷史專案的每一列並逐筆執行 `Path(row[0]).exists()`，同時將整表 `skeleton` 載入記憶體。
  2. `_map_cache` 無容量上限；`cache_key` 未納入 `cwd`（但 `_format_rel_path()` 輸出依賴 `cwd`），且指紋使用浮點 `sf.mtime` 而非奈秒 `sf.mtime_ns`。
- **最小修改設計**：
  1. 快取未命中時不再對跨專案全表執行 `Path.exists()`：改為僅查詢本次 `root_paths` 範圍內的快取列（或依本次 `file_mtimes` 路徑查詢），並以「本次 `root_paths` 下既有 DB 路徑 − 本次掃描路徑」刪除本專案已消失的過期列（**零 `Path.exists()` 系統呼叫**，同時完整維持 `test_repo_map_prunes_stale_entries(explicit_prune=False)` 契約）。跨專案全域孤兒清理保留由 `prune_stale_entries()` 執行。
  2. `_map_cache` 改為小型有界快取（於 `src/pocket_agent/system/constants.py` 新增 `REPO_MAP_MEMORY_CACHE_MAX_ENTRIES`，例如 `32`，超過上限時淘汰最舊項目）。
  3. `cache_key` 納入 `str(cwd)`，狀態指紋優先使用 `sf.mtime_ns`（無 `mtime_ns` 時降級 `sf.mtime`）。
- **不做事項**：不新增檔案監控套件；不更動 PageRank 演算法本身；暫不在本工作包實作增量 import 圖快取（待 `B05` 數據證明有必要後再議）。
- **安全與相容性防護**：維持快取命中前置（命中 `_map_cache` 前絕不重跑 PageRank）、Token 預算早停與 `_rank_files_with_pagerank()` 串流讀前綴契約。
- **對應回歸測試**：`tests/test_repo_map.py`、`tests/test_capabilities.py`。

#### WP-1.4：RAG 延後摘要產生與評分單次掃描 — ✅ 已完成

- **優先級與階段**：P1 ／ Phase 1
- **修改範圍**：`src/pocket_agent/tools/rag.py`
- **已確認根因**：`call_indexed_search()` 對全部命中檔案皆呼叫 `_score_and_build_snippet()`，即便 `MAX_RAG_TOP_K` 上限僅 10，仍為所有候選建立摘要；且評分先執行 `lt in text_lower` 再執行 `text_lower.count(lt)`，重複掃描全文。
- **最小修改設計**：
  1. 拆分 `_score_file()` 與 `_build_snippet()`：評分階段以單次 `c = text_lower.count(lt)` 同時算出命中詞數與詞頻分數。
  2. 評分階段僅保留輕量 `(score, display_path, sf)`，以既有排序鍵 `(-score, len(display_path), display_path)` 排序後，依序取前 `top_k` 筆（最多 10 筆）重讀檔案並呼叫 `_build_snippet()`；若重讀時檔案恰巧消失或無法讀取，安全跳過並補下一順位候選。此作法比維護反序 `heapq` tie-breaker 更簡單、記憶體負擔最低，且熱檔已在 OS page cache 中。
  3. `_build_snippet()` 內層迴圈預計算各行命中集合屬次要優化，待本工作包實測後若單檔摘要耗時仍顯著再獨立處理（P2）。
- **不做事項**：不建立獨立於 `WorkspaceSearchIndex` 的第二套索引；不直接將所有原生字串方法改寫為 Python 迴圈。
- **安全與相容性防護**：維持排序、行號、高亮 `>>><<<`、僅路徑命中、UTF-8 BOM／CP950 解碼、`<external_content>` 跳脫、`allow_disk_index=False` 敏感會話禁用索引與取消檢查。
- **對應回歸測試**：`tests/test_rag_unified_index.py`。

#### WP-1.5：`search_files` 小候選直接掃描與模糊排序契約修復 — ✅ 已完成

- **優先級與階段**：P1 ／ Phase 1
- **修改範圍**：`src/pocket_agent/tools/fs_search.py`（`search_files_in_targets()`）
- **已確認根因**：指定 `file_pattern` 篩選後僅剩少量檔案時，第 601 行仍以完整 `len(scanned_files)` 判斷而觸發全工作區 FTS5 同步；且第 609–611 行以 `fts_candidates` 順序重建 `candidate_files`，在 `fuzzy=True` 且同時指定 `file_pattern` 與 `query` 時會遺失模糊評分排序。
- **最小修改設計**：
  1. FTS5 啟用門檻改為同時檢查 `len(filtered_files) > effective_threshold`；篩選後檔案數小於等於門檻時，直接掃描 `filtered_files`。**嚴禁**將縮小後的 `filtered_files` 傳入 `_sync_files_in_conn()`，否則其他未被篩選到的合法索引將被誤判為過期路徑而刪除。
  2. 啟用 FTS5 且有 `file_pattern` 時，改以 `fts_set = {sf.path for sf in fts_candidates}` 並寫為 `candidate_files = [sf for sf in filtered_files if sf.path in fts_set]`，保留 `filtered_files` 既有之模糊排序順序。
- **不做事項**：不更改共用 RAG 索引行為；不變更無 `file_pattern` 時的 FTS5 啟用邏輯。
- **安全與相容性防護**：保留敏感會話禁用磁碟索引、掃描上限與取消檢查。
- **對應回歸測試**：`tests/test_search_index_and_finder.py`、`tests/test_rag_unified_index.py`（建議補上 `file_pattern + fuzzy=True + query` 於 FTS 啟用下的排序一致性測試）。

---

### 3.2 Phase 2：P2 次要效能、記憶體與規範補齊

#### WP-2.1：上下文超限救援增量估算與工具 Schema Token 快取（依 Phase 0 調整：SKIP／降級）

- **優先級與階段**：**SKIP（Schema 快取）／P3 可選（救援增量）**
- **Phase 0 實測依據**：`B06_normal_estimate` 僅 `0.148 ms`（P95 `0.156 ms`），`B06_rescue_pass_bc` 呼叫 58 次也僅 `15.847 ms`（P95 `16.069 ms`），遠非目前瓶頸。依 `minimal-change` 原則，**跳過工具 Schema 快取**，僅保留下方原始分析備查。
- **修改範圍**：`src/pocket_agent/core/context_pipeline.py`、`src/pocket_agent/core/context_budget.py`
- **已確認根因**：
  1. `_rescue_over_budget()` 中 **Pass B（文字截短）與 Pass C（移除舊訊息）** 都在迴圈內每次反覆呼叫全量 `estimate_items()`。
  2. `estimate_tokens()` 未針對 `tools` Schema 做結構快取，且 `_str_token_cache` 達 512 筆上限時直接 `.clear()` 整表清空，容易導致一般對話每輪重複序列化與估算大量 Tool Schema。
- **最小修改設計**：
  1. Pass B 改採線性增量更新：`estimated_tokens = estimated_tokens - estimate_tokens(old_msg) + estimate_tokens(updated_msg)`；Pass C 依實際移除項目與新增通知項目的估算差額更新。
  2. 救援結束或進入 Stage 4 超限攔截前，保留一次完整 `estimate_items()` 校準，以消除 Stage 1 `compact_and_estimate()` 因整數除法 `// 3 + 1` 可能累積之 `±1` token 漂移。
  3. 為 `estimate_items()` 的 `tools` Schema 估算評估輕量快取，並將 `_str_token_cache` 滿載整表清空改為淘汰最舊項目（例如 `pop(next(iter(...)))`），降低快取震盪。
- **不做事項**：不引入外部 tokenizer 套件；不改變截短順序與超限保護門檻。
- **安全與相容性防護**：保護最後一則 user 訊息、維持 `ensure_paired_tool_calls()` 成對完整性、超限回滾與 `HistoryCompactor` 取消檢查。
- **對應回歸測試**：`tests/test_compaction.py`。

#### WP-2.2：串流工具參數重複累積清理（死碼移除） — ✅ 已完成

- **優先級與階段**：P2 ／ Phase 2
- **修改範圍**：`src/pocket_agent/core/turn_loop.py`、`src/pocket_agent/engines/openai_engine.py`、`src/pocket_agent/engines/chat_engine.py`
- **已確認根因**：經查全專案所有引擎，僅 `StandardChatCompletionsEngine` 與 `OpenAIResponsesEngine` 實作 `stream_chat`（`GitHubCopilotEngine` 委派此二者），且兩者皆於 `EventToolCallDone` 回傳完整 `full_args`。`turn_loop.py` 在 `EventToolCallDelta` 做字串拼接後於 `Done` 直接覆蓋；`openai_engine.py`（第 704–714 行）內部亦對 `func_calls[cid]["args"]` 累積 `+= delta`，收到 `output_item.done` 即覆蓋且從未讀取。因 CPython 對單引用字串 `+=` 已有最佳化，此項效益屬微秒級清理而非主要效能瓶頸。
- **最小修改設計**：
  1. 修改前確認 `tests/` 內所有腳本化測試引擎於 `EventToolCallDone` 皆提供完整 `full_args`。
  2. 移除 `turn_loop.py` 中 `EventToolCallDelta` 的無效字串拼接（保留 `has_stream_output = True` 與 debug log）。
  3. 移除 `openai_engine.py` 中未使用的 `func_calls[cid]["args"]` 累積。
  4. `chat_engine.py` 的 `tool_calls_buffer` 為協定必要組裝，可視需要改為 `list[str]` 與 `"".join()`。
- **不做事項**：不改動 `EventToolCallDelta` 事件型別與發送契約，以免破壞前端或外部訂閱者。
- **安全與相容性防護**：嚴守 Chat Completions 僅於 `finish_reason == "tool_calls"` 時派發、無 `Done` 或出現 `EventIncomplete` 時絕不執行工具、`tools=[]` 不重新注入工具。
- **對應回歸測試**：`tests/test_agent_resilience.py`。

#### WP-2.3：`fs_search.py` 遺漏之 i18n 邊界補齊 — ✅ 已完成

- **優先級與階段**：P2 ／ Phase 2
- **修改範圍**：`src/pocket_agent/tools/fs_search.py`、`src/pocket_agent/locales/zh_TW/tools.json`、`src/pocket_agent/locales/en_US/tools.json`
- **已確認根因**：`fs_search.py` 同一函式其餘提示皆已透過 `t("fs_tool.*")` 讀取，僅第 573–577、589–593、634–638 行三處掃描上限／截斷提示直接寫死中文。
- **最小修改設計**：在 `zh_TW/tools.json` 與 `en_US/tools.json` 新增對應之 3 個 `fs_tool.*` 語系鍵（`zh_TW` 保留「單次掃描上限」字樣以維持既有測試斷言），並移除 `fs_search.py` 硬編碼字串。
- **不做事項**：本工作包不擴張至 `src/pocket_agent/tools/fs.py` 與 `src/pocket_agent/core/turn_loop.py` 其他硬編碼提示（建議另行統一盤點邊界後再批次收斂）；不翻譯內部狀態前綴（如 `[ERROR]`、`[CONN_AUTH]`）與 Logging 訊息。
- **安全與相容性防護**：維持語系檔相對路徑、鍵值集合與 `{佔位符}` 100% 對稱，不遺留孤兒鍵。
- **對應回歸測試**：`tests/test_i18n.py`、`tests/test_search_index_and_finder.py`。

---

### 3.3 Phase 3：P2／P3 可選共用流程精簡

> 本階段以「降低未來同步修改漏改風險與維護成本」為目標，非行數刪除配額。

#### WP-3.1：MySQL／MSSQL 唯讀工具生命週期與連線參數共用收斂 — ✅ 已完成

- **優先級與階段**：P2 ／ Phase 3
- **修改範圍**：`mcp_servers/_shared/db_base.py`、`mcp_servers/mysql/tools/_common.py`、`mcp_servers/mssql/tools/_common.py`（第二子步驟評估：`mcp_servers/mysql/adapter.py` 與 `mcp_servers/mssql/adapter.py`）
- **已確認根因**：
  1. `mysql/tools/_common.py` 與 `mssql/tools/_common.py` 的 `format_*_error` 與 `run_readonly_tool` 幾乎完全對稱。
  2. 更明顯的重複位於 `mysql/adapter.py`（第 116–210 行）與 `mssql/adapter.py`（第 125–219 行）中近百行高度相似的 `resolve_connection_params()` 與 `format_audit_target()`。
- **最小修改設計**：
  1. 於 `mcp_servers/_shared/db_base.py` 抽出共用錯誤格式化與唯讀工具執行樣板（Template Method），個別模組保留驅動、逾時、SQL 方言守衛、目標解析與語系鍵。
  2. 評估後於次步驟抽出共用的連線參數解析／稽核目標組裝輔助函式，差異（如 MSSQL 的 `allow_backslash=True` 與自訂使用者正則）以明確參數傳入。
- **不做事項**：首階段不強行合併 `mcp_servers/sqlite/tools/_common.py`（其本機檔案路徑限制與 PRAGMA 語意不同）；不改變 MCP 獨立啟動能力。
- **安全與相容性防護**：保留 `[CONN_AUTH]`、`[ERROR]` 前綴、機密遮罩、強制唯讀交易與 `finally` 階段之 `close_safely()`。
- **對應回歸測試**：`tests/test_mysql_mcp.py`、`tests/test_mssql_mcp.py`、`tests/test_sqlite_mcp.py`。

#### WP-3.2：LLM 引擎重複樣板收斂 — ⏸ 暫不執行（延後評估）

- **優先級與階段**：P3 ／ Phase 3
- **修改範圍**：`src/pocket_agent/engines/openai_engine.py`、`src/pocket_agent/engines/openai_siwc_engine.py`，以及評估 `src/pocket_agent/engines/chat_engine.py` 與其子類（`azure_engine.py`、`sambanova_engine.py`、`gemini_engine.py`、`ollama_engine.py`、`opencode_engine.py`、`mistral_engine.py`、`groq_engine.py`、`cerebras_engine.py`）
- **已確認根因**：
  1. `OpenAIResponsesEngine` 與其子類 `OpenAISiwcEngine` 的模型視窗回應解析邏輯一字不差。
  2. `azure_engine.py` 與 `sambanova_engine.py` 全檔高度一致；多個 `StandardChatCompletionsEngine` 子類亦重複撰寫幾乎相同的 `format_reasoning_param()` 與 `_build_extra_body()`。
- **最小修改設計**：
  1. 在 `OpenAIResponsesEngine` 抽私有輔助方法 `_extract_context_window_from_payload()` 供 `OpenAISiwcEngine` 複用（**不與 `chat_engine.py` 混用**，因兩者欄位與辨識優先序契約不同）。
  2. 評估在 `StandardChatCompletionsEngine` 以宣告式類別屬性（例如支援的 `reasoning_effort` 集合、是否附帶 `reasoning_format="parsed"`）提供預設 `format_reasoning_param()` 與 `_build_extra_body()`，僅讓存在特例的 `OpenRouterEngine` 與 `GitHubCopilotEngine` 覆寫。
- **不做事項**：不污染 `BaseEngine`；不破壞 `EngineFactory` 顯式分派契約；不強行把所有供應商壓成巨型條件判斷。
- **安全與相容性防護**：逐一核對各供應商實際送出之 `extra_body` 欄位與 `reasoning_effort` 白名單不可改變。
- **對應回歸測試**：依實際調整模組執行對應引擎測試與 `tests/test_agent_resilience.py`。

---

## 4. 風險控制、架構守衛與專案規範核對

所有工作包實作時必須通過下列硬性檢查：

- **安全與確認邊界**：確認回呼僅於 `decision is True` 時放行（`fail-closed`）；敏感會話禁用磁碟索引且不得落盤；保留憑證加密與 HMAC-SHA256 會話格式向下相容。
- **架構分層守衛**：遵守 `tests/test_architecture_layering.py`（非 `frontend/` 禁匯入 `frontend`、`system` 禁越層、`tools` 禁跨 `engines`／`extensions`），不得為圖方便濫增 `ALLOWED_EXCEPTIONS`。
- **精簡測試替身與 `monkeypatch` 相容**：讀取新屬性採 `getattr(..., default)`；安全判定採 `is True`；維持 `pocket_agent.core.agent.*` 動態解析契約與既有 `subprocess.run` patch 相容性。
- **多語系規範**：主程式使用 `pocket_agent.system.i18n.t()`，隨附 MCP 使用 `mcp_servers._shared.t()`，不寫死顯示文字、不遺留孤兒鍵。
- **跨平台與打包**：須同時兼顧 Windows／macOS／Linux 與原始碼、Modern Portable、PyInstaller 三種打包模式。
- **回退策略**：每個工作包獨立 Commit／PR，可單獨回退；不預先導入無立即需求之 Feature Flag 或第三方依賴。

---

## 5. 標準驗證命令（`cmd.exe`）

> 下列命令**目前均未執行**。依據 [PROJECT_INSTRUCTIONS.md](../PROJECT_INSTRUCTIONS.md) 第 6.2 節，在未啟用隔離沙盒或未獲授權前，請由使用者於 `cmd.exe` 手動執行（前提為 `venv` 已安裝 `requirements-dev.txt`）。

### 5.1 全套基準驗證

```cmd
venv\Scripts\python.exe -m ruff format --check .
venv\Scripts\python.exe -m ruff check .
venv\Scripts\python.exe scripts\check_imports.py src scripts --req requirements.in --ignore tiktoken
venv\Scripts\python.exe scripts\check_imports.py tests --req requirements.in --req requirements-dev.in
venv\Scripts\python.exe -m pytest tests/
```

### 5.2 各工作包局部回歸測試

| 工作包 | 建議局部測試命令 |
| :--- | :--- |
| `WP-1.1`、`WP-1.2`、`WP-1.4`、`WP-1.5` | `venv\Scripts\python.exe -m pytest tests/test_search_index_and_finder.py tests/test_rag_unified_index.py` |
| `WP-1.3` | `venv\Scripts\python.exe -m pytest tests/test_repo_map.py tests/test_capabilities.py` |
| `WP-2.1`、`WP-2.2` | `venv\Scripts\python.exe -m pytest tests/test_compaction.py tests/test_agent_resilience.py` |
| `WP-2.3` | `venv\Scripts\python.exe -m pytest tests/test_i18n.py tests/test_search_index_and_finder.py` |
| `WP-3.1` | `venv\Scripts\python.exe -m pytest tests/test_mysql_mcp.py tests/test_mssql_mcp.py tests/test_sqlite_mcp.py` |
| 文件與架構守衛 | `venv\Scripts\python.exe -m pytest tests/test_docs_links.py tests/test_architecture_layering.py tests/test_i18n.py` |
