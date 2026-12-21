# FV1-CHANNELS-INGRESS planning unblock decision

任務：`FV1-CHANNELS-INGRESS-UNBLOCK-PLANNING-DECISION`
父任務：`FV1-CHANNELS-INGRESS`
日期：2026-12-21
狀態：已路由；待 Supervisor 更新父卡單一 writer scope。

## 阻塞定位

父卡目前的 `write_scopes` 不含 `db/repository/conversation_repository.py`。
但 `append_event` 對有 `source_event_id` 的 event 自行以 `{event_id}`／
`content_hash` 重寫 inbox，而共用 ingress 已由 `receive_inbound_message` 寫入
可信 `{source, receipt}`／canonical `raw_hash`。兩條路徑使用相同 provider source
key 時必然衝突，故不能靠 entrypoint 層的 workaround 完成 canonical projection。

這是已定位的 shared repository ownership 缺口，不是缺少商業同意、外部帳號或
provider 功能。來源依據與採納的契約在
[ADR 0007](../../../docs/adr/0007-canonical-inbound-conversation-projection.md)。

## 決策與 scope cut

- 一個來源事件只保存一份 inbox capture／raw hash；canonical `ConversationEvent`、
  sequence 與 outbox 必須重用該 receipt，在同一 tenant transaction 投影。
- 授權父卡取得 `db/repository/conversation_repository.py` 的單一 writer scope，僅實作
  此 projection boundary；不與其他 task 平行寫入此檔。
- 不改 migration、RLS schema、外部渠道或部署。若現有 schema 無法滿足，另立 migration
  task；不得把 schema 改動藏入父卡。

## 父任務的明確下一步

Supervisor 將上述檔案加到 `FV1-CHANNELS-INGRESS.write_scopes`，解除
`F2 event_replay` 的 scope blocker。原 owner 接著在同一候選完成 repository projection，
並以正式 PostgreSQL app-role/RLS 測試驗證：文字＋語音共用 receipt、同 hash replay、
異 hash quarantine、ACK timeout／重啟、跨 session sequence，及亂序／舊 revision
不覆蓋新 quote 或 proposal。完成前不可再 handoff `event_replay`。

## 本 task 的驗證紀錄

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 決策結果 | 命令、退出碼與證據位置 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| 父卡 F2 scope blocker | `db/repository/conversation_repository.py::append_event`；`services/conversations/inbound.py::receive_inbound_message`；`db/repository/outbox_inbox_repository.py::record_inbound_event` | 靜態比對顯示前者以 `{event_id}`／event `content_hash` 重錄、後者以 authenticated `{source, receipt}`／canonical `raw_hash` 寫同一 inbox key；決定禁止第二次寫入並改為 receipt-reusing projection | 本 task 的 `rg`／`sed` 檢視；ADR 0007、`docs/project/current-decisions.md` 與本 artifact | 未修改產品碼；PG replay 回歸由父卡在獲得 scope 後執行 |
| canonical planning decision | ADR 0007；`docs/project/current-decisions.md` | 未記錄的 scope 問題 → 已定義單一 writer、transaction、ACK、replay／revision 與不含 migration 的範圍 | `python3 scripts/validate_repository.py` 與 link/reference 檢查將在 commit 前執行 | 本 task 不執行真實 provider 或 PostgreSQL；它們不是文件決策可替代的驗收 |

本 artifact 不宣稱父卡的 `verified_ingress`、`event_replay` 或 `delivery_receipt` 已完成；
它只保留本 unblock decision 的定位、邊界與可執行交接。
