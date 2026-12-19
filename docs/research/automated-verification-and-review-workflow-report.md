# AI 代理自動化回歸測試與獨立第三方審查流程設計評估

> 本文件彙整 PocketAgent 導入「改碼後自動化回歸測試」與「獨立第三方視角審查（正確性、需求符合度、專案規範、資安議題）」之架構設計建議，屬評估與設計提案，非已交付規格。分析依據 2026-12-18 版本庫實際程式碼與規範文件，未執行實際測試或基準量測。

## 1. 核心結論

要讓 AI 代理在完成程式碼修改後，穩定進行回歸測試與第三方審查，最關鍵的原則是**避免「同一個寫碼對話脈絡順手自審」**（易落入自我評審偏差 Self-Judgment Bias 與上下文汙染），改採**三層漏斗式閘門（Deterministic Gate → Independent Reviewer → Bounded Convergence）**：

1. **先跑機器，再讓 LLM 審語意**：語法、格式、型別、依賴分層、靜態資安掃描（SAST／Secret Scan）與回歸測試屬確定性客觀證據，必須優先由機器產出，再交給審查者判讀。
2. **第三方審查必須採獨立新鮮上下文（Fresh Context）**：審查者嚴格唯讀，不繼承實作過程的冗長對話與辯解脈絡，僅輸入「原始需求、實際異動／Diff、專案規範與第一層機器證據」。
3. **有界回修與證據誠信**：審查發現須強制分級（`Blocker`／`Warning`／`Nit`），僅 `Blocker` 觸發自動回修且設輪次硬上限；報告必須明確區分「機器實測通過」與「靜態審查／待手動驗證」。

PocketAgent 目前已具備大部分核心積木——[routing.py](../../src/pocket_agent/core/routing.py) 的 Auto-Route `Planner Review`、[verifier.md](../../subagents/verifier.md)、[failure_capsule.py](../../src/pocket_agent/core/failure_capsule.py)、[hooks.py](../../src/pocket_agent/extensions/hooks.py) 與 `pocket run`——可採漸進式納入，無須大幅重構核心。

---

## 2. 建議的目標驗證流程（三層漏斗）

```mermaid
flowchart TD
    Impl["1. 實作完成（Executor / 主代理）"] --> Gate1["第一層：確定性客觀檢查<br/>Lint / 型別 / 分層守衛 / SAST / 回歸測試"]
    Gate1 -- "失敗（未達重試上限）" --> Fix1["依 FailureCapsule 摘要自動修復"]
    Fix1 --> Gate1
    Gate1 -- "通過（或受控環境標記待手動跑）" --> Gate2["第二層：獨立新鮮上下文 Reviewer<br/>僅輸入：原始需求 + 實際 Diff + 專案規範 + 第一層證據"]
    Gate2 --> Judge{"審查分級判定"}
    Judge -- "有 Blocker（邏輯錯 / 漏需求 / 違規範 / 資安）<br/>且未達 max_reviews 上限" --> Fix2["派回實作端精準修復"]
    Fix2 --> Gate1
    Judge -- "通過 / 僅 Nit 建議 / 達上限" --> Deliver["第三層：交付結構化驗收報告<br/>明確區分「已實測通過」與「靜態審查／待手動驗證」"]
```

### 第一層：確定性客觀檢查（Deterministic Gate）

- **檢查範圍**：格式與 Lint（`ruff`）、相依與分層守衛（`scripts/check_imports.py`、`test_architecture_layering.py`）、多語系對稱（`test_i18n.py`）、靜態資安與機密掃描（如 `bandit`／`semgrep`／`gitleaks`）以及自動化回歸測試（`pytest`）。
- **依環境授權邊界分流**：
  - **允許自動驗證之專案／沙盒環境**：透過 `permissions.py` 設定精準測試白名單，或在已核准的 Docker 環境以 `system.use_sandbox=docker` 執行 `run_command`；此模式只隔離該 Shell 命令，不隔離原生 `fs` 或 MCP，且 WSL 僅為相容性執行方式、不是安全沙盒。失敗時可由 [failure_capsule.py](../../src/pocket_agent/core/failure_capsule.py) 提煉精簡錯誤摘要供人工或受控流程修復，並設重試上限（建議 2～3 次，超限觸發 `report_to_planner`）。
  - **禁止自動執行 Shell 之受控環境（例如本專案 [PROJECT_INSTRUCTIONS.md](../PROJECT_INSTRUCTIONS.md) 第 6 節規範）**：不應由 AI 繞過規範代跑測試；改由使用者手動執行預先整理之驗證指令，或推送分支觸發 GitHub CI，再交由 [verifier.md](../../subagents/verifier.md) 綁定最新 `Head SHA` 彙整真實證據（若使用者欲於改檔當下先捕捉語法錯誤，可自行選擇在 [hooks-lifecycle.md](../architecture/hooks-lifecycle.md) 記載之 `hooks.json` 配置 `after_tool` ＋ `inject_output`）。

### 第二層：獨立第三方語意審查（Independent Fresh-Context Reviewer）

- **隔離與輸入契約**：
  - 審查者須於全新獨立上下文執行且**嚴格唯讀**，避免繼承實作端對話雜訊與確認偏誤。
  - 僅提供四類精煉輸入：**原始需求與驗收標準**、**實際異動檔案／Diff**、**專案規範（`AGENTS.md`／`PROJECT_INSTRUCTIONS.md`）**、**第一層機器檢查真實輸出**。
  - 建議審查者固定採用高推理模型（例如 Auto-Route 的 Planner 角色，或透過子代理定義檔覆寫較強／異質模型），以降低與實作端同源盲點。
- **四維審查清單**：
  1. **正確性與回歸風險**：邏輯邊界條件、例外處理、既有呼叫端契約相容性、併發與取消收斂。
  2. **需求符合度**：是否完整覆蓋驗收條件、有無遺漏項目或非預期範圍外異動（Plan Drift）。
  3. **專案規範指引**：架構分層、`minimal-change`、設計模式契約、多語系對稱與編碼／錯誤前綴規範。
  4. **資安與信任邊界**：輸入驗證、路徑穿越／命令注入、權限確認閘門（`fail-closed`）、不可信內容汙染（`untrusted_epoch`）、機密遮罩與零明碼落盤。
- **強制嚴重度分級**：
  - `Blocker（必修）`：客觀邏輯缺陷、需求缺漏、違反安全／規範紅線或確認回歸。
  - `Warning（須人工知悉）`：潛在風險、可維護性隱憂或未驗證缺口。
  - `Nit（純建議）`：次要風格或可選優化。
  - **原則**：僅 `Blocker` 允許打回實作端自動修正；`Warning` 與 `Nit` 一律列於交付報告由人類決定，防止為偏好問題無限返工。

### 第三層：有界回修與證據誠信收斂

- **防無限迴圈（Bounded Loop）**：限制「審查 → 修復」循環最多 `1～2` 輪（可沿用 `auto_route.max_reviews` 機制）；達上限仍有殘留 `Blocker` 時立即停止並交由人類決策。
- **證據誠信紅線**：交付摘要必須嚴格區隔「機器實測狀態（通過／失敗／未驗證／舊提交結果）」與「第三方靜態審查結論」，絕不以靜態檢閱冒充回歸測試通過。
- **資安雙軌並進**：LLM 擅長識別架構與邏輯層資安漏洞（如權限繞過、信任邊界破壞、fail-open），但易漏檢套件 CVE 與細微規則；資安把關應結合「機器 SAST／Secret Scan」與「獨立 Reviewer 威脅視角檢視」。

---

## 3. 三種落地整合方案比較

| 比較維度       | 方案 1：專職唯讀子代理 ＋ 指令巨集（零核心改碼）                                                                               | 方案 2：升級 Auto-Route `Planner Review` 閉環                                                                                                                 | 方案 3：CI ／ Headless 獨立把關（`pocket run` ＋ CI）                                                                          |
| :------------- | :----------------------------------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------ | :----------------------------------------------------------------------------------------------------------------------------- |
| **實作位置**   | 新增 `subagents/reviewer.md` ＋ `commands/review.md`（可搭配選配 `hooks.json`）                                                | 擴充 [routing.py](../../src/pocket_agent/core/routing.py) 的 `final_review` 階段（參考 [routing-and-subagents.md](../architecture/routing-and-subagents.md)） | GitHub Actions 跑全套測試與 SAST ＋ `pocket run --json-schema` 或本機 [verifier.md](../../subagents/verifier.md) 綁定 SHA 核對 |
| **主要優點**   | 導入最快、零核心維護負擔、100% 符合 `minimal-change`；可獨立隨叫隨審，亦支援 `model` 覆寫與 `/parallel` 平行分責（功能＋資安） | 在 Auto-Route 模式下全自動閉環（Executor 改完 → 自動審查 → 有 `Blocker` 自動派修），已具備 `Mutated Files` vs `Target Files` 比對骨架                         | 與本機開發環境完全隔離，可克服 Windows 受控環境無法自動執行測試的限制；產出綁定 `Head SHA` 之可稽核紀錄                        |
| **限制與風險** | 屬主動觸發（使用者下指令或主代理呼叫），不會強制介入每次單模型修改                                                             | 現行 `Planner Review` 與規劃階段共用同一 Planner 脈絡，獨立性略遜於完全新鮮上下文的 `reviewer`；須控管額外 Token 與延遲                                       | 回饋週期較慢（須推分支上遠端），較適合合併前最終閘門而非寫碼中的即時修復                                                       |
| **適用階段**   | **首選起點**：低成本驗證審查提示詞品質與誤報率                                                                                 | **中期主力**：適合 Auto-Route 成為預設自動品質把關                                                                                                            | **企業／正式合併必備**：與方案 1 或 2 互補                                                                                     |

---

## 4. 建議導入順序

1. **第一步（先立基準、零核心改碼 — 方案 1）**：
   - 建立嚴格唯讀、獨立新鮮上下文的 `subagents/reviewer.md`，內建四維審查清單（正確性／需求／規範／資安）與 `Blocker / Warning / Nit` 結構化輸出格式，先以 3～5 次真實變更實測並調降誤報率。
   - 針對高風險或跨模組變更，可搭配 `/parallel` 同時派發功能規範審查與專職資安審查子代理並行檢視同一份異動。
2. **第二步（明確定義回歸測試執行權邊界）**：
   - 依使用情境擇一落地：透過專案級白名單執行經核准的測試命令；或在已核准的 Docker 環境以 `system.use_sandbox=docker` 讓 `run_command` 執行測試；若無法提供 Docker，則維持「人類手動執行／CI 執行 ＋ [verifier.md](../../subagents/verifier.md) 核對真實輸出」。注意，Docker 模式只隔離 Shell 命令，不隔離 `fs`／MCP；WSL 也不可視為安全沙盒。
3. **第三步（收斂進 Auto-Route 自動閉環 — 方案 2）**：
   - 待審查契約經實戰驗證成熟後，再升級 [routing.py](../../src/pocket_agent/core/routing.py) 之 `final_review` 階段：隔離 Executor 探索雜訊、注入四維檢查表與測試證據，並嚴格限制僅對 `Blocker` 觸發有界回派（上限 `max_reviews`）。

---

## 5. 待確認決策點

進入實際設計或實作前，建議先確認以下兩項範圍：

1. **適用範圍**：此流程優先服務於 **PocketAgent 本身開發**，還是作為 **PocketAgent 內建給所有開發專案使用的通用機制**？
2. **回歸測試執行模式**：在目標使用環境中，傾向 **透過白名單／沙盒允許 AI 自動執行測試指令**，還是 **維持由使用者手動執行（或 CI 執行）後，再交由 AI 進行獨立審查與修補**？
