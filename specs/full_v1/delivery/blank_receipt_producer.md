# FV1-DELIVERY-DEV-11 通知回執來源判空

合併後接回 FV1-DELIVERY 的 [持久化回執重播](receipt_replay.md) 來源核對。基準為 dev `3898c648be85c7ff6928364eaa6fea76582b16fa`，保留 #173 的 UUID 型別限制、#169 復原測試與原卡外部驗收。

## 判定邊界

`services/delivery/notification_events.py::append_notification_dispatch` 與
`policy_events.py::append_policy_event` 已先用 `notification_state._text` 排除空白，再共用
`receipt_replay._expected_source`。前者也呼叫 `replay_notification` 核對歷史。
`0005_idempotency_outbox_inbox.up.sql` 的 inbox producer 為 `text NOT NULL`，
`record_inbound_event` 保留原值，歷史 DISPATCH payload 仍可能含空白。

`services/delivery/receipt_replay.py::_verify_dispatch_attempts` 核對同租戶任務與嘗試後，
由 `_expected_source` 用 `strip()` 判空。非法預期來源拋出
`ValueError("dispatch lacks expected receipt source")`，保留原事件待查核，不能推論送達或逕行補送。
合法值原樣交給既有帳號、環境、producer 三欄比對。

## PostgreSQL 16 驗收

既有 workflow 執行 `pytest tests/db -v`。測試檔為
`tests/db/full_v1_delivery/test_blank_receipt_producer.py`，沿用 `test_receipt_replay` 的
正式 repository、同租戶 DISPATCH、合成 DELIVERED 回執與 `_replay`。兩版測試相同。

- [舊版重現](https://github.com/ajoe734/travel-ai-platform/actions/runs/50180878879/job/154753120810) `74bdafd000fae8b35d31ce8d220e48b6202bdcac` 只加測試，退出 1，3 失敗、592 通過。
- [修正版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50181136689/job/154754043294) `e01aff5b218fa6e22b8364bf8b9910812d1a95e8` 退出 0，595 通過（通知 104，含新增 10）、9 警告。最終交審另加本文件，候選 CI 依 PR head 核對。

| 觸發情境 | 測試與舊版結果 | 修正版結果 |
| --- | --- | --- |
| 預期與實際皆為空格、定位字元、混合空白 | `test_blank_dispatch_cannot_authorize_matching_delivery` 三例誤判 DELIVERED 且 requirement_met=True | 三例均拒絕，與原已拒絕的空字串一致 |
| 合法預期搭配空白、其他來源或僅一側有首尾空白 | `test_mismatched_producer_requires_reconciliation` 四例原已留待查核 | 維持 unlinked 原 ID、UNKNOWN、RECONCILE，無採信回執、未滿足必要通知 |
| 兩側完全一致，含保留首尾空白 | `test_exact_producer_delivers_once_on_replay` 兩例原已送達 | 維持 DELIVERED，各只採信指定 ID 一次 |
| 重播不增加交易與派送 | 舊版三個誤判案例在首次判定失敗 | 十例各重播兩次，每次以 `_counts` 比對任務、嘗試、觀測、outbox、inbox、訂單、退款與完成證據八表筆數皆不變 |

修正版本機 `python3 scripts/validate_repository.py`、`python3 -m pytest tests/full_v1/delivery -q`
（65 通過）、`python3 -m pytest tests --ignore=tests/db -q`（1,702 通過、307 警告）均退出 0。
上述 pytest 無略過。本機未配置 PostgreSQL，資料庫結果取自 hosted CI。未連真實渠道、執行外部交易或上線。
