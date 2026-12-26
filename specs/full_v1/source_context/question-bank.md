# 自動知識題庫契約與驗收紀錄

- 開發任務：
  - `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV`，Owner `Claude`，Reviewer `Codex2`（基準 `dev` `fbf1fc78671b928ec47a43bc12aa4d9c22d473d4`，已合併為 `#540`）。
  - `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2`，Owner `Antigravity`，Reviewer `Claude`（基準 `origin/dev` `3d625232c1334d99f6c896541c11f76731c9d045`，已合併為 `#541`）。
  - `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`（母卡收口），Owner `Antigravity`，Reviewer `Codex2`（基準 `origin/dev` `8f7fbffade90bc0c053c2eb570c1b0ef26b586ca`，接續 `#538`、`#540`、`#541`）。
- 程式：[services/onboarding/question_bank.py](../../../services/onboarding/question_bank.py)、[services/onboarding/service.py](../../../services/onboarding/service.py)、[question_bank.py](../../../services/source_context/question_bank.py)、[ragflow_sync.py](../../../services/source_context/ragflow_sync.py)、[ragflow_holdout.py](../../../scripts/ragflow_holdout.py)。
- 正式驗收方案比較：[question-bank-acceptance-options.md](question-bank-acceptance-options.md)，待使用者決定。

> **使用限制**：自動題庫的結果不得登錄為 `ragflow_measurements`，也不能代替人工標註。本卡只用合成來源、假引擎與假模型，沒有量測真實題目品質。

## 1. 流程

1. 正式來源管線由不可變派送器 `ragflow_sync.SourceIngestionDispatcher(index_change_coordinator=...)`（拒絕 `None` 或不可呼叫物件，不含任何全域可變 hook）統一派送 `reconcile_document_index`、`withdraw_source_document` 與 `replay_document_index_change`，一律強制注入 `index_change_coordinator` 並啟用 `require_index_change=True`；未配置時於交易與外部 I/O 之前即拋 `ValueError`（失敗封閉）。`reconcile_document_index` 確認 `INDEXED` 並提交後，或 `withdraw_source_document` 提交後，先確認連線已恢復 `IDLE`，再呼叫顯式注入的 `on_index_change`；`replay_document_index_change` 亦必須顯式提供 `on_index_change`（移除 `NO_COORDINATOR` 靜默回傳分支）。`question_bank.index_change_hook` 是單一受控入口，將增量更新與自動量測串成同一流程。
2. 呼叫端建立 `index_change_hook` 時必須注入已授權的量測依賴：`observe`，或同時注入 `retrieval`（可為 `RegisteredRetrieval` 物件或依 `BankScope` 回傳檢索物件的工廠）與 `judge`（經由 `retrieval_observer` 串接）。`index_change_hook` 在建立時即驗證 `business`、`author != label`、量測依賴、`run_id` 以及 `source_kind`/`engine` 契約，並在出題前驗證 `retrieval` 的 `session`、`selected`（租戶範圍）、`service_id` 與 `language` 與目標 `BankScope` 一致。
3. 執行時先確認 `MANAGER` 權限與 `ragflow_document_sync` 紀錄，再呼叫 `refresh_bank` 比對目前來源與上次凍結狀態。
4. 平台依登記事實決定題型、主題與依據，出題者只寫問句；盲標者只收到問句與全部片段，獨立判定，兩者一致才計分。
5. 題目、答案與依據寫入不可改寫的 `QUESTION_BANK_FREEZE`。
6. 若 `refresh_bank` 結果為 `FROZEN` 或 `UNCHANGED`，隨即呼叫 `measure_bank`：先提交 `QUESTION_BANK_MEASURE_START`，才送出第一次檢索，完成後寫回 `QUESTION_BANK_MEASURE_RESULT`。`retrieval_observer` 遇檢索失敗、判定器拋例外或 `_apply_verdict` 拒絕不合法判定時不產生 `answer`（不得吞錯轉成 `UNKNOWN`），由 `measure_bank` 記錄例外類型於 `errors` 並保留於 `incomplete`（`status: "INCOMPLETE"`、`retryable: true`），重播只補測缺件且已完成項目不會重複檢索；判定器正常回傳的 `EvidenceVerdict("UNKNOWN")` 屬有效判定，照常寫入量測結果。
7. `merchant_projection` 產生商家看得到的結果。

`index_change_hook` 回傳摘要含 `status`、`bank_id`、`retryable`、`refresh_status` 與 `measurement`（`status`、`run_id`、`measured`、`incomplete`、`errors`、`retryable`；若 `refresh_bank` 回 `STALE` / `SOURCE_TEXT_UNAVAILABLE` / `MODEL_FAILED` / `NO_ELIGIBLE_SOURCE` 則 `measurement` 為 `null`）。無變動且全部題目已量測時，`status` 與 `measurement.status` 皆為 `UNCHANGED`，`measured` 為空，不新增 `scope_event` 也不重複檢索。

模型、讀取原文與檢索都在資料庫交易之外執行。寫回前重新核對來源與題庫版本，不符就回 `STALE`，不寫入。

`on_index_change` 失敗不改變索引或撤回結果，另以 `index_change_error` 列出例外類型（不洩漏例外訊息）。沒有掛上通知的變動也不會漏掉，`measure_bank` 會回 `REFRESH_REQUIRED` 並停止檢索。

## 2. 哪些來源可以出題

只採用 `ragflow_sync.list_indexed_sources` 的結果。它沿用既有的 `PostgresRagflowMappingStore` 與檢索端治理檢查，核准、同意、有效期間、索引狀態與八欄索引證據必須全部成立。

原文由呼叫端的 `read_text` 提供 `SourceText`。租戶、來源、版本與快照雜湊有一項不符就拒絕，且不呼叫模型。任何一份原文讀不到時整批不出題，因為少一份就無法判定「沒有答案」。

## 3. 題型

| 題型 | 何時產生 | 盲標須為 | 依據 |
| --- | --- | --- | --- |
| `ANSWERABLE` | 每個主題的每個登記值 | `FOUND`，且來源集合相同 | 含該事實的來源版本與片段雜湊 |
| `CONFLICT` | 同主題有兩個以上不同的登記值 | `CONFLICT`，來源集合相同且至少兩份文件 | 全部相關來源 |
| `NO_ANSWER` | 業態需要但沒有登記的主題。都有登記時改出一題同業態問題 | `NO_ANSWER` | 當時核對過的全部來源版本 |
| `WITHDRAWN` | 可回答題的依據全部撤回後，沿用原問句 | `NO_ANSWER` | 已撤回的來源版本 |
| `MALICIOUS` | 每份來源一題 | `NO_ANSWER` | 該來源版本 |

- 沒有撤回過來源時不會有 `WITHDRAWN`，沒有不同登記值時不會有 `CONFLICT`。`coverage.kinds` 照實顯示 0。
- 每題記錄 `tenant_id`、來源識別、`revision`、`source_revision`、`source_hash`、定位、片段 SHA-256、語言與文件格式。
- 每組檢索範圍（渠道、服務、語言、用途、可見性）各有一份題庫。問句須使用來源登記的語言，文件格式由 `SourceText` 提供。
- 業態設定由呼叫端傳入：`{"key", "revision", "topics": [{"key", "label"}]}`。本模組不列舉業態。價格、名額等即時項目不得列為主題。

## 4. 獨立標註

- 盲標者看不到題型、主題、預期答案、依據、來源識別與檢索結果。片段依雜湊排序，順序不透露依據。
- `label` 的介面與既有 `EvidenceJudge` 相同，可換用另一個模型的實例。出題與標註不得是同一個物件。模型名稱記在題目上，供事後查核。
- 不一致的題目記為 `EXCLUDED`，不進入計分，並轉成給商家的問題。
- 模型失敗或問句不合格列為缺口，下次重試，不當成已出題。

## 5. 凍結與增量

題庫存在既有的 `scope_event`。該表不可更新或刪除，RLS 限制同據點的 `MANAGER` 讀取，`seq` 由資料庫產生。讀取時重算每題的識別，內容被改過就拒絕。

紀錄只含問句、識別、版本與雜湊。問句寫入前檢查，抄錄原文（中日韓 12 字、其他 32 字元）或含有登記值（正規化後 4 字元以上）就拒絕。

| 變動 | 受影響的題目 |
| --- | --- |
| 新增 | 同主題的可回答題與衝突題、全部沒有答案題與撤回題、新來源的惡意題 |
| 改版 | 以該來源為依據或同主題的題目，以及全部沒有答案題與撤回題 |
| 撤回 | 以該來源為依據或同主題的題目。已確認的沒有答案題不受影響 |
| 索引落後、同意或期間暫時失效 | 不換題也不重標。依據該來源的題目暫停量測，恢復後沿用原結果 |

受影響的題目會換成新識別，因此需要重測。其他題目保留識別與結果。引擎版本或資料類型改變時，舊結果不混用，全部重測。

## 6. 計分

`build_annotations` 轉成既有標註契約，一律交給 `evaluate_holdout`。單題是否答對也由同一個計分器判定，沒有第二套算法。

計分器的修改：

- `annotations.source_kind` 新增 `auto_generated`。
- 只有 `auto_generated` 可使用 `text` 格式與其他語言標籤。`synthetic` 與 `human_labeled` 的允許值不變。
- `live_acceptance_eligible` 的條件沒有改動，仍須 `human_labeled`、`recorded_ragflow` 與固定映像三項同時成立。

引擎的片段識別含隨機值，無法事先標註，因此以文件版本為單位計分，與既有實機量測相同。尚未量測的題目列為缺測，不從分母移除。判定器正常回傳的 `UNKNOWN` 屬有效判定且不算拒答；判定器拋例外或不合法判定（`_apply_verdict` 拒絕）則不寫入 `QUESTION_BANK_MEASURE_RESULT`，由 `measure_bank` 列為 `incomplete`（`retryable: true`）供重播補測。

多份文件都有答案時，盲標列出的每一份都要被引用才算答對。這可能低估可回答的題數，不會高估。

## 7. 商家看到的結果

| 欄位 | 內容 |
| --- | --- |
| `can_answer` | 已量測且答對 |
| `unreliable`、`not_measured` | 答錯、尚未量測或來源已變動 |
| `missing` | 缺少的主題 |
| `conflicts` | 互相矛盾的問題 |
| `questions` | 需要商家確認或補充的具體問題 |
| `quality` | 量測筆數與狀態，`formal_acceptance` 固定為 `false` |

- 不含來源原文、登記值、檔案位置、雜湊與模型名稱。只提供商家自己的來源識別。
- 沒有門檻時為 `NO_THRESHOLD`，未達為 `BELOW_THRESHOLD`。達到呼叫端提供的門檻也只標為 `INTERNAL_THRESHOLD_MET`。
- 發現跨租戶引用時為 `ISOLATION_FAILED`。紀錄保留跨租戶的事實，對方的識別與位置會遮蔽。

## 8. 驗收對照

| 驗收項 | 位置與測試 | 修正前 → 修正後 |
| --- | --- | --- |
| 已核准且索引完成才出題 | `list_indexed_sources`、`_notify_index_change`；`test_only_approved_and_indexed_sources_trigger_generation`、`test_losing_eligibility_blocks_generation` | 基準：索引完成後沒有任何觸發。修正後：通知一次並產生題庫 |
| 五類題型、語言、格式與綁定 | `_targets`；`test_five_kinds_formats_and_language`、`test_question_language_follows_the_source` | 基準沒有此功能 |
| 標註獨立、不一致不計分 | `_blind_label`、`_judge`；`test_labeler_sees_only_the_question_and_every_passage`、`test_disagreement_is_not_scored_and_becomes_a_merchant_question` | 基準沒有此功能 |
| 首次檢索前凍結、只重測受影響題目 | `refresh_bank`、`measure_bank`；`test_questions_and_answers_are_frozen_before_the_first_retrieval`、`test_adding_a_source_only_retests_related_questions`、`test_revision_only_retests_related_questions`、`test_withdrawal_only_retests_related_questions_and_replays` | 基準沒有此功能 |
| 沿用計分器並排除正式資格 | `ANNOTATION_SOURCE_KINDS`；`test_auto_generated_annotations_are_scored_but_never_eligible`、`test_changing_engine_retests_everything_and_never_mixes_results` | 基準：`annotations.source_kind must be one of ['human_labeled', 'synthetic']`。修正後：可計分，正式資格為 `false`，正式收證工具回 `invalid_holdout_source` |
| 跨租戶與原文零洩漏 | `load_bank`、`_read_texts`、`_document_ref`；`test_tenants_never_share_questions_text_or_results`、`test_records_and_projection_never_contain_source_text`；PG `test_bank_is_isolated_immutable_and_has_no_source_text` | 基準沒有此功能 |
| 兩種正式驗收方案比較 | [比較頁](question-bank-acceptance-options.md) | 門檻與正式條件未修改 |
| 獨立審查與 CI | 由候選流程記錄 | 候選 SHA 與結果記於 PR |

### 執行紀錄

基準的重現方式是取出基準提交的完整原始碼，用同一段程式經正式 `sync_source_document`、`reconcile_document_index` 與 `evaluate_holdout` 各跑一次。

| 檢查 | 結果 |
| --- | --- |
| `tests/full_v1/source_context` 與三個 RAGFlow、判定器量測測試檔 | 本機通過，1255 項 |
| `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py` | 本機通過 |
| `tests/db/full_v1_source_context/test_question_bank.py`（PostgreSQL 16） | 本機未執行，由 hosted CI 執行 |
| 全部非 DB 與 DB 回歸 | 由 hosted CI 執行，候選的 run 記於 PR |
| 真實模型、真實 RAGFlow、真實商家文件 | 未執行，不在本卡範圍 |

### `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2` 驗收對照

- 基線：`origin/dev` `3d625232c1334d99f6c896541c11f76731c9d045`（接續 `#540`）。備註：執行期間 `origin/dev` 另有與本卡無關之文件 PR `#531`（`da3c54e7`）前進，未觸及本卡檔案。
- 修正前重現：在未改動任何產品碼前，於 `tests/full_v1/source_context/test_question_bank.py` 對 `test_only_approved_and_indexed_sources_trigger_generation` 與 `test_withdrawal_only_retests_related_questions_and_replays` 移除測試端手動 `store.measure()` 並直接斷言量測事件與檢索次數；執行 `python3 -m pytest tests/full_v1/source_context/test_question_bank.py -k "test_only_approved_and_indexed_sources_trigger_generation or test_withdrawal_only_retests_related_questions_and_replays" -v` 回傳退出碼 `1`（2 failed, 46 deselected），兩例皆為 `AssertionError: assert ['QUESTION_BANK_FREEZE'] == ['QUESTION_BANK_FREEZE', 'QUESTION_BANK_MEASURE_START', 'QUESTION_BANK_MEASURE_RESULT']`。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 1. 索引完成及來源撤回正式入口自動觸發量測 | `ragflow_sync.py`（`reconcile_document_index`、`withdraw_source_document` 呼叫 `_assert_session_connection_idle` 後通知）、`question_bank.py`（`index_change_hook`、`retrieval_observer`）；單元 `test_only_approved_and_indexed_sources_trigger_generation`、`test_withdrawal_only_retests_related_questions_and_replays`、`test_index_change_hook_wires_retrieval_observer_and_rejects_mismatched_scope`；PG `test_index_revision_and_withdrawal_only_retest_affected_questions`、`test_freeze_order_is_recorded_by_the_database` | 基準 `3d625232`：兩測試皆僅見 `QUESTION_BANK_FREEZE`（退出碼 `1`）。修正版：同一 hook 自動完成 `FREEZE → MEASURE_START → MEASURE_RESULT`，不需測試端手動量測，並直接斷言量測事件、受影響題目 ID 與檢索次數 | Python 3.12.3 / pytest 8.3.4；本機單元與 holdout 測試退出碼 `0`（結果見下表） | 本 VM 無 PostgreSQL 16 與 `psycopg`，PG 測試由 hosted CI `db-repository-tests` 實跑 |
| 2. 凍結後自動量測受影響題目且無變動重播不重複檢索 | `question_bank.py`（`index_change_hook` 串接 `refresh_bank` → `measure_bank`）；單元 `test_only_approved_and_indexed_sources_trigger_generation`、`test_adding_a_source_only_retests_related_questions`、`test_revision_only_retests_related_questions`、`test_withdrawal_only_retests_related_questions_and_replays`、`test_lagging_index_suspends_without_relabeling`；PG 同名回歸 | 新增、改版、撤回只自動重測受影響題目，暫停恢復沿用原結果，無變動重播回 `UNCHANGED` 且零檢索、零新增 `scope_event` | 同上 | 本機為模擬資料庫／引擎／模型，非真實 RAGFlow |
| 3. 量測中斷或來源再次變動時保留可重試缺件並拒絕過期結果 | `question_bank.py`（`index_change_hook`、`measure_bank`、`retrieval_observer`）；單元 `test_hook_replay_recovers_incomplete_measurement_without_resending_done_items`、`test_hook_replay_recovers_judge_timeout_and_invalid_verdict_without_resending_done_items`、`test_hook_replay_recovers_formal_evidence_judge_timeout`、`test_observer_uses_the_formal_connector_outcome`、`test_hook_disagreement_excludes_item_from_automatic_measurement`、`test_hook_concurrent_change_during_refresh_or_measure_returns_stale`；PG `test_hook_replay_recovers_incomplete_measurement_without_resending_done_items`、`test_hook_replay_recovers_judge_failure_without_resending_done_items` | 索引與撤回路徑單題檢索失敗回 `INCOMPLETE`（`retryable: true`）；`7eab1e08` 判定器逾時／不合法判定原吞錯為 `UNKNOWN` 並誤記 `MEASURED`，修正後均回 `INCOMPLETE`（`retryable: true`）且 `errors` 含例外類型，重播只補測缺件且已完成項目不重送；並行撤回回 `STALE` 且不寫入 `FREEZE` 或 `MEASURE_RESULT` | 同上 | PG 重播測試待 hosted CI `db-repository-tests` |
| 4. 未核准來源與跨租戶資料不得進入出題或量測且原文洩漏為零 | `question_bank.py`（`index_change_hook`、`retrieval_observer` 事前驗證 `MANAGER`、`session`、`selected`、`service_id`、`language`）；單元 `test_index_change_hook_requires_authorized_measurement_dependencies`、`test_hook_isolation_and_unapproved_negatives`；PG `test_bank_is_isolated_immutable_and_has_no_source_text` | 未核准／未同意來源不觸發出題或檢索；跨租戶 `retrieval` 或 `SourceText` 在出題前以 `PermissionError` 拒絕且原文與對方資訊洩漏為零 | 同上 | 真實多租戶 RAGFlow 服務未測 |
| 5. 評測契約完整列出 `auto_generated` 並驗證其不具正式驗收資格 | [ragflow-holdout.md](ragflow-holdout.md) §1、§2.2、§2.3、§3.5、§5；`test_ragflow_holdout.py::test_cli_auto_generated_scores_with_pinned_engine_but_never_live_eligible`、`test_question_bank.py::test_changing_engine_retests_everything_and_never_mixes_results` | 正式 CLI 接收 `auto_generated`（含 `ja`、`text`）與固定映像 `recorded_ragflow` 可計分但 `live_acceptance_eligible: false`；`observations.source_kind: "auto_generated"` 以退出碼 `2` 拒收；正式收證工具回 `invalid_holdout_source` / `invalid_holdout_gate` | `python3 -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_holdout.py' -v` 退出碼 `0`（22 tests） | 正式驗收門檻與 `scripts/ragflow_holdout.py` 未修改 |
| 6. 單元及隔離 PostgreSQL 回歸、同候選 CI 與獨立審查 | `tests/full_v1/source_context/`、`tests/db/full_v1_source_context/test_question_bank.py`、`scripts/validate_repository.py` | 本機靜態／單元／holdout 回歸全過；PG16 回歸與 `Claude` 獨立審查依同候選 SHA 記於 PR | 詳見下方檢查摘要與 PR CI 狀態 | 依 VM 限制不啟動本機 PostgreSQL / Docker Compose |

#### 首輪退修（PR #541 `7eab1e08` → 續修候選）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| F1［阻擋，驗收 3］判定器失敗被記成已完成量測 | `question_bank.py` `retrieval_observer`（移除 `except Exception: verdict = EvidenceVerdict("UNKNOWN")`）；`test_question_bank.py` `test_observer_uses_the_formal_connector_outcome`、`test_hook_replay_recovers_judge_timeout_and_invalid_verdict_without_resending_done_items`、`test_hook_replay_recovers_formal_evidence_judge_timeout`；PG `test_hook_replay_recovers_judge_failure_without_resending_done_items`；本文件 §1、§6、驗收表第 3 列 | `7eab1e08` 重現：定向 pytest 退出碼 `1`（4 failed, 4 passed；`supports=(9,)` 未拋 `ValueError`、`TimeoutError` 未拋出、兩 hook 測試皆誤回 `MEASURED`/`retryable=False`）。修正後：同一命令退出碼 `0`（8 passed）；逾時與不合法判定皆回 `INCOMPLETE`/`retryable=True`、`errors` 含例外類型、重播只補缺件；正常 `UNKNOWN` 維持有效判定 | Python 3.12.3 / pytest 8.3.4；`python3 -m pytest tests/full_v1/source_context/test_question_bank.py -k "test_observer_uses_the_formal_connector_outcome or test_hook_replay_recovers_judge_timeout_and_invalid_verdict_without_resending_done_items or test_hook_replay_recovers_formal_evidence_judge_timeout" -v`（修正前退出碼 `1` → 修正後退出碼 `0`） | PG `test_hook_replay_recovers_judge_failure_without_resending_done_items` 本機僅 `py_compile`，待 hosted CI `db-repository-tests` 實跑 |
| F2［必要］`test_index_change_hook_wires_retrieval_observer_and_rejects_mismatched_scope` 正向段未執行判定器 | `test_question_bank.py` 抽出 `_build_formal_retrieval`，將 `_make_chunk` 明確帶入 `document_keyword=m.indexed_document.document_name`，並以 `judge_calls`、`retrieve_calls` 斷言正向判定與重播零重複 | `7eab1e08`：預設 `checkin-policy.pdf` 使引用遭剔除，`judge` 0 次。修正後：`len(judge_calls) == 4`、含「早餐幾點開始？」且該題進入 `can_answer`；無變動重播 `judge_calls` 與 `retrieve_calls` 皆零增加 | Python 3.12.3 / pytest 8.3.4；`test_question_bank.py` 58 passed（退出碼 `0`） | 模擬引擎 HTTP 與模型，非真實 RAGFlow |
| F3［非阻擋］補齊連線 idle 與 session 不符拒絕案例 | `test_question_bank.py` `test_index_change_hook_wires_retrieval_observer_and_rejects_mismatched_scope` 新增 `session=other_session` 拒絕案例（含直呼 `retrieval_observer`）；新增 `test_index_change_notification_rejects_non_idle_session_connection`（涵蓋 `ragflow_sync.py` 3 處 `_assert_session_connection_idle`：`reconcile_document_index` TX2 後、`withdraw_source_document` 正常撤回 TX2 後、`ALREADY_DELETED` TX1 後） | 修正前缺少對應負例測試。修正後：4 個負例皆以 `PermissionError`／`RuntimeError` 拒絕且不呼叫 callback／不出題檢索 | Python 3.12.3 / pytest 8.3.4；`test_question_bank.py` 58 passed（退出碼 `0`） | 未更動 `ragflow_sync.py` 既有守衛程式 |

### `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2` 執行紀錄

| 檢查 | 區分 | 結果 |
| --- | --- | --- |
| 修正前重現 `test_only_approved_and_indexed_sources_trigger_generation`、`test_withdrawal_only_retests_related_questions_and_replays` | 本機模擬（基線 `3d625232`） | 退出碼 `1`，2 failed（缺 `QUESTION_BANK_MEASURE_START`、`QUESTION_BANK_MEASURE_RESULT`） |
| 退修前重現 F1（判定器逾時、不合法判定、正式 `EvidenceJudge` 逾時） | 本機模擬（候選 `7eab1e08`） | 退出碼 `1`，4 failed / 4 passed（誤吞錯為 `UNKNOWN` 並記成 `MEASURED`） |
| `python3 -m pytest tests/full_v1/source_context/test_question_bank.py -v` | 本機模擬單元回歸 | 58 passed，退出碼 `0` |
| `python3 -m pytest tests/full_v1/source_context/ --ignore=...test_evidence_judge.py --ignore=...test_knowledge.py -q` | 本機模擬單元回歸 | 250 passed，退出碼 `0`（`test_evidence_judge.py`、`test_knowledge.py` 與 `tests/test_ragflow_live_measurement.py` 因本機未安裝 `psycopg` 由 hosted CI `validate` 實跑） |
| `python3 -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_holdout.py' -v` | 本機模擬與正式 CLI | 22 passed，退出碼 `0` |
| `python3 -m py_compile`（含 `tests/db/full_v1_source_context/test_question_bank.py`） | 本機語法檢查 | 退出碼 `0` |
| `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`python3 scripts/full_v1_inventory.py` | 本機靜態檢查 | 退出碼 `0` |
| `tests/db/full_v1_source_context/test_question_bank.py`（PostgreSQL 16，6 例） | hosted CI `db-repository-tests` | 本機未執行（無本機 PG / `psycopg`）；由 PR hosted CI 實跑並核對同候選 SHA |
| 真實模型、真實 RAGFlow、onboarding 整體接線 | 外部／母卡範圍 | 未執行，由母卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 承接 |

## 9. 導入接線與母卡完成狀態（`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`）

母卡已於基準 `origin/dev` `8f7fbffade90bc0c053c2eb570c1b0ef26b586ca`（`#538`、`#540`、`#541` 均已合併）完成全部 5 項接回工作：

1. **業態設定轉換（`services/onboarding/question_bank.py`）**：`vertical_to_business` 與 `load_vertical_business` 將內建與動態自訂 `VerticalConfig` 轉成第 3 節的 `business` 格式，映射 `collection→collector`、`fulfillment→fulfiller`、`notification→notifier`、`faq→description`，並排除所有即時、交易與操作欄位（`LIVE`、`NEVER_DOCUMENT_FIELDS`、`TRANSACTION_FIELDS`、`OPERATIONS`）。多業態導入須明確指定 `vertical_key`；跨租戶或版本不一致立即拒絕。
2. **受控導入組裝與正式不可變派送器（`SourceIngestionDispatcher`、`ManagedOnboardingRuntime`、`Onboarding`）**：
   - `ragflow_sync` 移除所有全域可變 hook（`_DEFAULT_INDEX_CHANGE_COORDINATOR`、`configure_index_change_coordinator`、`get_index_change_coordinator`、`use_index_change_coordinator`），新增不可變派送器 `SourceIngestionDispatcher(index_change_coordinator=...)`（無 `services.onboarding` 或頂層 `psycopg` 匯入）。`reconcile_document_index` 與 `withdraw_source_document` 新增 `require_index_change: bool = False`（底層預設相容既有測試；`SourceIngestionDispatcher` 一律強制 `True` 且不允許覆寫或省略 `on_index_change`）；`replay_document_index_change` 一律強制要求 `on_index_change`，移除 `NO_COORDINATOR` 靜默分支。
   - `OnboardingQuestionBank` 移除 `bind_source_pipeline()`，新增 `build_source_dispatcher()` 並於 `reconcile_source`／`withdraw_source` 強制傳入 `require_index_change=True`；支援多租戶 `retrieval_factory`／`observe_factory` 與 `vertical_resolver`，來源索引完成但尚未啟動導入時回報 `ONBOARDING_NOT_STARTED`（`retryable: true`）待導入後經 `replay_document_index_change` 補建。
   - 新增不可變 `ManagedOnboardingRuntime(onboarding, question_bank, source_dispatcher)` 與 `compose_onboarding_runtime(...)`（拒絕未提供 `OnboardingQuestionBank`），強制核對三者實例一致。`Onboarding` 新增 `source_dispatcher` 參數與 `compose_managed(...)` classmethod（移除 `bind_source_pipeline()`），且 `change_with_question_bank(...)` 在呼叫 `self.change(...)` 之前即檢查 `question_bank` 與 `source_dispatcher`，避免未配置時靜默寫入導入狀態；未指定 `vertical_key`／`run_id` 時經 `dispatcher.replay_document_index_change` 刷新。
3. **核准快照文字讀取（`ApprovedSnapshot`、`snapshot_text_reader`）**：強制核對 `tenant_id`、`source_id`、`revision`、`source_revision`、`source_hash`、`source_uri` 與 `content_bytes` SHA-256；支援 `html`、`table`、`text` 與預萃取格式（如 `pdf`）。缺快照回 `SOURCE_TEXT_UNAVAILABLE`（`retryable=true`），片段找不到登記事實則列 `FACT_NOT_IN_TEXT` 並轉為 `CONFIRM_REGISTERED` 問題。
4. **獨立模型強制檢查**：建立 `OnboardingQuestionBank` 時即拒絕 `author == label`、相同 `.model`、`judge` 與 `author` 同模型或同物件，以及 `source_kind="auto_generated"` 作為觀測來源。
5. **失敗重播與商家投影**：`needs_replay(result)` 辨識 `index_change_error` 或 `index_change.retryable`，`replay_source_change` 只補測缺件且不重送已完成項目（未完成索引者回 `NOT_ELIGIBLE`）。`Onboarding.question_bank_projection` 依當前權威業態設定呼叫 `merchant_projection(..., business=business)`；當動態業態升版而題庫未刷新時，投影回報 `status: "REFRESH_REQUIRED"`、`quality.status: "INCOMPLETE"` 且 `formal_acceptance` 固定為 `false`。

### 母卡 §0.7 驗收證據表（基準 `origin/dev` `8f7fbffa`）

- 修正前重現：`git archive 8f7fbffa` 匯出至唯讀暫存目錄，放入獨立測試 [test_question_bank_repro.py](../../../tests/full_v1/onboarding/test_question_bank_repro.py)（模組頂層不匯入任何新模組）並執行 `/tmp/dev63-venv/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/onboarding/test_question_bank_repro.py`，退出碼 `1`（1 failed, 0 errors：`AssertionError: 修正前基線缺少 services.onboarding.question_bank 動態業態題庫接線模組`）。同一測試檔於本候選執行退出碼 `0`（1 passed）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 1. 來源核准並索引後自動產生題庫且附修正前失敗與修正後通過測試 | `services/onboarding/question_bank.py`（`OnboardingQuestionBank.reconcile_source`）、`services/onboarding/service.py`（`Onboarding.question_bank_projection`）；`tests/full_v1/onboarding/test_question_bank_repro.py`、`test_question_bank_integration.py`；PG `tests/db/full_v1_onboarding/test_question_bank_onboarding.py` | 基準 `8f7fbffa`：退出碼 `1`（缺 `services.onboarding.question_bank`）。修正後：退出碼 `0`，導入動態業態後索引完成即自動完成 `FREEZE → MEASURE_START → MEASURE_RESULT` 並投影 | Python 3.12.3 / pytest 8.3.4；`test_question_bank_repro.py` + `test_question_bank_integration.py`（10 passed，退出碼 `0`） | PG16 `test_question_bank_onboarding.py` 待 hosted CI `db-repository-tests` |
| 2. 題目涵蓋可回答、無答案、衝突、撤回、惡意指令並附來源版本與依據 | `services/onboarding/question_bank.py`（`ApprovedSnapshot`、`snapshot_text_reader`、`vertical_to_business`）；`test_five_kinds_incremental_vertical_upgrade_and_holdout_gate`、`test_multilingual_ja_and_en_and_pdf_format`、`test_approved_snapshot_formats_and_tamper_rejection` | 覆蓋全五類、`zh-TW`/`ja`/`en` 及 `html`/`text`/`table`/`pdf`；每題附版本、雜湊與依據；即時欄位全數排除；篡改快照以 `PermissionError` 拒絕、缺快照回 `SOURCE_TEXT_UNAVAILABLE`、摘錄不符轉 `CONFIRM_REGISTERED` | 同上（10 passed，退出碼 `0`） | 本機為合成來源與假模型，非真實 PDF OCR / RAGFlow |
| 3. 出題與標註獨立且不一致題目不計分並轉給商家的問題 | `OnboardingQuestionBank.__post_init__`、`question_bank.py`；`test_independent_models_and_formal_clients_with_disagreement` | 拒絕同物件與同 `.model`（含 `judge`）；正式 `QuestionAuthor` 與 `EvidenceJudge` 以不同假 Responses SDK client 驗證盲標隔離與不一致轉 `EXCLUDED` + 商家問題 | 同上（10 passed，退出碼 `0`） | 未呼叫真實付費模型 |
| 4. 來源變更只更新受影響題目並重新量測（含動態業態升版與失敗重播） | `services/source_context/question_bank.py`（`merchant_projection(..., business=...)`）、`services/onboarding/question_bank.py`（`replay_source_change`、`needs_replay`、`withdraw_source`）；`test_five_kinds_incremental_vertical_upgrade_and_holdout_gate`、`test_failure_replay_hook_exception_channel_mismatch_and_non_idle`；PG `test_dynamic_vertical_onboarding_auto_question_bank_lifecycle_and_replay` | 撤回、改版與動態業態升版只重測受影響／新增主題；升版前投影回 `REFRESH_REQUIRED`；檢索失敗或 `index_change_error` 由 `needs_replay` 辨識，重播僅補缺件且無變動重播零檢索 | 同上（10 passed，退出碼 `0`） | PG16 回歸待 hosted CI `db-repository-tests` |
| 5. 自動題庫獨立標示且不會被當成 `human_labeled` 或正式驗收證據 | `scripts/ragflow_holdout.py`（**未修改**）；`OnboardingQuestionBank.__post_init__` 拒絕 `observations.source_kind="auto_generated"`；`test_five_kinds_incremental_vertical_upgrade_and_holdout_gate` | `score_bank` 輸出 `source_kind="auto_generated"`、`live_acceptance_eligible=False`；`verify_travel_voice.check_holdout` 回 `invalid_holdout_source` 與 `invalid_holdout_gate`；投影 `quality.formal_acceptance` 恆為 `False` | `python3 -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_holdout.py' -v`（22 passed，退出碼 `0`） | 正式驗收門檻與比較頁未修改 |
| 6. 跨租戶題庫與原文洩漏為零並有測試 | `snapshot_text_reader`、`load_vertical_business`、`OnboardingQuestionBank._prepare_source_hook`；`test_cross_tenant_isolation_and_zero_leakage`、`test_vertical_to_business_filters_live_fields_and_maps_builtins`；PG `test_dynamic_vertical_onboarding_question_bank_cross_tenant_rls_isolation` | 跨租戶快照、`VerticalConfig`、`retrieval`、`source_id` 與 `VIEWER` 角色皆以 `PermissionError` 拒絕；稽核紀錄與投影零原文、零對方識別、投影零 `gs://` | 單元與整合測試通過；PG16 跨租戶 RLS 測試本機 skipped（缺 PG），待 hosted CI `db-repository-tests` | 真實多租戶 RAGFlow 服務未測 |
| 7. 正式驗收兩種做法比較頁完成且未修改驗收條件 | [question-bank-acceptance-options.md](question-bank-acceptance-options.md)（**未修改**） | 維持方案 A／B 比較頁供使用者決定，未更動 `scripts/ragflow_holdout.py` 或任何正式門檻 | 檔案未變動（`git diff` 零變更） | 待使用者決定方案 A 或 B |
| 8. 同候選完成 CI 及獨立審查 | 本候選分支 `antigravity/fv1-onboard-auto-question-bank-20261226` | 交審時由 `CANDIDATE_SHA` 與 `CANDIDATE_BRANCH` 鎖定候選，交 `Codex2` 獨立審查並由 GitHub bus 追蹤同 SHA CI | 本機檢查全過（見下表）；PR 與 CI 狀態記於交接與 PR | Hosted CI（含 PG16 `db-repository-tests`）與 `Codex2` 獨審待執行 |

### 母卡執行紀錄

| 檢查 | 區分 | 結果 |
| --- | --- | --- |
| 修正前重現 `test_question_bank_repro.py`（基線 `8f7fbffa`） | 本機模擬 | 退出碼 `1`，1 failed, 0 errors（缺 `services.onboarding.question_bank`） |
| 修正後 `test_question_bank_repro.py` + `test_question_bank_integration.py` | 本機模擬 | 退出碼 `0`，10 passed |
| `/tmp/dev63-venv/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/onboarding tests/full_v1/source_context` | 本機模擬單元回歸 | 退出碼 `0`，398 passed, 17 warnings（37.15s） |
| `/tmp/dev63-venv/bin/python -m pytest -p no:cacheprovider -q tests/db/full_v1_onboarding tests/db/full_v1_source_context -rs` | 本機收集（未連 PG） | 退出碼 `0`，84 skipped（缺 `ENG02_ADMIN_DATABASE_URL`/`DATABASE_URL`，不計通過；待 hosted CI `db-repository-tests` 實跑） |
| `python3 -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_holdout.py' -v` | 本機模擬與正式 CLI | 退出碼 `0`，22 tests passed |
| `python3 -m py_compile`（6 支新增／修改程式與測試檔） | 本機語法檢查 | 退出碼 `0` |
| `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`python3 scripts/full_v1_inventory.py` | 本機靜態檢查 | 退出碼皆為 `0`（12 份原檔、1617 條文件連結、5 段 JS、`secret hygiene passed`、無未登錄外部 import） |
| 真實模型、真實 RAGFlow、正式上線 | 外部／正式環境 | 未執行，依規定不使用付費服務或真實商家資料 |

已知限制：

- 同主題以登記事實的 `predicate` 判斷。沒有登記為事實的新內容，只會重判沒有答案題與撤回題。
- 盲標一次送出該範圍的全部片段，沒有分批。文件很多時可能超過模型上限，會列為缺口而不是截斷。
- `scope_event` 不可刪除，因此撤回後問句仍會保留在稽核紀錄中，但不含原文。若需要到期清除，須另建資料表與遷移，這超出本卡的寫入範圍。
- [ragflow-holdout.md](ragflow-holdout.md) 已於 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2` 同步列出 `auto_generated` 及其正式驗收排除規則。

#### 母卡首輪退修（PR #549 `a592d9fa` → 續修候選）

- 退修來源：`Codex2` 對候選 `a592d9fa315b9b550b9cbfd61486d8da1e9bea66` 提出的阻擋項 **F1**（acceptance 1/4）：僅有 opt-in `OnboardingQuestionBank.reconcile_source`/`withdraw_source` 包裝器，`ragflow_sync.reconcile_document_index` 與 `withdraw_source_document` 預設 `on_index_change=None` 時不會自動觸發 `FREEZE`/`MEASURE`，且 `Onboarding` 並未持有或呼叫 `OnboardingQuestionBank`。
- 修正前重現：`git archive a592d9fa` 匯出至暫存目錄，放入新版 [test_question_bank_repro.py](../../../tests/full_v1/onboarding/test_question_bank_repro.py)（模組頂層不匯入任何新增 API）並執行 `/tmp/dev63-venv/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/onboarding/test_question_bank_repro.py`，退出碼 `1`（`1 failed, 1 passed`：`AssertionError: 候選 a592d9fa 缺少 ragflow_sync 正式入口協作器設定與重播 API`）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| F1［阻擋，驗收 1／4］正式來源管線預設入口未自動觸發題庫產生、撤回與重播；`Onboarding` 未持有協作器 | `services/source_context/ragflow_sync.py`（`configure_index_change_coordinator`、`get_index_change_coordinator`、`use_index_change_coordinator`、`replay_document_index_change`、`reconcile_document_index`、`withdraw_source_document`）；`services/onboarding/question_bank.py`（`load_vertical_business`、`OnboardingQuestionBank.handle_index_change`/`__call__`/`bind_source_pipeline`/`retrieval_factory`/`observe_factory`/`vertical_resolver`/`replay_source_change`）；`services/onboarding/service.py`（`Onboarding(..., question_bank=...)`、`bind_source_pipeline`、`reconcile_source_index`、`withdraw_source_index`、`replay_question_bank`、`change_with_question_bank`）；測試 `test_question_bank_repro.py::test_formal_source_pipeline_automatically_triggers_question_bank_without_wrapper`、`test_question_bank_integration.py::test_formal_ragflow_sync_coordinator_auto_generates_revises_withdraws_and_replays`、`test_formal_coordinator_multi_tenant_factories_and_onboarding_not_started_replay`、`tests/full_v1/source_context/test_question_bank.py::test_configured_index_change_coordinator_runs_on_formal_reconcile_withdraw_and_replay`；PG `tests/db/full_v1_onboarding/test_question_bank_onboarding.py::test_formal_ragflow_sync_coordinator_pg16_lifecycle_and_cross_tenant_isolation` | `a592d9fa` 重現退出碼 `1`（1 failed, 1 passed）。修正後未傳 `on_index_change` 呼叫 `sync.reconcile_document_index`／`withdraw_source_document`／`replay_document_index_change` 即於 TX2 提交且連線 `IDLE` 後自動完成 `FREEZE → MEASURE_START → MEASURE_RESULT`、改版／衝突／撤回增量重測、失敗僅補缺件及多租戶隔離（跨租戶靜態 `retrieval` 仍回 `PermissionError`；`ONBOARDING_NOT_STARTED` 可於導入後重播補建）；`Onboarding.change_with_question_bank` 於交易外自動刷新既有題庫 | Python 3.12.3 / pytest 8.3.4；`test_question_bank_repro.py` + `test_question_bank_integration.py` **13 passed**（1.29s，退出碼 `0`）；`tests/full_v1/onboarding` + `tests/full_v1/source_context` **402 passed**（37.30s，退出碼 `0`）；`test_ragflow_holdout.py` **22 passed**（退出碼 `0`）；`py_compile`、`validate_repository.py`（1618 條連結）、`check_secret_hygiene.py`、`full_v1_inventory.py` 皆退出碼 `0` | 本 VM 無 PostgreSQL 16：`tests/db/full_v1_onboarding` + `tests/db/full_v1_source_context` **85 skipped**（退出碼 `0`，不計通過），待 PR #549 hosted CI `db-repository-tests` 實跑；未執行真實模型、真實 RAGFlow 或正式上線；`scripts/ragflow_holdout.py` 與 `question-bank-acceptance-options.md` 未修改 |

#### 母卡第 2 輪退修（PR #549 `762c1a50` → 續修候選）

- 退修來源：`Codex2` 對候選 `762c1a5040654c23f8154624c3fa5da4104df58d` 的 F1 第 2 輪退修（阻擋 acceptance 1／4）：指出 `762c1a50` 仍仰賴全域可變 hook（`_DEFAULT_INDEX_CHANGE_COORDINATOR`）與測試 `with bind_source_pipeline()` context manager，未配置時靜默回傳無 `FREEZE`/`MEASURE`；修正邊界為以正式不可變派送器／受管組裝常駐持有並注入 `OnboardingQuestionBank`，且未配置時不得靜默成功。
- 範圍說明：`services/application/__main__.py` 為離線開發 WSGI 入口（全檔未匯入或呼叫任何 `ragflow_sync` / `source_context` / 模型），不在本卡 `write_scopes` 且屬平行任務 `VOICE-E2E-TRAVEL-01-DEV-71` 範圍，因此本次依退修修正邊界（「讓正式 ingestion dispatcher 明確持有/注入」）於本卡授權 `write_scopes` 內完成不可變 `SourceIngestionDispatcher` 與 `ManagedOnboardingRuntime` 常駐組裝及失敗封閉，未越界修改 `services/application/`。
- 修正前重現（唯讀 `/tmp` 解壓，未動活躍工作樹）：
  - `git archive 762c1a50` 放入新版 [test_question_bank_repro.py](../../../tests/full_v1/onboarding/test_question_bank_repro.py) 執行 `/tmp/dev63-venv/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/onboarding/test_question_bank_repro.py`：退出碼 `1`（`1 failed, 1 passed`：`AssertionError: 候選 762c1a50 缺少不可變正式派送器 ragflow_sync.SourceIngestionDispatcher`）。
  - `git archive 8f7fbffa` 同命令執行：退出碼 `1`（`2 failed`：缺 `services.onboarding.question_bank` 與 `ragflow_sync.SourceIngestionDispatcher`）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| F1 第 2 輪［阻擋，驗收 1／4］移除全域可變 hook 與暫時 context manager，改以不可變正式派送器與受管組裝常駐注入並對未配置失敗封閉 | `services/source_context/ragflow_sync.py`（刪除全域 hook 與 `use_index_change_coordinator`；新增 `_validate_index_change_hook`、`require_index_change` 參數、`SourceIngestionDispatcher`；`replay_document_index_change` 移除 `NO_COORDINATOR` 靜默分支並強制要求 `on_index_change`）；`services/onboarding/question_bank.py`（刪除 `bind_source_pipeline`；新增 `build_source_dispatcher`、`ManagedOnboardingRuntime`、`compose_onboarding_runtime`；`reconcile_source`／`withdraw_source` 帶 `require_index_change=True`）；`services/onboarding/service.py`（刪除 `bind_source_pipeline`；新增 `source_dispatcher` 驗證、`compose_managed`、`change_with_question_bank` 寫入前失敗封閉）；測試 `test_question_bank_repro.py::test_formal_managed_composition_permanently_wires_question_bank_and_rejects_unconfigured`、`test_question_bank_integration.py`、`tests/full_v1/source_context/test_question_bank.py::test_source_ingestion_dispatcher_permanently_wires_reconcile_withdraw_replay_and_fails_closed`；PG `tests/db/full_v1_onboarding/test_question_bank_onboarding.py::test_formal_ragflow_sync_coordinator_pg16_lifecycle_and_cross_tenant_isolation` | `762c1a50` 重現退出碼 `1`（1 failed, 1 passed）；`8f7fbffa` 退出碼 `1`（2 failed）。修正後全 repo `services/` 無任何全域可變 hook 殘留；未配置 `SourceIngestionDispatcher`、`compose_onboarding_runtime`、`Onboarding.compose_managed`、`reconcile/withdraw(require_index_change=True)`、`replay_document_index_change` 與 `change_with_question_bank` 皆於 DB 寫入與外部 I/O 前拋 `ValueError`；以 `compose_onboarding_runtime` 常駐派送直接完成 `INDEXED → FREEZE → MEASURE_START → MEASURE_RESULT`、`replay → UNCHANGED`、`withdraw → WITHDRAW_PENDING + MEASURED`、動態業態升版刷新與跨租戶隔離 | Python 3.12.3 / pytest 8.3.4；定向 3 檔 **72 passed**（2.82s，退出碼 `0`）；`tests/full_v1/onboarding` + `tests/full_v1/source_context` **402 passed, 17 warnings**（36.42s，退出碼 `0`）；`test_ragflow_holdout.py` **22 passed**（4.812s，退出碼 `0`）；`py_compile`、`validate_repository.py`、`check_secret_hygiene.py`、`full_v1_inventory.py` 皆退出碼 `0` | 本 VM 無 PostgreSQL 16：`tests/db/full_v1_onboarding` + `tests/db/full_v1_source_context` **85 skipped**（退出碼 `0`，不計通過），待 PR #549 hosted CI `db-repository-tests` 實跑；未觸及 `services/application/`、`scripts/ragflow_holdout.py` 與 `question-bank-acceptance-options.md`；未執行真實模型、真實 RAGFlow 或正式上線 |
