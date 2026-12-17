# FV1-IMPROVEMENT-DEV-6 來源促銷證據

接續 #145（`e562799971ed52a06e926fab1f4cb130bc2337a6`）及[觀察期契約](observation_window.md)。母卡 FV1-IMPROVEMENT 由 `InsightService.evaluate_observation_window` 接回。期滿時 [observations](../../../services/insights/observation_window.py) 先核對指定來源、據點、時區及快照時間，再由 `calculate_periods` 整批計算，成功才交給 `record_observation`。目前庫內直接建構此 Source 的位置是 improvement 單元與 DB 測試，正式快照供應及外部驗收仍由母卡負責。

[Source.promotion](../../../services/insights/improvement_metrics.py) 沿用 bool，未傳沿用 False。單期 calculate_observations 共用 calculate_periods，在篩選 tenant_id 與 store_id 後逐一檢查。明傳非布林值即拋出 ValueError，不能轉型或沿用其餘來源繼續計算。failed、disconnected 的舊列不計入樣本，但來源狀態與促銷標記仍列入 evidence_refs，故也須驗證。_group_metrics 按同類型、同時區的快照彙總，任一明確 True 即標示促銷。標記描述來源快照，兩期共用，不推論促銷發生日或因果。

## 驗收紀錄

基線 `d3522642c5bd46defe37076e385d8828f65794e6`，實作及[回歸案例](../../../tests/full_v1/improvement/test_promotion_evidence.py) `289c69c2115c7a5ffaea608947bbb695345dbecf`。Python 3.12.3，系統缺 pytest，使用獨立環境 pytest 9.2.0。合成快照直接呼叫正式函式。

| 觸發與驗收 | 位置與案例 | 基線 → 實作 | 驗證與限制 |
| --- | --- | --- | --- |
| 字串、數字、空值、容器 | calculate_periods，test_reject_invalid_promotion | 單一 CRM 傳字串 `"false"`，單期與相鄰兩期皆得 True，證據仍為字串。前一來源已為 True 時也未拒絕後續錯值 → 兩入口四種狀態均拒絕 | A，未接正式來源 |
| 全假、真假混合與跨期重算 | _group_metrics，test_period_evidence | 前後皆按 ref 保留版本、更新時間、狀態及布林值，逆序雙期等於逐期重算 | A，僅驗記憶體輸出 |
| 隔離、部分、失敗、斷線與樣本不足 | calculate_periods、_unique_rows，test_period_evidence | 前後皆排除外租戶與外店錯值。前期有效兩筆，失敗或斷線時只計一筆，後期一筆。門檻二筆，causality 維持 not_established | A、B，未驗 DB 寫入 |

- A `python3 -m pytest -q tests/full_v1/improvement/test_promotion_evidence.py --tb=line`，基線加入同檔測試退出 1，64 敗、8 過。實作去掉輸出選項 --tb=line，退出 0，72 過。
- B `python3 -m pytest -q tests/full_v1/improvement` 退出 0，128 過，另有 9 子測試通過，無跳過。`python3 scripts/validate_repository.py` 退出 0。
- 文件提交後的候選 SHA 依本卡 handoff 核對。Antigravity2 依序獨審與同版 CI 待確認。未執行資料庫、瀏覽器、真實供應商操作、部署或母卡外部驗收。
