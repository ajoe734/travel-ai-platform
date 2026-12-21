# ADR 0007　Canonical inbound conversation projection

日期：2026-12-21。狀態：已接受的補充設計，待 `FV1-CHANNELS-INGRESS` 實作與驗收。

## 背景

文字與語音入口已可把已驗證的來源封套交給共用 durable inbox。另一方面，
[`conversation_repository.append_event`](../../db/repository/conversation_repository.py)
對含 `source_event_id` 的 event 會再次呼叫 `record_inbound_event`，但傳入的
payload 是合成的 `{event_id}`，hash 也是 event 的 `content_hash`。這和
[`receive_inbound_message`](../../services/conversations/inbound.py) 保存的可信
`{source, receipt}` capture 不是同一份資料。

因此若入口先寫 inbox、再由 `append_event` 追加 canonical event，同一
provider source key 會落入 `CONFLICT`。直接略過 inbox 或把舊 hash 改成 event
hash 也不可接受：前者失去去重／隔離證據，後者改變來源證據的身分。這是
`FV1-CHANNELS-INGRESS` 的 `event_replay` 驗收未能完成的 shared-writer blocker，
不是外部渠道能力或產品授權尚未決定。

## 決策

1. **一份來源 capture。** 已驗證來源事件的 inbox unique key 和 canonical
   `raw_hash` 只由 adapter 正規化後的 `{source, receipt}` 決定。文字與語音同樣
   使用此規則；不得以 `ConversationEvent` ID、解析後內容或任意合成 payload
   產生第二筆 inbox。
2. **一個原子 projection 邊界。** 新的 inbox capture 必須在同一個 tenant
   transaction 內投影為一筆 canonical `conversation_event`、正確的 thread／session
   sequence 與描述它的 outbox event。來源 ACK 只能在該 transaction commit 後發生。
   同 hash 重送只讀取或復原既有投影，不另增 event／sequence／outbox；異 hash
   仍走 inbox conflict quarantine，且不得 ACK 為成功。
3. **排序不授權覆寫。** `occurred_at` 是來源時間，不能取代耐久 receipt 的
   `received_at` 或用來回寫較新的商業投影。亂序、過期或舊 quote／proposal
   revision 必須保留可追溯的拒絕或 verification 結果；它們不得覆寫已接受的較新
   revision。`UNKNOWN` 仍先查既有 receipt／投影，不直接重送或推定失敗。
4. **repository 是單一 writer。** `conversation_repository` 新增或調整的 projection
   API 要接收既有 inbox receipt／capture，而不是自行重錄來源。服務入口只負責
   已驗證的 adapter mapping、tenant transaction 與 commit 後 ACK；不得在另一入口
   複製 inbox／event／outbox 的組合寫入。

## 範圍與交接

此決定授權把 `db/repository/conversation_repository.py` 納入
`FV1-CHANNELS-INGRESS` 的 **單一寫入範圍**，只為實作上述 repository projection
boundary。既有 `db/repository/outbox_inbox_repository.py` 與 ingress 測試已在該卡
範圍內；兩者應同一候選交付。為避免 scope 漂移，本卡明確不包含：

- 修改 `0014`／`0015` migration、RLS policy 或資料表結構；既有 `inbox_event`、
  `conversation_event`、unique key 與 outbox 已足以表達此邊界。如實作證明 schema
  不足，另開有 migration 專屬 scope 的 task，不能隱含擴張。
- 新增 provider、webhook server、真實語音／文字供應商 I/O 或部署；真實整合仍由
  `VOICE-E2E-TRAVEL-01` 承接。
- 將 adapter 驗證、grant／reply owner 檢查或交易執行降級；它們仍分別遵守
  `FV1-AUTH-LINK`、`FV1-EXECUTION-LEASE` 和既有 delivery 契約。

Supervisor 應把上述單一檔案加入父卡 `write_scopes` 後，解除其 scope blocker。
父卡的下一個實作單元是：以既有 inbox receipt 寫 canonical projection，補同一
正式 PostgreSQL schema 的文字＋語音重送、ACK timeout／重啟、跨 session
`channel_sequence`、亂序與舊 revision 不覆蓋較新 quote／proposal 回歸。不得因
本 ADR 把文件或記憶體測試當作 `event_replay` 的完成證據。

## 驗收與相容

驗收對應 `FV1-CHANNELS-INGRESS` 的 `verified_ingress` 與 `event_replay`，以及
SA FR-02、FR-03、FR-10、FR-11、FR-25。正式 PostgreSQL 測試需以 app-role／RLS
執行，覆蓋同 key＋同 hash、同 key＋異 hash、並行重送、commit 前 ACK 禁止與
重啟後重播。文件、單元 mock 或 raw capture 以外的 synthetic hash 不能取代該證據。

既有由 `append_event` 產生的非 ingress event 不變；本 ADR 只限制帶
`source_event_id` 的來源事件。回復方式是停止新的 ingress 呼叫端並保留所有既有
inbox、conflict、conversation event 與 outbox 證據；不可透過刪除或改寫 durable
紀錄回復。
