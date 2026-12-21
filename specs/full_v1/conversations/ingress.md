# Full V1 共用 Channel Ingress

本契約實作 UCV-06，並沿用 `inbox_event`、`inbox_event_conflict` 與
`conversation_event` 的既有 schema；它不建立另一套文字或語音 inbox。正式入口是
`services.conversations.inbound.receive_inbound_message`。文字 transport 的可信外層是
`services.conversations.ingress.receive_verified_text_inbound`；語音 adapter 在取得相同
的可信帳號、環境及來源事件後，必須以同一個 durable receiver 提交，不得自行以記憶體
去重或直接建立交易。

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

- canonical thread sequence 和 session channel sequence 由既有 conversation projection 維護；
  `occurred_at` 的亂序來源不能回寫或覆蓋後來的 quote/proposal revision。
- channel adapter 只映射/驗證/持久化/ACK，不能呼叫 booking、payment、refund 或其他交易
  mutation。這些操作仍由 execution policy、grant 與 business operation key 管理。
- reply event 與每次 DELIVERY attempt 是不同的 conversation event。delivery receipt 必須帶
  provider message/reference、attempt、source event、payload hash、發生/接收時間與 correlation。
  `UNKNOWN` 進 reconciliation；`READ` 只在 provider 有證據時記錄，不能由 ACCEPTED 或
  DELIVERED 推測。
- 發送及補送前，delivery service 重新讀取 grant、reply owner/epoch、工作版本和授權；
  delivery receipt 只描述通知效果，不能重做原交易。

## 驗收與目前證據

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `verified_ingress`：先驗證、持久化再 ACK | `services/conversations/ingress.py::receive_verified_text_inbound`、`services/conversations/inbound.py::receive_inbound_message` | `FV1-CHANNELS-INGRESS-DEV-2` 的投影衝突/ACK timeout 回歸已合入目前基線；同 capture replay 只 ACK durable duplicate，變更 capture quarantine | `python3 -m py_compile services/conversations/inbound.py services/conversations/ingress.py db/repository/outbox_inbox_repository.py`，Python 3.12.3，exit 0（本候選前基線 `f8e4962b6d3b697ebe5066bcfba9282c88c42a6c`）；單元實例：`tests/full_v1/delivery/test_verified_ingress.py` | 本 VM 沒有 pytest；未執行 provider、真實簽章或 hosted PG。
| `event_replay`：五欄 source key、hash 衝突、重啟與亂序 | `db/repository/outbox_inbox_repository.py::record_inbound_event`、`inbound.py`；migration 0005 unique/RLS/immutable trigger | 同 key/hash 回傳原 row；不同 hash append conflict 後 quarantine，不覆寫較新投影 | `python3 scripts/validate_repository.py`，Python 3.12.3，exit 0；DB 正式路徑案例：`tests/db/full_v1_conversations/test_inbound_receipt.py` | 本 VM 無 pytest/psycopg 與隔離 PostgreSQL；並發、重啟和鎖等待待同 SHA hosted DB CI。
| `delivery_receipt`：response 與 attempt 分離，UNKNOWN 先查 | `services/conversations/text.py::apply_text_delivery_receipt`、`services/delivery/receipt_replay.py` | delivery replay 維持已送達不倒退；UNKNOWN 不自動 resend，READ 須匹配 DELIVERED external ref | `git diff --check`，exit 0；非 DB/DB 案例：`tests/full_v1/conversations/test_text_delivery_mapping.py`、`tests/db/full_v1_delivery/` | 本卡未送出真實通知；真實渠道 receipt、voice adapter 與 production acceptance 交 `VOICE-E2E-TRAVEL-01`/hosted workflow。

本文件只記錄共用 ingress 邊界與可重跑的程式依據；不將歷史報告、mock 或 HTTP ACK
宣稱為真實供應商交付或正式交易完成。
