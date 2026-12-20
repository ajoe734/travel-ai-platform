# FV1-BILLING-DEV-5 成本彙總截止規則 v1

核對基準 `dec640545a7db80a0e965f42319bd1ef0d15c7eb`，同步 dev
`ea4b859dc289eb9f8583675c2268b36e013025e3`。母卡 FV1-BILLING 於授權據點的費用查核接回
[billing_repository.cost_summary_by_outcome](../../../db/repository/billing_repository.py)，
與[明細匯出](export.md)共用截止點。既有 Python 呼叫僅在
[test_billing_settlement_cost.py](../../../tests/db/test_billing_settlement_cost.py) 五處，
簽章及回傳欄位不變。未改 EXECUTION、原卡候選或正式帳務，外部用量核對仍由母卡驗收。

## 補正可見性

[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 以複合外鍵限制同租戶補正，
每筆原列至多有一筆 ACTUAL 取代。record_operational_cost 用相同業務鍵追加補正。
期間列取 `[period_start, period_end)`。金額分組及自動成功數的兩處 NOT EXISTS
都只接受同租戶、supersedes_cost_id 指向原列且 `final.occurred_at < period_end` 的補正。
依發生時間判斷，事後補登截止前的事件仍會納入。既有 HUMAN 或人工補救排除涵蓋截止前全部歷史。

[回歸案例](../../../tests/db/full_v1_billing/test_cost_summary_cutoff.py) 沿用 test_export 的
StoreSession 與合成據點。匯出是累計值，測試以首筆成本作為期間起點，確保比較範圍相同。
原列為 SUCCEEDED、無人工補救的 MODEL，截止點為 2026-12-01 00:00 UTC。

## 驗收證據

初次 [f358480](https://github.com/ajoe734/travel-ai-platform/actions/runs/50113535713) 有兩項截止失敗，
另有跨店測試誤讀第一組 JPY，已改按 TWD 選取。以下兩版使用相同測試，僅 repository 不同。

- 舊版 `a6e8c2010c55981309a09994f69cafbaf9e71791`，隔離 PostgreSQL 16
  [舊版紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/50113667209/job/154517015484)，
  `pytest tests/db -v` 退出 1，265 通過、2 失敗、0 略過。
- 修正版 `386226323125bb94e8405928223246c234b46898`，隔離 PostgreSQL 16
  [修正版紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/50113827398/job/154517584347)，
  `pytest tests/db -v` 退出 0，267 通過、0 失敗、0 略過，含指定帳務 25 項。
  VM 無 PG 連線，`python3 -m pytest -q tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py`
  退出 0，25 略過，未計入通過數。`python3 scripts/validate_repository.py` 退出 0。
  最終文件提交另由同版 PR CI 核對，見候選交接紀錄。

| 情境 | 函式與案例 | 舊版 → 修正版（上述 PG 紀錄） | 限制 |
|---|---|---|---|
| 截止當下、晚 1 微秒 | cost_summary_by_outcome 兩處補正查詢，at、after | 原列消失且成功數由 1 降到 0 → 重讀與補正前相同，INCOMPLETE 一筆、金額 NULL、成功一案，匯出缺件一筆 | 依 occurred_at，非寫入時間 |
| 早 1 微秒及延長截止 | before、三例的 END 重讀與 export_json | before 通過 → 三例延長後及 before 當期均只計 ACTUAL 7 TWD 最小單位一次，匯出保留取代關聯 | 合成用量 |
| 跨店同鍵同原列 ID | test_other_tenant_correction_with_same_cost_id | 兩版均通過，南店補正不影響北店原列、成功數及匯出 | app_role 合成據點 |
| 人工介入 | 既有 test_billing_settlement_cost 的 prior_human、later_period_human、manual_success | 兩版均通過，先前與當期人工介入排除，未來介入不回溯 | 僅驗證成本報表 |
