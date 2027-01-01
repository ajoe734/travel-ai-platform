# 自動知識題庫契約與驗收紀錄

- 開發任務：
  - `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV`，Owner `Claude`，Reviewer `Codex2`（基準 `dev` `fbf1fc78671b928ec47a43bc12aa4d9c22d473d4`，已合併為 `#540`）。
  - `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2`，Owner `Antigravity`，Reviewer `Claude`（基準 `origin/dev` `3d625232c1334d99f6c896541c11f76731c9d045`，接續 `#540`）。
- 原卡：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`。接線與驗收見[第 9 節](#9-原卡接線與驗收)。
- 程式：[question_bank.py](../../../services/source_context/question_bank.py)、[ragflow_sync.py](../../../services/source_context/ragflow_sync.py)、[ragflow_holdout.py](../../../scripts/ragflow_holdout.py)。
- 正式驗收方案比較：[question-bank-acceptance-options.md](question-bank-acceptance-options.md)，待使用者決定。

> **使用限制**：自動題庫的結果不得登錄為 `ragflow_measurements`，也不能代替人工標註。本卡只用合成來源、假引擎與假模型，沒有量測真實題目品質。

## 1. 流程

1. `reconcile_document_index` 確認 `INDEXED` 並提交後，或 `withdraw_source_document` 提交後，先確認連線已恢復 `IDLE`，再呼叫 `on_index_change`。兩個函式預設必須提供通知，缺少時在交易與外部 I/O 前以 `ValueError` 拒絕。只有隔離量測與低階同步測試可明示 `require_index_change=False` 排除。`question_bank.index_change_hook` 是單一受控入口，將增量更新與自動量測串成同一流程。
2. 呼叫端建立 `index_change_hook` 時必須注入已授權的量測依賴：`observe`，或同時注入 `retrieval`（可為 `RegisteredRetrieval` 物件或依 `BankScope` 回傳檢索物件的工廠）與 `judge`（經由 `retrieval_observer` 串接）。`index_change_hook` 在建立時即驗證 `business`、`author != label`、量測依賴、`run_id` 以及 `source_kind`/`engine` 契約，並在出題前驗證 `retrieval` 的 `session`、`selected`（租戶範圍）、`service_id` 與 `language` 與目標 `BankScope` 一致。
3. 執行時先確認 `MANAGER` 權限與 `ragflow_document_sync` 紀錄，再呼叫 `refresh_bank` 比對目前來源與上次凍結狀態。
4. 平台依登記事實決定題型、主題與依據，出題者只寫問句；盲標者只收到問句與全部片段，獨立判定，兩者一致才計分。
5. 題目、答案與依據寫入不可改寫的 `QUESTION_BANK_FREEZE`。
6. 若 `refresh_bank` 結果為 `FROZEN` 或 `UNCHANGED`，隨即呼叫 `measure_bank`：先提交 `QUESTION_BANK_MEASURE_START`，才送出第一次檢索，完成後寫回 `QUESTION_BANK_MEASURE_RESULT`。`retrieval_observer` 遇檢索失敗、判定器拋例外或 `_apply_verdict` 拒絕不合法判定時不產生 `answer`（不得吞錯轉成 `UNKNOWN`），由 `measure_bank` 記錄例外類型於 `errors` 並保留於 `incomplete`（`status: "INCOMPLETE"`、`retryable: true`），重播只補測缺件且已完成項目不會重複檢索；判定器正常回傳的 `EvidenceVerdict("UNKNOWN")` 屬有效判定，照常寫入量測結果。
7. `merchant_projection` 產生商家看得到的結果。

`index_change_hook` 回傳摘要含 `status`、`bank_id`、`retryable`、`refresh_status` 與 `measurement`（`status`、`run_id`、`measured`、`incomplete`、`errors`、`retryable`；若 `refresh_bank` 回 `STALE` / `SOURCE_TEXT_UNAVAILABLE` / `MODEL_FAILED` / `NO_ELIGIBLE_SOURCE` 則 `measurement` 為 `null`）。無變動且全部題目已量測時，`status` 與 `measurement.status` 皆為 `UNCHANGED`，`measured` 為空，不新增 `scope_event` 也不重複檢索。

模型、讀取原文與檢索都在資料庫交易之外執行。寫回前重新核對來源與題庫版本，不符就回 `STALE`，不寫入。

`on_index_change` 失敗不改變索引或撤回結果，另以 `index_change_error` 列出例外類型（不洩漏例外訊息）。明示排除通知的變動也不會被當成最新結果，`measure_bank` 會回 `REFRESH_REQUIRED` 並停止檢索。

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
| 索引落後、同意或期間暫時失效 | 不換題也不重標。依據該來源的題目暫停量測，恢復後沿用原結果。沒有答案題在全部來源都暫停時才停測 |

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
- 受管入口每次通知後，在 `index_change.merchant` 回傳這份投影，商家從同一次索引、撤回或重播的回應取得補問。
- 傳入 `business` 時，題庫凍結的業態版本不同就回 `REFRESH_REQUIRED`，品質狀態為 `INCOMPLETE`。
- 惡意題與盲標不一致時一律請商家檢查文件（`REVIEW_DOCUMENT`），不把攻擊問句列為資料衝突。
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

## 9. 原卡接線與驗收

任務 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`，Owner `Claude`，Reviewer `Antigravity2`。
基線為 `dev` `e391ed11`，合併 [#549](https://github.com/ajoe734/travel-ai-platform/pull/549) 的
`bbe7b8f2` 並保留原作者。接線契約見[受管導入與自動題庫通知](../onboarding/README.md#受管導入與自動題庫通知)。

### 三輪退修的反例重跑

| 退修 | 反例 | 在 `e391ed11` 的結果 | 處理 |
| --- | --- | --- | --- |
| 第 1 輪 `a592d9fa` | 直接呼叫索引或撤回，不帶通知函式，仍完成且沒有題庫事件 | 仍失敗 | 兩個函式改為預設拒絕，量測與低階測試明示排除 |
| 第 2 輪 `762c1a50` | 依賴測試設定的全域通知 | 已由 DEV-3 解決 | 沿用不可變的派送器 |
| 第 3 輪 `bbe7b8f2` | 派送器沒有正式呼叫端，`__main__.py` 使用 `Onboarding({})` | 已由 DEV-3 至 DEV-5 解決，但缺少從預設入口的驗證 | 不建立假協作器。新增預設入口測試，證明已有索引時的導入、索引、撤回與重播共 7 種操作都回 422，且不留紀錄。協作器改由產品組裝，見[受管組裝](#受管組裝) |

另由正式入口找到下列缺口，均已修正：

| 缺口 | 修正前 | 修正後 |
| --- | --- | --- |
| 多業態據點撤回未登記歸屬的文件 | 通知以 `ValueError` 失敗，撤回題沒有重測 | 沿用題庫原業態並完成重測 |
| 確認其中一個業態 | 同渠道其他題庫被改成該業態，題目全數更換 | 已登記歸屬優先，其他題庫不變 |
| 同一題庫只有部分文件登記業態 | 通知未登記的文件時失敗 | 依範圍內全部有效文件的登記決定 |
| 同一題庫的文件登記為不同業態 | 題庫隨最後通知的文件切換 | 回 `VERTICAL_CONFLICT`，不改動題庫 |
| 出題與標註不一致 | 正式入口的回應沒有補問內容 | `index_change.merchant` 列出補問 |
| 全部來源暫停 | 沒有答案題被移除，恢復後重新出題 | 保留原題與結果 |

### 驗收對照

| 驗收項 | 位置與測試 | 修正前 → 修正後 |
| --- | --- | --- |
| 1. 核准並索引後自動產生 | `reconcile_document_index`、`withdraw_source_document`、`SourceIngestionDispatcher`；`test_managed_source_notification`、`test_default_dev_entry_refuses_every_source_operation`、`test_reconcile_requires_index_change_before_transaction_or_io`、`test_withdraw_requires_index_change_before_transaction_or_io` | 後兩例失敗 → 通過。前兩例在基線已通過。協作器由產品建立的整條鏈另由 `test_managed_assembly_runs_index_revision_withdrawal_and_replay_with_formal_components` 核對，見[受管組裝](#受管組裝) |
| 2. 五類題目附來源版本與依據 | `_targets`；`test_five_kinds_follow_revision_and_withdrawal_through_managed_commands` | 基線已符合，補上從 HTTP 入口走索引、換版與撤回的案例 |
| 3. 獨立標註，不一致轉補問 | `_judge`、`_merchant_question`、`OnboardingQuestionBank.__call__`；`test_disagreement_returns_a_merchant_question_without_scoring_or_source_text`、`test_malicious_question_labelled_as_conflict_asks_to_review_the_document` | 失敗 → 通過。測試替身使用 #645 的 `EvidenceVerdict`（含原句），正式判證器未修改 |
| 4. 只更新受影響題目並重測 | `_bank_verticals`、`Bank.held`；`test_withdrawing_an_unbound_document_retests_the_bank_it_started`、`test_requested_vertical_never_rebinds_a_bank_registered_to_another`、`test_every_document_in_a_bank_uses_the_registered_vertical`、`test_documents_registered_to_different_verticals_never_share_a_bank`、`test_suspending_every_source_keeps_questions_and_results`、`test_projection_requires_refresh_after_the_business_changes` | 失敗 → 通過 |
| 5. 獨立標示，不作正式證據 | `scripts/ragflow_holdout.py` 未修改；`test_auto_generated_annotations_are_scored_but_never_eligible`、`test_cli_auto_generated_scores_with_pinned_engine_but_never_live_eligible`、`test_changing_engine_retests_everything_and_never_mixes_results`、`test_ingest_polling_explicitly_excludes_automatic_question_bank` | 基線已符合。未量測的題目留在分母，正式收證工具拒收 |
| 6. 跨租戶與原文零洩漏 | `StoreSession`、RLS、`merchant_projection`；PG `test_managed_onboarding_pg_replay_withdrawal_and_cross_tenant_isolation` | 補上兩店補問內容的檢查，並改由產品組裝執行，兩店共用一組連線。本機沒有 PostgreSQL，由完整 CI 實跑 |
| 7. 兩種正式驗收做法的比較 | [比較頁](question-bank-acceptance-options.md) | #540 已完成。本次只補上現行判定器的量測結果，方案與驗收條件未修改 |
| 8. 同候選 CI 與獨立審查 | 由候選流程記錄 | 候選 SHA 與結果記於 PR 與任務交接 |

修前與修後使用同一組測試檔。修前將測試檔放入 `e391ed11` 的匯出目錄執行：

```bash
python3 -m pytest -q tests/full_v1/application/test_onboarding_question_bank_wiring.py tests/full_v1/onboarding \
  tests/full_v1/source_context/test_question_bank.py tests/full_v1/source_context/test_ragflow_sync_unit.py
```

同一組 296 項在 `e391ed11` 為 10 失敗、286 通過，退出 1。本分支 296 通過，退出 0。Python 3.12.3、pytest 8.3.4。

| 命令 | 結果 |
| --- | --- |
| `python3 -m pytest -q tests/full_v1/onboarding tests/full_v1/source_context tests/full_v1/application tests/test_ragflow_live_measurement.py` | 2,028 通過、23 失敗，退出 1。失敗全在 `test_merchant_connection.py`、`test_merchant_rules.py`、`test_merchant_settings.py`，原因是 `test_http_entrypoint.py` 的固定登入時刻已過期而回 401。`e391ed11` 的失敗清單完全相同，由共用修正處理，本卡不改該檔 |
| `python3 -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_holdout.py'` | 22 通過，退出 0 |
| `python3 scripts/validate_repository.py`、`scripts/check_secret_hygiene.py`、`scripts/full_v1_inventory.py` | 各退出 0 |
| `tests/db/full_v1_onboarding`、`tests/db/full_v1_source_context`、`tests/db/full_v1_voice/test_travel_gateway_pg.py` | 本機沒有 PostgreSQL，118 跳過，不計為通過。`ae51f656` 的[完整檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/53027287700) `db-repository-tests` 實跑，這 118 項全過。其後產品碼與 PostgreSQL 測試沒有變動，交審候選仍須重跑 |

### 來源有效期與舊版清除

`ae51f656` 之後的修正。產品碼沒有變動，只改測試與維運手冊。

| 缺口 | 修正前 | 修正後 |
| --- | --- | --- |
| 固定來源的查詢使用主機時間。`test_3bca70e5_p1_v1_1_0_ingestion_status_full_lifecycle_reconcile_and_recovery` 有兩處 `knowledge_search` 沒有帶 `clock` | 以 `EFF_UNTIL`（`2027-01-14T08:00:00Z`）前一秒、當刻與後一秒執行，結果為通過、失敗、失敗，失敗處都是 `NO_ANSWER != FOUND` | 兩處明示 `BASE_TIME`，三個時刻都通過。另以 `EFF_UNTIL` 當刻查詢，須為 `NO_ANSWER` 且零引用 |
| 手冊清除舊版的步驟沒有說明通知 | 照原步驟執行會以 `ValueError` 拒絕 | 新版已 `INDEXED` 且題庫已更新時，明示 `require_index_change=False` |
| 手冊撤回停住版次的步驟沒有說明通知 | 同樣以 `ValueError` 拒絕。此時題庫仍以舊版為依據，不能略過 | 帶 `on_index_change`。舊題目暫停，新版次索引後重測 |

後兩項由 `test_stuck_revision_is_notified_and_only_superseded_cleanup_may_skip` 驗證。
全部 `knowledge_search` 呼叫已逐一核對：`test_ragflow_sync_unit.py` 都有帶 `clock`，
PostgreSQL 測試與實機量測腳本沒有帶，但來源有效期從執行當下起算 30 天，不受固定日期影響。

### 受管組裝

`78b888a8` 的受管入口會呼叫協作器，但產品碼沒有任何地方以正式元件建立協作器，只有測試會建。
這是組裝缺口，不是既有行為的錯誤，因此沒有「舊版失敗」的行為重現，以靜態核對與改壞產品碼的結果為證。

| 呼叫鏈 | 位置 |
| --- | --- |
| 組裝 | `managed_onboarding` 以 `QuestionBankProviders` 建立 `QuestionAuthor`、`EvidenceJudge` 與 `RegisteredRetrieval` 工廠，交給 `Onboarding` |
| 入口 | `create_application(onboarding=...)` → `build_onboarding_runtime` 核對派送器與協作器為同一組 |
| 命令 | `POST /v1/onboarding/commands` → `StoreServices.onboard` → `Onboarding.change_with_question_bank` → `SourceIngestionDispatcher` |
| 事件 | 索引、撤回或重播提交後 → `OnboardingQuestionBank.__call__` → `index_change_hook` → `FREEZE`、`MEASURE_START`、`MEASURE_RESULT` |

`test_managed_assembly_runs_index_revision_withdrawal_and_replay_with_formal_components` 從 HTTP 入口執行這條鏈，
只替換登入、SQL、模型用戶端、引擎傳輸、快照與憑證。逐步核對事件順序、檢索次數與量測題數相等，
早餐文件不受接駁文件的新增、換版與撤回影響，重播不增加任何呼叫。PostgreSQL 隔離測試改用同一組裝，兩店共用一組連線。

將產品碼逐一改壞後執行，對應測試都失敗：

| 改壞的位置 | 失敗的測試 |
| --- | --- |
| `SourceIngestionDispatcher._hook` 不呼叫協作器 | 上列受管組裝測試 |
| `_affected` 一律視為受影響 | 同上，早餐題被重新標註 |
| 檢索使用錯誤語言 | 同上 |
| 不檢查出題與盲標的模型名稱 | `test_managed_assembly_rejects_missing_or_shared_providers` |
| 可回答題不比對依據版本 | `test_stuck_revision_is_notified_and_only_superseded_cleanup_may_skip` |

倉庫內的 `create_application` 呼叫端只有 `create_dev_application` 與 `PhoneAcceptanceHarness`，都是離線隔離環境。
`run_full_v1.py` 禁止對外連線，合成登入也沒有受管寫入權，因此預設入口維持 422，不掛載協作器。
正式部署程式不在倉庫內，由部署端以真實連線呼叫 `managed_onboarding`。

### 同步 `dev` 後的重驗

合併 `origin/dev` 的 `2691206b`，沒有衝突。#654 的三個測試檔與 `dev` 逐位元組相同。
`66e152bb` 與 `78b888a8` 快速檢查中的商家登入失敗不再出現。Python 3.12.3、pytest 8.3.4、psycopg 3.2.3。

| 命令 | 結果 |
| --- | --- |
| `python3 -m pytest -q tests/full_v1/onboarding tests/full_v1/source_context tests/full_v1/application tests/test_ragflow_live_measurement.py`，於合併提交 `e85f1352` | 2,053 通過，退出 0，含原失敗的 23 項 |
| `python3 -m pytest -q tests --ignore=tests/db`，於加入受管組裝後的 `8c539777` | 10,377 通過，退出 0 |
| 上節同一組測試檔。`78b888a8` 的測試檔放入 `2691206b` 的匯出目錄，對照加入受管組裝後的 `8c539777` | `2691206b` 為 11 失敗、286 通過，退出 1。`8c539777` 為 299 通過，退出 0，多出的 2 項是受管組裝測試 |
| `python3 -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_holdout.py'` | 22 通過，退出 0 |
| `python3 scripts/validate_repository.py`、`scripts/check_secret_hygiene.py`、`scripts/full_v1_inventory.py` | 各退出 0 |
| `tests/db/full_v1_onboarding`、`tests/db/full_v1_source_context` | 本機沒有 PostgreSQL，96 跳過，不計為通過。由同版完整檢查實跑，結果記於 PR |

### 草稿比對

本機草稿 `56fccc5f`、`8c5008f3` 只作逐檔比對。業態歸屬、補問、暫停與預設拒絕的問題由草稿提示，
在最新 `dev` 重現後以較小的改法修正。下列差異沒有採用：

- `service.py` 的差異。#643 合併前該檔不得修改，上述修正都在題庫協作器內完成。
- 撤回回執的並行處理、索引期間變更登記的檢查，以及模型用戶端介面檢查。這些與題庫通知無關，本卡沒有重現失敗。
- 快照讀取器與選用包裝器。正式路徑沒有呼叫端。組裝改以較小的 `managed_onboarding` 完成，沒有沿用草稿。

### 已知限制

- 同主題以登記事實的 `predicate` 判斷。沒有登記為事實的新內容，只會重判沒有答案題與撤回題。
- 盲標一次送出該範圍的全部片段，沒有分批。文件很多時可能超過模型上限，會列為缺口而不是截斷。
- `scope_event` 不可刪除，因此撤回後問句仍會保留在稽核紀錄中，但不含原文。若需要到期清除，須另建資料表與遷移，這超出本卡的寫入範圍。
- 多業態據點的文件都沒有登記歸屬，也沒有原題庫時，通知會失敗並列出 `index_change_error`。商家以 `SOURCE` 指定業態後即可補建。
- 倉庫內沒有正式部署程式，模型連線、核准快照的讀取與憑證須由部署端提供給 `managed_onboarding`。因此沒有真實模型、真實 RAGFlow 或真實商家文件的結果。
