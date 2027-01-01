# FV1-ONBOARD 既有資料導入與驗收

基線為第一版 [導入里程碑](../../../docs/architecture/travel-ai-operating-heart/02-guided-onboarding.md)、[逐屏互動 §4](../../../docs/architecture/travel-ai-operating-heart/13-full-v1-uiux.md) 及 [J-01 驗收](../../../docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)。本次 v1 新增後端命令與可恢復快照，沿用既有 Progress、來源治理及連接器。UI-01、02、19、20 消費以下投影，本次範圍不含前端。動態業態設定契約、硬編碼盤點與驗收紀錄見 [動態業態設定與盤點](dynamic-vertical.md)。

## 呼叫契約

依序安裝 0014、services/organization/install.sql、services/source_context/install.sql 與 services/onboarding/install.sql。uninstall.sql 會刪除導入歷史，只用於空白驗證環境。由服務端建立 Onboarding(connectors, authority)，在 StoreSession.command(scope) 內呼叫 resume(ctx, channel) 或 change(ctx, channel, expected_revision, action, **args)。只接受當前據點 MANAGER，切店必須換 scope。據點即 tenant，渠道使用實際鍵。空白回傳 EMPTY 與 revision 0。每次寫入追加一版及操作者，版本不符須重新讀取。

| 里程碑 | 命令與資料 | 恢復後的判讀 |
| --- | --- | --- |
| SCOPE | START 傳 services、work，ADVANCE 只移動游標 | 多業態共用工作清單，允許略過缺項。visited 記錄已離開的步驟。 |
| SOURCES | SOURCE 傳服務端 Source，重讀沿用 ref。文件與表格由 source_context.record 和資料同意流程先登記 | sources 保留時間、版本、狀態、原因及重試動作。answers 每次依當前用途及期間解析。 |
| DIFFERENCES | UNDERSTAND 傳 questions 三元組 (field, service, predicate)，CONFIRM 傳 field、answer_ref，SELECT 傳 field、account | missing 列未取得的設定，answers 顯示個別服務的 MISSING 或 CLARIFY。多個候選未指定前 responsibilities 為空值，失聯不改選同步來源。 |
| POLICY | 依操作使用既有有效 grant，或 POLICY 傳 operation、含時區的 expires_at 設定模擬範圍 | 缺少 authority 時不推定已有批准。WITHDRAW 撤回本地模擬設定並阻止自動套用，不撤銷外部授權。 |
| REHEARSAL | REHEARSE 傳 operation、input_ref，一般詢問另傳 service、predicate。ENABLE 與 PAUSE 各傳 operation | rehearsal_history 保存預期分流或查詢證據，不留答案副本。ready 可選擇啟用，available 只列 ACTIVE_SIMULATION。 |

操作演練只預覽執行條件與例外接續，沒有外部 I/O。正式執行仍需核對完整工作、授權內容、旅客同意與查核證據。沙箱帳號和測試結果無法開通正式環境。原系統接續由 next_step、account 及 gaps 指示，不宣告操作已完成。

## 本輪驗收紀錄

程式版本 631cc3d488aac175c7152415ed0a02547e443712，Python 3.12.3。初次交審，無前輪退修。下表的單元測試在 tests/full_v1/onboarding/，PG 案例在 tests/db/full_v1_onboarding/test_onboarding.py。實作位置均相對 services/onboarding/。

| 驗收或觸發情境 | 實作依據 | 案例與結果 |
| --- | --- | --- |
| 001、002 文件客服及旅行社供應關係 | service._answers、source_context.lookup、progress.Progress.pending | test_documents_do_not_provide_live_inventory、test_agency_references_and_partial_read 通過。PG test_document_only_and_supplier_references 待驗。 |
| 003、004 據點切換及同名服務 | service._load、_account、install.sql 的 onboarding_revision RLS | test_scope_is_required_on_read_and_source_update 通過。跨交易切換及同名來源見同一 PG 案例，待驗。 |
| 031 唯一操作來源與唯讀接續 | progress.Progress.operation_source、readiness.inspect_operation | test_conflicting_routes_are_field_specific、test_retry_does_not_change_responsibility、test_read_only_and_designated_fallback 通過。 |
| 048 空白、部分、失敗、缺授權 | service._view、Onboarding.resume | test_resume_every_milestone、test_independent_read_and_capability_gaps 通過。PG test_source_retries_keep_known_settings_and_distinct_next_steps 待驗。 |
| 059 逐項能力、演練與啟停 | readiness.evaluate、service.Onboarding.change | test_media_have_separate_evidence、test_activation_requires_current_proof_and_policy 通過。PG test_restore_rehearse_selectively_enable_pause 待驗。真實電話、渠道與供應商未驗。 |
| 同一輸入再次演練 | progress.Progress.__post_init__ 改以修訂區分執行次數 | 392c3cc 加入 test_repeat_rehearsal_after_restoring_same_input 後以 -k repeat 重現重複欄位 ValueError，退出 1。4b87f83 起通過，退出 0。 |

以 /tmp/fv1dataenv/bin/python 執行 -m pytest -q tests/full_v1/onboarding tests/db/full_v1_onboarding -rs，退出 0，13 通過、3 跳過。VM 未提供 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，正式 schema、app_role、RLS 及跨交易行為待 Repository validation 的 PostgreSQL job。未啟動服務、瀏覽器或部署。

同版執行 python -m pytest tests --ignore=tests/db -q --disable-warnings，618 通過、307 個警告，退出 0。python3 scripts/validate_repository.py 與 python3 scripts/check_secret_hygiene.py 均通過，退出 0。候選完整 SHA 與 hosted CI 結果由 PR 及任務交接紀錄對照。

## PR #67 首輪 CI 修復與回歸

以下更新前表的 PG 待驗結果。舊候選 f2fb49a2246e3e653040bedd5bc85f9fd9f93d6f 的 [db-repository-tests](https://github.com/ajoe734/travel-ai-platform/actions/runs/50069288876/job/154360227842) 退出 1，148 通過、1 失敗。修復版 9d850e6c910716149ccfdda4dad4a5d7339f05cb 的 [PR 驗證](https://github.com/ajoe734/travel-ai-platform/actions/runs/50070017946) 與 [push 驗證](https://github.com/ajoe734/travel-ai-platform/actions/runs/50070005150) 均成功。PR 的 PostgreSQL 測試退出 0，149 通過。

| 驗收或觸發情境 | 正式路徑與修正邊界 | 舊版 → 修復版 |
| --- | --- | --- |
| 001–004 同服務有網站與政策文件 | test_onboarding.publish → source_context.service.record → full_v1.record_source。0014 的唯一鍵含據點、帳號、external_ref、用途與版次。測試改為顯式傳入來源鍵，保留相同 Fact.service，核對兩個引用與撤回後的結果。未修改正式限制或服務。 | test_document_only_and_supplier_references 在第二筆寫入觸發 UniqueViolation → 通過，含切店及旅行社多供應關係。 |
| 048 來源重試與恢復 | Onboarding.resume、_view | test_source_retries_keep_known_settings_and_distinct_next_steps 兩版均通過。 |
| 031、059 來源責任、演練與啟停 | Progress.operation_source、Onboarding.change、readiness.evaluate | test_restore_rehearse_selectively_enable_pause 兩版均通過。多來源衝突另由前表單元測試驗證。 |

修復版重跑前述本機命令，導入 13 通過、3 因缺 PG 連線跳過，非 DB 618 通過，儲存庫與敏感資訊檢查均退出 0。Hosted PG 使用正式 schema 與 app_role，連接器為模擬。未驗 UI、真實渠道、供應商或部署。後續僅補此證據，最終候選另由 PR 同版 CI 核對。

## PR #67 授權與導入恢復退修

依 Antigravity2 對 [PR #67](https://github.com/ajoe734/travel-ai-platform/pull/67) 的退修，舊版為 `ade052e9a8976bbee094096e4e12633504dd7582`，命令修正版為 `5bc3315a49709eae57488e9e4b329f66a4ff854b`，加入 PG 回歸後為 `918467b06df6bba7f5ee8a281830ed0065f8796e`。最終候選只補驗收文件，完整 SHA 由任務交接與 PR head 對照。

| 觸發情境與驗收 | 正式依據及修正位置 | 舊版重現 → 修正版 | 測試與邊界 |
| --- | --- | --- | --- |
| 1．059 自動套用持續政策 | [授權契約](../authorization/README.md)、authorization.policy.covers、onboarding.service._grant | 員工限定及未宣告跨資源範圍的批准都被帶入 → 僅 AI_AGENT 且明列 TENANT_TARGET_TYPE 可帶入，仍核對帳號、渠道、操作、餘額和唯一性 | test_grant_scope 由 1 通過、2 失敗變為 3 通過。PG test_auto_policy_and_withdraw 透過 AuthorizationService 建立及批准，先確認 get_grant 有效，再驗 ENABLE 與 WITHDRAW 後的阻擋。 |
| 2．048 萬用服務鍵 | Onboarding.change 的 UNDERSTAND、source_context.model.Question、onboarding_revision | 星號及前後含空白的星號都能寫入 → 寫入前拒絕整批 | test_wildcard 由 2 失敗變為 2 通過。PG test_understand_resume_and_conflicts 另驗跨交易版本未變及後續合法命令。未修改既有歷史快照。 |
| 3．002、048 旅行社來源關係 | UNDERSTAND 與 _answers 共用 _PREDICATES | 三組有效問題均被拒絕 → collection、fulfillment、notification 分別接受 collector、fulfiller、notifier，錯配仍拒絕 | test_relationship 由 3 失敗變為 3 通過。上述 PG 案例由無來源到同級來源衝突，逐欄核對 MISSING 與 CLARIFY。 |
| 建議．059 政策期限 | Onboarding.change 的 POLICY | 無時區時間與資料庫時間比較引發 TypeError → 先以 ValueError 明示須含時區 | test_naive_expiry 由失敗變為通過。合法時間沿用 test_restore_rehearse_selectively_enable_pause。 |

Python 3.12.3 使用 `/tmp/fv1dataenv/bin/python -m pytest -q tests/full_v1/onboarding/test_commands.py --tb=line`，同一組測試先放在舊版執行，退出 1（8 失敗、1 通過），修正後退出 0（9 通過）。單元測試替代 SQL 連線、get_grant 或載入的快照，期限案例另固定操作投影。PG 案例使用正式 schema、app_role、StoreSession、來源治理與授權 repository，僅使用合成身分、資料及模擬 PMS。

在 918467b 執行 `python -m pytest -q tests/full_v1/onboarding tests/db/full_v1_onboarding -rs --disable-warnings`，22 通過、7 因 VM 未設定 PG 連線跳過。執行 `python -m pytest tests --ignore=tests/db -q --disable-warnings`，627 通過、307 警告。兩者與 `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py` 均退出 0。001–004、031、048、059 既有案例沿用前表。未驗瀏覽器、真實供應商或部署。

918467b 的 [PR PostgreSQL job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50072757875/job/154372335989) 執行 `pytest tests/db -v`，退出 0，163 通過、9 警告。逐項核對導入 7 例均為 PASSED，含上述 3 組 grant 與 1 組跨交易問題。另一次 [分支 push 驗證](https://github.com/ajoe734/travel-ai-platform/actions/runs/50072744480) 也通過，分支 DB 136 項與 PR 合併測試的 163 項分開計算。

## 受管導入與自動題庫通知

2026-12-30 修訂，任務 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-3`。基線為
`dev@c34c9741`、[受管應用組裝](../application/README.md)及[既有題庫契約](../source_context/question-bank.md)。
沿用導入版本、來源同步紀錄與 `scope_event`，沒有新增資料表或變更正式驗收門檻。

部署端以 `managed_onboarding(connectors, QuestionBankProviders(...))` 建立導入服務，交給
`create_application(..., onboarding=...)`。部署端只提供模型用戶端與名稱、核准原文讀取器、憑證解析、檢索傳輸與能力，
以及來源連接器。`QuestionAuthor`、`EvidenceJudge` 與 `RegisteredRetrieval` 由產品組裝，RAGFlow 位址與憑證參照取自
當次據點的登記。出題與盲標使用同一個模型名稱時拒絕組裝。導入服務自行建立不可變的
`SourceIngestionDispatcher`，由現有 `StoreServices` 在組裝及每次命令核對協作器身分。
`OnboardingQuestionBank` 接受核准原文讀取器、獨立的出題與盲標，以及依
`(session, scope, bank_scope)` 建立的 `retrieval_factory` 或 `observe_factory`，兩者擇一。
原文讀取器依租戶、來源、版本、外部版號、位置與雜湊取核准快照，回傳 `SourceText`。
題庫再次核對租戶、來源、版本及雜湊。即時及交易欄位不作文件題目。
同一渠道、服務、語言、用途與可見性共用一份題庫，業態由其中全部有效文件決定。已登記的來源歸屬優先，
沒有登記時依序採用 `vertical_key`、受管 `vertical_resolver`、題庫原業態與唯一服務。解析器只能讀當次交易內的設定。
文件登記為不同業態時回 `VERTICAL_CONFLICT`，題庫不變。

`POST /v1/onboarding/commands` 沿用 `channel`、`expected_revision`、`action`、`args`。
每次驗證主管、選店範圍與版本。受管操作另需有效登入，合成帳號即使在開發工廠掛入同一服務也沒有寫入權。

| 命令 | 受管行為 | 回傳及重送 |
| --- | --- | --- |
| `START`、`SOURCE`、`CONFIRM_VERTICAL`、`SYNC_VERTICAL` | 沿用原導入命令。交易內按本據點與渠道選取已索引或已撤回的版本，依服務、語言、用途與可見性各取一份 | 提交後於閒置連線重讀各題庫範圍，回傳 `question_bank_refresh`。尚未索引的文件由後續對帳通知 |
| `RECONCILE_SOURCE` | `args` 只收 `source_id`、正整數 `revision`。依同店同渠道紀錄查核後，才向 `resolve(tenant, source_id, revision)` 取得連接器 | `source.index_state` 與 `source.index_change` 分列。只有確認 `INDEXED` 才通知 |
| `WITHDRAW_SOURCE` 或 `SOURCE_WITHDRAW` | 同上，另須 `reason`。從同步紀錄讀取治理用途，先阻擋檢索 | 即使遠端刪除仍在 `WITHDRAW_PENDING` 也通知。重送已撤回的版本只重播通知，遠端清理沿用既有查核流程 |
| `REPLAY_SOURCE` 或 `SOURCE_REPLAY` | 只收 `source_id`、`revision`。重查本店已提交狀態，不送引擎寫入 | 未達條件回 `NOT_ELIGIBLE`。已完成回 `UNCHANGED`，缺測時只補未完成題目。上述三種文件操作均不增加導入版本 |

索引先於導入完成時，受管派送器回 `ONBOARDING_NOT_STARTED` 與 `retryable=true`。
之後 `START` 會補送。通知失敗保留來源已提交的結果，`index_change_error` 只列例外型別。
重播使用同一來源與版本，既有題庫先凍結再量測。外部快照、模型與檢索都在交易外進行。
連接器、協作器、`vertical_key`、`run_id` 均不可由 HTTP 指定。內部導入命令在寫入任何
導入或業態版本前檢查指定業態及非空識別，若傳入識別產生器，於提交後呼叫並在題庫寫入前驗證回傳值。

未配置受管元件時，需要派送的命令回 `422 CAPABILITY_UNAVAILABLE`。沿用既有
`RESUME` 和無來源的普通導入功能。隔離量測使用預先固定的合成題目，在三處同步呼叫明示
`require_index_change=False` 且不傳通知函式。自動題庫沿用 `auto_generated`，不得標為
`human_labeled` 或登錄為 `ragflow_measurements`。

### 退修與驗收證據

[原 PR #549](https://github.com/ajoe734/travel-ai-platform/pull/549) 的 Codex2 三輪 F1
依次指出 `a592d9fa` 只有選用轉接、`762c1a50` 依賴測試設定的全域回呼、
`bbe7b8f2` 的派送器沒有實際呼叫端。這三版都可能完成索引卻未產生題庫事件。
[規劃決議 #558](https://github.com/ajoe734/travel-ai-platform/pull/558) 後，
[#572](https://github.com/ajoe734/travel-ai-platform/pull/572) 已將導入命令移到
`create_application → StoreServices.onboard`。本次從此入口補接 `change_with_question_bank`。
`__main__.py` 是隔離開發工廠，仍沿用同一應用與合成登入限制。

沿用原作者 ajoe734 的有效增量，保留原分支及審查紀錄。
`bbe7b8f2`（Antigravity）提供業態映射與受管派送設計。
`29789c7a`／`1d4197fa`（Codex）的量測隔離、`8b83bf33`／`e2366e24` 的共用業態解析及
`d9fc493e` 的寫入前驗證納入本次範圍。`dadb40bf` 的合成登入限制已在現有應用，
依 `1fb576b5` 不重建無呼叫端的轉接方法。

| Finding／驗收 | 依據與修正位置 | 重現及修正結果 | 證據與限制 |
| --- | --- | --- | --- |
| F1．導入、索引完成、撤回及重送漏通知 | `services/onboarding/service.py` 的受管命令、`services/onboarding/question_bank.py`、`ragflow_sync.py` 的派送器 | `2bcee6b6` 保留基線實作，前三種漏通知及重複對帳共 4 例缺少凍結與量測事件。接線後同四種事件斷言通過 | [HTTP 回歸](../../../tests/full_v1/application/test_onboarding_question_bank_wiring.py) 經正式應用、同步與題庫，替換登入、SQL、模型及引擎傳輸 |
| 未配置、越權及交易內通知 | `StoreServices.onboard`、`Onboarding._dispatch_document`、`_validate_index_change_hook` | 缺受管元件在外部操作前拒絕。`94cf3bf8` 新對帳命令曾回 400，收緊錯誤契約後測試退出 1，`8362a678` 回 422 | 上述 HTTP 測試與 [同步回歸](../../../tests/full_v1/source_context/test_ragflow_sync_unit.py) 核對角色、渠道、版本、零外送、IDLE 及通知失敗不改寫結果 |
| 跨租戶與重送 | `StoreSession.command`、`replay_document_index_change`、既有 `index_change_hook` | 模擬檢索失敗後只重測缺件，重送不再出題、量測或刪除 | [隔離 PG16](../../../tests/db/full_v1_onboarding/test_question_bank_onboarding.py) 用正式安裝檔、app_role、兩店與 RLS 核對讀寫、外送及撤回。待 hosted 實跑 |
| 業態及量測識別 | `Onboarding._change`、`validate_options` | 載入 `c34c9741` 的 `service.py` 執行 `START`，空白 run_id 及異業態各寫入一筆業態和導入版本，零寫入斷言退出 1。修正後無寫入 | [整合回歸](../../../tests/full_v1/onboarding/test_question_bank_integration.py) 涵蓋新舊版本、已索引與待索引和合法的提交後識別產生器 |
| 正式量測排除自動題庫 | `Travel.ingest`、`withdraw` 與 `reconcile_index` | `2bcee6b6` 三路均缺明示退出，修正後三路皆不帶回呼 | [量測回歸](../../../tests/test_ragflow_live_measurement.py) 只測命令及參數，未啟動引擎或付費模型 |
| 檔案界線與同版審查 | 比對 [#601](https://github.com/ajoe734/travel-ai-platform/pull/601) 的 `e7543e20` 與本卡差異 | 變更路徑交集為空。下列項目仍由原卡處理 | 最終分支、候選 SHA、PR 與快速檢查記在本卡交接。Claude2 獨審及核准後的同版完整 CI 由派工器記錄 |

修前在 `2bcee6b6` 執行下列命令，7 項失敗，退出 1。修正版透過受管命令觸發同一組事件，
不再由測試手動選擇通知函式。Python 3.12.3、pytest 8.3.4，未修改活躍工作樹的基線。

```bash
python3 -m pytest -q tests/full_v1/application/test_onboarding_question_bank_wiring.py tests/test_ragflow_live_measurement.py \
  -k 'managed_source_notification or sync_record_and_index_reconcile_read_committed_state or ingest_polling_explicitly_excludes or withdraw_and_retry_use_the_official' --tb=short
```

另補正式入口的隱含來源情境。`8362a678` 未配置題庫時，先完成 LINE 文件索引，再送出
不含 `args.sources` 的 `START`，意外回 200。上述 HTTP 檔的
`test_start_without_supplied_sources_cannot_skip_existing_index` 退出 1。
`96f4b527` 在寫入前查核同據點、同渠道已索引或已撤回的紀錄，有待通知版本時回 422，
無相關版本的 WEB 渠道仍可開始。連同導入及選店回歸共 121 項通過，退出 0。

在 `8362a678` 重跑修前命令，7 項通過，退出 0。以下為 `96f4b527` 的本機整體回歸。
最後一次提交只補此驗收紀錄，候選與快速檢查的實際檢出版本見任務交接。

| 命令 | 結果 |
| --- | --- |
| `python3 -m pytest -q tests/full_v1/onboarding tests/full_v1/source_context tests/full_v1/application tests/test_ragflow_live_measurement.py --disable-warnings --tb=short` | 1,456 通過，43 則警告，114.68 秒，退出 0。包含既有 holdout 測試 |
| `python3 -m pytest -q tests/db/full_v1_onboarding --disable-warnings -rs` | 10 跳過，退出 0。缺少隔離 PostgreSQL 連線，沒有資料庫通過證據 |
| `python3 scripts/validate_repository.py`、`python3 scripts/full_v1_inventory.py`、`python3 scripts/check_secret_hygiene.py` | 各退出 0，原檔 12 件、文件連結 1,719 個、JavaScript 5 件 |
| `git diff --check origin/dev...HEAD`、`python3 -m py_compile` 加上所有變更的 Python 檔案 | 各退出 0 |

### 留給原卡的範圍

- 低階 `reconcile_document_index`、`withdraw_source_document` 的預設拒絕與呼叫端遷移，
  已由原卡完成，見[原卡接線與驗收](../source_context/question-bank.md#9-原卡接線與驗收)。
- `services/source_context/question_bank.py`、`evidence_judge.py`、`knowledge.py` 與共用測試
  保留給 RAG 卡。原卡依實際合併的判證格式核對五種題型、盲標分歧、版本增量及商家投影，
  另驗文件格式、正式 holdout 分母與資格。原比較頁、依賴、阻塞及外部驗收保持不變。
- 本次只用合成資料與假模型。未付費、未部署、未啟動本機服務或瀏覽器，也未寫入正式量測。
