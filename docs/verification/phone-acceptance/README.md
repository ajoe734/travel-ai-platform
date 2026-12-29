# 手機實測包：`V1-AT-047` 與 `V1-AT-060`

> [!CAUTION]
> **目前狀態：兩項前置隔離工程入口已於 `scripts/run_full_v1.py phone-acceptance` 實作（僅綁定 `127.0.0.1`），但尚未登錄任何實體手機實測證據。**
> 實際讓實體手機連入隔離測試機前，仍須由人員另行依[隔離連線方案比較](./isolated-connection-options.md)決定並核准私人連線方式；**本實測包不對外開放、不開隧道、不安裝連線服務、不產生費用、不放入真實資料**。
> 若在未啟用測試用合成登入（`--no-synthetic-login`）的情況下直接開啟工作台，瀏覽器仍會停在「登入逾時」（HTTP 401）。

本文件供測試人員以實體手機與實體鍵盤／第二裝置執行 `VOICE-E2E-TRAVEL-01` 的實機驗收操作，對應：

- `V1-AT-047`：手機開啟必要處理事項（可看原因、證據摘要及作出具體決定，不要求回桌機才能處理）
- `V1-AT-060`：鍵盤、手機、縮放與無音訊替代（關鍵流程可鍵盤操作，焦點可見並正確返回；手機可看完整原因與作決定，語音狀態與結果有文字替代）
- `design_and_devices` 驗收鍵的五項實機操作：`mobile`、`keyboard`、`focus`、`zoom`、`no_audio`

> [!IMPORTANT]
> **正式驗收界線**
> - Playwright、Linux WebKit、手機模擬器（Android Emulator／iOS Simulator）或縮窄桌面視窗皆**不是**實機證據，不得填入 `device_test` 或 `PHYSICAL_DEVICE_SOURCES`。
> - 正式收證必須對準母卡 `VOICE-E2E-TRAVEL-01` 未來合併後產生的 **`NEW_MERGE_SHA`** 執行。本文件不包含部署網址，連線架構與暴露邊界請先閱讀[隔離連線方案比較](./isolated-connection-options.md)。
> - 若於 `a4ef2b2b` 或其他預演環境試跑，僅能標記為預演／問題排查，不得作為正式驗收結果。

> [!WARNING]
> **目前工作台已實作範圍與已知缺口（誠實紀錄，不得代勾通過）**
> 依現行 [thread-workbench.html](../../../clients/full_v1/thread-workbench.html) 與 [thread-workbench.mjs](../../../clients/full_v1/thread-workbench.mjs) 原始碼：
> 1. **已可操作**：登入、開啟 Thread、切換店家、檢視 Session／事件／工具操作彙總、三個子頁（查看引用／查看送達收據／查看錄音存取狀態）、接手（`claim`）、交還（`release`）、回覆（`reply`）、送出轉接（`transfer`）與查核轉接結果。
> 2. **內容與受控播放端點已接通（實機仍未驗）**：`FV1-UI-THREAD-CONTENT` 已於原工作台接通 `/v1/threads/{thread_id}/content/{event_id}/{text|audio}`（`GET`／`HEAD`），並移除「正文服務尚未接通」與「目前也沒有可呈現的文字替代內容」等過時佔位。有權事件可按「查看正文／查看逐字稿／載入錄音」讀取，未錄音或無授權時顯示具體原因且不呈現 `<audio>` 播放器。實機通話、真實供應商與實體手機仍尚未驗收。
> 3. **已知待交付畫面**：`V1-AT-047` 若涵蓋獨立的訂位／退款核准決策畫面，目前 `thread-workbench.html` 僅提供 Thread 接手／回覆／轉接／交還操作；獨立核准決策介面與 Google 設計審查尚未交付。測試人員須於 **A40** 誠實記錄缺口，不得將未實作項目標記為 `passed`。

---

## 執行前準備

### 前置缺口確認（兩項本機隔離入口已補齊；實際手機連線與實機收證仍待人工安排）

- [x] **缺口 1（同源工作台執行入口）已補齊（`127.0.0.1` 隔離測試入口）**：已於 [scripts/run_full_v1.py](../../../scripts/run_full_v1.py) 新增 `phone-acceptance` 子指令，並於 [services/application/__main__.py](../../../services/application/__main__.py) 新增 `create_same_origin_workbench_wsgi`、`workbench_assets` 與 `PhoneAcceptanceHarness`（委派共用 `create_application(environment="MOCK", ...)`，與瀏覽器測試共用靜態資產回應）。單一指令即可綁定 `127.0.0.1` 固定埠（預設 `8090`），同時提供 `clients/full_v1/` 靜態檔與正式 `Application`＋`ThreadRuntime`＋拋棄式 PostgreSQL 16，並備妥兩筆獨立測試 Thread（`thread_mobile_id`、`thread_keyboard_id`）及預設 4 小時租約。
- [x] **缺口 2（測試入口合成登入注入）已補齊（正式模式嚴格拒絕）**：`SameOriginWorkbenchWSGI` 僅在隔離測試入口明確允許（`allow_synthetic_login=True`）、`ThreadRuntime.environment == "MOCK"`、`StaticSessionResolver`、`bind_host == "127.0.0.1"`、`FV1_PROVIDER_MODE == "offline"` 且無正式／預發布環境變數時，才對未帶 `Authorization` 標頭的 `/v1/*` 請求注入合成測試帳號憑證（`phone-staff`）。**正式模式、`--no-synthetic-login` 或無效明確憑證一律拒絕**；前端 `clients/full_v1/` 未寫死任何憑證。
  - **安全提醒**：一旦啟用測試入口合成登入注入，**任何能連到該測試網址者都不需密碼，等同已登入並持有該合成帳號權限**；本機入口只綁 `127.0.0.1`，不對外開放。若人員後續決定讓實體手機連入，請務必依[隔離連線方案比較](./isolated-connection-options.md)嚴格鎖定存取邊界。
  - **證據界線**：本卡 `PHONE-ENTRY` 與 `TOUCH-PHONE` 的 Playwright 驗證僅屬**瀏覽器引擎模擬**，**不是**實機證據，也不得填入 `device_test` 或 `PHYSICAL_DEVICE_SOURCES`；詳細紀錄見 [dev-70-evidence.md](./dev-70-evidence.md)。

### 本機隔離測試入口指令（僅限允許啟動服務之隔離測試機，只綁 `127.0.0.1`）

```bash
# 啟動（建立拋棄式 PostgreSQL 資料庫、初始化遷移與兩筆 4 小時租約 Thread，只綁 127.0.0.1:8090）
FV1_DEV_PORT=5432 FV1_DEV_ADMIN_PASSWORD='<隔離PG管理密碼>' \
  python3 scripts/run_full_v1.py phone-acceptance start --create-db --port 8090 --lease-hours 4

# 查詢狀態（回傳 url、thread_mobile_id、thread_keyboard_id、expires_at）
python3 scripts/run_full_v1.py phone-acceptance status --port 8090

# 送入 PBX 轉接結果（接通須依序送 RINGING → BRIDGED_CONNECTED；失敗可由 REQUESTED 或 RINGING 直接送 FAILED_NO_AGENT）
python3 scripts/run_full_v1.py phone-acceptance pbx --thread mobile --state RINGING --port 8090
python3 scripts/run_full_v1.py phone-acceptance pbx --thread mobile --state BRIDGED_CONNECTED --port 8090
python3 scripts/run_full_v1.py phone-acceptance pbx --thread keyboard --state RINGING --port 8090
python3 scripts/run_full_v1.py phone-acceptance pbx --thread keyboard --state BRIDGED_CONNECTED --port 8090

# 重置兩筆全新實測 Thread（更新租約期限涵蓋整段實測）
python3 scripts/run_full_v1.py phone-acceptance reset --port 8090

# 完整關閉並刪除本次建立的拋棄式資料庫
FV1_DEV_ADMIN_PASSWORD='<隔離PG管理密碼>' \
  python3 scripts/run_full_v1.py phone-acceptance stop --port 8090 --drop-db
```

> 若要重現修正前缺口 2（未注入憑證時停在「登入逾時」），可在 `start` 加上 `--no-synthetic-login`。
> 啟動後在服務子程序內只保留 `app_role` 非管理員密碼，不保留管理員密碼；且 `offline_loopback_only` 稽核鉤子會封鎖 DNS 與所有非 `127.0.0.1` socket 連線／綁定。

### 蘋果裝置（macOS／iOS）鍵盤與縮放前置設定

依 [workbench-browser/README.md](../workbench-browser/README.md) 第 543 行紀錄，CI 僅驗證 Linux 版 WebKit；**macOS 與 iOS 的 Safari 有獨立的鍵盤設定**，預設情況下按 `Tab` 可能不會停在按鈕上，會讓 **B04** 卡住並被誤記為產品失敗。若第二部分使用 Mac 或 iPhone 搭配鍵盤，**開始 B01 前必須完成下列設定**：

1. **Mac（macOS + Safari）**：
   - **Safari → 設定**（舊版為「偏好設定」）→ **進階** → 勾選 **「按下 Tab 鍵來特別標明網頁上的每個項目」**（英文：*Safari > Settings > Advanced > Press Tab to highlight each item on a webpage*）。
   - **蘋果選單（）→ 系統設定 → 鍵盤** → 開啟 **「鍵盤導覽」**（英文：*System Settings > Keyboard > Keyboard navigation*）。
2. **iPhone／iPad（iOS／iPadOS + 外接實體鍵盤）**：
   - **設定 → 輔助使用 → 鍵盤與輸入**（舊版為「鍵盤」）→ **全面鍵盤操控** → 開啟（英文：*Settings > Accessibility > Keyboards & Typing > Full Keyboard Access*；依 Apple 繁中使用手冊 `support.apple.com/zh-tw/guide/iphone/ipha4375873f/ios`，啟用選取項目的按鍵為 **`空白鍵`（`Space`）**）。
3. **手機頁面縮放方式（A33 分平台說明）**：
   - [thread-workbench.html](../../../clients/full_v1/thread-workbench.html) 使用 `rem` 設定字級且未串接 iOS 系統動態字級，**iPhone Safari 僅調系統字體不會放大頁面**。
   - **iPhone Safari**：請使用網址列左側「頁面選單 `aA`」→「頁面縮放」調至 `200%`（或「設定 → App → Safari → 頁面縮放」，舊版 iOS 為「設定 → Safari → 頁面縮放」，設為 `200%`）。
   - **Android Chrome**：請使用右上角「更多（⋮）」→「縮放…」（或「設定 → 無障礙設定 → 預設縮放」）調至 `200%`。

### 測試資料、獨立 Thread 與 PBX 結果送入分工

1. **測試網址與環境**：由測試環境負責人提供上述隔離 HTTPS 網址與隔離拋棄式資料庫版本號（`NEW_MERGE_SHA`）。**不得使用正式環境或真實旅客資料。**
2. **測試帳號**：使用負責人提供的合成測試帳號名稱（具備 `workbench:write` 與檢視權限）。
3. **兩筆彼此獨立的測試 Thread（不可共用同一筆）**：
   - **`THREAD_MOBILE_ID`**（供**第一部分**手機操作專用）
   - **`THREAD_KEYBOARD_ID`**（供**第二部分**實體鍵盤操作專用）
   - 每筆皆須符合五項初始條件：
     - 租約狀態為 **`HUMAN_QUEUED`**（待真人接手）
     - 含至少一則旅客可見的 **`INBOUND_MESSAGE`**
     - 含一筆狀態為 **`ACTIVE`** 的可轉接 **`VOICE` Session**（且該通話所屬 Case 仍由 AI 負責，對齊 [api_server.py](../../../tests/full_v1_browser/api_server.py) 的 `Scenario(voice_case="second")`）
     - 含一筆狀態為 **`RUNNING`** 的活動 **`Work`**
     - **租約有效期限 `expires_at` 須涵蓋整段測試時間**（建議至少比預計完成時間多留 30–60 分鐘餘裕）。依 [timeline_projection.py](../../../services/conversations/timeline_projection.py) 第 501–503 行與 [thread-workbench.mjs](../../../clients/full_v1/thread-workbench.mjs) 第 129 行，租約到期後（`lease_active=false`）操作區會顯示「目前沒有有效的租約，不能接手、回覆或交還。」，無法執行 `claim`、`reply` 或 `release`。
   - **為何不可共用同一筆**：依 [api.spec.mjs](../../../tests/full_v1_browser/api.spec.mjs) 的 `FLOW-01` 實測流程，第一部分執行轉接後通話會進入 `TRANSFERRING` 或 `CLOSED`（不再出現在可轉接清單），執行交還後租約會回到 `AI_ACTIVE`（無法再按「接手（claim）」）。
   - **單筆重置備案**：若需要重新開始任一部分，由**測試環境負責人**執行 `python3 scripts/run_full_v1.py phone-acceptance reset --port 8090` 重建全新 `thread_mobile_id` 與 `thread_keyboard_id`（預設租約期限為執行當下起算 4 小時，亦可於啟動時以 `--lease-hours` 調整）。
4. **PBX 轉接結果由誰送入**：
   - 工作台點按「送出轉接」後，伺服器只會記錄 `REQUESTED`（尚未接通）；畫面本身不會自動變成接通或失敗。
   - 後續的 **`RINGING`** 與 **`BRIDGED_CONNECTED`**（或失敗時送入 **`FAILED_NO_AGENT`**）結果，由**測試環境負責人執行 `python3 scripts/run_full_v1.py phone-acceptance pbx --thread <mobile|keyboard> --state <狀態> --port 8090`（或使用真實測試 PBX／SIP 系統）**依下表指定時機送入。測試人員在 **A25–A27** 與 **B21–B23** 依序執行通知、等待負責人確認送入、再重新查核轉接結果。
5. **靜音與隱私**：
   - 全程將手機與電腦**設為靜音／關閉媒體音量**（同時驗證無音訊環境）。
   - 開始螢幕錄影前開啟勿擾模式，避免個人通知、通訊軟體預覽或個資入鏡。
   - **禁止**在截圖、錄影或文字回報中出現真實客戶姓名、電話、密碼、Access Token、Cookie 或正式環境網址。

---

## 第一部分：只用一支實體手機即可完成的步驟（A01–A40）

全程**僅使用單支實體手機**與測試 Thread **`THREAD_MOBILE_ID`**（直向單手操作為主，A36 加測橫向），不使用滑鼠或實體鍵盤，手機保持靜音。

> **單一動作定義**：每列只執行一個動作。本表將「移到（或點進）欄位並輸入文字」視為一個動作；開始／停止錄影、展開與選取下拉選單、檢視確認與送出、通知／等待／重新查核、調整縮放／回到頁面／捲動檢視皆已各自拆成獨立步驟並附預期畫面。

| 步驟 | 單一動作 | 預期畫面（肉眼可判斷） | 必附證據 |
| --- | --- | --- | --- |
| A01 | 在手機瀏覽器開啟負責人提供的隔離工作台網址 | 顯示「登入」標題、「使用者」輸入框、「登入」按鈕；左右滑動沒有橫向捲動條，文字與按鈕不超出螢幕右邊界 | 截圖 `S01` |
| A02 | 在「使用者」輸入框輸入負責人提供的合成測試帳號名稱（隔離入口預設為 `phone-staff`） | 輸入框顯示剛輸入的帳號文字，畫面不跳動 | — |
| A03 | 點「登入」按鈕 | 進入「工作台」畫面，顯示「Thread ID」、「切換店家（租戶 id）」與「登出」按鈕（若停在「登入逾時」，代表前置缺口 2 未完成，請立即停止回報） | 截圖 `S02` |
| A04 | 在「Thread ID」輸入框輸入 **`THREAD_MOBILE_ID`** | 輸入框完整顯示 `THREAD_MOBILE_ID` | — |
| A05 | 點「開啟 Thread」按鈕 | 進入 `Thread <id>` 畫面，頂部資訊卡顯示租戶、環境、身分查核、`Owner`、狀態為 `HUMAN_QUEUED`、`epoch`、接通狀態、活動 Case 與 Work；長文字自動換行，沒有橫向捲動條 | 截圖 `S03` |
| A06 | 向下捲動檢視「Session」、「事件」與「工具操作彙總」（維持手機靜音） | 各 Session 顯示連線狀態標籤與錄音不可播放原因文字；各事件顯示時間、可見性標籤與正文提示；不自動或強制要求播放聲音 | 截圖 `S04` |
| A07 | 點「查看引用」按鈕 | 進入「引用」子頁，清楚列出引用內容（或顯示「沒有引用」） | 截圖 `S05` |
| A08 | 點「返回 Thread」按鈕 | 回到原本的 `THREAD_MOBILE_ID` 畫面 | — |
| A09 | 點「查看送達收據」按鈕 | 進入「送達收據」子頁，清楚列出收據內容（或顯示「沒有送達收據」） | 截圖 `S06` |
| A10 | 點「返回 Thread」按鈕 | 回到原本的 `THREAD_MOBILE_ID` 畫面 | — |
| A11 | 點「查看錄音存取狀態」按鈕 | 進入「錄音存取狀態」子頁，清楚列出各 Session 的不可播放原因文字（或顯示「沒有 session」） | 截圖 `S07` |
| A12 | 點「返回 Thread」按鈕 | 回到原本的 `THREAD_MOBILE_ID` 畫面 | — |
| A13 | 開始手機螢幕錄影 `V01` | 系統錄影指示顯示進行中，畫面仍停在 `THREAD_MOBILE_ID` | 錄影 `V01` 開始 |
| A14 | 向下捲動至「操作」卡片檢視按鈕初始外觀 | 「操作」卡片第一行提示等待真人接手，「接手（claim）」為深綠可按樣式，「交還（release）」與「送出回覆」呈現灰底不可按樣式 | 錄影 `V01` |
| A15 | 在「接手後併入既有 Work（work.take-over）的原因」欄位，**先清除預填的 `inbox`**，再以手機中文輸入法輸入一段中文原因（例如：`旅客要求改期`） | 欄位已清除原本的 `inbox`，正確顯示新輸入的中文文字，沒有亂碼、游標錯位或殘留 `inbox` | 錄影 `V01` |
| A16 | 點「接手（claim）」按鈕 | 頂部狀態更新為 `HUMAN_ACTIVE`，操作區第一行變為「您已接手，可以回覆或交還。」；「接手（claim）」留在原位變為灰底不可按樣式，「交還（release）」與「送出回覆」變為深綠可按樣式 | 截圖 `S08`＋錄影 `V01` |
| A17 | 立即在「接手（claim）」原本的位置快速連點兩下 | 畫面停留在同一個 Thread，**沒有**誤登出、**沒有**跳離 Thread、**沒有**誤觸交還 | 錄影 `V01` |
| A18 | 點開「回覆對象（旅客訊息）」下拉選單 | 下拉選單展開可選旅客訊息清單，各選項的訊息編號與時間文字清楚可辨識 | 錄影 `V01` |
| A19 | 點選目標旅客訊息選項 | 下拉選單收合，「回覆對象（旅客訊息）」欄位顯示已選取的目標訊息編號與時間 | 錄影 `V01` |
| A20 | 在「回覆內容」欄位以手機中文輸入法輸入測試訊息（例如：`已為您查核保留`） | 欄位正確顯示輸入的中文文字 | 錄影 `V01` |
| A21 | 點「送出回覆」按鈕 | 事件清單新增該筆回覆事件，顯示「送達：…（尚未確認，不得顯示為已送出）」或伺服器實際狀態；「回覆內容」欄位清空 | 截圖 `S09`＋錄影 `V01` |
| A22 | 檢視「轉接的 session」欄位，確認已選取可轉接的 `VOICE` Session | 欄位顯示狀態為 `ACTIVE` 的語音 session 編號，「送出轉接」按鈕為深綠可按樣式 | 錄影 `V01` |
| A23 | 點「送出轉接」按鈕 | 畫面顯示「已送出轉接請求…尚未接通」與「查核轉接結果」按鈕；全程不靠聲音即可判讀 | 截圖 `S10a`＋錄影 `V01` |
| A24 | 點「查核轉接結果」按鈕 | 畫面顯示「已查核尚未接通（REQUESTED…）」與「重新查核轉接結果」按鈕 | 錄影 `V01` |
| A25 | **通知測試環境負責人送入 PBX 轉接結果**（接通須先送 `RINGING` 再送 `BRIDGED_CONNECTED`；失敗可直接送 `FAILED_NO_AGENT`） | 工作台畫面維持顯示「已查核尚未接通（REQUESTED…）」與「重新查核轉接結果」按鈕 | 錄影 `V01` |
| A26 | **等待測試環境負責人回覆確認 PBX 轉接結果已送入** | 收到負責人已送入的確認；工作台未自動跳轉或報錯，仍顯示「重新查核轉接結果」按鈕 | 錄影 `V01` |
| A27 | 點「重新查核轉接結果」按鈕 | 畫面文字更新為實際查核結果（例如「已查核接通」或「已查核未接通（失敗）」），全程不靠聲音即可判讀 | 截圖 `S10b`＋錄影 `V01` |
| A28 | 在「交還給 AI 的摘要」欄位輸入摘要文字（例如：`已協助回覆並完成轉接查核`） | 欄位正確顯示輸入文字 | 錄影 `V01` |
| A29 | 在「尚未完成的事項」欄位輸入兩行項目（例如：`確認車次` 換行 `寄送新票`） | 欄位正確顯示兩行文字 | 錄影 `V01` |
| A30 | 點「交還（release）」按鈕 | 頂部狀態離開 `HUMAN_ACTIVE`（回到 `AI_ACTIVE` 或等待恢復 AI），「交還（release）」留在原位變為灰底不可按樣式 | 截圖 `S11`＋錄影 `V01` |
| A31 | 立即在「交還（release）」原本的位置再點一下 | 仍停留在原本的 Thread，**沒有**誤登出或跳到錯誤畫面 | 錄影 `V01` |
| A32 | 停止並保存手機螢幕錄影 `V01` | 系統確認錄影 `V01` 已保存，畫面仍停在 `THREAD_MOBILE_ID` | 錄影 `V01` 結束 |
| A33 | 依手機平台將本頁瀏覽器縮放調至 **200%**（**iPhone Safari**：網址列左側「頁面選單 `aA`」→「頁面縮放」調至 `200%`，因本頁採 `rem` 且未串接 iOS 系統動態字級，**不可只調系統字體**；**Android Chrome**：右上「更多（⋮）」→「縮放…」或「設定 → 無障礙設定 → 預設縮放」調至 `200%`） | 瀏覽器縮放比例顯示為 `200%` | — |
| A34 | 關閉縮放選單／設定畫面回到**直向** `THREAD_MOBILE_ID` 頁面檢視上方資訊卡 | 文字明顯放大且自動換行，頂部資訊卡與長 ID 不超出右邊界，沒有重疊或橫向捲動條 | — |
| A35 | 在直向 `200%` 縮放狀態下向下捲動至「操作」卡片檢視 | 欄位標籤與按鈕文字放大並自動換行，沒有文字重疊、沒有按鈕被裁切、左右沒有橫向捲動條，主要按鈕完整可見且可直接點擊 | 截圖 `S12_portrait` |
| A36 | 將手機旋轉為**橫向**檢視同一「操作」卡片與頁面排版 | 文字與按鈕同樣自動換行重排，沒有重疊、裁切或橫向捲動條，主要按鈕完整可見且可直接點擊 | 截圖 `S12_landscape` |
| A37 | 將手機旋轉回**直向** | 畫面恢復直向排版，沒有異常裁切或殘留橫向捲動條 | — |
| A38 | 將手機瀏覽器頁面縮放還原為 **100%** | 頁面文字與按鈕恢復 `100%` 預設比例 | — |
| A39 | 點「登出」按鈕 | 回到「登入」畫面，原本的 `Thread ID`、輸入文字與轉接收據全部消失，不再顯示任何業務資料 | 截圖 `S13` |
| A40 | 在第三部分回報表中分開註記「Thread 接手／回覆／轉接／交還可否全程於手機完成」與「獨立訂位／退款核准決策畫面是否已上線」 | 若獨立核准決策畫面尚未部署於 `NEW_MERGE_SHA`，明確記錄為**缺口（external_pending）**，**不得**冒充 `V1-AT-047` 全項通過 | 填入第三部分回報表 |

> 請確認已於 **A38** 將手機瀏覽器頁面縮放還原為 `100%`（若在測試過程中另調過 Android 系統字體也請一併還原）。

---

## 第二部分：需要實體鍵盤或其他裝置才能完成的步驟（B01–B41）

**為何需要其他裝置或外接鍵盤**：純手機觸控無法驗證 `Tab`／`Shift+Tab`／`Enter`／`Space` 的完整鍵盤巡覽順序、清楚可見的粗深色焦點外框與逐層焦點返回，也無法驗證桌面寬度（約 `1280px`）基準下的 `200%`／`400%` 瀏覽器縮放重排。

可使用「桌機／筆電＋瀏覽器」或「手機＋藍牙／USB 實體鍵盤」執行；`B29–B38` 的桌面寬度縮放測試建議使用桌機／筆電。第二裝置的連入方式必須依[隔離連線方案比較](./isolated-connection-options.md)辦理（於測試機本機執行，或依方案 A2／B2 加入指定第二裝置節點／熱點並安裝測試 CA）。若使用 Mac Safari 或 iPhone 外接鍵盤，**務必先完成上方「蘋果裝置（macOS／iOS）鍵盤與縮放前置設定」**。

全程**不使用滑鼠／觸控螢幕**，且系統保持**靜音**。**使用獨立的 `THREAD_KEYBOARD_ID`**（若僅有單筆 Thread，請先由測試環境負責人完成資料庫重置並提供新 Thread ID，並確認 `expires_at` 涵蓋整段操作）。

> **單一動作定義**：每列只執行一個動作。本表將「按 `Tab`／`Shift+Tab` 移到指定元件後按 `Enter`（或 `Space`）」與「按 `Tab`／`Shift+Tab` 移到指定欄位並輸入文字」各視為一個動作；開始／停止錄影、反向／正向焦點確認、通知／等待／重新查核、調整視窗、縮放／捲動／`Tab` 驗證、還原縮放／確認靜音／檢視皆各自獨立成列。本表每一列皆標明起點焦點及 `Tab`／`Shift+Tab` 方向，嚴格對齊 [thread-workbench.mjs](../../../clients/full_v1/thread-workbench.mjs) 的畫面元素順序。

> **iPhone／iPad 啟用鍵提醒**：iPhone／iPad 開啟「全面鍵盤操控」時，凡下表寫按 `Enter` 啟用按鈕的步驟，一律改按**空白鍵（`Space`）**。

| 步驟 | 起點焦點 | 單一動作（僅用鍵盤） | 預期畫面與焦點（肉眼可判斷） | 必附證據 |
| --- | --- | --- | --- | --- |
| B01 | 網址列／載入後文件根部 | 開啟隔離工作台網址（不點滑鼠；事前已完成前置靜音與蘋果鍵盤設定） | 顯示「登入」畫面 | 環境紀錄 |
| B02 | 文件根部（不移動網頁焦點） | 使用系統快捷鍵開始螢幕錄影 `V02` | 錄影指示顯示進行中，仍停在「登入」畫面 | 錄影 `V02` 開始 |
| B03 | 文件根部 | 按 `Tab`（1 次；若先經過瀏覽器工具列則續按至進入頁面）移到「使用者」輸入框並輸入合成測試帳號名稱 | 「使用者」輸入框出現清楚可見的粗深色焦點外框，並正確顯示帳號文字 | 錄影 `V02` |
| B04 | 「使用者」輸入框 | 按一次 `Tab` 移到「登入」按鈕後按 `Enter` | 登入按鈕出現粗深色外框；進入「工作台」畫面後，焦點外框落在「工作台」標題上（若 `Tab` 未停在按鈕請檢查前置蘋果鍵盤設定；若停在「登入逾時」代表缺口 2 未完成，請立即停止回報） | 截圖 `K01`＋錄影 `V02` |
| B05 | 「工作台」標題 | 按一次 `Tab` 移到「Thread ID」輸入框並輸入 **`THREAD_KEYBOARD_ID`** | 輸入框外框清楚可見，並完整顯示 `THREAD_KEYBOARD_ID` | 錄影 `V02` |
| B06 | 「Thread ID」輸入框 | 按一次 `Tab` 移到「開啟 Thread」按鈕後按 `Space` | 進入 `Thread <id>` 畫面，焦點外框落在 `Thread <id>` 標題上 | 錄影 `V02` |
| B07 | `Thread <id>` 標題 | 按一次 `Tab` 移到「查看引用」按鈕後按 `Enter` | 進入「引用」子頁，焦點外框落在「引用」標題上 | 錄影 `V02` |
| B08 | 「引用」標題 | 按一次 `Tab` 移到「返回 Thread」按鈕後按 `Enter` | 回到 `THREAD_KEYBOARD_ID` 畫面，焦點外框**精確回到「查看引用」按鈕** | 截圖 `K02`＋錄影 `V02` |
| B09 | 「查看引用」按鈕 | 按一次 `Tab` 移到「查看送達收據」按鈕後按 `Enter` | 進入「送達收據」子頁，焦點外框落在「送達收據」標題上 | 錄影 `V02` |
| B10 | 「送達收據」標題 | 按一次 `Tab` 移到「返回 Thread」按鈕後按 `Enter` | 回到 `THREAD_KEYBOARD_ID` 畫面，焦點外框**精確回到「查看送達收據」按鈕** | 錄影 `V02` |
| B11 | 「查看送達收據」按鈕 | 按一次 `Tab` 移到「查看錄音存取狀態」按鈕後按 `Enter` | 進入「錄音存取狀態」子頁，焦點外框落在「錄音存取狀態」標題上 | 錄影 `V02` |
| B12 | 「錄音存取狀態」標題 | 按一次 `Tab` 移到「返回 Thread」按鈕後按 `Enter` | 回到 `THREAD_KEYBOARD_ID` 畫面，焦點外框**精確回到「查看錄音存取狀態」按鈕** | 錄影 `V02` |
| B13 | 「查看錄音存取狀態」按鈕 | 按一次 `Tab` 移到「接手（claim）」按鈕後按 `Enter` | 狀態更新為 `HUMAN_ACTIVE`，操作區提示「您已接手，可以回覆或交還。」；焦點外框留在變成灰底的「接手（claim）」原按鈕上 | 錄影 `V02` |
| B14 | 「接手（claim）」按鈕 | 不移動焦點，直接在原按鈕上再按一次 `Enter` | 畫面停留在同一個 Thread，沒有誤登出、沒有重複送出、沒有跳到錯誤畫面，焦點仍在「接手（claim）」按鈕 | 錄影 `V02` |
| B15 | 「接手（claim）」按鈕 | 連續按 `Tab`（6 次，依序經「接手原因」→「交還」→「交還摘要」→「尚未完成事項」→「回覆對象」）移到「回覆內容」輸入框並輸入測試文字（例如：`已為您查核保留`） | 「回覆內容」輸入框出現粗深色外框，並顯示輸入文字 | 錄影 `V02` |
| B16 | 「回覆內容」輸入框 | 按一次 `Shift+Tab` 反向移動焦點 | 焦點外框清楚反向移回上一個欄位「回覆對象（旅客訊息）」下拉選單 | 錄影 `V02` |
| B17 | 「回覆對象（旅客訊息）」下拉選單 | 按一次 `Tab` 正向移動焦點 | 焦點外框清楚回到「回覆內容」輸入框，已輸入文字完整保留 | 錄影 `V02` |
| B18 | 「回覆內容」輸入框 | 按一次 `Tab` 移到「送出回覆」按鈕後按 `Enter` | 事件清單新增該筆回覆，顯示「尚未確認，不得顯示為已送出」或伺服器實際狀態；「回覆內容」清空；焦點外框留在「送出回覆」按鈕上 | 錄影 `V02` |
| B19 | 「送出回覆」按鈕 | 連續按 `Tab`（2 次，經「轉接的 session」下拉選單）移到「送出轉接」按鈕後按 `Enter` | 畫面顯示「已送出轉接請求…尚未接通」與「查核轉接結果」按鈕；單一可轉接語音 session 時原「送出轉接」按鈕移除，焦點外框自動退回 `Thread <id>` 標題（若有多筆可轉接語音 session，焦點會留在「送出轉接」按鈕） | 錄影 `V02` |
| B20 | `Thread <id>` 標題（多筆可轉接語音 session 時為「送出轉接」按鈕） | 連續按 `Tab`（自標題起算 12 次；自「送出轉接」按鈕起算 1 次）移到「查核轉接結果」按鈕後按 `Enter` | 畫面顯示「已查核尚未接通（REQUESTED…）」，原按鈕文字更新為「重新查核轉接結果」且**焦點外框仍留在該按鈕上** | 錄影 `V02` |
| B21 | 「重新查核轉接結果」按鈕 | **通知測試環境負責人送入 PBX 轉接結果**（接通須先送 `RINGING` 再送 `BRIDGED_CONNECTED`；失敗可直接送 `FAILED_NO_AGENT`） | 工作台畫面維持不變，焦點外框仍停在「重新查核轉接結果」按鈕上 | 錄影 `V02` |
| B22 | 「重新查核轉接結果」按鈕 | **等待測試環境負責人回覆確認 PBX 轉接結果已送入** | 收到負責人已送入的確認；工作台未自動跳轉或報錯，焦點外框仍停在「重新查核轉接結果」按鈕上 | 錄影 `V02` |
| B23 | 「重新查核轉接結果」按鈕 | **不按 `Tab`**，直接在焦點所在的「重新查核轉接結果」按鈕按 `Enter` | 畫面文字更新為實際查核結果（例如「已查核接通」或「已查核未接通（失敗）」），按鈕移除後焦點外框自動退回 `Thread <id>` 標題，未遺失到空白處 | 截圖 `K03a`＋錄影 `V02` |
| B24 | `Thread <id>` 標題 | 連續按 `Tab`（7 次，依序經三個子頁按鈕→「接手」→「接手原因」→「交還」）移到「交還給 AI 的摘要」欄位並輸入摘要文字（例如：`已協助回覆並完成轉接查核`） | 輸入框外框清楚可見，並顯示輸入文字 | 錄影 `V02` |
| B25 | 「交還給 AI 的摘要」欄位 | 按一次 `Tab` 移到「尚未完成的事項」欄位並輸入待辦文字（例如：`確認車次`） | 輸入框外框清楚可見，並顯示輸入文字 | 錄影 `V02` |
| B26 | 「尚未完成的事項」欄位 | **連續按兩次 `Shift+Tab`**（依 [thread-workbench.mjs](../../../clients/full_v1/thread-workbench.mjs) 第 328–333 行順序，經「交還給 AI 的摘要」反向移回排在前面的「交還（release）」按鈕）後按 `Enter` | 頂部狀態離開 `HUMAN_ACTIVE`（回到 `AI_ACTIVE` 或等待恢復 AI），「交還（release）」變為灰底不可按樣式，焦點外框留在「交還（release）」按鈕上 | 截圖 `K03b`＋錄影 `V02` |
| B27 | 「交還（release）」按鈕 | 依畫面是否看得到「送出轉接」按鈕決定 `Tab` 次數：看得到「送出轉接」按鈕時（例如單一語音 session 轉接失敗後通話回到 `ACTIVE`，或仍有多筆可轉接語音 session）連續按 **9 次** `Tab`（依序經「交還摘要」→「尚未完成事項」→「回覆對象」→「回覆內容」→「送出回覆」→「轉接的 session」→「送出轉接」→「重新整理」）；看不到「送出轉接」按鈕時（已無可轉接語音 session）連續按 **7 次** `Tab`（跳過轉接區）。**確認焦點外框停在「返回」按鈕上才按 `Enter`**（切勿停在「送出轉接」誤按） | 回到「工作台」畫面，焦點外框**精確落在「開啟 Thread」按鈕上** | 錄影 `V02` |
| B28 | 「開啟 Thread」按鈕（不移動網頁焦點） | 使用系統快捷鍵停止並保存螢幕錄影 `V02` | 錄影 `V02` 已保存，畫面維持在「工作台」且焦點仍在「開啟 Thread」按鈕 | 錄影 `V02` 結束 |
| B29 | 「開啟 Thread」按鈕 | 將桌面瀏覽器視窗調整為約 `1280px` 寬度（確認縮放為 `100%`；若使用手機外接鍵盤則略過調視窗並於 3.1 註記） | 完整顯示「工作台」畫面且沒有橫向捲動條，焦點維持在「開啟 Thread」按鈕 | — |
| B30 | 「開啟 Thread」按鈕 | **按一次 `Shift+Tab`** 反向移回排在前面的「Thread ID」輸入框（[thread-workbench.mjs](../../../clients/full_v1/thread-workbench.mjs) 第 422–423 行）並輸入 **`THREAD_KEYBOARD_ID`** | 「Thread ID」輸入框出現清楚可見的粗深色焦點外框，並完整顯示 `THREAD_KEYBOARD_ID` | — |
| B31 | 「Thread ID」輸入框 | 按一次 `Tab` 移到「開啟 Thread」按鈕後按 `Enter` | 重新進入 `THREAD_KEYBOARD_ID` 畫面，焦點外框落在 `Thread <id>` 標題上 | — |
| B32 | `Thread <id>` 標題 | 按 `Ctrl +`（macOS 為 `Cmd +`）將瀏覽器縮放調至 **200%** | 瀏覽器縮放顯示為 `200%`，長 ID 自動換行且沒有橫向捲動條 | — |
| B33 | `Thread <id>` 標題 | 按鍵盤方向鍵（`↓`）或 `PageDown` 向下捲動檢視 `Thread` 與「操作」卡片 | 沒有橫向捲動條，長文字自動換行不超出右邊界，主要按鈕完整可見且不重疊不裁切 | — |
| B34 | `Thread <id>` 標題 | 按一次 `Tab` 移到「查看引用」按鈕 | 「查看引用」按鈕出現清楚可見的粗深色焦點外框，按鈕完整可見且可被選中 | 截圖 `K04_zoom200` |
| B35 | 「查看引用」按鈕 | 繼續按 `Ctrl +`（macOS 為 `Cmd +`）將瀏覽器縮放調至 **400%** | 瀏覽器縮放顯示為 `400%`，卡片單欄重排且沒有橫向捲動條，長 ID 自動換行 | — |
| B36 | 「查看引用」按鈕 | 按鍵盤方向鍵（`↓`）或 `PageDown` 向下捲動檢視 `Thread` 與「操作」卡片 | 沒有橫向捲動條，文字與按鈕不重疊不裁切，所有主要按鈕仍可捲動看見 | — |
| B37 | 「查看引用」按鈕 | 按一次 `Tab` 移到「查看送達收據」按鈕 | 「查看送達收據」按鈕出現清楚可見的粗深色焦點外框，按鈕完整可見且可被鍵盤選中 | 截圖 `K05_zoom400` |
| B38 | 「查看送達收據」按鈕 | 按 `Ctrl 0`（macOS 為 `Cmd 0`）將瀏覽器縮放還原為 **100%** | 頁面恢復 `100%` 正常比例，焦點外框仍停在「查看送達收據」按鈕上 | — |
| B39 | 「查看送達收據」按鈕（不移動網頁焦點） | 確認系統狀態列／音量控制維持完全靜音（無音訊輸出） | 裝置確認處於靜音／無音訊狀態 | — |
| B40 | 「查看送達收據」按鈕 | 按鍵盤方向鍵（`↑`／`↓`）捲動檢視「Session」區語音狀態標籤與轉接結果文字 | 所有語音連線狀態、不可播放原因與轉接進度均有清楚中文文字說明，不需依賴聲音即可判斷 | 截圖 `K06` |
| B41 | 「查看送達收據」按鈕 | 按一次 `Tab` 移到「查看錄音存取狀態」按鈕後按 `Enter`（全程僅用鍵盤、維持靜音） | 進入「錄音存取狀態」子頁，焦點外框落在「錄音存取狀態」標題上；頁面清楚呈現各 Session 不可播放的原因文字（例如「這段沒有錄音。」），不顯示過時佔位提示，無強迫播放音訊 | — |

> **可選進階項（需第二裝置／第二帳號）**：若測試負責人同時準備兩組隔離帳號（或兩個瀏覽器設定檔），可由裝置 1 接手後，裝置 2 以舊畫面操作同一 Thread，確認伺服器回傳衝突訊息而不誤覆蓋或重複寫入；另可於權限被撤銷時確認工作階段清空並登出。

---

## 第三部分：必回傳證據清單與去識別紀錄

### 3.1 裝置與環境資訊表（回傳時填妥，缺項不得收證）

| 欄位 | 填寫內容 |
| --- | --- |
| 測試日期與時間（含時區） | `YYYY-MM-DD HH:MM +08:00` |
| 受測版本（`NEW_MERGE_SHA`，完整 40 碼） | （填寫母卡新 PR 的 merge SHA，不得填 `867d35bb` 或預演 SHA） |
| 兩項前置缺口確認 | 同源入口已補齊（是／否）；`/v1/*` 認證標頭注入方式（反代合成注入／正式登入） |
| 測試 Thread 編號與租約期限（去識別） | 第一部分：`THREAD_MOBILE_ID`（`expires_at` 涵蓋整段實測）；第二部分：`THREAD_KEYBOARD_ID`（`expires_at` 涵蓋整段實測，或註明已重置重建） |
| PBX 轉接結果送入方式與執行者 | 例如：隔離控制端送入 `BRIDGED_CONNECTED` 或 `FAILED_NO_AGENT` / 真實測試 PBX（不填私人 IP 或帳號） |
| 測試環境（`environment`） | `device_test` |
| 來源聲明（`data_source`） | 僅能選用 [full_v1_evidence.py](../../../scripts/full_v1_evidence.py) 白名單之一：`實機`、`實機操作`、`physical device`、`physical mobile device`、`physical phone device`、`physical device interaction` |
| 連線方案 | 例如：方案 A（Tailscale ACL 放行手機＋第二裝置，或於測試機本機執行第二部分）— 不填實際私密位址或帳號 |
| 手機機型與廠牌 | 例如：iPhone 15 Pro / Pixel 8 / Samsung Galaxy S24 |
| 手機作業系統完整版本 | 例如：iOS 18.x / Android 15（含安全修補日期） |
| 手機瀏覽器與完整版本 | 例如：Safari 18.x / Chrome 13x.x |
| 手機螢幕解析度與縮放設定 | 例如：1179×2556、預設比例 / A33 iPhone Safari 頁面縮放 `200%`（或 Android Chrome 縮放 `200%`） |
| 手機網路類型 | 例如：Wi-Fi / 4G / 5G |
| 實體鍵盤／第二裝置機型 | 例如：MacBook Air M3 / Windows 筆電（或手機外接藍牙鍵盤型號） |
| 第二裝置作業系統與瀏覽器完整版本 | 例如：macOS 15.x + Safari 18.x / Chrome 13x.x / Firefox 13x.x |
| 蘋果裝置鍵盤前置設定（若使用 Mac／iPhone 執行第二部分） | 已確認開啟：Mac Safari「按下 Tab 鍵來特別標明網頁上的每個項目」＋macOS「鍵盤導覽」／iOS「設定 → 輔助使用 → 鍵盤與輸入 → 全面鍵盤操控」（按鈕啟用改按空白鍵）（未使用蘋果裝置則填「不適用」） |
| 縮放比例驗證方式 | 手機 A33 頁面縮放 `200%`；桌面 B32–B37 原生縮放 `200%` 與 `400%`（基準視窗寬約 `1280px`） |
| 無音訊確認方式 | 裝置靜音／關閉輸出設備（無聲音播放） |
| 測試結果摘要與發現問題 | 逐項寫明通過／失敗／已知缺口（如 A40 獨立決策畫面、`content_ref`／`audio_ref` 未接通） |

### 3.2 截圖與螢幕錄影命名清單

- **手機截圖（A01–A39）**：`S01`（A01）、`S02`（A03）、`S03`（A05）、`S04`（A06）、`S05`（A07）、`S06`（A09）、`S07`（A11）、`S08`（A16）、`S09`（A21）、`S10a`（A23，送出轉接後）、`S10b`（A27，PBX 結果送入並重新查核後）、`S11`（A30）、`S12_portrait`（A35）、`S12_landscape`（A36）、`S13`（A39）（建議格式 `.png` 或 `.jpg`）。
- **手機螢幕錄影（A13–A32）**：`V01`（涵蓋初始按鈕外觀→輸入接手原因→接手→原位連點兩下→展開並選取回覆對象→送出回覆→確認語音 session→送出並查核轉接→通知／等待／重新查核 PBX 結果→交還→原位再點一下→停止錄影，建議 `.mp4` 或 `.mov`）。
- **實體鍵盤與縮放截圖（B04–B40）**：`K01`（B04）、`K02`（B08）、`K03a`（B23，PBX 結果送入並重新查核後）、`K03b`（B26，交還後）、`K04_zoom200`（B34）、`K05_zoom400`（B37）、`K06`（B40）。
- **實體鍵盤螢幕錄影（B02–B28）**：`V02`（涵蓋完整無滑鼠鍵盤操作、三個子頁焦點精確返回、反向／正向焦點確認、原位重新查核轉接與交還返回）。

### 3.3 收據 JSON 範本（僅供格式對照，不可直接拿來通過）

正式驗收時須將去識別收據提交給獨立審查者核對。下列鍵名嚴格對齊 [full_v1_evidence.py](../../../scripts/full_v1_evidence.py) 與 [verify_travel_voice.py](../../../scripts/verify_travel_voice.py)：

```json
{
  "candidate_sha": "<NEW_MERGE_SHA_40_HEX>",
  "run_id": "<DEIDENTIFIED_DEVICE_RUN_ID>",
  "environment": "device_test",
  "data_source": "實機操作",
  "external_evidence": [
    "mobile_device",
    "physical_keyboard",
    "zoom",
    "no_audio"
  ],
  "log": "<對應測試記錄，注意：不可把 pytest 模擬 log 冒充實機結果>"
}
```

- `V1-AT-047` 必要外證：`["mobile_device"]`。
- `V1-AT-060` 必要外證：`["physical_keyboard", "zoom", "no_audio"]`。
- `design_and_devices` 另需 `device_operations` 五項（`mobile`、`keyboard`、`focus`、`zoom`、`no_audio`）與正式 Google 設計交付審查收據（`review.conclusion` 須經審查者實際核准才填 `accepted`）。

### 3.4 回傳前去識別檢查

- [ ] 畫面無真實顧客姓名、電話、Email、訂位代號或付款資訊。
- [ ] 無密碼、API key、Bearer token、Cookie 或私人測試網址。
- [ ] 僅使用隔離測試租戶與拋棄式資料庫，測試完成後已依[隔離連線方案](./isolated-connection-options.md)關閉連線、清除反代注入 token；若採方案 B2，已從手機與第二裝置移除測試 CA，且兩台裝置均確認無法再連入。
- [ ] 尚未實作或未測完的範圍均如實標註，未將模擬或未涵蓋項勾選通過。
