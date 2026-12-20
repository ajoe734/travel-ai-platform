# FV1-IMPROVEMENT　四面向經營分析與可驗證改善工作契約 v1

基線：`dev`（`6a6867cbe28526ad2101e762af9ad869b66cce7c`，含 #263 `FV1-IMPROVEMENT-DEV-17` 及既有 `ENG-11`、`DEV-2`～`DEV-16`）。對應 `docs/architecture/travel-ai-operating-heart/12-first-release-complete-system.md`（F09、UI-13～15、J-12／13、V1-AT-037～042、048、056）。

本模組只在既有 `services/insights/`、`db/repository/insight_repository.py`、`specs/full_v1/improvement/`、`tests/full_v1/improvement/`、`tests/db/full_v1_improvement/` 內擴充，未修改 migration 或既有 `_result_hash`、`observation_window` 及 `DEV-1`～`DEV-17` 契約。

## 接回邊界與模組

| 模組 | 職責 | 主要入口 |
| --- | --- | --- |
| [sources.py](../../../services/insights/sources.py) | 從正式帳務／訂單／退款／結算／成本（FV1-BILLING）、Work／完成證據／接手／升級（FV1-EXECUTION）、Case／客訴（FV1-CHANNELS／AFTERCARE）建立受控 `Source` 快照，並輸出分母分離的作業與客服明細 | `build_store_sources`、`build_store_sources_for_context`、`summarize_operations_breakdown`、`summarize_customer_breakdown` |
| [currency.py](../../../services/insights/currency.py) | 驗證 `FxRate`（正數十進位字串、`source_ref`、生效與到期時間、無歧義唯一配對）；無可靠匯率或缺尺度時維持原幣分開呈現，並強制不同時區分組 | `FxRate`、`summarize_currency_comparison` |
| [planning.py](../../../services/insights/planning.py) | 彙整四面向總覽（`NO_SOURCE`、`DISCONNECTED`、`SOURCE_FAILED`、`EMPTY`、`PARTIAL`、`INSUFFICIENT_SAMPLE`、`READY`），把缺口貼近受影響指標；比較改善方案與取捨警示，拒絕無支出證據的現金節省宣稱 | `build_four_axis_overview`、`ImprovementOption`、`compare_improvement_options`、`validate_cash_savings_claim` |
| [review.py](../../../services/insights/review.py) | 將實際執行證據（Work 狀態、任務、各渠道 `LIVE`/未完成進度、授權模式）與觀察期前後比較分離並結合，標示干擾因素與 `OBSERVED_CHANGE_ONLY_NO_CAUSAL_CLAIM` | `build_effect_review`、`ATTRIBUTION_LIMIT` |
| [workflow.py](../../../services/insights/workflow.py) | 建立持久 `Work`、`WorkPlan`、`WorkContext` 與 `change_proposal`；以 `idempotency_key_record`（`improvement.launch_work`）去重。政策涵蓋且無商業承諾異動／無缺料時走 `try_issue_policy_covered_authorization` 並建立綁定 `AuthorizationUse` 的 `ExecutionTask`；超範圍則保留已準備資料與缺料清單，建立 `PENDING` `DecisionRequest` 並將 `Work` 轉為 `WAITING_DECISION`。提供版本鎖定的追問與有來源答覆，以及成效回顧 | `StoreImprovementAuthority`、`launch_improvement_work`、`record_followup_question`、`record_followup_answer`、`review_improvement_effect` |
| [insight_repository.py](../../../db/repository/insight_repository.py) | 租戶隔離（RLS + `fv1_store_guard`）的截止點快照讀取、啟動冪等鎖、提案執行狀態與討論讀取 | `read_improvement_order_rows`、`read_improvement_work_rows`、`read_improvement_case_rows`、`lock_launch_idempotency`、`record_launch_idempotency`、`read_proposal_execution_state`、`list_proposal_discussion` |
| [service.py](../../../services/insights/service.py) | `InsightService` 門面轉接上述工作流方法，保留既有 `ENG-11`、`DEV-2`～`DEV-17` 方法簽名與行為 | `InsightService.launch_improvement_work`、`record_followup_question`、`record_followup_answer`、`review_improvement_effect` |

## 關鍵不變條件

- **跨渠道同單去重與時區／幣別**：`platform:billing` 的 `Order` 以正式 `order_record.id` 作為 `verified_order_id`，與外部 OTA／PMS 快照共用 `calculate_observations`／`calculate_periods` 去重並拒絕金額／時間／尺度衝突。不同時區永不合併；缺少或過期／歧義匯率時 `presentation_mode = "SEPARATE_BY_CURRENCY"` 且 `converted_total = None`。
- **已知成本後貢獻與現金節省**：`INCOMPLETE` 或跨幣別成本保留缺口並列入 `missing_costs`，不補零也不稱淨利；不互相取代的已知 `ACTUAL` 成本仍可列入 `known_cost`／後貢獻，但 `complete=false`。`ESTIMATED` 只列 `estimated_cost`／`estimated_costs`，不混作已知成本；final `ACTUAL` 快照才可使該項完整。`released_capacity_minutes` 僅採 `work.timing_measured` 明確非負整數，不從等待經過時間推算，也不視為現金節省；宣稱 `verified_cash_savings_minor_units` 須附非空 `cash_savings_evidence_ref`，否則回 `CASH_SAVINGS_REQUIRES_EVIDENCE`。
- **全自動率分母與客服口徑**：排除 `DRAFT`，將人工接手（`ownership`）、升級（`escalation`）、`HUMAN`／`manual_remediation` 成本與人工發布回報（`publication.reported`）保留在分母並排除於分子。客訴未結案或重開一律為未解決；沉默／無結果維持 `None`，不推定滿意。
- **授權邊界與觀察期**：`commercial_commitment_change=True`、缺素材權利或持續政策不涵蓋／額度耗盡時，絕不建立寫入 `ExecutionTask`，只建立 `DecisionRequest` 並將 `Work` 置為 `WAITING_DECISION`。追問與答覆鎖定 `expected_revision`，事實必含 `source_ref`，假說不得偽裝為事實。觀察期比較保留 `causality = "not_established"` 與 `attribution_limit = "OBSERVED_CHANGE_ONLY_NO_CAUSAL_CLAIM"`。

## §0.7 驗收與證據

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| V1-AT-037、038：四面向重算、跨渠道去重、缺成本與跨幣別／時區 | `sources.py`、`currency.py`、`insight_repository.py`；既有 `improvement_metrics.py` | 既有模組僅接收呼叫端傳入之記憶體 `Source`，無 DB 帳務／工作／案件映射與 FX 換算依據。新增後於單測與 PG 整合案例驗證去重、缺成本、原幣分離與有效匯率換算 | 本機 `test_currency_comparison.py`、`test_improvement_workflow.py`（隨 `tests/full_v1/improvement` 共 415 過、18 subtests 過）；PG `test_four_axis_db_sources_dedupe_and_gaps`（待本 PR hosted CI 驗證） | 匯率與外部 OTA／PMS 快照採合成資料，未接正式銀行匯率或真實渠道 API |
| V1-AT-042、056：工時釋放不當現金節省、全自動率排除人工補救且列分母 | `sources.py::summarize_operations_breakdown`、`planning.py::validate_cash_savings_claim`、`compare_improvement_options` | 既有僅有單指標 `released_minutes` 欄位，無作業明細拆解與現金節省證據閘門。新增後無證據宣稱現金節省即拋 `CASH_SAVINGS_REQUIRES_EVIDENCE`，人工接手／升級／`HUMAN` 成本均留分母 | 本機 `test_planning_and_review.py`、`test_improvement_workflow.py`（通過）；PG `test_four_axis_db_sources_dedupe_and_gaps`（待本 PR hosted CI 驗證） | 作業時間來自合成 `work.timing_measured` 事件，未接正式追蹤器 |
| V1-AT-039、040、J-12、J-13：政策內建立持久 Work、超範圍只要求具體商業決定、追問與暫不採用 | `workflow.py::launch_improvement_work`、`record_followup_question`、`record_followup_answer`、`insight_repository.py` | 既有 `InsightService` 須由呼叫端手動建 Work 與決策，無冪等啟動與授權分流。新增後政策內建立綁定 `AuthorizationUse` 之 `ExecutionTask` 且重播不重複，超範圍與額度耗盡轉 `WAITING_DECISION` 並準備缺料紀錄 | 本機 `test_improvement_workflow.py`（通過）；PG `test_policy_covered_work_vs_commercial_decision_and_idempotency`、`test_followup_revision_defer_publication_and_effect_review`（待本 PR hosted CI 驗證） | 身分權限委由測試替身 `StoreImprovementAuthority`，真實發布渠道採 `OtaDelayedPublicationMock` |
| V1-AT-041、048、UI-13～15：狀態區分、同期促銷與成效回顧不冒稱因果 | `planning.py::build_four_axis_overview`、`review.py::build_effect_review`、`workflow.py::review_improvement_effect` | 既有僅有 `get_observation_window` 原始列。新增四面向總覽狀態分類與成效回顧，區分執行與觀察狀態，同期促銷標示 `OBSERVED_WITH_CONFOUNDERS`，全路徑維持 `causality="not_established"` | 本機 `test_planning_and_review.py`（通過）；PG `test_followup_revision_defer_publication_and_effect_review`（待本 PR hosted CI 驗證） | 本機 VM 無 PostgreSQL、無瀏覽器／UI 執行環境，前端 UI-13～15 畫面與真實外部驗收維持待驗 |
| 退修 1／V1-AT-041、048：空白基準期與 USD 同時比較時排序故障 | `review.py::_build_comparisons`；正式鏈 `observation_window.observations → build_effect_review` | 舊候選 `1bb8e1e9c305c02b656a22ef73d3a216d9a5d717`：UTC 2026-01-02 至 03、minimum_sample=1，前一天無單、觀察期 USD 100、來源更新 01-04，`sorted` 比較 `(None, None)` 與 `(USD, usd-v1)` 觸發 `TypeError`。修正 `fe8c1ff45e7384f46c1932a83367ac140611c475`：空白與 USD 分開保留，皆標缺期且 `comparable=false`，不補零；同一正式鏈另驗 USD 正向與 TWD 負向金額差 | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests/full_v1/improvement/test_planning_and_review.py -q`，修正版 `6 passed`、`0.19s`、exit 0；案例：`test_effect_review_keeps_blank_currency_periods_and_compares_each_currency_direction` | 合成快照；未接真實 OTA／PMS 或 UI runtime |
| 退修 2／V1-AT-042、056：不等分母的完成／全自動率被當成件數差 | `review.py::_build_comparisons`；`resolution_rate`、`fully_automated_rate` | 舊候選 `1bb8e1e9c305c02b656a22ef73d3a216d9a5d717`：Case 基準 8/10、觀察 9/20 輸出 `delta=+1`。修正 `fe8c1ff45e7384f46c1932a83367ac140611c475`：保留兩側分母與 `count_delta=+1`，但 `delta=-35`、`delta_unit=percentage_points`；零分母維持 `delta=null` 並標 `zero_denominator` | 同上命令，案例：`test_effect_review_rate_delta_uses_each_period_denominator`，兩個 rate metric 與零分母皆通過 | 比率為合成快照；PG 成效回顧案例仍待 hosted PostgreSQL |
| 退修 3／V1-AT-037：同單 ACTUAL 成本被 INCOMPLETE 或 ESTIMATED 覆蓋 | `sources.py::_build_order_rows → improvement_metrics.calculate_observations`；參照 `services/billing/reconciliation.py`、migration `0013_billing_settlement_cost` | 舊候選 `1bb8e1e9c305c02b656a22ef73d3a216d9a5d717`：USD 100 同單 `MODEL ACTUAL 20` 加無金額／幣別的 `INCOMPLETE` 得 `known_cost/value=null`；僅 `ESTIMATED 20` 又被當成已知且完整。修正 `fe8c1ff45e7384f46c1932a83367ac140611c475`：前者為 `known_cost=20`、後貢獻 80、`missing_costs.model=1`、`complete=false`；估算只列 `estimated_cost=20`，final ACTUAL 才完整，另驗異幣缺口 | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests/full_v1/improvement/test_improvement_workflow.py -q`，修正版 `3 passed`、`0.17s`、exit 0；案例：`test_order_cost_status_keeps_actual_components_and_marks_incomplete_or_estimated_gaps` | 來源 builder／計量函式為合成資料；正式 PostgreSQL schema/repository 測試待 hosted CI |

- 本機非 DB 完整回歸與靜態檢查結果：
  - `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests/full_v1/improvement tests/insight_service_test.py -q`：`419 passed, 18 subtests passed`（exit 0；退修候選 `fe8c1ff45e7384f46c1932a83367ac140611c475`）。
  - `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests/db/full_v1_improvement -q -rs`：`22 skipped`（exit 0，本機 VM 未設定 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`）。
  - `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests --ignore=tests/db -q --tb=line`：`3083 passed, 1358 warnings, 298 subtests passed`（exit 0）。
  - `python3 scripts/validate_repository.py`：`passed`（12 original files、874 local documentation links、5 JavaScript scripts，exit 0）。
  - `git diff --check origin/dev`：exit 0。
  - hosted PostgreSQL 16 CI 結果將在 PR 建立並執行完成後補註於本節。
