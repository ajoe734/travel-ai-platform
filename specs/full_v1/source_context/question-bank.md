# 自動知識題庫契約與驗收紀錄

- 開發任務：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV`，Owner `Claude`，Reviewer `Codex2`。
- 原卡：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`。原卡的交付、相依與外部驗收不變，接回位置見[第 9 節](#9-交回原卡)。
- 基準：`dev` `fbf1fc78671b928ec47a43bc12aa4d9c22d473d4`。
- 程式：[question_bank.py](../../../services/source_context/question_bank.py)、[ragflow_sync.py](../../../services/source_context/ragflow_sync.py)、[ragflow_holdout.py](../../../scripts/ragflow_holdout.py)。
- 正式驗收方案比較：[question-bank-acceptance-options.md](question-bank-acceptance-options.md)，待使用者決定。

> **使用限制**：自動題庫的結果不得登錄為 `ragflow_measurements`，也不能代替人工標註。本卡只用合成來源、假引擎與假模型，沒有量測真實題目品質。

## 1. 流程

1. `reconcile_document_index` 確認 `INDEXED` 並提交後，或 `withdraw_source_document` 提交後，呼叫選用的 `on_index_change`。`question_bank.index_change_hook` 可直接作為此參數。
2. `refresh_bank` 比對目前來源與上次凍結的狀態。沒有變動就結束，不呼叫模型。
3. 平台依登記事實決定題型、主題與依據，出題者只寫問句。
4. 盲標者只收到問句與全部片段，獨立判定。兩者一致才計分。
5. 題目、答案與依據寫入 `QUESTION_BANK_FREEZE`。
6. `measure_bank` 先寫入 `QUESTION_BANK_MEASURE_START`，才送出第一次檢索。
7. `merchant_projection` 產生商家看得到的結果。

模型、讀取原文與檢索都在資料庫交易之外執行。寫回前重新核對來源與題庫版本，不符就回 `STALE`，不寫入。

`on_index_change` 失敗不改變索引或撤回結果，另以 `index_change_error` 列出例外類型。沒有掛上通知的變動也不會漏掉，`measure_bank` 會回 `REFRESH_REQUIRED` 並停止檢索。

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

引擎的片段識別含隨機值，無法事先標註，因此以文件版本為單位計分，與既有實機量測相同。尚未量測的題目列為缺測，不從分母移除。`UNKNOWN` 不算拒答。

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

## 9. 交回原卡

原卡在 `FV1-ONBOARD-DYNAMIC-VERTICAL-20261226` 完成後接續：

1. 把該卡的業態設定轉成第 3 節的格式，只傳入可由文件回答的主題。
2. 在 onboarding 的對帳與撤回呼叫加上 `on_index_change=index_change_hook(...)`。
3. 提供 `read_text`，從已核准快照取出文字。片段要包含登記事實的摘錄，否則會列為 `FACT_NOT_IN_TEXT`。
4. 注入已核准的模型：`QuestionAuthor` 出題，另一個模型的 `EvidenceJudge` 盲標。盲標模型不宜與線上判定相同，否則兩邊的共同錯誤不會被發現。
5. 以 `retrieval_observer` 接正式檢索，並補導入流程的整體驗證。

已知限制：

- 同主題以登記事實的 `predicate` 判斷。沒有登記為事實的新內容，只會重判沒有答案題與撤回題。
- 盲標一次送出該範圍的全部片段，沒有分批。文件很多時可能超過模型上限，會列為缺口而不是截斷。
- `scope_event` 不可刪除，因此撤回後問句仍會保留在稽核紀錄中，但不含原文。若需要到期清除，須另建資料表與遷移，這超出本卡的寫入範圍。
- [ragflow-holdout.md](ragflow-holdout.md) 第 2.2 節尚未列出 `auto_generated`，該檔不在本卡的寫入範圍。在它更新前，以本文件第 6 節為準。
