# FV1-IMPROVEMENT-DEV-16 改善量測的來源配對

母卡 FV1-IMPROVEMENT 合併後從 [InsightService.record_observation](../../../services/insights/service.py) 接回。沿用 #215 的空白來源拒絕與[觀察期契約](observation_window.md)。正式來源快照真實性、渠道整合、持久 Work 及外部驗收由母卡保留。本次只驗證查詢輸出的內部一致性，未接供應商或部署。

## 保存契約

[calculate_observations 與 calculate_periods](../../../services/insights/improvement_metrics.py) 依來源類別與時區分組，每筆量測只含一種類別。單期與 [observations](../../../services/insights/observation_window.py) 的前後兩期共用同一保存入口。

- improvement-v1（case、work）與 improvement-v2（order）均要求非空的事實與證據清單。validate_source_binding 以 observed_facts.source_ref 和 evidence_refs.ref 建立兩份索引，各側來源不得重複。來源集合必須相同，每個來源的 version 與 status 須逐一相等。
- 識別與版本須為非空白字串，保留原值。狀態沿用 ok、partial、failed、disconnected。事實缺來源仍回 OBSERVED_FACT_SOURCE_REQUIRED，其餘配對錯誤在產生雜湊及呼叫 [create_insight](../../../db/repository/insight_repository.py) 前回 IMPROVEMENT_SOURCE_BINDING_INVALID。
- 配對不依賴排列。保存與 _result_hash 仍使用原清單順序及完整內容，包含 updated_at 與 promotion。一般洞察繼續允許事實與查詢使用不同識別。未新增寫入入口，未改歷史資料或 migration。

## 驗收紀錄

基線 `76ea86e6caaac89bfad2e5108f42da5d47ae24ac` 含 #215。實作與兩組測試為 `abbae990d1b9a640530b9a2a64f47792a0d1a61b`，後續補本文件。最終候選與 Antigravity2 獨審、CI 依 handoff 和 PR 同版紀錄核對。

| 觸發與驗收 | 正式路徑與測試 | 基線 → 實作 | 驗證範圍 |
| --- | --- | --- | --- |
| 單改事實版本、狀態、非空來源，刪除或複製證據 | calculate_observations → record_observation，[test_reject_before_repository](../../../tests/full_v1/improvement/test_observation_source_binding.py) | 基線 case 探針五種各進 create_insight 一次。修正後兩版均拒絕，零次呼叫 | A，僅模擬 repository 寫入 |
| 多餘證據、重複事實、空清單、空白或缺版本、無效狀態、互換來源版本 | 同上，_snapshot_index | 基線放行，修正後全部拒絕 | A，合成快照 |
| 多來源、識別前後空白、證據反序 | test_match_by_original_ref_without_reordering_payload | 兩版前後皆完整保留輸入與預期雜湊 | A |
| 兩期重算與一般洞察 | evaluate_observation_window、[既有服務測試](../../../tests/insight_service_test.py) | 修正後觀察期回歸通過，message:explicit 與 query-run:7 維持既有固定雜湊 | B、C |
| 交易拒絕、重連、重播 | [test_rejections_preserve_committed_observation](../../../tests/db/full_v1_improvement/test_observation_source_binding.py)、[既有兩期重播](../../../tests/db/full_v1_improvement/test_observation_binding.py) | 先提交合法結果，第二筆交易內捕捉五種拒絕，逐次比較全列。提交並重連後再核對唯一原列、ID 與雜湊 | D、E，正式 migration 0010 的 JSONB 陣列與 0012 不可變觸發器 |

本機 Python 3.12.3、pytest 9.2.0。A 至 D 使用 `python -m pytest -q` 加下列參數。

- A `tests/full_v1/improvement/test_observation_source_binding.py --tb=line`。基線加入相同測試退出 1，24 敗、2 過。修正後退出 0，26 過。
- B `tests/full_v1/improvement` 退出 0，364 過、9 子測試過。
- C `tests/insight_service_test.py` 退出 0，18 過、9 子測試過。A 至 C 均無略過。
- D `tests/db/full_v1_improvement -rs` 退出 0，本機未設定隔離 DB URL，17 項全略過。
- E [hosted PostgreSQL 16](https://github.com/ajoe734/travel-ai-platform/actions/runs/50218629430/job/154880459237) 在上述實作版執行 `pytest tests/db -v` 退出 0，727 過、9 警告、無略過。新增 case、order 各一項均通過，未額外寫入。test_replay_reread_and_revision 與 test_scale_identity_and_replay 也通過。
- `python3 scripts/validate_repository.py` 退出 0，僅驗證儲存庫靜態內容。

## FV1-IMPROVEMENT-DEV-17 同期促銷核對

母卡 FV1-IMPROVEMENT 從 InsightService.record_observation 接回，觀察期仍由 evaluate_observation_window 逐筆呼叫。延續 DEV-16 的來源配對，validate_source_binding 必須同時收到 observed_facts、evidence_refs、coverage。兩版先按原識別配對，再逐筆要求 evidence_refs[].promotion 為布林值，即使已有一筆為真也要檢查其餘證據。coverage.promotion 必須是布林值，且僅在同組至少一筆為真時為真。失敗、斷線或無資料列的來源仍納入，與 _group_metrics 一致。缺欄、非布林或矛盾均在雜湊與寫入前回 IMPROVEMENT_SOURCE_BINDING_INVALID。

保留證據原序、時間、狀態及完整雜湊輸入。同期促銷不推論因果，causality 維持 not_established。未改一般洞察、歷史讀取或既有資料。來源真實性、外部交付與驗收留在母卡。

### DEV-17 驗收紀錄

基線 `7d29de506ec12c889b8089111b6e73a299f00a60`，含測試的實作版 `c8d5264086bd5209606fbcbcdd7a7b4b73acf999`。下表使用 Python 3.12.3、pytest 8.3.4，以 `python -m pytest -q` 加所列路徑執行。最終文件版的 SHA、Antigravity 獨審與 CI 以本卡 handoff 和 PR 為準。

| 觸發與驗收 | 原始碼與測試依據 | 基線 → 實作結果 | 範圍與限制 |
| --- | --- | --- | --- |
| 兩來源一真一假，單改彙總為假或單改唯一真證據為假 | calculate_observations → record_observation，[單元測試](../../../tests/full_v1/improvement/test_observation_promotion_binding.py) 的 test_reject_before_hash_and_write | 基線 case、order 各兩種修改均進 create_insight 一次。修正後四種都拒絕，雜湊與寫入各零次 | 合成來源，僅模擬寫入，追蹤真實雜湊呼叫 |
| 缺欄、數字、字串、空值，首筆為真時次筆仍須核對 | validate_source_binding，同檔測試 | 含上一列及正例，`tests/full_v1/improvement/test_observation_promotion_binding.py --tb=line` 基線退出 1，20 敗、4 過。實作退出 0，24 過 | 兩版均驗證，未查外部來源 |
| 全假、混合、證據反序、單期與兩期、一般洞察 | calculate_periods、test_single_and_adjacent_periods_preserve_evidence、DEV-16 及觀察期 | `tests/full_v1/improvement tests/insight_service_test.py` 退出 0，406 過，含來源配對與觀察期兩檔 39 過 | 既有固定雜湊與新案例原序核對通過 |
| 拒絕後正常提交與重連、歷史重播 | [資料庫案例](../../../tests/db/full_v1_improvement/test_observation_promotion_binding.py) 及 test_observation_binding.py，沿用 0010、0012 | `tests/db/full_v1_improvement -rs` 本機退出 0，缺隔離資料庫 URL，19 項全略過 | PostgreSQL 結果另列 |

實作版由 [GitHub Actions 的 PostgreSQL 16 工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50600987834/job/156135632794) 執行 `pytest tests/db -v`，逐案結果與退出狀態見該工作及本卡交接紀錄。文件版執行 `python3 scripts/validate_repository.py` 退出 0，僅涵蓋靜態檢查。
