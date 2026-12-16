# MongoDB 唯讀檢索與健康體檢 MCP 伺服器（`mongodb`）

本套件為 PocketAgent 隨附之遠端 MongoDB 結構探查、索引檢視、唯讀 `find`／`aggregate` 查詢、`queryPlanner` 執行計畫分析、零鎖定集合與 WiredTiger 健康體檢、`$indexStats` 未使用索引盤點、`$currentOp`、Replica Set／Oplog／Sharded Cluster 與慢查詢唯讀診斷 MCP 伺服器。透過官方 `pymongo`（延遲載入）建立唯讀設定連線，支援原始碼開發模式、Portable 免安裝版與單一執行檔（`--internal-mcp-server`）。

---

## 模組架構

遵循「共用基礎設施（`_shared/`）＋ 領域子套件（`mongodb/`）＋ 頂層薄入口（`mongodb_mcp.py`）」三層設計：

| 路徑 | 職責說明 |
| :--- | :--- |
| `mcp_servers/mongodb_mcp.py` | Stdio MCP 薄入口，維護啟動契約、`MAX_OUTPUT_CHARS` 與對外匯出清單 |
| `mcp_servers/mongodb/server.py` | 透過 `create_mcp_server("mongodb", REGISTRARS)` 組裝並註冊工具群組 |
| `mcp_servers/mongodb/adapter.py` | `MongoReadOnlyAdapter`：延遲載入 `pymongo`、憑證快取（10 分鐘 TTL）、分散欄位／URI 雙模式與 TLS |
| `mcp_servers/mongodb/query_guard.py` | `MongoQueryGuard`：聚合階段白名單（含遞迴子管線檢查）、封鎖 `$where`/`$function`、深度與 ReDoS 守衛 |
| `mcp_servers/mongodb/serializer.py` | `MongoDocumentSerializer`：遞迴敏感鍵遮罩（`SENSITIVE_COL_RE`）、BSON Binary 摘要與 12,000 字元串流截斷 |
| `mcp_servers/mongodb/tools/_common.py` | 共用 `db.collection` 解析、`run_readonly_tool` 樣板方法、權限判斷與遮罩錯誤封裝 |
| `mcp_servers/mongodb/tools/schema.py` | 資料庫／集合清單與集合選項、索引定義、抽樣型別推斷（零原始值外洩）工具 |
| `mcp_servers/mongodb/tools/query.py` | 結構化唯讀 `find`、`aggregate`（強制 `allowDiskUse=False`）與鎖定 `queryPlanner` 之執行計畫分析 |
| `mcp_servers/mongodb/tools/health.py` | 零鎖定集合健康體檢（WiredTiger 碎片、方向／篩選感知冗餘索引）與 `$indexStats` 零使用索引盤點 |
| `mcp_servers/mongodb/tools/ops.py` | `serverStatus`（WiredTiger Cache／Cursor）、`$currentOp`、Replica Set／Oplog／Sharding 與 `system.profile` 慢查詢工具 |

---

## 快速開始與 `mcp_config.yaml` 設定

在專案設定檔 `mcp_config.yaml` 的 `servers:` 區段加入以下設定（唯讀結構、體檢與統計工具可列入 `safe_read_tools`；可能含查詢條件片段的 `mongodb_inspect_current_ops` 與 `mongodb_inspect_slow_queries` 建議保留人工確認）：

```yaml
servers:
  mongodb:
    enabled: lazy
    transport: stdio
    command: python
    args: ["mcp_servers/mongodb_mcp.py"]
    safe_read_tools:
      - mongodb_list_databases
      - mongodb_list_collections
      - mongodb_describe_collection
      - mongodb_run_find_query
      - mongodb_run_aggregate
      - mongodb_explain_query
      - mongodb_inspect_health
      - mongodb_inspect_index_usage
      - mongodb_server_status
      - mongodb_replication_and_sharding_status
    env:
      MONGODB_HOST: ""                    # 選填：主機 IP、hostname 或逗號分隔 seedlist（留空將於執行時詢問）
      MONGODB_PORT: "27017"               # 選填：連接埠，預設 27017
      MONGODB_USER: ""                    # 選填：登入帳號（留空將於執行時詢問）
      MONGODB_PASSWORD: ""                # 選填：登入密碼（建議留空，於執行期安全輸入不落盤）
      MONGODB_DATABASE: ""                # 選填：預設資料庫名稱
      MONGODB_URI: ""                     # 選填：Atlas SRV 或複寫集連線字串（建議不含帳密，由上方安全注入）
      MONGODB_AUTH_SOURCE: "admin"        # 選填：認證資料庫，預設 admin
      MONGODB_AUTH_MECHANISM: ""          # 選填：如 SCRAM-SHA-256
      MONGODB_REPLICA_SET: ""             # 選填：Replica Set 名稱
      MONGODB_READ_PREFERENCE: "secondaryPreferred" # 選填：預設優先分流至 Secondary
      MONGODB_DIRECT_CONNECTION: ""       # 選填：設為 true 強制直連單一節點
      MONGODB_ALLOW_NO_AUTH: "false"      # 選填：僅限本機無認證開發環境設為 true
      MONGODB_CONNECT_TIMEOUT: "10"       # 連線與探索逾時秒數（3 ~ 60）
      MONGODB_QUERY_TIMEOUT_MS: "10000"   # 伺服器端 maxTimeMS 查詢逾時毫秒數（1000 ~ 60000）
      MONGODB_TLS: ""                     # 選填：true / false
      MONGODB_TLS_CA: ""                  # 選填：自訂 TLS CA 憑證檔案路徑
      MONGODB_TLS_ALLOW_INVALID_CERTS: "false" # 正式環境建議維持 false
```

---

## 工具清單速查（共 12 項工具）

| 工具名稱 | 建議列入 `safe_read_tools` | 用途說明 | 主要參數 |
| :--- | :---: | :--- | :--- |
| `mongodb_list_databases` | 是 | 列出可見資料庫與磁碟大小（無權限自動提示指定 `database`） | 無 |
| `mongodb_list_collections` | 是 | 列出目標庫（或所有非系統庫）集合，標註 `VIEW`／`TIMESERIES`／`CAPPED` | `database`（選填） |
| `mongodb_describe_collection` | 是 | 顯示 Validator、索引定義與抽樣欄位型別比例（絕不輸出原始文件值） | `collection`、`database`、`sample_size`（`0`~`500`） |
| `mongodb_run_find_query` | 是 | 執行唯讀 `find` 查詢（支援安全 Extended JSON、遞迴敏感遮罩與串流截斷） | `collection`、`filter`、`projection`、`sort`、`limit`、`skip`、`database`、`output_format` |
| `mongodb_run_aggregate` | 是 | 執行唯讀白名單 Aggregation Pipeline（強制 `allowDiskUse=False`） | `collection`、`pipeline`、`limit`、`database`、`output_format` |
| `mongodb_explain_query` | 是 | 分析 `find`／`aggregate` 純計畫（鎖定 `queryPlanner`），標記 `COLLSCAN`／`SORT`／`SHARD_MERGE` | `collection`、`query_type`、`filter`、`pipeline`、`sort`、`database` |
| `mongodb_inspect_health` | 是 | 零鎖定集合體檢：WiredTiger 碎片、平均文件大小、缺索引、過度索引與冗餘前綴索引 | `database`、`collection` |
| `mongodb_inspect_index_usage` | 是 | 透過 `$indexStats` 盤點零使用（Unused）索引與空間占用 | `database`、`collection`、`top_n` |
| `mongodb_server_status` | 是 | 查詢版本、拓撲、Uptime、連線水位、WiredTiger Cache／Dirty 與 `noTimeout` Cursor | 無 |
| `mongodb_inspect_current_ops` | **否** | 查詢 `$currentOp` 活動操作與等鎖情況（指令經遮罩並限長 200 字元） | `min_secs`、`waiting_for_lock_only` |
| `mongodb_replication_and_sharding_status` | 是 | 檢查 Replica Set 成員狀態／延遲／Oplog 視窗或 Sharded Cluster 分片／Jumbo Chunks | 無 |
| `mongodb_inspect_slow_queries` | **否** | 唯讀檢視 `profile: -1` 與 `system.profile` 慢查詢（絕不開啟或變更 Profiler） | `database`、`min_millis`、`top_n` |

---

## 獨立供外部 MCP Client（Claude／Antigravity）使用

加入 `--standalone`（或設定 `MCP_STANDALONE=1`）即可從公開 Tool Schema 自動剝除 `mongodb_*` 連線與 URI 參數、改由 `env` 讀取，並附帶標準 MCP `ToolAnnotations`：

```json
{
  "mcpServers": {
    "mongodb": {
      "command": "python",
      "args": ["D:/path/to/pocket-agent/mcp_servers/mongodb_mcp.py", "--standalone"],
      "env": {
        "MONGODB_HOST": "127.0.0.1",
        "MONGODB_PORT": "27017",
        "MONGODB_USER": "readonly_user",
        "MONGODB_PASSWORD": "your-password",
        "MONGODB_DATABASE": "app_db",
        "POCKET_AGENT_LANG": "zh_TW"
      }
    }
  }
}
```
