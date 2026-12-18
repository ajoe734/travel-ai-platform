# FV1-BILLING-DEV-18 期間成本與自動成功案件的共同快照

母卡 FV1-BILLING 的期間報表接回點為
[billing_repository.cost_summary_by_outcome](../../../db/repository/billing_repository.py)。
基線 dev `2eb1eda5e60509bc61cd2aec6faf52fff0e20d75` 已含 #115 截止補正、#125 幣別尺度、
#170 補正時序及 #186 原始結算契約生效檢查。後兩者是寫入規則，本次不改。
現有直接呼叫端為下表的 DB 測試。據點匯出另走 `read_reconciliation_rows`，
正式工作結果、真實供應商與外部對帳仍由母卡驗收。

## 讀取契約

[tenant_transaction](../../../db/repository/db.py) 設定本交易的租戶，未提高隔離等級。
在 READ COMMITTED 下，每個 SQL 敘述可見不同的已提交資料。改用同一敘述的
`period_costs` 篩選同租戶、起點含至終點不含的成本，排除截止前已被補正的原列。
分組與案件數共用這批列。案件數只計相異成功案件，另向同租戶完整歷史查找截止前的
HUMAN 或人工補救紀錄，包含起點以前及非成功紀錄。依
[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql)，案件 ID 不可為空。
每組帶相同案件數，取首列即可。空期間無列時回傳空清單與 0。維持原簽名、期間欄位、
排序、SUM(bigint) 的 Decimal 與缺成本的 NULL，不改交易或全域設定。

## PostgreSQL 16 重現與驗收

[並發測試](../../../tests/db/full_v1_billing/test_cost_summary_snapshot.py) 使用正式 migration、
兩條 app_role 連線及各自的 tenant_transaction。讀端先以 SHOW 確認 read committed。
僅在第一次摘要呼叫期間包裝讀端 execute，實際查詢返回 cursor 後才以 Event 放行寫端。
寫端用 record_operational_cost 在期間起點寫入同租戶首筆成功成本，讀端等 Future 確認提交後
才交回原 cursor。沒有睡眠、替代 SQL 或模擬資料列。第二次摘要在原讀端交易內重新讀取。

- [反例版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50192555000/job/154793352959)
  `a11552570c66221c3d4d607cbb04648fd741c593` 僅新增測試。
  `pytest tests/db -v` 退出 1，620 通過、1 失敗、0 略過。斷言輸出為 read committed、2 次查詢、空分組、成功 1 案。
- [修正版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50192847081/job/154794349924)
  `ba2be6c7319920978d709151976612c2e8a613f7` 同一並發反例未改。
  `pytest tests/db -v` 退出 0，622 通過（含帳務 144 項）、0 失敗、0 略過。

| 驗收項 | 正式依據與檢查位置 | 反例版 → 修正版 | 限制 |
| --- | --- | --- | --- |
| 並發與空期間 | cost_summary_by_outcome、test_first_success_committed_between_summary_reads | 混合快照 → 只執行一次 SQL，空分組與 0 案。再讀 TWD scale-2 一筆 Decimal(7)、1 案 | 合成首筆成本 |
| 人工與案件去重 | 同檔 test_prior_manual_flag_excludes_only_its_case_across_scales、[既有帳務測試](../../../tests/db/test_billing_settlement_cost.py) | 既有 prior_human、later_period_human、manual_success 兩版通過。新增案例通過，期前 MODEL 人工標記排除該案，截止當下標記不影響本期，兩尺度合計只計 1 案 | 依 occurred_at |
| 補正與租戶 | [截止測試](../../../tests/db/full_v1_billing/test_cost_summary_cutoff.py)、[尺度測試](../../../tests/db/full_v1_billing/test_cost_summary_scale.py) | 兩版通過。截止前一微秒補正取代原列，當下或之後保留缺成本。不同租戶同 ID 補正互不影響，同幣不同尺度分列 | 既有合成資料 |
| 獨立審查與整合 | PR head 與任務 handoff 的完整 SHA | 加入本文件後的同版 CI 及 Antigravity2 審查由候選流程追蹤 | 尚待審查與合併 |

修正版本機安裝 db/requirements.txt 後，`python -m pytest -q tests/full_v1/billing` 退出 0，
11 通過。`python -m pytest -q tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py`
退出 0，因無資料庫連線設定，144 項全略過。實跑以以上 hosted job 為準。
`python3 scripts/validate_repository.py` 退出 0。未部署或操作真實交易。
