# PocketAgent 🤖

[![GitHub 最新發布](https://img.shields.io/badge/release-latest-blue)](https://github.com/zanta0529/pocket-agent/releases/latest)
[![main 分支 CI 狀態](https://github.com/zanta0529/pocket-agent/actions/workflows/standard-ci.yml/badge.svg?branch=main)](https://github.com/zanta0529/pocket-agent/actions/workflows/standard-ci.yml?query=branch%3Amain)
[![Python Version](https://img.shields.io/badge/python-3.14%2B-blue.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)](#系統環境需求)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**語系**：[English](README.md) | [繁體中文](README.zh-TW.md)

## 📖 專案簡介 (Introduction)

**PocketAgent** 是一款具備企業級擴充性與安全性的本機端 Python AI 代理工具，提供極簡、高效且專注於開發者體驗的命令列 (CLI) 介面。

本專案的核心優勢在於採用了 **OAuth PKCE 認證直接串接 ChatGPT 後端 (Codex API)**，這意味著只要您擁有 ChatGPT Plus/Pro 帳號，即可免費運用進階模型與深度的邏輯推理 (Reasoning) 能力，完全不需要申請或消耗 OpenAI API Key 的額外計費餘額。同時，專案也完美相容於 **OpenRouter API**、**OpenCode (API Key)**（Console／Go）、**Gemini (Google AI Studio)**（支援 API Key 與 Google OAuth 雙軌登入），亦支援 GitHub Copilot OAuth Device Flow，並廣泛支援各大具備免費開發者額度的雲端推理平台（包含 **Cerebras Cloud**、**Groq Cloud**、**SambaNova Cloud** 與 **Mistral AI**）。此外，內建強大的本地端大語言模型 (Ollama) 與 **Ollama Cloud** API Key 串接支援，滿足對資料隱私具高度要求的離線開發及雲端混合場景。

> ⚠️ **重要免責提醒（Important Disclaimer）**：本工具（含核心代理與所有內建／外掛 MCP 伺服器）具備執行本機指令、讀寫檔案及操作遠端主機與瀏覽器之能力，且 AI 模型輸出具非確定性。使用者須自行審查操作並承擔一切風險，任何非預期行為或衍生損害皆與原作者無關。使用前請務必詳閱文末完整的「免責聲明（Disclaimer）」章節。

<p align="center">
  <img src="docs/assets/02-main-4.png" alt="PocketAgent 實戰執行畫面：工作區 AGENTS.md 載入、即時模型切換、內建工具與外部 MCP 工具呼叫" width="760" />
</p>

### 📑 目錄 (Table of Contents)

- [🚀 初次安裝與快速啟動 (Installation & First Run)](#-初次安裝與快速啟動-installation--first-run)
  - [一鍵安裝 (One-Line Install)](#一鍵安裝-one-line-install)
  - [首次設定精靈 (First-Time Setup)](#首次設定精靈-first-time-setup)
- [💻 快速上手與日常操作 (Quick Start & Usage)](#-快速上手與日常操作-quick-start--usage)
  - [終端互動快捷鍵](#終端互動快捷鍵)
  - [核心斜線指令 (Slash Commands)](#核心斜線指令-slash-commands)
- [⚡ Auto-Route 雙模型自動路由 (Dual-Model Auto-Route)](#-auto-route-雙模型自動路由-dual-model-auto-route)
  - [運作流程與核心機制](#運作流程與核心機制)
  - [啟用設定與即時控制](#啟用設定與即時控制)
  - [進階參數與環境變數](#進階參數與環境變數)
- [✨ 核心架構與特色 (Architecture & Features)](#-核心架構與特色-architecture--features)
  - [1. 雙軌大模型轉接架構](#1-雙軌大模型轉接架構-llm-engine-adapter-architecture)
  - [2. 本地文件產生與匯出](#2-本地文件產生與匯出-native-document-generation)
  - [3. 多重代理與擴充性](#3-多重代理與擴充性-extensibility--multi-agent)
  - [4. 企業級安全治理與工作區零污染](#4-企業級安全治理與工作區零污染-enterprise-governance)
  - [5. 深入架構與實作文件](#5-深入架構與實作文件-deep-dive-documentation)
- [⚙️ 進階設定與客製化 (Configuration & Customization)](#️-進階設定與客製化-configuration--customization)
  - [全域系統設定 (`config.json`)](#全域系統設定-configjson)
  - [分層配置與工作區規範 (`AGENTS.md`)](#分層配置與工作區規範-agentsmd)
  - [外部 MCP 伺服器掛載與注入](#外部-mcp-伺服器掛載與注入)
- [🛠️ 開發與貢獻 (Development & Contributing)](#️-開發與貢獻-development--contributing)
- [📦 發布與建置 (Build & Deployment)](#-發布與建置-build--deployment)
- [⚠️ 免責聲明 (Disclaimer)](#️-免責聲明-disclaimer)
- [📜 授權條款 (License)](#-授權條款-license)

---

## 🚀 初次安裝與快速啟動 (Installation & First Run)

### 系統環境需求

- **Python 3.14 或以上版本**（若選擇「一鍵安裝」或「Windows 可攜版 ZIP」，Windows 本機無需預裝 Python；Linux／macOS 若已安裝 `uv` 亦會自動取得 Python 3.14）。
- 支援作業系統：Windows 10/11、macOS (Apple Silicon / Intel)、Linux (Ubuntu, Debian, RHEL 等)。

---

### 一鍵安裝 (One-Line Install)

安裝腳本會自動完成下載、SHA-256 完整性驗證（若 Release 附帶 `SHA256SUMS.txt`）、隔離環境建置並註冊 `pocket` 指令（同時保留 `pocket-agent` 別名）：

- **🪟 Windows (PowerShell)**：

  ```powershell
  irm https://raw.githubusercontent.com/zanta0529/pocket-agent/main/build_scripts/install.ps1 | iex
  ```

- **🏢 Windows 受控企業環境 (CMD，免 PowerShell)**：

  ```cmd
  curl -fsSLO https://raw.githubusercontent.com/zanta0529/pocket-agent/main/build_scripts/install.cmd && install.cmd
  ```

- **🐧 Linux / 🍎 macOS**：

  ```bash
  curl -fsSL https://raw.githubusercontent.com/zanta0529/pocket-agent/main/build_scripts/install.sh | sh
  ```

> 💡 **更新、安全與解除安裝提示**：重新執行上方安裝指令即可原地更新（Windows 亦可直接於 CLI 輸入 `/update`），個人設定 `~/.pocket-agent` 將完整保留。Windows 安裝於 `%LOCALAPPDATA%\PocketAgent`（完整保留 Modern Portable 架構）；Linux／macOS 安裝於 `~/.local/share/pocket-agent` 並建立 `~/.local/bin/pocket`（與 `pocket-agent`）啟動器。若需指定版本或強制校驗，可設定環境變數 `POCKET_AGENT_VERSION` 或 `POCKET_AGENT_REQUIRE_CHECKSUM=1`；解除安裝可在 PowerShell 先設定 `$env:POCKET_AGENT_UNINSTALL="1"` 後再執行 `irm ... | iex`，或傳入 `--uninstall`（`install.cmd`／`install.sh`）。

<details>
<summary><strong>離線／免腳本手動安裝（Windows 可攜版 ZIP，不修改 PATH）</strong></summary>

適合企業內網、離線環境，或資安政策禁止執行遠端安裝腳本與寫入 `PATH` 的 Windows 環境：

1. 直接下載最新的 [**`PocketAgent-portable.zip`**](https://github.com/zanta0529/pocket-agent/releases/latest/download/PocketAgent-portable.zip)（或前往 [**GitHub Releases**](https://github.com/zanta0529/pocket-agent/releases) 頁面）。
2. 解壓縮至任意資料夾（例如 `D:\PocketAgent`）。
3. 進入解壓縮目錄，雙擊執行 **`pocket.bat`** 即可立即啟動！

> 💡 **可攜版特色**：隨附官方簽章 Python 獨立環境與完整相依套件，不會污染您電腦既有的 Python 環境，且完美避開防毒軟體對自編譯 `.exe` 的誤判。後續可直接在 CLI 輸入 `/update` 線上追蹤最新更新。

</details>

<details>
<summary><strong>透過 pip / pipx / uv tool 從 Git 安裝</strong></summary>

需預先在本機安裝 **Python 3.14+** 與 **Git**，可依習慣擇一安裝（建議優先使用隔離環境 `uv tool` 或 `pipx`）：

```bash
# uv tool（推薦）
uv tool install git+https://github.com/zanta0529/pocket-agent

# pipx
pipx install git+https://github.com/zanta0529/pocket-agent

# pip（於虛擬環境或本機 Python 安裝）
pip install git+https://github.com/zanta0529/pocket-agent
```

> 💡 **升級與並存提醒**：升級時請重新執行對應工具的升級指令（如 `uv tool upgrade pocket-agent`、`pipx upgrade pocket-agent` 或 `pip install --upgrade git+https://github.com/zanta0529/pocket-agent`）；CLI 內的 `/update` 僅適用 Windows Modern Portable 版。請避免與「一鍵安裝」混裝於同一台機器，以免 `PATH` 上同時存在兩份 `pocket` 指令。

</details>

> 🛠️ **想從原始碼進行二次開發或貢獻？** 請參閱 [開發與貢獻](#️-開發與貢獻-development--contributing)。

---

### 首次設定精靈 (First-Time Setup)

無論採用哪種安裝方式，**初次使用建議先執行設定精靈**以配置模型供應商與認證（設定將儲存於 `~/.pocket-agent/config.json`）：

```bash
pocket setup
```

> 若使用手動下載的 Windows 可攜版 ZIP（未註冊 `PATH`），請於解壓縮目錄執行 `pocket.bat setup`。

設定精靈將以互動式選單引導您完成設定步驟（若尚未設定 `locale` 則預設以英文顯示，若已設定則依 `config.json` 語系顯示）：

1. **選擇語系 (Language)**：
   - 動態列出 `locales/` 內建可用語系（如 `en_US`、`zh_TW`），選定後即寫入設定檔並即時切換後續步驟介面語系。
2. **選擇服務供應商 (Provider) 與登入設定**：
   - **ChatGPT Plus/Pro (OpenAI OAuth PKCE)**：【免 API Key】系統將引導開啟瀏覽器，於官方登入頁授權後自動將 Token 回傳至本機 `http://localhost:1455`，直接調用進階模型。
   - **OpenAI - Sign in with ChatGPT (`openai_siwc`)**：使用 OpenAI 官方 Sign in with ChatGPT 預覽流程（動態公開客戶端 ＋ PKCE），推論計入 ChatGPT 方案額度（不支援生圖）。
   - **GitHub Copilot (`github-copilot`)**：使用 GitHub OAuth Device Flow 免 API Key 登入；此整合依賴非公開服務介面，端點及政策可能變更，詳見[設定規格](docs/guides/configuration-specification.md#12-github-copilot-github-copilot)。
   - **Gemini (Google AI Studio)**：支援 Google OAuth 瀏覽器登入或直接輸入 `GEMINI_API_KEY`。
   - **雲端推理平台 (OpenAI API / Azure OpenAI / AI Foundry / OpenCode / Cerebras / OpenRouter / Groq / SambaNova / Mistral / Ollama Cloud)**：直接輸入對應的 API Key（敏感資訊將自動透過作業系統 Keyring 加密保護；Cerebras 亦可自訂 Base URL）。
   - **本機端開源模型 (Ollama)**：預設連線 `http://localhost:11434`，離線亦可運行。
   - **通用 OpenAI-Compatible 端點 (Local / Gateway)**：支援 LM Studio、vLLM、llama.cpp 或企業內部 AI Gateway（自訂 Base URL，API Key 選填；URL 須自行包含 `/v1`。若為免驗證的純 Ollama，建議優先使用 **Ollama (Local)** 以自動偵測上下文視窗）。
3. **設定預設模型、Auto-Route 與推理強度**：
   - 清單第 1 項提供 **Auto-Route**（為同一供應商預先設定 `Planner` 規劃模型與 `Executor` 執行模型及各自的推理強度），其餘為動態查詢之遠端／本地可用模型與自訂模型名稱。
   - 若選用單一模型且該供應商支援推理強度參數，精靈會接續引導設定預設推理強度（`auto` / `high` / `medium` / `low` / `none`）。
4. **選配外部 MCP 工具**：
   - 詢問是否掛載額外的 Stdio / SSE / Streamable HTTP MCP 伺服器（可直接按 Enter 略過，日後透過設定檔擴充）。
5. **啟動代理**：
   - 完成設定後，直接執行 `pocket`（可攜版 ZIP 則雙擊 `pocket.bat`）即可開始對話！

| 語系選擇（`pocket setup`） | 16 種內建模型供應商 |
| :---: | :---: |
| ![首次設定精靈語系選擇畫面](docs/assets/01-setup-1.png) | ![首次設定精靈服務供應商選單](docs/assets/01-setup-2.png) |

---

## 💻 快速上手與日常操作 (Quick Start & Usage)

啟動後，終端機將呈現互動式對話面板。啟動畫面會同步顯示目前沙盒模式，底端狀態列則即時顯示當前模型、推理強度、沙盒徽章（`SB: NONE`、`SB: LOW-IL`、`SB: DOCKER` 等）、待送附件數與累計 Token 用量；當有背景子代理執行或待取回報告時，狀態列會自動展開第二行即時顯示進度與取回提示。

| 啟動主畫面與 MCP 狀態（`pocket`） | 斜線指令與 Skill 自動補全 |
| :---: | :---: |
| ![PocketAgent 互動式終端機啟動畫面](docs/assets/02-main-1.png) | ![斜線指令與 Skill 自動補全選單](docs/assets/02-main-2.png) |

### 終端互動快捷鍵

| 按鍵組合                      | 功能說明                                                                                               |
| :---------------------------- | :----------------------------------------------------------------------------------------------------- |
| **Enter**                     | 送出當前輸入文字。                                                                                     |
| **Esc 後 Enter** (Meta+Enter) | 插入換行符號（多行貼上時亦會保留於編輯緩衝區）。                                                       |
| **Alt+V**                     | 從剪貼簿智慧貼上：支援檔案總管選取的實體檔案、文字路徑，以及**記憶體截圖（免存檔自動轉入待送附件）**。 |
| **Tab / 方向鍵**              | 候選詞自動補齊、在互動選單中移動光棒。                                                                 |
| **Shift+Tab**                 | 即時循環切換檔案編輯模式（`auto`／`ask`／`strict`），或於外部內容污染提示當下確認本世代並繼續自動編輯。 |
| **Ctrl+L**                    | 清除終端機畫面顯示，保留歷史對話脈絡。                                                                 |
| **Ctrl+C**                    | 輸入文字時：清空當前輸入框（不清除待送附件）；長任務執行時：中斷前景執行中的子代理或主代理（不影響背景 `/bg` 工作，取消背景工作請用 `/jobs cancel`）。 |
| **Ctrl+D** 或 `/exit`         | 關閉並安全退出應用程式（若對話已存檔，將顯示 `-c <session_id>` 快速恢復指令）。                         |

---

### 核心斜線指令 (Slash Commands)

您可以在輸入框隨時鍵入下列以 `/` 開頭的指令：

#### 🤖 模型與工作階段管理

- `/model [<provider>] [<model>|auto-route]`：啟動互動式選單即時切換並持久化服務供應商與模型（支援 `openai`, `openai-api`, `openai_siwc`, `opencode`, `github-copilot`, `gemini`, `gemini_oauth`, `openrouter`, `azure`, `cerebras`, `groq`, `sambanova`, `mistral`, `ollama`, `ollamacloud`, `openai-compatible`）。選完供應商後，第二層選單第 1 項固定提供 **Auto-Route**，可為同一供應商設定 `Planner`（唯讀規劃）與 `Executor`（執行實作）雙模型及各自推理強度；切換結果會同步寫入 `config.json` 並跨工作階段保留。
- `/reasoning [planner|executor] [auto|high|medium|low|none]` (或 `/effort`)：即時調整並持久化 LLM 推理強度（預設 `auto` 交由模型／供應商決定；Auto-Route 模式下可分別調整 `planner` 與 `executor`，不帶參數時開啟互動選單，目前狀態同步顯示於底部狀態列）。
- `/tune [auto|full|minimal|nano]`：切換並持久化工具表面與上下文精簡配置檔，專為小視窗或本機模型最佳化（`auto` 依視窗自動選取：`<= 16K` 採 `nano`、`<= 32K` 採 `minimal`，其餘採 `full`）。
- `/session`：啟動歷史對話光棒管理選單，支援分頁檢視、載入（並同步回放歷史對話）與刪除。
- `/rewind`：將工作區檔案與／或對話歷史精準回溯至指定對話輪次開始前的狀態。
- `/fork [新標題]`：將目前對話複製為獨立新分支繼續探索，完整保留原會話紀錄。
- `/share [路徑] [--json] [--no-redact]`：匯出離線零 JS 靜態 HTML 頁面（嚴格 CSP `default-src 'none'`）或確定性 JSON 會話紀錄（預設自動去敏）。
- `/prune [<天數> | --keep <筆數>]` (或 `/session prune`)：手動清理過期或過多的歷史對話（預設清理超過 30 天或僅保留最近 20 筆，永遠保護進行中的對話並須二次確認）。
- `/new`：結束當前會話並開啟全新乾淨對話（自動原子性保存舊紀錄，完整重設上下文記憶、待送附件與用量）。
- `/rename <新標題>`：重新命名當前對話主題，便於日後在 `/session` 中識別。
- `--resume` / `-c <session_id>`（啟動參數）：執行 `pocket --resume` 可自動恢復最近一次對話，或執行 `pocket -c <session_id>`（`--conversation <session_id>`）載入指定會話（兩者互斥，`-c` 查無或格式／簽章無效時直接報錯結束）。兩者皆會將前次對話紀錄回放至畫面，且正常離開已存檔對話時會顯示可直接複製的 `-c <session_id>` 恢復指令。
- `/compact`：呼叫 AI 執行歷史對話摘要與修剪，快速回收 Context 視窗容量。
- `/clear`：僅清空記憶體中的對話歷史，保留當前待送附件與 Session ID。
- `/usage` (或 `/quota`)：顯示當前對話累計 Token 消耗量與上下文視窗水位。

#### 📂 檔案、工作區與上下文操作

- `/file <路徑>`：將本機檔案（文字檔、程式碼、PDF 等）加入待送附件佇列。對話中亦支援以 `@檔名` 進行行內引用。
- `/image <提示詞>`：呼叫圖像生成模型進行繪圖（若待送佇列有圖片附件，自動啟用圖生圖 / 影像編輯模式）。
- `/code-search <關鍵字>` (或 `/cs`)：利用本機 SQLite FTS5 極速全文檢索工作區程式碼，並將關鍵片段隱式加入 Context。
- `/activity` (或 `/changes`)：顯示本次會話異動過的檔案清單與查詢過的完整網址紀錄。
- `/add-dir <路徑>`：授權並新增額外的工作目錄。
- `/rm-dir [路徑]`：移除已授權的工作目錄（不帶參數顯示互動選單）。
- `/attachments`：列出當前待送佇列的所有附件。
- `/rm-file [編號或路徑]`：移除單一待送附件（不刪除實體檔案）。
- `/undo`：檢視 AI 修改檔案之備份歷史差異，並支援互動式還原。

#### 👥 子代理與客製技能 (Subagents & Skills)

- `/subagent <name> <任務>` 或 `/<name> <任務>`：**Zero-Token 路由**——系統於底層直接攔截並於**前景**啟動專屬子代理處理任務，不經主代理推論，零 Token 浪費（例如 `/researcher 搜集競品資料`）。
- `/parallel <name:task> | <name:task>`：於前景平行啟動多個子代理進行分工（Map 階段），並由背景自動總結彙整成單一最終報告（Reduce 階段）。_注意：代理間請使用直線符號 `|` 分隔_。
- `/bg <name> <任務>`：**非阻塞背景子代理**——於背景啟動唯讀子代理執行研究任務（最多同時 3 個），終端機立即交還輸入框，可持續進行其他前景對話。
- `/jobs [list | all | show [id] | collect [id|all] | cancel <id|all> | clear]`：管理背景子代理工作；預設僅顯示執行中與待取回項目，`all` 查看完整歷史，`show`／`collect` 省略 `id` 時開啟互動選單（`show` 僅預覽不耗用主對話 Token，`collect` 將完成報告注入主對話歷史，或用 `collect all` 一次全收），`clear` 清除已結束紀錄。
- `/schedule [in <時間> [--bg <子代理>] <內容> | every "<cron>" [--bg <子代理>] [--max <次數>] [--exact] <內容> | list | all | pause [id] | resume [id] | cancel [id|all] | clear | <自然語言>]`：**會話內背景排程**——建立零 Token 單次計時器或 5 欄位 Cron 週期排程（支援純提醒或唯讀背景子代理），亦可直接輸入自然語言交由主代理自動建立；僅於本次 CLI 開啟期間有效，執行 `/new` 時可選擇保留或停止。
- `/goal <長期目標描述>`：**長期目標提示詞引導**——為多步驟複雜任務注入結構化作業紀律（先拆解步驟、自主排錯、沙盒筆記防壓縮遺忘、嚴守安全規範與固定收尾回報），支援待送附件、`@路徑` 引用與 Auto-Route，同時維持會話標題與歷史回放精簡顯示。
- `/pr [參數]`、`/ci [參數]`、`/issue [參數]`：**內建指令巨集（Command Macros）**——隨附於 `commands/*.md` 的 GitHub 協作流程範本（支援 Lazy `github` MCP 自動啟用、無長期記憶時自動推斷儲存庫，並相容 Auto-Route）；亦可於 `~/.pocket-agent/commands/*.md` 或 `.agents/commands/*.md` 新增或覆寫自訂巨集。
- `/agents`：列出所有已註冊子代理的描述、指定模型、工具權限與最大輪次。
- `/skills [name]`：列出當前所有可用的全域與專案專屬技能 (Skills)，或檢視特定技能 SOP。
- `/learn`：由 AI 分析當前對話脈絡，互動式萃取並存為可重複呼叫的新技能。

<p align="center">
  <img src="docs/assets/02-main-3.png" alt="非阻塞背景唯讀子代理（/bg）與雙行即時狀態列" width="760" />
</p>

#### 🔧 系統設定與維護

- `/config`：啟動全域設定檔互動式編輯器（`locale` 項目提供可用語系光棒選單）。
- `/permissions`（或 `/perm`）：檢視與管理統一權限規則檔 `permissions.json`（支援 `mcp(server/tool)`、`mcp(server/*)`、`shell(prefix *)`）。
- `/mcp`（或 `/tools`）：檢視已連線、待命（Lazy）與已停用的 MCP 伺服器與工具清單，支援熱切換（`/mcp enable|disable|toggle`）與切換 SQLite 資料庫（`/mcp sqlite <路徑>`）。
- `/edit-policy [auto|ask|strict]`（或 `/edit`）：即時切換並持久化檔案編輯確認策略（預設 `auto` 自動放行 CWD 內一般檔案，工作區外路徑、隱藏設定目錄與代理控制檔仍強制確認；`ask` 逐次詢問；`strict` 永遠逐次確認）。
- `/clean`：手動觸發自動管家 (Housekeeping)，批次清理過期日誌、臨時截圖與溢出暫存。
- `/update`：檢查並立即套用 GitHub 最新 Commit 更新，自動儲存並重啟（僅限 Windows Modern Portable 版）。
- `/logout`：清除本機儲存的 OAuth 憑證。

> 💡 更多關於路徑解析、圖生圖細節及系統邊界行為，請詳閱：[CLI 操作與限制說明](docs/guides/cli-usage-limitations.md)。

#### 🖥️ 非互動無頭執行模式 (`pocket run`)

適用於 CI/CD 管線與 Shell 自動化腳本的單輪非互動執行模式：

```bash
pocket run "摘要近期程式碼變更" --json
git diff | pocket run "審查此 diff 風險" --json-schema schema.json
```

- 支援位置參數提示詞與管線 `stdin` 輸入（上限 `100,000` 字元，超限自動截斷並於 `stderr` 提示）、`--json` 結構化報告、`--json-schema`（純 Python 零依賴驗證與失敗自動重試）、`--accept-edits`、`--profile`、`--model` 與 `-v`／`--verbose`（互動終端機自動於 `stderr` 顯示進度、不污染 `stdout`）。
- 明確結束碼：`0` 成功、`1` 執行或驗證失敗、`2` 非互動確認閘門攔截需人工核准、`130` 遭 `Ctrl+C`（`SIGINT`）中斷。

---

## ⚡ Auto-Route 雙模型自動路由 (Dual-Model Auto-Route)

**Auto-Route** 將唯讀規劃（`Planner`）與全工具實作（`Executor`）分離至**同一供應商**下的兩個模型與推理強度設定（亦支援同一模型搭配不同 `reasoning_effort`），在確保規劃品質的同時兼顧執行速度與 Token 成本。

### 運作流程與核心機制

```mermaid
flowchart LR
    User(["使用者提問"]) --> Planner["Planner（唯讀規劃）"]
    Planner -- "純問答／唯讀分析" --> DirectReply(["直接回覆（P）"])
    Planner -- "單獨一輪 handoff_to_executor<br/>（潔淨交棒）" --> Executor["Executor（全工具實作）"]
    Executor -- "通過落地稽核" --> FinalReply(["最終回覆（P→E）"])
    Executor -- "遇阻／連續錯誤或軟失敗<br/>（report_to_planner）" --> Replan["內部 Re-plan<br/>（真實證據＋單輪帳本）"]
    Replan --> Planner
```

- **同供應商與唯讀邊界**：強制鎖定同一 `provider` 共用認證與連線池；`Planner` 僅開放唯讀安全工具、`ask_question` 與排程／控制工具（明確排除 `write_scratch_note`、寫檔與 Shell 指令；Planner 階段啟用 Lazy MCP 時僅回報可呼叫唯讀工具）。
- **同輪互斥交棒守衛**：強制 `handoff_to_executor`（與 `report_to_planner`）必須於單獨一輪呼叫並通過非空 `steps` 與 `target_files` 驗證，禁止與 `read_file`／`search_files` 同輪併發，從機制上杜絕「尚未讀取檔案就盲目交棒」；並輔以未授權工具引導、連續錯誤縮限及單次交棒稽核，防止 Planner 以缺少寫入工具為由提前中止。
- **潔淨交棒與歷史潔淨**：交棒時僅傳遞結構化藍圖（`target_files`、`steps`、`plan`、`replan_criteria`）與本輪唯讀摘要，消除藍圖重複與探索雜訊；所有內部交接與重規劃紀錄僅存於單輪工作區，絕不寫入持久化 `sessions/*.json`。
- **落地稽核與證據驅動重規劃**：`Executor` 結束前會核對計畫的 `target_files` 是否確實透過工具落地（防口頭交差或漏改）；遇阻塞、連續錯誤或多次可復原編輯軟失敗（如 `TARGET_NOT_FOUND`）時，會自動彙整真實失敗證據與單輪操作帳本內部交回 `Planner` 修正（上限由 `max_replans` 控制）。

### 啟用設定與即時控制

- **設定精靈與 `/model`**：可於 `pocket setup` 或對話中輸入 `/model`（或 `/model <provider> auto-route`）按供應商配置並持久化；不支援 `reasoning_effort` 的供應商（例如 Ollama）會自動略過推理強度選單。
- **雙角色推理強度調整**：透過 `/reasoning planner <effort>` 或 `/reasoning executor <effort>`（不帶參數開啟互動選單）獨立調整 `auto`／`high`／`medium`／`low`／`none`。
- **即時可視化**：底部狀態列會顯示目前配對（`⚡ provider · planner (H) → executor (M)`），階段橫幅同步顯示交棒 `summary` 與重規劃 `reason`，`Executor` 執行期間透過 `update_plan_steps` 即時渲染步驟進度樹，回覆頁尾則附帶路由摘要（`P`、`P (limit)`、`P→E`、`P→E, N replan`）。

| 啟用各供應商 Auto-Route（`pocket setup`／`/model`） | 設定 Planner／Executor 模型與推理強度 |
| :---: | :---: |
| ![設定精靈啟用 Auto-Route 選單畫面](docs/assets/01-setup-auto_route-1.png) | ![設定精靈 Planner／Executor 模型與推理強度設定畫面](docs/assets/01-setup-auto_route-2.png) |

### 進階參數與環境變數

| 設定鍵（`config.json`） | 環境變數 | 預設值 | 說明 |
| :--- | :--- | :--- | :--- |
| `auto_route.enabled` | — | `false` | 是否啟用 Auto-Route 雙模型自動路由。 |
| `auto_route.profiles.<provider>` | — | `{}` | 各供應商儲存的 `planner`／`executor` 模型與推理強度組合。 |
| `auto_route.max_replans` | `POCKET_AGENT_AUTO_ROUTE_MAX_REPLANS` | `3` | 單輪內部 `Executor → Planner` 最大重規劃次數。 |
| `auto_route.planner_max_rounds` | `POCKET_AGENT_PLANNER_MAX_ROUNDS` | `25` | 單次 `Planner` 階段工具呼叫輪次上限（`>= 2`）。 |
| `auto_route.executor_max_rounds` | `POCKET_AGENT_EXECUTOR_MAX_ROUNDS` | `50` | 單次 `Executor` 階段工具呼叫輪次上限（`>= 2`）。 |
| `auto_route.max_reviews` | `POCKET_AGENT_AUTO_ROUTE_MAX_REVIEWS` | `2` | 單輪 Planner 審查（中段進度／結尾一致性）次數上限。 |
| `auto_route.review_interval` | `POCKET_AGENT_AUTO_ROUTE_REVIEW_INTERVAL` | `8` | Executor 連續執行 N 輪工具後觸發中段 Planner 進度審查（`0` 停用）。 |
| `auto_route.final_review` | `POCKET_AGENT_AUTO_ROUTE_FINAL_REVIEW` | `"auto"` | 結束前是否由 Planner 核對異動檔案與目標清單（`auto`／`always`／`off`）。 |
| `auto_route.subagent_role` | `POCKET_AGENT_AUTO_ROUTE_SUBAGENT_ROLE` | `"executor"` | 未覆寫模型之子代理預設沿用之角色（`executor`／`planner`）。 |

```json
{
  "auto_route": {
    "enabled": true,
    "max_replans": 3,
    "planner_max_rounds": 25,
    "executor_max_rounds": 50,
    "profiles": {
      "openai": {
        "planner": { "model": "gpt-6-astra", "reasoning_effort": "high" },
        "executor": { "model": "gpt-6-astra-mini", "reasoning_effort": "medium" }
      }
    }
  }
}
```

> 📖 關於內部階段訊號與子代理三層路由的完整技術細節，請參閱 [三層式路由、分層配置與子代理機制](docs/architecture/routing-and-subagents.md)。

---

## ✨ 核心架構與特色 (Architecture & Features)

```mermaid
flowchart TB
    User(["👤 <b>使用者</b>"]) --> CLI["<b>CLI 前端介面</b><br/>Rich · prompt_toolkit · 斜線指令"]

    CLI --> Agent
    CLI -.->|"Zero-Token 路由"| Extensions

    subgraph Core["🧠 核心代理層"]
        Agent["<b>Agent 主迴圈</b><br/>流程協調 · 串流回應 · 非同步取消"]
        Context["<b>上下文管線</b><br/>動態預算 · 歷史壓縮 · 巨量輸出落盤"]
        Extensions["<b>子代理、技能與鉤子</b><br/>/parallel · /bg · SKILL.md · 生命週期 Hooks"]
        Agent <--> Context
        Agent <--> Extensions
    end

    subgraph Engines["🔌 LLM 引擎層（轉接器模式）"]
        EngineAdapters["<b>EngineFactory 與轉接器</b><br/>OpenAI · OpenRouter · Cerebras · Ollama · Standard"]
        LLMProviders["<b>模型供應商</b><br/>ChatGPT OAuth · GitHub Copilot · OpenCode · Azure · Cerebras · Gemini · Groq<br/>Mistral · SambaNova · Ollama · 自訂 v1"]
        EngineAdapters --> LLMProviders
    end

    subgraph Tools["🧰 工具與 MCP 擴充層"]
        ToolRegistry["<b>ToolRegistry 與 MCPManager</b><br/>統一派發 · 命名空間隔離 · 機密注入"]
        BuiltinTools["<b>內建工具</b><br/>檔案 · Shell · 網路 · 繪圖<br/>Doc/PDF/PPTX · RAG FTS5"]
        MCPServers["<b>MCP 伺服器</b>（Stdio / SSE / HTTP）<br/>Browser · GitHub · SQLite/MySQL/MSSQL/MongoDB<br/>Memory · RHEL · Windows RDP · NetDiag"]
        ToolRegistry --> BuiltinTools
        ToolRegistry --> MCPServers
    end

    subgraph Infra["🛡️ 安全治理、認證與沙盒"]
        Security["<b>安全與認證</b><br/>OAuth PKCE · OS Keyring / JWE<br/>Default-Deny 確認閘道"]
        LocalState[("<b>隔離沙盒與狀態保存</b><br/>~/.pocket-agent/<br/>簽章會話 · 日誌 · 落盤暫存")]
    end

    Agent --> EngineAdapters
    Agent --> ToolRegistry
    Security -.->|"憑證供給"| EngineAdapters
    Security -.->|"確認閘道"| ToolRegistry
    Agent -.->|"設定與會話"| LocalState
    Context -.->|"溢出落盤"| LocalState

    classDef entry fill:#1e293b,stroke:#64748b,stroke-width:1.5px,color:#f8fafc
    classDef hero fill:#1d4ed8,stroke:#60a5fa,stroke-width:2px,color:#ffffff
    classDef coreSub fill:#eff6ff,stroke:#3b82f6,stroke-width:1.5px,color:#1e3a8a
    classDef engine fill:#f5f3ff,stroke:#8b5cf6,stroke-width:1.5px,color:#4c1d95
    classDef tool fill:#ecfdf5,stroke:#10b981,stroke-width:1.5px,color:#065f46
    classDef infra fill:#fffbeb,stroke:#f59e0b,stroke-width:1.5px,color:#78350f

    class User,CLI entry
    class Agent hero
    class Context,Extensions coreSub
    class EngineAdapters,LLMProviders engine
    class ToolRegistry,BuiltinTools,MCPServers tool
    class Security,LocalState infra

    style Core fill:transparent,stroke:#3b82f6,stroke-width:1.5px,stroke-dasharray:5 3
    style Engines fill:transparent,stroke:#8b5cf6,stroke-width:1.5px,stroke-dasharray:5 3
    style Tools fill:transparent,stroke:#10b981,stroke-width:1.5px,stroke-dasharray:5 3
    style Infra fill:transparent,stroke:#f59e0b,stroke-width:1.5px,stroke-dasharray:5 3
```

> 使用者輸入經由 CLI 前端進入核心代理層，由上下文管線動態控管視窗預算，並協調 LLM 引擎轉接器、內建工具與 MCP 伺服器執行任務（輸入 `/<name>` 則可透過 Zero-Token 路由直接派發至子代理）。所有敏感操作均須通過 Default-Deny 確認閘道，憑證由作業系統 Keyring 或 JWE 加密庫保護，執行期日誌、簽章會話與溢出暫存皆隔離於 `~/.pocket-agent/` 以維持工作區零污染。

### 1. 雙軌大模型轉接架構 (LLM Engine Adapter Architecture)

- **OpenAI 核心 / OpenRouter 相容**：原生支援 ChatGPT Plus/Pro 最新協定，並相容於 OpenRouter，完美整合 Function Calling 與深度反思推理 (Reasoning)。
- **Ollama Chat Completions**：採用 Adapter Pattern 相容標準 API，內建 `<think>` 標籤狀態機剖析器。即使切換至本地開源推理模型 (如 DeepSeek-R1)，思考過程亦能無縫串流，並精準統計 Token 用量。
- **動態供應商與模型切換**：執行期間隨時透過 `/model` 秒級切換並持久化服務供應商、單模型或 Auto-Route 雙模型設定。

### 2. 本地文件產生與匯出 (Native Document Generation)

- **自動化文件排版**：無需依賴外網服務，內建 `create_docx`、`create_pdf` 與 `create_pptx` 原生工具。
- **無縫格式轉換**：透過自然語言指令，AI 即可自動整理專案脈絡，產出格式齊整的 Word 企劃書、PDF 說明文件或 PowerPoint 簡報。

### 3. 多重代理與擴充性 (Extensibility & Multi-Agent)

[![支援 MCP](https://img.shields.io/badge/MCP-supported-blue)](docs/architecture/mcp-architecture.md)

- **子代理與背景多工 (Subagents & Background Multitasking)**：支援在設定中定義多元人設（如研究員、架構師、稽核員），並提供**四種執行模式**——前景單一（`/<name>`、`run_subagent`）、前景平行（`/parallel`、`run_subagents_parallel`）、背景 LLM 自主派發（`start_background_subagent`／`check_background_subagent`）與背景 CLI 手動控制（`/bg`／`/jobs`）。背景模式採嚴格唯讀隔離且不阻塞前景對話，並具備「**先預覽再決定是否注入**」機制（`/jobs show` 僅供人眼預覽、不佔後續主對話每輪上下文 Token；需要主代理接手時再以 `/jobs collect` 匯入歷史），搭配終端機雙行即時狀態列、非侵入式完成通知與回覆頁尾徽章；完整模式比較請參閱 [三層式路由、分層配置與子代理機制](docs/architecture/routing-and-subagents.md)。
- **事件鉤子 (Hooks)**：支援在 `before_send`、`after_response`、`before_tool`、`after_tool` 綁定本機指令，提供 `match_tools`／`match_paths` 過濾、`blocking` 否決、`inject_output` 上下文回饋、跨平台環境變數截斷與逾時行程樹終止。
- **MCP (Model Context Protocol)**：完整支援 Stdio、SSE 與 Streamable HTTP，可於 `mcp_config.yaml` 透過 `enabled: true/lazy/false` 彈性控制啟動載入方式（省略預設為 `true`；`lazy` 支援透過 `activate_mcp_server` 按需熱掛載），輕鬆掛載本機檔案系統、資料庫或遠端工具。隨附提供：
  - `browser_mcp.py`：純 Python 網頁自動化操作，直接沿用系統 Edge/Chrome，支援 CDP 連接與 Cookie 狀態繼承。
  - `github_mcp.py`：GitHub Issue / PR / Diff / Review / CI 檢索、範本感知 PR 建立與留言互動。
  - `sqlite_mcp.py` / `mysql_mcp.py` / `mssql_mcp.py` / `mongodb_mcp.py`：本機與遠端資料庫結構探查、唯讀查詢（支援可選 `output_format` 結構化輸出與雙語排障提示），並支援 `--standalone` 供外部 MCP Client（如 Claude Desktop、Antigravity）獨立掛載。
  - `memory_mcp.py`：基於本機 JSON 的長期跨對話記憶檢索，召回時自動檢查工作區提及檔案雜湊與 Git `HEAD` 並發出過期警示。
  - `rhel_mcp.py`：遠端 Linux (RHEL) 主機 SSH 結構化唯讀巡檢與系統日誌診斷。
  - `win_rdp_mcp.py`：遠端 Windows 主機 RDP (Port 3389) 視覺控制與唯讀巡檢。
  - `netdiag_mcp.py`：預設停用並強制逐次人工確認之網站與網路跨單位舉證診斷（`DNS → TCP → TLS → HTTP` 階段式探測與多解析器 DNS 比對）。
- **CLI 動態捷徑 (Zero-Token Routing)**：輸入 `/<name>` 直接啟動子代理，跳過主代理的 LLM 推理，達成零 Token 消耗的高速派發。
- **公開技能（Agensi 技能市集）**：PocketAgent 原生支援通用的 `SKILL.md` 技能規格，能與其他主流 AI 代理工具（如 Claude Code、Cursor 等）無縫共用同一套工作流，不綁定單一平台。以下兩個由本專案作者發布的實戰技能，可作為隨插即用的參考範例，展現 PocketAgent 在嚴謹工程開發與技術簡報交付上的實際運作效果：
  - [Plan-Build-Verify — Safe AI Coding with Approval & TDD](https://agensi.io/skills/plan-build-verify)（三階段審核開發與 TDD 驗證管線）
  - [Reveal.js Presentation — From Notes to HTML Slides](https://agensi.io/skills/reveal-js-presentation-from-notes-to-html-slides)（筆記轉 HTML 簡報、Mermaid 圖表與 PDF 匯出）

### 4. 企業級安全治理與工作區零污染 (Enterprise Governance)

- **CLI 指令與分級寫檔確認**：Shell 指令強制彈出確認視窗 `[y: 單次 | a: 本次對話 | A: 加入白名單 | c: 自訂指示 | N: 拒絕]`；檔案編輯依 `edit_policy` 分級管控（預設 `auto` 自動放行工作區 CWD 內一般檔案，對 CWD 外、隱藏設定目錄、代理控制檔與 Auto-Route 規劃外目標強制升級確認，僅提供 `[y: 單次 | a: 本檔本次對話 | c: 自訂指示 | N: 拒絕]`，不寫入指令白名單）。
- **MCP Default-Deny 授權**：外部 MCP 工具預設強制要求使用者確認，僅有列於 `safe_read_tools` 清單的唯讀操作方可免確認放行。
- **敏感資訊注入 (Inject) 與動態詢問**：連線密碼或 API Key 支援於執行期由終端機隱藏輸入（僅存於記憶體，不寫入 Context 與日誌），或透過 `inject` 自動抹除 LLM Schema 中的機密欄位。
- **指令沙盒與企業端點強化 (Shell Sandbox)**：支援透過 `USE_SANDBOX=win-low-il` 啟用 Windows 免管理員核心唯讀沙盒（Restricted Token ＋ Low Integrity Level `S-1-16-4096`，自動重導向 `TEMP`／`pytest`／`ruff`／`mypy`／`npm`／`XDG_CACHE_HOME` 快取至隔離暫存區；僅隔離 `run_command`，透過原生檔案工具修改程式碼無須關閉沙盒），或透過 `USE_SANDBOX=docker` 將指令隔離於短生命週期容器執行。同時內建 `cwd` UNC／工作區外防護、Windows ADS／保留裝置名攔截、可調式 Job Object 資源與 UI 隔離、分級環境變數清理（`scrub`／`allowlist`）與 LOLBin 警示。
- **安全 `.env` 載入與不可信內容世代升級閘門**：自動攔截 `.env` 中的高風險環境變數覆寫（`PATH`、`PYTHONPATH`、`LD_PRELOAD`、Proxy 等）；一旦對話讀入不可信網頁或外部 MCP 回應，會推進 `untrusted_epoch` 並於當世代首次寫檔時升級確認（確認 `a` 放行單檔或 `Shift+Tab` 確認本世代後，同世代內免重複詢問）。受信任本機 Stdio MCP（如 `memory`、`sqlite`，可透過 `system.trusted_mcp_servers` 或 `mcp_config.yaml` 的 `trusted` 欄位設定）不誤觸警報，遠端與高敏感 MCP 則維持不可信。
- **Context Budget 與復原管線**：動態控管視窗水位，整合巨量輸出落盤虛擬化（含 `Failure Capsule` 失敗摘要）、歷史壓縮（`HistoryCompactor`）、截斷自動續接、`read_file` 同區段去重、結構化 `[EDIT_RECOVERY]` 復原證據與多語言 PageRank Repo Map。
- **工作區零污染 (Zero Project Pollution)**：所有執行期產生的工具溢出檔案、截圖與筆記暫存，一律自動隔離於全域 `~/.pocket-agent/scratch/<session_id>/` 沙盒中（系統日誌集中於 `~/.pocket-agent/logs/`），專案目錄絕不產生未受追蹤的暫存檔案，確保 Git 狀態絕對乾淨。

### 5. 深入架構與實作文件 (Deep Dive Documentation)

如需深入探討 Pocket Agent 的架構設計，請參考隨附的技術規格文件：

- **系統核心架構 (`docs/architecture/`)**：
  - [認證與敏感憑證保護機制 (OAuth 2.0 PKCE + OS Keyring)](docs/architecture/security-and-auth.md)
  - [企業受限環境沙盒強化與第 3 階段擴充藍圖](docs/architecture/enterprise-sandbox-roadmap.md)
  - [多軌大模型轉接架構 (LLM Engine Adapter)](docs/architecture/llm-adapter-architecture.md)
  - [上下文管理架構 (Context Budget & Compaction)](docs/architecture/context-management-architecture.md)
  - [三層式路由、分層配置與子代理機制](docs/architecture/routing-and-subagents.md)
  - [MCP 伺服器掛載與安全注入機制](docs/architecture/mcp-architecture.md)
  - [Hooks 生命週期機制](docs/architecture/hooks-lifecycle.md)
  - [系統架構總覽](docs/architecture/architecture-generated.md)
  - [排程作業與管家機制](docs/architecture/scheduled-jobs-generated.md)
- **設定與操作手冊 (`docs/guides/`)**：
  - [設定檔規格說明書 (Configuration Specification)](docs/guides/configuration-specification.md)
  - [CLI 操作與限制說明 (CLI Usage & Limitations)](docs/guides/cli-usage-limitations.md)
  - [開發者指南](docs/guides/developer-guide-generated.md)
  - [運維手冊](docs/guides/runbook-generated.md)
- **外部調研與演算法原理 (`docs/research/`)**：
  - [子代理權限與工作區隔離評估報告](docs/research/agent-workspace-architecture-report.md)
  - [圖解 BM25 評分與 SQLite FTS5 檢索機制](docs/research/bm25-visual-explanation.md)
  - [Python 發布方式分析（PyInstaller 與 Bundled Python env）](docs/research/python-distribution-analysis.md)

---

## ⚙️ 進階設定與客製化 (Configuration & Customization)

### 全域系統設定 (`config.json`)

PocketAgent 的全域設定檔位於 `~/.pocket-agent/config.json`，採巢狀 JSON 格式。您可直接手動修改，或透過 CLI 的 `/config` 指令互動調整。常見設定項目：

```json
{
  "active_provider": "openai",
  "active_model": "gpt-6-astra",
  "locale": "zh_TW",
  "system": {
    "max_tool_rounds": 20,
    "log_level": "WARNING",
    "use_sandbox": "none",
    "context_window": null,
    "context_reserve_output": 4096,
    "auto_update": true
  }
}
```

> 完整設定規格說明請參考：[設定檔規格說明書](docs/guides/configuration-specification.md)。

---

### 分層配置與工作區規範 (`AGENTS.md`)

PocketAgent 支援階層式指令疊加，讓您無需修改全域設定，即可為個別專案定義專屬規範與技能：

```text
載入順序：全域常識 (~/.pocket-agent/instructions.md)
          ⬇ 疊加合併
          專案規範 (目標目錄/AGENTS.md 或 .agents/AGENTS.md)
          ⬇ 技能探索 (專案同名技能優先遮蔽全域技能)
          專案技能 (.agents/skills/*/SKILL.md)
```

1. **全域規範**：若有跨專案通用的開發原則（例如：一律使用繁體中文、撰寫型別註釋），請建立 `~/.pocket-agent/instructions.md`。每次啟動皆會自動作為基礎 System Prompt。
2. **專案入口規範 (`AGENTS.md`)**：在目標專案根目錄建立 `AGENTS.md`（或 `.agents/AGENTS.md`）。啟動時將自動附加於全域規範後方，並自動遞迴展開內容中所連結的專案 Markdown 檔案（累計上限 `24,000` 字元，超出部分改由 `read_file` 工具按需讀取）。
3. **專案自訂技能 (`.agents/skills/`)**：在專案中建立 `.agents/skills/<skill-name>/SKILL.md`，代理將優先感知並動態載入該技能，自動覆寫全域同名技能。

---

### 外部 MCP 伺服器掛載與注入

如需擴充工具，請複製專案提供的 [`mcp_config.example.yaml`](mcp_config.example.yaml) 為 `mcp_config.yaml`：

- **原始碼開發環境**：直接放置於專案根目錄 `mcp_config.yaml`（已受 `.gitignore` 保護）。
- **打包發布版 (Portable)**：放置於使用者全域目錄 `~/.pocket-agent/mcp_config.yaml`。

```yaml
servers:
  browser:
    transport: stdio
    command: python
    args: ['mcp_servers/browser_mcp.py']

  github:
    transport: stdio
    command: python
    args: ['mcp_servers/github_mcp.py']
    safe_read_tools:
      - github_list_prs
      - github_read_issue
    env:
      GITHUB_TOKEN: '' # 建議留空，首次呼叫時於終端機安全隱藏輸入
```

- **`safe_read_tools`（唯讀白名單）**：列入清單的工具可免除每次的 `[y/N]` 互動確認。
- **連線參數動態詢問**：`env` 內的帳號、密碼、Token 欄位若留空或省略，CLI 會在首次使用時於終端機提示輸入，僅暫存於記憶體，保護機密不外洩。

---

## 🛠️ 開發與貢獻 (Development & Contributing)

我們非常歡迎社群參與開發！在提交 Pull Request 前，請遵循以下開發規範：

### 1. 本機開發環境建置

本專案將「正式環境」與「開發測試環境」相依套件明確分離：

```bash
# 1. 複製儲存庫並進入目錄
git clone https://github.com/zanta0529/pocket-agent.git
cd pocket-agent

# 2. 建立並啟用 Python 3.14+ 虛擬環境
python -m venv venv
# Linux / macOS:
source venv/bin/activate
# Windows (CMD):
venv\Scripts\activate.bat

# 3. 升級 pip 並安裝執行期與開發測試套件 (pytest, ruff 等)
pip install --upgrade pip
pip install -r requirements.txt -r requirements-dev.txt

# 4. 以可編輯模式 (Editable Mode) 安裝專案 CLI
pip install -e .
```

> 💡 若想快速在本機啟動而不想手動建立 `venv`，亦可直接執行專案根目錄的 `run.bat`（Windows）、`./run.sh`（Linux）或 `./run.command`（macOS）。

### 2. 依賴套件維護規範

- **直接相依來源**為 `requirements.in` 與 `requirements-dev.in`。
- **嚴禁手動修改** `requirements.txt` 與 `requirements-dev.txt`（這些檔案是由 `pip-compile` 自動產生的版本鎖定檔）。
- 若需新增或調整套件，請修改 `.in` 檔案後重新編譯：

  ```bash
  pip-compile requirements.in
  pip-compile requirements-dev.in
  ```

### 3. 靜態分析與程式碼風格檢查

本專案採用 **Ruff** 維護程式碼品質，行長上限嚴格為 **120 字元**，並要求 UTF-8 編碼與 LF 換行：

```bash
# 格式化檢查
python -m ruff format --check .

# Lint 規則檢查
python -m ruff check .

# 依賴完整性檢查 (掃描是否有未登記於 requirements.in 的 import)
python scripts/check_imports.py src scripts --req requirements.in --ignore tiktoken
python scripts/check_imports.py tests --req requirements.in --req requirements-dev.in
```

### 4. 執行自動化測試

```bash
# 執行完整測試套件
python -m pytest tests/

# 執行特定測試
python -m pytest tests/test_cli_flow.py
```

---

## 📦 發布與建置 (Build & Deployment)

專案提供了統一的發布打包工具：

```cmd
build.bat
```

執行後將顯示模式選擇：

1. **舊版 PyInstaller (Legacy)**（預設）：將專案編譯為單一二進位執行檔（可能觸發防毒軟體信譽隔離警告）。
2. **新版 Portable (Modern) [推薦]**：免安裝的可攜式發佈包。將官方 Python 執行環境與相依套件完整打包至 `dist/PocketAgent-portable.zip`，避開防毒軟體誤判。使用者解壓後執行 `pocket.bat` 即可使用，且支援線上無縫自動更新。

---

## ⚠️ 免責聲明 (Disclaimer)

1. **按「現狀」提供且無任何擔保**：本專案及其隨附之所有元件（包含但不限於核心代理引擎、子代理、自動化腳本，以及所有內建與外掛之 MCP 伺服器，例如網頁自動化 `browser_mcp`、遠端 Linux 巡檢 `rhel_mcp`、遠端 Windows 桌面控制 `win_rdp_mcp`、資料庫工具與本機終端機執行工具）均依「現狀（AS IS）」提供，不附帶任何明示或默示之保證（包含但不限於適售性、特定用途適用性、正確性或無侵權保證）。
2. **AI 非確定性與操作風險自負**：大型語言模型（LLM）本質上具有非確定性，可能產生幻覺（Hallucination）、誤判上下文或執行非預期之操作（包含但不限於修改或刪除本機／遠端檔案、變更系統組態、執行系統命令、操控遠端桌面或瀏覽器工作階段、讀寫資料庫，以及產生第三方 API 額度或費用消耗）。使用者應於受控環境中審慎使用、親自核對每一次權限確認提示，並完全自行承擔所有操作風險與資料備份責任。
3. **第三方服務條款與合規責任**：使用者透過本工具串接任何第三方服務或驗證機制（如 OpenAI、Google、OpenRouter 或其他模型供應商）時，應自行確認並遵守各該平台之服務條款（Terms of Service）、使用政策、企業資安規範及所在地法令。若因使用本工具導致第三方帳號受限、停權或違反相關規定，概由使用者自行負責。
4. **責任限制**：在適用法律允許之最大範圍內，無論基於契約、侵權行為或其他法律理論，原作者與貢獻者對於使用者或任何第三方因使用、誤用、依賴或無法使用本軟體及其內建／外掛 MCP 工具所生之任何直接、間接、附帶、特別、衍生性或懲罰性損害（包含但不限於資料遺失或毀損、系統故障、業務中斷、資安事件、帳號處分、金錢損失或第三方索賠），縱使事前已被告知該等損害發生之可能性，**均不負任何法律責任或賠償義務，一切後果皆與原作者無關**。一旦下載、安裝、執行或以任何方式使用本專案，即表示您已完整閱讀、理解並同意上述所有條款。

---

## 📜 授權條款 (License)

本專案採用 [MIT License](LICENSE) 授權條款釋出。詳細內容請參閱本儲存庫根目錄的 `LICENSE` 檔案。
