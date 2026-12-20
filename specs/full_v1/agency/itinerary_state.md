# FV1-AGENCY-DEV 四段行程投影 v1

基線 `06d487cb9944cb23a52bc35e0ec949a3c37529d0`，首次新增，無舊版入口、呼叫端或退修。依 [Full V1 驗收矩陣](../../../docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md) 與 [J-09](../../../docs/ux/google-design-specification.md)，唯讀對照 #28 `2582889a2614eb1561aefca1dadf56d9b3a52f8f` 的行為及 #23 `a4772dbb` 的 SupplyItem 狀態。未匯入候選分支。

## 呼叫與接回

原卡 FV1-AGENCY 在案件供應明細讀取端呼叫 [aggregate_itinerary](../../../services/agency/itinerary_state.py)。由原卡驗證 tenant、Work、來源、供應證據種類與分項歸屬，再將同一報價鏈的 SupplyItem 投影成 Observation。revision 是分段觀察版次，與組合報價版次獨立。evidence_ref 是已驗證結果引用。contact_sent 只記聯絡。分項必須有責任人、處理期限、取消及銜接評估，無影響也須敘明。depends_on 指向本案前置段。重播每段取最高版，任一版內容衝突即拒絕。

- 原卡提供含時區的 now 和正值 lead，依各段 risk_at 安排喚醒。earliest_hold 僅含仍有效的保留。到期即以 EXPIRED 顯示並要求重查，保留 source 供核對。只有新的可信觀察可更新結果。跟催、等待及查核均為建議，無重送入口。
- 原卡傳入現版 quote、改版時的 previous 及可信流程核實仍有效的 valid_consent。content_hash 涵蓋完整報價，分項條件變化須更新 terms_hash。changed 為直接異動，delta_minor 逐幣別計算最小單位差額，不換匯。required_consent 指出尚缺同意的整份版本，空值也不授予執行權。正式報價、變更原因、承諾影響及同意歷程由原卡保存。
- affected 包含待處理、取消、改價或改條件的段及其下游，供逐段評估。讀取 segments 中每段的兩類影響，保留其他段原狀。supply_label 僅表示供應確認程度。原卡另接正式供應結果、持久化、穩定操作鍵、唯讀查核、通知、付款及憑證，依組合成交條件判斷整案完成。

## 驗收證據

實作與[測試](../../../tests/full_v1/agency/test_itinerary_state.py)版本 `ff3f51722292ccc151c1907192174dfe287fc8c2`。首次開發無舊版重現。以下為合成觀察直接呼叫正式入口的結果，最終候選 SHA 與重跑結果見本卡 PR 及 handoff。

| 驗收 | 實作位置 | 測試與結果 | 未驗範圍 |
| --- | --- | --- | --- |
| 020、聯絡及未知 | _latest、Segment、_ACTIONS | test_contact_is_not_supply 通過，三段確認仍列責任、期限、影響，亂序重播保持等待或查核 | 無外部寫入紀錄 |
| 021 | aggregate_itinerary 的 risk_at 與 effective_status | test_earliest_hold_boundary_and_fresh_result 通過，提前點、到期當刻、逾期與新證據分開 | 排程與實際重查 |
| 022 | _lines、required_consent、delta_minor | test_price_change_keeps_supply_and_requires_full_snapshot 通過，舊版、異案、同版異內容均無法沿用，跨幣別分列 | 報價簽發與同意驗證 |
| 023 | affected、segments | test_cancel_one_preserves_other_results_and_assessments 及 test_terms_change_and_connection_chain_do_not_overwrite_suppliers 通過，逐段保留結果並追蹤相依 | 實際取消、替代與通知 |
| 隔離與重播 | _latest、_utc | test_invalid_observation、test_reject_conflicting_history_even_when_superseded 通過，拒絕缺段、跨案、缺證據與矛盾歷史 | DB 隔離與事件持久化 |

Python 3.12.3、pytest 8.3.4。下列命令退出碼均為 0。

- `python3 -m pytest -q tests/full_v1/agency/test_itinerary_state.py`，19 通過。
- `python3 -m pytest -q tests --ignore=tests/db`，219 通過，288 則警告。
- `python3 scripts/validate_repository.py`，12 個原檔、371 個連結、5 個 JS。
- `git diff --check origin/dev...HEAD` 無空白錯誤。

未執行 DB、瀏覽器、真實供應商或部署驗收。CI 與 Antigravity 獨審另依候選紀錄確認。

## FV1-AGENCY-DEV-3 逐段報價差異 v1.1

基線 `dcf0a7ef8cb092252fd414da7267b6a829793a8d` 已含 DEV-2（#101）。FV1-AGENCY 的案件供應明細可直接讀取 `ItineraryState.line_differences[item]`。每筆 `LineDifference` 的 `before`、`after` 是完整且不可變的 `Line`，保留 item、kind、currency、amount_minor 與 terms_hash。鍵按 item 排序，只列直接異動段。未提供 previous 或各段相同時回傳空字典。

`aggregate_itinerary` 先核對同租戶、同 Work、同報價鏈、版次遞增、內容雜湊不同及分項身分與類型一致，再比較一次各段。差異鍵形成 changed。delta_minor 依同一批明細扣除原幣舊額、加入新幣新額，保留零合計。同幣別可用新額減舊額判讀方向，換幣只分列金額。條件異動可比對兩版 terms_hash。供應確認、保留期限及跟催仍讀 segments，僅受銜接影響的下游不列入差異。即使差額為零或分項相同，仍須整份新版與可信同意相符。

### 本卡驗收證據

[逐段案例](../../../tests/full_v1/agency/test_quote_line_differences.py)與[行程回歸](../../../tests/full_v1/agency/test_itinerary_state.py)以合成四段資料呼叫正式投影。Python 3.12.3、pytest 8.3.4。修正版程式與測試為 `8cbfd8a0fd19224ee26f0dc130224a7c2fadd756`，最終含規格的候選與檢查結果見本卡 PR 及 handoff。

| 驗收與實作位置 | 基線重現或既有行為 | 修正版驗證 | 未驗範圍 |
| --- | --- | --- | --- |
| 反向變價，line_differences、changed、delta_minor | 基線執行下列單例退出 1，JPY 合計 0 且有兩個異動鍵，但讀明細發生 AttributeError | test_offsetting_prices_keep_both_lines_and_directions 保留接送 3600→3900、票券 1400→1100，反序觀察結果一致 | 正式報價簽發 |
| 換幣與條件，LineDifference | 原投影只提供鍵與幣別合計 | test_price_change_keeps_supply_and_requires_full_snapshot 分列 JPY −3600、USD +2500，test_terms_change_and_connection_chain_do_not_overwrite_suppliers 保留同價兩版條件 | 實際條款來源 |
| 同意與隔離，required_consent、_lines、previous 檢查 | 沿用完整快照判定 | 反向變價案例核對新舊同意，test_new_revision_without_line_changes_still_requires_new_consent 拒絕異版，test_reject_unrelated_or_out_of_order_previous 拒絕跨案、錯版與錯項 | 身分及同意來源查驗 |
| 部分確認、期限、銜接，segments、affected | 保留 DEV-2 路徑 | test_contact_is_not_supply、test_earliest_hold_boundary_and_fresh_result 及條件相依鏈回歸通過 | 實際排程與供應商查核 |

單例命令為 `python3 -m pytest -q tests/full_v1/agency/test_quote_line_differences.py::test_offsetting_prices_keep_both_lines_and_directions`（基線僅此一例，執行整檔）。修正版 `python3 -m pytest -q tests/full_v1/agency` 67 通過，退出 0。BOOKING 整合、DB、瀏覽器、真實供應商及部署驗收留給原卡與對應流程。
