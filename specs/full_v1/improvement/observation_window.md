# FV1-UI-OPERATIONS-DEV-3 觀察期控制契約 v1.1

本卡接續 FV1-IMPROVEMENT 與 #39（82ac9ffa4bf408d3dcb36333296d4e9ed4ca8715）。母卡在商家提案討論及期滿查核時呼叫 [InsightService](../../../services/insights/service.py)。沿用已驗證的租戶交易、授權操作者、可信時鐘與受控來源。來源整合端須提供可按 ref、version、updated_at 回查的兩期快照。依 migration 0014，一個據點對應一個 tenant；控制入口只接受有 organization 的據點及 UUID 字串 actor_id，無 organization 的舊 tenant 不能使用控制。PostgreSQL 案例建立同 organization 的兩店與同一 actor 的 store_membership，且控制、讀取、評估、重連與並發交易均以 `full_v1.store_transaction` 帶入 tenant 與 actor。正式渠道、政策、發布、帳務及對外驗收留在母卡。

## 寫入及重驗

1. 以 propose_change 既有案件與 Work 為準。set_observation_window 接受 proposal_id、expected_revision、起訖當地日期、時區、minimum_sample 和非空的 (kind, ref) 來源清單。defer_proposal 記錄暫不採用的理由，該版不能進入發布送審。兩種決定每版擇一，重送相同決定沿用原紀錄。DISCUSSING、VALIDATED 可修訂，APPROVED 只能設觀察期。既有發布或修訂升版後須依新版本另設觀察期。
2. evaluate_observation_window 使用帶時差的 now。開始前 SCHEDULED，含起點至終點前 OBSERVING，均無結果。到終點 DUE 才調用 [calculate_periods](../../../services/insights/improvement_metrics.py)，按相同當地日數取緊鄰的前期 baseline 和本期 observation，兩段皆含起不含迄。來源缺席或跨據點、跨時區、重複、來自未來均拒絕。查詢失敗須顯式給 failed 快照。
3. 逐指標經 record_observation 寫入 operating_insight。只按同指標、單位、幣別比較兩期分子與分母。coverage 分列 source_failed、disconnected、insufficient_sample、partial、promotion，可並存。成功快照早於該期截止時另列 stale_sources 與 partial。空白或失敗不補零。causality 固定為 not_established，差異不代表因果收益。
4. [repository](../../../db/repository/insight_repository.py) 用 tenant、case、work 聯結並鎖定提案，與 revise_proposal 序列化。依 0010 至 0012 的複合外鍵、RLS 與不可變觸發器，在同一交易追加 merchant_discussion_message。以租戶、提案、版本、事件種類產生固定 UUID。保留 improvement-window-v1 給專用入口。DECISION 存設定，FACT 存結果 ID、摘要及查核時間，source_refs 指向結果與雜湊。一般討論或獨立洞察不能替換索引。未新增或更新 Work。
5. get_observation_window 指定 revision 查歷史，DEFERRED 可讀理由，RECORDED 可讀當次結果與來源。RECORDED 只代表已記錄，含查詢失敗。相同計算摘要重播讀回原列，同版不同結果拒絕。修訂沿用 revise_proposal 的狀態限制及版本檢查，拒絕舊版寫入。觀察不授予批准、不結案。

## v1.1 可停止或延長追蹤

延長只增加觀察迄日，原提案、決定、revision、基準期間、Work 與執行狀態均不改寫。
控制事件在同一提案列鎖下依 `control:{sequence}` 追加；它必須帶回 tenant、proposal、case、work、revision、操作者、原決定雜湊及日期。錯誤關聯、舊 revision、過期 sequence、跨租戶與已記錄結果均拒絕。相同 `sequence` 的完整重送明定為拒絕（`OBSERVATION_VERSION_CONFLICT`）；呼叫端以 proposal、revision 及 sequence 查回已持久化的控制，而不得推定寫入成功。

`control_observation(conn, *, tenant_id, proposal_id, expected_revision, case_id, work_id, actor_id, control, sequence, now, end=None)` 是正式領域入口。它只信任受管 application/store transaction 已由驗證登入內容設定的 `app.actor_id`，並要求其與 `actor_id` 完全相等；缺少或不符時回 `OBSERVATION_ACTOR_UNAUTHORIZED`，不查詢提案也不寫入。工作台尚未接入此方法（本卡 write scope 不含 application/client）；母卡 FV1-UI-OPERATIONS 應在 merchant `workbench:write` 授權後，以可信時鐘及 session actor 呼叫。這不替代 UI-13／14／15／22、V1-AT-038、桌面及窄屏鍵盤、正式 API 與實機驗收。

控制歷史逐筆驗證 `tenant_id`、proposal/case/work/revision、sequence、event UUID、`plan_hash`、非空 actor、帶時區的 `changed_at` 與日期。任何不完整或錯置控制讀回 `OBSERVATION_LINEAGE_INVALID`；EXTEND 必須晚於目前迄日，STOP 必須帶目前迄日。舊版曾只有 set/evaluate/get，故無可延長或停止的正式方法；此為重現的功能缺口，不是遺失附件。

`control_observation` 的控制專用錯誤碼完整如下：輸入 control／sequence／STOP 的 end 不合法為 `INVALID_OBSERVATION_CONTROL`；空白或 application actor 不同為 `OBSERVATION_ACTOR_UNAUTHORIZED`；now 無法解析、持久控制歷史不完整或錯置為 `OBSERVATION_LINEAGE_INVALID`；提案不存在為 `PROPOSAL_NOT_FOUND`；revision 不符為 `PROPOSAL_VERSION_CONFLICT`；case/work 不符為 `OBSERVATION_SCOPE_MISMATCH`；尚未設定 OBSERVE 為 `OBSERVATION_NOT_SCHEDULED`；已 STOP 或已有結果為 `OBSERVATION_CLOSED`；過期 sequence 為 `OBSERVATION_VERSION_CONFLICT`；EXTEND 日期不合法、未晚於目前迄日或已 DUE 為 `INVALID_OBSERVATION_WINDOW`。這些碼僅描述本方法的領域拒絕，不取代 application 的 merchant `workbench:write` 授權判定。

延長後基準仍使用原起訖；當兩段長度不同，效果檢視標示 `period_length_changed`、不可比較，且不產生虛假的增減值。STOP 只停止後續來源計算，讀回 `STOPPED`；它不改寫既有 Work、發布、交易、費用或原決定。

| 本卡驗收 | 正式位置與本輪證據 | 結果與限制 |
| --- | --- | --- |
| Acceptance 1：延長／停止持久化並讀回原決定與最新控制 | `InsightService.control_observation`、`get_observation_window`、`test_observation_result_integrity.py` | 單元測試實際延長→期滿→讀回兩期與 original decision；PG 重讀以 organization／UUID actor 的 store transaction 執行，待同 SHA hosted。 |
| Acceptance 2：並發、版本、關聯、actor 與 tenant 拒絕 | `control_observation`、`test_observation_result_integrity.py`、`test_observation_binding.py` | 單元涵蓋 actor／scope／序號／日期；DB 綁定、同 actor 跨店拒絕、獨立連線競爭及 rollback 都走正式 store transaction，待同 SHA hosted PostgreSQL 執行。 |
| Acceptance 3：延長不漂移基準且不可比較 | `observation_window.boundaries`、`build_effect_review`、`test_observation_result_integrity.py`、`test_planning_and_review.py` | 單元實際寫入兩期起訖，延長後 delta/count_delta 為空並帶 `period_length_changed`。 |
| Acceptance 4：停止零計算且不改寫既有資料 | `evaluate_observation_window`、`test_observation_result_integrity.py`、`test_observation_binding.py` | 單元以來源計算 fail probe 驗 STOP；PG 案例以正式 payment chain、approval/service version/publication 與 operational cost 建立各一筆非空資料，完整 JSON 列（含 work.updated_at、金額）控制前後相等，且重讀原 DECISION 本文；本機未設 PG URL，待同 SHA hosted 執行。 |
| Acceptance 5：隔離 PostgreSQL 控制、重播與並發 | `test_observation_binding.py` | 兩店／同 actor 的正式 RLS context 覆蓋控制、重播、讀回、跨店與並發；VM 未設 PostgreSQL URL，須由同 SHA hosted workflow 實跑。 |
| Acceptance 6：同 SHA CI 與異家獨立審查 | candidate lifecycle／本表 | 非本機可宣告通過項；交審後由 Claude review 和 hosted CI 取得。 |
| 不等長比較與既有改善回歸 | `build_effect_review`、`test_planning_and_review.py` | 延長結果標示 `period_length_changed` 並回傳空 delta；前輪同範圍以 Python 3.12 / pytest 8.3.4 重跑為 543 passed，本輪增加控制變異案例後須以候選 SHA 重跑。 |
| 回傳列、重播、歷史讀回與不改寫既有資料 | `insight_repository._insert_one`、`test_observed_fact_source.py`、`test_observation_binding.py` | INSERT 未取回資料列即拒絕；控制只追加 discussion，既有 Work／decision 不更新。正式 PG 結果待同 SHA hosted CI，未列作本機已通過。 |

草稿取捨：比對 `e9a67d8c` 時採其延長／STOP 的領域行為與拒絕案例，不採其 application/store 寫入點，避免越過本卡 write scope 並維持工作台接入由母卡處理；`c2b40f70` 的回傳列檢核由本候選新增的 `_insert_one` 及來源測試承接，其餘寫入點不需要；`94c00df1` 是觀測時間挑選的獨立修訂，未納入本控制契約，避免無關行為改動。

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

## FV1-IMPROVEMENT-DEV-3 跨期訂單核對修訂

基線為 #39、#100 合入後的 `72fc4ea1d791a8a44cdf22d4b565d6f82446ea00`。母卡 FV1-IMPROVEMENT 仍從 InsightService.evaluate_observation_window 接回。單期 calculate_observations 與期滿 observations 共用 calculate_periods。後者一次傳入基準期起點、觀察期起點及終點。

同租戶、同店、同來源時區內，先取兩期聯集，排除 failed、disconnected 與範圍外資料。依 verified_order_id 核對已證實的關聯，未核實時只用 (ref, id)。同一本地鍵不能變更關聯。相同訂單的 at 經 parse_timestamp 轉為 UTC 後須為同一瞬間，否則拋出 `ValueError("conflicting order timestamp")`，整次查核在寫入前停止。快照更新時間、來源名稱與排列均不提供主系統日期依據，須由上游釐清。金額及成本依原規則核對、互補後，才按當地日分期。Work 與 Case 保留逐期判斷。既有成功結果格式與摘要輸入不變。

### 合成驗收與限制

[回歸案例](../../../tests/full_v1/improvement/test_cross_period_order_identity.py) 使用 Python 3.12.3、pytest 8.3.4，無模擬業務函式。以 git archive 匯出基線的 services、db、connectors、specs，複製同一測試檔至匯出根目錄執行 `python -m pytest test_cross_period_order_identity.py -q --tb=line`，退出 1，5 敗、2 過。實作版 `e560c7eddb9782bc4646b17327c1ae2e3dbf5385` 執行 `python -m pytest tests/full_v1/improvement/test_cross_period_order_identity.py -q`，退出 0，7 過。最終文件提交與獨審以本卡 handoff 的 SHA 為準。

| 觸發情境 | 正式位置與案例 | 基線與修正結果 |
| --- | --- | --- |
| 台北午夜前一微秒與午夜，同訂單正反序 | improvement_metrics._unique_rows、observation_window.observations，test_conflicting_order_instant | 舊單期聯集靜默合併，舊雙期各列營收 1000、貢獻 900。修正後兩入口兩種順序皆報時間衝突 |
| 等價時差、缺成本、部分來源、促銷、樣本不足 | calculate_periods、_group_metrics，test_equivalent_instant_and_coverage | 前後皆僅觀察期認列一筆，保留 service 缺項與各旗標 |
| 外租戶、不同時區、不同來源同本地編號且無關聯 | calculate_periods，test_local_identity_and_scope | 前後皆排除外租戶、分時區計算、保留兩筆獨立訂單 |
| 同來源鍵跨期改變關聯 | _unique_rows，test_link_change_across_periods_and_ignored_snapshots | 舊版漏報，修正後拒絕。另確認失敗、斷線、終點資料不干擾有效訂單 |

- `python -m pytest tests/full_v1/improvement tests/insight_service_test.py -q` 49 過。首次非 DB 回歸缺 jsonschema 退出 2，依 db/requirements.txt 補齊後，`python -m pytest tests --ignore=tests/db -q` 1159 過、307 警告。兩項重驗與 `python3 scripts/validate_repository.py` 均退出 0。
- `python -m pytest tests/db/full_v1_improvement -q -rs` 退出 0，因未設定測試 PostgreSQL URL，兩項均跳過。持久 Work 綁定待同版 hosted CI。正式來源整合及外部驗收由母卡負責，本輪未呼叫供應商或部署。
