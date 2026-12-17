# FV1-BOOKING-DEV-5 訂位根任務授權接入缺口

基線為 `bae0103ce06aa4687835362fb9ca42bad1538133`（含 #91）。重現提交為
`edb207a8eb6ee88ac30396aeca0d864d4b990fbe`。本次只修正服務說明並提交重現，尚未改變正式派送行為。
原卡 FV1-BOOKING 保留原候選與外部驗收。接回位置為
`services/fulfillment/service.py` 的 `accept_order`、`approve_consent`、`dispatch_booking` 與 `revise_booking`。

## 必須補齊的來源與範圍

1. 依 [FV1 授權契約](../authorization/README.md)，訂位須同時有商家授權與旅客同意。
   現行 `accept_order` 只建立 CUSTOMER 決策，`approve_consent` 直接寫入批准。
   `services/authorization/repository.py` 的 `_basis` 要求 EMPLOYEE、verified 紀錄、當期權限及完整 manifest。
   `_consent` 另查 subject、Case、target_hash 與可信確認。現行 verified_actor_ref 沒有對應的確認讀取器。
   `services/authorization/policy.py` 只定義 Authority 協定。需由 Supervisor 指定受信任的
   `permits/current/confirmation` 實作與商家政策或逐筆批准來源，並將其接入服務及重啟入口。
   無覆蓋政策時須走正式商家決策，不能從 CUSTOMER 推定 EMPLOYEE、生成假證據或直接寫 verified。
2. 需擴充寫入範圍至 `tests/full_v1/booking/test_quote_revision.py`、
   `tests/full_v1/booking/test_approval_projection.py`、`tests/db/test_fulfillment_workflow.py`、
   `scripts/full_v1_recovery.py` 及 `tests/full_v1/ops/test_recovery_quote_contract.py`。
   這些入口只提供旅客批准或模擬舊儲存，須加入可信來源替身、正式商家授權及確認證據。
   DB 既有 helper 的主體與批准者各用不同 UUID，固定期限為 2026-12-01。
   持久 command 使用資料庫時鐘，須同步調整時間基準。另核對沿用 helper 的
   `tests/db/full_v1_voice/test_voice_event_ordering.py`。兩個指定測試檔同名，若需預設 pytest 一次收集，
   請增列 `tests/db/full_v1_booking/__init__.py`。現有 CI 分開收集。
3. 共用簽發、消耗和派送介面已存在，無需放寬共用授權判定。
   `_task` 要求 snapshot、issue 與 use 三者同為完整 current 的 canonical hash。
   現行精簡 snapshot 及字串 manifest 無法直接沿用。應於 RUNNING 的正確 Work 與 owner 版本下，
   以同租戶資源、報價、用途、期限及確認參照組成完整請求，在同一短交易簽發、建立
   `booking.create:<quote_id>` ACTION、消耗並重讀綁定。首送須核對本次根任務和 use，
   保留報價重讀，於 claim 與 attempt 交易內執行 `mark_dispatched`，提交後才呼叫供應商。
   已送 UNKNOWN 只按原鍵查核。不得保留舊批准作為替代放行路徑。

## 重現與驗收證據

使用 Python 3.12、pytest、psycopg、jsonschema。下列命令在重現提交執行，後續只更動說明。

```sh
python3 -c 'from tests.full_v1.booking.test_authorization_use import probe_root_binding; probe_root_binding()'
python3 -m pytest --import-mode=importlib -q --disable-warnings tests/full_v1/booking tests/full_v1/ops/test_recovery_quote_contract.py tests/db/full_v1_booking tests/db/test_fulfillment_workflow.py tests/db/full_v1_authorization/test_authorization.py
python3 scripts/validate_repository.py
```

| 驗收項 | 原始碼與案例 | 基線與重現結果 | 未驗項 |
| --- | --- | --- | --- |
| 根任務唯一綁定 | approve_consent、probe_root_binding | 第一命令退出 1，正式批准後 consume 次數 0。create_execution_task 的 INSERT 未填 authorization_use_id，0002 欄位可空 | 儲存模擬，未實讀 PG NULL，尚無修正版 |
| 首送授權 | tests/full_v1/booking/test_authorization_use.py 兩個拒絕案例 | 第二命令退出 0，正式 put_decision 拒絕舊展示 AUTHORIZATION_SCOPE_MISMATCH，issue_execution_authorization 僅有 consent_refs 時回 POLICY_APPROVAL_REQUIRED | 尚未接入正式撤回、過期、版本及錯綁攔截 |
| 同鍵競爭與重啟 | tests/db/full_v1_booking/test_authorization_use.py 第二連線核對批准來源，另含共用授權競爭及既有 workflow | 第二命令 DB 共 28 skipped，未設 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL | 需隔離 hosted PG 實跑及補訂位同鍵競爭、重播、UNKNOWN 驗收 |
| 報價、改期及復原 | tests/full_v1/booking 和 test_recovery_quote_contract.py | 第二命令模擬共 128 passed，7 個 jsonschema 棄用警告。第三命令退出 0 | 未跑資料庫派送競爭、完整復原演練、真實供應商或上線 |

未使用 importlib 合併收集時同名檔案造成退出 2，分開執行模擬與 DB 均退出 0，DB 全跳過。
本紀錄供缺口分派，未交付同版獨審或 CI。
