# Pocket Agent 多軌大模型轉接架構 (LLM Engine Adapter)

為了解決不同 LLM 提供者在 API 規格、認證方式與進階功能（例如 Reasoning 推理過程）上的差異，Pocket Agent 採用 **Adapter Pattern（轉接器模式）** 搭配 **EngineFactory**，將底層模型通訊抽象化為統一的 `BaseEngine` 介面與 `AsyncGenerator` 事件流（`EventText`、`EventThinking`、`EventToolCallStart`、`EventUsage` 等），確保上層 CLI 與 Agent 主迴圈能無縫切換供應商。

## 架構設計視覺化

`EngineFactory`（`src/pocket_agent/engines/factory.py`）依據顯式傳入的 `provider` 選擇對應引擎類別：

```mermaid
classDiagram
    class BaseEngine {
        <<interface>>
        +stream_chat(input, tools, ...) AsyncGenerator
        +context_window() int?
    }

    class OpenAIResponsesEngine {
        +stream_chat()
        +context_window() int?
        -支援 openai 與 openai-api
        -原生解析 Responses API 與 reasoning_content
        -回傳實際 input_tokens 用量
    }

    class OpenAISiwcEngine {
        +stream_chat()
        +context_window() int?
        -支援 openai_siwc (Sign in with ChatGPT)
        -透過 additional_tools 與 developer 角色送出請求
        -supports_image_generation = False
    }

    class OpenRouterEngine {
        +stream_chat()
        +context_window() int?
        -支援 openrouter
        -整合 OpenRouter 專屬標頭與推理參數
    }

    class OllamaChatEngine {
        +stream_chat()
        +context_window() int?
        -支援 ollama 與 ollamacloud
        -傳遞 low / medium / high / none 推理強度
        -內建 State Machine 解析 think 標籤
        -回傳 prompt_tokens 用量
    }

    class CerebrasEngine {
        +stream_chat()
        +context_window() int?
        -支援 cerebras
        -處理 reasoning_effort 與 parsed 推理串流
        -探測 public models 視窗 (max_context_length)
    }

    class GroqEngine {
        +stream_chat()
        +context_window() int?
        -支援 groq (含 stream_options 用量)
        -處理 reasoning_effort 與 parsed 推理串流
        -探測 /models 視窗 (context_window)
    }

    class AzureEngine {
        +stream_chat()
        -支援 azure (含 stream_options 用量)
        -傳遞 low / medium / high 推理強度
    }

    class MistralEngine {
        +stream_chat()
        +context_window() int?
        -支援 mistral
        -傳遞 low / medium / high / none 推理強度
        -探測 /models 視窗 (max_context_length)
    }

    class SambaNovaEngine {
        +stream_chat()
        -支援 sambanova (含 stream_options 用量)
        -傳遞 low / medium / high 推理強度
    }

    class OpenCodeEngine {
        +stream_chat()
        +context_window() int?
        +parse_api_error() str?
        -支援 opencode (Console / Go，含 stream_options 用量)
        -傳遞 low / medium / high / none 推理強度
        -探測 /inference 與 /inference/go 模型視窗與 FreeTierError 403 提示
    }

    class GeminiEngine {
        +stream_chat()
        -支援 gemini 與 gemini_oauth
        -傳遞 low / medium / high / none 推理強度
    }

    class StandardChatCompletionsEngine {
        +stream_chat()
        +context_window() int?
        +parse_api_error() str?
        -支援 openai-compatible
        -共用 delta.reasoning、結構化 thinking 區塊、ThinkTag 狀態機、429 標頭與視窗探測基底
    }

    class GitHubCopilotEngine {
        +stream_chat()
        +context_window() int?
        +get_quota() QuotaInfo
        -優先依 /models supported_endpoints 選擇端點
        -中繼資料缺漏或多端點時才使用名稱後備規則
    }

    class EngineFactory {
        +create(provider, client, model) BaseEngine
    }

    BaseEngine <|-- OpenAIResponsesEngine
    OpenAIResponsesEngine <|-- OpenAISiwcEngine
    BaseEngine <|-- OpenRouterEngine
    BaseEngine <|-- OllamaChatEngine
    BaseEngine <|-- StandardChatCompletionsEngine
    StandardChatCompletionsEngine <|-- CerebrasEngine
    StandardChatCompletionsEngine <|-- GroqEngine
    StandardChatCompletionsEngine <|-- AzureEngine
    StandardChatCompletionsEngine <|-- MistralEngine
    StandardChatCompletionsEngine <|-- SambaNovaEngine
    StandardChatCompletionsEngine <|-- OpenCodeEngine
    StandardChatCompletionsEngine <|-- GeminiEngine
    StandardChatCompletionsEngine <|-- GitHubCopilotEngine
    GitHubCopilotEngine --> OpenAIResponsesEngine: 依目錄能力或後備規則委派
    EngineFactory --> BaseEngine: 根據 provider 建立實體
```

## `<think>` 標籤狀態機剖析機制 (State Machine)

OpenAI 等雲端模型原生支援獨立的推理區塊（Reasoning Content），但部分本地端開源模型（例如 DeepSeek-R1）會將思考過程以 `<think>...</think>` 標籤包裹，混在純文字回覆中一併串流回傳。

為此，`OllamaChatEngine` 內建了**串流狀態機 (Streaming State Machine)**，在收到每個文字區塊 (chunk) 時即時剝離思考內容與正式回覆，使 CLI 能獨立折疊或渲染思考過程，不污染主對話輸出：

```mermaid
flowchart TD
    Chunk[接收 LLM Streaming Chunk] --> IsInThink{目前是否在思考狀態?<br>in_think_block}

    IsInThink -- 否 (False) --> CheckThinkStart{文字包含 &lt;think&gt; 嗎?}
    CheckThinkStart -- 是 --> YieldTextBefore[送出 &lt;think&gt; 前的正式文字]
    YieldTextBefore --> SetThinkTrue["切換至思考狀態 (True)"]
    SetThinkTrue --> ProcessThinkData[處理剩下的思考內容]
    CheckThinkStart -- 否 --> YieldText["送出 EventText (正式文字)"]

    IsInThink -- 是 (True) --> CheckThinkEnd{文字包含 &lt;/think&gt; 嗎?}
    CheckThinkEnd -- 是 --> YieldThinkBefore[送出 &lt;/think&gt; 前的思考文字]
    YieldThinkBefore --> SetThinkFalse["切換回正式狀態 (False)"]
    SetThinkFalse --> ProcessTextData[處理剩下的正式內容]
    CheckThinkEnd -- 否 --> YieldThink["送出 EventThinking (思考文字)"]
```

## 關鍵優勢

1. **無縫切換與持久化**：使用者可透過 `/model` 指令即時切換並持久化雲端（OpenAI / OpenRouter / OpenCode / Cerebras / Gemini / GitHub Copilot / Groq / Mistral / SambaNova / Azure / Ollama Cloud）或本機（Ollama / OpenAI-Compatible）模型，亦支援於同一供應商內啟用 **Auto-Route（Planner／Executor 雙模型自動路由）**，上層渲染與工具呼叫邏輯完全不需修改。
2. **平滑相容**：無論底層是否原生支援分離式 Reasoning 欄位，轉接器皆統一收斂為 `EventThinking` 事件，提供一致的使用者體驗。
3. **職責分離與擴充性**：底層連線與憑證由 `Provider` 策略負責，協定與串流解析由 `Engine` 負責。常見的 HTTP 429 限流標頭解析（`BaseEngine.parse_rate_limit_headers`）、被動回應標頭額度快照（`supports_header_quota`／`rate_limits.py`）與 `/models` 視窗探測（`StandardChatCompletionsEngine._fetch_context_window_from_models`）已集中於基底類別，各雲端供應商僅透過薄子類別宣告差異參數，新增標準相容服務只需實作 `Provider`（必要時加上薄 `Engine` 子類別）並註冊於 `ENGINE_MAP` 即可。

## 新增 LLM Provider 開發規範（檢查清單）

後續新增模型供應商時，必須依循以下低耦合分層與共用上提原則，不得在共用基底、CLI 或 Agent 主迴圈散落供應商條件分支：

1. **常數與設定隔離**：
   - 於 `system/constants.py` 新增 `PROVIDER_<NAME>` 常數；若使用環境變數金鑰，必須將其環境變數名稱加入 `SENSITIVE_ENV_EXACT_KEYS` 以防子行程洩漏。
   - 於 `system/config.py` 之 `DEFAULT_CONFIG["providers"]` 與 `EnvConfigProvider.ENV_MAP` 補齊預設設定與環境變數映射；金鑰鍵名須包含 `api_key` 或 `token`，以自動套用 OS Keyring／JWE 加密庫保護與 `/config` 遮罩。
2. **Provider 策略層（Strategy／Template Method）**：
   - 優先繼承 `system/providers/base.py` 的 `OpenAICompatibleProvider` 並覆寫宣告式屬性（`display_name`、`config_key`、`base_url`、`base_url_config_key`、`base_url_prompt_i18n_key`、`missing_key_i18n_key`、`fallback_models`、`fail_on_auth_error` 等），複用 `prompt_base_url`、`prompt_api_key`、`get_client` 與 `fetch_models`。
   - 於 `system/providers/__init__.py` 註冊至 `PROVIDER_STRATEGIES`；GitHub Copilot 使用 Device Flow 並沿用 `_token_store` 安全保存憑證；路由先依模型目錄 `supported_endpoints`，缺漏或多端點時才用名稱後備規則；禁止在 `wizard.py` 或 `/model` 指令硬編碼供應商清單。
3. **Engine 轉接器分層與共用上提（Adapter／Factory）**：
   - **何時獨立建立 `<name>_engine.py`**：當供應商具備任一專屬協定行為（如 `supports_stream_usage` 差異、`reasoning_effort`／`reasoning_format` 轉換、`/models` 視窗探測、`get_quota` 或專屬錯誤解析）時，應建立繼承 `StandardChatCompletionsEngine` 的薄子類別（若協定完全非 Chat Completions 則繼承 `BaseEngine`）；僅當完全符合預設 Chat Completions 行為且無專屬參數時，方直接共用 `StandardChatCompletionsEngine`。
   - **共用能力優先複用基底**：串流推理欄位（`delta.reasoning_content` 與 `delta.reasoning`）、`<think>` 狀態機、`finish_reason == "tool_calls"` 工具派發邊界、HTTP 429 標頭解析（`BaseEngine.parse_rate_limit_headers()`）與 `/models` 視窗探測（`StandardChatCompletionsEngine._fetch_context_window_from_models()`）一律集中於基底維護；若供應商透過 `x-ratelimit-*` 回應標頭回報即時限流額度，僅需在薄引擎子類別宣告 `supports_header_quota = True`，即自動複用 `engines/rate_limits.py` 與 `StandardChatCompletionsEngine` 的標頭快照及 `/usage` 呈現。禁止在基底寫 `if provider == ...` 分支，也禁止在各子類別複製貼上 HTTP 請求、快取、429 或標頭額度解析樣板。
   - **推理強度安全預設**：`format_reasoning_param()` 遇到 `"auto"` 或未設定時不得送出供應商推理參數，以免非推理模型回傳 HTTP 400。
   - **工廠與能力旗標**：於 `engines/factory.py` 的 `ENGINE_MAP` 註冊引擎，並於 `resolve_provider()` 使用 `_matches_host()` 嚴格網域比對（禁止子字串比對）；前端功能判斷僅能查詢引擎／Agent 能力旗標（如 `supports_image_generation`、`supports_reasoning_effort`）。
4. **多語系（i18n）同步**：
   - 缺金鑰提示、精靈提示與錯誤訊息一律於執行期透過 `t(key, **kwargs)` 解析，並同步更新 `src/pocket_agent/locales/*.json` 所有語系檔且維持佔位符一致。
5. **離線測試與文件同步**：
   - 新增 `tests/test_<name>_provider.py`（完全離線、隔離網路與憑證、測試後清理 `_context_window_cache`），同步更新 `tests/test_system_constants.py`，並更新 `docs/PROJECT_INSTRUCTIONS.md`、`docs/architecture/llm-adapter-architecture.md`、`docs/guides/configuration-specification.md`、`README.md` 與 `README.zh-TW.md`；修改完成後將 Ruff、依賴掃描與 pytest 驗證指令交付使用者手動執行。

## 單模型推理能力自動偵測與顯式降級機制

為避免使用者在非推理模型或僅支援部分強度檔位的模型上手動指定 `reasoning_effort` 時觸發重複的 HTTP 400／422 錯誤，`BaseEngine` 與 `Agent._run_loop()` 採用雙層偵測搭配 1 小時記憶體快取（以 `(provider, base_url, model)` 為鍵，不覆寫使用者設定檔）：

1. **Layer 1 主動 metadata 探測（零額外網路請求）**：於既有 `fetch_context_window()` 查詢時順便解析明確能力欄位：
   - `OllamaChatEngine`：解析 `/api/show` 的 `capabilities`（是否含 `"thinking"`）與選用 `thinking.values`。
   - `OpenRouterEngine`：解析 `/api/v1/models` 的 `supported_parameters`（是否含 `"reasoning"`／`"include_reasoning"`／`"reasoning_effort"`）。
2. **Layer 2 被動錯誤校準與單次顯式降級**：
   - `BaseEngine.classify_reasoning_error()` 嚴格限定 HTTP 400／422 且錯誤訊息明確指向推理參數時，區分「整顆模型不支援（`model`）」與「僅特定強度值被拒（`effort`，例如僅拒 `none`）」，並透過 `calibrate_reasoning_capability_from_error()` 更新快取，避免誤鎖其他有效檔位或 Auto-Route 的另一顆模型。
   - `Agent._run_loop()` 於送出前呼叫 `engine.resolve_reasoning_param()` 自動略過已知不支援的參數；若首次遇錯且尚未產出任何串流內容／工具呼叫，先透過 `"system"` 事件通知使用者，再以預設模式（`format_reasoning_param("auto")`）單次重送該輪，避免落入連線異常重試迴圈。
