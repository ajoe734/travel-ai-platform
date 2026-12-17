# FV1-IMPROVEMENT-DEV-2 觀察期契約 v1

本卡接續 FV1-IMPROVEMENT 與 #39（82ac9ffa4bf408d3dcb36333296d4e9ed4ca8715）。母卡在商家提案討論及期滿查核時呼叫 [InsightService](../../../services/insights/service.py)。沿用已驗證的租戶交易、授權操作者、可信時鐘與受控來源。來源整合端須提供可按 ref、version、updated_at 回查的兩期快照。依 migration 0014，一個據點對應一個 tenant。正式渠道、政策、發布、帳務及對外驗收留在母卡。

## 寫入及重驗

1. 以 propose_change 既有案件與 Work 為準。set_observation_window 接受 proposal_id、expected_revision、起訖當地日期、時區、minimum_sample 和非空的 (kind, ref) 來源清單。defer_proposal 記錄暫不採用的理由，該版不能進入發布送審。兩種決定每版擇一，重送相同決定沿用原紀錄。DISCUSSING、VALIDATED 可修訂，APPROVED 只能設觀察期。既有發布或修訂升版後須依新版本另設觀察期。
2. evaluate_observation_window 使用帶時差的 now。開始前 SCHEDULED，含起點至終點前 OBSERVING，均無結果。到終點 DUE 才調用 [calculate_observations](../../../services/insights/improvement_metrics.py)，按相同當地日數取緊鄰的前期 baseline 和本期 observation，兩段皆含起不含迄。來源缺席或跨據點、跨時區、重複、來自未來均拒絕。查詢失敗須顯式給 failed 快照。
3. 逐指標經 record_observation 寫入 operating_insight。只按同指標、單位、幣別比較兩期分子與分母。coverage 分列 source_failed、disconnected、insufficient_sample、partial、promotion，可並存。成功快照早於該期截止時另列 stale_sources 與 partial。空白或失敗不補零。causality 固定為 not_established，差異不代表因果收益。
4. [repository](../../../db/repository/insight_repository.py) 用 tenant、case、work 聯結並鎖定提案，與 revise_proposal 序列化。依 0010 至 0012 的複合外鍵、RLS 與不可變觸發器，在同一交易追加 merchant_discussion_message。以租戶、提案、版本、事件種類產生固定 UUID。保留 improvement-window-v1 給專用入口。DECISION 存設定，FACT 存結果 ID、摘要及查核時間，source_refs 指向結果與雜湊。一般討論或獨立洞察不能替換索引。未新增或更新 Work。
5. get_observation_window 指定 revision 查歷史，DEFERRED 可讀理由，RECORDED 可讀當次結果與來源。RECORDED 只代表已記錄，含查詢失敗。相同計算摘要重播讀回原列，同版不同結果拒絕。修訂沿用 revise_proposal 的狀態限制及版本檢查，拒絕舊版寫入。觀察不授予批准、不結案。

## 驗收紀錄

基線 f8b0400d2b8968a79de9824c503e456d284bfddf。Python probe 使用 tests/full_v1/improvement/test_improvement_metrics.py 的 query、OTA、replace，僅替換 repo.create_insight 以回傳寫入參數。對 query(replace(OTA, status="failed"))[0] 連續三次呼叫 record_observation，取得三個不同 ID 與相同 b5fb59e5 開頭的雜湊，退出 0。舊入口不收時鐘或提案版本，無法重現覆蓋既有提案結果。query(replace(OTA, tenant_id="foreign")) 回空列，沒有證據顯示舊外鍵容許越租戶寫入。

| 觸發與驗收 | 修改與重跑案例 | 結果與限制 |
| --- | --- | --- |
| 案件、版本、Work、證據與跨租戶 | lock_observation_binding、observation_results，[test_replay_reread_and_revision](../../../tests/db/full_v1_improvement/test_observation_binding.py) | 正式角色跨交易讀回，拒絕外租戶提案與快照，保留來源版本 |
| 期前、臨界、期滿及修訂 | [phase、observations](../../../services/insights/observation_window.py)，[test_local_boundary](../../../tests/full_v1/improvement/test_observation_window.py) 及上述 DB 案例 | 台北跨日、期末前一微秒、等於期末及期後通過，第二版重算後拒絕第一版寫入 |
| 失敗、樣本不足、部分、促銷 | test_independent_caveats、test_snapshot_cutoff_and_future_evidence、既有指標回歸 | 合成快照實算，驗證無因果宣稱與未知值 |
| 重播、暫不採用 | evaluate_observation_window、defer_proposal，兩項 DB 案例 | 重播仍為一筆 Work、兩筆討論及兩期結果，暫緩後可修訂 |

- c5e9ecd6df5aa237ff37aad700ab8b5089f1075d 的 [hosted PostgreSQL](https://github.com/ajoe734/travel-ai-platform/actions/runs/50099397799/job/154466687790) 執行 pytest tests/db -v 退出 0，233 通過，含上述兩項。本機無 DB URL，兩項跳過。
- 89f62b88a0c7530690d67d1d3f4b1b6d3311d3cc 補快照截止判斷後，python -m pytest tests/full_v1/improvement tests/insight_service_test.py -q 為 42 通過，python -m pytest tests --ignore=tests/db -q 為 1060 通過，兩者退出 0。最終候選、repository 檢查與同版 CI 依本卡 PR 和 handoff 核對。未執行真實供應商操作或上線。
