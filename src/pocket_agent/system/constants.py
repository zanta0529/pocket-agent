"""Pocket Agent 全域系統參數與限制常數中央管理模組 (System Constants & Limits)

本模組為專案中所有數值限制、緩衝區大小、超時時間及預算水位的單一權威來源 (Single Source of Truth)。
所有常數皆附帶設計意圖、適用之模型視窗規模 (特別針對 64k~128k 視窗) 以及安全防護說明。
"""

from dataclasses import dataclass

# ==============================================================================
# 1. 工具輸出字元上限 (Tool Output Character Limits)
# ==============================================================================
# 設計意圖：
# 限制單次工具執行後，回傳給 AI 模型上下文 (Context) 的純文字字元數上限。
# 12,000 字元約等同於 3,000 ~ 4,000 tokens (以 3~4 字元/token 保守計算)。
# 在 64k 視窗中僅佔約 5%，在 128k 視窗中僅佔約 2.5%，既能容納完整長設定檔與堆疊追蹤，
# 又絕不擠爆模型上下文預算。
# ==============================================================================
DEFAULT_TOOL_OUTPUT_CHARS = 12000
MAX_TOOL_OUTPUT_CHARS = 24000
MIN_TOOL_OUTPUT_CHARS = 500


# ==============================================================================
# 2. 作業系統子行程與管線排空緩衝區 (Process Buffer & Anti-DoS Limits)
# ==============================================================================
# 設計意圖：
# 在本機 (shell.py) 與遠端 (rhel_mcp.py) 執行 CLI 或 SSH 子行程時，
# 雙管線 (stdout/stderr) 串流並行排空的累積記憶體位元組上限。
# 超過此門檻時，系統會立即調用 proc.kill() 強制中止行程，杜絕惡意大檔或無窮迴圈
# 消耗主機 RAM 造成 DoS 攻擊。1 MB 緩衝區可充分容納常規編譯輸出與長日誌。
# ==============================================================================
DEFAULT_PROCESS_BUFFER_BYTES = 1024 * 1024  # 1 MB 安全串流排空上限
DEFAULT_PROCESS_READ_CHUNK_BYTES = 4096  # 4 KB: 子行程 stdout 單次讀取區塊大小
MAX_READ_FILE_BYTES = 10 * 1024 * 1024  # 10 MB: 本機讀檔保護底線，超過此大小拒絕直接讀入
MAX_IMAGE_INPUT_BYTES = 20 * 1024 * 1024  # 20 MB: /image 單張參考圖最大檔案大小
MAX_IMAGE_INPUT_COUNT = 10  # /image 單次請求最多允許的參考圖數量
MAX_FILE_SEARCH_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB: search_files 全文檢索時跳過的大檔閾值
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB: Web 工具爬取網頁時的最大 HTTP 接收大小

# 資料庫 MCP 健康檢查與安全熔斷限制 (Database MCP Health & Safety Guardrails)
DB_HEALTH_MAX_TABLES = 500  # 單次資料庫健康巡檢最多分析的資料表數量上限
MYSQL_CHECK_TABLE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB: MySQL CHECK TABLE 允許的最大單表容量上限
SQLITE_QUICK_CHECK_MAX_BYTES = 500 * 1024 * 1024  # 500 MB: SQLite PRAGMA quick_check 允許的最大檔案大小上限
DB_FRAGMENTATION_WARN_RATIO = 0.20  # 資料表空間碎片率預警水位 (20%)
DB_FRAGMENTATION_MIN_FREE_BYTES = 10 * 1024 * 1024  # 10 MB: 觸發資料表碎片率預警的最小閒置空間門檻
DB_AUTOINC_WARN_RATIO = 0.75  # 自動遞增 (AUTO_INCREMENT / IDENTITY) 欄位溢位預警水位 (75%)


# ==============================================================================
# 3. 原生檔案系統操作限制 (File System Limits)
# ==============================================================================
# 設計意圖：
# 控制原生檔案工具 (fs.py) 的檢索精度、預設切片與筆數限制。
# ==============================================================================
DEFAULT_READ_FILE_LINES = 500  # read_file 單次讀取的預設最大行數
LIST_DIR_DEFAULT_DEPTH = 2  # list_dir 預設目錄展開深度
LIST_DIR_MAX_DEPTH = 6  # list_dir 單次允許最大目錄展開深度（防深層樹 DoS）
LIST_DIR_MAX_ENTRIES = 500  # list_dir 單次最多列舉項目數上限
SCRATCH_NOTE_MAX_CHARS = 500_000  # write_scratch_note 單次寫入內容最大字元上限
DEFAULT_SEARCH_MAX_RESULTS = 100  # search_files 檔名或關鍵字檢索最多回傳筆數
DEFAULT_SEARCH_LINE_MAX_CHARS = 500  # search_files 全文檢索單行命中顯示的最大字元上限
TIME_MACHINE_BACKUP_MAX_BYTES = 20 * 1024 * 1024  # 20 MB: 檔案修改前時光機備份上限
BACKUP_FILENAME_MAX_NAME_CHARS = 120  # 時光機備份檔名保留原檔名上限（預留 Windows MAX_PATH 260 與前綴空間）
LINE_ENDING_SNIFF_BYTES = 64 * 1024  # 64 KB: _detect_line_ending 偵測換行風格之檔頭取樣上限
USER_DATA_DIR_NAME = ".pocket-agent"  # 使用者資料根目錄名稱 (~/.pocket-agent)
DEFAULT_SKILL_RESOURCE_LIST_LIMIT = 20  # use_skill 提示中最多列出的頂層附屬資源項目數
TOOL_NOT_FOUND_PREFIX = "[NOT_FOUND]"  # 唯讀探測工具查無目標時的不可翻譯內部狀態前綴
TOOL_OVERWRITE_REQUIRED_PREFIX = "[OVERWRITE_REQUIRED]"  # 自動編輯覆寫既有檔案需顯式 overwrite=true 之內部前綴
TOOL_TARGET_NOT_FOUND_PREFIX = "[TARGET_NOT_FOUND]"  # replace_file_content 查無相符目標之不可翻譯內部狀態前綴
REPLACE_SCOPE_DRIFT_LINES = 20  # replace_file_content 在指定行數範圍附近容許自動對齊的最大上下行數偏移
REPLACE_DIAGNOSTIC_MAX_MATCHES = 5  # replace_file_content 回報實際行號診斷時最多列出的位置數量
BINARY_SNIFF_BYTES = 8192  # search_files 判定純文字檔時讀取檔頭檢查 Null-byte 之位元組數
SEARCH_FTS_THRESHOLD_FILES = 300  # 門檻自動啟用：可搜尋檔案數超過此值時啟用 SQLite FTS5 Trigram 索引
SEARCH_FTS_MAX_FILE_BYTES = 512 * 1024  # 512 KB: 單檔寫入 FTS5 Trigram 索引上限（大檔仍由 Stage 2 補掃）
SEARCH_FTS_MAX_INDEXED_FILES = 10_000  # 單一 FTS5 Trigram 索引最多納管之純文字檔案數上限
SEARCH_FTS_MAX_DB_SIZE_MB = 64  # FTS5 Trigram 索引資料庫容量配額上限 (MB)
SEARCH_FTS_SYNC_BUDGET_SEC = 5.0  # 單次同步建立 FTS5 索引的時間預算上限（逾時由 Stage 2 補掃）
SEARCH_FTS_LAST_SEEN_TOUCH_INTERVAL_SEC = 3600.0  # 1 小時內已更新過 last_seen 的未變更索引列不重複寫入
SEARCH_MAX_SCAN_FILES = 20_000  # 單次 os.walk 掃描檔案數防護上限（防範超大工作區 DoS）
SEARCH_MAX_REGEX_LENGTH = 500  # search_files 正規表示式最大長度上限（防範異常模式與 ReDoS）
SEARCH_MAX_REGEX_LINE_CHARS = 10_000  # search_files 正規表示式單行比對最大字元切片上限
PATH_COMPLETION_MAX_SCAN_ENTRIES = 8_000  # 單次遞迴建置路徑補全快取的最大項目數（檔案＋目錄）
PATH_COMPLETION_MAX_RESULTS = 50  # 遞迴模糊路徑補全單次最多回傳之候選項目數
PATH_COMPLETION_CACHE_TTL_SEC = 5.0  # 工作區路徑補全記憶體快取有效秒數（TTL）
PATH_COMPLETION_SCAN_BUDGET_SEC = 0.25  # 單次建置路徑補全快取之時間預算上限（秒）
EDIT_RECOVERY_MAX_CANDIDATES = 2  # replace_file_content 失敗時最多回傳之結構化候選區間數
EDIT_RECOVERY_MAX_PAYLOAD_CHARS = 3_600  # Edit Recovery JSON 荷載最大字元上限
EDIT_RECOVERY_MAX_FILE_CHARS = 1_000_000  # Edit Recovery 分析單檔最大字元上限
EDIT_RECOVERY_MAX_SEARCH_CHARS = 8_000  # Edit Recovery 分析搜尋字串最大字元上限
EDIT_RECOVERY_MAX_SEARCH_LINES = 40  # Edit Recovery 分析搜尋字串與候選正文最大行數上限
EDIT_RECOVERY_MAX_COMPARISONS = 100_000  # Edit Recovery 非空行比對次數預算上限
EDIT_RECOVERY_MAX_FUZZY_COMPARISONS = 2_000  # Edit Recovery 詞彙相似度比對次數預算上限
EDIT_RECOVERY_MIN_SIGNAL_CHARS = 8  # Edit Recovery 搜尋字串所需最少有效辨識字元數


# ==============================================================================
# 4. 網路與外部請求限制 (Network & Crawler Limits)
# ==============================================================================
# 設計意圖：
# 控制爬蟲、網頁讀取與搜尋引擎查詢的重定向、超時與字元長度。
# ==============================================================================
DEFAULT_NETWORK_TIMEOUT_SEC = 15.0  # HTTP 請求逾時秒數
DEFAULT_MAX_REDIRECTS = 5  # 防範重新導向循環 (Redirect Loop) 的跳轉次數上限
DEFAULT_WEB_CONTENT_MAX_CHARS = 15000  # read_url_content 抽取純文字後回傳模型的字元上限
DEFAULT_WEB_SEARCH_MAX_RESULTS = 5  # search_web 預設擷取的搜尋結果筆數上限
DEFAULT_WEB_FALLBACK_MAX_RESULTS = 3  # HTTP 404 自動退避搜尋時擷取的建議結果筆數上限
DEFAULT_WEB_STREAM_CHUNK_BYTES = 8192  # Web 工具串流讀取單次區塊大小 (8 KB)
DEFAULT_ALLOWED_SSRF_DOMAINS: tuple[str, ...] = (
    "github.com",
    "raw.githubusercontent.com",
)  # 預設允許企業代理解析之受信任網域
DEFAULT_STREAM_READ_TIMEOUT_SEC = 120.0  # LLM SSE 串流單區塊最大閒置讀取逾時秒數
DEFAULT_LOCAL_STREAM_READ_TIMEOUT_SEC = 300.0  # 本機推論（Ollama / loopback）串流讀取逾時秒數
DEFAULT_HIGH_REASONING_STREAM_TIMEOUT_SEC = 300.0  # 高推理強度（reasoning_effort="high"）首段思考期串流逾時秒數
MIN_STREAM_READ_TIMEOUT_SEC = 15.0  # 使用者自訂串流讀取／閒置逾時最小允許秒數
MAX_STREAM_READ_TIMEOUT_SEC = 1800.0  # 使用者自訂串流讀取／閒置逾時最大允許秒數
DEFAULT_HTTP2_ENABLED = False  # 預設採 HTTP/1.1 連線池；使用者可透過 system.http2 切換 HTTP/2
DEFAULT_CODEX_WEBSOCKET_ENABLED = True  # Codex OAuth 預設採 WebSocket 串流以繞過企業 Proxy HTTP 緩衝
CODEX_WEBSOCKET_BETA_HEADER = "responses_websockets=2026-02-06"  # Codex Responses WebSocket 協定協商標頭
CODEX_WEBSOCKET_PING_INTERVAL_SEC = 25.0  # Codex WebSocket 主動 PING 保活間隔秒數
DEFAULT_SDK_MAX_RETRIES = 0  # 停用 OpenAI SDK 內層靜默重試，統一由 TurnLoopRunner 控管
TCP_KEEPALIVE_IDLE_SEC = 30  # TCP Keep-Alive 開始探測前之閒置秒數
TCP_KEEPALIVE_INTERVAL_SEC = 10  # TCP Keep-Alive 探測封包間隔秒數
TCP_KEEPALIVE_COUNT = 6  # TCP Keep-Alive 判定斷線前之最大探測次數

# 網站與網路診斷 MCP (netdiag) 限流與安全常數
NETDIAG_DEFAULT_TIMEOUT_SEC = 10.0  # netdiag 單階段預設逾時秒數
NETDIAG_MIN_TIMEOUT_SEC = 3.0  # netdiag 允許設定的最小逾時秒數
NETDIAG_MAX_TIMEOUT_SEC = 15.0  # netdiag 允許設定的最大逾時秒數
NETDIAG_MAX_SAMPLES = 3  # netdiag 單次呼叫最多採樣次數
NETDIAG_MAX_HEADER_VALUE_CHARS = 512  # netdiag 單一回應標頭值顯示上限
NETDIAG_DNS_MAX_NAMESERVERS = 4  # netdiag_dns_compare 單次最多比對之額外解析器數量
NETDIAG_DNS_MAX_CNAME_HOPS = 10  # netdiag DNS CNAME 鏈追蹤最大跳數
NETDIAG_DEFAULT_ALLOWED_PORTS: tuple[int, ...] = (80, 443, 8080, 8443)  # netdiag 預設允許探測之連接埠
NETDIAG_CERT_EXPIRY_WARN_DAYS = 30  # netdiag TLS 憑證即將過期預警門檻天數

# 遠端 RHEL 維運巡檢 MCP (rhel_ops) 安全與逾時常數
RHEL_CREDS_CACHE_TTL_SEC = 600.0  # 執行期記憶體憑證快取閒置 TTL 秒數 (10 分鐘)
RHEL_DEFAULT_CONNECT_TIMEOUT_SEC = 10  # SSH 連線預設逾時秒數
RHEL_MIN_CONNECT_TIMEOUT_SEC = 3  # SSH 連線最小逾時秒數
RHEL_MAX_CONNECT_TIMEOUT_SEC = 60  # SSH 連線最大逾時秒數
RHEL_CMD_EXTRA_TIMEOUT_SEC = 15  # 未設定 RHEL_CMD_TIMEOUT 時於連線逾時外附加的指令執行寬限秒數
RHEL_MIN_CMD_TIMEOUT_SEC = 5  # 遠端診斷指令最小執行逾時秒數
RHEL_MAX_CMD_TIMEOUT_SEC = 120  # 遠端診斷指令最大執行逾時秒數
RHEL_MAX_BATCH_SERVICES = 10  # rhel_service_status 單次批次查詢服務數量上限
RHEL_MAX_CERT_FILES = 30  # rhel_cert_expiry 單次憑證到期巡檢最多掃描檔案數
RHEL_MAX_CHECK_PATHS = 15  # rhel_check_paths 單次批次探測路徑數量上限
RHEL_MAX_PKG_CONFIG_FILES = 50  # rhel_package_info 單次查詢 RPM 宣告設定檔路徑數上限
RHEL_MAX_EXTRA_ALLOWED_PATHS = 20  # RHEL_EXTRA_ALLOWED_PATHS 最多解析的額外白名單前綴數量上限

# 遠端 Windows RDP 視覺與巡檢 MCP (win_rdp) 快取、逾時、解析度與驗證常數
WIN_RDP_CREDS_CACHE_TTL_SEC = 600.0  # 執行期記憶體憑證快取閒置 TTL 秒數 (10 分鐘)
WIN_RDP_DEFAULT_TIMEOUT_SEC = 60  # RDP 視窗連線與剪貼簿通道預設逾時秒數
WIN_RDP_MIN_TIMEOUT_SEC = 5  # RDP 逾時最小允許秒數
WIN_RDP_MAX_TIMEOUT_SEC = 60  # RDP 逾時最大允許秒數
WIN_RDP_DEFAULT_WIDTH = 1280  # 遠端桌面視窗預設寬度
WIN_RDP_DEFAULT_HEIGHT = 800  # 遠端桌面視窗預設高度
WIN_RDP_MIN_WIDTH = 640  # 遠端桌面視窗最小寬度
WIN_RDP_MAX_WIDTH = 3840  # 遠端桌面視窗最大寬度
WIN_RDP_MIN_HEIGHT = 480  # 遠端桌面視窗最小高度
WIN_RDP_MAX_HEIGHT = 2160  # 遠端桌面視窗最大高度
WIN_RDP_DEFAULT_AUTH_LEVEL = 2  # 預設啟用 RDP 伺服器憑證驗證警告（0=忽略驗證, 1=嚴格拒絕, 2=警示）

# 瀏覽器自動化 MCP (browser) 逾時、捲動與安全限制常數
BROWSER_DEFAULT_TIMEOUT_MS = 15_000  # Playwright 頁面與定位器預設操作逾時 (毫秒)
BROWSER_MIN_TIMEOUT_MS = 3_000  # 瀏覽器操作逾時最小允許值 (毫秒)
BROWSER_MAX_TIMEOUT_MS = 60_000  # 瀏覽器操作逾時最大允許值 (毫秒)
BROWSER_WAIT_DEFAULT_TIMEOUT_SEC = 10.0  # browser_wait 預設等待秒數
BROWSER_WAIT_MIN_TIMEOUT_SEC = 1.0  # browser_wait 最小等待秒數
BROWSER_WAIT_MAX_TIMEOUT_SEC = 30.0  # browser_wait 最大等待秒數
BROWSER_SCROLL_DEFAULT_PX = 600  # browser_scroll 預設垂直捲動像素
BROWSER_SCROLL_MIN_PX = 100  # browser_scroll 最小垂直捲動像素
BROWSER_SCROLL_MAX_PX = 3_000  # browser_scroll 最大垂直捲動像素
BROWSER_SNAPSHOT_MAX_LABEL_CHARS = 80  # browser_snapshot 單一互動元素標籤最大字元數
BROWSER_MAX_TRACKED_DIALOGS = 20  # 單次工作階段最多保留的瀏覽器原生對話框紀錄數

# 遠端 MySQL / MariaDB 唯讀檢索 MCP (mysql) 連線、逾時與維運診斷常數
MYSQL_CREDS_CACHE_TTL_SEC = 600.0  # 執行期記憶體憑證快取閒置 TTL 秒數 (10 分鐘)
MYSQL_DEFAULT_CONNECT_TIMEOUT_SEC = 10  # MySQL 連線預設逾時秒數
MYSQL_MIN_CONNECT_TIMEOUT_SEC = 3  # MySQL 連線最小逾時秒數
MYSQL_MAX_CONNECT_TIMEOUT_SEC = 60  # MySQL 連線最大逾時秒數
MYSQL_DEFAULT_QUERY_TIMEOUT_MS = 10_000  # MySQL 伺服器端單次查詢最大執行毫秒數 (MAX_EXECUTION_TIME)
MYSQL_MIN_QUERY_TIMEOUT_MS = 1_000  # MySQL 查詢逾時最小允許毫秒數
MYSQL_MAX_QUERY_TIMEOUT_MS = 60_000  # MySQL 查詢逾時最大允許毫秒數
MYSQL_PROCESSLIST_MAX_ROWS = 50  # mysql_inspect_processlist 單次最多回傳之連線工作列數
MYSQL_PROCESSLIST_INFO_MAX_CHARS = 200  # mysql_inspect_processlist 單筆 SQL INFO 摘要最大字元數

# 遠端 Microsoft SQL Server 唯讀檢索 MCP (mssql) 連線、逾時與維運診斷常數
MSSQL_CREDS_CACHE_TTL_SEC = 600.0  # 執行期記憶體憑證快取閒置 TTL 秒數 (10 分鐘)
MSSQL_DEFAULT_CONNECT_TIMEOUT_SEC = 10  # MSSQL 登入連線預設逾時秒數
MSSQL_MIN_CONNECT_TIMEOUT_SEC = 3  # MSSQL 登入連線最小逾時秒數
MSSQL_MAX_CONNECT_TIMEOUT_SEC = 60  # MSSQL 登入連線最大逾時秒數
MSSQL_DEFAULT_QUERY_TIMEOUT_SEC = 15  # MSSQL 單次查詢執行預設逾時秒數
MSSQL_MIN_QUERY_TIMEOUT_SEC = 3  # MSSQL 單次查詢執行最小逾時秒數
MSSQL_MAX_QUERY_TIMEOUT_SEC = 120  # MSSQL 單次查詢執行最大逾時秒數
MSSQL_DEFAULT_LOCK_TIMEOUT_MS = 5_000  # MSSQL 預設鎖等待逾時毫秒數 (SET LOCK_TIMEOUT)
MSSQL_MIN_LOCK_TIMEOUT_MS = 1_000  # MSSQL 鎖等待最小逾時毫秒數
MSSQL_MAX_LOCK_TIMEOUT_MS = 30_000  # MSSQL 鎖等待最大逾時毫秒數
MSSQL_ACTIVE_REQUESTS_MAX_ROWS = 50  # mssql_inspect_active_requests 單次最多回傳筆數
MSSQL_ACTIVE_REQUESTS_INFO_MAX_CHARS = 200  # mssql_inspect_active_requests 單筆 SQL 摘要最大字元數
MSSQL_MISSING_INDEX_DEFAULT_TOP = 20  # mssql_inspect_missing_indexes 預設回傳缺索引筆數
MSSQL_MISSING_INDEX_MAX_TOP = 50  # mssql_inspect_missing_indexes 最大回傳缺索引筆數
MSSQL_BACKUP_WARN_DAYS = 7  # mssql_backup_and_ag_status 完整備份超過天數之預警門檻

# 遠端 MongoDB 唯讀檢索與維運診斷 MCP (mongodb) 連線、逾時與體檢常數
MONGODB_CREDS_CACHE_TTL_SEC = 600.0  # 執行期記憶體憑證快取閒置 TTL 秒數 (10 分鐘)
MONGODB_DEFAULT_CONNECT_TIMEOUT_SEC = 10  # MongoDB 連線與節點探索預設逾時秒數
MONGODB_MIN_CONNECT_TIMEOUT_SEC = 3  # MongoDB 連線最小逾時秒數
MONGODB_MAX_CONNECT_TIMEOUT_SEC = 60  # MongoDB 連線最大逾時秒數
MONGODB_DEFAULT_QUERY_TIMEOUT_MS = 10_000  # MongoDB 伺服器端單次查詢預設 maxTimeMS (毫秒)
MONGODB_MIN_QUERY_TIMEOUT_MS = 1_000  # MongoDB 查詢逾時最小允許毫秒數
MONGODB_MAX_QUERY_TIMEOUT_MS = 60_000  # MongoDB 查詢逾時最大允許毫秒數
MONGODB_FIND_DEFAULT_LIMIT = 50  # mongodb_run_find_query / aggregate 預設回傳文件上限
MONGODB_FIND_MAX_LIMIT = 500  # mongodb_run_find_query / aggregate 單次最大回傳文件數
MONGODB_FIND_MAX_SKIP = 100_000  # mongodb_run_find_query 最大允許 skip 偏移量（防深分頁 DoS）
MONGODB_SCHEMA_SAMPLE_DEFAULT = 100  # mongodb_describe_collection 預設結構推斷抽樣文件數
MONGODB_SCHEMA_SAMPLE_MAX = 500  # mongodb_describe_collection 最大結構推斷抽樣文件數
MONGODB_MAX_PIPELINE_STAGES = 20  # mongodb_run_aggregate 單次管線最大階段數上限
MONGODB_MAX_QUERY_DEPTH = 12  # 查詢／管線 JSON 與文件遮罩遞迴最大深度上限
MONGODB_MAX_REGEX_LENGTH = 500  # 查詢 $regex 模式最大字元長度（防 ReDoS）
MONGODB_CURRENT_OP_MAX_ROWS = 50  # mongodb_inspect_current_ops 單次最多回傳活動操作數
MONGODB_CURRENT_OP_INFO_MAX_CHARS = 200  # 單筆活動操作／慢查詢指令摘要最大字元數
MONGODB_INDEX_USAGE_DEFAULT_TOP = 20  # mongodb_inspect_index_usage 預設回傳筆數
MONGODB_INDEX_USAGE_MAX_TOP = 50  # mongodb_inspect_index_usage 最大回傳筆數
MONGODB_SLOW_QUERY_DEFAULT_TOP = 20  # mongodb_inspect_slow_queries 預設回傳筆數
MONGODB_SLOW_QUERY_MAX_TOP = 50  # mongodb_inspect_slow_queries 最大回傳筆數
MONGODB_AVG_DOC_SIZE_WARN_BYTES = 2 * 1024 * 1024  # 2 MB: 集合平均文件大小偏大預警門檻
MONGODB_LARGE_COLL_MIN_DOCS = 10_000  # 缺少次級索引預警之大型集合最小文件數門檻
MONGODB_MAX_INDEXES_WARN = 10  # 單一集合索引數量偏高預警門檻
MONGODB_WT_CACHE_WARN_RATIO = 0.80  # WiredTiger Cache 使用率預警水位 (80%)
MONGODB_WT_DIRTY_WARN_RATIO = 0.05  # WiredTiger Cache Dirty 比例預警水位 (5%)
MONGODB_OPLOG_WARN_HOURS = 24.0  # Replica Set Oplog 保留時間視窗低於 24 小時預警門檻

# 本機 SQLite 唯讀檢索與維運診斷 MCP (sqlite) 逾時、快取與統計常數
SQLITE_CREDS_CACHE_TTL_SEC = 600.0  # 執行期記憶體 DB_PATH 快取閒置 TTL 秒數 (10 分鐘)
SQLITE_DEFAULT_QUERY_TIMEOUT_SEC = 15  # SQLite progress_handler 單次查詢預設逾時秒數
SQLITE_MIN_QUERY_TIMEOUT_SEC = 1  # SQLite 單次查詢最小允許逾時秒數
SQLITE_MAX_QUERY_TIMEOUT_SEC = 120  # SQLite 單次查詢最大允許逾時秒數
SQLITE_DEFAULT_BUSY_TIMEOUT_SEC = 5  # SQLite 唯讀連線預設 busy_timeout 秒數
SQLITE_MIN_BUSY_TIMEOUT_SEC = 1  # SQLite 連線最小 busy_timeout 秒數
SQLITE_MAX_BUSY_TIMEOUT_SEC = 30  # SQLite 連線最大 busy_timeout 秒數
SQLITE_FK_CHECK_MAX_VIOLATIONS = 50  # PRAGMA foreign_key_check 單次最多回傳孤兒紀錄筆數
SQLITE_QUICK_CHECK_MAX_ERRORS = 10  # PRAGMA quick_check / integrity_check 單次最多回傳錯誤項目數
SQLITE_TABLE_STATS_DEFAULT_TOP = 20  # sqlite_table_stats 預設回傳空間統計前幾名筆數
SQLITE_TABLE_STATS_MAX_TOP = 50  # sqlite_table_stats 最大回傳空間統計筆數
SQLITE_DBSTAT_MAX_BYTES = 500 * 1024 * 1024  # 500 MB: dbstat 全庫掃描安全熔斷上限
SQLITE_DBSTAT_MIN_WARN_BYTES = 1024 * 1024  # 1 MB: 觸發頁內膨脹／Overflow／過度索引預警之最小物件容量
SQLITE_OVERFLOW_WARN_RATIO = 0.15  # 單一物件 Overflow 頁佔比預警水位 (15%)
SQLITE_INTRA_PAGE_UNUSED_WARN_RATIO = 0.30  # 單一物件頁內未用空間佔比預警水位 (30%)
SQLITE_LOW_CARDINALITY_MIN_ROWS = 1000  # sqlite_stat1 觸發低區分度索引預警之最小估算資料列數
SQLITE_LOW_CARDINALITY_DUP_RATIO = 0.50  # 前導欄平均重複數佔資料列比例預警水位 (50%)

# GitHub Actions Job 日誌查詢 MCP (github) 下載與擷取上限常數
GITHUB_JOB_LOG_MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024  # 10 MB: Actions Job 原始日誌串流下載硬上限
GITHUB_JOB_LOG_DEFAULT_TAIL_LINES = 200  # github_get_workflow_job_logs 預設回傳尾端行數
GITHUB_JOB_LOG_MAX_TAIL_LINES = 1000  # github_get_workflow_job_logs 單次允許最大回傳行數

# 長期記憶 MCP (memory) 範圍容量與輸出上限常數
MEMORY_MAX_ENTRIES_PER_SCOPE = 200  # 單一記憶範圍 (workspace / global) 最多儲存筆數
MEMORY_MAX_KEY_CHARS = 120  # 單筆記憶鍵名最大字元數
MEMORY_MAX_VALUE_CHARS = 1000  # 單筆記憶內容最大字元數
MEMORY_DEFAULT_TOP_K = 5  # memory_search 預設回傳筆數
MEMORY_MAX_TOP_K = 20  # memory_search 單次最大回傳筆數
MEMORY_MAX_RETRIEVE_ITEMS = 50  # memory_retrieve_context 單次最大回傳筆數
MEMORY_MAX_FILE_BYTES = 512 * 1024  # 512 KB: 單一記憶 JSON 檔案大小上限
MEMORY_MAX_TRACKED_FILES = 8  # 單筆記憶最多自動追蹤雜湊的關聯檔案數
MEMORY_TRACKED_FILE_MAX_BYTES = 2 * 1024 * 1024  # 2 MB: 記憶雜湊追蹤單檔大小上限


# ==============================================================================
# 5. 上下文預算與溢出管理常數 (Context Budget & Spillover Defaults)
# ==============================================================================
# 設計意圖：
# 控制模型視窗、歷史高密度摘要壓縮、以及巨量日誌雙端切片溢出 (Spillover)。
# ==============================================================================
DEFAULT_CONTEXT_WINDOW = 128_000  # 未知模型時的保守保底視窗 (tokens)
DEFAULT_RESERVE_OUTPUT_TOKENS = 4096  # 預留給模型輸出與推理鏈的空間 (tokens)
DEFAULT_SAFETY_MARGIN_TOKENS = 1024  # 上下文估算誤差防範餘裕 (tokens)
DEFAULT_COMPACT_RATIO = 0.7  # 觸發清除舊工具輸出的水位 (佔有效預算之 70%)
DEFAULT_COMPACT_TARGET_RATIO = 0.6  # 清理後的目標降載水位 (佔有效預算之 60%)
DEFAULT_TOOL_OUTPUT_RATIO = 0.08  # 單筆工具輸出佔有效視窗之建議上限 (8%)
CHARS_PER_TOKEN_ESTIMATE = 3  # 無 tokenizer 時的保守字元/Token 換算比率
DEFAULT_KEEP_RECENT_OUTPUTS = 2  # 清除歷史時強制保留的原樣工具輸出筆數
DEFAULT_SPILLOVER_HEAD_CHARS = 1500  # 輸出溢出落盤時保留的前端啟動日誌字元數
DEFAULT_SPILLOVER_TAIL_CHARS = 1500  # 輸出溢出落盤時保留的尾端測試結論字元數
DEFAULT_FAILURE_CAPSULE_MAX_CHARS = 2400  # Spillover 失敗日誌精煉摘要字元上限
DEFAULT_COMPACTION_KEEP_MESSAGES = 6  # /compact 摘要時保留的最近對話訊息數
DEFAULT_REPO_MAP_BUDGET_TOKENS = 1024  # AST 鳥瞰地圖佔用的 Token 預算
REPO_MAP_MAX_SCAN_FILES = 2_000  # Repo Map 單次掃描之檔案數量防護上限
REPO_MAP_MEMORY_CACHE_MAX_ENTRIES = 32  # Repo Map 記憶體結果快取上限（避免長期工作區異動無限成長）
REPO_MAP_PAGERANK_DAMPING = 0.85  # Repo Map 跨檔引用圖 PageRank 阻尼係數
REPO_MAP_PAGERANK_ITERATIONS = 15  # Repo Map PageRank 固定疊代次數
REPO_MAP_PAGERANK_MAX_FILES = 300  # 建置跨檔引用圖的檔案數量上限
REPO_MAP_PAGERANK_HEAD_CHARS = 16_384  # Repo Map PageRank 匯入分析單檔最大讀取前綴字元數
REPO_MAP_MAX_REGEX_LINE_CHARS = 512  # Repo Map 非 Python 骨架正規表示式單行掃描最大前綴字元數
DEFAULT_RAG_TOP_K = 5  # 本機 FTS5 檢索預設回傳代碼片段數
MAX_RAG_TOP_K = 10  # 本機 FTS5 檢索最大片段數
DEFAULT_RAG_MAX_FILE_LINES = 2000  # 舊版 RAG 索引單檔行數常數（保留向下相容）
RAG_SNIPPET_MAX_CHARS = 240  # RAG 單筆命中片段顯示最大字元上限
RAG_SNIPPET_MAX_LINES = 3  # RAG 單筆命中片段最多擷取行數
ESTIMATED_IMAGE_TOKENS = 1_200  # 單張多模態圖片之保守 Token 估算值（取代 Base64 字元數除以 3）
ATTACHMENT_INLINE_MAX_CHARS = 12_000  # 附件直接內嵌全文的字元上限，超過時改走按需讀取參考模式
ATTACHMENT_INLINE_MAX_PDF_PAGES = 5  # 附件直接內嵌 PDF 的頁數上限，超過時改走按需分頁讀取
ATTACHMENT_REFERENCE_PREVIEW_CHARS = 1_500  # 按需參考附件附帶的開頭預覽字元數


# ==============================================================================
# 6. Agent 執行週期與日誌安全 (Agent Lifecycle & Safety)
# ==============================================================================
# 設計意圖：
# 控制工具呼叫輪次、調研防發散限制以及本機日誌自動輪轉大小。
# ==============================================================================
DEFAULT_MAX_TOOL_ROUNDS = 20  # 單次回合允許工具自主呼叫之最大輪次
DEFAULT_MAX_LINKED_DOCS_CHARS = 24000  # 啟動時 AGENTS.md / instructions.md 自動展開連結文件之總字元上限
VALID_REASONING_EFFORTS = ("auto", "high", "medium", "low", "none")  # 支援的推理強度選項
DEFAULT_REASONING_EFFORT = "auto"  # 預設交由模型／供應商自行決定，兼顧首字延遲與品質
AUTO_ROUTE_MODEL_SENTINEL = "auto-route"  # /model <provider> auto-route 快捷識別字
DEFAULT_AUTO_ROUTE_MAX_REPLANS = 3  # Auto-Route 單輪內部 Re-plan 次數上限（防乒乓迴圈）
DEFAULT_AUTO_ROUTE_PLANNER_MAX_ROUNDS = 25  # Auto-Route Planner 單階段唯讀探索輪次上限
DEFAULT_AUTO_ROUTE_EXECUTOR_MAX_ROUNDS = 50  # Auto-Route Executor 單階段輪次上限（含讀檔與多檔編輯）
AUTO_ROUTE_HANDOFF_TOOL = "handoff_to_executor"  # Planner 交棒給 Executor 之內部控制工具名稱
AUTO_ROUTE_REPORT_TOOL = "report_to_planner"  # Executor 內部回報 Planner 重規劃之工具名稱
AUTO_ROUTE_STEPS_TOOL = "update_plan_steps"  # Executor 即時更新交棒步驟進度之內部控制工具名稱
AUTO_ROUTE_MIN_TRACKED_STEPS = 2  # 交棒步驟數達此門檻時啟用即時進度更新工具（單一步驟免額外工具開銷）
AUTO_ROUTE_MAX_DISPLAY_STEPS = 12  # CLI 即時步驟樹最多展開列數（避免超出終端視窗高度）
DEFAULT_AUTO_ROUTE_MAX_REVIEWS = 2  # Auto-Route 單輪內部 Plan Review 次數上限（防乒乓迴圈）
DEFAULT_AUTO_ROUTE_REVIEW_INTERVAL = 8  # Executor 連續執行達此次數仍未完成時觸發中段進度審查（0 停用）
DEFAULT_AUTO_ROUTE_REVIEW_MAX_ROUNDS = 8  # Plan Review 單階段唯讀審查輪次上限
VALID_AUTO_ROUTE_FINAL_REVIEWS = ("auto", "always", "off")  # 結尾一致性審查模式選項
DEFAULT_AUTO_ROUTE_FINAL_REVIEW = "auto"  # 預設僅於複雜變更任務結束後觸發結尾一致性審查
DEFAULT_AUTO_ROUTE_FINAL_REVIEW_MIN_ROUNDS = 6  # auto 模式下觸發結尾審查之 Executor 最小工具輪次
DEFAULT_AUTO_ROUTE_FINAL_REVIEW_MIN_STEPS = 4  # auto 模式下觸發結尾審查之最小計畫步驟數
DEFAULT_AUTO_ROUTE_FINAL_REVIEW_MIN_FILES = 2  # auto 模式下觸發結尾審查之最小實際異動檔案數
VALID_AUTO_ROUTE_SUBAGENT_ROLES = ("executor", "planner")
DEFAULT_AUTO_ROUTE_SUBAGENT_ROLE = "executor"
MCP_ACTIVATE_TOOL = "activate_mcp_server"  # 按需熱掛載 Lazy MCP 伺服器之內建工具名稱
PLANNER_EXECUTOR_MCP_PREVIEW_LIMIT = 60  # Planner 階段告知 Executor 專屬 MCP 工具清單之單伺服器最大預覽數
GOAL_PROMPT_PREFIX = "[System] 使用者啟動了 /goal 指令。"  # /goal 展開提示詞固定前綴（供標題與歷史回放識別）
GOAL_TARGET_HEADER = "終極目標：\n"  # /goal 展開提示詞之目標本文分隔標記
DEFAULT_MAX_STREAM_RETRIES = 3  # 串流連線異常時允許之最大重試次數
DEFAULT_STREAM_RETRY_BASE_SEC = 1.5  # 串流重試之指數退避基礎秒數
DEFAULT_MAX_TRUNCATED_TURNS = 2  # 串流因輸出長度上限被截斷時自動續接之次數上限
DEFAULT_GIT_SNAPSHOT_ENABLED = True  # 會話啟動時是否於靜態前綴注入一次性唯讀 Git 快照
GIT_SNAPSHOT_TIMEOUT_SEC = 1.5  # Git 快照單一唯讀子指令逾時秒數
GIT_SNAPSHOT_MAX_STATUS_LINES = 10  # Git 快照最多呈現的變更檔案行數
GIT_SNAPSHOT_MAX_COMMITS = 5  # Git 快照最多呈現的近期提交筆數
DEFAULT_HOOK_TIMEOUT_SEC = 30  # Lifecycle Hook 預設逾時秒數
HOOK_ENV_LIMIT_WINDOWS = 8191  # Windows cmd.exe 繼承環境變數安全長度上限
HOOK_ENV_LIMIT_POSIX = 16384  # POSIX 環境變數安全長度上限
HOOK_PIPE_CAPTURE_MAX_BYTES = 64 * 1024  # Hook 單一輸出管線記憶體保留位元組上限
HOOK_OUTPUT_MAX_CHARS = 4000  # Hook 回饋注入上下文之最大字元上限
DEFAULT_OPERATION_DRAIN_TIMEOUT_SEC = 2.0  # CLI run_operation 取消與收尾時最大允許等待秒數
VALID_TOOL_PROFILES = ("auto", "full", "minimal", "nano")  # /tune 工具表面與精簡配置檔選項
DEFAULT_TOOL_PROFILE = "auto"  # 預設依模型視窗自動選取配置檔
TOOL_PROFILE_SMALL_WINDOW_THRESHOLD = 32_768  # 啟用 minimal 工具配置檔之視窗上限門檻
TOOL_PROFILE_NANO_WINDOW_THRESHOLD = 16_384  # 啟用 nano 極簡工具配置檔之視窗上限門檻
HEADLESS_EXIT_OK = 0  # pocket run 成功結束碼
HEADLESS_EXIT_ERROR = 1  # pocket run 執行／驗證錯誤結束碼
HEADLESS_EXIT_APPROVAL_REQUIRED = 2  # pocket run 觸發非互動確認攔截結束碼
HEADLESS_EXIT_INTERRUPTED = 130  # pocket run 遭使用者 Ctrl+C (SIGINT) 中斷之標準結束碼
HEADLESS_MCP_START_TIMEOUT_SEC = 30.0  # pocket run 啟動 MCP 伺服器之最長等待逾時秒數
HEADLESS_STDIN_MAX_CHARS = 100_000  # pocket run 管線 stdin 最大讀取字元上限
HEADLESS_JSON_SCHEMA_MAX_RETRIES = 2  # pocket run --json-schema 格式驗證失敗重試上限
DEFAULT_CLI_TIMEOUT_SEC = 60  # 本機 run_command 指令預設超時秒數
MAX_CLI_TIMEOUT_SEC = 600  # 本機 run_command 最長允許超時秒數 (10 分鐘)
DEFAULT_SANDBOX_MEMORY_BYTES = 2 * 1024 * 1024 * 1024  # Docker Shell 沙盒預設記憶體上限（2 GiB）
DEFAULT_SANDBOX_CPU_COUNT = 2  # Docker Shell 沙盒預設 CPU 數量上限
DEFAULT_SANDBOX_PIDS_LIMIT = 256  # Docker Shell 沙盒容器程序數上限
DEFAULT_SANDBOX_TMPFS_BYTES = 64 * 1024 * 1024  # Docker Shell 沙盒 /tmp 上限（64 MiB）
WEB_RESEARCH_CHECKPOINT_INTERVAL = 3  # 網路檢索觸發 Scratchpad 階段性筆記提醒之間隔次數
WEB_RESEARCH_SOFT_LIMIT = 5  # 網路檢索軟性收斂提醒閾值 (累計次數)
WEB_RESEARCH_HARD_LIMIT = 10  # 網路檢索硬性攔截上限 (累計次數)
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024  # 10 MB: 單日日誌滾動備份上限
LOG_BACKUP_COUNT = 3  # 單日日誌保留滾動備份份數
CLI_MAX_AUTH_RETRIES = 3  # CLI 金鑰密碼解鎖重試次數上限
DEFAULT_MAX_PARALLEL_SUBAGENTS = 3  # 平行子代理批次並發執行上限（防範觸發供應商 429 限流）
DEFAULT_MAX_BACKGROUND_SUBAGENTS = 3  # 同時執行中之背景唯讀子代理數量上限
DEFAULT_MAX_BACKGROUND_JOB_HISTORY = 20  # 記憶體保留之已完成／失敗／取消背景工作紀錄上限
DEFAULT_BG_CHECK_MAX_WAIT_SEC = 30  # check_background_subagent 單次最長阻塞等待秒數
DEFAULT_BG_JOB_TASK_PREVIEW_CHARS = 36  # /jobs 與背景清單中單列任務描述摘要截斷字元上限
DEFAULT_MAX_ACTIVE_SCHEDULES = 5  # 同時活躍／暫停中之會話排程數量上限
DEFAULT_MAX_SCHEDULE_HISTORY = 20  # 記憶體保留之已結束排程紀錄上限
SCHEDULE_MIN_DURATION_SEC = 5  # 單次延遲計時器最小秒數
SCHEDULE_MAX_DURATION_SEC = 86400 * 7  # 單次延遲計時器最大秒數（7 天）
SCHEDULE_CRON_DEFAULT_MAX_ITERATIONS = 10  # 週期 Cron 預設最大執行次數上限
SCHEDULE_CRON_MAX_ITERATIONS = 100  # 週期 Cron 允許設定的最大執行次數硬上限
SCHEDULE_CRON_JITTER_MAX_SEC = 5.0  # 非 exact_timing 週期排程最大隨機抖動秒數
SCHEDULE_PROMPT_PREVIEW_CHARS = 36  # 排程清單單列內容摘要截斷字元上限
CLI_MARKDOWN_STREAM_MAX_BLOCK_LINES = 20  # 段落級串流 Markdown 在非圍欄／非表格區無空行時之自動切段行數上限

# Housekeeping 與日誌／暫存／備份生命週期管理常數
DEFAULT_HOUSEKEEPING_TTL_DAYS = 7  # 暫存輸出、剪貼簿截圖、研究檢查點與孤兒備份預設保留天數
DEFAULT_HOUSEKEEPING_LOG_TTL_MULTIPLIER = 2  # 系統日誌 TTL 倍率（預設 14 天）
DEFAULT_HOUSEKEEPING_ACTIVE_BACKUP_TTL_MULTIPLIER = 4  # 時光機活躍備份 TTL 倍率（預設 28 天）
DEFAULT_HOUSEKEEPING_MAX_FILES = 100  # 單一暫存目錄允許保留的最大檔案數
DEFAULT_HOUSEKEEPING_MAX_SIZE_MB = 50  # 單一暫存目錄容量配額上限 (MB)
DEFAULT_HOUSEKEEPING_BACKUP_MAX_SIZE_MB = 200  # 時光機備份目錄總容量配額上限 (MB)
DEFAULT_HOUSEKEEPING_COOLDOWN_SECONDS = 86400  # 自動 Housekeeping 冷卻期 (24 小時)
DEFAULT_SANDBOX_TMP_STALE_SECONDS = 3600  # 1 小時：win-low-il 殘留 sandbox_tmp 判定過期門檻（防誤刪執行中指令）
DEFAULT_SESSION_PRUNE_DAYS = 30  # /prune 手動清理歷史對話預設天數門檻
DEFAULT_SESSION_PRUNE_KEEP = 20  # /prune 手動清理歷史對話預設保留最新筆數
DEFAULT_HOUSEKEEPING_SESSION_TTL_DAYS = (
    DEFAULT_SESSION_PRUNE_DAYS  # Housekeeping 自動清理過期歷史對話預設天數門檻（30 天）
)
DEFAULT_SESSION_TMP_STALE_SECONDS = 3600  # 1 小時：sessions/*.tmp 異常殘留原子寫入暫存檔過期門檻


# ==============================================================================
# 7. AI 模型供應商識別常數 (Model Provider Identifiers)
# ==============================================================================
# 設計意圖：
# 集中管理各 LLM 供應商的唯一標識字串，供 EngineFactory、組態設定與路由分派使用。
# ==============================================================================
PROVIDER_AZURE = "azure"
PROVIDER_CEREBRAS = "cerebras"
PROVIDER_GEMINI = "gemini"
PROVIDER_GEMINI_OAUTH = "gemini_oauth"
PROVIDER_GITHUB_COPILOT = "github-copilot"
PROVIDER_GROQ = "groq"
PROVIDER_MISTRAL = "mistral"
PROVIDER_OLLAMA = "ollama"
PROVIDER_OLLAMACLOUD = "ollamacloud"
PROVIDER_OPENAI = "openai"
PROVIDER_OPENAI_API = "openai-api"
PROVIDER_OPENAI_COMPATIBLE = "openai-compatible"
PROVIDER_OPENAI_SIWC = "openai_siwc"
PROVIDER_OPENCODE = "opencode"
PROVIDER_OPENROUTER = "openrouter"
PROVIDER_SAMBANOVA = "sambanova"


# ==============================================================================
# 8. OAuth 端點與 URL 常數 (OAuth Endpoints & URLs)
# ==============================================================================
# 設計意圖：
# 集中管理各 OAuth 供應商之授權與 Token 換發/重新整理端點 URL。
# ==============================================================================
DEFAULT_OPENAI_AUTH_URL = "https://auth.openai.com/oauth/authorize"
DEFAULT_OPENAI_TOKEN_URL = "https://auth.openai.com/oauth/token"
DEFAULT_GEMINI_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_GEMINI_TOKEN_URL = "https://oauth2.googleapis.com/token"

# GitHub Copilot Device Flow（採用 OpenCode 使用的 Copilot OAuth client 與服務端點）
GITHUB_COPILOT_CLIENT_ID = "Iv1.b507a08c87ecfe98"
GITHUB_COPILOT_DEVICE_CODE_URL = "https://github.com/login/device/code"
GITHUB_COPILOT_ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_COPILOT_TOKEN_URL = "https://api.github.com/copilot_internal/v2/token"
GITHUB_COPILOT_USER_URL = "https://api.github.com/copilot_internal/user"
GITHUB_COPILOT_BASE_URL = "https://api.githubcopilot.com"
GITHUB_COPILOT_AUTO_MODEL = "auto"
GITHUB_COPILOT_AUTO_MAX_FALLBACKS = 2
# 僅用於 api.githubcopilot.com；不得套用至 api.github.com REST／OAuth 端點。
DEFAULT_GITHUB_COPILOT_API_VERSION = "2026-08-01"
GITHUB_COPILOT_USER_AGENT = "PocketAgent"
GITHUB_COPILOT_EDITOR_VERSION = "vscode/1.99.0"
GITHUB_COPILOT_EDITOR_PLUGIN_VERSION = "copilot-chat/0.26.7"
GITHUB_COPILOT_INTEGRATION_ID = "vscode-chat"
GITHUB_COPILOT_REQUEST_TIMEOUT_SEC = 15.0
GITHUB_COPILOT_TOKEN_REFRESH_MARGIN_SEC = 60.0
GITHUB_COPILOT_DEFAULT_TOKEN_CACHE_SEC = 300.0
GITHUB_COPILOT_DEVICE_CODE_DEFAULT_INTERVAL_SEC = 5.0
GITHUB_COPILOT_DEVICE_CODE_DEFAULT_EXPIRES_SEC = 900.0
GITHUB_COPILOT_DEVICE_CODE_SLOW_DOWN_SEC = 5.0
GITHUB_COPILOT_MODEL_CACHE_TTL_SEC = 3600
GITHUB_COPILOT_QUOTA_CACHE_TTL_SEC = 60.0

# OpenAI 官方 Sign in with ChatGPT（刻意不開放覆寫端點，避免 token 被導向他處）
SIWC_ISSUER = "https://auth.openai.com"
SIWC_AUTH_URL = f"{SIWC_ISSUER}/api/accounts/authorize"
SIWC_TOKEN_URL = f"{SIWC_ISSUER}/api/accounts/oauth/token"
SIWC_JWKS_URL = f"{SIWC_ISSUER}/.well-known/jwks.json"
SIWC_DISCOVERY_URL = f"{SIWC_ISSUER}/.well-known/openid-configuration"
SIWC_RESOURCE = "https://api.openai.com/v1"
SIWC_RESOURCE_SCOPE = "resource.invoke"
SIWC_PLAN_SCOPE = "chatgpt.tokens.use.direct"
SIWC_REQUIRED_SCOPES: frozenset[str] = frozenset({SIWC_RESOURCE_SCOPE, SIWC_PLAN_SCOPE})
SIWC_SCOPE = f"openid profile email offline_access {SIWC_RESOURCE_SCOPE} {SIWC_PLAN_SCOPE}"
SIWC_DYNAMIC_CLIENT_ID = "dynamic_agent_client"
SIWC_DEFAULT_AGENT_NAME = "Pocket Agent"
SIWC_CALLBACK_PATH = "/auth/callback"
SIWC_LOGIN_TIMEOUT_SEC = 300
SIWC_HTTP_TIMEOUT_SEC = 15.0
SIWC_DISCOVERY_TIMEOUT_SEC = 5.0
SIWC_MODELS_TIMEOUT_SEC = 10.0

OAUTH_TOKEN_URLS: dict[str, str] = {
    PROVIDER_OPENAI: DEFAULT_OPENAI_TOKEN_URL,
    PROVIDER_GEMINI_OAUTH: DEFAULT_GEMINI_TOKEN_URL,
    "gemini-oauth": DEFAULT_GEMINI_TOKEN_URL,
}

OAUTH_AUTH_URLS: dict[str, str] = {
    PROVIDER_OPENAI: DEFAULT_OPENAI_AUTH_URL,
    PROVIDER_GEMINI_OAUTH: DEFAULT_GEMINI_AUTH_URL,
    "gemini-oauth": DEFAULT_GEMINI_AUTH_URL,
}


# ==============================================================================
# 9. 迴圈防發散、壓縮紀錄與子行程隔離常數 (Loop Guard, Ledger & Env Scrubbing)
# ==============================================================================
# 設計意圖：
# 集中管理重複工具呼叫偵測門檻、壓縮操作紀錄字元上限，以及子行程環境變數剝除清單。
# ==============================================================================
DIVERGENCE_WARN_REPEAT_COUNT = 2  # 連續相同工具與參數呼叫達此次數時注入收斂提醒
DIVERGENCE_STOP_REPEAT_COUNT = 3  # 連續相同工具與參數呼叫達此次數時主動中止迴圈
DIVERGENCE_REDUNDANT_READ_WARN_COUNT = 3  # 未修改同一檔案重疊區段重複讀取達此次數時注入警告
DIVERGENCE_REDUNDANT_READ_STOP_COUNT = 5  # 未修改同一檔案重疊區段重複讀取達此次數時強制中止或重規劃
AUTO_ROUTE_SOFT_FAIL_REPLAN_THRESHOLD = 3  # Executor 連續遭遇可復原編輯軟失敗達此次數時觸發重規劃
COMPACTION_LEDGER_MAX_CHARS = 2400  # 壓縮時結構化操作紀錄之最大字元上限
COMPACTION_LEDGER_MAX_URLS = 12  # 操作紀錄最多保留之實際讀取網頁 URL 筆數（避免擠壓失敗／拒絕紀錄）

SENSITIVE_ENV_EXACT_KEYS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENCODE_API_KEY",
    "ANTHROPIC_API_KEY",
    "GROQ_API_KEY",
    "MISTRAL_API_KEY",
    "SAMBANOVA_API_KEY",
    "CEREBRAS_API_KEY",
    "OLLAMA_API_KEY",
    "OLLAMA_CLOUD_API_KEY",
    "OPENAI_COMPATIBLE_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "POCKET_AGENT_MASTER_PASSWORD",
)

SENSITIVE_ENV_PREFIXES: tuple[str, ...] = (
    "POCKET_AGENT_OAUTH_",
    "POCKET_AGENT_TOKEN_",
)

SENSITIVE_ENV_SUFFIXES: tuple[str, ...] = (
    "_API_KEY",
    "_SECRET",
    "_SECRET_KEY",
    "_TOKEN",
    "_PASSWORD",
    "_PASSWD",
    "_PRIVATE_KEY",
    "_ACCESS_KEY",
    "_CREDENTIAL",
    "_CREDENTIALS",
)

URL_CREDENTIAL_ENV_SUFFIXES: tuple[str, ...] = (
    "_PROXY",
    "_URL",
    "_URI",
    "_DSN",
)

SUBPROCESS_ENV_MODES: tuple[str, ...] = ("scrub", "allowlist")
DEFAULT_SUBPROCESS_ENV_MODE = "scrub"

MINIMAL_SAFE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "COMMONPROGRAMFILES",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "OS",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "COLORTERM",
        "NO_COLOR",
        "FORCE_COLOR",
        "TZ",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
    }
)

# 本機 Windows Job Object 圍堵可調預設值（0 表示停用該項上限）
DEFAULT_LOCAL_JOB_MEMORY_MB = 2048
DEFAULT_LOCAL_JOB_ACTIVE_PROCESSES = 128
DEFAULT_LOCAL_JOB_UI_RESTRICTIONS = True

# 啟動自動唯讀 Git 快照安全覆寫參數（防範惡意 .git/config 執行外部指令）
SAFE_READONLY_GIT_CONFIG_ARGS: tuple[str, ...] = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.pager=cat",
    "-c",
    "protocol.ext.allow=never",
)

DEFAULT_UNTRUSTED_CONTENT_ESCALATE = True  # 讀入不可信外部內容後強制升級為人工確認
UNTRUSTED_CONTENT_MAX_SOURCES = 5  # 單一會話保留之不可信外部內容來源標籤上限
VALID_EDIT_POLICIES: tuple[str, ...] = ("auto", "ask", "strict")  # 檔案編輯確認策略模式
DEFAULT_EDIT_POLICY = "auto"  # 預設自動放行工作區內一般檔案編輯（敏感檔／跨出 CWD／新污染世代仍升級確認）
DEFAULT_ALLOWED_LOCAL_MCP_SERVERS: tuple[str, ...] = ("memory", "sqlite")  # 預設免污染升級之本機自管型 MCP 伺服器

# 專案層 .env 禁止設定的危險環境變數（防止劫持直譯器、Shell、代理或 TLS 驗證）
BLOCKED_DOTENV_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "PATHEXT",
        "COMSPEC",
        "SHELL",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONHOME",
        "PYTHONEXECUTABLE",
        "PYTHONINSPECT",
        "PYTHONUSERBASE",
        "NODE_OPTIONS",
        "NODE_PATH",
        "BASH_ENV",
        "ENV",
        "ZDOTDIR",
        "PROMPT_COMMAND",
        "SHELLOPTS",
        "BASHOPTS",
        "IFS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_TLS_REJECT_UNAUTHORIZED",
        "NODE_EXTRA_CA_CERTS",
        "POCKET_AGENT_USER_DIR",
        "POCKET_AGENT_MASTER_PASSWORD",
    }
)
BLOCKED_DOTENV_PREFIXES: tuple[str, ...] = (
    "LD_",
    "DYLD_",
    "GIT_",
    "PIP_",
    "UV_",
    "NPM_CONFIG_",
    "PNPM_CONFIG_",
    "XDG_",
)

SECRET_PLACEHOLDER_KEYRING = "USE_KEYRING"  # 憑證存於作業系統原生 Keyring 之佔位符號
SECRET_PLACEHOLDER_ENCRYPTED = "USE_ENCRYPTED"  # 憑證存於主密碼 JWE 加密庫之佔位符號
SECRET_PLACEHOLDERS: tuple[str, ...] = (
    SECRET_PLACEHOLDER_KEYRING,
    SECRET_PLACEHOLDER_ENCRYPTED,
)

# 機密設定欄位分類常數（集中維護，避免將 token_url / max_tokens 誤判為機密，或遺漏 client_secret）
SECRET_CONFIG_EXACT_LEAVES: frozenset[str] = frozenset(
    {
        "api_key",
        "client_secret",
        "secret",
        "password",
        "token",
        "access_token",
        "refresh_token",
        "bearer_token",
        "github_token",
    }
)
SECRET_CONFIG_SUFFIXES: tuple[str, ...] = (
    "_api_key",
    "_secret",
    "_password",
    "_token",
)
OPTIONAL_SECRET_CONFIG_KEYS: frozenset[str] = frozenset({"providers.gemini.client_secret"})

# 強制人工確認之 MCP 工具硬底線（即使 safe_read_tools 誤設為 "*" 亦不可繞過或納入背景唯讀子代理）
ALWAYS_CONFIRM_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "github_create_pr",
        "github_update_pr",
        "github_create_pr_review",
        "win_rdp_mouse_action",
        "win_rdp_keyboard_action",
        "netdiag_diagnose",
        "netdiag_dns_compare",
    }
)
MCP_LIST_TOOLS_MAX_PAGES = 100  # 單一 MCP 伺服器 tools/list 分頁拉取最大頁數上限（防無窮游標迴圈）

# 統一權限規則檔與確認面板摘要預覽常數
PERMISSIONS_FILENAME = "permissions.json"
VALID_PERMISSION_LISTS: tuple[str, ...] = ("deny", "ask", "allow")
CONFIRM_PREVIEW_MAX_VALUE_CHARS = 180
CONFIRM_PREVIEW_MAX_TOTAL_CHARS = 1200
CONFIRM_PREVIEW_MAX_LIST_ITEMS = 2
CONFIRM_PREVIEW_MAX_FIELDS = 10

# 會話 HMAC 簽章版本與 Keyring 鍵名常數
SESSION_SIG_VERSION_LEGACY = 1
SESSION_SIG_VERSION_CURRENT = 2
SESSION_HMAC_KEYRING_NAME = "session-hmac-key-v2"


@dataclass(frozen=True)
class SystemConstants:
    """系統常數集中存取容器 (唯讀結構)"""

    tool_output_chars: int = DEFAULT_TOOL_OUTPUT_CHARS
    process_buffer_bytes: int = DEFAULT_PROCESS_BUFFER_BYTES
    max_read_file_bytes: int = MAX_READ_FILE_BYTES
    read_file_lines: int = DEFAULT_READ_FILE_LINES
    read_file_chars: int = DEFAULT_TOOL_OUTPUT_CHARS
    search_max_results: int = DEFAULT_SEARCH_MAX_RESULTS
    network_timeout_sec: float = DEFAULT_NETWORK_TIMEOUT_SEC
    network_max_redirects: int = DEFAULT_MAX_REDIRECTS
    web_content_max_chars: int = DEFAULT_WEB_CONTENT_MAX_CHARS
    context_window: int = DEFAULT_CONTEXT_WINDOW
    reserve_output: int = DEFAULT_RESERVE_OUTPUT_TOKENS
    safety_margin: int = DEFAULT_SAFETY_MARGIN_TOKENS
    compact_ratio: float = DEFAULT_COMPACT_RATIO
    compact_target_ratio: float = DEFAULT_COMPACT_TARGET_RATIO
    tool_output_ratio: float = DEFAULT_TOOL_OUTPUT_RATIO
    spillover_head_chars: int = DEFAULT_SPILLOVER_HEAD_CHARS
    spillover_tail_chars: int = DEFAULT_SPILLOVER_TAIL_CHARS
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS
    operation_drain_timeout_sec: float = DEFAULT_OPERATION_DRAIN_TIMEOUT_SEC
    cli_timeout_sec: int = DEFAULT_CLI_TIMEOUT_SEC
    max_cli_timeout_sec: int = MAX_CLI_TIMEOUT_SEC
