# Full V1 共用 Channel Ingress

本契約實作 UCV-06 的 shared durable inbox 邊界，並沿用 `inbox_event`、
`inbox_event_conflict` 與 `conversation_event` 的既有 schema；它不建立另一套文字或語音
inbox。正式入口是
`services.conversations.inbound.receive_inbound_message`。共用 transport 編排是
`services.conversations.ingress.ChannelAdapter` 與
`receive_verified_inbound`：文字與語音 adapter 都必須依序驗簽、正規化、解析可信帳號、
持久化，commit 後才 ACK。既有文字 transport 的相容入口
`receive_verified_text_inbound` 使用同一 `store_transaction`／durable inbox fence；語音
adapter 不得自行以記憶體去重或直接建立交易。

歷史純 inbox client 可明確傳入 `canonical_projection=False`，只保留既有
`tenant_transaction` 的 inbox 收件相容路徑；它不能建立 ConversationEvent/outbox，亦不能當作
thread/session ingress 或新渠道的實作範本。預設值仍為 app-role 的 canonical projection。

## 收件順序與責任

1. provider verifier 在 adapter 外驗證簽章，並以伺服器帳號設定決定 tenant、account、
   environment、producer；不得採信 request 內的 `signature_verified` 或 tenant。
2. adapter 正規化成 immutable capture。capture 的 `receipt` 綁定 tenant、channel actor、
   provider `source_event_id`、conversation 和 case；`source` 保留未改寫的渠道內容。
   canonical event 保留不同的 `occurred_at` 與 `received_at`。附件或音訊僅保存可核對的
   source/content reference、hash、用途與 retention，不能把內容或來源帳號當成身分授權。
3. 在一個 tenant transaction 中，以
   `(tenant_id, connector_account_id, environment, producer, source_event_id)` 和 raw payload
   hash 寫入 `inbox_event`。同 key/hash 為 duplicate；同 key/不同 hash 寫
   `inbox_event_conflict` 並 quarantine，原 event 不被改寫。
4. 僅對 CREATED 或可恢復的 RECEIVED event，才透過 `PersistentIdentityResolver` 查目前
   identity link、case 和 session。這是 continuation 查詢，不是交易、報價或授權推定。
   成功後才標記 PROCESSED；replay 不再次 continuation。
5. transaction commit 後才 ACK provider。ACK 遺失時，重送取得 durable duplicate 並重新
   ACK；結果未知時先讀 inbox/receipt，不能改 key 重送。

## 順序、投影與交付

- canonical thread sequence 和 session channel sequence 應由同一 durable source event 的
  conversation projection 維護；`occurred_at` 的亂序來源不能回寫或覆蓋後來的
  quote/proposal revision。`receive_inbound_message` 的 `before_processed` hook 和
  `conversation_repository.project_inbound_event` 在同一 transaction 重用既有 inbox
  receipt/raw hash，分配耐久 sequence、寫入 canonical event 與 outbox，最後才標記
  PROCESSED。它不呼叫 `append_event` 的舊來源再登錄分支；同 hash replay 不增加 event／
  sequence／outbox，異 hash 仍 quarantine 且不 ACK。
- channel adapter 只映射/驗證/持久化/ACK，不能呼叫 booking、payment、refund 或其他交易
  mutation。這些操作仍由 execution policy、grant 與 business operation key 管理。
- `Conversation.CustomerReplyRequested` 與每次
  `Conversation.DeliveryAttemptRecorded` outbox event 分離。
  `queue_customer_reply` 亦必須收到與 Case/output 相符的 session-grant/thread binding，
  在追加 intent 前重新讀取目前 grant 並確認 reply lease；只有 Case 或記憶體 resolver
  的舊呼叫端會被拒絕。
  `services.conversations.delivery.submit_customer_reply` 保存 provider message、版本、
  retry key、payload hash、發生/接收時間與 correlation；`UNKNOWN` 僅記錄待查收據，
  不重送交易或推測 read。
- 每一次送出／補送前，delivery boundary 以 `PostgresIdentityLinkReader` 重新讀取
  session grant（包含有效 link revision、purpose/resource、active channel/voice session），
  並以既有 thread advisory transaction lock 比對目前 reply lease 的 owner/epoch。失敗時 provider callback 不執行；
  delivery receipt 只描述通知效果，不能重做原交易。

## 投遞重播與中斷復原

外呼前以 tenant 和 attempt UUID 取得交易鎖，確認沒有舊收據或進行中的投遞，
再查 grant 與 lease。提交 `CustomerReplyDispatch` 的
`Conversation.DeliveryAttemptStarted` 後才外呼。此事件以 attempt 為 aggregate，
不代表供應商已接受。若只有 Started，包含程序中斷或外呼逾時，重入只回
`UNKNOWN` 或查核供應商，時間取自啟動紀錄。即使中斷發生在外呼前也不得盲送。
正式收據仍以 attempt 為事件 ID、reply 為 aggregate。寫入收據和查核結果時按
reply 序列化，查核後重播讀取既有結果。只有 Recorded 的舊資料仍可重播。
回復時應先停止投遞並核對尚無結果的 Started，舊版無法辨識這些進行中的嘗試。

## PR #319 退修證據

原候選 `277b31b96e59021c1d60075b8b4a1b126553c7a2` 的
[PR DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50774737852/job/156685897749)
與 [push DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50774730338/job/156685874483)
第 5 步各失敗 4 項，分別通過 1123、1121 項。首錯為
`test_delivery_rechecks_app_role_grant_and_lease_and_replays_attempt` 在
`delivery.py:106` 拋出 `delivery attempt replay conflict`，也阻斷 UNKNOWN 查核及 READ 拒絕測試。
另有錯誤 subject 未遭拒絕。以下保留前輪紀錄，最新候選完整 SHA 與 hosted 結果以 PR #319 同版證據為準。

| 驗收項 | 依據與修正 | 重現與回歸 | 命令與結果 | 限制 |
|---|---|---|---|---|
| delivery_receipt | migration 0005 的 aggregate_id 為 uuid，`_recorded_attempt` 轉為字串並保留 reply、attempt、retry key、correlation 和 hash 比對。`queue_customer_reply` 另核對輸入 subject 與租戶。 | 合併基線 99632c6 加 UUID 測例為 1 failed、5 passed，exit 1。7bffe08 加 durable 單測共 17 passed。9d58cba 補外呼前紀錄及獨立連線重播。 | `python -m pytest -q tests/full_v1/delivery/test_customer_reply_delivery.py tests/full_v1/conversations/test_durable.py` exit 0。PG 測例見 `test_customer_reply_delivery_pg.py`。 | 回呼為合成，真實渠道交 VOICE-E2E-TRAVEL-01。 |
| verified_ingress、event_replay | 沿用 ADR 0007 的 verified receiver 與 canonical projection。 | 9d58cba 回歸驗簽、媒體、衝突、排序與 ACK。 | `python -m pytest -q tests/full_v1/{conversations,delivery}` 530 passed，exit 0。`python -m pytest -q tests/db/full_v1_delivery tests/db/full_v1_conversations` 200 skipped，exit 0。 | 本機缺 ENG02_ADMIN_DATABASE_URL，PG 以同版 hosted job 為準。 |

### 補齊 Antigravity 6b35aaebfb8d 退修案例

- F1b／F2（verified_ingress、event_replay）在 `test_ingress.py` 以同步變造 capture 與 hash 的媒體測例檢查欄位。
  `test_inbound_receipt.py::test_shared_projection_orders_late_voice_and_quarantines_changed_capture`
  經共用 receiver 與正式 projection 寫入 WEB、晚到的 VOICE、WEB，檢查全域 1/2/3、
  session 1/1/2、異 hash 隔離、同 hash 重播、舊 thread revision 拒絕及 quote 不變。
- F3a／F3b（delivery_receipt）在 `test_customer_reply_delivery_pg.py` 加入並發、送出後中斷、
  重新連線與 subject／conversation 分別失配。另以 `test_durable.py` 模擬儲存讀寫，
  執行正式授權、lease、Case 與入隊判定。
- `ef57abd5b2e18ae28446ffac49b565776de02866` 使用 Python 3.12.3、db/requirements.txt。
  合併收集兩組目錄時同名 test_policy_events 等模組衝突，10 collection errors、exit 2。
  依 CI 分開執行 `python3 -m pytest -q tests/full_v1/conversations tests/full_v1/delivery`
  得 539 passed、exit 0，`python3 -m pytest -q tests/db/full_v1_delivery tests/db/full_v1_conversations`
  得 202 skipped、exit 0。正式 PostgreSQL 需查 PR 同一候選的完整 DB job。

## 前輪驗收紀錄

本輪修復基線為被 reopen 的候選
`6b35aaebfb8dce2760baf1f6c2ff1ef6a41dd56e`；delivery replay／media contract 修正 anchor 為
`8dbd70e`，正式 receiver probe 實作 anchor 為 `3befafb780dc24cb94cc35600740e5135bedf6a3`；不偽造
adapter conflict 的修正 anchor 為 `a0fb16e3ce30669898042b712234471bed3fba66`。
以下表格保留舊 finding 與本輪可重跑證據；本機 skip 或舊 CI 均不能當成 hosted PostgreSQL
通過。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `verified_ingress`：先驗證、持久化再 ACK | `services/conversations/ingress.py::{ChannelAdapter,receive_verified_inbound,receive_verified_text_inbound}`、`inbound.py::receive_inbound_message` | legacy text 改以 binding actor 進入 `store_transaction`；TEXT/VOICE synthetic adapter 共用 verify→normalize→account→persist→ACK。`a0fb16e` 的 VOICE 異 payload 經正式 durable inbox conflict/quarantine，而非 adapter 硬回 CONFLICT，故衝突不 ACK 且有可稽核 evidence。 | `/tmp/fv1-channels-ingress-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/full_v1/delivery/test_customer_reply_delivery.py tests/full_v1/delivery/test_verified_ingress.py tests/full_v1/conversations/test_ingress.py tests/full_v1/conversations/test_durable.py`：39 passed、4 warnings、Python 3.12，exit 0。 | adapter 真實簽章／語音 provider 與 hosted PG 未跑；本機未啟動服務。
| `event_replay`：五欄 source key、hash 衝突、重啟與亂序 | `db/repository/outbox_inbox_repository.py::record_inbound_event`、`inbound.py::receive_inbound_message`、`conversation_repository.py::project_inbound_event` | 同 key/hash 回傳原 row；不同 hash append conflict 後 quarantine；canonical projection 重用唯一 capture 的 inbox id/raw hash。正式 receiver probe 覆蓋並發同來源只投影一次、ACK timeout/reconnect 只讀 receipt、故意舊 occurred_at 不覆寫 quote。 | 上列 39 passed 命令；`/tmp/fv1-channels-ingress-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/db/full_v1_delivery/test_customer_reply_delivery_pg.py tests/db/full_v1_delivery/test_verified_ingress.py`：16 skipped、4 warnings、exit 0（缺 `ENG02_ADMIN_DATABASE_URL`）。 | hosted PostgreSQL 尚未實跑；跨 TEXT/VOICE canonical sequence、異 hash 隔離與舊 revision 的正式 DB probe 仍需同 SHA hosted workflow 給出結果。入口從不回寫 quote/proposal。
| `event_replay` 修正註記 | `inbound.py::receive_inbound_message(before_processed)`、`conversation_repository.py::project_inbound_event`、`ingress.py::receive_verified_text_inbound`、`tests/db/full_v1_delivery/test_verified_ingress.py::{test_canonical_receiver_concurrent_replay_projects_once_before_both_acks,test_canonical_receiver_ack_timeout_replays_one_projection_without_changing_quote}` | 上一列為舊 blocker 紀錄；`a8b1f33465a881b36672444454b57bea67384d4e` 已重用唯一 inbox id/raw hash，在 mark PROCESSED 前投影 canonical event/outbox，不再以 event hash 建第二份 inbox。本輪的正式 receiver probes 以 registered app-role thread/session 進入文字入口：兩連線同 source 僅一筆 projection 後才 ACK；ACK timeout 的新連線重播只讀同一 receipt，且故意舊的 `occurred_at` 只留在 immutable event，不改寫 quote snapshot。跨 TEXT/VOICE 的全域 sequence／session channel sequence 仍由已合併 schema probe 覆蓋。 | `/tmp/fv1-channels-ingress-venv/bin/python -B -m pytest -p no:cacheprovider -q tests/full_v1/delivery/test_verified_ingress.py tests/full_v1/conversations/test_ingress.py`：22 passed、4 warnings、Python 3.12、exit 0；`... -q tests/db/full_v1_delivery/test_verified_ingress.py`：8 skipped、4 warnings、exit 0（缺 `ENG02_ADMIN_DATABASE_URL`）；`py_compile`、`git diff --check` exit 0。 | 本 VM 無隔離 PostgreSQL，新增 app-role/RLS receiver 並發／重啟 probe 未執行；需 hosted CI 在同一 candidate SHA 執行。舊 quote/proposal 的業務版本拒絕仍由其 authoritative boundary 驗證；本入口只留下來源 event，從不回寫 quote/proposal。 |
| `delivery_receipt`：response 與 attempt 分離，UNKNOWN 先查 | `durable.py::queue_customer_reply`、`delivery.py::{_recorded_attempt,_reconciled_attempt,submit_customer_reply}` | outbox `(tenant_id,id)` 先決定 attempt replay；同 attempt 換 reply/body 在 provider 前拒絕。已 reconciliation 的 UNKNOWN 重入（即使未給 lookup callback）直接讀 reconciliation。queue 正向 path 寫 `CustomerReplyRequested`，subject/conversation 不符拒絕。 | `/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/worktrees/auto/codex2-fv1-channels-text-dev-6/.venv/bin/python -m pytest -q tests/full_v1/delivery/test_customer_reply_delivery.py tests/full_v1/delivery/test_verified_ingress.py tests/full_v1/conversations/test_ingress.py`：28 passed、4 warnings、exit 0；`... -q tests/db/full_v1_delivery/test_customer_reply_delivery_pg.py`：8 skipped、4 warnings、exit 0（缺 `ENG02_ADMIN_DATABASE_URL`）。DB probes 包含 replay conflict、UNKNOWN reconciliation、REVOKED／expired grant、合法 enqueue 及 subject mismatch。 | 本 VM 無隔離 PostgreSQL，8 個 DB case 未執行；hosted 同 SHA 必跑。provider callback 為合成 callback，真實渠道及 production acceptance 交 `VOICE-E2E-TRAVEL-01`。
| F1b／F3a／F3b reopen 修正單元 | `conversation_repository.py::project_inbound_event`、`ingress.py::_validate_normalized_inbound`、`delivery.py::{_recorded_attempt,_validate_receipt,_reconciled_attempt,submit_customer_reply}`、`durable.py::queue_customer_reply` | canonical projection 僅接受 `INBOUND_MESSAGE`／`TRANSCRIPT`；media reference 除逐欄綁定 raw capture 外，要求非空 `content_ref`／`purpose`、小寫 64 位 SHA-256 與允許 retention；UNKNOWN durable receipt 不再重送，replay conflict 在 submit 前拒絕；queue 先由 `commit_ai_reply` 鎖 thread 再鎖 Case，且比對 subject/conversation。 | 上列 28 passed、8 skipped 的命令；`python3 -m py_compile services/conversations/{delivery,ingress}.py ...` 與 `git diff --check` exit 0。 | F1a legacy text PG fixture保留明確 inbox-only 相容路徑；正式 app-role/session receiver 已有新增 PG probe，但本機不能跑。真實 provider／voice integration 仍交 `VOICE-E2E-TRAVEL-01`；本輪不可聲稱 hosted pass。 |

本文件只記錄共用 ingress 邊界與可重跑的程式依據；不將歷史報告、mock 或 HTTP ACK
宣稱為真實供應商交付或正式交易完成。
