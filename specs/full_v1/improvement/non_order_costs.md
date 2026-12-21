# 未成交與人工補救成本的改善指標

本文件屬 `FV1-IMPROVEMENT-COST-DEV`，接回母卡
`FV1-IMPROVEMENT-COST` 的渠道耗用映射、授權形成 Work 與完整重播；不代表外部
供應商、渠道或正式費率已驗證。

## 口徑

`operational_cost_record` 可合法沒有 `order_id`：未成交、失敗、取消與人工補救皆可能
如此。`read_improvement_order_rows` 在同一租戶、`as_of` 截止點取得該正式列，
`build_store_sources` 把它轉為同一 `platform:billing` order source 內的 `NonOrderCost`。
它不是合成的零金額訂單：

- `calculate_periods` 與 `calculate_observations` 將 ACTUAL 金額依
  `(currency, currency_scale_ref)` 加入 `known_cost_contribution` 的已知成本；Revenue
  與訂單分母仍只來自正式 `Order`。
- `ESTIMATED` 只出現在 `estimated_cost`，`INCOMPLETE` 仍是缺件，絕不補零。無幣別的
  INCOMPLETE 不猜測幣別；所有可列幣別貢獻皆標
  `non_order_currency_unknown`、`partial=true`，不宣稱完整淨利。
- coverage 保存 `non_order_cost_source_ids`、補正的
  `non_order_cost_corrections` 與無幣別缺件來源。成本的 `id`、`case_id`、outcome、人工
  補救旗標及 `supersedes_cost_id` 不被拋棄。
- `read_improvement_order_rows` 在 `as_of` 前保留 INCOMPLETE 與其 ACTUAL 補正的不可變
  歷史；`calculate_periods` 才以每一期的排他上界判定補正是否已生效。故 2/2 00:00 的
  ACTUAL 不得抹掉 2/1 的缺件，2/2 起才取代原列。沒有正式 supersedes 關係的同類耗用
  不去重。
- 成交訂單的 `Order.cost_records` 保留正式成本 `id`、發生時間、狀態、幣別精度與
  `supersedes_cost_id`；Profit coverage 輸出 `order_cost_source_ids` 與
  `order_cost_corrections`。payment allocation 不把 order-scoped 成本分攤或重複計入。
  若已成交訂單附帶異幣別或異精度的正式 `ACTUAL`／`ESTIMATED` 成本，不進行換匯，
  亦不將該筆成本 ID 掛到訂單單位；訂單在該期被量測時保留對應 `*_currency_mismatch`
  與 `partial=true`，該筆正式耗用則依其自身 `(currency, currency_scale_ref)` 與
  `occurred_at` 單列一次，訂單分母為 `0`、貢獻 `value=null`，保留來源 ID 與補正鏈。
  若該期僅有異單位 `cost_only` 載體而無同單位訂單量測，不產生虛構的訂單單位列。
  摘要去重僅限於可解釋該本幣摘要的同單位未取代正式證據；異單位或已被取代的正式紀錄不得清除獨立的本幣 PMS 摘要。

這保留 `cost_summary_by_outcome` 的相同更正語意，且不另設平行成本報表或重收業務費。
人工補救是否排除全自動成功，仍由 `read_improvement_work_rows` 的 HUMAN／
`manual_remediation` 訊號處理，沒有被成本彙總改寫。

## 驗收與證據

| 驗收情境 | 正式路徑與修正位置 | 基線 → 修正版 | 命令與結果 | 未驗項 |
| --- | --- | --- | --- | --- |
| 僅有未成交人工成本時不遺失 | `insight_repository.read_improvement_order_rows` → `sources._build_order_rows` → `calculate_observations` | 基線僅以 `cost.get("order_id") is not None` 填入 `costs_by_order`，故 `order_id=NULL` 永遠無輸出列；修正版保留 `NonOrderCost` | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests/full_v1/improvement/test_non_order_costs.py tests/full_v1/improvement/test_improvement_workflow.py -q`：12 passed，exit 0 | 本機沒有 PostgreSQL URL；DB 由 hosted CI 複驗 |
| 成交分母、未成交補救與更正 | 同上；`NonOrderCost` 的 source id／supersedes coverage | 一筆成交 TWD 100 加未成交 HUMAN 50 與補正 7：訂單分母維持 1、known cost 57、補正關係可追溯 | 同上第一例 | 未驗真實渠道耗用映射 |
| 缺價不填零或宣稱完整 | `NonOrderCost(cost_status=INCOMPLETE)` → `_measures`／`_group_metrics` | 無幣別缺價不配置至任一貨幣；已知 TWD contribution 保留缺件、`partial=true` | 同上第二例 | 未驗正式供應商帳單 |
| 同租戶、截止時間與 `cost_summary_by_outcome` | `tests/db/full_v1_improvement/test_non_order_costs.py` 走正式 schema、repository 與 StoreSession | 同租戶 final 取代原 INCOMPLETE；另一租戶不可讀 | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests/db/full_v1_improvement/test_non_order_costs.py -q -rs`：2 skipped，因未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL` | PostgreSQL 及 hosted CI pending |
| 退修①：跨期補正不改寫基期 | `read_improvement_order_rows` → `_build_order_rows`／`NonOrderCost` → `calculate_periods` | 舊候選 `13f373d` 的全域 as_of 過濾令 2/1 `complete=true`、`missing_costs={}`；修正版在同一正式 builder→calculator 路徑以 2/1 成交 100、成交成本 11、未成交 INCOMPLETE，及 2/2 00:00 ACTUAL 7 補正，得到 2/1 `partial=true` 並保留缺件，2/2 known cost 7、orders 0 | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests/full_v1/improvement/test_non_order_costs.py tests/full_v1/improvement/test_improvement_workflow.py -q`：14 passed，exit 0 | 本機未設 PostgreSQL URL；相同情境已擴入 PG test，待 hosted CI |
| 退修②：成交成本 ID／補正鏈 | `Order.cost_records`、`_effective_order_costs`、Profit coverage | 舊候選只以 kind 合計，`paid-final`／`paid-incomplete` 關係消失；修正版 coverage 留 `order_cost_source_ids=[paid-final]` 與 `order_cost_corrections`，不增加訂單分母 | 同上；混合成交／未成交案例走正式 builder 與計量函式 | 未驗真實渠道耗用映射 |
| 退修③：純未成交、估算與精度 | `NonOrderCost` → `calculate_observations` | 無訂單的 TWD ACTUAL 7 與 USD `usd-v2` ESTIMATED 3 分幣別／精度輸出，兩者 orders 均為 0，estimate 保持 partial | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests/full_v1/improvement -q`：412 passed、9 subtests passed，exit 0；兩個同名檔案併跑採 `--import-mode=importlib`：4 passed、1 skipped | DB skip 原因同上；未跑真實外部 |
| 退修④：成交成本跨期、required kind 與 replica | `calculate_periods` 的成本專用載體、`_effective_order_costs`、`_unique_rows` | `ffc5921` 將 2/2 成交成本遺失（或在 2/1 回寫），全快照 HUMAN 令 2/1 誤稱 complete，且 replica 排序可清掉成本 ID；修正版在正式 builder → calculator 路徑中於 2/2 記入 final 11、分母 0、保留 final→missing，2/1 保留 HUMAN 缺件；required HUMAN 在不同 `as_of` 一致；兩種 replica 排序合併相同正式 cost ID 並拒絕同 ID 衝突 | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest --import-mode=importlib tests/full_v1/improvement tests/db/full_v1_improvement/test_non_order_costs.py -q -rs`：415 passed、9 subtests passed、2 skipped，exit 0；兩個 skip 為無 PG URL；PG 測試擴充為同一正式 schema/repository 對帳 | 本機 PostgreSQL/hosted CI pending，未跑真實外部 |
| 退修⑤：付款日期、同窗補正與多付款未分攤成本 | `calculate_periods` → `_order_cost_carriers`／`_effective_order_costs` → `_measures` | `3be201c` 對付款日在 2/2、成本發生在 2/1 的單一訂單，在 2/1 carrier 與 2/2 訂單重複計 11；同窗 `final → missing` carrier 又把原缺件留下；多付款 allocation 則把全部正式成本排除。修正版以成本 `occurred_at` 的上下界作為唯一耗用窗口，carrier 保留同一 order 的完整更正鏈，且將未正式分攤的多付款成本只以零分母 carrier 計一次；付款訂單分母不變，`payment_cost_allocation` 仍明示缺口 | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest tests/full_v1/improvement/test_non_order_costs.py -q`：基線新增三例 7 passed、3 failed；修正版 10 passed，exit 0 | 本機 PostgreSQL/hosted CI pending，未跑真實外部 |
| 退修⑥-①：未收款／取消訂單的人工作業成本 | `read_improvement_order_rows` → `sources._build_order_rows` → `calculate_observations`／`calculate_periods` | 審查候選 `c07c353` 在 as_of `2026-02-02T00:00:00Z` 沒有正額 payment 時跳過整筆 order，且只將 `order_id=NULL` 轉為 `NonOrderCost`；兩種 date basis 都成為 `known_cost=None`、IDs 空。修正版將尚無正額收款（含取消）的 order-linked 正式成本保留為零訂單分母成本，不產生收入或淨利；付款在下一快照可見後，同一成本回到正式 Order cost，仍只計一次 | `tests/full_v1/improvement/test_non_order_costs.py::test_unpaid_or_cancelled_order_cost_is_measured_without_a_sale_until_payment` 以 order/payment basis、`build_store_sources → calculate_observations` 驗證 2/2 前 `known_cost=11`、orders=0、ID=`human-11`，以及 2/3 付款後追溯；`tests/db/full_v1_improvement/test_non_order_costs.py::test_unpaid_order_cost_is_visible_before_capture_without_a_sale` 走正式 repository／`cost_summary_by_outcome` 對帳 | 本機無 PostgreSQL URL，新增 PG 例未執行（skip）；hosted CI、真實外部 pending |
| 退修⑥-②：同單跨來源的獨立估算 | `_unique_rows` → `_effective_order_costs` → `_measures` | 審查候選 `c07c353` 在一個來源有 MODEL ACTUAL 20、另一來源只有 MODEL estimate 7 時，以同名 kind 清除所有摘要，合併結果誤稱 `complete=true`。修正版僅以相同正式 status 去除相容摘要；ACTUAL 不移除獨立 ESTIMATED，正式 CostRecord ID 仍去重 | `tests/full_v1/improvement/test_non_order_costs.py::test_replica_estimate_stays_partial_beside_an_independent_formal_actual` 只 mock repository，實跑 builder→observations→periods，單獨 PMS 及 ref `aaa`／`zzz` 合併均為 `known_cost=20`、`estimated_cost=7`、orders=1、`complete=false` | 本項為受控來源／計算器單元驗證；無獨立 PostgreSQL 外部來源 estimate schema，真實供應商與 hosted CI pending |
| 退修⑦-①：未收款與收款快照的同一正式成本 | `sources._build_order_rows` 的 `NonOrderCost` → `calculate_periods` 的 `_deduplicate_order_cost_representations` | 審查候選 `a10eba9` 將未收款快照的 `human-11` 視為 `NonOrderCost`，又從收款快照的 `Order.cost_records` 計入，合併成 known cost 22。修正版依完整正式成本欄位核對同 ID 後只保留 Order 表示；欄位不一致拒絕，不靜默吞掉 | `test_unpaid_and_paid_snapshots_share_one_formal_cost_id` 只 mock repository，走 builder→periods；order/payment basis、carrier、ref `aaa`／`zzz` 都只得 known cost 11，order basis 的 value=89、orders=1；衝突記錄 raise | 本機沒有 PostgreSQL URL；此跨快照場景尚待 hosted PostgreSQL／CI |
| 退修⑦-②：獨立缺件不能被另一來源的更正鏈清除 | `_unique_rows` → `_effective_order_costs` | `a10eba9` 以全歷史的 INCOMPLETE kind 清除合併後所有同名 `missing_costs`，使 PMS 的獨立 MODEL 缺件被 billing 的 `old → final` 清掉而誤稱完整。修正版僅讓顯式 `supersedes_cost_id` 結束正式紀錄，不推定另一來源摘要相同 | `test_independent_missing_summary_survives_formal_correction_history` 分別驗證無補正的 billing＋PMS 與含 `old → final` 的 billing；ref `aaa`／`zzz` 均得 known cost 20、missing `{model: 1}`、partial、covered=0，純 billing 已補正仍 complete | 本項為受控來源／計算器單元驗證；獨立 PMS 缺件尚無對應正式 PostgreSQL 多來源 schema，hosted CI pending |
| 退修⑦-③：跨來源同名正式摘要不得改寫 PMS 缺件 | `sources._build_order_rows` 的來源標記 → `_unique_rows` → `_effective_order_costs` | 審查候選 `8e06a9b` 合併時把同名 `formal_summary_missing_costs` 與 `missing_costs` 各自聯集；其後任一正式 INCOMPLETE 歷史都能清掉 PMS 的獨立缺件。修正版在來源列先分開摘要與獨立缺件，合併時保留獨立 provenance，再按期只去除可由正式紀錄解釋的摘要 | `test_independent_missing_is_not_reclassified_by_another_source_formal_summary` 以 2/1 ACTUAL 20、2/2 INCOMPLETE old（無 supersedes）及 PMS MODEL 缺件驗證 billing 單獨完整、合併後 ref `pms`／`aaa` 均為 missing `{model:1}`、covered=0、partial；`test_old_replica_does_not_clear_independent_missing_after_formal_correction` 再加入 09:45 僅含 old 的 replica，驗證正式 old→final 歷史不影響 PMS 缺件 | 本機沒有跨來源正式 PostgreSQL schema；受控 builder→period calculator 回歸已覆蓋，hosted CI／PG pending |
| 退修⑧：cost-only 載體不得繼承排序第一筆快照的缺件 | `calculate_periods` → `_order_cost_carriers` → `_effective_order_costs` | 審查候選 `5e4ac46` 以第一筆 `Order` 作 carrier template，雖清空 `missing_costs`／`required_cost_kinds`，卻保留 `independent_missing_costs`；同一 2/1 MODEL 3、required HUMAN 的先期快照，與 2/2 HUMAN 11 正式事件合併時，僅交換 replica ref `aaa`／`zzz` 就會使 2/2 缺件在 `{human:1}` 和 `{}` 間變動。修正版將 cost-only carrier 限定為本期正式事件：清除原訂單摘要、required 與獨立缺件，以及不屬成本事件的 payment/refund 缺口；原期則仍由正常 Order row 保留其 required／PMS 缺件 | `test_required_cost_kind_is_rechecked_at_each_period_cutoff` 對 `aaa`／`zzz` 均驗證 2/1 仍 missing HUMAN、known MODEL 3；2/2 僅含 HUMAN ACTUAL 11 時缺件皆 `{}`，本期 HUMAN INCOMPLETE 對照則皆 `{human:1}`。`test_order_cost_records_survive_replica_deduplication_in_both_source_orders` 已歸位普通單一付款 replica 斷言（兩種 ref） | 受控 builder→period calculator 回歸；本機 PostgreSQL URL 未設，hosted PG／CI pending |
| 退修⑨-①：同成交期正式快照先合併事件、再解釋摘要 | `sources._build_order_rows` → `_unique_rows` → `_effective_order_costs` | 審查候選 `8efe626` 的 2/1 10:00 cost 3 與 12:00 HUMAN 11，兩個不同正式 ID 同時可見時先比較子集／全集 `costs`，HUMAN ACTUAL 直接拋 `conflicting order costs`。修正版先以完整 immutable CostRecord ID 核對（同 ID 異內容仍拒絕），同 status／kind 有正式事件時才把不同摘要視為落後快照；沒有正式事件依據的摘要衝突仍拒絕 | `test_formal_cost_events_resolve_stale_summary_conflicts_before_merging` 對 ACTUAL、ESTIMATED 和 ref `aaa`／`zzz` 均驗證兩個 IDs、成本 14、分母 1；ACTUAL covered=1，ESTIMATED 保持 partial。`test_conflicting_summary_without_formal_cost_evidence_is_rejected` 驗證不帶 CostRecord 的 3／11 仍 raise | 受控 builder→period calculator 回歸；本機 PostgreSQL URL 未設，hosted PG／CI pending |
| 退修⑨-②：required 缺件必須按合併後正式事件重算 | `sources._build_order_rows` 的 required provenance → `_unique_rows` → `_effective_order_costs` | 審查候選 `8efe626` 把先期尚未符合的 required HUMAN 寫入 `independent_missing_costs`，故 10:00 MODEL 3 與 12:00 HUMAN 11 合併後仍有 `{human:1}`、covered=0。修正版將 required 規則與真正獨立 PMS 缺件分開；每一期以已合併的正式事件判定 required，正式 INCOMPLETE 與原期缺件仍保留 | `test_required_cost_kind_is_recomputed_from_merged_formal_events` 對 ref `aaa`／`zzz` 驗證先期 source 仍 `{human:1}`，合併期則 known cost 14、value 86、IDs `[first, second]`、missing `{}`、covered=1 | 受控 builder→period calculator 回歸；本機 PostgreSQL URL 未設，hosted PG／CI pending |
| 退修⑩：正式來源不能替無 ID 的 PMS 摘要背書 | `_unique_rows` 的逐來源 summary declaration／`CostRecord` | 審查候選 `3dd99ec` 對正式 HUMAN ACTUAL 3、PMS-only HUMAN 摘要 11／17，會因 `ref=aaa` 靜默輸出 known 3、完整率 100%，但 `ref=zzz` 才拋 `conflicting order costs`；正式 ID 3 無法證明 11 或 17 是落後快照。修正版逐一保存來源的摘要金額及其是否由**同一來源**的 immutable CostRecord 完整解釋；只有衝突雙方各自都有正式依據時才允許不同摘要，否則任一排序拒絕。正式 ACTUAL 與獨立 ESTIMATED 仍是不同會計主張，不互相清除 | `test_unlinked_pms_summary_conflicts_even_when_a_formal_event_has_same_kind` 對 ACTUAL、ESTIMATED 各自驗證：正式 3 加 PMS 11／17 與僅 PMS 11 加正式 3，在 `aaa`／`zzz` 均 raise；`test_mixed_formal_and_pms_summary_statuses_remain_distinct_in_both_orders` 對 ACTUAL/ESTIMATED 混合與兩種排序保留 known/estimated，且 `partial=true`。既有 `test_formal_cost_events_resolve_stale_summary_conflicts_before_merging`、同 ID 異內容拒絕、required/PMS 缺件回歸仍執行 | 受控 builder→period calculator 合成資料；本機 PostgreSQL URL 未設，hosted PG／CI、merge、真實外部 pending |
| 退修⑪：PG 未收款快照使用有效 UTC 截止時間 | `tests/db/full_v1_improvement/test_non_order_costs.py::test_unpaid_order_cost_is_visible_before_capture_without_a_sale` → `build_store_sources_for_context` → `parse_timestamp` | 候選 `b202c49` 將兩個 `date.isoformat()` 直接給正式時間解析器；在 repository 查詢前即因缺 UTC offset 拋 `ValueError`，PG 啟用時無法驗證成本與分母。修正版明確以 `datetime.combine(..., time.min, timezone.utc)` 建立次日與隔日零點，保留嚴格 offset 驗證，不放寬 production parser | 此 PostgreSQL 回歸走正式 schema／repository；2/2T00:00:00+00:00 前確認 `known_cost=11`、orders=0、`non_order_cost_source_ids=[cost id]`，2/3T00:00:00+00:00 付款快照確認同一成本轉為 `order_cost_source_ids` 且 orders=1；`cost_summary_by_outcome` 仍為 ACTUAL TWD 11。最小舊版重現為 date-only `as_of='2026-02-02'`／`'2026-02-03'` 得 `ValueError ... is missing a UTC offset` | 本機未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，故 PG case 預期 skip；hosted PG／CI、merge、真實外部 pending |
| Hosted PG 退修（run 50715169897） | `tests/db/full_v1_improvement/test_improvement_end_to_end.py::test_four_axis_db_sources_dedupe_and_gaps`（行 171–206）；`build_store_sources` → `calculate_observations` | 候選 `d78b864` hosted PG run `50715169897`／job `156494548544` 唯一失敗：`test_improvement_end_to_end.py:202` 期望 `prof_twd["numerator"]["value"] == 900`，實得 `850`（未納入 `c_rescued` 未成交 `HUMAN`／`ACTUAL` TWD `50`）。修正版在擴權後綁定 `human_cost_id`，將期望更新為 `850`（`1000 - 100 - 50`），並明斷言 `known_cost == 150`（只計一次）、`denominator == 1`、`coverage["non_order_cost_source_ids"] == [human_cost_id]`、`missing_costs == {"fulfillment": 1, "model": 1}`；保留 `ops_row.numerator.value == 1`、`manual_recovery_excluded_count == 1` 等既有斷言 | 本機合成正式路徑 probe（僅 mock `read_improvement_order_rows`）：`value=850`、`known_cost=150`、`denominator=1`、`non_order_cost_source_ids=['cost-human-50']`、`missing_costs={'fulfillment': 1, 'model': 1}`（exit 0，`PROBE_OK`）。目標 PG 檔 `PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider tests/db/full_v1_improvement/test_improvement_end_to_end.py -q -rs`：3 skipped、9 warnings（exit 0，缺 PG URL）。完整 improvement 回歸 `PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider --import-mode=importlib tests/full_v1/improvement tests/db/full_v1_improvement/test_non_order_costs.py tests/db/full_v1_improvement/test_improvement_end_to_end.py -q -rs`：437 passed、6 skipped、9 warnings、9 subtests passed（exit 0）。`python3 scripts/validate_repository.py`、`git diff --check`、`git diff --check origin/dev...HEAD` 均 exit 0 | 本機未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，故 DB 測試在本機為 skip，非 PG 驗收通過；新 SHA 的 hosted PostgreSQL CI、Codex 重新獨審、merge 與真實外部整合仍 pending，不沿用 `d78b864` 舊核准 |

本輪候選前的窄範圍重現為：`PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider --import-mode=importlib tests/full_v1/improvement/test_non_order_costs.py -q`，18 passed，exit 0。完整受影響範圍為：`PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider --import-mode=importlib tests/full_v1/improvement tests/db/full_v1_improvement/test_non_order_costs.py -q -rs`，426 passed、9 subtests passed、3 skipped（未設定 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`），exit 0；`python3 scripts/validate_repository.py`、`git diff --check origin/dev...HEAD` 均 exit 0。

前輪本機驗證為：`tests/full_v1/improvement` 加本檔 DB scope 421 passed、9 subtests
passed、3 skipped（本輪新增一個 PostgreSQL 例）；`tests --ignore=tests/db` 3262 passed、407 subtests passed 是前一候選 `c07c353` 的結果，不能作為本輪候選的完整回歸證據；
`python3 scripts/validate_repository.py` exit 0。全套非 DB 測試沿既有預設 import mode；以
`--import-mode=importlib` 收集全套會觸發既有裸模組匯入錯誤，非本次變更所致。所有案例只使用合成 UUID、金額與來源
資料；未啟動產品 server、未連接支付、渠道或真實供應商。
本機 DB test 的 skip 是環境限制而非 PostgreSQL 驗收通過；repository-validation 的 non-DB
workflow 與 DB workflow 原本分開收集，若要在單一 pytest 命令同時收集兩個同名
`test_non_order_costs.py`，使用 `--import-mode=importlib`，避免 Python basename import
mismatch，未改動全域 pytest 收集設定。

退修⑧修正版於本機以 `PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider
--import-mode=importlib tests/full_v1/improvement/test_non_order_costs.py -q -rs` 得 21 passed；以相同
解譯器執行 `tests/full_v1/improvement tests/db/full_v1_improvement/test_non_order_costs.py -q -rs` 得
429 passed、3 skipped、9 subtests passed，exit 0。三個 skip 都是未設定
`ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`；`python3 scripts/validate_repository.py` 與
`git diff --check origin/dev...HEAD` 均 exit 0。這些是合成資料／本機靜態證據，hosted PostgreSQL、
CI、merge 及真實外部仍未驗。

退修⑨修正版於本機以 `PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider
--import-mode=importlib tests/full_v1/improvement/test_non_order_costs.py -q -rs` 得 25 passed，exit 0；
以相同解譯器執行 `tests/full_v1/improvement tests/db/full_v1_improvement/test_non_order_costs.py -q -rs`
得 433 passed、3 skipped、9 subtests passed，exit 0。三個 skip 都是未設定
`ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，不是 PostgreSQL 驗收通過；
`python3 scripts/validate_repository.py` 與 `git diff --check origin/dev...HEAD` 均 exit 0。這些是
合成資料／本機靜態證據；hosted PostgreSQL、CI、merge 與真實外部仍未驗。

退修⑩的最小範圍命令為 `PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider
--import-mode=importlib tests/full_v1/improvement/test_non_order_costs.py -q -rs`，修正版為
29 passed，exit 0。上述 `3dd99ec` 基線失敗行為來自 reviewer 以同一正式 builder→calculator
probe 實跑（`aaa` 靜默完整、`zzz` 衝突）；新回歸將該 probe 的兩種排序、ACTUAL 與 ESTIMATED
都固定於受控測試。本候選同步 `origin/dev` 後的完整受影響範圍為
`PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider --import-mode=importlib
tests/full_v1/improvement tests/db/full_v1_improvement/test_non_order_costs.py -q -rs`：437 passed、
9 subtests passed、3 skipped（未設定 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`）；
`python3 scripts/validate_repository.py` 與 `git diff --check origin/dev...HEAD` 均 exit 0。這些不把
PostgreSQL skip、hosted CI、merge 或真實外部說成已驗。

退修⑪保留 production `parse_timestamp` 的 UTC offset 要求，僅校正 PostgreSQL 整合測試的
兩個 `as_of` 測試資料：原本 date-only 值在任何資料查詢前就被拒絕；改為
`2026-02-02T00:00:00+00:00`／`2026-02-03T00:00:00+00:00` 型態的 UTC 午夜後，才會走到既有
未收款 `known_cost=11, orders=0` 與付款後 `known_cost=11, orders=1` 對帳。實際日期由測試的
相對 `day` 產生。最小 parser probe 已實測 date-only 為 `ValueError`、帶 offset 的值可解析；
`tests/db/full_v1_improvement/test_non_order_costs.py::test_unpaid_order_cost_is_visible_before_capture_without_a_sale`
在本機因未設 PG URL 而正確 skip，完整受影響範圍 pytest 為 437 passed、3 skipped、9 subtests
passed，exit 0。skip 不代表 PG 驗收通過；hosted PG／CI、merge 與真實外部仍待驗。

## Hosted PostgreSQL 退修邊界（待擴權）

候選 `d78b864546446e6599712445da71ac143d81e59e` 的 Repository validation hosted PostgreSQL
run `50715169897`、job `156494548544` 已完成：`1020 passed, 1 failed`。唯一失敗是
`tests/db/full_v1_improvement/test_improvement_end_to_end.py:202` 仍斷言 TWD
`known_cost_contribution.value == 900`。該正式端對端情境已建立未成交案件
`c_rescued` 的 `HUMAN`／`ACTUAL`／TWD `50`，現行正式來源與計算入口正確得到
`850`（收入淨額 `1000` 減 commission `100` 和未成交人工補救 `50`），訂單分母仍是
`1`。這不是成本路徑漏計，而是舊期望值未把新納入的正式成本扣除。

本 task 目前的 `write_scopes` 不含該端對端測試，故在 Supervisor 擴權前不修改它；
所需修正邊界僅為更新該斷言與相鄰說明為 `850`／包含人工補救成本，並重新跑 hosted
PostgreSQL CI。此紀錄不把失敗 CI、PG skip 或未執行的真實外部驗收描述為通過。

### 擴權後修正紀錄（接續 `0b96e8c`）

Supervisor 已將 `tests/db/full_v1_improvement/test_improvement_end_to_end.py` 納入 `write_scopes`，並交由
`Antigravity` 接續 `codex2/fv1-improvement-cost-dev`（基線 `0b96e8c57994ecd97e28b68b83e777f706cbd630`，保留 PR #295 與全部歷史提交）完成修正：

- 僅更新 `test_four_axis_db_sources_dedupe_and_gaps`：綁定 `human_cost_id = _uid()` 傳入未成交 `c_rescued` 的 `HUMAN`／`ACTUAL` TWD `50` 紀錄，並將 `prof_twd` 斷言從舊值 `900` 更新為 `850`（`1000 - 100 - 50`），補齊 `known_cost == 150`（不重複計入）、`denominator["value"] == 1` 與 `coverage["non_order_cost_source_ids"] == [human_cost_id]`；保留 `missing_costs == {"fulfillment": 1, "model": 1}`、人工補救排除全自動成功（`ops_row.numerator.value == 1`、`manual_recovery_excluded_count == 1`）與其他所有既有斷言。
- 本機驗證（區分 pass／skip）：合成正式路徑 probe（僅 mock `read_improvement_order_rows`）重現 `850`／`known_cost=150`／`denominator=1`／`non_order_cost_source_ids=['cost-human-50']`／`missing_costs={'fulfillment': 1, 'model': 1}`（exit 0）；`tests/db/full_v1_improvement/test_improvement_end_to_end.py` 本機 3 skipped（無 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，exit 0）；完整 improvement 回歸（`--import-mode=importlib`）437 passed、6 skipped、9 warnings、9 subtests passed（exit 0）；`python3 scripts/validate_repository.py`、`git diff --check`、`git diff --check origin/dev...HEAD` 均 exit 0。
- 本機 skip 不代表 PostgreSQL 通過；新候選推送至 `origin/codex2/fv1-improvement-cost-dev` 後，由 hosted PostgreSQL CI（PR #295）與 `Codex` 重新獨立審查，禁止沿用 `d78b864` 舊核准。

### 同步 `origin/dev`（含 #346）與重驗紀錄

保留 PR #295 原分支 `codex2/fv1-improvement-cost-dev` 提交 `da0dd8a751f6fa653f80f25bb3d7338512cce1e9`（未以 `antigravity/fv1-improvement-cost-dev` 的 `aca58897` 覆蓋、無 rebase／force push），以一般 `--no-ff` 合併最新 `origin/dev` `c97893ae05eb906c0d5cef3c445c751b2b13d5a1`（已確認包含 `#346` 修復 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0`），合併提交 `852bcde319d5b55d4b76e97a788621fee60a7138` 零衝突，`git diff --name-only origin/dev...HEAD` 仍僅含原 task 授權的 7 個檔案。沿用 PR #325 既有規劃決策與分流定位，保留母卡 `FV1-IMPROVEMENT-COST` 逐鍵驗收。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `#293`／`#346` 語音冪等收據回歸解阻 | `connectors/idempotency.py`、`connectors/providers/controlled.py`（由 `#346` 合入 `origin/dev`，本次未改寫） | 合併前 PR #295 `da0dd8a` 的 `validate` CI run `50726937871`／job `156531815849` 失敗；合併 `c97893a`（含 `#346`）後本機全數通過 | `python3 -m unittest discover -s tests/full_v1/voice/gateway_contract`：56 passed，exit 0；`PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider --import-mode=importlib tests/full_v1/voice/gateway_contract -q -rs`：56 passed、155 subtests passed、2 warnings，exit 0；`tests/full_v1/connectors`：56 passed，exit 0；合跑兩者 112 passed、155 subtests passed、2 warnings，exit 0（Python 3.12.3／pytest 9.2.0；模擬邊界） | hosted `validate` CI 待新 SHA 推送後重跑確認 |
| 未成交成本單元與改善指標完整回歸 | `db/repository/insight_repository.py`、`services/insights/sources.py`、`services/insights/improvement_metrics.py`、`tests/full_v1/improvement/test_non_order_costs.py` | 維持既有 `da0dd8a` 實作與合併後零回歸 | `PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider --import-mode=importlib tests/full_v1/improvement/test_non_order_costs.py -q -rs`：29 passed，exit 0；`tests/full_v1/improvement`：437 passed、9 subtests passed，exit 0 | 真實外部渠道耗用映射由母卡 `FV1-IMPROVEMENT-COST` 接續 |
| 成本 `150`、貢獻 `850`、訂單分母 `1`、去重、人工補救與缺成本判定、租戶／幣別／期間隔離 | `build_store_sources`、`calculate_observations`、`calculate_periods`、`summarize_operations_breakdown`（僅 mock `read_improvement_*_rows` 讀取層，不 mock 業務邏輯） | 合併樹 `852bcde` 實跑合成 formal-path probe：TWD 收入淨額 `1000`、`known_cost=150`、`value=850`、訂單分母 `1`、`non_order_cost_source_ids=["cost-human-50"]`、`order_cost_source_ids=["cost-model-missing"]`、`missing_costs={"fulfillment": 1, "model": 1}`、`complete=false`、`partial=true`；交換 OTA 與 billing 順序結果一致（`PROF_EQ_BA=True`）；`fully_automated_rate` 分子 `1`／分母 `2`、`manual_recovery_excluded_count=1`；租戶 B 的 USD `usd-v2` `999` 不漏入租戶 A，獨立查詢時 `denominator=0`、`value=null`（不填零、不宣稱淨利）；`calculate_periods` 區分 `2026-02-01`（`850`）與 `2026-02-02`（`null`、`stale_sources`） | `PYTHONPATH=. /tmp/fvenv/bin/python - <<'PY' ... PY`：exit 0（輸出 `PROBE_EXIT=0`）；合成資料，非真實 PostgreSQL | 實際 PostgreSQL 查詢結果待 hosted PG CI 驗證 |
| PostgreSQL 整合測試（`non_order_costs`、`improvement_end_to_end`） | `tests/db/full_v1_improvement/test_non_order_costs.py`、`tests/db/full_v1_improvement/test_improvement_end_to_end.py` | 本 VM 無 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，兩檔皆正確 skip（非 PG 通過） | `PYTHONPATH=. /tmp/fvenv/bin/python -m pytest -p no:cacheprovider --import-mode=importlib tests/db/full_v1_improvement/test_non_order_costs.py tests/db/full_v1_improvement/test_improvement_end_to_end.py -q -rs`：6 skipped、9 warnings，exit 0 | 需由 PR #295 新 SHA 的 hosted `db-repository-tests` 與 `db-migration-lifecycle` 補驗 |
| 儲存庫靜態檢查與差異格式 | `scripts/validate_repository.py`、`origin/dev...HEAD` | 12 原始檔、1091 文件連結、5 JS 腳本通過；無空白／格式問題；範圍僅限 7 個 `write_scopes` 檔案 | `python3 scripts/validate_repository.py`、`git diff --check`、`git diff --check origin/dev...HEAD` 均 exit 0 | 不驗證正式後端或外部整合 |
| 獨審、hosted CI、合併與母卡驗收 | 新候選將普通推送至 `origin/codex2/fv1-improvement-cost-dev`（PR #295）並交 `Codex` 重審 | 不沿用 `da0dd8a` 的舊獨審或失敗 CI | 完整 SHA 以 git 與 handoff 紀錄為準 | `Codex` 新 SHA 獨審、完整 hosted CI（`validate`、`db-repository-tests`、`db-migration-lifecycle`）、merge SHA 與母卡 `FV1-IMPROVEMENT-COST` 外部驗收皆待完成 |

### `07a31d3` 獨審退修：收款後異幣／異精度訂單耗用按自身單位與 `occurred_at` 計列

接續 PR #295 分支 `codex2/fv1-improvement-cost-dev`（基線 `07a31d3cb6fd65c6c0013379722117cf28d7e167`，未從 `aca5889` 重做、無 reset／rebase／force push），沿用 PR #325 既有規劃決策與母卡 `FV1-IMPROVEMENT-COST` 逐鍵驗收邊界。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `07a31d3` 退修：收款後異幣／異精度人工補救金額消失 | `services/insights/sources.py`（`_build_order_rows` 的 `total_for` 先驗證所有狀態列之金額／幣別／精度，保留全部正式 `CostRecord`）；`services/insights/improvement_metrics.py`（`_effective_order_costs` 分離 `local_active` 與 `foreign_active`、加入 `include_currency_mismatch` 參數，不將異單位 ID／補正掛到訂單單位；`_measures` 依異單位自身 `(currency, currency_scale_ref)` 歸組、偵測同 ID 衝突、略過無本地事件的 `cost_only` 載體） | `07a31d3` 實跑最小重現（僅 mock `read_improvement_order_rows`，訂單維持 `CONFIRMED`，2/1 `human-11` `ACTUAL 11`，2/2 收 `TWD/twd-v1 100`，查 UTC `[2/1, 2/2)`）：`USD/usd-v2`、`TWD/twd-v2` 在 `as_of=2/3`（`order` 與 `payment` 兩種 basis）皆丟失原單位，僅剩 `TWD/twd-v1` `known_cost=null`、`missing={"human_currency_mismatch": 1}`、`order_cost_source_ids=["human-11"]`；對照 `TWD/twd-v1` 兩截點皆為 `11`。修正後重跑同 probe：兩種 basis 在 `2/2` 與 `2/3` 截點皆保留原單位 `known_cost=11`、`denom=0`、`value=null`（`2/2` 為 `non_order_ids=["human-11"]`，`2/3` 為 `order_ids=["human-11"]`、`complete=true`）；`order` basis 在 `2/3` 另留 `TWD/twd-v1` `denom=1`、`known_cost=null`、`missing={"human_currency_mismatch": 1}`、`order_ids=[]`、`partial=true`；`payment` basis 在 `2/3` 不產生虛構 `TWD/twd-v1` 列；對照 `TWD/twd-v1` 兩截點皆維持 `11` | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python - <<'PY' ... PY`（`07a31d3` 與修正後各跑一次）：均 exit 0（Python 3.12.3）；未換匯 | 未驗真實渠道耗用映射與外部帳單 |
| 同單位、跨期更正、估算、分拆付款、快照合併去重與人工補救回歸 | `tests/full_v1/improvement/test_non_order_costs.py`（新增 6 組回歸：跨 `order`/`payment` 與三單位參數化、快照合併去重與衝突拒絕、異單位 `ESTIMATED`、跨期 `INCOMPLETE→USD/usd-v2 ACTUAL` 補正鏈、雙筆分拆付款保留兩單位與 `payment_cost_allocation`、異單位人工成本排除全自動成功） | 所有既有 437 項改善指標測試零回歸，新增 13 項單元案例全數通過 | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest -q -p no:cacheprovider --import-mode=importlib tests/full_v1/improvement tests/db/full_v1_improvement -rs`：450 passed、26 skipped、9 warnings、9 subtests passed，exit 0（Python 3.12.3／pytest 9.2.0） | 26 個 skip 全屬 `tests/db/full_v1_improvement/`（本 VM 無 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`） |
| PostgreSQL 整合回歸（含新增異單位案例） | `tests/db/full_v1_improvement/test_non_order_costs.py`（新增 `test_foreign_unit_order_cost_stays_in_own_unit_before_and_after_payment`，核對 `USD/usd-v2` 11、`TWD/twd-v2` 13、`order`/`payment` basis 與 `cost_summary_by_outcome`） | 本機環境無 PostgreSQL URL，全部 DB 測試略過，非 PG 通過；明列 skip 項目：`test_improvement_end_to_end.py`（3）、`test_non_order_costs.py`（4）、`test_observation_binding.py`（3）、`test_observation_boundary_persistence.py`（1）、`test_observation_promotion_binding.py`（2）、`test_observation_result_integrity.py`（8）、`test_observation_source_binding.py`（2）、`test_observed_fact_source.py`（3），共 26 skipped | 同上 pytest 命令，`-rs` 明列原因 `ENG02_ADMIN_DATABASE_URL/DATABASE_URL is not set` | 待 PR #295 新 SHA 的 hosted `db-repository-tests` 與 `db-migration-lifecycle` 補驗 |
| 儲存庫靜態檢查與範圍確認 | `scripts/validate_repository.py`、`origin/dev...HEAD` | `12` 原始檔、`1091` 文件連結、`5` JS 腳本通過；無格式／空白問題；異動檔案皆在授權 `write_scopes` 內（7 檔） | `python3 scripts/validate_repository.py`、`git diff --check`、`git diff --check origin/dev...HEAD` 均 exit 0 | 靜態檢查不代表正式 DB、外部整合或部署通過 |
| 獨審、hosted CI、合併與母卡驗收 | 新候選普通推送至 `origin/codex2/fv1-improvement-cost-dev`（PR #295）並交 `Codex` 同版獨審 | 不沿用 `07a31d3` 舊結果 | 完整 SHA 以 git 與 handoff 紀錄為準 | `Codex` 同版獨審、hosted CI（`validate`、`db-repository-tests`、`db-migration-lifecycle`）、merge SHA 與母卡 `FV1-IMPROVEMENT-COST` 外部驗收皆待完成 |

### 退修（接續 ee225af）：限縮摘要去重至可解釋本幣摘要的同單位正式證據

接續 PR #295 分支 `codex2/fv1-improvement-cost-dev`（基線 `ee225af0ac8cb99e37a8e881ef1193c9ddba9fa3`，未從 `aca5889` 重做、無 reset／rebase／force push），沿用母卡 `FV1-IMPROVEMENT-COST` 逐鍵驗收邊界。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `ee225af` 退修：同單合併 PMS 時本幣摘要被異單位正式事件消除 | `services/insights/improvement_metrics.py`（新增 `Order.formal_explained_summaries`；抽出模組函式 `_formal_summary_explains` 檢查未取代且同 `(currency, currency_scale_ref)` 總額相符；`_unique_rows` 僅記錄被同單位正式證據解釋的 `(status, kind)`；`_effective_order_costs` 保留 `formal_names_by_status` 供 `formal_summary_missing_costs` 去重，但 `costs`／`estimates` 僅排除已解釋摘要並拒絕未解釋本幣摘要與同單位正式總額衝突；`_order_cost_carriers` 重置 `formal_explained_summaries=()`） | `ee225af` 實跑最小重現（僅 mock `read_improvement_order_rows`，UTC `[2/1, 2/2)`，`as_of=2/2 00Z`，訂單 `TWD/twd-v1` 收款 `100`、`foreign-3` `HUMAN 3`、PMS 清空 `cost_records`/`missing_costs`/`formal_summary_missing_costs` 並設 `human=11`）：PMS 單獨為 `known_cost=11`／`value=89`（或 `estimated_cost=11`）；與 billing（`ref=aaa`/`zzz`）合併後，跨 `USD/usd-v2`、`TWD/twd-v2`、`ACTUAL`/`ESTIMATED`、`order`/`payment` 共 16 組情境均保留異單位 `3`（`denom=0`）但消除本幣 `11`（`known_cost`/`value`/`estimated_cost` 均變 `null`）。修正後重跑同 probe（16 組全過、`PROBE_OK`）：本幣維持 `11`（`ACTUAL`：`known_cost=11`、`value=89`；`ESTIMATED`：`estimated_cost=11`）、`missing_costs={"human_currency_mismatch": 1}`、`denom=1`、`covered=0`、`partial=true`；異單位維持 `3`、`denom=0`、`order_cost_source_ids=["foreign-3"]` | `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python - <<'PY' ... PY`（`ee225af` 與修正版各跑一次）：均 exit 0（Python 3.12.3） | 受控來源／計算器合成驗證；未驗真實外部渠道與帳單 |
| 同單位不重計、混單、跨期、已取代估算與衝突拒絕回歸 | `tests/full_v1/improvement/test_non_order_costs.py`（新增 4 函式／12 案例：`test_foreign_unit_formal_cost_preserves_local_pms_summary_across_units_statuses_and_bases`、`test_same_unit_formal_cost_and_pms_summary_deduplicate_and_reject_conflicts`、`test_foreign_unit_formal_cost_and_local_pms_summary_across_periods`、`test_superseded_same_unit_estimate_preserves_independent_pms_estimate`） | 既有 450 項測試零回歸，新增 12 項全數通過；對照 `old-est`→`local-final` 無 PMS 時仍清除 `old-est`（`known_cost=7`、`estimated_cost=None`、`covered=1`、`stale_sources=["aaa"]`）；混合同單同單位＋異單位摘要衝突與異單位＋雙 PMS 摘要衝突於 `ref=aaa`/`zzz` 皆拒絕 | 目標檔 `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest -q -p no:cacheprovider --import-mode=importlib tests/full_v1/improvement/test_non_order_costs.py -rs`：54 passed，exit 0；完整範圍 `PYTHONPATH=. /tmp/fv1-pub2-env/bin/python -m pytest -q -p no:cacheprovider --import-mode=importlib tests/full_v1/improvement tests/db/full_v1_improvement -rs`：462 passed、26 skipped、9 warnings、9 subtests passed，exit 0（Python 3.12.3／pytest 9.2.0） | 26 個 skip 全屬 `tests/db/full_v1_improvement/`（本 VM 無 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`） |
| PostgreSQL 整合測試狀態 | `tests/db/full_v1_improvement/`（共 8 檔 26 案例） | 本機無 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，全部略過（非 PG 通過）：`test_improvement_end_to_end.py`（3）、`test_non_order_costs.py`（4）、`test_observation_binding.py`（3）、`test_observation_boundary_persistence.py`（1）、`test_observation_promotion_binding.py`（2）、`test_observation_result_integrity.py`（8）、`test_observation_source_binding.py`（2）、`test_observed_fact_source.py`（3） | 同上 pytest 命令 `-rs` 明列原因 `ENG02_ADMIN_DATABASE_URL/DATABASE_URL is not set` | 待 PR #295 新 SHA 的 hosted `db-repository-tests` 與 `db-migration-lifecycle` 補驗 |
| 儲存庫靜態檢查與差異範圍 | `scripts/validate_repository.py`、`origin/dev...HEAD` | 僅修改授權 `write_scopes` 內 3 檔（相較 `origin/dev...HEAD` 仍為授權 7 檔） | `python3 scripts/validate_repository.py`、`git diff --check`、`git diff --check origin/dev...HEAD` 均 exit 0 | 靜態檢查不代表正式 DB、外部整合或部署通過 |
| 獨審、hosted CI、合併與母卡驗收 | 新候選普通推送至 `origin/codex2/fv1-improvement-cost-dev`（PR #295）並交 `Codex` 同版獨審 | 不沿用 `ee225af` 舊退修結果 | 完整 SHA 以 git 與 handoff 紀錄為準 | `Codex` 同版獨審、hosted CI（`validate`、`db-repository-tests`、`db-migration-lifecycle`）、merge SHA 與母卡 `FV1-IMPROVEMENT-COST` 外部驗收皆待完成 |
