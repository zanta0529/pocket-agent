# PocketAgent 對外指令管道評估：Telegram、LINE 與 WhatsApp

**建議先做 Telegram 長輪詢。**前提是在台灣、只有一位已配對的使用者、只收低頻文字指令、本機 CLI 保持開啟，且不開放公開入口。若團隊已依賴 LINE，且有能力維運對外 HTTPS 入口，可改先做 LINE。WhatsApp 應先確認用途及目標市場資格，未確認前不投入開發。

如果任何指令或回覆都不得經第三方，三者都不採用，維持本機 CLI。本報告整併三方獨立研究與補核，以官方公開文件及專案靜態證據為限。這是評估，不是已交付功能；未驗證帳號、帳單或實機，價格及條款以部署時為準。

## 1. 問題與範圍

使用者要能用手機下達有限指令。**收件確認、實際執行、通知送出**是三件事；收到受理編號不代表已執行，工作完成也不代表通知已送達。先做狀態查詢，再評估由預先定義的任務觸發唯讀子代理；不做遠端 shell，也不模擬私人帳號登入。

| 平台     | 接收與部署                                      | 主要優點                         | 限制／成本                                             | 順序或轉向條件                            |
| -------- | ----------------------------------------------- | -------------------------------- | ------------------------------------------------------ | ----------------------------------------- |
| Telegram | `getUpdates` 長輪詢，只需對外 HTTPS             | 不開公開入口，接入步驟少         | CLI 離線不執行；一般低頻訊息免費，但仍有速率與隱私限制 | 單人首選（T1–T8）                         |
| LINE     | 官方帳號＋對外 HTTPS webhook                    | 可沿用團隊既有管道；Reply 不計量 | 入口需維運；主動 Push 受資格及額度限制                 | 已依賴 LINE 且能維運入口時可優先（L1–L7） |
| WhatsApp | Business Platform Cloud API＋對外 HTTPS webhook | 可沿用商家管道，平台提供投遞狀態 | 商家資產、政策、客服視窗與市場別計費                   | 先確認用途及市場資格（W1–W6）             |

## 2. 專案現況與架構證據

- PocketAgent 是以 Python 3.14、Click、asyncio 運作的本機程式。`src/pocket_agent/main.py:50–94` 有 `CliFrontend` 與 `HeadlessFrontend.run_once`；`src/pocket_agent/frontend/headless.py:238–256` 會套用 `accept_edits`，可選 `tool_profile`，並設定拒絕確認的回呼。單次非互動入口不等於安全的收件服務，不能直接把聊天原文當成提示詞或 CLI 參數。
- 背景工作與排程繫於 `Agent`，關閉時先停 scheduler，再停 background jobs。後續可評估 `start_background_subagent(name, task)`、`get_background_job(job_id)`、`background_job_counts()` 及 `resolve_readonly_subagent_tools(configured_tools)`。最後一項傳入 `None` 會取得完整安全工具集合，遠端情境應明列最小清單；唯讀不代表讀到的資料可以外傳（`src/pocket_agent/core/agent.py:294–300`、`:603–622`、`:914–941`、`:977–996`）。
- 對 `src/pocket_agent` 下 Python 檔案做關鍵字檢索，未發現三平台的專用實作；這不是全庫結論。`docs/PROJECT_INSTRUCTIONS.md` §§ 2、3、5 已定義前端分層、權限、機密與會話要求。下文的接入方案及驗收皆為提案。

## 3. 各平台如何收、認人、回覆與計費

### Telegram：先用單接收者長輪詢

- **收件。**以 `@BotFather` 建立 Bot，在本機用 `getMe` 驗證 token，請使用者先到私聊按 Start。由單一接收者以正值 `timeout` 呼叫 `getUpdates`，只需向外連 HTTPS。輪詢與 webhook 互斥；切回輪詢先移除 webhook，不預設丟棄待收更新。（T1、T2、T3、T6）
- **辨識與去重。**僅接受 `message` 私聊，要求 `chat.type=private` 且同時核對數字 `from.id`、`chat.id`。不靠可變更的 username、第一位 `/start` 的人或群組 Privacy Mode 作授權。以每個 Bot 的 `update_id` 去重。（T1、T2、T6）
- **推進收件進度。**按回傳順序處理；下一次 `offset` 為已可靠入列或明確拒絕的安全前段最後一筆 `update_id + 1`，不得跳過仍未可靠處理的項目。平台最長保留待收更新 24 小時，不代表對話已刪除，也不代表指令有效 24 小時。本機離線不執行。（T1、T2）
- **改用 webhook 時。**須有對外 HTTPS 入口，並核對 `X-Telegram-Bot-Api-Secret-Token`。平台可能重送未獲 2xx 的更新。（T3）
- **回覆與成本。**`sendMessage` 在解析實體後限 1–4,096 字元；單一聊天室建議約每秒最多 1 則，遇 429 就依退避資訊暫停並節流。低頻一般訊息預設免費，不啟用付費廣播。（T4、T5）
- **隱私。**Bot 私聊不是 Secret Chat；Bot API URL 路徑含 token，請求與錯誤日誌都要遮罩。依開發者條款評估隱私政策、最少蒐集、刪除機制、靜態加密與金鑰分離。（T7、T8）

### LINE：已有官方帳號與維運能力時優先考慮

- **收件。**以 Business ID 建立 LINE 官方帳號，於 Official Account Manager 啟用 Messaging API。選定 provider 後不能更換；在 LINE Developers Console 設定對外 HTTPS webhook。（L1、L3）
- **驗簽及辨識。**對未改動的請求本文以 channel secret 計算 HMAC-SHA256，再將結果做 Base64 編碼，與 `x-line-signature` 固定時間比對；通過後才解析。`events: []` 的驗證請求可回成功但不派工。只接受 `source.type=user`，並核對該 provider 下已綁定的 `userId` 與目的帳號。（L2、L3、L4）
- **重送。**重送預設關閉。開啟後，收不到 2xx 的事件才符合重送條件，仍不保證送達或順序；以 `webhookEventId` 去重。（L3）
- **回覆。**用事件的 `replyToken` 立即 Reply 簡短結果或受理編號，不占計量。慢工作讓使用者另送 `/status`，以新事件回覆，不依賴舊 token；若要主動 Push，另核資格及額度。（L5、L6）
- **計費。**Push 按收件人計量，同次傳多個訊息物件不按物件數累加。台灣官方頁的輕用量方案列月費 NT$0、每月 200 則計量訊息，部署前須重查。（L6、L7）

例：若 1 人每月執行 100 次工作，每次先 Reply、完成後再 Push 一次，且全送達、無其他用量，則計量 100 則。若完成後只讓使用者主動查詢並以 Reply 回覆，則計量 0 則；均不含主機或模型費用。`replyToken` 精確有效時間、重送例外及 Push 對非好友的資格，留待上線前核實。（L3、L5–L7）

### WhatsApp：先過用途與市場資格關卡

- **帳號與部署。**使用官方 WhatsApp Business Platform Cloud API，不使用個人帳號外掛。需準備 Meta App、商家資產管理組合、WhatsApp Business Account、Messaging Account、電話號碼與授權，並部署具有效 TLS 憑證的對外端點。可沿用現有商家管道，並取得投遞狀態。（W1、W2、W6）
- **收件與驗簽。**訂閱 `messages`。GET 驗證比對 `hub.verify_token`，成功以 200 回傳 `hub.challenge`；POST 需另以 App Secret 對原始請求本文計算 HMAC-SHA256，核對 `X-Hub-Signature-256` 的 `sha256=` 值。GET 驗證不能取代 POST 驗簽。（W2、W3）
- **辨識與重送。**批次內逐則處理 `messages`、忽略 `statuses`，核對商家 `phone_number_id` 與已授權發話者，以號碼 ID ＋ `messages[].id` 去重。可靠收件後回 200；失敗最長可能重試 7 天，不能當作歷史查詢。（W2、W3）
- **回覆與計費。**每次收到使用者來訊會重開 24 小時客服視窗；自由文字限窗內，窗外主動通知須用核准範本並符合政策，預設等使用者來查。一般費用取決於訊息類別、收件市場及送達量，24 小時視窗不等於免費。AI Providers 另有市場別規則。未核實台灣實價，不估固定費用。（W4–W6）

**關鍵限制：**Meta 官方 AI Providers 文件載明，自 2026-01-15 起，第三方 AI Providers 僅能在 Meta 依法須允許的市場透過該平台提供通用 AI 助理；所讀市場名單未列台灣（+886）。這不表示所有 AI 用途都被禁止，也不能假設自用、本機執行或固定指令就天然豁免。須先確認 PocketAgent 是否被歸入該類、企業用途與資料處理是否合規，以及目標市場與費率。未確認前不開通；此處不是法律意見。（W5、W6）

## 4. 建議資料流與風險控制

首版由使用者在本機明確啟用，隨 CLI 會話停止，不承諾 24 小時常駐。外部文字不送進 `CliCommandRegistry`、shell 或互動對話，也不能代替本機確認。

```text
平台 → 驗證來源 → 確認私聊與綁定 → 檢查時效／命令 → 去重入列 → 有限派工 → 過濾後原路回覆
```

### 分層與授權

- `frontend/` 的平台轉接只負責收送、驗簽與正規化；`core/` 統一處理授權、命令及工作擁有權；`system/` 管理憑證與設定。不反向匯入，介面文字透過 `t()` 維持 `zh_TW`、`en_US`。
- 只由本機人工配對或撤銷。綁定包含平台、接收帳號、發話者、對話與限定的工作區／會話。聊天不能切換工作區、查他人的工作或讀取 CLI 私有工作。驗簽只確認來源，不能代替授權。
- 僅收固定純文字命令。拒絕群組、附件、未知命令、額外參數、過期及偽造事件；已驗證但不支援的事件終結處理，不讓它卡住佇列。搬移至派工前，再查時效及當下授權。

### 可靠收件與停止行為

- 依收件帳號及事件鍵去重。建議在 `user_dir()` 下用標準庫 `sqlite3`，在同一交易內保存最少的去重索引及待辦狀態。避免保存敏感內容；必要時另行加密，明定保留期及刪除方式。SQLite 與既有 session HMAC 都不是加密。
- 只在可靠收件後 ACK 或推進 `offset`，不等模型完成；明確拒絕／忽略的事件也可終結。設限流及佇列上限，不接受無限堆積。關閉先停收；重啟不自動重跑結果不明或屬於前次會話的工作。通知失敗不重跑工作、不私下重送，改由 `/status` 查詢。
- 若 webhook 使用獨立常駐入口，由本機主動拉取，不直接暴露 CLI。另需驗證轉送來源、設計短效加密暫存與清除機制，並指定維運責任。本機離線時，入口只能收件，不能執行。

### 憑證、回覆與子代理限制

- 憑證用 OS keyring 或主密碼保護的 JWE；無法解鎖就停用管道，不退回明碼。日誌不記 token、訊息原文或可識別 ID。只回傳預定義狀態，不傳路徑、專案原文或模型原始輸出。
- 開放 AI 前另審第三方資料流及提示注入。背景工作保留 `on_confirm=None`、`accept_edits=False`、`_non_interactive=True`，並顯式列出最小工具清單。禁止寫檔、shell、高權限 MCP、建立排程與遠端同意；敏感操作未取得本機 `decision is True` 一律拒絕，首版即使有人要求也不支援。

## 5. 分期、驗收與待決事項

| 階段                     | 範圍                                                                           | 建議驗收條件（尚未執行）                                                                                                        |
| ------------------------ | ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------- |
| P0：離線驗證             | 只用合成事件，不接平台                                                         | 授權通過才入列；拒絕或空批不派工；重送、亂序及程序中斷不漏收或重複派工；日誌與錯誤遮罩機密。                                    |
| P1：Telegram 單人私聊    | 僅 `/help`、`/ping`、`/status`，只查管道健康，不觸碰工具、模型或既有對話       | 中斷後 `offset` 不越過未可靠收件的項目；過期不執行；撤銷立即生效；429 只節流，不重做工作。                                      |
| P2：固定唯讀任務（選配） | 例如 `/check` 搭配本機核准的任務代號，映射到既定範本及唯讀子代理；不接任意文字 | 同一事件只派一次；不透明工作編號只允許同一綁定以 `/status` 查詢；關閉時工作有明確終態或標為結果不明；越權時不透露工作是否存在。 |
| P3：LINE                 | 確認需求且有人維運對外 HTTPS 後再接                                            | 驗錯簽、重送及慢工作；額度用盡時不重做工作，保留 Reply 查詢路徑。                                                               |
| WhatsApp：獨立資格關卡   | 確認用途、目標市場、資料條款及計費後，才用測試號碼與假資料                     | 分別驗 GET 握手及 POST 驗簽；`statuses` 不派工；重送不重派；跨 24 小時不送自由文字。                                            |

**待決事項：**實際使用者與目標市場、是否需要常駐、哪些資料可經平台與模型、資料保留期，以及平台、主機與模型預算。若有任何一項使接入不可接受，可停用管道、停止收件並撤銷授權，維持原 CLI。

## 官方來源

以下是本次研究所查閱的官方公開文件，部分長頁只讀相關節；編號對應上文，未在交付階段重新查驗連結或政策。

### Telegram

- T1：[Telegram Bot API — Getting updates](https://core.telegram.org/bots/api.md#getting-updates)
- T2：[getUpdates](https://core.telegram.org/bots/api/methods/getupdates.md)
- T3：[setWebhook](https://core.telegram.org/bots/api/methods/setwebhook.md)
- T4：[sendMessage](https://core.telegram.org/bots/api/methods/sendmessage.md)
- T5：[Bots FAQ](https://core.telegram.org/bots/faq)
- T6：[Telegram Bot Features](https://core.telegram.org/bots/features)
- T7：[Telegram Privacy Policy](https://telegram.org/privacy?setln=en)
- T8：[Telegram Bot Platform Developer Terms of Service](https://telegram.org/tos/bot-developers)

### LINE

- L1：[Get started with the Messaging API](https://developers.line.biz/en/docs/messaging-api/getting-started/)
- L2：[Verify webhook signature](https://developers.line.biz/en/docs/messaging-api/verify-webhook-signature/)
- L3：[Receive messages (webhook)](https://developers.line.biz/en/docs/messaging-api/receiving-messages/)
- L4：[Get user IDs](https://developers.line.biz/en/docs/messaging-api/getting-user-ids/)
- L5：[Send messages](https://developers.line.biz/en/docs/messaging-api/sending-messages/)
- L6：[Messaging API pricing](https://developers.line.biz/en/docs/messaging-api/pricing/)
- L7：[LINE 官方帳號｜費用說明](https://tw.linebiz.com/service/account-solutions/line-official-account/)

### WhatsApp

- W1：[WhatsApp 雲端 API 新手指南](https://developers.facebook.com/documentation/business-messaging/whatsapp/get-started/)
- W2：[WhatsApp Webhooks](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/overview/)
- W3：[Create a webhook endpoint](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/create-webhook-endpoint.md/)
- W4：[WhatsApp Business 平台定價方式](https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing/?target=blank&rel=nofollow)
- W5：[New pricing policy for AI Providers leveraging the WhatsApp Business Platform](https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing/ai-providers.md/)
- W6：[Meta Terms for WhatsApp Business Platform](https://www.whatsapp.com/legal/business-solution-terms/?lang=en)（查閱 §§ 2–4 的帳號、計費與資料限制；AI 市場規則依 W5。）
