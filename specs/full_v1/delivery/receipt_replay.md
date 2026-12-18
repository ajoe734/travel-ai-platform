# FV1-DELIVERY-DEV-2 通知回執持久化重播

基線為 dev `e7ae2a8`（含 `3dab663a`）。原卡 FV1-DELIVERY 保留原交付與外部驗收，本卡未修改原卡、
`services/fulfillment/service.py` 或其候選。沿用 `notification_state.py` 判定，不新增狀態機。

## 入口與資料來源

`services/delivery/receipt_replay.py::replay_notification(conn, tenant_id, notification_id)`，
須在呼叫端 `db.tenant_transaction` 內執行（RLS 限定租戶），全程唯讀，不發送、不寫表。

| 來源 | 內容 |
| --- | --- |
| `outbox_event` | `aggregate_type=notification`、`aggregate_id=notification_id`，依持久 `sequence`（須自 1 連續）。`schema_version=v1`；`RESULT` payload 含 transaction_id、voucher_ref、required；`DISPATCH` 含 attempt_id、task_id 與預期回執來源 connector_account_id、environment、producer（缺漏或不合法即 ValueError）。其他類型、跳號即 ValueError。 |
| `execution_attempt` / `execution_task` | 每個 DISPATCH 的 attempt_id 須是同租戶、其 task `request_snapshot.notification_id` 等於本通知、同 task_id、`execution_task.kind=ACTION`、任務與嘗試的 `request_hash` 相等、`attempt_kind=DISPATCH`、operation=`notification.send` 的已落盤嘗試，否則 ValueError；反向亦核對：此通知所有已落盤 DISPATCH 嘗試都須有 outbox DISPATCH，缺口即 ValueError（保留查核，不得建議補送）。 |
| `inbox_event` | 渠道驗證後由 `record_inbound_event` 落盤；`raw_payload` 為 `{schema: notification.receipt.v1, notification_id, attempt_id, receipt_kind}`，receipt_kind ∈ UNKNOWN／ACCEPTED／FAILED／DELIVERED／READ。inbox id 作為 receipt_id。`connector_account_id`、`environment`、`producer` 須與該次 DISPATCH 預期來源逐項相同（SD-C-05），NULL 或任一不符即列入 unlinked。 |

租戶只取自資料列與呼叫端交易；payload 自報的 `tenant_id` 若不同即視為未關聯，outbox payload 內的 tenant_id 被忽略。

## 判定

- 已關聯回執與 outbox 事件交給 `project_notification`。回執無領域 sequence：
  UNKNOWN／ACCEPTED／FAILED 排在所屬 DISPATCH 之後（讓補送須先有確定失敗），
  DELIVERED／READ 排在最後，故晚到證據不倒退、不被後續補送拒絕。
- 未關聯（嘗試未知、通知不符、自報他租戶、種類不合法）：留在 inbox，列入 `ReplayResult.unlinked`，
  不更新任何通知。`QUARANTINED`（同識別不同內容）不參與判定，列入 `quarantined`；
  因此原回執被隔離後結果回到只剩其他證據（無則 UNKNOWN，保留查核）。
- 相同回執重複由 inbox 去重為單筆；重播不建立 task／attempt／outbox／inbox 或訂單等價資料。
- 只有 `DELIVERED` 滿足必要通知；ACCEPTED、READ 不滿足。

## 既有結構缺口／原卡須接回

`execution_task` 沒有 notification_id 欄位，歸屬只靠 `request_snapshot.notification_id`；目前
`services/fulfillment/service.py::_notification_task` 建立 task 只寫 order_id／channel，**沒有 notification_id**，
且尚未寫 RESULT／DISPATCH outbox。原卡接回時 send_notification 必須：
1. task `request_snapshot` 寫入 `notification_id`（與 outbox aggregate_id 相同）；
2. 發送前同交易寫 RESULT（voucher_ref 為不可變版本）與每次嘗試的 DISPATCH，DISPATCH 載明
   `attempt_id`、`task_id`、預期 `connector_account_id`／`environment`／`producer`；
3. 要求渠道回執帶 attempt_id，並以同一帳號、環境、producer 驗簽後落 inbox。
未做此關聯的歷史回執只能保留為未關聯，不猜測。

## 原卡須接回

於 `send_notification` 移除 `delivered = notifier()`、布林 DONE／FAILED 與 `delivered_or_accepted`
舊判定，改用 `replay_notification`／`project_notification`，同步正式呼叫端與
`tests/db/test_fulfillment_workflow.py`。本卡不修改其他寫入者。

## 退修紀錄（Codex 審查 `684bd37` → 本修訂）

舊候選 `684bd37cf98b32acc9672d7a2af054d2a8cf4ad6`；新候選見 handoff（本檔隨之提交）。

| # | 缺陷 | 修正 | 回歸 |
| --- | --- | --- | --- |
| 1 | 測試傳 `acct-1`／`TEST`，違反 0005 的 uuid 與 PRODUCTION/SANDBOX/MOCK | `_receipt` 改用穩定合成 UUID `CONNECTOR_ACCOUNT` 與 `MOCK` | 全部 PG 專項 |
| 2 | 只排除 QUARANTINED；DEAD_LETTER 被當證據、`receipt_kind=[]` 觸發 TypeError | 僅 `RECEIVED`／`PROCESSED` 可採信，其餘（DEAD_LETTER）列入 `unlinked` 待查；先驗 `isinstance(kind, str)` 與 tenant 自報型別；無效回執不阻斷合法證據 | `test_only_trusted_status_and_valid_types_count_and_do_not_block` |
| 3 | outbox payload 的 `**body` 可覆寫 `event_type` | 保留欄位置於 body 之後；payload 自報衝突的 `event_type`／`notification_id` 即 ValueError | `test_outbox_payload_cannot_override_event_type` |
| 4 | 只核對 operation 與 task/attempt，同租戶 B 可引用 A 的嘗試 | 讀 `execution_task.request_snapshot.notification_id`，不等於本通知（或缺漏）即 ValueError 保留待查；同一 attempt 重複於同通知亦拒絕 | `test_same_tenant_dispatch_referencing_other_notification_attempt_is_held` |

## 第二輪退修（Codex 審查 `11ed094`）

| # | 重現 | 修正 | 回歸 |
| --- | --- | --- | --- |
| 1 | 模擬連線：DISPATCH 指定帳號 A／PRODUCTION／producer A，inbox 改為帳號 B／MOCK／producer B，兩次皆 DELIVERED | `_expected_source` 自 DISPATCH 取預期來源，inbox `connector_account_id`／`environment`／`producer` 逐項比對，NULL、缺失、不符留 unlinked；DISPATCH 缺來源則 ValueError | `test_receipt_source_must_match_expected_attempt_source_field_by_field`（正向＋帳號／環境×2／producer／全錯）、`test_null_receipt_source_and_missing_expected_source` |
| 2 | 只寫 RESULT＋已落盤 attempt＋回執、無 DISPATCH outbox，得 unlinked=1 卻 PENDING/SEND_NOTIFICATION | 以 `request_snapshot.notification_id` 反查所有已落盤 DISPATCH 嘗試，任一缺 outbox DISPATCH 即 ValueError，不產生可補送狀態 | `test_persisted_attempt_without_dispatch_outbox_is_not_resendable`（首次與後續嘗試遺漏）、`test_notification_never_sent_still_pending_send`（確實未發送對照） |

重現與修正後以模擬連線驗證（僅 Python）：來源一致→DELIVERED；帳號／環境／producer 皆異→UNKNOWN 且 unlinked=1；缺 DISPATCH outbox→ValueError。

## 第三輪退修（Codex 審查 `d1a9628`）

定位：反查已落盤嘗試與 inbox 篩選以 SQL `->>` 文字等值比對 UUID，而正向路徑用 `_uuid` 正規化；大小寫不同即漏列。修正邊界：只改 `receipt_replay.py` 的兩處查詢，不動 `notification_state.py`、migration 或 repository。

| # | 重現 | 修正 | 回歸 |
| --- | --- | --- | --- |
| 1 | `request_snapshot.notification_id` 為大寫、缺 DISPATCH outbox，反查漏列，得 PENDING/SEND_NOTIFICATION | 反查改取 tenant 內 `notification.send` 的 DISPATCH 嘗試與快照文字，於 Python 以 `_uuid` 比對歸屬；缺口 ValueError | `test_uppercase_snapshot_missing_dispatch_is_held_not_resendable`（小寫／大寫對照、補齊後大寫被接受）、`test_uppercase_snapshot_later_attempt_missing_dispatch_is_held` |
| 2 | 回執 `notification_id`／`attempt_id` 同時大寫，DELIVERED 變 UNKNOWN | inbox 僅以租戶與 schema 篩選，於 Python 以 `_uuid` 正規化後篩選；不在 SQL cast，畸形 ID 不致整體失敗 | `test_uppercase_receipt_ids_still_deliver_and_malformed_ids_do_not_break`（大寫、畸形 attempt／notification／雙畸形） |

取捨：改為 Python 篩選後，單次重播會讀取該租戶符合條件的嘗試與同 schema 回執；以正確性優先，量大時再加正規化欄位或索引（另案）。

## 驗證紀錄

| 項目 | 命令 | 結果 |
| --- | --- | --- |
| 語法 | `python3 -m py_compile` 兩個 .py | 通過 |
| 模擬連線（僅 Python 判定，非資料庫） | 本機一次性腳本 | DEAD_LETTER/DELIVERED→UNKNOWN；`receipt_kind=[]`→無 TypeError 且列入 unlinked；合法 RECEIVED/DELIVERED→DELIVERED；snapshot 錯接→ValueError；payload event_type 覆寫→ValueError |
| 模擬連線（第二輪，僅 Python） | 本機一次性腳本 | 見上段，符合預期 |
| 通知單測 | `python3 -m pytest tests/full_v1/delivery -q` | 本機 VM 無 pytest（No module named pytest），**未執行** |
| 倉庫檢查 | `python3 scripts/validate_repository.py` | 通過 |
| 隔離 PostgreSQL 測試 `tests/db/full_v1_delivery/test_receipt_replay.py`（14 項） | 本機 VM 無 psycopg／PostgreSQL | **未執行**；交由同版 CI `pytest tests/db` |
| 真實供應商、上線 | — | 未執行 |

第三輪驗證：`py_compile` 兩個 .py、`git diff --check`、`python3 -B scripts/validate_repository.py` 皆通過；本 VM 無 pytest／psycopg，新增 3 項及既有 PG 測試**未執行**，交由同版 CI `pytest tests/db`；未做模擬連線重現。真實供應商、上線未執行。

## FV1-DELIVERY-DEV-8 派送綁定修訂

基線 dev `35e1c4cc601228feb411f40ae4b959982637e752` 含 #131（`216347d` 的派送政策）及 #151（`542c5de` 的訂單 UUID）。本次只收緊
`_verify_dispatch_attempts` 正向查詢，與 `notification_events.append_notification_dispatch` 的任務種類及請求雜湊核對一致。
依 migration 0002，`GROUP` 可作彙總任務，不能證明通知已派送。任一綁定不符即在讀取回執前拋出
`ValueError`，保留原始紀錄供查核，不回傳送達判定或補送建議。反查仍包含種類或雜湊不符的嘗試，
避免缺少 outbox 時誤認尚未發送。UUID 正規化、租戶及來源比對不變。
原卡 FV1-DELIVERY 仍須在上述 `send_notification` 接回並另驗正式 Work 完成條件與外部交付。

### 修復與驗證證據

測試檔為 `tests/db/full_v1_delivery/test_replay_attempt_binding.py`。僅合成渠道資料，沿用正式 repository、RLS 與重播入口。
[舊版 PostgreSQL 16](https://github.com/ajoe734/travel-ai-platform/actions/runs/50156382479/job/154667331570)
為只加測試的 `12ba9b607fdb49c2cf60ae56dbdcd1251f51e840`，`pytest tests/db -v` 退出 1，461 通過、4 失敗、0 略過。

| 觸發情境 | 舊版實測 | 修正版驗收依據 |
| --- | --- | --- |
| 同任務雜湊不同 | DELIVERED 被採信，FAILED 產生 RESEND_NOTIFICATION 及目標 | `test_reject_invalid_dispatch` 的 hash 兩例均須拒絕，資料筆數不變 |
| GROUP 且雜湊相符 | 同樣誤認送達或產生補送目標 | 同測試 group 兩例均須拒絕，資料筆數不變 |
| 上述兩者缺 DISPATCH 事件 | 兩例均保留查核 | `test_missing_dispatch_still_requires_reconciliation` 維持拒絕 |
| 相符 ACTION、大寫 UUID、亂序與重連 | 送達且無補送，筆數不變 | `test_matching_dispatch_after_reconnect` 重連前後結果一致 |

本修訂本機執行 `python3 -m pytest -q tests/full_v1/delivery` 65 通過，
`python3 -m pytest -q tests/db/full_v1_delivery` 因未設定隔離 DB 連線而 73 略過，
`python3 scripts/validate_repository.py` 通過，三者退出碼均為 0。
修正版完整 SHA、同版 hosted DB 逐項結果與 CI 連結記於本卡 PR 及 handoff，交 Antigravity2 獨審。
未發送真實通知、未驗正式 Work 完成或上線。

## FV1-DELIVERY-DEV-9 派送環境型別

基線 dev `a3215d6f3c7ad612d86564442c2e8c22fba763ef`（含 `d725b003`）。
`services/delivery/receipt_replay.py::_expected_source` 先確認 DISPATCH 的
`environment` 是字串，再比對 `PRODUCTION`、`SANDBOX`、`MOCK`。缺欄、非字串或不在允許清單時，
`replay_notification` 在讀取回執前拋出 `ValueError("dispatch lacks expected receipt source")`，
不認列送達、不產生補送決定、不寫入。合法派送與 inbox 來源不符時仍依原規則列入 unlinked。
原卡 FV1-DELIVERY 於上述 `send_notification` 接回，另驗 Work 與外部交付。

### 修復與驗證證據

[只加測試的 PostgreSQL 16 實跑](https://github.com/ajoe734/travel-ai-platform/actions/runs/50167080318/job/154705031027)
（`fc395995fad308ba90c084e2ec2a3c334d720f0b`）執行 `pytest tests/db -v` 退出 1，511 通過、2 失敗、0 略過。
`tests/db/full_v1_delivery/test_dispatch_source_types.py` 沿用正式任務、嘗試與合成渠道資料。

| 觸發情境 | 舊版實測 | 修正版驗收 |
| --- | --- | --- |
| 帳號與 producer 合法，環境為陣列或物件 | 第 84 行查集合時分別拋出 list、dict 的 TypeError | 兩例均須拋出上述 ValueError，其他通知仍能送達 |
| 缺欄、null、空字串、未知字串、布林或數字 | 6 例均拒絕 | 維持相同例外，八表筆數、任務與嘗試 ID、operation 及 business_key 不變 |
| 三種合法環境 | 3 例均通過 | 無回執時 UNKNOWN 並 RECONCILE，來源相符的 DELIVERED 滿足必要通知，皆無補送目標 |

修正版本機 `python3 -m pytest -q tests/full_v1/delivery` 65 通過，
`python3 -m pytest -q tests/db/full_v1_delivery` 因未設隔離連線 84 略過，
`python3 scripts/validate_repository.py` 與 `git diff --check` 通過，均退出 0。
同版完整 SHA、隔離 PostgreSQL 及派送歸屬回歸結果見本卡 PR 與 handoff，交 Antigravity2 獨審。
未執行真實通知、母卡整合驗收或上線。

## FV1-DELIVERY-DEV-10 通知識別的 JSON 型別

基線 dev `6909ac623ef14dbc2cfeb04ad14ac0a734d963e2`，含 `1b813f565c630d6da585588123ea27dad748fb9d`。
`services/delivery/receipt_replay.py::_uuid` 只正規化 UUID 字串與原生 `uuid.UUID`。
依 migration 0002、0005，任務快照、outbox payload 與 inbox raw_payload 為 jsonb，
其中識別須為字串。資料列上的嘗試、帳號與 inbox 主鍵為 uuid，回執 ID 以字串輸出。
`notification_events.py` 的派送寫入與重播共用快照識別檢查，政策與提醒寫入亦沿用同一解析函式。

`_verify_dispatch_attempts` 正向查詢以 `->` 保留 JSON 型別。反向查漏仍用 `->>`，
使缺少 DISPATCH 且快照為同值整數的歷史嘗試仍觸發查核，不能據此認列派送或送達。
回執的通知或嘗試至少有一個合法識別可歸屬時，另一欄型別錯誤仍列入 unlinked。
兩者都無法歸屬時只保留原 inbox 記錄。原卡 FV1-DELIVERY 仍須在上述
`services/fulfillment/service.py::send_notification` 接回，另驗 Work 完成條件與外部渠道。

### 修復與驗證證據

`tests/db/full_v1_delivery/test_receipt_uuid_types.py` 固定合成 UUID
`12345678-1234-4234-8234-123456789012`，對照 JSON 整數 `12345678123442348234123456789012`。
沿用 `test_receipt_replay` 的正式 repository、RLS 與重播入口，僅固定測試資料的 UUID。
[只加測試的 PostgreSQL 16 結果](https://github.com/ajoe734/travel-ai-platform/actions/runs/50170779891/job/154717918774)
對應 `377af1ab0fd90bc9263742efb2c81ef0cedc7825`，`pytest tests/db -v` 退出 1，518 通過、8 失敗、0 略過。

| 情境與位置 | 舊版實測 | 修正版驗收 |
| --- | --- | --- |
| replay_notification 的 inbox 通知或嘗試為同值整數 | 兩例均為 DELIVERED、requirement_met=True | UNKNOWN、RECONCILE，異常 ID 留在 unlinked，無採信回執 |
| _outbox_events、_verify_dispatch_attempts、_expected_source 的通知、任務、嘗試或帳號為整數 | 四例均未拋錯 | 逐欄拒絕，八表筆數不變 |
| 任務快照為整數 | 有 DISPATCH 時誤通過，缺 DISPATCH 時已拒絕 | 前者拒絕歸屬，後者保留缺口查核 |
| 入口參數為整數 | 未拋錯 | 查詢前拒絕 |
| 自報其他數值租戶、合法字串與原生 UUID、重連 | 租戶不符已拒絕，後續合法送達可重播 | 只採信合法回執，保留異常 ID，重連重播結果與八表筆數相同，既有大小寫回歸維持通過 |

實作 `8261f9cbd00cd9b42df2773d9224e28695fcf08d` 本機執行
`python3 -m pytest -q tests/full_v1/delivery` 65 通過，
`python3 -m pytest -q tests/db/full_v1_delivery --disable-warnings` 因未設定隔離連線 94 略過，
`python3 scripts/validate_repository.py` 與 `git diff --check 6909ac6` 通過，均退出 0。
同版候選完整 SHA、hosted PostgreSQL 結果與連結記於本卡 PR 及 handoff。
未執行真實通知、正式交易、部署或母卡外部驗收。

## FV1-DELIVERY-DEV-12 任務快照與回執來源

基線 dev `09de725016bfbab72ea91d2d9193ff8087194cd4`，含 #183 的 producer 精確比對。
接回 FV1-DELIVERY 的 `services/fulfillment/service.py::send_notification` 時，依
[派送寫入契約](notification_events.md) 建立正式任務並使用同一個 `replay_notification`。
母卡仍負責正式 Work 完成條件與外部驗收。

`_verify_dispatch_attempts` 在原租戶、任務、嘗試及雜湊查詢內讀取 migration 0002 的
`request_snapshot` 物件。以 JSON 型別驗證 notification_id，另取移除此鍵後的欄位。

- 僅含 notification_id 時沿用歷史契約，DISPATCH 仍須提供完整合法來源。
- 快照含其他欄位時，依 `append_notification_dispatch` 的正式契約要求完整三欄。
  缺任何一欄、null 或非法值都交由 `_expected_source` 拒絕。不可用事件或回執填補。
- 快照及 DISPATCH 的 connector_account_id 以 UUID 等價比對，environment 限既有三種值，
  producer 僅以 strip 判空，完整原文須相同。矛盾時在讀 inbox 前拋出 ValueError，
  留待查核，不產生送達、完成或補送判定。兩者相符但 inbox 來源不符仍列 unlinked。

### 修復與驗證證據

`tests/db/full_v1_delivery/test_dispatch_snapshot_source.py` 使用
`test_receipt_replay._notification` 寫入快照與相同請求雜湊的嘗試，以正式 outbox
repository 還原矛盾事件。回執為合成資料，FAILED 對照另寫入有效渠道與同意。

隔離 PostgreSQL 16 由 hosted workflow 執行 `pytest tests/db -v`，兩次皆無略過。

- [只加測試](https://github.com/ajoe734/travel-ai-platform/actions/runs/50211976766/job/154858471090)
  `18bab2c99c2646e664987ed88e511bca58b40ad3` 退出 1，11 失敗、671 通過。
- [修正版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50212211662/job/154859247853)
  `92449c3e766735c857b75abda216ba5c57a717b8` 退出 0，683 通過，含通知 118 項。

| 情境 | 舊版 | 修正版 |
| --- | --- | --- |
| test_conflicting_dispatch，帳號、環境、producer 或僅首尾空白不同，回執吻合 DISPATCH | 4 例 DELIVERED 且 requirement_met=True，4 例 FAILED 建議 RESEND_NOTIFICATION | 8 例重連後在唯讀交易重播兩次皆拒絕，八表筆數不變 |
| test_partial_source_is_not_legacy | 逐欄缺漏 3 例未拋錯 | 3 例及新增的含 RESULT 但缺全部來源 1 例皆拒絕 |
| test_matching_source_after_reconnect，完整快照與僅識別的歷史快照 | 兩例皆通過 | UUID 大小寫等價，producer 原文相同。跨租戶送達未採信，READ 與 UNKNOWN 不達標，DELIVERED 後晚到 ACCEPTED 不倒退。重連唯讀重播兩次結果相同，無補送目標，八表筆數不變 |

修正版本機 `python3 -m pytest tests/full_v1/delivery -q` 65 通過，
`python3 -m pytest tests --ignore=tests/db -q` 2,218 通過，
`python3 -m pytest tests/db/full_v1_delivery -q --disable-warnings` 因未設隔離連線 118 略過，皆退出 0。
交審版僅再更新本契約，`python3 scripts/validate_repository.py` 與 `git diff --check 09de725` 退出 0。
最終候選與同版 CI 見本卡 PR 及 handoff。未向外部渠道發送、未部署或代驗母卡。

## FV1-DELIVERY-DEV-13 原交易與憑證快照

基線 dev `8426145662a98083483243e439989342235811b1`。依 migration 0002、0005，
`_verify_dispatch_attempts` 沿用同租戶、ACTION、DISPATCH、相符 request_hash 與
notification_id 的查詢。每次派送都要驗證來源。若任務 jsonb 除 notification_id
還含任何欄位，就須有完整來源和[原結果](notification_events.md#fv1-delivery-dev-13-原結果驗證)。
重播以 `original_result` 讀取首筆唯一 RESULT，再以 `snapshot_from` 核對各任務。
兩邊先驗型別才比較，避免把 true 或 1.0 當作提醒版本 1。交易、憑證、必要性或路由
任一矛盾、缺欄或型別錯誤都在讀 inbox 前拋出 ValueError，留待查核，不回傳送達或補送目標。
只有 notification_id 的歷史任務仍依原規則重播，不推定缺失欄位。

### 修復與驗證證據

`tests/db/full_v1_delivery/test_result_snapshot_replay.py` 採正式 repository 與
`replay_notification`，僅使用合成資料。兩次 hosted PostgreSQL 16 均執行 `pytest tests/db -v`。

- [只加最小重現](https://github.com/ajoe734/travel-ai-platform/actions/runs/50216048927/job/154871910079)
  `834059c5e4611163df40473c0dbc8921448a892a` 退出 1，14 失敗、686 通過、0 略過。
  同一通知與來源，任務 voucher-B@v1 對 RESULT voucher-1@v1，渠道有效且已同意。
- [修正版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50216463067/job/154873278836)
  `38ff3093c274749db85ce45ff1bcfbafb49faf9f` 退出 0，721 通過、0 略過，含通知 153 項及本檔 35 項。

| 觸發情境 | 舊版實測 | 修正版實測 |
| --- | --- | --- |
| test_conflicting_result 逐一改憑證、交易、必要性、收件人、渠道、用途、種類 | 7 例 DELIVERED 且 requirement_met=True，7 例 FAILED 產生 RESEND_NOTIFICATION 及原交易憑證目標 | 14 例重連後唯讀重播兩次均拒絕，八表筆數不變 |
| 缺單欄或僅有來源、錯誤型別、提醒時段或版本不同、RESULT 版本為布林或浮點數 | 舊版未跑此組 | 16 例同樣拒絕，不補欄 |
| 完整與僅識別任務、通知及提醒、送達後晚到 UNKNOWN 和 ACCEPTED、合法失敗 | 舊版未跑此組 | 5 例維持必要送達或回傳正確的原交易、憑證及失敗嘗試，唯讀重播兩次八表筆數不變 |
| 既有來源矛盾、未關聯回執、必要通知、派送寫入及提醒改期 | 既有通知 118 項通過 | 118 項仍通過 |

修正版本機 `python3 -m pytest tests/full_v1/delivery -q` 65 通過，
`python3 -m pytest tests --ignore=tests/db -q` 2,365 通過，
`python3 -m pytest tests/db/full_v1_delivery -q --disable-warnings` 因無隔離連線 153 略過，
均退出 0。交審版僅再補契約與證據，完整 SHA、同版 CI 及獨審見本卡 PR 與 handoff。
原卡 FV1-DELIVERY 於 `services/fulfillment/service.py::send_notification` 接回。
未執行真實通知、交易、部署或母卡外部驗收。
