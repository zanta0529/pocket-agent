# 企業受限環境沙盒強化與第 3 階段擴充藍圖

本文件記錄 PocketAgent 針對企業受限 Windows 環境（EDR、群組原則、非系統管理員、封鎖 PowerShell、無 Docker／WSL2）之分階段防禦設計：**第 1 與第 2 階段，以及第 3 階段的 Windows 免管理員核心唯讀沙盒（`win-low-il`）均已實作並預設相容個人電腦**，**其餘第 3 階段項目則作為未來擴充架構規劃保留於此**。

---

## 1. 跨環境設計原則

1. **安全缺口預設修補，高嚴格度限制可選**：
   - 第 1 階段路徑／入口／環境變數防禦全平台預設生效，對個人開發者幾乎無感。
   - 第 2 階段資源上限、UI 隔離與環境變數白名單皆可透過 `config.json` 或環境變數調整，確保個人 Windows／macOS／Linux 電腦保有完整建置與 Docker 沙盒便利性。
2. **Fail-Closed 與不靜默降級**：
   - 無效的環境變數模式或沙盒設定一律拒絕或退回最保守模式，不得靜默放寬權限。
3. **分層架構與零新增依賴**：
   - 共用圍堵策略與環境清理集中於 `system/`，供 `tools/` 與 `extensions/` 複用，維持 `tests/test_architecture_layering.py` 單向依賴邊界。

---

## 2. 已導入項目（第 1 ＋ 第 2 階段）

### 2.1 第 1 階段：本機邊界與繞過缺口修補

| 強化項目                                | 實作位置                                                                                                                     | 防護效果                                                                                                                                                                                                                             |
| :-------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **`run_command` `cwd` 邊界與 UNC 攔截** | `src/pocket_agent/tools/shell.py`、`src/pocket_agent/core/tool_registry.py`、`src/pocket_agent/frontend/cli/confirmation.py` | 確認前即拒絕 UNC／裝置路徑（防 SMB／Net-NTLMv2 外洩）與 NTFS ADS；封鎖 `~/.pocket-agent` 敏感保護區域；工作區外 `cwd` 強制升級單次確認並停用自動放行與白名單。                                                                       |
| **Windows 危險路徑與 L2 控制檔正規化**  | `src/pocket_agent/tools/fs_security.py`、`src/pocket_agent/tools/fs_backup.py`                                               | `validate_safe_path()` 在 `resolve()` 前攔截 UNC、NTFS ADS（限 Windows）、保留裝置名稱（`CON`／`NUL`／`COM1..9` 等）與尾端句點／空白段；`classify_fs_write_risk()` 正規化後比對代理控制檔；`restore_turn_files()` 拒絕符號連結目標。 |
| **`cmd.exe` 跳脫字元硬底線正規化**      | `src/pocket_agent/system/permissions.py`                                                                                     | `_normalize_floor_variants()` 新增移除 `^` 跳脫之變體，阻擋 `r^d /s /q C:\`、`d^el`、`fo^rmat` 等硬底線繞過。                                                                                                                        |
| **Hooks 環境隔離與動態路徑**            | `src/pocket_agent/extensions/hooks.py`                                                                                       | `_build_hook_env()` 改用 `scrub_subprocess_env()` 避免 API Key／Token 外洩；改以 `paths.user_dir()` 動態解析 `hooks.json`（保留 `HOOKS_PATH` 測試覆寫相容性）。                                                                      |
| **啟動唯讀 Git 安全覆寫**               | `src/pocket_agent/core/instructions.py`                                                                                      | `_run_git_readonly()` 固定附加 `-c core.fsmonitor=false -c core.pager=cat -c protocol.ext.allow=never` 並套用 `scrub_subprocess_env()`，防範惡意 `.git/config` 於啟動時執行外部程式。                                                |
| **`--internal-mcp-server` 入口白名單**  | `src/pocket_agent/main.py`                                                                                                   | 僅允許執行 `bundle_dir() / "mcp_servers"` 內之 `.py` 檔案，消除打包版執行檔被濫用為任意 Python 腳本 LOLBin 跳板的風險。                                                                                                              |

### 2.2 第 2 階段：Windows 免權限圍堵核心、LOLBin 警示與外掛淨化

| 強化項目                                      | 實作位置                                                                       | 防護效果與個人電腦彈性                                                                                                                                                                                                                                                                                      |
| :-------------------------------------------- | :----------------------------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **共用行程圍堵策略（Strategy + Factory）**    | `src/pocket_agent/system/process_containment.py`                               | 由 `shell.py` 與 `hooks.py` 共用 `WindowsJobContainment`；除 `KILL_ON_JOB_CLOSE` 外新增可調式 `ACTIVE_PROCESS`（預設 `128`）、`JOB_MEMORY`（預設 `2048 MB`）與 `JobObjectBasicUIRestrictions`（預設 `true`，隔離剪貼簿／桌面／視窗控制代碼），皆可設 `0` 或 `false` 關閉。                                  |
| **分級環境變數清理（`scrub` / `allowlist`）** | `src/pocket_agent/system/env_guard.py`、`src/pocket_agent/system/constants.py` | 預設 `"scrub"` 模式：保留開發工具鏈相容性，同時剝除敏感精確鍵、前綴、`*_TOKEN`／`*_SECRET`／`*_PASSWORD` 等後綴及含帳密之 `*_PROXY`／`*_URL`／`*_URI`／`*_DSN`；企業環境可切換為 `"allowlist"` 最小白名單模式。                                                                                             |
| **企業 Windows LOLBin 分級警示**              | `src/pocket_agent/system/permissions.py`                                       | 對 `certutil`、`bitsadmin`、`mshta`、`rundll32`、`regsvr32`、`schtasks`、`sc create/config/delete`、`reg add/delete/save/export`、`icacls`、`takeown`、`wmic`、`vssadmin`、`nltest`、`net user/group`、`whoami /priv` 標記為 `CommandVerdict.CAUTION`（紅字警告、不可進白名單），個人電腦仍可人工確認執行。 |
| **外掛 Zip 安全解壓與 MCP 淨化**              | `src/pocket_agent/extensions/plugins.py`                                       | 阻擋 Zip symlink、Windows 磁碟前綴與路徑穿越；安裝確認前完整列印每個 MCP 伺服器之指令／端點；強制剝除第三方外掛宣告的 `trusted: true` 與 `safe_read_tools: "*"`。                                                                                                                                           |

---

## 3. 第 3 階段進階擴充（`win-low-il` 已實作，其餘預留）

以下項目須搭配目標企業端點（EDR／GPO／AppLocker／Proxy）實測後逐步導入，**且不得影響個人電腦預設體驗**。

### 3.1 唯讀受管政策層（Managed Policy Layer）

- **目標**：讓企業 IT 以系統管理員唯讀位置強制鎖定安全基線，防止無隔離本機指令或使用者誤改 `~/.pocket-agent/config.json` 與 `permissions.json`。
- **政策來源與優先序**：
  - Windows：`C:\ProgramData\PocketAgent\policy.json`（並保留未來整合 `HKLM\Software\Policies\PocketAgent` 之擴充點）
  - macOS／Linux：`/etc/pocket-agent/policy.json`
  - **載入優先序**：`Managed Policy > CLI / ENV > ~/.pocket-agent/config.json > DEFAULT_CONFIG`
  - **無政策檔時行為**：檔案不存在時完全略過（no-op），個人電腦保留 100% 控制權。
- **建議可鎖定鍵集合**：
  - `disable_shell_tool`: 停用 `run_command` 工具
  - `locked_edit_policy`: 鎖定為 `"ask"` 或 `"strict"`
  - `locked_sandbox_mode`: 強制 `win-low-il`／`win-appcontainer`／`docker`
  - `locked_subprocess_env_mode`: 強制 `"allowlist"`
  - `disable_auto_update`: 強制關閉線上自動更新
  - `upgrade_lolbin_to_deny`: 將 `CAUTION` 規則中的 LOLBin 升級為 `CommandVerdict.BLOCKED`
  - `allowed_mcp_servers`: 僅允許核准之內建或指定 MCP 伺服器

### 3.2 Windows 免管理員核心隔離後端

在 `system.use_sandbox` 新增與 `none`／`docker`／`wsl` 並列的選用後端（無效或無法啟動時一律 `fail-closed`，絕不靜默退回 `none`）：

1. **`win-low-il`（已實作：Restricted Token ＋ Low Integrity Level）**
   - 實作於 `src/pocket_agent/system/win_low_il.py`（純標準庫 `ctypes`、零新依賴、免管理員、免 PowerShell、不改動專案 ACL）。
   - 使用 `CreateRestrictedToken`（`DISABLE_MAX_PRIVILEGE`）與 `SetTokenInformation(TokenIntegrityLevel, S-1-16-4096)`，並以 `CREATE_SUSPENDED` → 綁定 Windows Job Object → `ResumeThread` 啟動 `cmd.exe /d /s /c`。
   - 自動在系統暫存區 `<system_temp>/pocket_agent_sandbox_tmp/<run_id>` 建立並標記 Low-IL 專屬暫存區（`S:(ML;OICI;NW;;;LW)`；避開 `.pocket-agent` 隱藏目錄以免與檔案安全規則或掃描工具衝突），先套用標籤再建立子目錄，並重導向 `TEMP`、`TMP`、`PYTHONDONTWRITEBYTECODE=1`、`RUFF_CACHE_DIR`、`MYPY_CACHE_DIR`、`PYTEST_ADDOPTS`、`npm_config_cache`、`npm_config_logs_dir` 與 `XDG_CACHE_HOME`，使 `pytest`、`ruff`、`mypy`、`npm` 等工具可直接開箱於唯讀核心隔離下執行；結束後立即自動清除（含已空父目錄），異常中止殘留則由 `Housekeeper`（自動管家與 `/clean`）逾時回收。
   - **跨平台保護**：`wintypes` 與 Win32 結構皆受 `if sys.platform == "win32":` 保護；非 Windows 主機若設定 `win-low-il` 仍可正常啟動並於狀態列顯示 `SB: LOW-IL!`，呼叫 `run_command` 時則採 fail-closed 拒絕執行，不靜默退回本機。
   - **與原生檔案工具分工及可視化**：`win-low-il` 僅隔離 `run_command` 子行程，日常透過原生檔案工具修改程式碼無須關閉沙盒；啟動畫面與底部狀態列會即時顯示目前沙盒狀態。
   - **定位與限制**：作業系統 MIC 強制阻擋寫入 Medium IL 位置（專案工作區、`~/.pocket-agent/`、`%USERPROFILE%`、HKCU），並以 UIPI 阻斷對桌面視窗之訊息注入；惟 `NO_WRITE_UP` 不阻止讀取一般使用者可讀之檔案，亦無核心級斷網。

2. **`win-appcontainer`（實驗性選用，尚未實作）**
   - 使用 `CreateAppContainerProfile` ＋ `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES`。
   - **定位**：免 Admin 條件下同時達成核心級檔案預設拒絕（Default-Deny FS）與預設無網路（未授予 `internetClient` 能力）。
   - **企業風險與前置條件**：
     - 須為工作區與工具鏈授予 AppContainer SID NTFS DACL；若目標為 DFS／SMB 網路磁碟或 EDR 監控 ACL 變更，可能觸發失敗或告警。
     - `git`、`pip`、企業憑證儲存與命名管線在 AppContainer 內需逐項驗證相容性。
     - 嚴格 GPO 可能封鎖 `CreateAppContainerProfile`。

3. **原子性 Job 綁定升級**
   - 取代現行 `subprocess.Popen` 後呼叫 `AssignProcessToJobObject` 的短暫競態視窗（目前標記為 `shortcut:`），於原生行程建立後端改採 `CreateProcessW`／`CreateProcessAsUserW` 搭配 `UpdateProcThreadAttribute(PROC_THREAD_ATTRIBUTE_JOB_LIST)`（或 `CREATE_SUSPENDED` → 綁定 → `ResumeThread`）。

### 3.3 EDR／AppLocker 友善更新流程

- **現況風險**：`updater.py` 啟動器於 `%TEMP%\pocket_agent_handoff_%RANDOM%_%RANDOM%.bat` 落地並執行動態 `.bat`，且 `system.auto_update` 預設 `true`。
- **規劃調整**：
  - 避免從 `%TEMP%` 動態產生並執行腳本，改用安裝目錄內固定之受控更新腳本或純 Python 替換流程。
  - 預留企業簽章／SHA-256 簽核清單驗證掛鉤與內網鏡像端點設定，供受管政策鎖定更新來源。

### 3.4 企業強制出口 Proxy 與 `web.py` SSRF 協調

- **現況落差**：`read_url_content` 為防 DNS Rebinding 強制清空 `proxies` 並設 `trust_env=False`，在禁止直連外網、強制走企業 Proxy 的環境可能無法運作。
- **規劃調整**：導入選用設定 `web.proxy_mode`（預設維持現有直連固定 IP；啟用企業 Proxy 模式時，搭配受管白名單網域與 `NO_PROXY`／內網 IP 阻擋檢查），在企業代理與 SSRF 防護之間取得明確邊界。

---

## 4. 第 3 階段實作前檢查與驗收清單

- [ ] 確認目標企業 EDR／AppLocker／WDAC 對 `CreateRestrictedToken`、`CreateAppContainerProfile`、`UpdateProcThreadAttribute` 與受控更新腳本之放行政策。
- [ ] 補齊受管政策檔 Schema 驗證與「損毀即 fail-closed」單元測試。
- [ ] 驗證個人 Windows（無受管政策檔）、macOS 與 Linux 上的預設行為零退化。
- [ ] 通過 `tests/test_architecture_layering.py`、`tests/test_i18n.py`、`tests/test_docs_links.py` 與全套 `pytest`。
