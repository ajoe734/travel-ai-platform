# FV1-BILLING 工作結果與帳務查核 v1

基線為 FV1-EXECUTION 合併後的 `5d5814f7e69e66eb979619bcab3d0581aa833cfe`。
依[完整系統 §13](../../../docs/architecture/travel-ai-operating-heart/12-first-release-complete-system.md)及
[ENG-12](../../billing/README.md)，擴充[成員匯出](export.md)。未改 migration、供應商流程或收退款權限。

## 事件消費契約

可信後端在 app_role 的 tenant_transaction（READ COMMITTED）呼叫下列服務。
租戶取自該交易。contract_id 由後端依簽約關係提供，不開放模型或前端傳入交易金額或指定版本。
事件識別只用於回查。由呼叫端在成功提交後才確認消費，缺少前序事實時保留待查。
此模組提供同步消費入口，不啟動輪詢器或派送外部事件。

- [charge_result](../../../services/billing/results.py) 接收 kind 和 source_id。
  WORK_COMPLETED 使用 Work UUID、首筆 work.completed 1.0 的時間、完成紀錄及同工作已驗證證據。
  支援 execution.engine.aggregate_work 與 fulfillment._complete_booking 的兩種 payload。
  NOTIFICATION_DELIVERED 使用通知 UUID，經 replay_notification 重驗來源與嘗試，
  取最早 DELIVERED inbox 接收時間。READ、ACCEPTED、待查與隔離均不能單獨計費。
  每種結果每個 UUID 計一次，事件、嘗試及契約版本不另開業務鍵。
- billing_contract_version 沿用 create_contract_version 建立。terms_hash 是 terms 依
  results.digest 排序、緊密 UTF-8 JSON 的 SHA-256。以發生時間選 effective_at 最新版本，
  同時生效取版本號較大者。下一版本或含時區的 terms.expires_at 先到者為排他截止。
  不退回舊版。rates 以 kind 為鍵，unit 分別為 work、notification。
  minor_units 是整數單價，可選 included 代表該版該類包含次數，省略為逐次收費。
  usage_position 依入帳順序在交易鎖內取順位，超額才計單價。晚到事件不回排已入帳用量。
  不支援的舊契約不推定價格。這些口徑是服務支援的契約格式，沒有預設商業費率。
- [settle_capture、settle_refund](../../../services/billing/settlement.py) 接受 payment 或 refund UUID。
  沿用 record_order_attribution 的不可變歸因。payment 正金額與 created_at 為收款基準，
  只適用建立時已入帳的 payment。settlement_bps 按 attribution_kind 明列 PLATFORM_REVENUE
  和 CHANNEL_COMMISSION 基點，合計至多一萬，非渠道佣金必須為零。兩項向下取整，
  SUPPLIER_PAYABLE 取餘額，GMV 獨立。缺歸因或跨幣別、尺度拒絕。
  成功退款按 refund.updated_at 記入調整期，鎖定同一 payment，記錄已沖 GMV。
  累計比例先分供應商，再從餘額分佣金，平台取剩餘，每次只記累計差。
  以原列和退款識別重播，零額不寫，整組在同一交易完成。企業費不自動視為可退佣金。
- record_usage_cost 由可信成本收集器傳入穩定 usage_id、工作、計量、時間與人工補救註記。
  回查終態、案件及接手事件，供應商最終金額未到用 INCOMPLETE，後續 ACTUAL 必須有來源，
  用同一 usage_id 連回原列。只有成本明細的案件納入 automation 分母，成功依 SUCCEEDED，
  去重後排除 HUMAN、接手及人工補救，未成交等既有 ENG-12 明細仍保留。
- [read_billing_snapshot](../../../db/repository/billing_repository.py) 在 MANAGER 命令內以單一 SQL
  取得截止前明細。[audit_usage](../../../services/billing/audit.py) 按契約、單位、幣別和尺度歸集，
  fees 提供來源 UUID、版本、期間、順位、包含量、單價、原值及重算值。issues 標示期間、
  單位、尺度、金額、來源或條款差異，缺資料列 UNVERIFIABLE。只核對已入帳明細，
  未宣稱能發現上游尚未投遞的事件。成本與結算仍沿用 reconcile，無匯率不換算，
  不將企業費再加為平台收入。匯出不含原始證據、供應商識別、業務鍵或契約全文。

## 驗收紀錄

本卡為新增服務，無前輪退修。實作與測試版 `088fd4974a8b4d1bdcf64061f0aeca47a1eed8cfa`，
文件收尾候選以同卡 handoff 完整 SHA 為準。測試使用 db/requirements.txt。

| 驗收項 | 基線與修改位置 | 結果及證據 | 未驗範圍 |
| --- | --- | --- | --- |
| 054 用量、重播、契約 | 原只有 repository，新增 results.charge_result、usage_position | [計價測試](../../../tests/full_v1/billing/test_result_pricing.py) 驗證到期、雜湊、型別與重算，退出 0 | 兩次通知、重播、跨租戶見 PG 測試 |
| 054 部分退款、跨期、上限 | settlement.allocate_refund、既有 record_settlement_reversal | 同檔逐單位退完 1 到 99 的收款且拒絕超額，退出 0 | PG 鎖與跨期鏈待 CI |
| 037、038、042、056 成本、尺度、人工排除 | results.record_usage_cost、audit.case_counts、既有 reconcile | 合成成本、幣別、缺件與去重測試退出 0 | 無正式供應商或真實匯率 |
| 成員明細、匯出與差異 | export.read_details、audit_usage、read_billing_snapshot | 模擬命令與 SQL 回傳，測試隔離與合成重算，退出 0 | [PG 消費測試](../../../tests/db/full_v1_billing/test_result_consumers.py) 及既有切店撤權待 CI |

- `python -m pytest tests/full_v1/billing -q` 退出 0，20 通過。
- `python -m pytest tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py -q` 退出 0，
  147 略過，0 執行。VM 未設 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，待 hosted PostgreSQL。
- 未執行真實交易、通知、部署或外部驗收。
- `python -m pytest tests --ignore=tests/db -q --tb=line` 退出 0，2951 通過，1327 警告。
- `python3 scripts/validate_repository.py` 與 `git diff --check origin/dev` 退出 0，僅靜態檢查。

### PR #247 首輪 CI 修正

組織門市須由 `StoreSession.switch` 選店，在每次 `StoreSession.command` 內使用
`ctx.conn`。底層 `store_transaction` 同時設定 tenant 和 actor。單獨使用
`tenant_transaction` 僅適用未加入組織的舊租戶。本次只改測試與說明，未放寬 0014 的 RLS。

| 觸發情境 | 原始碼依據與修改位置 | 舊版重現與修正版結果 | 命令與證據 | 未驗範圍 |
| --- | --- | --- | --- | --- |
| 組織門市工作計費與匯出 | [test_work_fee_and_cost_export](../../../tests/db/full_v1_billing/test_result_consumers.py) 原以 work_factory 在無 actor 的交易新增工作，觸發 fv1_store_guard。改用 seed.baseline 的北店工作，在門市命令內完成及重播，另驗已完成工作在缺 actor 時不可讀 | 2495a578f6e28d20319cd9cd5d7068e7be8b441d 於建立工作時失敗，812 通過、1 失敗。c1c237c9809786c05842085dcb040d806c852337 的 813 項全通過，含上表四項 PG 案例 | hosted PostgreSQL `pytest tests/db -v`，[退出 1](https://github.com/ajoe734/travel-ai-platform/actions/runs/50590954595/job/156104571637) → [退出 0](https://github.com/ajoe734/travel-ai-platform/actions/runs/50591541843/job/156106349040)，443 警告 | 合成資料，未連真實供應商或部署 |
| 切店與多幣別查核 | 同案例依 fee.id、契約版本和 USD 選取明細，核對兩店各自原有費用與南店無北店成本 | 舊版在建立工作時即中止，未執行這些斷言。修正版同一 PG job 通過 | 同上，另有 [push 檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/50591536828) 通過 | 未使用真實匯率 |

修正版沿用上列本機命令，帳務 20 通過、非 DB 2951 通過、DB 147 略過，
靜態檢查退出 0。上述 hosted 結果對應測試修正版，文件收尾 SHA 及其 CI 另由原卡追蹤。
