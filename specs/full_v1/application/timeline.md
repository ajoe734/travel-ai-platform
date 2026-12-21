# FV1-INTERACTION-TIMELINE｜工作台 Thread 時間線用戶端消費契約 v1

基線：dev `ad6cb9089301f50b8cd503b38a188f7a67115867`（#406 FV1-INTEGRATE-THREAD）。伺服器端投影與
受管入口已由該卡交付並保持不變：純函式投影見
[`services/conversations/timeline_projection.py`](../../../services/conversations/timeline_projection.py)
的 `project_workbench_timeline`，HTTP 分派與租約操作見
[`services/application/threads.py`](../../../services/application/threads.py)，端點與欄位表見
[應用入口契約](../../../specs/full_v1/application/README.md#fv1-integrate-thread-增補契約-v11)。
本卡只新增 `clients/full_v1` 的用戶端消費與測試，不重算投影、不改授權判定、不另建第二份
conversation state（依 UCV-10 單一 writer 限制）。暫無正式視覺稿，畫面與互動仍待設計。

> 修訂（Codex 獨審 PR #412 `9464701` 退修）：補齊 `audio`／`citations`／`receipts` 唯讀分支接線、
> 補上 `human_workflow` 遺漏的 `work.take-over` 步驟、補上 `claim`／`release`／`reply` 的
> `CHECK_ORIGINAL` 收據查核路徑，並明列仍未接通的內容服務缺口。詳見下列各節。
>
> 修訂（Codex 二輪獨審 PR #412 `0d04df9` 退修）：
> 1. 錯誤復原：單次重整觀察到「看起來已完成」或「看起來完全未套用」都可能只是原逾時請求仍在
>    路上的過渡態，不能當作確定結果解除 `CHECK_ORIGINAL`。`claim`／`release`／`reply` 的弱證據
>    改為需連續兩次方向一致的重整才算數，新增延遲提交、他人搶接、`transfer` 逾時後查明等回歸
>    案例，修正原本錯誤的單次重整期望（見「錯誤復原」節）。
> 2. `timeline_projection`／`access_controls`：新增 `clients/full_v1/thread-workbench.mjs`／
>    `.html`，是真的把 `Interaction` 狀態投影成可點擊操作的 DOM（claim／reply／transfer／
>    release 按鈕、換帳號、登出、鍵盤焦點回返、CHECK_ORIGINAL 期間停用操作面板、錯誤畫面），
>    不是只轉發資料給測試讀；新增 `tests/full_v1_interaction/thread_workbench_dom.test.mjs`
>    驗證（見「可操作畫面」節）。
> 3. `human_workflow`：修正既有測試夾具——reply 的 `causation_id` 不再指向已被整份覆寫掉的
>    舊事件 id，改為真的存在、合法的旅客入站訊息，並讓 mock 的 `reply` 分支比照
>    `services/application/threads.py:reply()` 的既有規則核對原因事件，新增拒絕非法原因的
>    回歸案例；`active_work` 與實際操作 `work.take-over` 的前提一致；交還時的 `ai_proposal`
>    帶著真人這次新增的資訊與未完成事項，不是空殼佔位物件。
>
> 修訂（Codex 三輪獨審 PR #412 `cc75cd1` 退修）：
> 1. 錯誤復原：無論重整幾次，任何有限次數的輪詢都無法排除「原逾時請求比這些輪詢全部加起來
>    還慢」的可能，這是 `confirmWeak()` 本身承認、無法靠加大確認次數徹底消除的殘留機率。
>    `interaction.mjs` 新增 `#lastAttempt`：重送同一個 thread 動作、同一份內容（`action`＋
>    `body` 完全相同）一律沿用上一次用過的 Idempotency-Key，不是每次重送都換一把新的，讓伺服器
>    既有的鍵去重（`claim`／`release` 的 `'replayed event'`、`reply` 的 `'duplicate reply'`，
>    均為 409）兜住任何可能的重複效果——即使原逾時請求其實比兩次確認輪詢加起來還慢，重送最壞
>    也只會收到一個乾淨的 409，不會造成兩筆真正的事件。
> 2. `human_workflow`：`thread-workbench.mjs` 補上 claim／release 按鈕真的依序接到既有
>    `groups.work` 的 `take-over`／`return-to-ai`（有活動 Work 時不再停在 `AI_RESUME_PENDING`）；
>    轉接下拉選單改為只列 `raw_status==='ACTIVE'` 的語音 session，轉接收據在被 `refresh()`
>    覆蓋前先行呈現。
> 3. `timeline_projection`：修正事件 `actor` 讀法（`services/conversations/text.py` 寫入的原始
>    形狀是 `actor_id`，不是 `id`——與 `header.ownership.owner.id` 鍵名不同，先前版本連同測試
>    夾具都讀錯），補上 `owner.id` 顯示；新增「查看引用／送達收據／錄音存取狀態」三個可點擊
>    入口，接線既有 `threadCitations`／`threadReceipts`／`threadAudio` 讀取分支，不再只轉發
>    資料給測試讀卻沒有畫面入口。
> 4. `access_controls`：`thread-heading`／`home-heading` 補上 `tabindex="-1"`，讓 `back()`
>    的備援聚焦目標在真實瀏覽器下真的能取得焦點（先前即使選對了備援 id，`<h2>` 沒有
>    `tabindex` 也無法被 `.focus()`）；新增切店失敗的 `switchError` 顯示。
>    `thread_workbench_dom.test.mjs` 的最小 DOM 替身先前對任何 id／`data-act` 都照單全收，
>    即使那個元件當下根本沒被 `render()` 畫出來，這會把「元件存不存在」「觸發器能不能被點擊」
>    的判斷結果直接餵成 `true`，蓋掉上述焦點與可操作性邏輯是否正確；改成只承認「目前這次
>    `innerHTML` 字串裡確實出現過」，並讓 `click()` 驗證該 `data-act` 真的在目前畫面上才能
>    點擊，新增觸發元件存在／消失兩種情境的獨立案例。

## 用戶端讀取面

`clients/full_v1/interaction.mjs` 的 `Interaction` 以 `route = { group: 'thread', id: threadId }`
開啟一個 Thread。`clients/full_v1/application.mjs` 的 `thread` case 呼叫
`GET /v1/threads/{threadId}/timeline`，回傳值整份就是伺服器投影本身（不重新包裝、不摘要），
交給畫面層直接消費：

| 投影欄位 | 對應驗收項（timeline_projection） |
| --- | --- |
| `header.tenant_id`、`header.environment` | 租戶 |
| `header.identity.status`／`verified`／`method` | 身分程度 |
| `sessions[].session_id`／`channel_type`／`connection_status`／`connected_confirmed` | 各 session 與是否真接通 |
| `header.ownership.state`／`owner`／`owner_epoch`／`human_connected` | owner／epoch |
| `header.active_case`／`active_work`（及其 `_status`） | 活動 Case／Work |
| `events[].event_type`（`INBOUND_MESSAGE`／`TRANSCRIPT`）、`content_available`、`segment.confidence` | 文字與逐字稿、可信度 |
| `events[].actor` | actor |
| `events[].event_type`（`AI_RESPONSE`／`HUMAN_RESPONSE`）、`owner_epoch_status` | AI／真人事件 |
| `events[].evidence_links` | 引用 |
| `events[].proposal`／`proposal_revision` | 提案 |
| `events[].approval` | 核准 |
| `events[].work`／`task`／`operation`／`business_key`、`events[].delivery`／`delivery_summary` | 工具與收據 |

`view_state`（`READY`／`PARTIAL`／`EMPTY`）與 `has_omitted_items` 直接取自投影頂層，不由用戶端
重判；`header.source_of_truth` 固定為 `"SERVER_EVENT_LOG"`、`header.uses_browser_storage` 固定為
`false`——用戶端重整（`Interaction.refresh()`）一律重打 `GET timeline`，不保留、不沿用前一份
`data` 快照，亦無 localStorage 寫入路徑。

`clients/full_v1/forms.mjs` 的受管入口（`groups.thread`）比照契約「禁止 query」：
`application.mjs` 在 `thread` case 對任何非空 `query` 回 `UNSUPPORTED_FILTER`，不送出網路請求。

### 分層錄音、引用與送達收據（`audio`／`citations`／`receipts`）

`services/application/threads.py:_READS` 除 `timeline` 外，#406 已交付三個唯讀動作：`audio`
（各 session 的錄音存取狀態）、`citations`（事件引用連結）、`receipts`（AI／真人回覆的送達收據）。
本卡新增對應的唯讀 route group，各自呼叫 `GET /v1/threads/{id}/{audio,citations,receipts}`，
與 `thread` 一樣禁止 `query`、要求 `id`、沒有任何寫入動作（`forms.mjs:groups` 的
`threadAudio`／`threadCitations`／`threadReceipts` 皆為空物件）：

| route group | 對應伺服器動作 | 回傳形狀 | 用途 |
| --- | --- | --- | --- |
| `threadAudio` | `GET .../audio` | `{ sessions: [{ session_id, audio }] }` | 逐 session 的 `access_status`／`playable`，供畫面在 `playable=false` 時改走無音訊替代，不擋住其餘操作 |
| `threadCitations` | `GET .../citations` | `{ citations: [{ event_id, links }] }` | 事件引用，分層過濾已由伺服器 `project()` 完成，用戶端只轉發 |
| `threadReceipts` | `GET .../receipts` | `{ receipts: [...] }` | AI／真人回覆的送達收據（`Conversation.DeliveryAttemptRecorded`／`Reconciled`），用於核對 `delivery_summary` 以外的獨立送達證據 |

這三者仍是「用戶端只轉發，不重判」；分層備註／PII／錄音存取層級完全由伺服器
`services/application/threads.py:project()` 的 `ViewerAccess`（`threads:internal`／`threads:restricted`／
`threads:pii`／`threads:transcript`／`threads:audio` 能力）決定，用戶端不重複判斷。

### 已知缺口：事件正文（`content_ref`）沒有可讀端點

`events[].content_ref` 只是不透明的 `TenantScopedRef`（`tenant_id`/`id`），目前沒有任何
`services/application/threads.py:_READS` 動作可以把它換成實際文字／逐字稿正文——`audio` 只回傳
錄音存取狀態、`citations` 只回傳引用連結、`receipts` 只回傳送達收據，三者都不含事件內容本身。
這代表畫面能拿到「這筆事件有沒有正文可讀」（`content_available`）與分層後的中繼資料，但沒有
受管的正文讀取服務可以實際顯示內容文字。本卡 `write_scopes` 僅限 `clients/full_v1/`、測試與兩份
文件，不包含 `services/`，無法新增這個讀取端點；此缺口交 Supervisor 協調後續任務（新增伺服器端
受管內容讀取動作，並在 `services/application/threads.py:_READS` 註冊），本卡不假造一個只回傳
`content_ref` 本身的偽端點。

## 用戶端寫入面（human_workflow）

`groups.thread` 只宣告四個動作，欄位與 `services/application/threads.py:_COMMANDS` 逐一相符：

| 動作 | 必要欄位 | 對應伺服器狀態轉移 |
| --- | --- | --- |
| `claim` | `expected_epoch`（正整數） | 由 `AI_ACTIVE`／等待佇列經已核實的 INBOX／PBX 證據轉 `HUMAN_ACTIVE` |
| `reply` | `expected_epoch`、`causation_id`、`text` | 人工文字回覆排入既有渠道投遞，`QUEUED` 不代表已送達 |
| `transfer` | `session_id` | 由伺服器既有語音路由提出轉接，`REQUESTED` 不代表接通 |
| `release` | `expected_epoch` | 由 `HUMAN_ACTIVE` 轉 `AI_RESUME_PENDING`（僅限本人） |

`expected_epoch` 是整數而非字串，`forms.mjs:validate` 對此欄位以 `Number.isSafeInteger(value) && value
>= 1` 檢查，不走一般文字欄位的非空字串規則。四個動作都經 `Interaction.submit()` 既有機制自動附上
`crypto.randomUUID()` 當 `Idempotency-Key`，對齊伺服器對 `claim`／`release`／`reply` 的必要重試鍵
要求；`transfer` 不需要該鍵但附上無害。

**AI 恢復不是 Thread 的動作。** `release` 只能把租約轉到 `AI_RESUME_PENDING`；真正讀回人工新訊息、
來源變更與未完成 Work 後取得新 epoch 並回到 `AI_ACTIVE`，走既有 `groups.work` 的 `return-to-ai`
（`POST /v1/workbench/works/{id}/return-to-ai`，`clients/full_v1/application.mjs` 既有分支，未變更）。
兩者是分屬 `thread`／`work` 兩個 route 的操作，用戶端不應假造一個會同時完成兩段轉移的捷徑動作。

**有活動 Work 時，`claim` 與 `release` 之間必須插入既有的 `work.take-over`。** `claim` 只轉移
Thread 的回覆租約（`reply_lease`），不會變更 Case／Work 的 `current_owner`。
`services/execution/engine.py:return_work_to_ai()` 的 `work.return-to-ai` 要求 Case
`current_owner` 已是本人 `EMPLOYEE`，且存在對應的 `work.taken_over` 事件快照（`owner_revision`／
`thread`／`handoff_attempt`／`owner_epoch-1` 均須吻合）；這個快照只能由既有 `groups.work` 的
`take-over` 動作（`POST /v1/workbench/works/{id}/take-over`，`clients/full_v1/application.mjs`
既有分支，未變更）在 Thread 處於 `HUMAN_ACTIVE` 期間建立。正確順序是
`thread.claim → work.take-over → （真人回覆／轉接） → thread.release → work.return-to-ai`；
先前版本的本節描述漏列 `work.take-over`，與
[`tests/db/full_v1_application/test_thread_http.py`](../../../tests/db/full_v1_application/test_thread_http.py)
`test_line_voice_http_replay_takeover` 的既有正式流程不一致，已於本次修訂補上（該測試檔不在本卡
`write_scopes`，本卡未改動，僅引用其既有流程作為對照）。沒有活動 Work 的 Thread（`active_work`
為 `null`）不受此限制，`release` 後直接走 `work.return-to-ai` 即可，因為沒有 Case 層級的所有權
需要轉移。

## access_controls：用戶端只轉發，不重判

以下不變量由伺服器端 `project_workbench_timeline` 保證，用戶端的責任只是**不要在轉發過程中破壞
它們**（不合併欄位、不用其他欄位推論、不省略）：

- `events[].content_available` 表示文字／逐字稿內容是否仍可讀；`events[].audio.access_status` 與
  `events[].audio.playable` 是語音錄音另一條獨立的存取判定（`PLAYABLE` 以外一律 `playable=false`）。
  兩者不得互相替代：轉錄可見（`content_available=true`）不代表對應錄音可播放。
- `events[].owner_epoch_status`（`UNKNOWN`／`STALE`／`CURRENT`）是伺服器依目前 `header.ownership.owner_epoch`
  比對結果，標記「這筆事件是否可能是接手前的晚到舊回合」。用戶端不得依本地猜測把 `STALE` 顯示為
  `CURRENT`，也不得省略此欄位讓畫面無法分辨。
- `sessions[].connection_status` 只有在伺服器附帶經查核的 `connected_evidence_ref`／
  `provider_result_ref`／`connected_at`（`connected_confirmed=true`）時才是 `CONNECTED`；其餘一律
  `UNKNOWN` 或原始狀態。用戶端不得只因 `raw_status === 'ACTIVE'` 就顯示為已接通。
- `header.ownership.human_connected` 同理，只有在 `accepted_evidence` 與 `connected_evidence`
  皆存在時才為 `true`；交還後若伺服器回報為 `false`，畫面也必須跟著變回未接通。

## 錯誤復原：`CHECK_ORIGINAL` 的收據查核

`services/application/threads.py` 沒有為 `claim`／`release`／`reply`／`transfer` 提供
`verify`／`reconcile` 動作，`project_workbench_timeline` 的回傳也沒有通用的 `resolved_key`
欄位（那是其他群組既有 `verify` 域的慣例，見 `clients/full_v1/interaction.mjs` 既有
`resolved_key` 檢查）。若這四個動作的 POST 回應遺失（網路中斷、逾時），`Interaction.submit()`
既有機制會把該筆操作標記 `pending.unknown=true` 並進入 `CHECK_ORIGINAL`，之後只允許
`verify`／`reconcile` 動作——但 `groups.thread` 沒有宣告這兩個動作，若不處理，畫面會永久卡在
`actions=[]`、無法繼續。本卡在 `interaction.mjs` 的 `#load()` 新增 `thread` 專屬核對，改用操作
本身已經是永久事實的既有欄位查核，不新增伺服器呼叫：

單次重整讀到「看起來已完成」或「看起來完全未套用」都可能只是原逾時請求仍在路上、碰巧還沒
套用的過渡態——client 送出請求後逾時（連線中斷），既不知道伺服器有沒有收到，也不知道伺服器
會不會在之後才真正處理完成；這與「查無事件」只能證明「目前還沒看到」而不是「以後也不會出現」
是同一個問題。因此 `threadReconciliation()`／`confirmWeak()`（`interaction.mjs`）把結果分成
兩種證據強度：

- **強證據（`reply` 命中事件 id）**：append-only 的事件一旦出現就不會再消失，單次讀到即可立即
  解除、恢復正常操作。Idempotency-Key 就是伺服器寫入的 `conversation_event.id`
  （`services/application/threads.py:reply()` 的 `content_ref_id=key`，
  `services/conversations/text.py:record_text_human_reply_event` 的 `event_id=key`）；下一次
  重讀 `timeline` 若 `events[]` 出現 `event_id === 原 Idempotency-Key`，判定為 `RESOLVED`。
- **弱證據（`claim`／`release` 的 `owner_epoch`／`state`，`reply` 查無事件）**：只能反映「目前
  讀到的樣子」，不能排除原請求稍後才真正落地。比對重讀後的 `header.ownership.owner_epoch`／
  `state` 與原送出的 `expected_epoch`：
  - `claim`：`owner_epoch === expected_epoch+1 且 state === 'HUMAN_ACTIVE'` → 弱 `RESOLVED`；
    `owner_epoch === expected_epoch 且 state !== 'HUMAN_ACTIVE'`（租約完全沒有變化）→ 弱 `CLEARED`。
  - `release`：`owner_epoch === expected_epoch+1 且 state === 'AI_RESUME_PENDING'` → 弱 `RESOLVED`；
    `owner_epoch === expected_epoch 且 state === 'HUMAN_ACTIVE'`（租約完全沒有變化）→ 弱 `CLEARED`。
  - `reply` 查無事件 → 弱 `CLEARED`。
  - 其餘情形（epoch 已前進但狀態組合與預期不符）維持 `undefined`，不解除 `CHECK_ORIGINAL`。
  弱證據只在**連續兩次重整各自獨立重新讀取、觀察到同一個方向**後才真正生效（解除 `pending`、
  允許換新 key 重送或恢復正常操作）；任何一次重整改變了方向（例如第一次看起來未套用、第二次
  卻看起來已完成——代表原請求就是在這兩次重整之間才真正落地）都會重置確認次數，維持卡住，不
  假裝已有確定結果。這個確認視窗只是降低、不是消除「剛好重整時原請求還在路上」被誤判的機率；
  `tests/full_v1_interaction/thread_timeline.test.mjs` 的「claim／reply 延遲提交」「claim 他人
  搶接」等案例覆蓋了這個行為與其殘留限制。
- **已知缺口（claim／release 的身分對應）**：`/v1/context` 目前只回傳
  `tenant_id`／`subject_kind`／`capabilities`，不含呼叫者自己的 `actor_id`
  （`services/application/http.py:_dispatch` 的 `v1/context` 分支），用戶端因此無法比對
  `header.ownership.owner.id` 是不是「我自己」。`owner_epoch+state` 的核對已經是在不新增伺服器
  呼叫、不更動 `/v1/context` 的前提下能做到的最強查核；理論上仍存在「另一位員工剛好在同一個
  epoch 轉移上搶先成功」而被誤判為 `RESOLVED` 的極小機率缺口（兩個分支都要求前後 `state` 轉移
  形狀完全吻合，但不驗證 owner 身分）。修正需要在 `/v1/context` 增加 `actor_id`
  （`services/application/http.py`，共用檔，非本卡 `write_scopes`），列為缺口交 Supervisor 協調
  後續任務，不在本卡逕自變更共用的 context 回應形狀。
- **已知缺口（`transfer` 沒有收據）**：`transfer` 不是租約事件，伺服器端
  `services/application/threads.py:workbench()` 的 `transfer` 分支不寫入任何事件或可回查的狀態
  （只呼叫 `gateway.request_transfer`），`timeline`／`audio`／`citations`／`receipts` 都不含轉接
  嘗試的記錄。`threadReconciliation()` 對 `transfer` 固定回傳 `undefined`，未確認前維持卡住，
  不得只靠猜測解除——這與「轉接未接時如實呈現失敗、不假裝已轉接」的既有不變量一致。**不能**用
  `sessions[].connection_status` 替代：`connection_evidences` 是逐 session、不是逐次轉接嘗試
  （`services/conversations/timeline_projection.py`），暖轉接（轉接一個本來就已經接通的
  session）時，轉接前既有的接通證據會被誤判為「這次轉接」的證據，見
  `tests/full_v1_interaction/thread_timeline.test.mjs`「transfer 逾時後查明」案例。修正需要
  伺服器端新增逐次轉接可查核的嘗試記錄，列為缺口交 Supervisor 協調。

## 可操作畫面

`clients/full_v1/thread-workbench.mjs`（邏輯）＋`thread-workbench.html`（瀏覽器載入殼）把
`Interaction.state` 投影成真的可點擊操作的 DOM，直接呼叫既有 `Interaction.connect()`／
`open()`／`submit()`／`refresh()`／`back()`／`switchStore()`／`logout()`，不另建第二份
conversation state、不自己 fetch 重試或用計時器假裝完成：

- 登入、開啟指定 Thread id、claim／reply（含旅客入站訊息下拉選單）／transfer（僅列
  `raw_status==='ACTIVE'` 的語音 session）／release 按鈕、換店家、登出。
- `CHECK_ORIGINAL` 期間操作面板不顯示任何可寫動作，只給「重新查核」按鈕（呼叫既有
  `refresh()`），解除後才恢復；正常畫面也有一顆通用的「重新整理」按鈕（同樣呼叫
  `refresh()`），不是只有卡住時才能手動重整。
- 開啟 Thread 帶 `entry`/`trigger`/`fallback` 三元組；`back()` 的 `exists()` 只能在目的頁
  render() 之前核對「正在離開的那一頁」有沒有觸發元件（多半查不到，因為觸發元件通常屬於目的
  頁），`mount()` 在目的頁實際 render() 之後，另外用 `lastFocusTriple` 重新核對一次目的地
  DOM 是否真的有這個觸發元件，有才覆寫回去，而不是只信任 render() 之前、必然偏向備援的那個
  結果。`thread-heading`／`home-heading` 補上 `tabindex="-1"`，讓備援聚焦目標在真實瀏覽器下
  真的能被 `.focus()` 取得焦點（`<h2>` 預設不可聚焦）。查看引用／送達收據／錄音存取狀態三個
  子畫面套用同一套機制，回到 Thread 時聚焦回原本點擊的按鈕。
- 有活動 Work 時，claim／release 按鈕真的依序接到既有 `groups.work` 的
  `take-over`／`return-to-ai`（分別收集 `reason`／`ai_proposal` 的 `summary`＋逐行的
  `unresolved` 事項），不是只送 Thread 本身的 POST + refresh 就停在 `AI_RESUME_PENDING`；
  串接途中暫時卡在 `work` 路由的 `CHECK_ORIGINAL`（例如 take-over 逾時）會顯示獨立的查核
  畫面，不會悄悄落到首頁分支。
- 新增「查看引用」「查看送達收據」「查看錄音存取狀態」三個按鈕，接線既有
  `threadCitations`／`threadReceipts`／`threadAudio` 讀取分支，不再只轉發資料給測試讀、沒有
  畫面入口；轉接送出後的收據（`REQUESTED`／`FAILED`／`transfer_id`）在被下一次 `refresh()`
  覆蓋前先行呈現，不悄悄丟棄。
- 分層備註／PII／錄音：原樣轉發伺服器已過濾的事件與 `audio.access_status`，不可播放時顯示
  中文化的無音訊替代說明；事件正文因「已知缺口：事件正文沒有可讀端點」只能顯示「有/無內容」，
  不假造內容文字。事件 `actor` 讀 `actor_id`（`services/conversations/text.py` 寫入的原始
  形狀），`header.ownership.owner` 讀 `id`——兩者鍵名不同，畫面各自讀對欄位、都忠實顯示。
- `DENIED`／`EXPIRED`／`ERROR` 各自呈現對應訊息與可操作的重試／登出，不是空白畫面；切店失敗
  時顯示 `switchError`，不假裝已取得新綁定。

`tests/full_v1_interaction/thread_workbench_dom.test.mjs` 用與
`tests/workbench_frontend_test.cjs` 同一脈絡的最小 DOM 替身驗證上述行為（忠實呈現、按鈕真的
接到 `submit()`、分層備註差異、`CHECK_ORIGINAL` 停用操作面板、焦點回復存在／消失兩種情境、
換帳號／撤權／切店失敗、錯誤畫面、引用／收據／錄音入口、轉接目標過濾、work.take-over／
return-to-ai 串接）。`getElementById()` 只承認目前這次 `innerHTML` 字串裡確實出現過的 id，
`click()` 也驗證該 `data-act` 真的在目前畫面上才能點擊——先前的替身對任何 id／`data-act` 都
照單全收，即使從未被 `render()` 畫出來，會把「元件存不存在」「觸發器能不能被點擊」的判斷
結果直接餵成 `true`，蓋掉上述焦點與可操作性邏輯是否正確。CSS／breakpoint（窄螢幕版面重排、
縮放下的實際渲染）與正式視覺稿待設計（Google 設計規格 §10.2／V1-AT-060），
`thread-workbench.html` 的 `<style>` 僅用相對單位與一條窄螢幕媒體查詢示範方向，未經真實
瀏覽器／裝置驗收。

## 驗證邊界

本卡測試為合成 Node 單元測試，驗證「用戶端是否忠實轉發與拒絕」、「畫面是否真的把點擊接回既有
操作」，以及既有通用機制（`switchStore`／`revoke`／`open(route,focus)`／`back()`）套用在
`thread` 路由時行為是否正確。不驗證：

- 伺服器投影邏輯本身（由 FV1-INTEGRATE-THREAD／`tests/full_v1/workbench/test_timeline_projection.py`
  與 `tests/db/full_v1_application/test_thread_http.py` 另行驗證，本卡未重跑）。
- 真實瀏覽器／裝置下的渲染：CSS／breakpoint（窄螢幕版面重排）、audio player、縮放下的實際排版、
  焦點可見性與手機單手操作。`thread_workbench_dom.test.mjs` 的 DOM 替身是彼此獨立、惰性建立的
  樁物件（與 `tests/workbench_frontend_test.cjs` 同一技術），不是真正的親子節點樹，不能驗證真實
  渲染或鍵盤可見焦點樣式，只能驗證「邏輯上接線正確」。
- PostgreSQL、真實 PBX／語音 Gateway、供應商收據與正式部署；VOICE-E2E-TRAVEL-01 另行追蹤。

## 驗收對照（AI_COLLABORATION_GUIDE §0.7）

| # | 驗收鍵 | 實作位置 | 測試 |
| --- | --- | --- | --- |
| 1 | timeline_projection：忠實呈現 header（含 `owner.id`）／sessions／events（含 `actor.actor_id`）／operations，重整不沿用前端快照 | `application.mjs` `thread` case、`interaction.mjs` `scoped`；**可操作畫面**：`thread-workbench.mjs` `renderThread()`／`renderEvent()` | `thread_timeline.test.mjs` 第 1、7 項；`thread_workbench_dom.test.mjs`「開啟 Thread 後忠實呈現…」「owner.id 與事件 actor.actor_id 都忠實顯示…」 |
| 1 | timeline_projection／access_controls：分層錄音、引用與送達收據有正式呼叫端與可點擊畫面入口，無音訊替代原樣轉發 | `application.mjs` `threadAudio`／`threadCitations`／`threadReceipts` case、`forms.mjs`／`interaction.mjs` 對應 group；**可操作畫面**：`thread-workbench.mjs` `audioLine()`／`renderCitations()`／`renderReceipts()`／`renderAudio()`／`handle()` 的 `view-citations`／`view-receipts`／`view-audio` 分支 | 同檔「threadAudio／threadCitations／threadReceipts…」、「唯讀能力可讀…」兩項；`thread_workbench_dom.test.mjs`「開啟 Thread 後忠實呈現…」（無音訊替代文字）、「引用／送達收據／錄音存取狀態三個唯讀子畫面有真的可點擊入口…」 |
| 1 | access_controls：分層備註依 capability 由伺服器先行過濾，用戶端對不同結果各自忠實轉發 | `projection()`（既有泛用邏輯，未改） | 同檔「分層備註由伺服器依 capability…」項；`thread_workbench_dom.test.mjs`「分層備註：有 threads:internal 能力時…」 |
| 2 | human_workflow：claim／reply／transfer／release 各自送往固定路徑與欄位，AI 恢復沿用既有 `work.return-to-ai`；畫面上的按鈕真的接到這些操作；transfer 下拉選單只列可轉接的語音 session，送出收據先行呈現 | `forms.mjs` `groups.thread`＋`validate`、`application.mjs` `command()` 的 `thread` 分支；**可操作畫面**：`thread-workbench.mjs` `handle()` 的 claim／release／reply／transfer 分支、`transferable()`、`renderTransferReceipt()` | 同檔第 4～6、9 項；`thread_workbench_dom.test.mjs`「claim／reply／transfer／release 按鈕是真的接到…」「轉接下拉選單只列出 raw_status=ACTIVE 的語音 session…」 |
| 2 | human_workflow：有活動 Work 時完整 `claim → work.take-over → 回覆 → release → work.return-to-ai`，新 epoch 的 `AI_ACTIVE`、未接通轉接、舊 AI 事件不顯示為已送；reply 的原因事件須真實存在且合法；畫面上的 claim／release 按鈕真的依序接到 work.take-over／work.return-to-ai，不停在 AI_RESUME_PENDING | 沿用既有 `thread`／`work` 兩個 group，夾具修正見本節修訂 2；**可操作畫面**：`thread-workbench.mjs` `handle()` 的 claim／release 分支串接 `ui.open({group:'work',...})`＋`submit('take-over'/'return-to-ai')` | 同檔「完整 human_workflow：claim → work.take-over…」「human_workflow 拒絕非法原因…」兩項；`thread_workbench_dom.test.mjs`「有活動 Work 時，claim 按鈕真的會依序完成…」 |
| 2 | 錯誤復原：`claim`／`release`／`reply` 的 `CHECK_ORIGINAL` 需連續兩次重整觀察到一致的收據查核結果才解除，不得靠單次觀察猜成功；重送一律沿用原 Idempotency-Key（不是換一把新的），命中伺服器既有鍵去重最壞只得到乾淨的 409；`transfer` 無收據則維持卡住 | `interaction.mjs` 的 `threadReconciliation()`／`confirmWeak()`／`#lastAttempt`，`#load()`／`submit()` 接線 | 同檔「claim 的 POST 已生效…」「claim 延遲提交…」「claim 他人搶接…」「claim 確定未套用…」「claim 連續兩次重整解除卡住之後…」「release 的 POST 已生效…」「release 確定未套用…」「reply 的 POST 已生效…」「reply 延遲提交…」「reply 真的沒有生效…」「reply 的 CHECK_ORIGINAL 連續兩次查無事件而解除…（Codex 三輪獨審重現案例）」「transfer 逾時後查明…」十二項；`thread_workbench_dom.test.mjs`「CHECK_ORIGINAL 期間操作面板…」 |
| 3 | access_controls：逐字稿可見與錄音可播放分離、owner_epoch 過期狀態原樣呈現、未授權能力不給操作 | `projection()`（既有泛用邏輯，未改）＋本卡 `thread` 讀取分支 | 同檔第 2、3、8 項 |
| — | 換帳號、撤權、切店失敗、焦點回返（含觸發元件消失的備援，備援標題 `tabindex="-1"`）套用於 `thread` 路由，且真的有可點擊的 DOM 可操作 | 沿用既有 `switchStore`／`revoke`／`open(route,focus)`／`back()`；**可操作畫面**：`thread-workbench.mjs` `mount()` 的 `focusAfterRender()`／`lastFocusTriple`、`renderHome()` 的 `switchError` 顯示 | 同檔「商家切店時…」「claim 送出中被撤權…」「開啟 Thread 帶 focus 三元組…」三項；`thread_workbench_dom.test.mjs`「登入前顯示登入表單…」「鍵盤焦點回返：返回時觸發元件仍存在…」「鍵盤焦點回返：目的頁渲染後才判斷…元件消失時…」「換帳號（切店）…」「切店失敗時保留原店資料並顯示 switchError…」「讀取失敗時顯示錯誤畫面…」六項 |

驗證紀錄（本機、語法／單元層級）：

- `node --test tests/full_v1_interaction/thread_timeline.test.mjs`：Node 24.22.3，29 passed、0 failed。
- `node --test tests/full_v1_interaction/thread_workbench_dom.test.mjs`：14 passed、0 failed。
- `node --test tests/full_v1_interaction/*.test.mjs`：91 passed、0 failed（含既有 48 項 J-01～16／其餘群組回歸，數量不變）。
- `node tests/prototype-regression.cjs`、`node tests/workbench_frontend_test.cjs`：與本卡無關的既有
  前端回歸，確認改動未波及，結果見本卡 handoff。
- `python3 scripts/validate_repository.py`：完整結果與退出碼見本卡 handoff。

僅驗證合成資料與靜態連結完整性。未執行瀏覽器、裝置、PostgreSQL、真實語音 Gateway、供應商或上線驗收，
亦未重新執行母卡的 Python 合成觀測套件（`tests/full_v1_interaction/*.py`，本卡未改動）。獨審與 CI 另依
候選紀錄。
