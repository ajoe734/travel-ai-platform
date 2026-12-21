# FV1-INTERACTION-TIMELINE｜工作台 Thread 時間線用戶端消費契約 v1

基線：dev `ad6cb9089301f50b8cd503b38a188f7a67115867`（#406 FV1-INTEGRATE-THREAD）。伺服器端投影與
受管入口已由該卡交付並保持不變：純函式投影見
[`services/conversations/timeline_projection.py`](../../../services/conversations/timeline_projection.py)
的 `project_workbench_timeline`，HTTP 分派與租約操作見
[`services/application/threads.py`](../../../services/application/threads.py)，端點與欄位表見
[應用入口契約](../../../specs/full_v1/application/README.md#fv1-integrate-thread-增補契約-v11)。
本卡只新增 `clients/full_v1` 的用戶端消費與測試，不重算投影、不改授權判定、不另建第二份
conversation state（依 UCV-10 單一 writer 限制）。暫無正式視覺稿，畫面與互動仍待設計。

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

## 驗證邊界

本卡測試為合成 Node 單元測試，驗證「用戶端是否忠實轉發與拒絕」，不驗證：

- 伺服器投影邏輯本身（由 FV1-INTEGRATE-THREAD／`tests/full_v1/workbench/test_timeline_projection.py`
  與 `tests/db/full_v1_application/test_thread_http.py` 另行驗證，本卡未重跑）。
- 真正可操作的畫面、CSS／breakpoint／audio player、鍵盤焦點與縮放（依 Google 設計規格，待正式視覺稿）。
- PostgreSQL、真實 PBX／語音 Gateway、供應商收據與正式部署；VOICE-E2E-TRAVEL-01 另行追蹤。

## 驗收對照（AI_COLLABORATION_GUIDE §0.7）

| # | 驗收鍵 | 實作位置 | 測試 |
| --- | --- | --- | --- |
| 1 | timeline_projection：忠實呈現 header／sessions／events／operations，重整不沿用前端快照 | `application.mjs` `thread` case、`interaction.mjs` `scoped` | `tests/full_v1_interaction/thread_timeline.test.mjs` 第 1、7 項 |
| 2 | human_workflow：claim／reply／transfer／release 各自送往固定路徑與欄位，AI 恢復沿用既有 `work.return-to-ai` | `forms.mjs` `groups.thread`＋`validate`、`application.mjs` `command()` 的 `thread` 分支 | 同檔第 4～6、9 項 |
| 3 | access_controls：逐字稿可見與錄音可播放分離、owner_epoch 過期狀態原樣呈現、未授權能力不給操作 | `projection()`（既有泛用邏輯，未改）＋本卡 `thread` 讀取分支 | 同檔第 2、3、8 項 |

驗證紀錄（本機、語法／單元層級）：

- `node --test tests/full_v1_interaction/thread_timeline.test.mjs`：Node 24.22.3，9 passed、0 failed。
- `node --test tests/full_v1_interaction/*.test.mjs`：57 passed、0 failed（含既有 48 項 J-01～16／其餘群組回歸）。
- `python3 scripts/validate_repository.py`：完整結果與退出碼見本卡 handoff。

僅驗證合成資料與靜態連結完整性。未執行瀏覽器、裝置、PostgreSQL、真實語音 Gateway、供應商或上線驗收，
亦未重新執行母卡的 Python 合成觀測套件（`tests/full_v1_interaction/*.py`，本卡未改動）。獨審與 CI 另依
候選紀錄。
