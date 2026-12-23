# Pocket Agent 認證與敏感憑證保護機制

本文件說明 Pocket Agent 的 **OAuth 2.0 PKCE** 登入流程（實作於 `src/pocket_agent/system/auth.py`）與 **OS Keyring 敏感憑證保護**架構，確保 API Key 與 OAuth Token 不在程式碼或本機檔案中以明碼暴露。

---

## 1. OAuth 2.0 PKCE 認證流程 (OpenAI / Google Gemini)

系統採用 **OAuth 2.0 PKCE (Proof Key for Code Exchange)** 處理 ChatGPT 與 Google Gemini 登入，無需在程式碼寫死 Client Secret：

```mermaid
sequenceDiagram
    participant User as 使用者
    participant Agent as Pocket Agent
    participant Local as 本機服務 (Port 1455)
    participant Auth as 授權伺服器 (OpenAI / Google)

    Agent->>Agent: 產生 PKCE Verifier 與 Challenge
    Agent->>Local: 背景啟動本機伺服器監聽 (/auth/callback)
    Agent->>User: 自動開啟瀏覽器前往授權頁面
    User->>Auth: 登入帳號並同意授權
    Auth-->>Local: 重導向 (攜帶 Authorization Code)
    Local-->>Agent: 攔截 Code 並安全關閉本機服務
    Agent->>Auth: POST /oauth/token (攜帶 Code 與 Verifier 驗證)
    Auth-->>Agent: 核發 Access Token 與 Refresh Token
    Agent->>Agent: 寫入 OS Keyring (超長自動切塊)
    Agent-->>User: 終端機顯示登入成功
```

### 關鍵實作細節

1. **PKCE 防護**：每次登入動態產生 `code_verifier` 與雜湊後的 `code_challenge`，交換 Token 時再次核對，防止授權碼遭本機惡意程式攔截。
2. **本機回呼路由**：利用 `FastAPI` 與 `uvicorn` 在背景執行緒建立臨時伺服器（預設監聽 `127.0.0.1:1455/auth/callback`），收到授權碼或逾時後自動關閉。
3. **自動展期與續用 (Auto Refresh)**：當 Access Token 剩餘有效時間小於 60 秒時，自動透過 `refresh_token` 向授權伺服器換發新憑證，確保長任務與背景操作不中斷。

### 延伸無金鑰認證流（Sign in with ChatGPT 與 GitHub Copilot）

- **OpenAI Sign in with ChatGPT（`openai_siwc`，實作於 `system/siwc.py`）**：採用動態公開客戶端註冊（自動配發與保存 `client_id` 與本機 `host_id`）搭配 OAuth 2.0 PKCE 與 OIDC 授權流程，推論計入 ChatGPT 方案額度（不支援生圖），憑證同樣寫入 OS Keyring 或 JWE 加密庫。
- **GitHub Copilot（`github-copilot`，實作於 `system/github_copilot_auth.py`）**：採用 GitHub OAuth Device Flow，免除本機回呼埠依賴；長效 GitHub OAuth Token 寫入 OS Keyring／JWE 加密庫，短效 Copilot API Token 僅快取於記憶體並在請求前自動續期。

---

## 2. 嚴格的安全儲存與拒絕明碼降級

### 2.1 OS Keyring 整合

Pocket Agent 透過 `keyring` 套件將 API Key 與 OAuth Token 寫入作業系統原生憑證管理員（Windows Credential Locker、macOS Keychain 或 Linux Secret Service API）：

- **切塊寫入與原子替換**：針對 Windows `CredWrite` 長度限制，超過 1,024 字元的 Token 會自動切塊寫入並記錄 `-meta` 索引，寫入失敗時自動 rollback，不破壞既有憑證。
- **設定檔佔位符**：`~/.pocket-agent/config.json` 中對應欄位僅保留 `"USE_KEYRING"` 佔位符，不存放實際金鑰。
- **拒絕明碼降級 (No Plaintext Fallback)**：`auth.py` 的 `_save_token` 在 Keyring 寫入失敗時會直接拋出 `RuntimeError`，**嚴格拒絕**將 Token 降級寫入明碼檔案（如過去曾記載的 `token.json`）。若執行環境無原生憑證庫，則需透過主密碼保護之 JWE 加密庫（`encrypted_provider`）儲存。

### 2.2 延遲載入與錯誤邊界 (Lazy Loading)

1. **核心不阻塞**：程式啟動時不強制解鎖憑證，讓不需要 API Key 的本機指令（如管理歷史紀錄、執行免憑證的本機 Ollama 模型）維持暢通。
2. **攔截與提示**：僅在特定 LLM Engine 初始化需要存取金鑰且無法讀取 Keyring 時，核心才會拋出 `AuthException`。
3. **前端互動與有限重試**：CLI 攔截例外後會暫停背景動畫，提示隱藏字元的密碼輸入框，並提供至多 3 次（`CLI_MAX_AUTH_RETRIES = 3`）重試機會，失敗則優雅退出。

---

## 3. 執行期防禦與資料保護強化

1. **安全 `.env` 載入防護 (`system/env_guard.py`)**：啟動時過濾 `.env` 檔案中可能劫持執行期或流量的高風險環境變數（包含 `PATH`、`PYTHONPATH`、`PYTHONHOME`、`LD_PRELOAD`、`DYLD_*`、`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 等），拒絕覆寫系統既有環境變數。
2. **分級檔案編輯策略與不可信外部內容世代升級 (`edit_policy` / `untrusted_epoch`)**：預設採用 `system.edit_policy = "auto"`，工作區（CWD）內一般程式碼與文件自動放行（受 Workspace Jail ＋ 時光機備份保護），而工作區外路徑、隱藏設定目錄／代理控制檔（L2）與 Auto-Route `target_files` 以外檔案仍強制人工確認，並可用 `/edit-policy`（`/edit`）或 `Shift+Tab` 即時切換 `auto`／`ask`／`strict`。一旦對話讀入外部網頁或外部／非受信任 MCP 工具內容（`memory`、`sqlite` 等可透過 `system.trusted_mcp_servers` 或 `mcp_config.yaml` 標記為受信任本機 MCP；含前景／背景子代理新世代傳播），`Agent` 會推進 `untrusted_epoch` 並於當世代首次寫檔時升級顯示紅色警示，使用者確認 `a`（放行單檔）或 `Shift+Tab`（確認本世代）後於同世代內免重複詢問；Shell 與高風險操作則持續受嚴格保護。
3. **統一權限規則引擎 (`permissions.json` 與 `/permissions`)**：以 `Deny > 硬底線 (ALWAYS_CONFIRM_MCP_TOOLS / Hard Block) > Ask > Allow > Default` 優先序統一治理 `mcp(server/tool)`、`mcp(server/*)` 與 `shell(prefix *)` 規則（向下相容舊版 `allowlist.json`）。對於非硬底線之 MCP 工具，即使在受污染會話中仍支援以 `a` 核准單一工具於本會話免重複自污染（一旦跨到其他工具或讀入新的外部污染來源立即重新升級確認），並可透過 `/permissions`（別名 `/perm`）檢視與增刪規則。
4. **離線去敏分享 (`/share`)**：`core/session_share.py` 匯出 HTML 時全面跳脫 HTML 實體、禁止任何 `<script>` 標籤並套用嚴格 CSP（`default-src 'none'`），同時預設對輸出執行常見憑證遮罩，且嚴禁匯出敏感會話。
5. **靜態架構分層守衛 (`tests/test_architecture_layering.py`)**：透過 AST 掃描強制驗證 `system`、`tools`、`engines`、`extensions`、`core` 不得出現未登記之反向或跨層匯入（例如禁止底層反向依賴 `frontend`）。
6. **企業受限環境沙盒強化（第 1＋第 2 階段與 `win-low-il` 核心唯讀沙盒已導入）**：涵蓋 `run_command` `cwd` 邊界與 UNC／敏感目錄防護、Windows NTFS ADS／保留裝置名／尾端句點攔截、`cmd.exe` `^` 跳脫硬底線正規化、可調式 Windows Job Object 資源與 UI 隔離（`system/process_containment.py`）、增強版環境變數清理與可選最小白名單模式、Windows 免管理員 `win-low-il` 核心唯讀沙盒（`system/win_low_il.py`，採 Restricted Token ＋ Low IL `S-1-16-4096`、隔離暫存與 `pytest`／`ruff`／`mypy`／`npm`／`XDG` 快取重導向、非 Windows 平台 fail-closed 保護）、啟動畫面與底部狀態列 `SB:` 即時狀態呈現、隔離沙盒受污染世代放行（`a` 綁定當前 `untrusted_epoch` 且不影響檔案編輯世代防護與永久白名單封鎖；已確認本世代後命中 `permissions.json` `allow` 且不含元字元之指令免重複彈窗，新外部內容即失效）、條件式沙盒驗證邊界、Windows LOLBin `CAUTION` 分級警示、Hooks 環境清理與圍堵、啟動唯讀 Git `-c` 安全覆寫、`--internal-mcp-server` 腳本白名單及外掛 Zip／MCP 淨化。其餘第 3 階段規劃詳見 [企業受限環境沙盒強化與第 3 階段擴充藍圖](enterprise-sandbox-roadmap.md)。
