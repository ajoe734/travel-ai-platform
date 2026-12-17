# FV1-BILLING-DEV-3 成員對帳匯出 v1

基線為 dev `b7a97536fb2bb5cd5899579595924d387b4990aa`。沿用 ENG-12 的
[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 與
[6499fa3a 的對帳定義](reconciliation.md)。基線只有純計算及測試，未找到既有帳務匯出服務。
母卡 FV1-BILLING 於正式工作結果與費用查核接回
[read_details、export_json](../../../services/billing/export.py)，負責完整用量比對、正式接線及外部驗收。
本版只讀結算與營運成本，未把企業費重加為收入，亦不建立帳本或執行收退款。

## 讀取與輸出

- 登入服務保管 [StoreSession](../../../services/organization/context.py)，以 switch 取得的 Scope
  呼叫兩入口 `(session, scope, *, before)`。不接受請求指定的 tenant、角色、欄位或預載快照。
  沿用組織匯出的最小權限選擇，兩入口均限當店 MANAGER，未引入獨立財務角色。
  每次 command 透過 store_transaction → tenant_transaction 在 app_role 短交易中核對登入、
  組織、當前選店、授權版次及有效成員。切店、撤權、重授後舊 Scope 失效。
- [read_reconciliation_rows](../../../db/repository/billing_repository.py) 只供命令內部使用。
  單一 SQL 以當店及 `occurred_at < before` 取兩表完整累計快照，拒絕混入其他店。
  before 必須含時區。輸出統一 UTC。按發生時間重讀，後補早期資料可能改變舊期結果。
- read_details 回傳字典，export_json 重新讀取並輸出相同結構的 UTF-8 JSON 位元組。
  tenant_id、before 標示範圍。settlements、costs 按 id 排序，僅含識別、時間、幣別、尺度、金額及
  entry_kind／reversal_of／refund_id 或 cost_kind／cost_status／supersedes_cost_id。
  不輸出訂單、案件、業務鍵、雜湊、供應商參考、basis 或 evidence。
- 伺服器在投影前呼叫 reconcile 檢查完整關聯。groups 按 currency、currency_scale_ref 排序，
  metrics 的 source_ids 可回查同類明細並加總帶符號金額。reversals 和 supersedes 保留調整鏈。
  金額為十進位最小單位字串，未知為 null。missing_ids、missing_count 在據點層保留未補件，
  有缺件時同類實際成本只列已知小計。空快照為空陣列及零缺件。匯出可重算小計，
  原始身分及業務鍵完整性須由服務重讀驗證。

## 驗收紀錄

新功能無舊版入口可重現。實作與測試版 `4cfe755ce36ad97492ef40e8064db1d20c2fc799`，
候選完整 SHA 見同卡 handoff。使用 db/requirements.txt，依 CI 分開收集 DB 與非 DB 測試。

| 驗收項 | 依據及修改位置 | 基線 → 本版 | 命令及證據 | 限制 |
| --- | --- | --- | --- | --- |
| 成員與跨店 | StoreSession.command、read_reconciliation_rows | 無入口 → 低權限與兩類混店列均拒絕 | [test_fail_closed](../../../tests/full_v1/billing/test_export.py)，下列帳務測試退出 0 | 模擬命令和 SQL 回傳 |
| 匯出重算、跨期鏈 | read_details、export_json、reconcile | 無入口 → 100 減 40 得 60，可追原列 | 同檔 test_export_recomputable_and_redacted，退出 0 | 合成列 |
| 幣別、尺度、未知及欄位 | _details、groups、missing_ids | 無入口 → 三組分列，未知保留，敏感值未輸出 | python -m pytest tests/full_v1/billing -q，11 通過、0 略過，退出 0 | 無供應商 I/O |
| 成員切換、撤權再授與跨期補正 | [正式 PG 測試](../../../tests/db/full_v1_billing/test_export.py)，組織 install.sql、change_member、ENG-12 寫入 | 新增兩例，未實跑 | python -m pytest tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py -q，退出 0，0 通過、15 略過 | 未設 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，待同版 hosted CI |

`python -m pytest tests --ignore=tests/db -q --tb=line` 退出 0，654 通過、0 略過、307 警告。
未執行正式供應商、部署或外部驗收。
