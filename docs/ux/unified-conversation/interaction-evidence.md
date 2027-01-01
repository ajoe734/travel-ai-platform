# Full V1 互動元件與證據對照

## FV1-RETIRE-DUPLICATES 重複路徑退役與單一工作台收斂

基線：`origin/dev@9ffb51b84dd112402f21757bab71b68cac963153`（已含 `#624`、`#626`、`#629`–`#638`、`#641`、`#655`、`#667` `FV1-UI-MERCHANT`、`#668` `FV1-UI-OPERATIONS`）。
原作者歸屬：自本機草稿 `codex/fv1-retire-duplicates-integration-draft`（`af08ea6a..47895911`）與 `codex/fv1-retire-duplicates-624-integration-draft`（`be109db4..2fe2aab2`）僅逐檔接回尚未合併的退役項目，未整支覆寫主線已領先之檔案，保留 `Codex <codex@localhost>` 歸屬。

### 刪改與遷移清單

| 退役項目（原位置） | 唯一保留路徑與遷移者 | 判定與範圍說明 |
| --- | --- | --- |
| `services/application/journey.py::Journey`、`Application._journey`、`create_application(journey=, booking=, refunds=)` | `services/application/channels.py::OfflineWorkspace`（`work_trace`／`apply`）經 `create_application(..., mock_workspace=...)` 單一注入；受管 `trace` 一律經 `ThreadRuntime.work_trace` | 已刪除；`north`／`south` 重播前皆重核 `MOCK`、據點、員工權限與原案 |
| `services/application/__main__.py::SameOriginWorkbenchWSGI`、可偽造 `env=` 參數 | `create_same_origin_workbench_wsgi` 直接核對 `os.environ`、`127.0.0.1`、`offline`、`MOCK`；`PhoneAcceptanceHarness` 預設 `allow_synthetic_login=False`；錯誤訊息不再輸出原始環境變數值 | 類別與 `env=` 已刪除；**模組路徑 `services/application/__main__.py` 暫留**，因範圍外 `tests/db/full_v1_booking/test_demand_revision.py:16` 仍匯入 `create_dev_application` |
| `services/conversations/text.py` 重複 `_NEXT_ACTION_BY_STATUS`、間接匯入 `_canonical_hash` 與重複 `TextDeliveryResult` 分支 | `_NEXT_ACTION_BY_STATUS` 由 `connectors.messaging.text` 匯入；`_canonical_hash` 由 `services.conversations.inbound` 匯入；`apply_text_delivery_receipt` 整併回傳分支 | 已刪除／整併；`delivery.py`／`inbound.py` 沿用已合併之 DEV-8/11/12 較新實作 |
| `clients/full_v1/`：`domains`／`domainFor` 假注入、五組無畫面舊群組（`quote`／`package`／`conversation`／`voice`／`aftercare`）、`journeys:offline` 放寬條件、`resolved_key`、`consent`、四個零呼叫動作（`work.verify`／`work.report`、`decision.clarify`／`decision.alternative`）、`threadActions` 對外匯出、`synthetic_intake`、`Interaction.remember()`、`recheck-verify`、分散分支 | `application(fetchSession)` 僅收網路邊界並以 `groups` 白名單守門；`thread` 補 `header.revision` 守門；旅客與商家流程統一走 `thread`／`work`／`traveler`／`travelerWork`／`decision`（僅客訴留 `POST /v1/journeys/{id}/complain`）；`tests/full_v1/integration/session.mjs` 遷至 `GET /v1/workbench/works/{id}/status`；`interaction.test.mjs` 移除假 domain 注入 | 已刪除／收斂；`domains`／`domainFor`／`resolved_key` 與五組舊群組於 `clients/full_v1/` 反向搜尋為零（僅留 `onboarding.mjs:137` 原有 `journeys:offline` 與 `application.mjs` `/complain`） |
| `tests/full_v1/conversations/test_text_same_thread_and_separation.py` 未使用符號 | 移除 `TextThreadBinding`、`ACTOR_CUSTOMER`、`web_subject_unverified` | `test_text_channels_pg.py` 與 `test_durable.py` 在 `9ffb51b8` 已清潔／較新 |

### §0.7 缺陷重現與驗證對照

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 單一應用組裝與 `OfflineWorkspace`（驗收 1–2） | `services/application/{channels,journey,http,threads,__main__}.py`、`scripts/run_full_v1.py`、`tests/full_v1/application/{test_decisions,test_single_entry_assembly,test_workspace,test_http_entrypoint}.py` | 舊版 `Application._journey` 可繞過受管追蹤且獨立注入 `journey`／`booking`／`refunds` → 修正後移除 `Journey` 與獨立參數，`test_mock_store_cannot_replace_managed_scope_or_other_tenant` 拒收混用，`north`／`south` 雙店重播均先重核權限與環境 | `test_single_entry_assembly` 等 7 組：**350 passed, 0 failed**；`git grep` 零殘留 `class Journey`／`self._journey`／`journey=`／`SameOriginWorkbenchWSGI`（僅負向斷言） | PG16 `tests/db/full_v1_{application,integration,conversations,recovery}/` 僅完成收集（464 tests） |
| 隔離同源入口收斂（驗收 1–2） | `services/application/__main__.py::create_same_origin_workbench_wsgi`、`PhoneAcceptanceHarness`、`tests/full_v1/application/test_phone_acceptance_wsgi.py`、`tests/full_v1_browser/api.spec.mjs` | 舊版含 `SameOriginWorkbenchWSGI` 與可偽造 `env=`、預設啟用合成登入、錯誤訊息外洩環境值 → 修正後直接查 `os.environ`、`allow_synthetic_login=False`、不覆寫空白／無效憑證、不外洩值；`PHONE-ENTRY` `pauseStop` 改傳 `createEnv` 驗未帶 `--drop-db` 保留資料 | 併入上述 **3,300 passed** 與 `test_phone_acceptance_cli.py` **110 passed**（exit 0） | Playwright `PHONE-ENTRY`／`TOUCH-PHONE` 三瀏覽器未在本 VM 執行，待 `ci-full` |
| 對話模組去重（驗收 2） | `services/conversations/text.py`、`tests/full_v1/conversations/test_text_same_thread_and_separation.py` | 舊版 `text.py` 重複定義 `_NEXT_ACTION_BY_STATUS` 並重複展開 `TextDeliveryResult` → 修正後統一來源並移除 3 處未用測試符號 | `tests/full_v1/{conversations,ops,voice}/`：**1,265 passed, 0 failed**（併入總計 **3,300 passed**） | `tests/db/full_v1_conversations/` 29 項僅收集，待 `ci-full` |
| 單一工作台前端與補件重試缺口（驗收 1–2、4） | `clients/full_v1/{application,interaction,thread-workbench}.mjs`、`tests/full_v1_interaction/{workbench_dom.mjs,thread_workbench_dom.test.mjs,interaction.test.mjs,workbench_decisions.test.mjs,node_tap.py}`、`tests/full_v1_browser/{server.mjs,workbench.spec.mjs}` | 移植「旅客補件失聯時依原附件與用途查核」回歸時，重現 `interaction.mjs` 在 `#load` 與 `resend` 未呼叫 `travelerMessageAllowed`（`canRetry` 誤為 `true`，exit 1）→ 統一 `submit`／`resend`／`#load` 皆呼叫 `travelerMessageAllowed` 後通過；新增重複掛載拒絕、`NEG-07` 單一 `recheck`、轉接缺欄位提示、旅客正文收起停查共 6 項回歸 | `node --check` 退出 0；四組 Node TAP：`interaction` **91/91**、`thread_timeline` **31/31**、`thread_workbench_dom` **89/89**、`workbench_decisions` **268/268**（全數零失敗）；`tests/full_v1_interaction/`＋`test_http_entrypoint.py` **1,035 passed** | 三瀏覽器 Playwright（`FLOW-01`、`TOUCH-FLOW`、`NEG-07`）與實機裝置未在本 VM 執行，待 `ci-full` |
| 靜態、清冊、原型、完整範圍非 DB 回歸（驗收 3–6） | 本節、`docs/operations/{unified-conversation,full-v1-recovery,full-v1-dev}.md`、`docs/verification/phone-acceptance/{README,isolated-connection-options}.md`、`docs/collaboration/herdr-handoff.md`、`specs/full_v1/application/README.md` | 確認保留 `services/ops/retirement.py`、ADR 0007 驗證收件、交易回呼、耐久 worker、`originals/` 與歷史基線；外部舊入口因缺逐店 `RUNTIME` 零流量與 `PENDING`／`UNKNOWN` 清零證據，維持相容並記錄阻塞 | `validate_repository.py`（12 原檔、1,752 連結、5 JS）、`check_secret_hygiene.py`、`eng09_preflight.py`、`full_v1_inventory.py`＋`tests/full_v1/inventory`（13/13）、`prototype-regression.cjs`（18/18）、`workbench_frontend_test.cjs`（11/11）、`py_compile`、`git diff --check origin/dev` 全 exit 0；非 DB 範圍 pytest（排除 CLI）**3,300 passed, 85 warnings**（56.15s，exit 0）；`test_phone_acceptance_cli.py` **110 passed**（2.52s，exit 0）；DB 收集 **464 tests** | PG16、Playwright 三瀏覽器、實體手機、真實供應商／金流／渠道、`RUNTIME` 零流量與母卡 `canary_recovery` **均未執行／待完成** |

#### 退修 `ce55a54d`（Claude 獨審，F1–F4）§0.7 修復與驗證

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `ce55a54d` 重現 → 修正版結果 | 命令、退出碼、執行版本與證據 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **F1（阻擋，驗收 1）** 前端假 `domain` 注入仍在產品碼 | `clients/full_v1/application.mjs`（刪除 `domains = {}`、`domainFor` 與 `read`/`command` 兩處注入分支，補 `command()` 群組動作白名單） | `ce55a54d` Node 探針：傳入假 `{ work: { read: () => ({ fake: true }) } }` 時 `fetched=0`、回傳 `{ data: { fake: true } }` → 修後注入的假 adapter 未被呼叫（`fetched=1`、`f1FakeIgnored=true`，實際走 `GET /v1/workbench/works/w/status`；註：`application.length === 1` 在含預設參數的 `ce55a54d` 亦成立，不能作修正證據，有效證據為注入 adapter 零呼叫） | 修正前後 Node 探針（exit 0）；`git grep -nE '\bdomains\b|\bdomainFor\b|\bresolved_key\b' -- clients/full_v1/` 零命中 | 僅模擬網路邊界 `fetchSession`，未執行真實瀏覽器／後端連線 |
| **F2（阻擋，驗收 1、2）** 五組無畫面舊群組與 `journeys:offline` 放寬條件 | `clients/full_v1/{forms,interaction,application}.mjs`（刪除 `quote`、`package`、`conversation`、`voice`、`aftercare`、`scoped` 項目、`voice` 投影與 `journeys:offline` 讀取／寫入分支）；`tests/full_v1/integration/session.mjs`（遷至 `group: 'work'`） | `ce55a54d` 探針：`f2Present=['quote','package','conversation','voice','aftercare']`，`f2QuoteActions=['inquire','book']`（無 `synthetic_intake` 條件）→ 修後 `f2Present=[]`，五組 `read`/`command` 皆拋 `CAPABILITY_UNAVAILABLE`、`ui.open` 皆拋 `INVALID_ROUTE`；`session.mjs` 管線冒煙僅送 `GET /v1/context` 與 `GET /v1/workbench/works/w-1/status` | 探針與 Python→Node `session.mjs` 冒煙（`rc=0`）；反向搜尋 `forms.mjs`／`interaction.mjs`／`application.mjs` 零殘留（僅留客訴 `POST /v1/journeys/{id}/complain` 與 `onboarding.mjs:137` 原有 `journeys:offline`） | `test_application_journey.py` 僅完成收集（`1 test collected`），PG16 實跑待核准後 `ci-full` |
| **F3（阻擋，驗收 2、4）** `interaction.test.mjs` 假注入與無用動作清理 | `clients/full_v1/forms.mjs`（刪除 `work.verify`、`work.report`、`decision.clarify`、`decision.alternative`）、`clients/full_v1/interaction.mjs`（收緊 `mayRecheck`、刪 `consent` 與 `resolved_key`）、`clients/full_v1/application.mjs`（補 `thread` `header.revision` 守門）、`tests/full_v1_interaction/{interaction.test.mjs,workbench_decisions.test.mjs,node_tap.py}` | `ce55a54d` 探針：四個無用動作 `validate()` 皆通過；重寫 `interaction.test.mjs` 移除 `api(domains)` 並將 J-02～11／15 全數遷至 `thread`/`work`/`traveler`/`travelerWork`/`decision` 正式路徑；`workbench_decisions.test.mjs` 2 處測試 fixture（3 案例）補 `header.revision: 1`；`node_tap.py` `CASES["interaction"]` 91 → **99**（淨增 8：移除了舊 `journeys` loop 22、舊 `voice` 缺字/無用 `resolved_key` 等 4 案並重構；改增正式路徑 J-02～11／15 正常與 HTTP 503 共 22 案、`thread` HTTP 200/409/503 共 3 案、決策缺欄 6 案及 `application` 忽略第二參數與 10 組群組＋6 動作負向拒收） | `node --check`（exit 0）；四套 Node TAP：`interaction` **99/99**、`thread_timeline` **31/31**、`thread_workbench_dom` **89/89**、`workbench_decisions` **268/268**（全數 0 fail/skip/cancel）；`/tmp/venv/bin/python -m pytest -p no:cacheprovider -q tests/full_v1_interaction/ tests/full_v1/application/test_http_entrypoint.py tests/full_v1/application/test_single_entry_assembly.py tests/full_v1/integration/`：**1,211 passed, 79 warnings**（30.72s，exit 0）；`test_application_journey.py --collect-only`：**1 test collected**（exit 0） | 本機缺 PG16 與瀏覽器環境，Playwright 三瀏覽器（`workbench-browser`、`workbench-api-browser`）、實機與外部供應商皆未執行 |
| **F4（文件）** 過時操作說明與對照表同步 | `docs/operations/full-v1-dev.md`、`docs/operations/unified-conversation.md` §5、`docs/operations/full-v1-recovery.md`、本文件（`UI-04/05/07–09/11/12`、`J-02–15` 與本表） | 修正前 `full-v1-dev.md:198` 列已刪 `channels.apply`/`Journey`、`unified-conversation.md` §5 未區分產品與測試 caller、本表指舊群組 → 已逐處更新為現行路徑並分清產品 caller（僅 `/complain`）與測試 caller（`session.mjs` 已遷至 `work`） | `python3 scripts/validate_repository.py`（exit 0；12 原檔、1,752 連結、5 JS）、`python3 scripts/check_secret_hygiene.py`（exit 0）、`git diff --check origin/dev`（exit 0） | 外部 `RUNTIME` 零流量、`PENDING`／`UNKNOWN` 清零證據與母卡 `canary_recovery` 仍待完成 |

#### 退修 `0b50f5fb`（Claude 獨審，D1–D3 與非阻擋）§0.7 修復與驗證

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `0b50f5fb` 問題 → 修正版結果 | 命令、退出碼、執行版本與證據 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **D1（阻擋，驗收 1、4、6）** 本文件現行對照表仍殘留已刪除操作與舊測試描述 | `docs/ux/unified-conversation/interaction-evidence.md`（`## 判讀範圍`、`## UI-01～23 對照` 之 `UI-02`、`UI-13`–`UI-22`、`## J-01～16 對照` 之引言與 `J-01`／`J-04`、`## 可重跑的操作判定`、`## UCV-10／UCV-11 差距與證據狀態`）；保留 `469fd81a` 起帶舊 SHA 歷史段落 | `0b50f5fb` 現行段落仍寫 16 條假注入迴圈、九項已刪舊操作、`voice/resume` 與舊「未授權 `refund`」測法，與已更新列矛盾 → 已逐列改為現行 `clients/full_v1/forms.mjs` 群組／動作、正式 HTTP 路徑與 `interaction.test.mjs` 11 條正式路徑旅程迴圈（各兩案）＋獨立案例，引照同檔 `FV1-UI-MERCHANT` 與第十輪 `FV1-UI-OPERATIONS` | 反向搜尋現行段落零命中；`validate_repository.py`、`check_secret_hygiene.py`、`git diff --check origin/dev` 均退出 0 | 純文件修訂；未更動 `clients/`、`services/`、`tests/` |
| **D2（阻擋，同輪修）** 時間線規格仍稱有既有通用查核欄位檢查 | `specs/full_v1/application/timeline.md`（原 `:703-709`） | `0b50f5fb` 仍提及已刪除的通用查核欄位檢查 → 已改寫為現行 `mayRecheck()`（僅允許 `workspace.verify`、`traveler.payment-return`、`travelerWork.human`）與 `threadReconciliation()`／`confirmWeak()` 行為 | 反向搜尋 `timeline.md` 零命中；`validate_repository.py`、`check_secret_hygiene.py`、`git diff --check origin/dev` 均退出 0 | 純文件修訂 |
| **D3（範圍外，待 Supervisor 處置）** 現行互動契約文件仍列已刪介面 | `docs/sd/full-v1-interaction-contract.md`（不在本卡 `write_scopes`） | 以 `ai-status.sh show FV1-RETIRE-DUPLICATES` 覆核該檔未加入本卡 `write_scopes`，本候選依 §0.7 維持未改 | 待 Supervisor 核對平行任務後擴充 `write_scopes` 或另立追蹤卡處理 | 本候選不含 `docs/sd/full-v1-interaction-contract.md` 修訂 |
| **非阻擋（`:32`）** F1 修正證據註記 | 本文件上表 `#### 退修 ce55a54d` F1 列 | `application.length === 1` 在含預設參數之 `ce55a54d` 亦成立，不能作修正證據 → 已註明有效證據為注入的假 adapter 零呼叫且實際走正式路徑 | 文件靜態覆核；未重改程式或測試 | — |

## FV1-UI-MERCHANT 商家導入、來源知識、關聯、連線、設定與持續授權整合

基線：`origin/dev@90afaddbade2bc496dc4ae90cceb745f16328fa0`（含 `#639` DEV-5、`#640` DEV-6、`#643` DEV-7、`#650` `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 及 `#666` DEV-8）。
原作者歸屬：自本機 `codex/fv1-ui-merchant-622-integration-draft` 之 `adffb96590c5d9734879137ea44a2f04cf2b215a`、`99eaa3f2866125b5847c86596a2451d9739a9b25` 接回尚缺的受管來源知識投影、限期補充與導入選店綁定（未覆寫主線已領先之 `settings.py`、`connection.py`、`rules.py`、`merchant.mjs`），保留原作者 `Codex <codex@localhost>` 與 `ajoe734 <169176954+ajoe734@users.noreply.github.com>` 歸屬；未更動 `services/onboarding/` 或 `services/source_context/`。

### 六組正式讀寫對照（UI-02、16～21；J-01、02、05、11、14、16）

| 群組／畫面 | 正式 HTTP 路徑（均經預設 `application(fetchSession)` 與 `X-Store-Snapshot`） | 已接線能力與不變條件 | 桌面鍵盤／320px 窄屏觸控 |
| --- | --- | --- | --- |
| 導入與業態（`onboarding`；UI-02、16～18、J-01、02） | `GET /v1/onboarding?channel=<CH>`、`POST /v1/onboarding/commands` | 內建／自訂／多業態建立、確認、同步；`source_candidates` 登記加入；`store_revision` 綁定（A→B→A 切回必重讀）；未配置時明確回 422 `CAPABILITY_UNAVAILABLE` | `#open-onboarding-btn`、`#onboard-START`、`#load-channel-btn`、`#onboard-CONFIRM_VERTICAL-0`、`#onboard-SYNC_VERTICAL-0`、`#onboard-SOURCE-0`、`#onboard-ADVANCE`（`FLOW-01`／`TOUCH-FLOW`） |
| 受管來源知識與自動題庫（`onboarding`；UI-16～18、J-05、14） | 同上（`RECONCILE_SOURCE`、`REFRESH_QUESTIONS`、`REPLAY_SOURCE`、`WITHDRAW_SOURCE`、`SOURCE_WITHDRAW`、`SOURCE_REPLAY`） | 由 `SourceKnowledge`（`services/application/knowledge.py`）於交易外解析連接器、交易內重建畫面範圍與 `expected_version`（缺失/型別錯回 400，過期回 409）；`documents`／`question_banks` 呈現 `#650` 商家補問、`VERTICAL_CONFLICT` 與模型缺口重試（`REFRESH_REQUIRED`，保留 `FACT_NOT_IN_TEXT` 為 `CURRENT`）；遺失回應沿 DEV-8 `#check-source-btn` 以新版 `expected_version` 查核重播，零重複刪除；已撤回文件不要求原上傳帳號 | `#onboard-RECONCILE_SOURCE-0`、`#onboard-REFRESH_QUESTIONS-0`、`#withdraw-reason-0`、`#onboard-WITHDRAW_SOURCE-0`、`#check-source-btn`（`merchantDocuments` 桌面與 320px） |
| 服務關聯與限期補充（`onboarding`；UI-17～18、J-05、14） | 同上（`UNDERSTAND`、`SELECT`、`CONFIRM`、`PREVIEW_TERM`、`SAVE_TERM`、`CHECK_TERM`、`WITHDRAW_TERM`） | 銷售／履約／收款／出票／通知關聯與文字替代、`ONBOARDING_NON_TEXT_FIELDS` 禁文字確認；`MerchantTerms`（`services/application/terms.py`）帶 `Idempotency-Key` 驗正式 `SYSTEM` 條件重疊拒絕（409）、保留生效前已排定區段（`until_change`）、原訂單條件不受覆蓋、依原同意撤回 | `#term-at-0`、`#term-value-0`、`#term-from-0`、`#term-to-0`、`#term-withdraw-0`、`#onboard-{CHECK,PREVIEW,SAVE,WITHDRAW}_TERM-0` |
| 渠道連線（`connection`；UI-19～20、J-11） | `GET /v1/connection`、`POST /v1/connection/{pause,renew}` | 逐操作區分支援、授權、同意、營運可用性；保留 `#639` `provider_binding_digest`／改綁先查核再啟用 | `#open-connection-btn` 與既有 DEV-6 流程 |
| 設定、成員、交接、通知、匯出、計費與稽核（`settings`；UI-20～21、J-15～16） | `GET /v1/settings`、`POST /v1/settings/{permissions,recover,export,notifications}` | 保留 `#556` `recover_expired`、`#639` 等鎖期間到期/撤權拒絕重播及 A→B→A 重讀 | `#open-settings-btn`、`#member-role-*`、`#notice-*`、`#notifications-*` |
| 持續授權規則（`rules`；UI-21、J-16） | `GET /v1/rules`、`POST /v1/rules/{preview,save,pause,resume,withdraw}` | 保留 `#571`、`#575`、`#639` `overlapping_rules`、`#640` `CONFLICT` 暫停、不含內部 `root_business_key` | `#open-rules-btn`、`#rule-confirmed`、`#rule-overlapping` |

### 刪改清單

- **新增後端**：`services/application/knowledge.py`（`SourceKnowledge`、`_bank` 依 `qb.load_bank` 辨識可重試缺口）、`services/application/terms.py`（`MerchantTermGrant`、`MerchantTerms`、`TERM_ACTIONS`）。
- **修改後端**：`services/application/store.py`（`DOCUMENT_ACTIONS`、`_UNTRUSTED_ONBOARDING_ARGS`、`_source_receipt` 保留 `#650` `merchant` 安全欄位、`onboarding_terms`、`expected_version` 與 `TERM_ACTIONS` 路由）、`services/application/http.py`（`("v1", "onboarding")` 納入 `store_revision` 綁定；僅 `TERM_ACTIONS` 傳遞 `key=` 以維持舊 mock 相容）、`services/application/threads.py`（`onboarding_terms` 參數驗證與轉交）、`specs/full_v1/application/README.md`。
- **刪除淘汰舊分支**：自 `clients/full_v1/forms.mjs`（`groups`）與 `clients/full_v1/interaction.mjs`（`scoped`）徹底刪除被取代且永遠回 `CAPABILITY_UNAVAILABLE` 的假領域群組 `knowledge`、`source`、`relationships`；遷移 `tests/full_v1_interaction/interaction.test.mjs` 三處舊呼叫者（J-14、其餘群組測試、並行失效測試）並新增負向拒收測試。
- **修改前端**：`clients/full_v1/{forms,onboarding,application,interaction,thread-workbench}.mjs`（接入 `SOURCE_CHANGES`、`TERM_ACTIONS`、`source_candidates`、`documents`、`question_banks`、`supplements`、`VERTICAL_CONFLICT`、`#650` `merchant` 補問、嚴格收據 `detail` 核對與表單重設）。
- **新增／更新測試**：`tests/full_v1/application/test_merchant_{knowledge,terms}.py`、`tests/full_v1/application/test_store_selection.py`（補 3 項 `merchant_622` 案例）、`tests/full_v1/application/test_onboarding_question_bank_wiring.py`（保留全部 11 項 `#650` 測試，更新為經 `GET /v1/onboarding` 取 `expected_version`）、`tests/full_v1/application/test_single_entry_assembly.py`（`_fake_store_session` 補 `require_store_session` mock）、`tests/db/full_v1_application/test_merchant_{knowledge,terms}.py`（PG16 整合測試）、`tests/full_v1_interaction/{interaction.test.mjs,workbench_decisions.test.mjs,node_tap.py}`、`tests/full_v1_browser/api.spec.mjs`（維持頂層 `test(` **32** 筆）。

### §0.7 缺陷重現與驗收對照

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `af662799` 重現 → 修正版結果 | 命令、退出碼與證據 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 缺受管來源知識與限期補充後端模組（驗收 1～2） | `services/application/{knowledge,terms,store,http,threads}.py` | `af662799` 探針：`knowledge.py`／`terms.py` 不存在，`http.py` 未將 `("v1", "onboarding")` 綁入 `store_revision`，亦未傳遞 `TERM_ACTIONS` 之 `Idempotency-Key` → 修正後：`13a6ed98` 接通完整投影、`expected_version` 檢查、重試缺口辨識與 `MerchantTerms` | `/tmp/venv/bin/python -m pytest -q tests/full_v1/application/ tests/full_v1/onboarding/ tests/full_v1/source_context/ tests/full_v1_interaction/`：**2683 passed, 85 warnings**, exit 0（95.39s；含 Node TAP 434/434） | PG16 `tests/db/full_v1_application/test_merchant_{knowledge,terms}.py` 本機未跑（VM 限制），待核准後 `ci-full` |
| 模型出題／標註逾時後未顯示 `REFRESH_QUESTIONS`（驗收 2） | `services/application/knowledge.py:_bank` | 初版 `_bank` 僅讀 `merchant_projection.status`（缺口時仍為 `CURRENT`），導致 `test_retry_missing_questions_without_remeasuring_completed_items` 3 項失敗 → 修正後以 `qb.load_bank` 辨識 `reason != "FACT_NOT_IN_TEXT"` 之缺口並轉為 `REFRESH_REQUIRED` | 同上 `test_merchant_knowledge.py` 16/16 通過（exit 0）；`FACT_NOT_IN_TEXT` 仍維持 `CURRENT` 不誤推重送 | — |
| 淘汰舊假領域群組 `knowledge`/`source`/`relationships`（驗收 5～6） | `clients/full_v1/{forms,interaction}.mjs`、`tests/full_v1_interaction/interaction.test.mjs` | `af662799` 探針：`forms.mjs:28-30` 與 `interaction.mjs:11` 仍保留三個不可用假群組 → 修正後已完全移除，`git grep` 無任何假群組路由殘留 | `node tests/full_v1_interaction/interaction.test.mjs` **91/91**、`workbench_decisions.test.mjs` **223/223**、`thread_timeline` **31/31**、`thread_workbench_dom` **89/89**（合計 **434/434**）；`grep -c '^test(' tests/full_v1_browser/api.spec.mjs` = **32** | 三瀏覽器 Playwright（`FLOW-01`/`TOUCH-FLOW` 含 `merchantDocuments`）本機未跑（VM 限制），待核准後 `ci-full` |
| 設計稿、實機與外部邊界 | `docs/ux/google-design-specification.md`、`prototypes/merchant-assistant/ux-v2.1/` | 沿用既有工作台互動與 UX 2.1 流程；外部引擎／模型／金流使用 mock | 本機靜態與離線／WSGI／DOM 驗證；未部署、不付費、不執行真實交易 | 視覺設計具名審查、實體手機實機驗收、真實供應商連線與生產環境上線皆**未執行** |

### 獨審退修（`9ca5e1f3`）§0.7 逐項修復與驗證

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `9ca5e1f3` 重現 → 修正版結果 | 命令、退出碼與證據 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **【1】刪除舊套文件操作，統一 `documents` + `expected_version`（驗收 5、6）** | `clients/full_v1/{forms,onboarding,application,interaction,thread-workbench}.mjs`、`tests/full_v1_interaction/{workbench_dom,interaction.test,workbench_decisions.test}.mjs`、`tests/full_v1_browser/api.spec.mjs` | `9ca5e1f3` Node 探針：`unversioned_withdraw_validate: "ACCEPTED"`、`has_documentTargets: 1`、無 `documents` 時仍渲染舊套三顆按鈕（`RECONCILE`/`REPLAY`/`WITHDRAW`），送後端必回 `400`／無 dispatcher 回 `422` → 修正後：已刪除 `documentTargets()`、`withdrawals`／`events()`、`docCount` 雙來源與無版本 branches；`validate` 對 4 種文件動作強制 `expected_version` 與 `reason <= 500`；未組裝 dispatcher 顯示「此據點尚未組裝受管文件與題庫操作」且零按鈕。`openDocuments`、`checkConcurrentWithdrawal`、`documentControls`、`checkLostDocument`、`documentContract`、`checkLostIndexResponse`、`documentSelection` 全數改用受管 `documents` + `expected_version` | 探針 1、`node --check` 10 檔、`git grep`（僅餘 `interaction.test.mjs` 負向 `undefined` 斷言）、`api.spec.mjs` 頂層 `test(` = **32**、`node_suite` 全數通過（`interaction` 91/91、`thread_timeline` 31/31、`thread_workbench_dom` 89/89、`workbench_decisions` 223/223） | 三瀏覽器 Playwright（含 `api.spec.mjs` `merchantDocuments`）待核准後 `ci-full` |
| **【2】受管文件未 `INDEXED`（`PENDING`/`LAGGING`）時撤回回應遺失保留待查（DEV-8 回歸，驗收 2）** | `services/application/knowledge.py::check_document`、`clients/full_v1/forms.mjs::storeChangeAllowed`、`clients/full_v1/interaction.mjs`、`tests/full_v1/application/test_merchant_knowledge.py`、`tests/full_v1_interaction/{application,test_client,interaction.test,workbench_decisions.test}.mjs` | `9ca5e1f3` 探針 2（正式 `create_application` + 預設 `application` + `Interaction`）：`PENDING` 與 `LAGGING` 皆 `backend_replay_status: 403`、`canCheckSource: null`、`hasPending: false`、`previousChange: true`、`actions: ["onboard"]` → 修正後：前後端一致允許已綁定業態之未索引文件以目前 `expected_version` 執行 `REPLAY_SOURCE`（回 `200 NOT_ELIGIBLE`），未證實前保留 `WITHDRAW_SOURCE` 待查、`canCheckSource: true`、`previousChange: undefined`、`actions: []`，證實 `DELETED` 後才解除 | 探針 2、`test_replay_unindexed_pending_and_lagging_documents_returns_not_eligible`（2 passed）、`test_merchant_unindexed_withdraw_lost_response_preserves_check`（`PENDING`/`LAGGING` 2 passed）、`checkLostDocument`、`checkLostIndexResponse` | PG16 `db-repository-tests` 待核准後 `ci-full` |
| **【3】單一文件連接器解析失敗逐份隔離（驗收 1、3）** | `services/application/knowledge.py::SourceKnowledge.resolve`、`tests/full_v1/application/test_merchant_knowledge.py` | `9ca5e1f3` 探針 3（多文件僅第二份拋例外）：`PermissionError` → `403 SCOPE_DENIED`；`ValueError('internal secret path')` → `400` 且洩漏文字；`LookupError`／`RuntimeError` → 未處理例外 → 修正後：逐份捕捉 `(CapabilityUnavailableError, PermissionError, ValueError, LookupError, RuntimeError, OSError)` 設 `None`；`GET` 回 `200` 不洩漏文字、失敗文件 `actions: []`，其餘文件/來源/題庫照常顯示；失敗文件寫入回 `403` 且正常文件仍可對帳 | 探針 3、`test_single_document_connector_resolution_failure_isolated_on_read_and_rejected_on_write`（4 passed）、`test_merchant_knowledge.py` + `test_onboarding_question_bank_wiring.py`（42 passed, exit 0） | — |
| **【次要 a、b、c】** | `services/application/knowledge.py::check_document` docstring、`specs/full_v1/application/README.md` | (a) `services/onboarding/service.py::_dispatch_document` 不在本卡 `write_scopes` 且仍為既有 `tests/{full_v1,db}/full_v1_onboarding/*` 呼叫，已無 HTTP 呼叫者，記明交由 `FV1-RETIRE-DUPLICATES` 收斂刪除；(b) 已更正 `check_document` docstring 為獨立核對交易後由 `StoreServices.onboard` 委派派送；(c) 已對齊 README 錯誤順序（`400` → `403` → `409`）並載明未索引 `REPLAY_SOURCE` 查核行為 | `python3 scripts/validate_repository.py`（exit 0；12 原檔、1750 連結、5 JS）、`git diff --check origin/dev`（exit 0） | — |

本輪完整本機四目錄回歸（`/tmp/venv/bin/python -m pytest -q --disable-warnings --tb=short tests/full_v1/application/ tests/full_v1/onboarding/ tests/full_v1/source_context/ tests/full_v1_interaction/`）：**2691 passed, 85 warnings**（95.75s，exit 0，含 Node TAP 434/434：`interaction` 91/91、`thread_timeline` 31/31、`thread_workbench_dom` 89/89、`workbench_decisions` 223/223）；另補 `documentSelection({ relogin: true, missing: true })` 與 `node --check` 通過。

### 完整 CI 退修（`d0d10660`）§0.7 修復與驗證

`d0d10660` 在 hosted run `53146965353` 與 `53146965179` 通過 `validate`、`validate-fast`、`db-migration-lifecycle`、`workbench-browser` 與 `workbench-api-browser`，僅 `db-repository-tests`（job `164577290719`）失敗（1 failed、9 errors、1871 passed）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `d0d10660` 重現 → 修正版結果 | 命令、退出碼與證據 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **`test_merchant_knowledge.py` `ValueError: source account`（job `164577290719`）** | `tests/db/full_v1_application/test_merchant_knowledge.py::test_pg_managed_knowledge_index_withdraw_and_store_return`、`db/seeds/full_v1/__init__.py::source`、`db/repository/full_v1/__init__.py::record_source` | 舊版插入 `source_account` 時使用隨機 `str(uuid4())`，與 `stage(shop, ...)` 透過 `seed.source(shop.x)["source"]["id"]`（`north["source"]`）查詢條件不符 → 修正為使用 `north["source"]` | 離線 `seed.source` 鍵核對、語法與 `pytest --collect-only` 通過（exit 0） | PG16 實跑待新候選核准後 `ci-full` |
| **`test_onboarding.py` 9 項 `DuplicateTable: onboarding_revision`（job `164577290719`）** | `tests/db/full_v1_onboarding/test_onboarding.py::schema` | 舊版在 `full_v1_application` 先安裝 `onboarding_schema` 後仍無條件先跑 `install.sql` 導致重複建表 → 修正為參照 `test_lifecycle.py`／`test_context.py`，僅在 `to_regclass('public.onboarding_revision')` 為 `None` 時先跑首次 `install.sql`，再照常執行 `uninstall.sql` → `install.sql` | 離線模擬連線探針驗證空庫（`install -> uninstall -> install`）與既有資料表（`uninstall -> install`）雙路徑皆通過；語法與 `pytest --collect-only` 通過（exit 0） | PG16 實跑待新候選核准後 `ci-full` |
| **Claude 不阻擋建議：`SourceKnowledge.resolve` 例外隔離** | `services/application/knowledge.py::SourceKnowledge.resolve`、`tests/full_v1/application/test_merchant_knowledge.py::test_single_document_connector_resolution_failure_isolated_on_read_and_rejected_on_write` | 補齊捕捉 `ProviderNotConfiguredError`、`ProviderProtocolError` 與 `TypeError`，讀取時逐份隔離不洩漏訊息，寫入維持 `403` 拒絕 | 新增 3 組參數化案例並通過四目錄回歸與 `validate_repository.py`（見本次交審結果） | 完整 CI（含 `db-repository-tests` 與三瀏覽器）待新候選核准後 `ci-full` |

## FV1-UI-MERCHANT-DEV-8 受管文件索引、撤回與題庫事件查核

本卡接續 `#643` 的 `7c0929b002fc034172938b8910e6212697fc9400`。交審前以 `db2079f4` 合併 `origin/dev@db73f599` 的 pytest 與 CI 選測更新，沒有衝突。以下為本卡的實測，後面 DEV-7 的「尚未組裝」是當時的畫面紀錄。母卡 `FV1-UI-MERCHANT` 合併後從 `thread-workbench.mjs` 的商家導入入口接回 `#650`，再驗六組流程、舊訂單責任與外部條件。本卡沿用 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 的服務，只交付工作台和測試接線。

### 權威資料與操作邊界

- 沿用 `docs/ux/README.md` 與 UX 2.1 `prototypes/merchant-assistant/ux-v2.1/index.html` 的 `material`、`review`、`result` 互動，在現有導入來源卡核對依據、提出撤回理由及分列結果。沿用 UI-02、UI-16～18、J-01，沒有新畫面或本機儲存。
- `GET /v1/onboarding?channel=LINE` 由 `Onboarding.resume → _view → _answers → lookup` 依目前用途、同意與版本查回引用。限 `guest_terms` 的 `DOCUMENT`，由 `answers[].sources[].ref` 和正整數 `version` 對應 `source_id` 和 `revision`。登記快照 `sources[].version` 只有顯示文字，不能拆解。僅有快照、引用缺欄、同一來源修訂矛盾、已登記但缺權或觀察時間不符時拒絕該操作。不同來源有衝突時逐份列出。
- `application(fetchSession)` 以當次 `X-Store-Snapshot` 先重讀，再經 `POST /v1/onboarding/commands` 送 `action`、`channel`、`expected_revision` 和 `args`，撤回另需 `reason`。讀取契約未公開派送器或連接器裝配旗標。可核對引用只代表可提出請求，最終由 `StoreServices.onboard` 與 `Onboarding._dispatch_document` 在據點交易內依角色及 `ragflow_document_sync` 的租戶、渠道、來源和整數版本判定。未裝配時忠實呈現 422 `CAPABILITY_UNAVAILABLE`。
- 回應遺失時先重讀。只允許以 `REPLAY_SOURCE` 查核原事件，不能重送撤回。撤回會使引用消失，分頁只在同一登入、操作人、店家、渠道與導入版本保留原目標供查核，沒有保存理由。切店返回仍須用新快照。原版或權限不能核對時不推定結果，重新載入分頁且已無引用時無從還原舊目標。題庫由事件收據讀取，`resume` 沒有獨立的題庫查詢欄位。平台的 `DELETED` 不保證供應商已清除資料。

### §0.7 缺陷與驗收對照

| 驗收與觸發情境 | 正式依據與修改位置 | 修前與修後觀察 | 檢查、版本與證據 | 待驗限制 |
| --- | --- | --- | --- | --- |
| 1．文件命令和原版收據遭拒 | `forms.mjs` 的 `validate`、`application.mjs` 的 `command`、`onboarding.mjs` 的 `onboardingReceipt` | `7c0929b0` 在 HTTP 前拋出 `action`。僅在探針行程中把命令加入陣列，正式 HTTP 200、原版 1、題庫 `MEASURED` 仍拋出 `INVALID_RESPONSE`。修正後三種文件操作都保留第 1 版，一般操作仍驗證遞增版本與 `detail` | `81dcf747`、`ffa0ff36`、`3bd8d82c`，下列 A、B、C 退出 0 | 本機 WSGI 使用合成登入與記憶體 SQL 夾具 |
| 2．來源、版本、渠道、權限或能力不符 | `documentTargets`、`storeChangeAllowed`、`readOnboarding`、`Interaction`，依 `_DOCUMENT_ACTIONS` 及 `_dispatch_document` | 顯示 `r900` 的來源只送引用修訂 7。拒絕錯店、錯渠道、舊版、額外參數、空理由、缺權、離線和切換中送出。唯讀無操作，切回同店恢復權限後才可查核 | `a9949d56`、`54c263c0`、`4ddb71dd`，B、C 退出 0，含 `documentContract`、`documentSelection` | D 的實際 RLS 與選店快照待 CI |
| 3．分項失敗、重播、撤回回應遺失 | `checkDocument`、`checkBank`、`receiptNote`、`checkSource`、`refreshStore` | 索引完成仍可有題庫缺件。核對題庫、量測識別、已測與待補測清單及可重試狀態。拒絕錯配收據。寫前 GET 失敗不產生待查寫入，POST 失聯後無直接重送，撤回最後來源後只刪除一次 | `033ebd60` 至 `4ddb71dd`，A、B、C 退出 0，含 `documentControls`、`checkLostDocument` | 未連真實引擎或模型 |
| 4．舊瀏覽器主機無題庫派送器 | `api_server.py` 的 `MerchantControlsScenario`、`MerchantDocumentsScenario` 與 `api.spec.mjs` 的 `merchantDocuments` | 保留未組裝入口和一般導入，新增正式 `create_application`、`OnboardingQuestionBank`、`SourceIngestionDispatcher` 與 PG 來源批准、撤回和題庫事件查表。沿用合成登入，原文、模型與引擎傳輸用測試替身，不注入導入 domain | `94b817ed`、`54c263c0`，C 語法與匯入退出 0。D 略過或未執行 | 完整 CI 須實跑 PG16、桌面與 320px |
| 5．移除舊判讀與同版交付 | `sourceCards`、`renderStore`、`onboardingChange` 和下列刪改清單 | 移除固定未組裝文案與所有命令都需加一版的判讀。保留原有多業態、責任關係、一般導入與成員設定回歸 | C 退出 0。最終本機 SHA、遠端、PR head、快速檢查與實際檢出 SHA 以本卡 handoff 為準 | Antigravity2 獨審後由派工器觸發同版完整 CI，合併與外部驗收另記 |

### PR #666 首輪退修與複審依據

Antigravity2 在 `0dcdf839810f4c258f17e65f7170f3fc6a77c86b` 退回 F1–F3。本輪沿用上表驗收 1–5，修改 `interaction.mjs`、`onboarding.mjs` 及兩份 Node 測試。沿用既有畫面和服務契約。下表以相鄰提交比對，每列都用該列修正版的案例執行下方 B。用 `git archive <程式版本> clients/full_v1` 和 `git archive <案例版本> tests/full_v1_interaction` 解到同一個獨立空目錄即可重跑。每次執行 4 項，均無略過。

| 退修與驗收 | 正式呼叫與判定 | 修前重現與修正結果 | 版本、退出碼與回歸位置 | 限制 |
| --- | --- | --- | --- | --- |
| F1，驗收 1、3。對帳未知或重播無事件 | `ragflow_sync.py` 的 `execute_document_index_reconcile_io` 與 `replay_document_index_change` 分別查引擎與資料庫。`Interaction.submit` 接受有效收據，`checkSource` 核對失聯後的重播 | HTTP 200 的 `LAGGING / UNKNOWN` 原先隱藏所有導入操作。現在顯示「對帳結果未知 · 可再查核」，保留一般操作及手動對帳。對帳或重播失聯後先重讀，查回 `PENDING / LAGGING / FAILED` 的 `NOT_ELIGIBLE` 可再對帳。撤回查到無事件、已索引或錯版都不能重送 | `0dcdf839` 失敗 2 項，退出 1 → `9a7a7457` 全過，退出 0。`interaction.test.mjs` 的 `checkLostIndexResponse` 和 `workbench_decisions.test.mjs` 的 `checkLostDocument` 核對按鈕、命令順序和原修訂 | 未連真實 RAGFlow |
| F2，驗收 2、3。原版本或目標失效 | `Onboarding._dispatch_document` 要求原導入版本。`application.mjs` 的 `events` 依登入清除撤回紀錄。`Interaction.#load` 用 `storeChangeAllowed` 核對 `replayBody` | 原先導入 3 → 4、撤回失聯後換 `login_ref` 且無引用、他處撤回移除引用都會同時失去操作與查核入口。現在有寫權且重讀有效才解除不可重播的待查，顯示無法判定上次結果。可用第 4 版送出 `ADVANCE`。唯讀和暫時 422 不顯示待查內容，恢復後仍可查原事件 | `9a7a7457` 失敗 3 項，退出 1 → `94ffd917` 全過，退出 0。`documentSelection` 驗換登入後沒有第二筆撤回，DOM 的「導入送出後遺失」與「導入命令 422」驗換版、暫時不可用及引用消失 | 登入與切店快照用合成資料 |
| F3，驗收 3。對帳前他處已撤回 | `Onboarding.resume → _answers` 重讀引用，`onboardingReceipt` 核對原目標和版本，`receiptNote` 再比對該修訂 | 原先因缺少本分頁的撤回紀錄而顯示收據不符。`SKIPPED_WITHDRAWN` 且已無該修訂引用時才顯示「來源已停用，略過對帳」。仍被引用、錯版或夾帶量測結果都拒絕 | `94ffd917` 失敗 1 項，退出 1 → `dd980d43` 全過，退出 0。`documentContract`、`checkConcurrentWithdrawal` 驗收據與顯示正反例 | 交錯請求以程序內 WSGI 及 DOM 重現，未測真實多人連線 |

另依 A 以 `python3` 啟動 `node --input-type=module`，各用全新的 `Merchant()`、`environment()` 與 `mount`，把預設客戶端的請求送至同一受管 WSGI 工廠。合成登入與記憶體 SQL 夾具補齊組織、引用、同意及演練史查詢，外部引擎與模型用替身。五個情境在 `0dcdf839` 的 Node 探針均退出 1，在 `dd980d43be72bb4f74e152d12893e292b0aae92f` 均退出 0，導入 GET 與 POST 全部回 200。

- 讓合成引擎的 GET 逾時，分別保留及截斷對帳回應。兩者都取得 `UNKNOWN`，只有截斷時須先重播查到 `NOT_ELIGIBLE`。兩條路徑再由畫面對帳、補測、撤回並截斷撤回回應，重播查回 `DELETED / UNCHANGED`。每條路徑各一版導入、一次引擎 DELETE。
- 截斷對帳回應時另送 `ADVANCE`，重讀第 2 版後可從畫面繼續至第 3 版。截斷重播回應時另送 `WITHDRAW_SOURCE`，原引用消失後一般操作恢復。兩者都沒有把原操作判成成功。
- 在對帳的寫前 GET 和 POST 之間由另一請求撤回，取得 `DELETED / SKIPPED_WITHDRAWN`。重讀後引用歸零，顯示略過對帳。

`dd980d43` 重跑 C。系統 Python 缺 `psycopg`，首次 pytest 收集退出 2。改用符合 `db/requirements.txt` 的 Python 3.12.3、psycopg 3.2.3、pytest 8.3.4 與 jsonschema 4.23.0，232 項通過，含四組共 433 項 TAP。新增斷言併入既有案例。10 個 MJS 語法檢查、主機類別匯入、差異檢查與 repository validation 皆退出 0。D 的 PostgreSQL 測試仍略過 1 項，未在本機啟動瀏覽器。驗收 4、5 的同版快速檢查、獨審、完整 CI 與合併依本卡新候選各自記錄，首輪的 CI 不沿用。

### 本機重現與待執行項目

A. 基線與修正版探針均在工作樹內以 `python3` 子程序呼叫 `node --input-type=module`，透過標準輸入輸出把預設客戶端的請求交給 `tests/full_v1/application/test_onboarding_question_bank_wiring.py` 的 `application(monkeypatch, store, store.api)` 和 `call`。基線先用 `Merchant()` 與 `post(app, "START", 0, services=["lodging"], work=["faq"])`，對 `store.target` 送 `RECONCILE_SOURCE`，再在同一 Node 行程臨時執行 `ONBOARDING_ACTIONS.push("RECONCILE_SOURCE")` 隔離第二個錯誤。沒有改寫基線檔案。修正後在 `54c263c0` 驗直接命令，`db2079f4` 和 `4ddb71dd` 再用 `workbench_dom.mjs` 的 `environment` 掛載 `mount`，由原夾具補足引用與治理查詢的合成資料列，第一筆檢索失敗，撤回提交成功後截斷回應。正式導入 GET 和 POST 全部 200，結果如下。

| 依畫面順序執行 | 導入版本 | 索引與題庫 | 重讀結果 |
| --- | --- | --- | --- |
| `START` 住宿、一般詢問 | 0 → 1 | 尚待索引 | 顯示可核對的文件 |
| `RECONCILE_SOURCE` | 1 | `INDEXED`、`INCOMPLETE` | 待補測 1 題 |
| `REPLAY_SOURCE` | 1 | `INDEXED`、`MEASURED` | 僅補測 1 題 |
| `WITHDRAW_SOURCE` | 1 | 直接探針為 `DELETED`、`MEASURED` | 截斷時顯示未知，引用歸零，沒有重送按鈕 |
| `REPLAY_SOURCE` 查回原事件 | 1 | `DELETED`、`UNCHANGED` | 引擎全程為 GET、PATCH、DELETE、GET，導入紀錄共一版 |

B. Node 24.22.3 的 `node --test --test-name-pattern='讀取失敗與缺少授權|導入送出後遺失|導入收據驗|導入命令 422' tests/full_v1_interaction/{interaction,workbench_decisions}.test.mjs` 通過 4 項。此為 C 內既有案例的聚焦檢查，不另計總數。

C. `4ddb71dd174570c84418e2978943d867e733d5ff`，Python 3.12.3。下列 pytest 通過 232 項，含 Node 四組 TAP 驗證，依序為 interaction 91、thread_timeline 31、thread_workbench_dom 89、workbench_decisions 222，均無跳過。變更的 MJS 逐檔 `node --check`、測試主機類別匯入、`git diff --check origin/dev...HEAD` 均退出 0。repository validation 核對 12 份原檔、1748 個本地連結和 5 份原型 JavaScript。

```bash
python3 -m pytest -q tests/full_v1_interaction/test_node_tap.py tests/full_v1_interaction/test_client.py tests/full_v1/application/test_onboarding_question_bank_wiring.py tests/full_v1/onboarding --tb=short --disable-warnings
python3 -B -c 'from tests.full_v1_browser.api_server import MerchantDocumentsScenario, MerchantControlsScenario; assert issubclass(MerchantDocumentsScenario, MerchantControlsScenario)'
python3 scripts/validate_repository.py
```

D. `python3 -m pytest -q -rs tests/db/full_v1_onboarding/test_question_bank_onboarding.py --disable-warnings` 退出 0，因沒有設定 `ENG02_ADMIN_DATABASE_URL` 或 `DATABASE_URL`，**1 項略過**。本 VM 禁止啟動測試主機、Playwright 或 Compose，**未跑瀏覽器**。同版完整 CI 的 `db-repository-tests`、`workbench-browser` 與 `workbench-api-browser` 仍須通過。受管瀏覽器沿用 `FLOW-01` 與 `TOUCH-FLOW`，以 Enter、Space、Tab 和窄屏觸控操作 `#onboard-RECONCILE_SOURCE-0`、`#onboard-REPLAY_SOURCE-0`、`#withdraw-reason-0`、`#onboard-WITHDRAW_SOURCE-0`、`#check-source-btn`，核對實際請求、快照、引用消失、一次撤回、題庫凍結與補測。預期附件為 `merchant-documents.json` 和 `source-event-320.png`。未連真實供應商、未部署、未操作真實訂單。

### 刪改與回歸範圍

- `clients/full_v1/{application,forms,interaction,onboarding,thread-workbench}.mjs` 修改既有讀寫、驗證與結果顯示。`git grep` 反查 `onboarding/commands`、`ONBOARDING_ACTIONS` 與三個文件命令，客戶端只由 `application.mjs` 送出，沒有增加其他寫入入口。
- `tests/full_v1_interaction/{application.mjs,interaction.test.mjs,workbench_decisions.test.mjs,workbench_dom.mjs}` 和 `tests/full_v1_browser/{api_server.py,api.spec.mjs}` 更換無條件未組裝斷言，補合約、實際元件、HTTP 和查表案例。沒有刪檔，沒有改動合成主機的 `workbench.spec.mjs`、正式後端、題庫、來源服務、`#647` 或原始 UX。
- 重查商家 DEV-5／6／7、`FV1-UI-TRAVELER`、`FV1-RETIRE-DUPLICATES-DEV-16`、語音 DEV-66／70／71 和 `DEV-FIX-AD48E70F1E62A0C8`。保留原受管登入、通知與規則、旅客、接手／交還／轉接、手機決定及先釋放遷移鎖再進組織擴充的順序。既有瀏覽器案例清單未變，舊卡通過紀錄不代替本候選的 CI。

## FV1-UI-MERCHANT-DEV-7 商家工作台導入、業態確認與服務責任關係接線

基線：`origin/dev` `2691206b729d31f68cca1f403f22ebb627069c38`（含 `#654` `DEV-FIX-9EDC5C2523458903` 統一受管商家測試登入到期與資料庫時鐘、`#649`、`#641`、`#645`，透過 merge commit `1565822452877b9dbeb5f1f38d696ede0a02d74b` 正常合併，零衝突，保留原基線 `18e75cd8ac9b1ca9c22d4217ae7006e775ed257d` 的 `#639` `2a252b73`、`#640` `5baf3f09`、`#642` `18e75cd8` 與 `fc6e0a75` 歷史）。
母卡與接回位置：母卡 `FV1-UI-MERCHANT` 保留六組讀寫最終串接、題庫成果核對與外部驗收；本卡承接預設商家工作台的導入入口、內建／自訂／多業態確認與同步、服務責任關係（銷售、履約、收款、出票、通知）與必要補問、授權／撤權／版本衝突／跨店隔離與瀏覽器回歸接線。接回位置為 `clients/full_v1/{onboarding,forms,application,interaction,thread-workbench}.mjs`、`services/onboarding/service.py`、`tests/full_v1/onboarding/test_dynamic_vertical.py`、`tests/full_v1_interaction/*` 與 `tests/full_v1_browser/{api_server.py,api.spec.mjs,workbench.spec.mjs}`。
原作者歸屬：自本機 `codex/fv1-ui-merchant-622-integration-draft` 之 `c46ab762722e11d3d9887ca807c492708667e855`、`adffb96590c5d9734879137ea44a2f04cf2b215a`、`99eaa3f2866125b5847c86596a2451d9739a9b25` 僅取現行契約適用的導入介面與配對測試，保留原作者 `Codex <codex@localhost>` 與 `ajoe734 <169176954+ajoe734@users.noreply.github.com>` 之 `Co-authored-by`／`Original-Commits`／`Original-LLM-Agent` 資訊。

### 排除範圍與歷史回歸核對

- **未引入／由其他卡處理**：未修改 `#642`（`origin/codex/fv1-ui-operations-dev-8`）持有的後端 `services/application/*`／`specs/*`／`test_*operations*`，未觸碰 DEV-17 旅客檔、`clients/full_v1/merchant.mjs`、`tests/full_v1_interaction/thread_workbench_dom.test.mjs` 或 RAG 共用測試。現行 `origin/dev` 尚無 `documents`、`question_banks`、`source_candidates`、`supplements`、`TERM_ACTIONS`、`REFRESH_QUESTIONS`、`can_change`，故未移植假分支／假題庫資料，並在畫面上明示受管來源與題庫尚未組裝的限制；來源核准、撤回、重新索引與自動題庫增量量測保留母卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`。
- **歷史回歸保留確認**：
  - `#523`、`#539`、`#598`、`#603`、`#612`、`#630`、`#638`、`#639`、`#640` 全數保留：`thread_timeline` **31/31**、`thread_workbench_dom` **89/89**、三組商家設定（`settings`/`connection`/`rules`）回歸通過、`Scenario.__init__` 先釋放 `pg_advisory_lock(61)` 再進入 `organization_admin` 的順序完整保留。

### UI／旅程、正式 HTTP 路徑與鍵盤／窄屏操作

- **UI／旅程**：`UI-02`、`UI-16`～`UI-18`、`J-01`（沿用預設 `application(fetchSession)`、`Interaction`、`forms.mjs`、`onboarding.mjs` 與 `thread-workbench.mjs`，阻擋注入 `domains.onboarding`）。
- **正式 HTTP 路徑**（均帶 `X-Store-Snapshot` 核對選店快照；寫入帶 `Idempotency-Key`）：
  - 導入讀取與渠道切換：`GET /v1/onboarding?channel=<CHANNEL>`。
  - 導入命令：`POST /v1/onboarding/commands`（`START`、`ADVANCE`、`SOURCE`、`UNDERSTAND`、`SELECT`、`CONFIRM`、`REHEARSE`、`POLICY`、`WITHDRAW`、`ENABLE`、`PAUSE`、`CONFIRM_VERTICAL`、`SYNC_VERTICAL`）。
- **桌面鍵盤與窄屏觸控操作**：
  - 桌面鍵盤（`FLOW-01` `test.step`）：以 `Enter`／`Space` 操作 `#open-onboarding-btn`、`#onboard-START`、`#load-channel-btn`、`#onboard-CONFIRM_VERTICAL-0`、`#onboard-SYNC_VERTICAL-0`、`#onboard-UNDERSTAND`、`#onboard-CONFIRM-0`、`#onboard-ADVANCE`、切店（`#store-choice` → `#switch-store-btn`）與登出清理。
  - 窄屏觸控（`TOUCH-FLOW` `test.step`，320px）：掛載 `watchTouch` 確認單指受信任事件落在固定按鈕 `id`，導入段於第 0 版空白表單、`DIRECT` `START` 後第 1 版完整內容頁、`LINE` `CONFIRM_VERTICAL` 後及 `DIRECT` `SYNC_VERTICAL` 後核對 `document.documentElement.scrollWidth <= window.innerWidth`。

### 刪改清單

- **新增** `clients/full_v1/onboarding.mjs`：移植現行契約適用的 `onboardingView`、`renderOnboarding`、`onboardingChange`；固定按鈕 `id`（`#onboard-*`、`#load-channel-btn`）；`tick` 使用 `.choice` 觸控樣式；`labels` 支援 `milestones.DIFFERENCES.missing` 二元組 `[service, predicate]`；`NEVER_TEXT_SETTING` 防護避免任何即時／交易欄位（含 `booking`、`payment`、`refund`、`quote`、`room_availability`、`issuance`、`redemption`、`dispatch`、`supplier_confirmation`、`price`、`availability`、`inventory`、`order_status`）出現在文字 `CONFIRM` 表單；明示未組裝受管來源與題庫限制，並註明文字說明與導入演練不得取代正式授權或交易權威。
- **修改** `clients/full_v1/forms.mjs`：移除 `groups.onboarding` 之假 `importSource`、`retry`，改為 `{ onboard: 'action channel' }`；新增並匯出 `ONBOARDING_ACTIONS`（補齊 `CONFIRM_VERTICAL`、`SYNC_VERTICAL`）；`storeChangeAllowed` 新增 `onboarding` 分支驗版本與渠道；`validate` 拒收 `*` 萬用渠道與多餘欄位。
- **修改** `clients/full_v1/application.mjs`：`domainFor` 加入 `'onboarding'` 阻擋假注入覆寫；`read()` 接 `onboardingView` 並驗 `channel !== '*'`、`id === undefined`、`availableView(context, 'onboarding')`；`command()` 驗權限、`availableView`、`validate`、版本、渠道、收據 `revision === expected_revision + 1` 與 `reviewable(result.detail, context.tenant_id)`。
- **修改** `clients/full_v1/interaction.mjs`：`resourceKey` 對 `onboarding` 納入渠道隔離；`resend()`、`#load()`、`submit()` 支援導入同版同渠道重試與換版 `previousChange` 防誤判。
- **修改** `clients/full_v1/thread-workbench.mjs`：`STORE_VIEWS` 補入 `onboarding: '商家導入'`、`STORE_CONFIRM` 補入 `onboard`（納入 `STORE_WRITES`／`WRITES`／`SUBMITTING` 連點鎖）、`renderStore` 與 `submitStore` 接線 `renderOnboarding`／`onboardingChange`、`renderError` 透出導入 `INVALID_REQUEST` 具體訊息、`render()` 重設 `#onboard-channel` 與 `vertical-ok-*`／`resolve-*` 核取狀態、`handle()` 新增 `load-channel`。
- **測試與資產清冊**：
  - `tests/full_v1_interaction/workbench_dom.mjs`：新增匯出 `onboardingFixture()`。
  - `tests/full_v1_interaction/interaction.test.mjs`：**88 → 91 案**（移除假 `J-01` `importSource`／`retry`，更新既有 4 案並新增 5 案：受管 `J-01` 正常／例外、注入免疫與舊動作拒收、權限／`available_views` 門檻、收據版本／跨租戶／敏感鍵拒收）。
  - `tests/full_v1_interaction/workbench_decisions.test.mjs`：**208 → 215 案**（新增 7 案：無效負載與唯讀、責任關係與 `CLARIFY` 衝突並列且拒收即時欄位、受管來源未配置限制與責任衝突指定、業態草稿衝突確認與跨渠道同步且重繪不沿用勾選、中斷重試與切渠道隔離、遺失回覆或版本不符不誤判成功、隔離演練與正式環境禁開）。
  - `tests/full_v1_interaction/application.mjs` 與 `tests/full_v1_interaction/test_client.py`：`exerciseMerchant` 補驗 `#open-onboarding-btn` 顯示條件；新增 `exerciseOnboarding`（`setup`/`sync`/`readonly`/`denied`）、`exerciseOnboardingSwitchRevoke`、`test_merchant_onboarding` 與 `test_merchant_onboarding_store_switch_revocation_and_lost_response`（含 `SOURCE`/`RECONCILE_SOURCE` `422` 與舊版 `400` 反例、`X-Store-Snapshot`、中斷原鍵重試、B 店拒收與撤權清空）。
  - `tests/full_v1_interaction/node_tap.py`：`CASES` 更新為 `{"interaction": 91, "thread_timeline": 31, "thread_workbench_dom": 89, "workbench_decisions": 215}`。
  - `tests/full_v1_browser/api_server.py`：`Scenario.__init__` 在既有 `organization_admin` 鎖內冪等安裝 `source_context/install.sql` 與 `onboarding/install.sql`；`MerchantControlsScenario` 種子 3 筆 `guest_terms`（`外海潛水` 銷售／履約／收款、`機場接送` 雙 `WEB` 收款衝突）、新增 `operator` token 與 app、於 `facts()` 補查 `onboarding_revisions` 與 `onboarding_verticals`（JSON 可序列化）。
  - `tests/full_v1_browser/api.spec.mjs`（頂層 `test(` 維持 **32 筆**）與 `tests/full_v1_browser/workbench.spec.mjs`：兩處 `SRC-01` 模組清單同步補入 `'onboarding.mjs'`；`merchantControls` 修正 `sourceVer` 改以 `find(s => s.source_id === host.source && s.purpose === 'QUOTE')`，補齊 `viewer`／`operator`／`reader` 反例、多業態建立、責任關係與衝突、跨 `LINE`→`DIRECT` 業態確認與同步、查核與店內設定、舊版 `400` 與未配置 `422` 反例、`cut('commands')` 中斷重讀、南店切店隔離與 `facts()`／登出清理核對。
- **Plan review 瀏覽器互動修訂**：`clients/full_v1/onboarding.mjs` 之 `understanding()` 可編輯店內設定改為 `<details open>` 確保鍵盤與觸控可直接操作 `#setting-0` 與 `#onboard-CONFIRM-0`；`tests/full_v1_browser/api.spec.mjs` 兩處切換 `#onboard-channel` 前補 `fill('')` 避免觸控 `type()` 疊字，並將 `SYNC_VERTICAL` 後的禁文字確認斷言由 `#setting-1` 改為 `details:has(input[id^="setting-"]) > summary` 不含 `'訂位'`。

### §0.7 缺陷重現與驗證對照表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 預設工作台有 `onboarding` 權限卻無入口（驗收 1） | `services/application/store.py:143`、`clients/full_v1/{thread-workbench,application,onboarding}.mjs` | 基線 `5baf3f09` 探針 1（正式 WSGI `create_application` → `mount()`）：`wsgi_available_views: ['support', 'onboarding', 'metrics']`，`has_onboarding_btn: false` → 修後同探針：`has_onboarding_btn: true` | 本機修前／修後 Python→Node Probe 1：各退出碼 0 | 隔離 PG 16 與三瀏覽器 Playwright（`FLOW-01`/`TOUCH-FLOW`）本機 **NOT RUN**（VM 限制），待核准後 `ci-full` |
| 業態命令白名單、假動作移除與注入免疫（驗收 2、5） | `clients/full_v1/{forms,application}.mjs`、`tests/full_v1_interaction/interaction.test.mjs` | 基線 `5baf3f09` 探針 2：`CONFIRM_VERTICAL: REJECTED:action`、`SYNC_VERTICAL: REJECTED:action`、`fake_importSource: ACCEPTED`、`fake_retry: ACCEPTED`、`groups_onboarding: ["onboard","importSource","retry"]`、`injected_override: { injectedCalled: true, fetchCount: 0 }` → 修後同探針：兩業態命令 `ACCEPTED`、兩假動作 `REJECTED:INVALID_REQUEST`、`groups_onboarding: ["onboard"]`、`injected_override: { injectedCalled: false, fetchCount: 1, phase: "EMPTY" }` | 本機修前／修後 Node Probe 2：各退出碼 0；`git grep -n 'importSource' clients/full_v1/ tests/full_v1_interaction/` 僅命中負向拒收測試 1 處 | — |
| 責任關係、缺漏、衝突、即時欄位禁文字確認（驗收 3） | `clients/full_v1/onboarding.mjs`（`understanding`、`settings`、`NEVER_TEXT_SETTING`）、`tests/full_v1_interaction/workbench_decisions.test.mjs` | 首跑 `workbench_decisions` 時 `not ok 210` 抓出 `onboardingFixture` 在 `operations: {}` 下 `booking` 誤出現在 `CONFIRM` → 新增 `NEVER_TEXT_SETTING` 涵蓋全部 `TRANSACTION_FIELDS` 與 `NEVER_DOCUMENT_FIELDS` 後通過 | `/tmp/venv/bin/python -m pytest -q tests/full_v1_interaction/test_node_tap.py tests/full_v1_interaction/test_client.py --tb=short`：**105 passed, 59 warnings**（退出碼 0；`interaction` 91/91、`thread_timeline` 31/31、`thread_workbench_dom` 89/89、`workbench_decisions` 215/215） | 來源核准、撤回、重新索引與自動題庫增量量測保留 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` |
| 授權、撤權、跨店、渠道不符、舊版本、重送、受管來源未配置拒絕（驗收 4） | `clients/full_v1/{application,interaction,thread-workbench,onboarding}.mjs`、`tests/full_v1_interaction/{application.mjs,test_client.py}` | `test_merchant_onboarding[setup/sync/readonly/denied]` 與 `test_merchant_onboarding_store_switch_revocation_and_lost_response`（正式 WSGI）驗證 `400` 舊版、`422` 未配置 `SOURCE`/`RECONCILE_SOURCE`、中斷原鍵重送、切渠道不混用、A→B→A `X-Store-Snapshot` 與撤權轉 `DENIED` | 併入上述 **105 passed** 與全套回歸 **270 passed**（`tests/full_v1/onboarding`、`test_merchant_{settings,connection,rules}`、`test_store_selection`、`test_onboarding_question_bank_wiring`、`test_travel_voice_candidate_regressions`）：合計 **375 passed, 0 failed**（退出碼 0） | 真實 PG 16 與供應商實跑待 `ci-full` |
| 資產清冊、瀏覽器案例與儲存庫完整性（驗收 5、6） | `tests/full_v1_browser/{api_server.py,api.spec.mjs,workbench.spec.mjs}` | 兩處 `SRC-01` 模組清單同步含 `'onboarding.mjs'`（與 `clients/full_v1/` 實際 7 檔一致）；`api.spec.mjs` 頂層 `test(` 維持 **32 筆** | `node --check` 12 檔、`py_compile` 3 檔、`validate_repository.py`（12 原檔、1737 連結、5 JS）、`check_secret_hygiene.py`、`git diff --check origin/dev`：全數退出碼 0 | PR `validate-fast` 待推送後核對；完整 `ci-full`（含 PG 16 與三瀏覽器 Playwright）待 Claude 獨審核准後觸發；實體手機與具名設計審查尚缺外部收據 |

### PR #643 首輪獨審退修（`bf5c539f`）F1–F6 逐項修復與驗證

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `bf5c539f` 重現 → 修正版結果 | 命令、退出碼與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **F1 業態專屬工作無法導入（驗收 2、3）** | `clients/full_v1/onboarding.mjs`（`BUILTIN_WORK`、`VERTICAL_WORK_SERVICES`、`DESCRIPTION_CUES`、`FIELD`、`startForm`、`onboardingChange`）；`tests/full_v1_interaction/{workbench_decisions.test.mjs,application.mjs,test_client.py}`；`tests/full_v1_browser/api.spec.mjs` | `bf5c539f` probe：`work-room_availability`/`work-quote`/`work-collection`/`work-fulfillment`/`work-issuance`/`work-dispatch` 全為 `false`，`START` 送出 `work: ["faq","policy","booking"]` 蓋掉 `drafted_work` → 修正後：表單列出五種內建業態全部專屬項（共用鍵 `collection`/`supplier_confirmation` 只畫一次），`START` 阻擋不適用工作並一併併入說明提及之草案欄位；純自訂且未勾工作時省略 `args.work` 交由後端併入草案。正式 WSGI（`exerciseOnboarding`、`test_merchant_onboarding`）與瀏覽器案例各驗單渠道 `DIRECT` `START` 後 `room_availability`/`quote`/`collection`/`fulfillment`/`equipment`/`certification`/`table_availability` 出現在 `work` 與 `questions_to_ask` | Node F1 probe + `test_node_tap.py` + `test_client.py` + 既有回歸（見下方本輪實跑） | 隔離 PG 16 與三瀏覽器 Playwright 待 `ci-full` |
| **F2 銷售責任可用文字依據確認（驗收 3）** | `clients/full_v1/forms.mjs`（匯出 `ONBOARDING_NON_TEXT_FIELDS`，於 `validate` 拒收 `CONFIRM` 指向責任／對客條件／即時交易欄位）；`clients/full_v1/onboarding.mjs`（`settings()` 改用 `ONBOARDING_NON_TEXT_FIELDS` 並排除 `verticals.*.live_fields`、`onboardingChange` `CONFIRM` 拒收）；`tests/full_v1_interaction/{interaction.test.mjs,workbench_decisions.test.mjs}`；`tests/full_v1_browser/api.spec.mjs` | `bf5c539f` probe：`work` 含 `seller` 時 `renderOnboarding` 畫出 `銷售 ·` 與 `CONFIRM-0`，`onboardingChange` 接受 `{field:"seller",answer_ref:"任意文字"}` → 修正後：責任與對客條件（`seller`/`fulfiller`/`collector`/`issuer`/`notifier`/`breakfast`/`transfer`/`meeting`/`description`/`collection`/`fulfillment`/`table_availability` 等）一律不畫文字確認，`validate` 與 `onboardingChange` 皆拒收；瀏覽器 `SYNC_VERTICAL` 後斷言 `synced.work` 含 `seller` 且無上述文字確認摘要 | Node F2 probe + `interaction.test.mjs` 91/91 + `workbench_decisions.test.mjs` 219/219 | 隔離 PG 16 與三瀏覽器 Playwright 待 `ci-full` |
| **F3 結果未明的操作遇重讀 422 即遺失（驗收 4）** | `clients/full_v1/forms.mjs`（`storeChangeAllowed` 對 `onboarding` 要求 `Number.isSafeInteger(data?.revision)`）；`clients/full_v1/interaction.mjs`（`#load()` 針對 `onboarding` 僅在非 `UNAVAILABLE` 且具整數 `revision`、版本或渠道確實不同時才清除 `#pending` 並設 `previousChange`；`UNAVAILABLE` 期間保留原鍵且 `canRetry=false`）；`tests/full_v1_interaction/workbench_decisions.test.mjs` | `bf5c539f` probe：`ADVANCE` 逾時後重讀回 `422` → `{phase:'UNAVAILABLE', hasPending:false, previousChange:true}`，恢復同版 3 後已無重試鈕 → 修正後：`422` 期間保留原鍵、`previousChange` 為 `undefined`、`resend` 拒收；恢復同版 3 後可由 `#resend-store-btn` 以原 `Idempotency-Key` 與內容重試；恢復新版 4 才解除待查並提示「設定或權限已變更」 | Node F3 probe + `workbench_decisions.test.mjs` 219/219 | — |
| **F4 導入命令 422 限制原因被隱藏（驗收 4）** | `clients/full_v1/thread-workbench.mjs`（`renderError` 對 `onboarding` 的 `CAPABILITY_UNAVAILABLE` 與 `INVALID_REQUEST` 皆顯示經 `esc()` 跳脫的 `detail`）；`tests/full_v1_interaction/workbench_decisions.test.mjs` | `bf5c539f` probe：POST 回 `422` `此渠道已有來源版本，須先組裝受管題庫` → 畫面無該文字 → 修正後：畫面完整顯示該限制原因，且 `<script>x</script>` 經跳脫為 `&lt;script&gt;x&lt;/script&gt;` | Node F4 probe + `workbench_decisions.test.mjs` 219/219 | — |
| **F5 窄屏 `scrollWidth` 斷言範圍補齊（同輪補證據）** | `tests/full_v1_browser/api.spec.mjs`、`docs/ux/unified-conversation/interaction-evidence.md` | `bf5c539f` 導入段僅在第 0 版空白表單呼叫 `assertNarrow` → 修正後於第 0 版空白表單、`DIRECT` `START` 後第 1 版完整內容頁、`LINE` `CONFIRM_VERTICAL` 後及 `DIRECT` `SYNC_VERTICAL` 後各呼叫一次 `assertNarrow(page)`；`interaction-evidence.md` 同步更新為實測四處檢核點 | 靜態核對與 `node --check tests/full_v1_browser/api.spec.mjs`（退出碼 0） | 三瀏覽器 Playwright 實跑待 `ci-full` |
| **F6 瀏覽器畫面送出舊版命令反例（同輪補證據）** | `tests/full_v1_browser/api.spec.mjs` | `bf5c539f` 僅以 `apiCall` 直呼舊版 400 → 修正後在 `DIRECT` 第 4 版畫面下，先經並發 `apiCall` 推進至第 5 版，再由畫面點擊 `onboard-ADVANCE` 送出舊版命令，斷言顯示「導入版本已變更」並按 `recheck-btn` 恢復第 5 版「已儲存至來源」，同步更新 `cut('commands')` 後北店第 6 版與 `facts.onboarding_revisions` 期望 | 靜態核對與 `node --check tests/full_v1_browser/api.spec.mjs`（退出碼 0）；`grep -c '^test('` 維持 **32** | 三瀏覽器 Playwright 實跑待 `ci-full` |

### PR #643 第二輪獨審退修（`6400c280`）G1–G4 §0.7 最小重現、修正與驗證

> **狀態**：`G1`、`G2(a)`、`G2(b)`、`G3`、`G4` 全數於擴充後 `write_scopes`（新增 `services/onboarding/service.py`、`tests/full_v1/onboarding/test_dynamic_vertical.py`）內完成修正並驗證；已正常合併最新 `origin/dev@18e75cd8`（`#642`，無檔案衝突），保留原作者與兩輪退修成果。

- **本輪修改清單（G1／G2）**：
  - `services/onboarding/service.py`（`Onboarding._change`，第 1221–1228 行）：`START` 明列非空 `work` 時，保留商家勾選的共通與內建專屬工作，依 `custom_configs` 實際解析出的各 `clarification_fields` 以 `dict.fromkeys` 按序去重併入；保留 `work is None` 既有預設契約（共通五項＋草案欄位）、`work == []` 拒絕、已確認版本權威性與不適用工作拒絕（`Progress.__post_init__`）。
  - `clients/full_v1/onboarding.mjs`：徹底刪除 `DESCRIPTION_CUES`、`descriptionCues` 及所有前端猜測說明欄位呼叫；更新 `startForm()` 提示文字；`onboardingChange` `START` 僅送出商家實際勾選的工作，純自訂且未勾選工作時維持省略 `args.work`。
  - `tests/full_v1/onboarding/test_dynamic_vertical.py`：新增 3 支單元測試（`test_start_explicit_work_merges_custom_clarification_fields_without_unselected_common`、`test_start_explicit_work_g1_confirmed_vertical_second_channel_new_keyword`、`test_start_explicit_work_g2_existing_vertical_and_registered_sources`），覆蓋純自訂／混合／多自訂、省略與空清單、G1 已確認第二渠道遇新關鍵詞與不適用拒絕、G2(a) DRAFT／CONFIRMED 無關鍵詞、G2(b) `source_resolver` 與 `context_sources` 單渠道已登記來源，以及跨租戶隔離。
  - `tests/full_v1_interaction/workbench_decisions.test.mjs` 與 `tests/full_v1_interaction/node_tap.py`：更新 F1 DOM 回歸斷言僅送出勾選項並本地拒收未選 `experience` 之 `work-equipment`；新增 G1 前端不推測測試（`dive` + `潛水裝備與證照` + `work-faq` 只送 `['faq']`）；`CASES["workbench_decisions"]` 更新為 **222**。
  - `tests/full_v1_interaction/application.mjs` 與 `tests/full_v1_interaction/test_client.py`：`exerciseOnboarding[setup]` 驗 POST `args.work` 只含 7 個勾選項而重讀含後端併入欄位；新增 `test_merchant_onboarding_custom_vertical_start_matrix[matrix|source-registered]` 經正式 `create_application` WSGI 驗 G1、G2(a) DRAFT／CONFIRMED、G2(b) 單渠道已登記來源（`instructor`、`seller`）、未選共通項不加入及明確不適用工作 `400`。
  - `tests/full_v1_browser/api.spec.mjs`（頂層 `test(` 維持 **32 筆**）：`merchantControls` 驗證 `DIRECT` `START` 即帶入 `seller` 且不含未選 `payment`/`refund`、立即無文字確認表單；驗 G3 `一般詢問 · 機場接送 · 收款 · 衝突` 與 `一般詢問 · 外海潛水 · 出票 · 缺漏`；驗 `LINE` `START`（G2a 無關鍵詞＋不擅加未選共通項）；新增 `LINE` 確認後切 `WEB` `START`（G1 新關鍵詞 `教練` 不進 `work`/`clarification_fields` 且含窄屏 `assertNarrow`）；`facts.onboarding_revisions` 補入 `['WEB', 1, 'START']`。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版（`6400c280`／`0d9f8332`）重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **G1 已確認同名業態之第二渠道無法建立（回歸，驗收 2）** | `services/onboarding/service.py`（`Onboarding._change`）、`clients/full_v1/onboarding.mjs`（刪除 `DESCRIPTION_CUES`/`descriptionCues`）、`tests/full_v1/onboarding/test_dynamic_vertical.py`、`tests/full_v1_interaction/{workbench_decisions.test.mjs,application.mjs,test_client.py}`、`tests/full_v1_browser/api.spec.mjs` | 修前 probe（`0d9f8332`）：`G1_FE_WEB_WORK: ['faq', 'equipment', 'certification']` → `ValueError: 工作不適用於目前服務` → 修後 probe：`G1_FE_WEB_WORK: ['faq']` → `G1_RESULT: OK rev= 1 status= CONFIRMED work= ['faq', 'equipment'] q= ['faq', 'equipment']` | 本機 Python+Node pre/post probe（各退出碼 0）；`git grep -n "DESCRIPTION_CUES\|descriptionCues" clients/ tests/` 無命中；Suite 1 **223 passed**（含 `workbench_decisions` **222/222**、`test_merchant_onboarding_custom_vertical_start_matrix[matrix]`） | 隔離 PG 16 與三瀏覽器 Playwright（`FLOW-01`/`TOUCH-FLOW`）本機 **NOT RUN**（VM 限制，待獨審核准後 `ci-full`） |
| **G2(a) 第二渠道說明無關鍵詞時既有業態欄位不進 `work` 與補問（驗收 2、3）** | 同 G1 | 修前 probe：`G2A_CLAR: ['equipment']`、`G2A_WORK: ['faq']`、`G2A_QUESTIONS: ['faq']` → 修後 probe：`G2A_CLAR: ['equipment']`、`G2A_WORK: ['faq', 'equipment']`、`G2A_QUESTIONS: ['faq', 'equipment']`（未選共通項 `policy`/`booking`/`payment`/`refund` 均未加入） | 同 G1；涵蓋 `DRAFT` 與 `CONFIRMED` 兩階段 | 同 G1 |
| **G2(b) 單渠道已登記來源欄位未於 `START` 後進入 `work` 與補問（驗收 2、3）** | 同 G1 | 修前 probe：`G2B_CLAR: ['equipment', 'instructor', 'seller']`、`G2B_WORK: ['faq', 'equipment']`、`G2B_QUESTIONS: ['faq', 'equipment']` → 修後 probe：`G2B_CLAR: ['equipment', 'instructor', 'seller']`、`G2B_WORK: ['faq', 'equipment', 'instructor', 'seller']`、`G2B_QUESTIONS: ['faq', 'equipment']`（無文字確認表單） | 同 G1；涵蓋 `source_resolver`、`context_sources` 及 `test_merchant_onboarding_custom_vertical_start_matrix[source-registered]` | 同 G1 |
| **G3 補問列未顯示 `q.service` 與 `q.predicate`（驗收 3）** | `clients/full_v1/onboarding.mjs`（`understanding()`）、`tests/full_v1_interaction/workbench_decisions.test.mjs`、`tests/full_v1_browser/api.spec.mjs` | `6400c280` 兩筆缺漏列皆為相同 `一般詢問 · 缺漏` → 修正版顯示 `一般詢問 · 外海潛水 · 出票 · 缺漏` 與 `一般詢問 · 機場接送 · 收款 · 衝突`（經 `esc()` 跳脫） | 併入 Suite 1 **223 passed**（`workbench_decisions` **222/222**） | 三瀏覽器 Playwright 與 PG 16 未在本 VM 執行 |
| **G4 `faq` 與 `transfer`／`meeting` 併選時答案與依據重複列印（驗收 3）** | `clients/full_v1/onboarding.mjs`（`understanding()` 依 `(service, predicate)` 去重）、`tests/full_v1_interaction/workbench_decisions.test.mjs` | `6400c280` `接駁`/`集合` 各出現 2 次 → 修正版各出現 1 次（跨服務 `機場接送` 獨立保留） | 併入 Suite 1 **223 passed**（`workbench_decisions` **222/222**） | 三瀏覽器 Playwright 與 PG 16 未在本 VM 執行 |

- **本輪全套驗證彙總（2026-12-31，合併 `origin/dev@18e75cd8` 後實跑）**：
  - `tests/full_v1/onboarding/` + `tests/full_v1_interaction/test_node_tap.py` + `tests/full_v1_interaction/test_client.py`：**223 passed, 59 warnings**（退出碼 0，15.09s；`interaction` **91/91**、`thread_timeline` **31/31**、`thread_workbench_dom` **89/89**、`workbench_decisions` **222/222**）。
  - `tests/full_v1/application/test_merchant_{settings,connection,rules}.py` + `test_store_selection.py` + `test_onboarding_question_bank_wiring.py` + `test_recovery_operations.py` + `tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py`：**232 passed, 17 warnings**（退出碼 0，6.27s）。
  - 靜態檢查：`node --check`（12 檔）、`py_compile`（5 檔）、`validate_repository.py`（12 原檔、1737 連結、5 JS）、`check_secret_hygiene.py`、`git diff --check origin/dev`（移除末尾多餘空行後退出碼 0）。
  - **未驗／另卡／外部條件**：隔離 PG 16 與三瀏覽器 Playwright（`ci-full`，因 VM 限制未在本機執行，待 Claude 新 SHA 獨審核准後觸發）、自動題庫與來源撤回（`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`）、實體手機與具名設計審查（外部收據）。

### `43d1c350` hosted `ci-full` `workbench-api-browser` 退修分析與修正

- **CI 判讀（PR `#643`，PR head SHA `43d1c350a350d56393e79d6e0f38922cc47e8bff`，實際合併檢出 SHA `1790985f8624aba7fa9a4e3497f798ae3679cb2d`）**：
  - `Repository validation` run `52958812892`/1：**SUCCESS**（`validate` job `163966315673`、`db-migration-lifecycle` job `163966315504`、`db-repository-tests` job `163966315402` 全為 `SUCCESS`）。
  - `Workbench browser` run `52958812904`/1：**FAILURE**
    - `workbench-browser`（job `163966315319`）：**SUCCESS**（三引擎各 21 例，共 63/63）。
    - `workbench-api-browser`（job `163966315713`）：步驟 9（`Run API browser cases`）與步驟 10（`Require every API case`）**FAILURE**。artifact `workbench-api-browser-52958812904-1/results.json` 統計：`expected: 96`、`unexpected: 6`、`flaky: 0`、`skipped: 0`（102/102 實跑、0 漏跑／0 略過；失敗為 `chromium`/`firefox`/`webkit` 的 `FLOW-01` 與 `chromium-touch`/`firefox-touch`/`webkit-touch` 的 `TOUCH-FLOW`）。步驟 10 依同一份 `results.json` 因該 6 筆 `unexpected (failed)` 失敗，無缺項。
    - **首錯與同類問題**：6 筆全數失敗於 `tests/full_v1_browser/api.spec.mjs:1262`（`merchantControls`）：斷言期待 `'WEB · 第 0 版'`，實際畫面渲染 `'目前渠道　網站 · 第 0 版'`（`clients/full_v1/onboarding.mjs:4,241` 已將 `WEB` 對映為 `'網站'`、`DIRECT` 對映為 `'直營'`、`EMAIL` 對映為 `'電子郵件'`）。同類缺陷位於第 1267 行（`'WEB · 第 1 版'`，實際應為 `'網站 · 第 1 版'`）。
    - **已確認通過段**：在 CI `52958812904` 失敗點 `:1262` 之前，初始 `QUOTE` 來源版本匯出、3 筆 `guest_terms` 責任與衝突資料、`viewer`／`operator`／`reader` RBAC 與 `403`、商家三組設定、`DIRECT`／`LINE` `START` 與 `CONFIRM_VERTICAL`、320px 窄屏觸控與桌面鍵盤操作皆在 6 個瀏覽器專案全數通過；本機以正式 `create_application` + `Onboarding` + `thread-workbench.mjs` + `onboarding.mjs` 記憶體 WSGI+DOM 重放 `:1262–1388`（`WEB` `START`、`DIRECT` `SYNC_VERTICAL`、`UNDERSTAND`、`CONFIRM`、F6 舊版 `ADVANCE` → `導入版本已變更` + `recheck`、舊版 `400`、未配置 `SOURCE`/`RECONCILE_SOURCE` `422`、`cut('commands')` → `無法從最新狀態判定上次操作是否生效` 且無 `#resend-store-btn`、`facts` 修訂與業態版本）全部通過。產品碼（`clients/full_v1/*`、`services/*`）無需變動。
- **本輪修改（未放寬斷言、未改頂層測試數 32）**：
  - `tests/full_v1_browser/api.spec.mjs`（`merchantControls`）：修正 `:1262`（`'網站 · 第 0 版'`）、`:1267`（`'網站 · 第 1 版'`）；並將同函式內 `:1187`／`:1200`／`:1312`／`:1341`／`:1354` 由僅檢查 `'第 N 版'` 收緊為 `'直營 · 第 N 版'`，於切回 `DIRECT`（`:1282` 後）補上 `'直營 · 第 1 版'`。
  - `tests/full_v1_interaction/application.mjs`（`exerciseOnboarding` `mode === 'matrix'`）：補齊 `目前渠道　直營 · 第 0/1 版`、`目前渠道　LINE · 第 0/1 版`、`目前渠道　網站 · 第 0/1 版`（並斷言不含 `'WEB · 第 0/1 版'`）、`目前渠道　電子郵件 · 第 0/1 版` 回歸檢查。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `43d1c350` 重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `52958812904` 步驟 9/10 `FLOW-01`／`TOUCH-FLOW` 失敗（6/102） | `tests/full_v1_browser/api.spec.mjs`（`merchantControls`）、`tests/full_v1_interaction/application.mjs`（`exerciseOnboarding[matrix]`）；對照 `clients/full_v1/onboarding.mjs:4,241` | `43d1c350` hosted `results.json` 6 筆失敗於 `:1262`（期待 `WEB · 第 0 版`，實收 `目前渠道　網站 · 第 0 版`）；本機 WSGI+DOM 重放確認修正後 `:1262–1388` 全過（`NODE RC: 0`、`ALL_STEPS_PASSED`）；`git grep -n "WEB · 第\|DIRECT · 第\|EMAIL · 第\|VOICE · 第\|OTA · 第" tests/full_v1_browser/` 無命中 | 本機靜態檢查：`node --check` 12 檔、`py_compile` 5 檔、`api.spec.mjs` 頂層 `test(` = **32**（退出碼 0）；Suite 1（`tests/full_v1/onboarding` + `test_node_tap.py` + `test_client.py`）：**223 passed, 59 warnings**（退出碼 0，16.92s；`interaction` **91/91**、`thread_timeline` **31/31**、`thread_workbench_dom` **89/89**、`workbench_decisions` **222/222**）；Suite 2（商家三組、選店、題庫接線、recovery、voice 回歸）：**232 passed, 17 warnings**（退出碼 0，8.21s）；`validate_repository.py`（12 原檔、1737 連結、5 JS）、`check_secret_hygiene.py`、`git diff --check origin/dev`（均退出碼 0） | 本機未實跑隔離 PG 16 與三瀏覽器 Playwright（VM 限制，待 Claude 獨審新 SHA 核准後由 `ci-full` 實跑）；自動題庫／來源撤回（`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`）、實體手機與具名設計審查屬他卡或外部條件 |

### `fc6e0a75` hosted `ci-full` `validate` 退修與併入 `origin/dev@2691206b` 重驗

#### 舊候選 `fc6e0a75dbd33a11ae11adb8c5cf2c1248364faa` 舊結果（保留歷史，不沿用簽核與舊綠燈）

- **PR `#643` 實際合併檢出 SHA**：`406a309ca4779fcc6d69c8c23f960abf07341eb8`（基於 `origin/dev@18e75cd8ac9b1ca9c22d4217ae7006e775ed257d`）；保留原第四輪獨審核准與失敗紀錄，本次合併新基準後舊簽核與舊 CI 結果不沿用至新候選，須重新獨審與重跑完整 CI。
- **`Repository validation` run `53017393835`**：
  - `db-migration-lifecycle`（job `164161860635`）：**SUCCESS**。
  - `db-repository-tests`（job `164161861129`）：**SUCCESS**（`1849 passed, 734 warnings`）。
  - `validate`（job `164161860879`）：**FAILURE**（`23 failed, 10109 passed, 1916 warnings`）——`test_merchant_connection.py` 9 項、`test_merchant_rules.py` 9 項、`test_merchant_settings.py` 5 項，均為既有 `managed_store` fixture 固定時刻到期（`2026-12-31T17:00Z`）與主機時間落差造成 `401`／`KeyError`，非本卡產品碼變更所致。
- **`Workbench browser` run `53017393996`**：
  - `workbench-browser`（job `164161861393`）：**SUCCESS**（`63 passed`）。
  - `workbench-api-browser`（job `164161860894`）：**SUCCESS**（`必要 102，通過 102，失敗 0，不穩定 0，略過 0`）。

#### 新基準 `origin/dev@2691206b729d31f68cca1f403f22ebb627069c38` 合併與本機重驗

- **合併紀錄**：以 `git merge --no-ff origin/dev` 產生 merge commit `1565822452877b9dbeb5f1f38d696ede0a02d74b`（0 衝突；33 檔變更全為 `origin/dev` 已合併之 `#654`、`#649`、`#641`、`#645`，本卡產品碼與測試碼未改動；保留 `fc6e0a75dbd33a11ae11adb8c5cf2c1248364faa` 與 `#643` 完整歷史）。
- **模擬舊入口與失效引用清理核對**：`git grep -n 'importSource\|simulate_channel_review_result\|DESCRIPTION_CUES\|descriptionCues' clients/full_v1/ tests/full_v1_interaction/ tests/full_v1_browser/ services/onboarding/` 僅命中負向拒收測試 `tests/full_v1_interaction/interaction.test.mjs:1549`（驗證拒收 `['importSource', 'retry']`）與後端既有 `services/onboarding/verticals.py:430,451,469`（`_DESCRIPTION_CUES`）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `fc6e0a75` 重現 → 新基準 `15658224` 結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `53017393835` `validate` 23 項商家回歸失敗（`test_merchant_connection` 9、`test_merchant_rules` 9、`test_merchant_settings` 5） | 併入 `origin/dev@2691206b`（`#654` `DEV-FIX-9EDC5C2523458903` 統一受管商家測試登入到期與資料庫時鐘，`tests/full_v1/application/test_http_entrypoint.py` 等）；無本卡產品碼修改 | `fc6e0a75` hosted `validate` `23 failed, 10109 passed` → 本機合併 `2691206b` 後全數通過（含該 23 案與相關選店、題庫接線、復原、語音回歸） | `/tmp/venv/bin/python -m pytest -q tests/full_v1/application/test_merchant_connection.py tests/full_v1/application/test_merchant_rules.py tests/full_v1/application/test_merchant_settings.py tests/full_v1/application/test_store_selection.py tests/full_v1/application/test_onboarding_question_bank_wiring.py tests/full_v1/application/test_recovery_operations.py tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py`：**233 passed, 17 warnings**（退出碼 0，6.59s；`867d35bb` 歷史基線對照失敗維持預期，受測 `15658224` `thread_workbench_dom` 89/89、`thread_timeline` 31/31 全過） | 完整非 DB `make test` 與 PG 16／三瀏覽器 Playwright 本機未跑（待交審後 `validate-fast` 與核准後 `ci-full`） |
| 正式受管導入、多業態、責任關係、拒絕與重送查回（驗收 1–4） | 既有 `clients/full_v1/{onboarding,forms,application,interaction,thread-workbench}.mjs`、`services/onboarding/service.py`（未改動） | 合併後重驗全數通過，與先前 `43d1c350`／`fc6e0a75` 基準一致（無回歸） | `/tmp/venv/bin/python -m pytest -q tests/full_v1/onboarding/ tests/full_v1_interaction/test_node_tap.py tests/full_v1_interaction/test_client.py`：**223 passed, 59 warnings**（退出碼 0，14.85s；`interaction` **91/91**、`thread_timeline` **31/31**、`thread_workbench_dom` **89/89**、`workbench_decisions` **222/222**） | 本機 **NOT RUN（VM 限制）**：隔離 PG 16 與三瀏覽器 Playwright |
| 前端回歸、語法、模擬舊入口清理、倉庫與機密檢查（驗收 5–6） | `clients/full_v1/*`、`tests/full_v1_interaction/*`、`tests/full_v1_browser/*`、`docs/ux/unified-conversation/interaction-evidence.md` | 全部通過；`api.spec.mjs` 頂層 `test(` 維持 **32**；無殘留模擬舊入口或失效引用 | `node tests/workbench_frontend_test.cjs`（**11/11**）、`node --check` 13 檔、`py_compile` 5 檔、`python3 scripts/validate_repository.py`（12 原檔、1746 連結、5 JS）、`python3 scripts/check_secret_hygiene.py`、`git diff --check origin/dev`：全數退出碼 0 | 推送後新 SHA 的 hosted `validate-fast` 待驗證；核准後 hosted `ci-full`（含 PG 16 與三瀏覽器 Playwright）待執行 |

#### 略過／本機未跑／外部條件項目

- **本機略過／NOT RUN（VM 限制）**：隔離 PostgreSQL 16（`db-migration-lifecycle`、`db-repository-tests`）與三瀏覽器 Playwright（`workbench-browser`、`workbench-api-browser`）未在本機執行，不得沿用 `fc6e0a75` 的舊綠燈，須待新候選經 Claude 重新獨審核准後由 hosted `ci-full` 重新實跑。
- **另卡與外部條件**：來源核准、撤回、重新索引及自動題庫增量量測保留 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`；實體手機及具名設計審查尚缺外部收據。

## FV1-UI-MERCHANT-DEV-6 商家工作台設定、渠道連線與持續授權接線

基線：`origin/dev` `2a252b73`（含 `#639` 據點三組受管 HTTP 與交易契約、`#638` 移除模擬審核入口、`#630` 瀏覽器鎖順序修復、`#612` 旅客單一入口、`#603` 工作台內容、`#598` 單一工作台、`#539` 同源隔離登入、`#523` 重繪與原鍵查核）。
母卡與接回位置：母卡 `FV1-UI-MERCHANT` 保留導入、來源、銷售履約收款關聯與舊訂單整體驗收；本卡只承接預設商家工作台的三組（`settings`、`connection`、`rules`）正式讀寫接線、拒絕與瀏覽器／隔離 PostgreSQL 驗證腳本，接回位置為 `clients/full_v1/{merchant,forms,application,interaction,thread-workbench}.mjs`、`tests/full_v1_interaction/*` 與 `tests/full_v1_browser/{api_server.py,api.spec.mjs}`。
原作者歸屬：自 `codex/fv1-ui-merchant-622-integration-draft`（`99eaa3f2866125b5847c86596a2451d9739a9b25`）與 `.artifacts/project-audit-20261227/changes.json` 的 `merchant_622` 僅移植三組尚缺增量，保留原作者 `Codex <codex@localhost>` 與先前貢獻者 `ajoe734 <169176954+ajoe734@users.noreply.github.com>` 之 `Co-authored-by`／`Original-Commits`／`Original-LLM-Agent` 資訊。

### 排除範圍與歷史回歸核對

- **未引入／由其他卡處理**：未新增或匯入 `onboarding.mjs`、`operations.mjs`、題庫流程、`metrics`/`support`/`onboarding` 據點視圖、`AgencyScenario` 或詢價／訂位／退款按鈕；未修改 `services/*`、`tests/full_v1_interaction/workbench_decisions.test.mjs` 與 `tests/full_v1_browser/server.mjs`。
- **歷史回歸保留確認**：
  - `#523`：重繪後欄位重設（`#member-role-*`、`#notice-*`、`#rule-confirmed`）與原鍵查核保留。
  - `#539`：同源隔離登入與 `X-Store-Snapshot` 檢查保留。
  - `#598`：單一工作台入口與 `thread_workbench_dom` **89/89**（對齊固定基線 `867d35bb`）保留。
  - `#603`、`#612`：內容檢視與旅客單一入口、`workbench_decisions` **208/208** 保留。
  - `#630`：`tests/full_v1_browser/api_server.py` `Scenario.__init__` 先釋放 `pg_advisory_lock(61)` 再進入 `organization_admin` 的順序完整保留。
  - `#638`：`tests/full_v1_interaction/test_client.py` `_work_readbacks` 續用 `channel.advance_review(...)`，全倉掃描無 `simulate_channel_review_result`。
  - `#639`：三組 HTTP 契約、F1 改綁後綁定證據查核與 F2 `overlapping_rules` 敏感欄位過濾對齊完成。

### UI／旅程、正式 HTTP 路徑與鍵盤／窄屏操作

- **UI／旅程**：`UI-19`～`UI-21`、`J-16`（沿用預設 `application(fetchSession)`、`Interaction`、`forms.mjs` 與 `thread-workbench.mjs`，不允許透過注入 `domains` 代替正式請求）。
- **正式 HTTP 路徑**（均經 `X-Store-Snapshot` 核對選店快照；寫入帶 `Idempotency-Key`；`rules.save` 另帶 `X-Approval-Nonce`）：
  - 設定、成員、交接、用途匯出、通知與計費稽核：`GET /v1/settings`、`POST /v1/settings/{permissions,recover,export,notifications}`。
  - 渠道連線、逐操作可用性與改綁查核：`GET /v1/connection`、`POST /v1/connection/{pause,renew}`。
  - 持續授權規則與跨版本重疊段：`GET /v1/rules`、`POST /v1/rules/{preview,save,pause,resume,withdraw}`。
- **桌面鍵盤與窄屏觸控操作**：
  - 桌面鍵盤（`FLOW-01` `test.step`）：以 `Enter`／`Space` 操作三組入口、`permissions`、`export`、通知偏好勾選（`#notice-*`）與儲存（`#notifications-*`）、連線暫停／重查／恢復、規則預覽／確認（`#rule-confirmed`）／核准／暫停／恢復／撤回、切店（`#store-choice` → `#switch-store-btn`）與登出清理。
  - 窄屏觸控（`TOUCH-FLOW` `test.step`，320px）：掛載 `watchTouch` 確認單指受信任事件落在對應按鈕 `id`，每頁核對 `document.documentElement.scrollWidth <= window.innerWidth`。

### 刪改清單

- **新增** `clients/full_v1/merchant.mjs`（398 行）：移植 `memberSettings`、`channelConnections`、`rulesView`、`MEMBER_ROLE`、`STORE_CONFIRM`、`renderMembers`、`renderConnections`、`renderRules`；新增 `overlappingRules(rows)` 嚴格白名單驗證 `#639` F2 `overlapping_rules`（拒收 `root_business_key`/`approval_id`/`authorization_id`/未知鍵與重複 `(rule, revision, policy_version)`），並於 `renderRules` 預覽區顯示 `#rule-overlapping`；為通知偏好按鈕補上固定 `id="notifications-${row.version}"` 供觸控與無障礙事件核對；**PR #640 F3 修正**：`rulesView` 允許 `status` 為 `ACTIVE` 或 `CONFLICT` 且具 `approval_id`、`remaining > 0` 的規則保留 `pause`（`resume` 條件不變）。
- **修改** `clients/full_v1/forms.mjs`：更新 `groups.{settings,connection,rules}` 為現行 `#639` 動作集合，移除已淘汰動作 `connection.{connect,inspect,reconcile}`、`settings.{correct,erase,notify,dispute}`；匯出 `fields`、`canExportSource`、`activeMember`、`reviewable`、`storeChange`、`storeChangeAllowed`，並補齊 `settings.notifications`、`settings.permissions` 與 `connection` 參數驗證。
- **修改** `clients/full_v1/application.mjs`：匯出 `availableView(context, group)`；在 `domainFor` 阻擋注入覆寫 `settings`/`connection`/`rules`；`read()` 與 `command()` 接回三組正式 HTTP、權限、快照、`X-Approval-Nonce` 與 `overlappingRules` 回應核對。
- **修改** `clients/full_v1/interaction.mjs`：`resend()`、`#load()`、`submit()` 支援 `storeChange`、`rules.preview` 收據核對（設定 `#approval` 與 `overlapping_rules`）及 `UNKNOWN` 結果查回／失效版本阻擋重送。
- **修改** `clients/full_v1/thread-workbench.mjs`：新增 `STORE_VIEWS`、`STORE_WRITES`、`renderStore`、`refreshStore`、`submitStore` 與 `storeReceipt` 生命週期（切店、換 token、`SIGNED_OUT`/`DENIED`/`EXPIRED` 立即清除），並於 `render()` 重繪後重設 `#member-role-*`、`#notice-*`、`#rule-confirmed`。
- **測試與門檻相容**：
  - `tests/full_v1_interaction/interaction.test.mjs`：**55 → 88 案**（`J-16` 移出注入路徑並新增 33 案涵蓋注入免疫、淘汰動作拒收、`available_views`／唯讀／角色門檻、成員到期交接與遺失回應、連線逐操作可用性／改綁阻擋、規則重疊段／敏感欄位／重複鍵／短期限／排程撤回、F3 `CONFLICT` 已核准規則暫停與無批准／零剩餘拒絕、來源匯出／費用明細、通知偏好與 A→B→A `X-Store-Snapshot`）。
  - `tests/full_v1_interaction/node_tap.py`：`CASES["interaction"]` 由 `55` 更新為 `88`（`thread_timeline: 31`、`thread_workbench_dom: 89`、`workbench_decisions: 208` 維持不變）。
  - `tests/full_v1_interaction/application.mjs` 與 `tests/full_v1_interaction/test_client.py`：新增 8 個測試函式（含 F3 `test_merchant_rules_conflict_pause_restores_sibling_rule_round_trip` 與 `exerciseRulesConflict`）經 Python→Node 正式 WSGI 驗證三組控制、改綁、重疊規則、衝突暫停復原、切店與等待期間撤權。
  - `tests/full_v1_browser/api_server.py`：新增 `MerchantControlsScenario(Scenario)`（保留 `#630` 鎖順序，為 3 個登入 token 各開獨立連線並於 `close()` 關閉），註冊 `merchant` 情境及 `rebind_connection`/`restore_connection_binding` 指令；**PR #640 F1 修正**：規則提案綁定獨立建立的 `rule_case`/`rule_work`/`rule_quote`/`rule_order`（`AI_AGENT`、`owner_revision=0`），不受 `north["case"]` 接手與降權交接影響；`restore_connection_binding` 的 `checked_at` 減 1 秒確保嚴格小於後續請求的 `statement_timestamp()`；**PR #640 F2 修正**：`facts()` 的 `scope_event` 查詢改為 `SELECT action, subject::text`。
  - `tests/full_v1_browser/api.spec.mjs`：頂層 `test(` 維持 **32 筆**；`open` fixture 處理 `facts.merchant_controls`、`SRC-01` 加入 `merchant.mjs` SHA-256 核對、新增 `merchantControls` 並以 `test.step` 掛入 `FLOW-01`（鍵盤）與 `TOUCH-FLOW`（320px 觸控）。
  - `tests/full_v1_browser/workbench.spec.mjs`（原 `write_scopes` 外 1 行 CI 修正）：`SRC-01` 模組清單補入 `'merchant.mjs'`（與 `api.spec.mjs:655` 完全對齊），修復 `6c0297a8` `workbench-browser` 唯一失敗項；已核對平行任務（`FV1-UI-OPERATIONS-DEV-8`、`FV1-RAG-ANSWER-QUALITY`）零檔案重疊。

### §0.7 缺陷重現與驗證對照表

| 項目／驗收 | 檔案位置 | 舊版重現 → 修正版結果 | 本機驗證命令與結果 | 未驗項／限制 |
| --- | --- | --- | --- | --- |
| 預設工作台三組入口零請求（驗收 1） | `clients/full_v1/{application,forms,merchant,interaction,thread-workbench}.mjs` | 基線 `2a252b73` 以具 `workbench:read`＋`workbench:write` 之 `MERCHANT_USER` 呼叫預設 `application(fetchSession).read`：`rules`/`settings`/`connection` 全數拋 `CAPABILITY_UNAVAILABLE` 且請求數 **0** → 修正後：假 `domains` 被忽略、無 `available_views` 仍拋 `CAPABILITY_UNAVAILABLE` 且 **0 請求**、具 `available_views` 則發出正式 `GET /v1/{rules,settings,connection}` | Default-entry Node probe：**退出碼 0**（`default-entry probe OK`）；`node --check` 8 檔：**退出碼 0** | 外部真實部署與正式供應商未驗 |
| 設定、連線與持續授權契約＋重疊段／改綁／撤權（驗收 2～4） | `clients/full_v1/merchant.mjs`、`tests/full_v1_interaction/{interaction.test.mjs,application.mjs,test_client.py,node_tap.py}` | 補齊 `overlappingRules()` 敏感欄位與重複鍵拒收、改綁未補證據禁恢復、A→B→A 切店快照隔離與撤權重查清空；F3 另補衝突暫停與無批准／零剩餘拒絕案例 | `/tmp/venv/bin/python -m pytest -q tests/full_v1_interaction/test_node_tap.py tests/full_v1_interaction/test_client.py tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py`：**104 passed, 59 warnings**（退出碼 0；含 `interaction` 88/88、`thread_timeline` 31/31、`thread_workbench_dom` 89/89、`workbench_decisions` 208/208）；商家與選店應用單元測試 4 檔：**144 passed, 17 warnings**（退出碼 0） | 模擬 SQL／記憶體 WSGI，非真實 PG 實跑 |
| 瀏覽器與隔離 PG 情境腳本（驗收 4～5） | `tests/full_v1_browser/{api_server.py,api.spec.mjs}`、`clients/full_v1/merchant.mjs` | 新增 `MerchantControlsScenario` 與 `FLOW-01`/`TOUCH-FLOW` 商家三組 `test.step`、`SRC-01` 加入 `merchant.mjs`、`notifications-*` 補固定 `id` | `py_compile`、`node --check`（9 檔含 `api.spec.mjs`）、`wc -c clients/full_v1/merchant.mjs`（30902 bytes）、`grep -c "^test("` = **32**：全數**退出碼 0** | **VM 禁止 PG／Playwright／Docker**：真實 PG（`db-repository-tests`）與三瀏覽器 Playwright（`workbench-api-browser`／`workbench-browser`）**本機 NOT RUN**，待異家獨審核准後由 hosted `ci-full` 實跑 |
| **F1（PR #640 `04806a03` 退修【阻擋】）** 規則案件共用 `north["case"]`，`owner_revision` 因 `take_over` 與降權交接推進導致 `CHANGED`／`409` | `tests/full_v1_browser/api_server.py`（`MerchantControlsScenario.build` 改建獨立 `rule_case`/`rule_work`/`rule_quote`/`rule_order`，`AI_AGENT`、`owner_revision=0`；未改 `services/application/rules.py`；`restore_connection_binding` 另減 1 秒防時鐘競態） | 舊版 `04806a03` 探針（正式 WSGI）：`owner=0` → `PENDING` / `['preview','withdraw']` / `200`；`owner=1` → `CHANGED` / `[]` / `409`；`owner=3` → `CHANGED` / `[]` / `409` → 修正版：`build` 改綁獨立 `rule_work`/`rule_order`，`north["work"]` 與 `north["case"]` 仍留供 `settings` 降權交接測試 | 本機 Python F1 probe（原始碼斷言＋正式 WSGI `owner=0,1,3` 行為確認）：**退出碼 0** | VM 禁止 PG／Playwright，`MerchantControlsScenario` 端到端實跑待核准後 `ci-full` |
| **F2（PR #640 `04806a03` 退修【阻擋】）** `MerchantControlsScenario.facts` 未將 `scope_event.subject`（uuid）轉文字，`json.dumps` 拋 `TypeError` | `tests/full_v1_browser/api_server.py`（`facts()` 改 `SELECT action, subject::text FROM scope_event`） | 舊版 `04806a03` 探針：`json.dumps({"result": {"scope_events": [["MEMBER", UUID(...)]]}})` 拋 **`TypeError: Object of type UUID is not JSON serializable`** → 修正版：以擬真欄位型別執行 `MerchantControlsScenario.facts` 後 `json.dumps` 成功（`F2_PROBE json.dumps OK len=814`） | 本機 Python F2 probe（SQL 靜態斷言＋mock `psycopg.connect`/`tenant_tables` 執行 `facts()` 與 `json.dumps`）：**退出碼 0** | 真實 PG 回傳型別待核准後 `ci-full` 實跑核對 |
| **F3（PR #640 `04806a03` 退修【契約缺口】）** `rulesView` 濾掉 `CONFLICT` 已核准規則的 `pause`，只剩不可恢復的 `withdraw` | `clients/full_v1/merchant.mjs`（`rulesView`：`['ACTIVE', 'CONFLICT'].includes(row.status)` 且 `remaining > 0`、`text(row.approval_id)`；`resume` 條件不變）、`tests/full_v1_interaction/{interaction.test.mjs,node_tap.py,application.mjs,test_client.py}` | 舊版 `04806a03` 探針（正式 `AuthorizationService` 兩筆並存批准）：伺服器回 `[('CONFLICT', ['pause', 'withdraw'], True, 2), ...]`，舊版 `rulesView` 回 **`[["CONFLICT",["withdraw"]],["CONFLICT",["withdraw"]]]`** → 修正版：`rulesView` 回 **`[["CONFLICT",["pause","withdraw"]],["CONFLICT",["pause","withdraw"]]]`**；暫停其中一筆後，該筆變 `PAUSED`（`['withdraw']`、`control_sequence=1`）、另一筆恢復 `ACTIVE`（`['pause','withdraw']`）；再暫停第二筆後兩筆皆為 `PAUSED`（`['resume','withdraw']`） | 本機 Python→Node F3 probe：**退出碼 0**；`interaction.test.mjs` **88/88**、`test_merchant_rules_conflict_pause_restores_sibling_rule_round_trip` 通過（併入 **104 passed**，退出碼 0） | 隔離 PG 兩筆並存衝突實跑未執行（本機為記憶體 WSGI／正式 `AuthorizationService`） |
| **CI-1（PR #640 `6c0297a8` hosted `ci-full` `workbench-browser` 失敗）** `SRC-01` 模組清單缺 `'merchant.mjs'` | `tests/full_v1_browser/workbench.spec.mjs`（第 266–267 行 `toEqual` 補入 `'merchant.mjs'`，對齊 `api.spec.mjs:655`；原 `write_scopes` 外 1 行修正，與進行中任務 `FV1-UI-OPERATIONS-DEV-8`、`FV1-RAG-ANSWER-QUALITY` 零重疊） | 舊版 `6c0297a8`（合併檢出 `0c9b982bf56e0dae49d8dd534aa9c071275396c9`）：`workbench-api-browser`（`52828049085`/`163530373712`）**SUCCESS**（三瀏覽器桌面 27/27＋觸控 7/7 共 **102/102**，PG 16 `FLOW-01`／`TOUCH-FLOW` 核對 `成員 3、發布 [[true,null,3]]、核准 1、規則控制 2、通知同意事件 4`，`SRC-01` 核對 `merchant.mjs` SHA-256 `35dd0ee2937274a32742d0af5091e4e183c7177829953fccdd002c637a03f8f5`）；`db-migration-lifecycle`（`52828049055`/`163530373502`）**SUCCESS**；`workbench-browser`（`52828049085`/`163530374233`）**FAILURE**（60/63 通過，僅三瀏覽器 `SRC-01` 因 `+ "merchant.mjs"` 失敗，並連帶使 step 6 負向閘門 `--grep SRC-01` 失敗）；檢視當時 `validate`（`52828049055`/`163530374127`）與 `db-repository-tests`（`52828049055`/`163530374053`）仍為 `in_progress` → 修正版：對齊 `clients/full_v1/` 實際 6 檔與 `api.spec.mjs:655` | 本機 `node --check`（退出碼 0）、Node `SRC-01` 模組清單一致性探針（退出碼 0，`['application.mjs', 'forms.mjs', 'interaction.mjs', 'merchant.mjs', 'thread-workbench.html', 'thread-workbench.mjs']`）、`test_node_tap.py` + `test_client.py`（**100 passed, 59 warnings**，退出碼 0；`interaction` 88/88、`thread_timeline` 31/31、`thread_workbench_dom` 89/89、`workbench_decisions` 208/208）、`validate_repository.py`（12 原檔、1737 連結、5 JS）、`check_secret_hygiene.py`、`git diff --check origin/dev`（均退出碼 0） | 新 SHA 的完整 `ci-full`（含三瀏覽器 Playwright 與隔離 PG 16）待重新獨審核准後觸發實跑；VM 限制不執行 Playwright／Docker／PG |
| 淘汰舊路徑、範圍與機密檢查（驗收 6） | 全異動範圍（13 檔：12 檔位於原 `write_scopes`，另 1 檔 `tests/full_v1_browser/workbench.spec.mjs` 僅作 1 行 `SRC-01` CI 修正並已核對零平行任務衝突） | 確認三組舊動作、`simulate_channel_review_result`、`onboarding.mjs`、`operations.mjs` 均無殘留（`forms.mjs` 僅保留 `travelerWork.correct`） | `python3 scripts/validate_repository.py`（12 原檔、1737 連結、5 JS）、`python3 scripts/check_secret_hygiene.py`、`git diff --check origin/dev`：全數**退出碼 0** | 完整 `ci-full` 待核准後觸發；實體手機／桌面裝置與真實外部交易未驗 |

## FV1-UI-TRAVELER 旅客單一入口與雙角色接續

基線：`origin/dev` `a1fc3386`（含 `#564` `80612611`、`#598` `FV1-UI-WORKSPACE`、`#603` `FV1-UI-THREAD-CONTENT`、`#604` `6454fb71`）。
接回原作者 Codex（ajoe734）本機草案 `80612611..d2a406af` 與 `80de6b6f` 中屬於 `FV1-UI-TRAVELER` 的有效增量並保留原 `Co-authored-by` 作者歸屬；
保留 `#603` 工作台內容，未重套已合併之 `3c7b5352`（`#598`）、`02768d05`（與 `14335c55` 同內容）、`db/repository/remedy_repository.py`（`#564`）及 `services/agency/service.py`（`#604`），
亦未引入未合併之 `FV1-UI-MERCHANT`／`onboarding`／`operations` 檔案。PR `#607`（`claude2/fv1-ui-traveler-dev-4`）目前仍為 `OPEN` 未合併，未重套其修改，待合併後再同步重驗履約及後到通知。

### UI／旅程、正式 HTTP 路徑與鍵盤／觸控操作

- **UI／旅程**：`UI-06`～`UI-09`、`J-02`～`J-10`、`J-15`（沿用原工作台 `clients/full_v1/thread-workbench.mjs`、`application.mjs`、`forms.mjs`、`interaction.mjs` 與既有授權模型，未新增平行入口或第二套狀態機）。
- **正式 HTTP 路徑**：
  - 旅客驗身（未連結不可讀單）：`POST /v1/traveler/verify`（`{challenge_id, code}`，經 `identity_challenge_state` 重驗；未過驗不回傳 `work_id` 或訂單）。
  - 本人行程與聯絡：`GET /v1/traveler/works/{work_id}`、`POST /v1/traveler/works/{work_id}/human`（含 `expected_epoch`、`Idempotency-Key`）。
  - 旅客受管對話互動：`POST /v1/traveler/works/{work_id}/{ask,correct,attach,resume}`（UUID `Idempotency-Key`，拒絕 `\x00` 控制字元回 `400`，沿既有 `receive_inbound_message`、`project_inbound_event`、`retain_content` 寫入同案同會話，衝突隔離回 `409`）與 `GET`/`HEAD /v1/traveler/works/{work_id}/events/{event_id}/text`（`TRAVELER_SELF_REVIEW` 授權與商家 `CASE_REVIEW` 隔離，`private, no-store`）。受管補件 `attach` 僅接受 `{attachment_id, purpose, note}`，由受管來源解析為本人同案且 `usage="ACTIVE"` 之 `VerifiedTextAttachment`，伺服器決定 `payload_hash`、`media_kind` 與可見性並寫入 `EvidenceLink` 1.1（`BOOKING_DOCUMENT`、`COMPLAINT_EVIDENCE` 僅限 `internal`／`restricted`）。
  - 訂位報價同意與安全付款交接／返回：`POST /v1/bookings/{work_id}/{challenge,confirm,payment-handoff,payment-return}`（`confirm` 帶 `X-Approval-Nonce` 與 `Idempotency-Key`；交接僅回受管 `link_ref` 並剝離 query/fragment）。
  - 原路退款同意：`POST /v1/refunds/{preview_id}/{challenge,confirm}`（與 `aftercare.exception_approval` 共用批准核對，僅接受同項目、同政策、未撤回且未逾期之批准）。
  - 客訴跟催／結案／重開：`POST /v1/journeys/{work_id}/complain`（旅客 `REOPEN`；商家 `FOLLOW_UP`／`RESOLVE`，補償完成不自動結案）。
  - 商家端接續：`GET /v1/workbench/works/{work_id}/status`、`GET /v1/decisions`。
- **桌面鍵盤與窄屏觸控操作**：旅客以 `Enter`/`Tab` 或 320px 觸控輸入工作編號進入本人行程，依授權呈現聯絡媒介、報價／組合分項（金額、幣別與量尺、差額、前版比較、保留期限、銜接與取消影響）、原訂單／售後異動／原路退款／通知送達狀態、客訴與重開表單；須勾選 `#consent-confirmed` 才能同意報價或退款。`#save-traveler-btn` 只下載可見 `#traveler-result` 文字副本並於 `clearContent()` 釋放 Blob URL。

### 刪改清單

- **補齊旅客對話互動與驗身（F5 方案 A）**（`services/application/{traveler,http,threads}.py`、`clients/full_v1/{forms,application,interaction,thread-workbench}.mjs`）：在 `groups.workspace` 新增 `verify`，在 `groups.travelerWork` 補齊 `ask`、`correct`、`attach`、`resume`（維持 `groups.traveler` 僅 `accept`／`payment-handoff`／`payment-return`，保留 `interaction.test.mjs` 負向拒收假選項測試）。所有旅客訊息走既有 `ConversationThread`、`receive_inbound_message`、`project_inbound_event`、`content_access` 與 `identity_challenge_state`，不另建第二套收件或對話狀態；對話表單置於 `#traveler-result` 之外，避免 `#save-traveler-btn` 下載副本帶出輸入草稿或補件資料。
- **防禦覆寫**（`clients/full_v1/application.mjs`）：加入 `domainFor` 阻擋外部注入 mock 覆寫 `traveler`／`travelerWork`；`interaction.test.mjs` 新增負向回歸拒收 `ask`、`correct`、`attach`、`human`、`resume`。
- **接回客訴授權資源檢查**（`db/repository/full_v1/thread_scope.py`）：逐檔比對 Codex 草稿 `80de6b6f` 後，確認 `test_complaint_grants.py` 與 `test_traveler_work_pg.py` 已一致，僅接回 `thread_scope.py` 尚缺之 `_COMPLAINT_PURPOSES` 與 `issue_grant` 同租戶同案 `complaint` 核對差異（未知客訴用途不再回退至 `Case`、`Order` 或 `Work`），保留原作者 `ajoe734`。
- **隔離範圍與跨卡排除**：未修改 `tests/db/full_v1_execution/_helpers.py`（改於 `tests/full_v1_browser/api_server.py` 內聯 `_organization_admin` 使用 `pg_advisory_lock(61)`），未引入 `merchant.mjs`／`onboarding.mjs`／`operations.mjs`；保留 `#603` 工作台內容，未重套尚為 `OPEN` 的 `#607` 修改。
- **瀏覽器門檻相容**：`tests/full_v1_browser/api.spec.mjs` 將雙角色流程 `travelerBooking(...)` 以 `test.step` 納入既有 `FLOW-01` 與 `TOUCH-FLOW`，頂層 `test(...)` ID 維持 32 項不變。因 `FV1-UI-MERCHANT` 詢價／下訂／退款按鈕不在本卡，`JourneyScenario` 改以正式 WSGI 端點建立訂位與退款試算後交由雙角色瀏覽器接續核對。

### §0.7 缺陷重現與驗證對照表

| 項目／Finding | 檔案位置 | 舊版重現 → 修正版結果 | 本機驗證命令與結果 | 未驗項／限制 |
| --- | --- | --- | --- | --- |
| **F13（PR #612 `f92f9cf7` hosted `ci-full` 失敗修復）** `contact.sessions` 隨機 UUID 順序、`FLOW-01` 桌面對話寫入未等待、`test_managed_refund_http.py` 缺原付款對應、`DynamicSessions` 未繼承 `StaticSessionResolver` | `services/application/traveler.py`（新增 `_SESSION_ORDER` 與 `TravelerWork._project_sessions`，統一用於 `_traveler_timeline` 與 `_contact` 兩處）、`tests/full_v1/application/test_traveler_conversation.py`（更新原斷言並新增 `test_contact_sessions_ordering_is_deterministic_across_uuid_orders` 4 案）、`tests/full_v1_browser/api.spec.mjs`（`travelerBooking` 的 `ask`/`correct`/`attach`/`resume` 逐筆補 `expect.poll` 與事件可見等待）、`tests/db/full_v1_application/test_managed_refund_http.py`（`_setup_two_refund_cases` 補齊 `order_record` 四項原付款對應欄）、`tests/db/full_v1_application/test_traveler_work_pg.py`（`DynamicSessions` 改繼承 `StaticSessionResolver`；補 `assert raw_text.fetchall() == []`） | `f92f9cf7` hosted `ci-full`：`validate`（`52528529288`/`162515693356`）SUCCESS、`db-migration-lifecycle`（`52528529288`/`162515693583`）SUCCESS；`db-repository-tests`（`52528529288`/`162515693083`）1,762 passed / 5 failed（`test_managed_refund_http.py`×4 回 `403`、`test_traveler_work_pg.py`×1 拋 `ValueError: 隔離組裝需要合成登入與測試依賴`）；`workbench-api-browser`（`52528529287`/`162515693244`）96 passed / 6 failed（`TOUCH-FLOW`×3 `api.spec.mjs:437` 順序顛倒、`FLOW-01`×3 `api.spec.mjs:453` `attach` 漏送）；`workbench-browser`（`52528529287`/`162515692694`）執行中未完成（`workbench.spec.mjs` 未修改）。修正後：舊版 `f92f9cf7` 跑新 `sessions_ordering` 測試 3 failed/1 passed（`web_first-True` 斷言失敗、`with_events=False` 缺 `_project_sessions`），新版 4/4 全過且 `DynamicSessions` 通過 `create_application(..., environment="MOCK")` 檢查 | 窄範圍 4 檔 **86 passed**（退出碼 0）；非 DB 回歸 **1767 passed, 0 failed, 85 warnings**（含 Node TAP `interaction` 55、`thread_timeline` 31、`thread_workbench_dom` 89、`workbench_decisions` 208，退出碼 0）；DB 收集 **506 tests**；`py_compile`、`node --check`、`test_count=32`、`validate_repository.py`（12 原檔、1699 連結、5 JS）、`check_secret_hygiene.py`、`git diff --check` 全數退出碼 0 | VM 禁止 PG／Playwright／Docker；本輪 5 項 PG 與 6 項三瀏覽器 Playwright 修正待新 SHA 獨審後由 hosted `ci-full` 實跑確認 |
| **F12（PR #612 `a2fcdc11` 退修【P1】）** `establish_verified_link` 對 append-only `session_grant` 加 `FOR SHARE OF g`，`app_role` 無 UPDATE 權限導致驗身必失敗 | `services/application/traveler.py`（刪除 `FOR SHARE OF g` 並註明同挑戰由 `pg_advisory_xact_lock` 序列化、撤銷競態由 `PostgresIdentityLinkReader` 把關；未對 `app_role` 補 UPDATE 或新增 migration）、`tests/full_v1/application/test_traveler_conversation.py`（新增 `_assert_no_append_only_row_lock` 守衛、補齊 `test_establish_verified_link_first_create_and_wsgi_verify_forbid_append_only_row_locks` 涵蓋首次建立與同挑戰重送之直接呼叫及正式 WSGI 路徑） | 舊版 `a2fcdc11` 依 `0015_conversation_thread.up.sql` 權限模擬（`session_grant`／`identity_link` 僅 `SELECT, INSERT`）：`test_traveler_conversation.py -k establish_verified_link` **2 failed**（退出碼 1），重送與首次建立／WSGI 兩案皆於 `traveler.py:95` 命中 `FOR SHARE OF g` 拋 `InsufficientPrivilege`（守衛正則依出現順序先比對到同句 `EXISTS` 的 `identity_link`） → 修正版移除 `FOR SHARE OF g` 後：兩案 **2 passed**（首次建立與同挑戰重送均回 `200 VERIFIED`，重送未重複寫入連結或授權） | 修前 `/tmp/venv/bin/python -m pytest tests/full_v1/application/test_traveler_conversation.py -k establish_verified_link -v` 退出碼 1（2 failed）；修後同命令退出碼 0（2 passed）；窄範圍 4 檔 **82 passed**（退出碼 0）；非 DB 回歸 **1763 passed, 0 failed, 85 warnings**（退出碼 0） | VM 禁止 PG／Playwright／Docker，本機測試為依 `0015` DDL 模擬權限守衛，真實 PG（`test_traveler_work_pg.py`）與三瀏覽器 Playwright（`api.spec.mjs`）待核准後由 hosted `ci-full` 實跑 |
| **F9（PR #612 `83c98abb` 退修【P1】）** 雙角色瀏覽器 `page.evaluate` 取 `Response.status`、補觸控監聽與連點保護 | `tests/full_v1_browser/api.spec.mjs`（`travelerBooking` 兩處 `page.evaluate(async w => (await fetch(...)).status, host.booking)`、旅客登入前補 `if (touch) await watchTouch(page)`）、`clients/full_v1/thread-workbench.mjs`（`SUBMITTING` 連點守衛納入 `verify` 與 `!actions.includes('verify')`） | 舊版 `83c98abb` Node 核對：`Object.keys(new Response('{}',{status:403}))` 為 `[]`、`typeof r.toJSON` 為 `undefined`（`r.status` 為 `403`），故 `(await page.evaluate(...)).status` 必為 `undefined` 使 `FLOW-01`/`TOUCH-FLOW` 三瀏覽器全數停在第一步 → 修正版於頁面內取出 `.status`；另補齊 `TOUCH-FLOW` 旅客頁 `watchTouch(page)` 並於 `SUBMITTING` 期間阻擋連點 `verify-traveler-btn` | Node 探針退出碼 0；`node --check tests/full_v1_browser/api.spec.mjs` 退出碼 0；`grep -c "^test("` 維持 **32**；連點保護已由 `workbench_decisions` 208/208 驗證 | VM 禁止 Playwright／Docker／dev server，三瀏覽器實跑列為 **NOT RUN**，待核准後由 hosted `ci-full` 實跑 |
| **F10（PR #612 `83c98abb` 退修【P1】；`a2fcdc11` 曾受 F12 回歸影響）** 驗身寫入後核對未過仍提交交易 | `services/application/traveler.py`（新增 `_VerifyRejected`；`verify_identity` 於 `verifier` 回 `VERIFIED` 後之所有失敗路徑改以例外離開 `short_tx` 強制回滾，再捕捉回覆 `FAILED`/`MISMATCH`/`EXPIRED`；`verifier` 自行回覆非 `VERIFIED` 仍正常提交以保留錯碼計數；F12 已移除 `establish_verified_link` 的 `FOR SHARE OF g`）、`tests/full_v1_browser/api_server.py`、`tests/full_v1/application/test_traveler_conversation.py`、`tests/db/full_v1_application/test_traveler_work_pg.py`、`specs/full_v1/application/README.md` | 舊版 `83c98abb` 正式 `TravelerWork.verify_identity` 探針：寫入連結與授權後讀回失敗 → 回 `{'status': 'FAILED', ...}`，交易紀錄 **`['BEGIN', 'WRITE_LINK_AND_GRANT', 'COMMIT']`** → `a2fcdc11` 修正回滾但引入 F12（`FOR SHARE OF g`）會使 `establish_verified_link` 權限失敗（500） → F12 修正後：讀回失敗與主體不符維持 **`['BEGIN', 'WRITE_LINK_AND_GRANT', 'ROLLBACK']`**（回覆 `200 FAILED`/`MISMATCH`），錯碼 `FAILED` 維持 `['BEGIN', 'COMMIT']`，且首次正碼寫入不再觸發 append-only 行鎖 | 修前 probe 退出碼 0；F12 修正後 `test_traveler_conversation.py` **6/6**（含 F10 回滾與 F12 行鎖守衛）、非 DB 回歸 **1763 passed, 0 failed**（退出碼 0） | PG 回歸（讀回失敗／主體不符後 `identity_link`、`session_grant` 筆數不變）僅完成收集，待核准後 hosted `ci-full` 實跑 |
| **F11（PR #612 `83c98abb` 退修【P2】；`a2fcdc11` 曾受 F12 回歸影響）** 驗身已成立但回應中斷（或同挑戰重送）無法接續且可能 `500` | `services/application/traveler.py`（`establish_verified_link` 以 `pg_advisory_xact_lock` 查核既有 `session_grant`，同挑戰有效重送重用既有列不建第二份連結、撤銷／過期／不符回 `FAILED`/`EXPIRED`/`MISMATCH`；`UniqueViolation` 轉 `409 CHALLENGE_ALREADY_USED`；F12 已移除 `FOR SHARE OF g` 改由 advisory lock＋`PostgresIdentityLinkReader` 把關）、`clients/full_v1/interaction.mjs`（新增 `recheckContext()` 保留原 `owner`；`#load` 具 `traveler:work:read` 即解除 `verify` 待查；`submit` 允許同為 `verify` 時清除舊待查）、`clients/full_v1/thread-workbench.mjs`（`recheckTravelerVerify`、`#recheck-verify-btn` 與 `recheck`/`CHALLENGE_ALREADY_USED` 處理）、`tests/full_v1/application/test_traveler_conversation.py`、`tests/full_v1_interaction/{application.mjs,test_client.py,workbench_decisions.test.mjs,node_tap.py}`、`tests/db/full_v1_application/test_traveler_work_pg.py` | 舊版 `83c98abb` 探針（正式前端，驗身已成立但回 500）：`{ linkedOnServer: true, ctxReloadedAfter500: false, hasRecheckBtn: false, hasWorkIdInput: false, pendingAction: 'verify' }` 且無查核入口 → `a2fcdc11` 補重送與前端回復但因 F12（`FOR SHARE OF g`）會使 `app_role` 正向／重送皆噴 `42501` → F12 修正後：正式 WSGI 首次建立與同挑戰重送均回 `200 VERIFIED` 且不重複寫入，結果不明時自動重查 `/v1/context` 或由 `#recheck-verify-btn` 手動恢復 | 修前 probe 退出碼 0；F12 修正後 `test_traveler_verify_interrupted_response_recovers_via_context` 通過、`workbench_decisions` **208/208**、`test_establish_verified_link_replays_existing_grant_and_rejects_misuse` 與 `test_establish_verified_link_first_create_and_wsgi_verify_forbid_append_only_row_locks` 通過（退出碼 0） | 隔離 PG 同挑戰重送與撤銷後重送僅完成收集，待核准後 hosted `ci-full` 實跑 |
| **小項 1～3（PR #612 `83c98abb`）** `canDismissPending` 門檻、附屬授權 `challenge_id` 可追溯性、下載副本反例更新 | `clients/full_v1/interaction.mjs`（`canDismissPending = !hasBody && Array.isArray(view.data?.contact?.events)`）、`services/application/traveler.py`（新增 `derived_grant_challenge_id` 以確定性 UUIDv5 對應附屬用途）、`specs/full_v1/application/README.md`、`tests/full_v1_browser/api.spec.mjs`（`doc-e2e-1` → `護照資料頁`）、`tests/full_v1_interaction/workbench_decisions.test.mjs`、`tests/db/full_v1_application/test_traveler_work_pg.py` | 缺少 `contact`/`events` 仍顯示確認未送達鈕、附屬授權用隨機 `uuid4()` 無法對回原挑戰、副本反例比對已移除 `doc-e2e-1` → 修正版：限實際讀到 `contact.events` 陣列才允許解除；主授權保留原 `challenge_id`、附屬用途採可重算 `uuid5(UUID(challenge_id), ...)` 並載入契約；反例改核對「護照資料頁」 | `workbench_decisions` **208/208**（含小項回歸）、`test_traveler_conversation.py` 5/5、`node --check` 退出碼 0 | PG 核對 `session_grant.challenge_id` 與 Playwright 下載副本待 hosted `ci-full` 實跑 |
| **F6（PR #612 `df64b06e` 退修【P1】）** 受管補件附件、`EvidenceLink` 1.1 與用途／可見性契約 | `services/application/{traveler,threads}.py`（`ManagedTravelerAttachment`、`TravelerWork.attachment_source`、`_valid_managed_attachment`、`attach` 改接 `{attachment_id, purpose, note}`、組裝 `EvidenceLink` 1.1 與 `retain_content(..., attachments=...)`、`contact.attachments` 與非機密 `contact.receipts`）、`clients/full_v1/{forms,application,interaction,thread-workbench}.mjs`（`#traveler-attach-id` 下拉選單、無附件隱藏表單）、`tests/full_v1/application/test_traveler_conversation.py`、`tests/full_v1_interaction/{application.mjs,workbench_decisions.test.mjs}`、`tests/db/full_v1_application/test_traveler_work_pg.py`、`tests/full_v1_browser/{api_server.py,api.spec.mjs}` | 舊版 `df64b06e` 探針：`POST /v1/traveler/works/{work}/attach`（`BOOKING_DOCUMENT`, `reference="no-such-file-999"`）回 **`200 CREATED`** 且 `visibility="traveler_visible"`、`evidence_links=None` → 修正版：非 UUID 回 `400`；查無／他人／他案／他工作／`HISTORICAL_ONLY`／用途不符一律 `403`；未組裝來源不顯示 `attach` 且直呼回 `422`；`INQUIRY_ATTACHMENT` 為 `traveler_visible`、`BOOKING_DOCUMENT` 為 `internal`、`COMPLAINT_EVIDENCE` 為 `restricted`，每筆皆附 `EvidenceLink` 1.1 與 `payload_hash`，通過 `specs.full_v1.shared.validation.validate`；非公開事件不出現在 `contact.events` 且讀正文回 `403`，僅於 `contact.receipts` 提供 `{event_id, occurred_at}` 供中斷查核 | 修前 probe 退出碼 0；修正後 `test_traveler_conversation.py` 3/3、`workbench_decisions` 205/205、`test_client.py` 全過；非 DB 整體回歸 **1759 passed, 0 failed, 85 warnings**（退出碼 0） | 上傳儲存／防毒掃描以受管 mock 目錄模擬（解析與授權走正式路徑）；隔離 PG 與三瀏覽器 Playwright 實跑待核准後 hosted `ci-full` |
| **F7（PR #612 `df64b06e` 退修【P1】）** 驗身真實建立並讀回身分連結／授權，前端依重讀 context 判定訊息 | `services/application/traveler.py`（新增 `establish_verified_link` 呼叫 `append_verified_identity` 與 `thread_scope.issue_grant`；`verify_identity` 強制查詢本人工作與訂單關聯並經 `verified_binding`＋`PostgresIdentityLinkReader` 讀回核對有效 `VERIFIED` 連結、`challenge_id`、`proof_id`、`conversation`、`channel_identity`、`subject` 與 `case_id`）、`clients/full_v1/thread-workbench.mjs`（`verify-traveler` 先 `ui.connect()` 再依 `traveler:work:read` 決定訊息）、`tests/full_v1/application/test_traveler_conversation.py`、`tests/full_v1_interaction/{application.mjs,test_client.py,workbench_decisions.test.mjs}`、`tests/db/full_v1_application/{test_managed_journey,test_traveler_work_pg}.py`、`tests/full_v1_browser/{api_server.py,api.spec.mjs}` | 舊版 `df64b06e` 探針一（WSGI）：連結全撤銷、`verifier` 回 `VERIFIED` → 仍回 **`200 VERIFIED`**＋`work_id`，隨後 `GET=403`、`ASK=403`；探針二（DOM）：重讀 context 無 `traveler:work:read` → 同時顯示 `hasSuccess: true` 與 `hasCannotRead: true` → 修正版：無有效連結／已撤銷／`challenge_id` 不符一律回 `200 FAILED`（無 `work_id`）；DOM 重讀無讀取權限時僅顯示「尚未取得行程讀取權限」；`test_client.py` 移除 dispatch 硬塞 `READ`，PG 與瀏覽器移除 `unverified` 分身，由同一旅客完成驗身前 `403`→錯碼 `403`→正碼建立並讀回連結後 `200`→撤銷後再 `403` | 修前 probe 退出碼 0；修正後 `test_traveler_conversation.py` 3/3、`test_traveler_verify_python_to_node_round_trip` 通過、`workbench_decisions` 205/205（含 F7 Probe 2 回歸） | 真實 OTP 供應商以 mock 模擬（DB 連結與授權走正式 `append_verified_identity`／`issue_grant`／`PostgresIdentityLinkReader`）；隔離 PG 與三瀏覽器 Playwright 實跑待核准後 hosted `ci-full` |
| **F8（PR #612 `df64b06e` 退修【P2】）** 送出中斷後跨登入解除死鎖，且不連帶封鎖要求真人 | `clients/full_v1/interaction.mjs`（`mayRecheck` 放行訊息待查時之 `human`；`#load` 查無原事件且無原文時設 `canDismissPending=true`）、`clients/full_v1/thread-workbench.mjs`（顯示未確認提示與 `#dismiss-traveler-pending-btn` 確認後 `ui.forget`＋`ui.refresh`）、`tests/full_v1_interaction/workbench_decisions.test.mjs` | 舊版 `df64b06e` 探針（DOM）：`ask` 未送達中斷時 `canRetry: true, actions: []`；登出重登同一工作後 **`canRetry: false, actions: [], hasHumanBtn: false`** 全部鎖死 → 修正版：不跨登入保留訊息原文；重登查無事件時 `canRetry=false`、`canDismissPending=true`、`actions` 保留 `human` 且可正常送出 `POST /human`；旅客點擊 `#dismiss-traveler-pending-btn` 後解除待查並恢復詢問／更正／補件／接續 | 修前 probe 退出碼 0；修正後 `workbench_decisions` 205/205（含 F6/F8 回歸，退出碼 0） | 瀏覽器實跑待核准後 hosted `ci-full` |
| **小項（PR #612 `df64b06e`）** NUL 控制字元拒絕回 `400`；文字語音接續限制補列 | `services/application/traveler.py`（`_validate_message_body`、`verify_identity`、`request_human` 拒絕 `\x00` 回 `400`）、`clients/full_v1/forms.mjs`（`bounded` 拒絕 `\0`）、`specs/full_v1/application/README.md`、`docs/ux/unified-conversation/interaction-evidence.md` | 舊版 `df64b06e` 探針：`POST /ask` 含 `{"message": "hello\x00world"}` 回 **`200 CREATED`** → 修正版 `ask`/`correct`/`attach.note`/`resume.reference`/`resume.message`/`verify.code`/`key` 含 `\x00` 一律回 `400`；並於驗收 1 與契約明列 `can_view_transcript=False` 與 `resume.reference` 自由文字限制 | 修前 probe 退出碼 0；修正後 `test_traveler_conversation.py` 3/3（退出碼 0） | `resume.reference` 尚未核對實際會話識別、旅客端尚未開放語音逐字稿原文 |
| **F5（PR #612 `0314798a` 退修，方案 A）** 受管工作台旅客詢問、驗身、文字語音接續、補件、更正與本人正文查閱 | `services/application/{traveler,http,threads}.py`、`clients/full_v1/{forms,application,interaction,thread-workbench}.mjs`、`tests/full_v1/application/test_traveler_conversation.py`、`tests/db/full_v1_application/{test_traveler_work_pg,test_managed_journey}.py`、`tests/full_v1_interaction/{application.mjs,test_client.py,workbench_decisions.test.mjs,node_tap.py}`、`tests/full_v1_browser/{api_server.py,api.spec.mjs}` | 舊版 `0314798a` 探針：`POST /v1/traveler/works/{work}/{ask,correct,attach}` → `404`、`POST /v1/journeys/{work}/{text,inquire}` 與 `/v1/threads/{thread}/timeline` → `403` → 本輪前輪已核實之詢問、更正、本人正文、原鍵去重、409 隔離、GET/HEAD 用途隔離全數保留，補件與驗身缺口由上述 F6、F7 修復 | `test_traveler_conversation.py` 3/3、`test_traveler_contact.py`＋`test_traveler_work.py` 43/43、`test_client.py` 32/32（含 `interaction` 55、`thread_timeline` 31、`thread_workbench_dom` 89、`workbench_decisions` 205） | 隔離 PG 實跑與三瀏覽器 Playwright 實跑待核准後 hosted `ci-full` |
| **F1（PR #612 `1ae20616` 退修）** 旅行社組合報價 `PackageConsent` 接線與 `challenge` 識別欄位 | `services/application/booking.py`（`Booking._authority` 改呼叫 `PackageConsent.for_action`，刪除舊 `self.store` 專用查詢與四參數呼叫）、`services/application/package_consent.py`（`PackageConsent.challenge` 補齊 `id`/`revision`/`payload_hash`/`work_id`，僅 `PENDING` 核發 `nonce`，`ACCEPTED`/`EXPIRED`/`UNAVAILABLE` 不發）、`tests/full_v1/application/test_booking.py`、`tests/full_v1_interaction/{test_client.py,application.mjs}` | 舊版 `1ae20616` 實跑 `test_booking.py`：受管 `challenge` 回 `404 WorkNotFoundError`、離線 `challenge` 拋 `TypeError: missing 3 required positional arguments: 'previous', 'decision', and 'results'`，且 `PackageConsent.challenge()` 缺 `id`/`revision`/`payload_hash`/`work_id`/`nonce` → 修正版離線與受管共用 `for_action`，`test_booking.py`（8/8）通過（含商家 403、過期成員 403、已有原單 403、跨旅客 404、政策不符 403、同鍵重播 200、異鍵重複 409、改版 v2 重取同意、舊鍵／舊 nonce 409、`EXPIRED`/`UNAVAILABLE` 無 nonce） | `/tmp/venv/bin/python -m pytest tests/full_v1/application/test_booking.py tests/full_v1/application/test_ci_pg_regressions_unit.py tests/full_v1/application/test_managed_refunds.py tests/full_v1/application/test_booking_dispatch_isolation.py -v`：**78 passed, 0 failed**（退出碼 0）；`git grep` 確認 `PackageConsent.for_action` 已接線且零舊簽章呼叫 | 隔離 PG（`test_managed_package.py`、`test_application_journey.py`）待核准後 hosted `ci-full` 實跑 |
| **F2（PR #612 `1ae20616` 退修）** 組合驗證缺口與證據敘述更正 | `tests/full_v1/application/test_booking.py`、`tests/full_v1_interaction/{test_client.py,application.mjs}`、`docs/ux/unified-conversation/interaction-evidence.md` | 舊版 `1ae20616` 非 DB 回歸未實際執行 `PackageConsent`，`test_booking.py` 檔頭與證據敘述不符，前端組合案例僅用手寫回應 → 新增正式 WSGI→`Booking`→`PackageConsent` 4 案及 Python→Node `test_traveler_consents_to_revised_agency_package`（實際載入 `thread-workbench.mjs`/`application.mjs` 走 v1 同意→部分確認→v2 改版重取同意），並依層級更正證據與未驗項 | `node --check tests/full_v1_interaction/application.mjs && /tmp/venv/bin/python -m pytest tests/full_v1_interaction/test_client.py -v`：**30 passed, 0 failed**（含 Node TAP `interaction` 55、`thread_timeline` 31、`thread_workbench_dom` 89、`workbench_decisions` 200） | 三瀏覽器 Playwright（`FLOW-01`/`TOUCH-FLOW` `travelerBooking`）僅覆蓋單項訂位／付款／原路退款／客訴，**旅行社四分項組合頁面列為未驗**（不能以 DB 測試代替頁面） |
| **F3（PR #612 `1ae20616` 退修）** 外部關單後訂位與退款共用現行文字會話核對 | `services/application/http.py`（新增共用 `active_channel_session`）、`services/application/booking.py`（`Booking.link` 改走 `active_channel_session`）、`services/application/refunds.py`（`Refunds._check` 共用 `active_channel_session`；移除冗餘 `ValidationError`/`text` 匯入） | 舊版 `1ae20616` 實跑 `test_booking_link_and_refund_share_external_close_text_session_check`：`channel_session` 不可變仍為 `ACTIVE` 但 `load_text_thread_state` 已外部關單（`CLOSED`）時，`Booking.link` 未拋 `PermissionError` 誤放行 → 修正版在 `challenge`/`confirm`/`payment-handoff`/`payment-return`/`approve`/`dispatch`/`inquire`/`book` 一律拒收（403），`WEB` 有效照常放行，`VOICE` 僅 `ACTIVE` 允許 `inquire`/`book`，已送出訂位／退款 `lookup` 不受影響 | 併入上述 `test_booking.py`（8/8）與 `test_managed_refunds.py`（全過）；`git grep active_channel_session` 確認 `booking.py` 與 `refunds.py` 共用同一函式 | 隔離 PG 外部關單實跑待核准後 hosted `ci-full` |
| **F4（PR #612 觀察，不阻擋）** 訂位／退款同意請求未抵達伺服器前中斷 | `clients/full_v1/{application,thread-workbench}.mjs`、`tests/full_v1_interaction/workbench_decisions.test.mjs` | 確認為預期保守設計：同意請求綁定單次 `X-Approval-Nonce` 與報價期限，中斷後僅強制查核原行程，不於同一登入內提供原鍵一鍵重試（與 `human`/`reopen` 不同） | 既有 `workbench_decisions.test.mjs` 3 項中斷查核回歸通過（併入 200/200） | UX 限制：若請求未抵達伺服器而伺服器仍為 `PENDING`，旅客須重新查核／重新開啟確認 |
| 售後退款批准一致性與送達證據（`b41e17f7`、`c8f6d779`、`1069ad09`、`10b46129`、`26c8c992`） | `services/aftercare/service.py`、`services/application/refunds.py`、`services/application/journey.py`、`specs/full_v1/aftercare/complaint_lifecycle.md` | 舊版 `refunds.approved()` 未核對 `policy_version`/`scope_manifest`/`payload_hash`、`journey.trace()` 未驗 `result_notification_state` → 抽出 `exception_approval(...)` 共用核對、補齊收據/nonce/`UNKNOWN` 查核與送達證據關聯 | `tests/full_v1/aftercare/`、`test_managed_refunds.py`、`test_refund_consume_isolation.py` 通過；DB 檔 `--collect-only` 收集 | 隔離 PG 實跑待 hosted CI |
| 單項報價快照、鎖後到期與付款交接（`b24dc0f0`、`622d7919`、`06ac7666`、`a46b8f88`、`57e09886`） | `services/application/offers.py`、`booking.py`、`tests/full_v1/application/test_booking.py` | 舊版缺 `BookingQuote`、挑戰未在等鎖後重驗期限 → 補齊單項 `BookingQuote`、`unchanged()` 鎖後到期、`available_actions` 與重複同意防禦（組合報價 `PackageConsent` 另列 F1） | `test_booking.py` 前 4 案、`test_ci_pg_regressions_unit.py`、`test_booking_dispatch_isolation.py` 通過；DB 檔 `--collect-only` 收集 | 隔離 PG 實跑待 hosted CI |
| 客訴授權資源檢查（`80de6b6f`） | `db/repository/full_v1/thread_scope.py`、`tests/full_v1/application/test_complaint_grants.py`、`tests/db/full_v1_application/test_traveler_work_pg.py` | 舊版 `0d1cd918` 實跑 `test_complaint_grants.py`：`7 failed, 7 passed`（五種客訴用途誤接受 Case/Order/Work/缺件，未知客訴用途 `traveler:complaint:edit`/`complaint.delete` 回退至 Case/Order）→ 接回 `80de6b6f` 後 `git diff 80de6b6f` 三檔零差異，`issue_grant` 只接受同租戶同案已受理 `complaint` | `/tmp/venv/bin/python -m pytest tests/full_v1/application/test_complaint_grants.py -v`：**14 passed, 0 failed**（退出碼 0） | 隔離 PG 實跑（含 `test_traveler_work_pg.py`）待核准後 hosted `ci-full` |
| 旅客工作、聯絡、售後進度、客訴重開與商家跟催／結案 | `services/application/complaints.py`、`traveler.py`、`threads.py`、`http.py`、`specs/full_v1/application/README.md` | 補齊 `GET /v1/traveler/works/{id}` 授權投影、`POST /v1/traveler/works/{id}/human` 與 `POST /v1/journeys/{id}/complain` 雙向流轉 | 併入非 DB 整體回歸（`tests/full_v1/{authorization,aftercare,application,integration}`、`test_original_system.py`、`tests/full_v1_interaction/`）：**1754 passed, 0 failed, 85 warnings**（退出碼 0） | 隔離 PG 實跑待核准後 hosted `ci-full` |
| 單一工作台前端與 Node DOM 測試（`88001565`、`96264225`、`baf23955`、`131ca23e`、`d50df15e`、`c3fcc44b`、`25f98767`） | `clients/full_v1/{forms,application,interaction,thread-workbench}.mjs`、`tests/full_v1_interaction/*` | 舊版 `forms.mjs` 含未接通 `groups.traveler` 操作、`available()` 漏檢 `hold_until` 與 `observed_at <= now` → 修正後並補齊 DOM 測試與 6 案旅客情境 Python→Node 正式 WSGI 測試（含本次新增 `package`） | `node --check` 退出碼 0；`interaction` 55、`thread_timeline` 31、`thread_workbench_dom` 89、`workbench_decisions` 200 全數通過（併入上述 1754 案） | `thread_workbench_dom` 維持 89 案；Google 視覺設計稿與實機未驗 |
| 雙角色三瀏覽器端到端案例（`8af0e90e`、`ef615900`、`59b76478`） | `tests/full_v1_browser/api_server.py`、`tests/full_v1_browser/api.spec.mjs` | 新增 `JourneyScenario` 與 `FLOW-01`/`TOUCH-FLOW` 同案 `test.step`（**單項**訂位同意→批准→付款交接/返回→原路退款→通知送達→客訴跟催/結案/重開→下載副本→登出清理） | `node --check`、`py_compile`、`symtable`、`import` 靜態檢查退出碼 0；頂層 `test(` 維持 32 筆 | VM 禁止 Playwright／Docker／dev server；**NOT RUN**，待核准後 hosted `workbench-browser.yml` 三瀏覽器實跑；**旅行社組合頁面未納入 Playwright 流程** |

### 驗收 1 逐項完成度清單

| 驗收 1 子項 | 狀態 | 實作／承接位置與證據 | 未驗／限制 |
| --- | --- | --- | --- |
| 詢問（`ask`） | 已實作 | `POST /v1/traveler/works/{id}/ask`、`TravelerWork.post_message`、`renderTravelerConversationForms`；`test_traveler_conversation.py`、`workbench_decisions.test.mjs`、`test_client.py`、`test_traveler_work_pg.py`、`travelerBooking` | 真實外部客服渠道與 hosted PG／Playwright 待驗 |
| 驗身（`verify`） | 已實作 | `POST /v1/traveler/verify`、`TravelerWork.verify_identity`、`establish_verified_link`（同交易呼叫 `append_verified_identity`／`thread_scope.issue_grant` 並以 `verified_binding`＋`PostgresIdentityLinkReader` 讀回確認）、`#traveler-verify-card`（依重讀 `/v1/context` 是否具 `traveler:work:read` 判定訊息） | 真實 OTP／簡訊／LINE 身分驗證供應商未接，採 mock verifier；DB 連結建立與讀回走正式路徑；hosted PG／Playwright 待驗 |
| 文字語音接續（`resume` 與本人正文查閱） | 已實作 | `POST /v1/traveler/works/{id}/resume`、`GET`/`HEAD /v1/traveler/works/{id}/events/{event_id}/text`（`TRAVELER_SELF_REVIEW`）、`contact.sessions` 與 `#traveler-events-list`；`viewTravelerContent` 含 2s `HEAD` 撤權查核與登出清理 | 僅提供文字接續與狀態呈現，**未啟用即時瀏覽器麥克風／WebRTC 通話**（語音會話不可直接送文字 inbound）；**旅客端 `can_view_transcript=False` 看不到語音逐字稿原文**；**`resume.reference` 仍為自由文字，尚未核對實際會話識別** |
| 補件（`attach`） | 已實作 | `POST /v1/traveler/works/{id}/attach`（`{attachment_id, purpose, note}`）、`ManagedTravelerAttachment`、`TravelerWork.attachment_source`、`#traveler-attach-id` 下拉選單；伺服器端決定雜湊、媒體類型與可見性，遵守 `ALLOWED_ATTACHMENT_VISIBILITIES`（`BOOKING_DOCUMENT`、`COMPLAINT_EVIDENCE` 僅限 `internal`／`restricted`）並寫入 `EvidenceLink` 1.1；未組裝來源或無可用附件不顯示表單 | 真實檔案上傳儲存／防毒掃描服務未接，採 mock 受管目錄；解析、歸屬授權、可見性與 `EvidenceLink` 寫入均走正式路徑；hosted PG／Playwright 待驗 |
| 更正（`correct`） | 已實作 | `POST /v1/traveler/works/{id}/correct`，保留原鍵去重與中斷查核 | hosted PG／Playwright 待驗 |
| 查看報價來源／期限 | 已實作 | `GET /v1/traveler/works/{id}` `booking.quote`（`sources.price`/`inventory` 觀察與有效期限、`hold_until`、`expires_at`）、`renderBooking`/`renderOffer` | 旅行社四分項組合頁面尚未納入 Playwright（詳見 F2） |
| 安全付款返回 | 已實作 | `POST /v1/bookings/{work}/{payment-handoff,payment-return}`（剝離 query/fragment，原鍵查核不以返回頁當付款證明） | 真實金流未接，採 mock 原收款帳本 |
| 未連結不能讀取訂單 | 已實作 | `GET /v1/traveler/works/{id}` 與 `POST /v1/traveler/verify` 均驗證 `traveler:work:read`／`identity_challenge_state`／`check_traveler_binding`；失敗回 `403`/`404` 或不含 `work_id` | hosted PG／Playwright 待驗 |
| 不顯示商家成本、內部證據與未授權資料 | 已實作 | `project_workbench_timeline(viewer_kind="CUSTOMER", allowed_visibilities={"traveler_visible"})`、`TRAVELER_SELF_REVIEW` 與商人 `CASE_REVIEW` 隔離、對話表單置於 `#traveler-result` 外不混入下載副本 | hosted PG／Playwright 待驗 |

### 證據分層與未驗項

- **本機已驗（靜態／模擬／非 DB 回歸）**：`validate_repository.py`（12 原檔、1699 連結、5 JS）、`check_secret_hygiene.py`、`node --check`、`py_compile`、`symtable`、`git diff --check $(git merge-base origin/dev HEAD)`；窄範圍 `test_traveler_conversation.py`（10/10）＋`test_traveler_contact.py`＋`test_traveler_work.py`＋`test_client.py` **86/86**；非 DB 回歸（`tests/full_v1/{authorization,aftercare,application,integration}`、`tests/full_v1/booking/test_original_system.py`、`tests/full_v1_interaction/`）**1767 passed, 0 failed, 85 warnings**（含 Node TAP `interaction` 55、`thread_timeline` 31、`thread_workbench_dom` 89、`workbench_decisions` 208）；43 個異動檔案全在 `write_scopes` 內，`api.spec.mjs` 頂層 `test(` 維持 32 筆。
- **本機僅收集（NOT EXECUTED）**：`tests/db/full_v1_{aftercare,application,booking,integration}/` 以 `/tmp/venv/bin/python -m pytest --collect-only -q` 收集 **506 tests**（未連接 PostgreSQL，非 PG 執行證據）。
- **待核准後 hosted `ci-full` 實跑**：隔離 PostgreSQL（`db-migration-lifecycle`、`db-repository-tests`，含 `J-09` `test_application_journey`、`test_managed_package.py` 與 `test_traveler_work_pg.py`）與三瀏覽器 Playwright CI（`workbench-browser`、`workbench-api-browser`，含正式 WSGI、單項雙角色流程、原鍵查核與重啟防重）。
- **未驗／限制項目**：旅行社四分項組合頁面尚未納入 Playwright 瀏覽器流程（目前僅非 DB 正式 WSGI＋Python→Node 與 PG 測試覆蓋，不能以 DB 測試代替瀏覽器頁面）；F4 訂位／退款同意請求若於抵達伺服器前中斷，因單次 nonce 採保守設計僅提供重新查核而無同登入一鍵原鍵重試；`#607`（`claude2/fv1-ui-traveler-dev-4`）尚為 `OPEN` 未合併，合併後須同步重驗履約及後到通知；`Google` 視覺設計稿、實體手機／桌面裝置、真實金流／供應商／外送通知與外部交易均未驗。

## FV1-UI-THREAD-CONTENT 事件檢視

基線：`origin/dev` `b7c88a38`（含 #551 `FV1-UI-THREAD-CONTENT-DEV`、#567 `FV1-UI-THREAD-CONTENT-DEV-2`
之 `0018_conversation_consent_issuer.*`、#572 `FV1-APP-SINGLE-ENTRY`、#598 `FV1-UI-WORKSPACE`）。
接回原作者 Codex（ajoe734）草案 `dcfa0dab`、`220ff9a9`/`40b8942f`、`89fcdccb`、`63dd545e`、`4762f189`、
`41fa670a`、`6c02732f`、`6d0c51bc` 之有效增量；未套用本機測試合併 `e283498d`／`6363e7d1`，
亦未覆寫已合併之 `0018` 遷移檔。

### UI／旅程、正式路徑與操作對照

- **UI／旅程**：`UI-04`、`UI-05`、`J-02`～`J-04`、`J-15`（沿用原工作台時間線、既有 `application.mjs`／`Interaction` 與授權模型，未新增獨立播放器頁面、檔案服務或第二條收件路）。
- **正式 HTTP 路徑**：`GET`／`HEAD /v1/threads/{thread_id}/content/{event_id}/{text|audio}`（`Cache-Control: private, no-store`、`X-Content-Type-Options: nosniff`，經 `scoped(context)` 轉送 `X-Store-Snapshot`，用途固定 `CASE_REVIEW`）。
- **桌面鍵盤與窄屏操作**：在已保存且有當次 `CASE_REVIEW` 文字授權的可見事件以 `Tab` 與 `Enter` 開啟「查看正文」「查看逐字稿」或「載入錄音」（未保存或無授權事件顯示「無可讀文字」且不渲染不可用按鈕）；窄螢幕（`max-width: 30rem`）按鈕滿版、`<audio controls preload="none">` 受控播放、`white-space: pre-wrap; overflow-wrap: anywhere` 防止長字元溢位。
- **獨立授權、期限與清理**：文字與錄音各驗同意、用途與期限；逐字稿到期或 `voice_turn.transcript_ref` 不同時仍可保存／讀取獨立獲准的錄音；無文字權限顯示「無可讀文字」且不輸出原文按鈕；未錄音不渲染 `<audio>`。切店、登出、分頁隱藏（`visibilitychange`）、離頁（`pagehide`）、撤權／2 秒 `HEAD` 查核拒絕或 5 秒逾時立即中止請求、暫停播放器、清除 `src`、釋放 Blob URL 並清空 DOM 文字。

### 刪改清單

- 移除 `clients/full_v1/thread-workbench.mjs` 舊有未接通註解與三項過時佔位字串：`正文服務尚未接通`、`目前沒有可下載的錄音服務端點`、`目前也沒有可呈現的文字替代內容`（改為依事件顯示「查看正文／查看逐字稿／載入錄音／無可讀文字」與具體不可播放原因）。
- 更新 `tests/full_v1_interaction/thread_workbench_dom.test.mjs` 原第 1265 行佔位斷言為「未錄音不得出現播放操作」，保留原 89 筆測試數不變以維持固定版 `867d35bb` 回歸對照相容；新增 DOM 測試改放 `tests/full_v1_interaction/workbench_decisions.test.mjs`（162 → 168 → 170 → 171）。
- 更新 `tests/full_v1_browser/api.spec.mjs`（`SRC-01` 補齊 PG 媒體讀取／獨立撤權／登出清理；`FLOW-01` 新增同案接手前後實讀文字、AI 回覆、語音改口逐字稿與錄音、斷線接回、轉接未接（`FAILED_NO_AGENT`）、停舊 AI、交還與 `AUDIO_MESSAGE` 區別步驟；`PHONE-ENTRY` 移除 `tabEventText` 改驗離線無授權入口不輸出必然 403 按鈕）與 `docs/verification/phone-acceptance/README.md`（逐列更新 B07／B20／B24／B34 的 `Tab` 次數規則並補 A06b／B06b 正文按鈕操作與更新第 241 行缺口說明）。

### §0.7 驗證對照表（含 `3ee666c5` 與 `db766f80` 獨審退修追蹤）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `0add4d4c` 退修阻擋｜驗收 3 補齊同案斷線接回與轉接未接 | `tests/db/full_v1_application/test_thread_content_pg.py`（`test_same_case_text_voice_ai_handoff_and_audio_message_distinction`）、`tests/full_v1_browser/api_server.py`（`disconnect_voice`、`reconnect_voice`、`evidence` 排除 `VOICE_TRANSFER_FOLLOWUP`、`facts` 新增 `voice_sessions`/`followup_works`）、`tests/full_v1_browser/api.spec.mjs`（`FLOW-01` 同案 `test.step`） | 舊版 `0add4d4c` 同案流程缺斷線接回與轉接未接，③、⑤ 僅引用他案案例 → 修正版於同一 `case`／`Thread`／`voice_session`（改口後、接手前）走正式 `TravelGateway`／`GatewayStore` 完成 `disconnected`→`DISCONNECTED`→`issue_resume_challenge`＋`reconnect`→`ACTIVE`（無新增案件或通話）與 `request_transfer`→`FAILED_NO_AGENT`→`FAILED`＋原案 `VOICE_TRANSFER_FOLLOWUP`＋未移交案件，每段後重讀時間線、逐字稿與 WAV 錄音 | 本機靜態與非 DB 檢查退出碼 0（`py_compile`、`node --check`、`symtable`、`inspect.signature`、`test_thread_content.py`、`test_thread_capture.py`、`test_node_tap.py`、`validate_repository.py`）；新 SHA 預跑 `ci-full` run ID 與 job 結果見交審摘要 | 真實電信通話、正式授權核發端、Google 設計稿與實體手機仍未驗 |
| `db766f80` 退修阻擋 1｜`api_server.py` `VoiceService` 簽名錯誤與 `live=True` | `tests/full_v1_browser/api_server.py`（`VoiceService(..., media_policy_lookup=...)`）、`tests/full_v1_browser/api.spec.mjs`（`FLOW-01` 同案撤權後重整斷言 `open-audio-*`／`open-text-*` 為 0；另放行同源 `blob:${host.url}/`、Firefox 無頭靜音推進時鐘、`PHONE-ENTRY` 對齊 `UNKNOWN` 訊息）、`tests/full_v1_browser/playwright.api.config.mjs` | 舊版 `db766f80` 實測 `TypeError: unexpected keyword argument 'media_policy'`，影響所有 Thread 情境；`f664576f` 預跑 `ci-full`（`52467936382`）`workbench-browser` SUCCESS、`workbench-api-browser` 93/102（Chromium/WebKit `SRC-01`/`FLOW-01` 僅因 `blob:${host.url}/` 誤判外部請求、Firefox `currentTime` 維持 0、`PHONE-ENTRY` 實測為「目前無法判定錄音存取狀態。」）→ 修正版逐項修復三項根因並保留全部斷言 | 本機靜態自查：`inspect.signature(...).bind`、`symtable`、`py_compile`、`node --check` 0 錯誤；新 SHA `ci-full` 結果見交審摘要 | 實機與真實電信通話未驗；實際 run ID 與結論見交審訊息 |
| `db766f80` 退修阻擋 2a–e｜`test_thread_content_pg.py` 未綁定全域、簽名、clock 與 AI owner 衝突 | `tests/db/full_v1_application/test_thread_content_pg.py`（檔頭匯入 `call`、`StoreSession(..., organization_id=..., actor_id=...)`、`VoiceService(media_policy_lookup=...)`、兩處 `SignedTextWebhookVerifier(..., clock=lambda: VERIFIED)`、同案流程獨立 `ai_owner` 並寫入 `store_membership`、補齊 PG 時間線 `audio.playable` 斷言） | 舊版 `db766f80` 實測：`call` `NameError`、`StoreSession` `TypeError`、`VoiceService` `TypeError`、`SignedTextWebhookVerifier` 缺 `clock` 拋 `EnvelopeValidationError`、AI lease `owner == actor` 觸發 `ValueError: claim evidence` → 修正版 `f664576f` 預跑 `ci-full`（`52467936479`）`db-migration-lifecycle` 與 `db-repository-tests` 均 **SUCCESS** | 本機靜態自查：`symtable` 與 `inspect.signature(...).bind` 0 錯誤；hosted `ci-full` `52467936479`：`db-migration-lifecycle`（`162312376671`）SUCCESS、`db-repository-tests`（`162312377028`）SUCCESS；新 SHA 重跑結論見交審摘要 | VM 無 PG，PG 實跑由 hosted `ci-full` 取得 |
| `db766f80` 退修必修 3｜時間線 `AUDIO` RLS 查核，移除必然失敗播放鈕 | `db/repository/conversation_content_repository.py`（`_readable_text_event_ids` 一般化為 `_readable_event_ids(..., kind=...)`）、`services/conversations/content_access.py`（新增 `readable_audio_events`）、`services/application/threads.py`（`project(..., "timeline")` 同步過濾 `audio.playable`）、`tests/full_v1/application/test_thread_content.py`、`tests/full_v1_interaction/workbench_decisions.test.mjs`、`tests/full_v1_interaction/node_tap.py`、`specs/full_v1/application/timeline.md`、`docs/verification/phone-acceptance/README.md` | 舊版 `db766f80` 本機重現：移除 `AUDIO` 授權後 `GET /timeline` 仍回 `audio.playable=True`、`GET /audio` 回 `403`（前端露出必然失敗「載入錄音」）→ 修正版未授／撤權 `AUDIO` 時 `GET /timeline` 回 `{"playable": False, "audio_ref": None, "access_status": "DENIED"}`，前端隱藏按鈕與 `<audio>` 並顯示原因；保留逐字稿到期但獨立錄音仍可播 | 本機 `/tmp/venv/bin/python` 執行 `test_thread_content.py`（含新增 `test_timeline_audio_playable_tracks_audio_grant_and_preserves_expired_transcript`）、`test_node_tap.py`（`workbench_decisions` 171 案）全數通過，退出碼 0 | PG RLS 實跑與 Playwright 同案撤權重整待 hosted `ci-full` 確認 |
| 退修阻擋 1｜`AI_RESPONSE` 原交易留存與未保存／無授權事件不輸出不可用按鈕 | `services/conversations/content_access.py`（`retain_content` 納入 `AI_RESPONSE` 並防禦缺 `event_type`；`readable_text_events`／`readable_audio_events`）、`db/repository/conversation_content_repository.py`（`_readable_event_ids`，只選事件 ID、不讀 `payload`、沿用 PG 0017 RLS `live_content` 與 `finally` 重設 `app.content_purpose`）、`services/application/threads.py`（`project(..., "timeline")` 過濾 `content_available` 與 `audio.playable`；`run_turn` 的 `knowledge.append_response` 與 `delivery` 兩條路原交易呼叫 `retain_content`） | 舊版 `3ee666c5` 實測：`retain_content` 相同輸入下 `HUMAN_RESPONSE` 為 `{'policy': 1, 'store': 1}`、`AI_RESPONSE` 為 `{'policy': 0, 'store': 0}`，且 `GET /timeline` 對未保存或無授權事件仍回 `content_available=True`（產生必然 403 的 `open-text-*`）→ 修正版兩條正式 `run_turn` 路徑皆以同一 `retain_until` 政策於原交易留存，`GET /timeline` 僅對可讀文字事件回 `content_available=True` | 本機 `/tmp/venv/bin/python`（Python 3.12、`pytest 8.3.4`、`psycopg 3.2.3`）：`test_thread_capture.py`＋`test_thread_content.py` 全過（退出碼 0，含 `AI_RESPONSE` 的 `knowledge`/`delivery` 兩條路、`rendered_text` 移出與雜湊不符回滾 409、撤權回 `content_available=False`）；Node `workbench_decisions.test.mjs` 171 passed | PG 實跑結果見交審摘要之 hosted `ci-full`（`db-repository-tests`），不以 `--collect-only` 充當實跑證據 |
| 退修阻擋 2｜實機鍵盤步驟與正文按鈕操作 | `docs/verification/phone-acceptance/README.md`（A06、新增 A06b、新增 B06b、逐列更新 B07／B20／B24／B34、`N` 計數涵蓋 `open-text-*` 與 `open-audio-*` 與第 241 行）、`tests/full_v1_browser/api.spec.mjs`（`PHONE-ENTRY` 移除 `tabEventText` 改驗離線無授權 `N=0` 無必然 403 按鈕） | 舊版 `3ee666c5` 未更新 B07／B20／B24／B34 且第 241 行仍寫 `content_ref`／`audio_ref` 未接通 → 修正版明確區分離線 `phone-acceptance`（`N=0`：B07=1、B20=12、B24=7、B34=1）與已授權環境（`基準 + N` 途經 `open-text-*`／`open-audio-*`），補上 A06b／B06b 操作步驟，並移除過時缺口描述 | `node --check tests/full_v1_browser/api.spec.mjs` 退出碼 0；`python3 scripts/validate_repository.py` 驗證文件連結；Node `workbench_decisions.test.mjs` 驗 `#events-list` 按鈕排在 `#view-citations-btn` 之前 | hosted Playwright（`workbench-api-browser`）實跑見交審摘要；實體手機／外接鍵盤仍未驗 |
| 退修阻擋 3｜驗收 3 同案流程、J-02～04／15 與通話／`AUDIO_MESSAGE` 區別 | `tests/db/full_v1_application/test_thread_content_pg.py::test_same_case_text_voice_ai_handoff_and_audio_message_distinction`、`tests/full_v1_browser/api_server.py`（`same_case_content` 情境與 `disconnect_voice`／`reconnect_voice`／`authorize_event`／`revoke_event_content`／`try_stale_ai_turn`）、`tests/full_v1_browser/api.spec.mjs`（併入 `FLOW-01` 的同案 `test.step`，不改頂層 `REQUIRED_CASES`） | 舊版 `3ee666c5` 無驗收 3 對應列，`SRC-01` 僅單一 `TRANSCRIPT`、`FLOW-01` 未讀正文且未區分通話與音訊留言；`0add4d4c` 同案流程缺斷線接回與轉接未接 → 修正版逐項對應：①**文字與語音接續**（`test_thread_http.py::test_line_voice_http_replay_takeover`、`test_signed_line_voice_line_quote_and_delivery`、`test_cross_channel_identity_continuation.py`、同案 PG 與 `FLOW-01` 同案步驟）；②**改口 J-03**（`test_case_wide_correction.py`、`test_correction_revision.py`、`test_correction_resume_generation.py`、`test_demand_revision.py`、`test_contact_journey_assertions.py::assert_j03`＋同案 `TRANSCRIPT` 改口實讀）；③**斷線 J-04**（同案 PG `test_same_case_text_voice_ai_handoff_and_audio_message_distinction`：`disconnected`→`DISCONNECTED`→`issue_resume_challenge`＋`gateway.reconnect`→`ACTIVE`，無新增案件或通話且重讀時間線／逐字稿／錄音；`FLOW-01` 同案步驟：`disconnect_voice`→畫面「已斷線」→`reconnect_voice`→回復「未接通」且正文與錄音仍可讀；補充（個別行為）：`test_thread_http.py::test_voice_reschedule_timeout_then_line_worker[disconnect]`、`test_continuation.py`、`test_gateway_receipt.py::test_disconnect_reconciliation_reads_original_receipt_once_in_timeline`、`test_thread_binding.py::test_disconnect_reconnect_returns_same_binding_without_case_or_transaction`、`assert_j04`）；④**接手停舊 AI J-15**（`test_cross_channel_human_takeover.py`、`test_cross_channel_owner_fencing.py`、`thread_timeline.test.mjs`＋同案 PG 與 `FLOW-01` 接手前後實讀舊 `AI_RESPONSE`、標記 `STALE`、舊 `POST /turn` 遭拒）；⑤**轉接未接 J-04／15**（同案 PG `test_same_case_text_voice_ai_handoff_and_audio_message_distinction`：`request_transfer`→`FAILED_NO_AGENT`→`voice_transfer=FAILED`、案件維持 `AI_AGENT` 未移交、`VOICE_TRANSFER_FOLLOWUP` 留在原案、`transfer-evidence` 與重讀時間線／逐字稿／錄音；`FLOW-01` 同案步驟：`#transfer-submit`→「轉接中（尚未接通）」→`pbx(FAILED_NO_AGENT)`→`#check-transfer-btn` 顯示「已查核未接通（失敗」與 `#open-work-*`、重整回復「未接通」且正文與錄音仍可讀；補充（個別行為）：`test_travel_gateway_pg.py::test_missed_transfer_preserves_work_before_connected`、`test_transfer_followup.py`、`test_transfer_attempt_http.py`、`api.spec.mjs` `RETRY-TRANSFER`/`HALF-TRANSFER`/`DOUBT-TRANSFER`）；⑥**交還 J-15**（`test_gateway_handback_atomicity.py`、`api.spec.mjs` `FLOW-01` 同案步驟、`thread_timeline.test.mjs`）；⑦**通話與音訊留言 `AUDIO_MESSAGE` 區別**（`test_recording_policy.py::test_disabled_recording_allows_audio_message`、`test_media_policy.py`、`test_voice_multimedia.py`、`test_thread_usage_cost.py`＋同案 PG 與 `FLOW-01`：即時通話為 `voice_session`／`TRANSCRIPT`／可轉接與通話錄音授權，音訊留言為非同步 `asynchronous_media_intake(media_kind='AUDIO_MESSAGE')`，停用通話錄音時仍可收件，不建立即時通話或混充錄音播放） | 本機已跑非 DB 套件（`test_thread_capture.py`、`test_thread_content.py`、`test_node_tap.py`、`validate_repository.py`）；PG 與 Playwright `FLOW-01` 同案步驟之實跑結果見交審摘要之 hosted `ci-full`，未將 `--collect-only` 或 `py_compile` 列為執行證據 | 真實電信通話與實機仍未驗 |
| 受管內容讀取 API（`GET`/`HEAD`、`no-store`、`CASE_REVIEW`、快照核對） | `services/application/http.py`（`_thread_content`、`Application.__call__`/`_dispatch`）、`services/application/threads.py`（`dispatch`、`_event_content`、`ThreadRuntime`） | `origin/dev@b7c88a38` 呼叫 `GET /v1/threads/{uid}/content/{uid}/text` 回 `404 RESOURCE_NOT_FOUND` → 修正版依目前可見事件、`resolve_content_key`、`read_text`／`play_audio`、`playable_wav` 與 `X-Store-Snapshot` 逐次查核 | 本機 venv Python 3.12（`pytest 8.3.4`、`psycopg 3.2.3`）：`test_thread_content.py` 全過（含 `AI_RESPONSE` 可見／撤權、`AUDIO` 時間線與讀取一致性、逾期逐字稿保留獨立錄音、壞 WAV 422、快照相符 200 與舊快照/缺快照 403、query/body 400）；退出碼 0 | PG 實跑結果見交審摘要之 hosted `ci-full`（`db-repository-tests`） |
| 原收件交易留存正文／逐字稿／獨立錄音 | `services/conversations/content_access.py`（`RetainedRecording`、`playable_wav`、`retain_content`）、`services/conversations/ingress.py`（`receive_verified_text_inbound`）、`services/application/thread_channels.py`（`SignedTextRoute.receive`） | 原收件路徑無受管內容／錄音留存掛鉤 → 修正版只在新建事件原交易內依部署政策留存，失敗回滾且不 ACK，重送不補寫；`voice_turn.transcript_ref` 不同時仍可獨立保存授權錄音 | 本機 `test_thread_capture.py` 60/60 全過（含 32 種錄音情境、`separate_ref`、`wrong_notice`、回滾不 ACK 及 `AI_RESPONSE` 兩條 `run_turn` 路徑） | VM 無 PostgreSQL，PG 實跑結果見交審摘要之 hosted `ci-full`；`0018` 已由 #567 併入，本卡未改動 SQL 遷移 |
| 移除過時佔位與工作台受控播放／即時清除 | `clients/full_v1/application.mjs`（`send`/`scoped`/`read` `threadContent`）、`clients/full_v1/thread-workbench.mjs`（`audioLine`/`playableRecording`/`eventContent`/`viewContent`/`clearContent`）、`clients/full_v1/thread-workbench.html` | `origin/dev@b7c88a38` 第 68／72／105 行含三項過時佔位字串 → 移除並改為按需讀取、純文字 `textContent`、2 秒 `HEAD` 查核、5 秒逾時、切店／登出／隱藏／離頁即停止並釋放 Blob URL | Node `v24.22.3`：`interaction` 55、`thread_timeline` 31、`thread_workbench_dom` 89、`workbench_decisions` 171（總計 346 pass / 0 fail），`test_node_tap.py` 全過；`node --check` 退出碼 0 | 實際瀏覽器解碼與播放見交審摘要之 hosted `ci-full`（`workbench-api-browser`） |
| 整體非 DB 檢查與靜態驗證 | 本卡 26 檔（全在 `write_scopes` 內） | `6ff6f785` 的 `pr-fast`（`52454245383`）3,154 過、1 敗 → `3ee666c5` 通過 `validate-fast`（`52456574969`）；`6e5cc48b` 的 `pr-fast`（`52460946525`）`node_tap.py` 案數不符 → `db766f80` 修正後本輪再新增 `AUDIO` 時間線回歸並同步 `node_tap.py` 為 171 | 本輪本機 `test_client.py`、`test_node_tap.py`、`test_thread_content.py`、`test_thread_capture.py`、`tests/full_v1/conversations`、`validate_repository.py` 全數通過（詳見交審摘要） | 完整 `validate`／`db-migration-lifecycle`／`db-repository-tests`／兩組瀏覽器 CI 結論見交審訊息 |
| 正式瀏覽器與實機驗收 | `tests/full_v1_browser/api_server.py`、`tests/full_v1_browser/api.spec.mjs`（`SRC-01`、`FLOW-01` 同案步驟、`PHONE-ENTRY`）、`docs/verification/phone-acceptance/README.md` | 舊 `PHONE-ENTRY` 預期「目前也沒有可呈現的文字替代內容」且未與離線無授權實際按鈕數對齊 → 已修正並於 `SRC-01` 與 `FLOW-01` 同案步驟加入 PG 合成文字／AI 回覆／逐字稿／WAV 播放、停舊 AI、交還、獨立撤權與重整確認無不可用按鈕 | `node --check tests/full_v1_browser/api.spec.mjs` 退出碼 0（靜態）；VM 禁止啟動 Playwright／Docker／dev server | **未驗**：Google 視覺設計稿、真實電信通話、正式授權核發端、實體手機；hosted Playwright 實跑結果見交審訊息 |

**本卡現況見文末「第五輪 FV1-UI-WORKSPACE」。** 前四輪保留各候選的結果，不能代替新候選的 CI 或實機驗收。

版本：FV1-INTERACTION-DESIGN｜2026-12-22（第三輪，母卡複核）。程式核對基線：`origin/dev`
`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`（含 #311、指定祖先
`f8e4962b6d3b697ebe5066bcfba9282c88c42a6c`，及修復原 PR #320 阻塞回歸之 #346），本輪疊加
`FV1-INTERACTION-TIMELINE` 合併候選
`54922d952c13b8897210ab8b0bb1ad672b54e81b`（PR #412，Codex 獨審 25 輪）；設計需求為
[Design Specification 1.0](../google-design-specification.md)。本文件承接母卡
`FV1-INTERACTION-DESIGN` 的開發期核對（Chairman 將母卡 owner 由 Antigravity 改派 Claude；
Antigravity 在前兩輪審查提前退出，未留下可接續的候選），並在
[Google 設計交付與審查表](../google-design-review.md#7-開發期元件與互動證據補充fv1-interaction-design-dev)
留下接回位置。「第三輪」節只核對 `clients/full_v1/thread-workbench.mjs`／`.html` 新增的真人工作台
DOM 對既有 UI/J 對照表及 UCV-10/11、V1-AT-047/060 的影響；不重複第一、二輪已核對的既有 23 UI
對照，也不改動 `clients/full_v1/thread-workbench.mjs`、`interaction.mjs`、`application.mjs` 或
`docs/sd/full-v1-interaction-contract.md`（這些檔案屬 `FV1-INTERACTION-TIMELINE` 已合併候選，
本卡僅讀取核對，不重新開修）。

本卡不改母卡候選或外部驗收；補驗 `application.mjs` 至正式 WSGI 的操作契約，細節、
逐項 assertion 與可重跑步驟見
[application-review.md](application-review.md)。該文件明確把 injected-domain Node loop、
記憶體 WSGI adapter 與實機／外部環境分開，不能以其中任一較窄結果認列另一層。

## 工作台證據分層（2026-12-26 更新）

`VOICE-E2E-TRAVEL-01-DEV-52` 新增真實 Chromium 測試，`VOICE-E2E-TRAVEL-01-DEV-60` 把同一套案例擴及 Firefox 與 WebKit，
`VOICE-E2E-TRAVEL-01-DEV-61` 再以正式 API 與 PostgreSQL 驗證寫入結果。工作台證據分成四層，較窄的結果不能認列為下一層。執行編號、SHA 與缺陷修正見 [瀏覽器模擬驗證](../../verification/workbench-browser/README.md)。第一至三輪的段落保留當時的歷史結論。

| 層級 | 目前狀態 | 涵蓋 | 不涵蓋 |
| --- | --- | --- | --- |
| DOM 替身（Node） | 已執行。三套共 144 項，由 `test_client.py` 納入 hosted `validate` | 狀態投影、按鈕接線、查核與續辦流程 | 真實 DOM、CSS、鍵盤與版面 |
| 瀏覽器引擎模擬（GitHub 主機的 Chromium、Firefox、WebKit，合成 API） | 已執行。三種各 19 項，共 57 筆通過、0 略過 | 純鍵盤流程、焦點位置與可見焦點樣式、320／390／1280 px 重排、100／200／400% 等效重排、錄音不可播放原因、結果不明／撤權／讀取失敗 | 實機、觸控、瀏覽器縮放功能、輔助科技、Safari 與 iPhone、真實 API |
| 瀏覽器引擎模擬加正式 API（同三種瀏覽器，正式 `Application`、`ThreadRuntime` 與拋棄式 PostgreSQL 16） | 已執行。三種各 17 項，共 51 筆通過、0 略過 | 接手、回覆、轉接查核、交還的資料庫結果，回應中斷、搶接手、他店、撤權與缺少寫入權限 | 真實登入、渠道、PBX 與電信線路。登入、渠道供應商、PBX 與接手證據為替身 |
| 實機 | **NOT RUN** | 無 | V1-AT-047、V1-AT-060 與 `design_and_devices` 都需要這一層，由原卡 `VOICE-E2E-TRAVEL-01` 保留 |

## 判讀範圍

現有 `clients/full_v1/forms.mjs` 定義路由群組與可送動作；
`clients/full_v1/interaction.mjs` 是 session、草稿、返回、操作提交及未知結果的無頭
控制器；`clients/full_v1/application.mjs` 是同一控制器的 HTTP adapter。它們**不是**
瀏覽器可渲染元件庫，沒有 CSS／frame／breakpoint／design token 或真正的 audio player。
下表的「現有」只指這些可讀的程式識別，不能推論已有 Google 設計、可操作 UI 或
UCV-10 完整 Timeline。

`interaction.test.mjs` 已改由 `application(fetchSession)` 走正式 HTTP 路徑，其中
`formalJourneys` 迴圈涵蓋 **11 條旅程**（`J-02`–`J-11`、`J-15`）各兩案（正常與 HTTP 503 例外），
另以獨立正式路徑案例覆蓋 `J-01`（`onboarding/onboard`）、`J-12`（`metrics`）、`J-13`（`metrics/plan`）、
`J-14`（受管來源投影／撤回／限期補充）、`J-15`（`thread/reply` HTTP 200／409／503）與 `J-16`（`connection/renew`）。
每條案例仍不能覆蓋該旅程在設計規格中關聯的全部 UI：例如 `J-04` 實測是 `travelerWork/human`
（`POST /v1/traveler/works/{id}/human`），不是 UI-03 `home/propose` 或 UI-22 `support`；
`J-11` 迴圈測 `work/stop`，分項排程 `work/schedule` 另由 WSGI／DOM 案例驗證。Python assertion
檔則以人工提供的 event trace 驗欄位／順序，未在本機執行。兩者都不是 DB、API、worker、
provider、瀏覽器或實機輔助科技的結果。UCV-11 要求的同 SHA 跨渠道 DB／API／worker
log、provider receipt、operation receipt 與負向證據，本卡沒有取得。

## UI-01～23 對照

| 需求 | 現有程式識別／狀態 | 規格旅程關聯（非測試覆蓋） | Node 實測 route/action 或其他實測 | 實際缺件／待驗 |
| --- | --- | --- | --- | --- |
| UI-01 | `workspace`；`connect/switchStore/logout/revoke`；`SIGNED_OUT/LOADING/EXPIRED/DENIED` | J-01 | 非 J loop：切店、帳號、案件隔離測試；Python `journey_assertions.py::assert_j01`；**第三輪**：`thread-workbench.mjs` 的 `renderLogin()`（§385-393）、`renderError()`（§395-403）、切店輸入（§376-380）已是真的 DOM，`thread_workbench_dom.test.mjs` 以 Node DOM 替身驗證 `SIGNED_OUT/EXPIRED/DENIED` 各自導向對應畫面、切店後不沿用舊店 Thread | 無整體工作範圍導覽畫面；thread-workbench 的登入／撤權／切店已有 DOM-stub 證據，仍缺真實瀏覽器、手機與真實 session |
| UI-02 | `onboarding/onboard`（`GET /v1/onboarding?channel=<CH>`、`POST /v1/onboarding/commands`；涵蓋 `START`／`ADVANCE`／`SOURCE`／`CONFIRM_VERTICAL`／`SYNC_VERTICAL`／`ENABLE`／`PAUSE` 等，詳見「FV1-UI-MERCHANT」） | J-01 | `interaction.test.mjs` `J-01` 正常／例外（受管導入、多業態確認與同步、跨渠道版本過期與缺項衝突）、舊動作與假注入拒收、權限門檻與收據驗版；`workbench_decisions.test.mjs`、`test_client.py`、`api.spec.mjs`（`FLOW-01`/`TOUCH-FLOW`） | 隔離 PG／三瀏覽器 `ci-full`、Google 設計稿、實機與真實來源／能力啟用待驗 |
| UI-03 | `home/propose` 定義；合法 proposal 進入 `WAITING_INPUT` | J-04、J-11、J-13、J-15 | adapter→WSGI：`test_client.py::test_application_client` 先以四種非法欄位拒絕，`sent.length === 2`（只有 context/home 兩個 GET，零 proposal POST），再送合法 `home/propose`，斷言 receipt 為 `WAITING_INPUT`；鍵盤僅 Python 合成 trace | 無總覽卡片、待辦排序、真實焦點管理；此 adapter 測試不是 J loop、DOM 或 browser |
| UI-04 | `thread`（`claim`/`release`/`reply`/`transfer`）與 `threadContent`（`GET`/`HEAD /v1/threads/{id}/content/{event_id}/text`）；**原 `conversation` 舊群組已於 `FV1-RETIRE-DUPLICATES` 刪除** | J-02、04、05、06、07、08、10、14、15 | `interaction.test.mjs` J-02 改走 `travelerWork/ask`（`POST /v1/traveler/works/{id}/ask`）、J-15 走 `thread/reply`（`POST /v1/threads/case/reply`）；`thread_workbench_dom.test.mjs` 驗證 `renderThread()` 與正文讀取（未保存或無授權事件回 `content_available=false` 顯示「無可讀文字」） | 仍非「多渠道並列」呈現（目前是逐一 Thread 的單一時間線）；hosted `ci-full`（PG／Playwright）、Google 設計稿與實機仍未驗 |
| UI-05 | `thread`（`transfer`／`transfer-evidence`）、`threadContent`（`audio`/`text`）與 `travelerWork/human`；**原 `voice` 舊群組已於 `FV1-RETIRE-DUPLICATES` 刪除** | J-03、04、15 | `interaction.test.mjs` J-03 改走 `travelerWork/correct`、J-04 改走 `travelerWork/human`；Python `accessibility_assertions.py::assert_without_audio`、`test_without_audio_controls.py`（合成）；`thread-workbench.mjs` `audioLine()` 與受控 WAV 播放（`GET`/`HEAD /content/{event_id}/audio`）及逐字稿獨立讀取 | 轉接本身仍無自動和解（須主動觸發 `transfer-evidence` 查核）；hosted `ci-full`（PG／Playwright）、真實通話、外部授權核發端與實機無音訊操作仍未驗 |
| UI-06 | `workspace` 支援 `verify`（未連結驗身）；`traveler` 保留 `accept/payment-handoff/payment-return`；`travelerWork` 支援 `human/ask/correct/attach/resume/reopen` 與 `travelerContent` 按需正文查閱 | J-02、03、05、08 | `FV1-UI-TRAVELER`（F5 方案 A）：`interaction.test.mjs` 拒收 `groups.traveler` 假選項；`test_traveler_conversation.py`、`test_traveler_work_pg.py`（PG）、`workbench_decisions.test.mjs`、`test_client.py`（Python→Node 正式 WSGI）與 `FLOW-01`/`TOUCH-FLOW` 覆蓋驗身、詢問、更正、補件、文字語音接續、本人正文與撤權清理 | 隔離 PG／三瀏覽器 `ci-full` 待跑；真實 OTP／檔案上傳／麥克風 WebRTC、Google 設計稿與實機未驗 |
| UI-07 | 旅客端 `traveler`（`bookings/{id}/{challenge,confirm,payment-handoff,payment-return}`）；**原 `quote` 舊群組已於 `FV1-RETIRE-DUPLICATES` 刪除** | J-02、03、05、06、07、09 | `interaction.test.mjs` J-05 改走 `traveler/accept`（`POST /v1/bookings/{id}/challenge` → `/confirm`）；`FV1-UI-TRAVELER`：`test_booking.py`、`workbench_decisions.test.mjs` 驗 `BookingQuote`、鎖後到期、來源與付款交接剝離；`FLOW-01`/`TOUCH-FLOW` 納入 `test.step` | `FV1-UI-MERCHANT` 詢價按鈕、真實供應商與三瀏覽器 CI 待驗 |
| UI-08 | 旅客端 `traveler`（`bookingSummary` 組合分項、幣別量尺、前版差額與期限）與商家 `work`（`GET /v1/workbench/works/{id}/status`）；**原 `package` 舊群組已於 `FV1-RETIRE-DUPLICATES` 刪除** | J-06、07、09 | `interaction.test.mjs` J-09 改走 `traveler/accept`（`kind: 'agency'` 含 2→3 版換價重簽與 `travelerWork` 部分確認）；`session.mjs` 改開 `work`；`test_booking.py`、`test_client.py::test_traveler_consents_to_revised_agency_package`、`workbench_decisions.test.mjs`、`test_managed_package.py`／`test_application_journey.py`（收集） | 隔離 PG、Playwright 組合頁面、四供應商真實回執待驗 |
| UI-09 | `traveler`（`refunds/{id}/{challenge,confirm}`）、`travelerWork`（`reopen` → `POST /v1/journeys/{id}/complain`）與商家 `work`（`follow-up`/`resolve`）；**原 `aftercare` 舊群組已於 `FV1-RETIRE-DUPLICATES` 刪除** | J-05、07、08、10 | `interaction.test.mjs` J-07 改走 `work/follow-up`、J-08 改走 `travelerWork/reopen`、J-10 改走 `traveler/accept`（`purpose: 'refund'`）；`test_complaint_grants.py`（14/14）、`test_managed_refunds.py`、`test_traveler_complaint.py`、`test_client.py`、`workbench_decisions.test.mjs` | 隔離 PG／三瀏覽器 `ci-full`、真實金流通知與實機待驗 |
| UI-10 | `works` 清單與 `work/schedule` | J-11 | 依目前分項、控制序號及角色調整排程。重讀與原鍵核對見第五輪 | 正式發布由外部查回判定 |
| UI-11 | `work/{input,request-decision,stop,follow-up,resolve,schedule,observe,take-over,return-to-ai,submit}`；`SUBMITTING/RECEIVED/CHECK_ORIGINAL`（**已刪除零呼叫 `work.verify`/`work.report`**） | J-03、04、05、06、07、08、09、10、11、12、13、15、16 | `interaction.test.mjs` J-11 走 `work/stop`、J-15 走 `work/take-over`（均改經 `fetchSession` 正式 HTTP 路徑）；`test_client.py::test_application_client` 驗 `input` → `request-decision`；`thread_timeline.test.mjs` 覆蓋完整接手→回覆→交還序列 | 無工作詳情頁的分項結果呈現；非真實停復操作或實機 UI runtime |
| UI-12 | `decision/choose`（`POST /v1/bookings/{id}/{challenge,approve}` 或 `/refunds/{id}/{challenge,decide}`）；`work/{request-decision,submit}`（**已刪除零呼叫 `decision.clarify`/`decision.alternative`**） | J-06、07、09、10、11、12、15 | `interaction.test.mjs` J-06 改經正式 `/v1/bookings/d/challenge` → `/approve`（含缺欄拒收、401/403 與換版清草稿）；`test_client.py::test_application_client` 驗 nonce 與 payload hash 綁定；`test_mobile_decision_controls.py`（合成） | 無決策卡 DOM、實機小螢幕與觸控驗證 |
| UI-13 | `metrics`（`GET /v1/metrics`、`GET /v1/metrics?start=...&end=...`；`PARTIAL`／`SOURCE_FAILED` 投影，詳見「第十輪 FV1-UI-OPERATIONS」） | J-12、13 | `interaction.test.mjs` `J-12` 正常／來源中斷（成本缺口、零值、期間篩選與過時動作拒收）、新查詢先完成覆蓋防呆；`workbench_decisions.test.mjs`、`test_client.py::test_operational_views`、`api.spec.mjs`（`FLOW-01`/`TOUCH-FLOW`） | 瀏覽器 CI（PG 16 + 三引擎）、Google 設計稿、實機與真實資料源待驗 |
| UI-14 | `metrics/plan`（`POST /v1/metrics/plan`）與 `work/{request-decision,submit}`（改善商業決定）；**原 `plan` 舊群組已刪除**（詳見「第十輪 FV1-UI-OPERATIONS」） | J-12、13 | `interaction.test.mjs` `J-13` 改善交辦（原工作查回與 409 版本失效、欄位竄改與舊 `plan` 群組拒收）；`workbench_decisions.test.mjs`、`test_client.py::test_improvement_views`、`api.spec.mjs::operationsFlow`（桌面鍵盤、320px 鍵盤／觸控） | 瀏覽器 CI（PG 16 + 三引擎）、Google 設計稿、實機與真實供應商授權待驗 |
| UI-15 | `work/observe`（`GET /v1/workbench/works/{id}/status`、`POST /v1/metrics/observe`）；**原 `outcomes` 舊群組已刪除**（詳見「第十輪 FV1-UI-OPERATIONS」） | J-12、13 | `interaction.test.mjs` 拒收已刪除的 `outcomes` 群組；`workbench_decisions.test.mjs`、`test_client.py::test_booking_work_detail_displays_fees_and_scale`、`test_recovery_operations.py::test_work_trace_retains_original_fee_scale_and_bigint`、`api.spec.mjs::operationsFlow`（`EXTEND`→`STOP`） | 瀏覽器 CI（PG 16 + 三引擎）、實庫並行鎖、Google 設計稿、實機與真實成效比較待驗 |
| UI-16 | `onboarding/onboard`（`RECONCILE_SOURCE`／`REFRESH_QUESTIONS`／`REPLAY_SOURCE`／`WITHDRAW_SOURCE`，經 `GET /v1/onboarding`、`POST /v1/onboarding/commands`）；**原 `knowledge` 舊群組已刪除**（詳見「FV1-UI-MERCHANT」） | J-01、02、14 | `interaction.test.mjs` 受管來源投影、限期補充與題庫衝突（驗 `REFRESH_QUESTIONS`、`VERTICAL_CONFLICT`、過期版本與舊 `knowledge` 群組拒收）；`test_merchant_knowledge.py`、`test_onboarding_question_bank_wiring.py`、`workbench_decisions.test.mjs`、`api.spec.mjs`（`merchantDocuments`） | 瀏覽器 CI（PG 16 + 三引擎）、Google 設計稿、實機與真實檢索／模型引擎待驗 |
| UI-17 | `onboarding/onboard`（`SOURCE`、`RECONCILE_SOURCE`／`WITHDRAW_SOURCE`／`REPLAY_SOURCE`／`REFRESH_QUESTIONS`，強制 `expected_version` 與 `reason <= 500`）；**原 `source` 舊群組已刪除**（詳見「FV1-UI-MERCHANT」與「FV1-UI-MERCHANT-DEV-8」） | J-02、05、12、14 | `interaction.test.mjs` 拒收舊 `source` 群組、`checkLostIndexResponse`／`documentContract`／`documentSelection` 與收據驗版；`workbench_decisions.test.mjs`（`checkLostDocument`／`documentControls`）、`test_merchant_knowledge.py`、`api.spec.mjs`（`merchantDocuments`） | 瀏覽器 CI（PG 16 + 三引擎）、Google 設計稿、實機與真實外部來源／供應商清除證據待驗 |
| UI-18 | `onboarding/onboard`（`UNDERSTAND`／`SELECT`／`CONFIRM` 服務責任關聯，搭配 `ONBOARDING_NON_TEXT_FIELDS` 禁文字確認，及 `PREVIEW_TERM`／`SAVE_TERM`／`CHECK_TERM`／`WITHDRAW_TERM` 限期補充）；**原 `relationships` 舊群組已刪除**（詳見「FV1-UI-MERCHANT」） | J-01、02、06、08、09、14 | `interaction.test.mjs` 拒收舊 `relationships` 群組與 `ONBOARDING_NON_TEXT_FIELDS` 文字確認、驗 `PREVIEW_TERM`／`SAVE_TERM` 過期版本拒收；`test_merchant_terms.py`、`workbench_decisions.test.mjs`、`api.spec.mjs` | 瀏覽器 CI（PG 16 + 三引擎）、Google 設計稿與實機待驗 |
| UI-19 | `connection/{pause,renew}`（`GET /v1/connection`、`POST /v1/connection/{pause,renew}`；`CAPABILITY_UNAVAILABLE`，詳見「FV1-UI-MERCHANT」） | J-01、03、11、16 | J-16：`connection/renew`；**第三輪**：`thread-workbench.mjs` 的 `CHECK_ORIGINAL` 期間停用所有可寫操作、僅留 `recheck`／`logout`（§467-470），搭配伺服器端 `lease-evidence`／`transfer-evidence` 唯讀查核動作（`services/application/threads.py`）在重新連線後自動或人工觸發核對並解除卡住，是「恢復流程」的另一組具體 DOM-stub 證據 | 無能力矩陣總覽畫面；恢復流程現有 Thread 範圍內的 DOM-stub 證據，仍缺真實帳號權限、PBX／語音 Gateway 的真實收據 |
| UI-20 | `rules/{preview,save,pause,resume,withdraw}`（`GET /v1/rules`、`POST /v1/rules/{preview,save,pause,resume,withdraw}`，詳見「FV1-UI-MERCHANT」） | J-01、10、11、14、16 | `interaction.test.mjs` 走正式 `/v1/rules` 與 `/v1/rules/{preview,save,pause,resume,withdraw}`（現行已無舊通用「未授權 `refund`」群組測法），覆蓋 `available_views` 權限門檻與未授權零請求、預覽跨版本重疊段與敏感欄位／跨店拒收、明確勾選批准同版、衝突暫停／恢復、到期／排定撤回、寫後重讀換版防呆與切店 `X-Store-Snapshot`；`workbench_decisions.test.mjs`、`test_client.py`、`api.spec.mjs` | 瀏覽器 CI（PG 16 + 三引擎）、Google 設計稿與實機待驗 |
| UI-21 | `settings/{permissions,recover,notifications,export}`（`GET /v1/settings`、`POST /v1/settings/{permissions,recover,notifications,export}`，詳見「FV1-UI-MERCHANT」） | J-03、14、15、16 | `interaction.test.mjs` 走正式 `/v1/settings` 與 `/v1/settings/{permissions,recover,notifications,export}`，驗 `available_views` 門檻並拒收已移除舊動作、成員權限／交接／到期、匯出保存期限與用途授權、費用與沖回量尺、本人通知偏好確認與回覆中斷重查、切店 `X-Store-Snapshot`；`workbench_decisions.test.mjs`、`test_client.py`、`api.spec.mjs` | 瀏覽器 CI（PG 16 + 三引擎）、Google 設計稿與實機待驗 |
| UI-22 | `support/{inspect,reconcile,resend}`（`GET /v1/support`、`GET /v1/support?task_id=...`、`POST /v1/support/{inspect,reconcile,resend}`，詳見「第十輪 FV1-UI-OPERATIONS」） | J-04、16 | `workbench_decisions.test.mjs`（維運清單、原操作查核／補送、來源與費用投影、`STALE_TASK`、支援票 `inspect` 與 `checked_at: null`）、`test_client.py::{test_original_operation_controls,test_operational_views}`、`test_recovery_operations.py::test_support_login_cannot_borrow_merchant_authority`、`api.spec.mjs::operationsFlow`（桌面鍵盤、320px 鍵盤／觸控） | 瀏覽器 CI（PG 16 + 三引擎）、未於瀏覽器單獨覆蓋之變體（見「第十輪 FV1-UI-OPERATIONS」UI-22 列）、Google 設計稿與實機待驗 |
| UI-23 | `search`、`notifications`、`link` | J-04、16 | 以 `mark-read` 或 `snooze` 註記本人狀態，返回原通知或搜尋列。請求與重連見第五輪 | 收件人回執另計 |

## J-01～16 對照

`interaction.test.mjs` 已改由 `application(fetchSession)` 走正式 HTTP 路徑，沒有任何假領域注入；
`formalJourneys` 迴圈涵蓋 **11 條旅程**（`J-02`–`J-11`、`J-15`）各兩案（正常與 HTTP 503 例外），
另有 `J-01`、`J-12`、`J-13`、`J-14`、`J-15`（`thread/reply`）與 `J-16` 的獨立正式路徑測試。
每列只證明控制器透過 `fetchSession` 將請求送往正式端點一次、附帶 `Idempotency-Key`（及必要之
`X-Approval-Nonce`）、處理回應或進入 `CHECK_ORIGINAL` 且 stale token 不可再次提交；仍非真實
DB、worker、供應商或瀏覽器執行結果。

| 旅程 | Node 實測 route／action | Python 合成斷言（均為 NOT RUN） | 未證明的必要部分 |
| --- | --- | --- | --- |
| J-01 | `onboarding/onboard`（`GET /v1/onboarding`、`POST /v1/onboarding/commands`：`START`／`CONFIRM_VERTICAL`／`SYNC_VERTICAL`） | `journey_assertions.py::assert_j01` | 真實來源、範圍、能力與演練／啟用 |
| J-02 | `travelerWork/ask`（`POST /v1/traveler/works/{id}/ask`，原 `conversation/unlink` 已刪除） | `contact_journey_assertions.py::assert_j02` | 渠道收件、身分驗證、查單與對客送達 |
| J-03 | `travelerWork/correct`（`POST /v1/traveler/works/{id}/correct`，原 `voice/interrupt` 已刪除） | `contact_journey_assertions.py::assert_j03`；無音訊另見 `accessibility_assertions.py::assert_without_audio` | 語音媒體、舊操作查核、真實轉錄與重新報價 |
| J-04 | `travelerWork/human`（`POST /v1/traveler/works/{id}/human`，原 `voice` 群組已刪除） | `contact_journey_assertions.py::assert_j04` | 斷線、真人接通 receipt、回撥與通知 |
| J-05 | `traveler/accept`（`POST /v1/bookings/{id}/{challenge,confirm}`，原 `quote/consent` 已刪除） | `fulfillment_journey_assertions.py::assert_j05` | 住宿庫存／付款、預訂與行前通知 |
| J-06 | `decision/choose`（`POST /v1/bookings/d/{challenge,approve}`，已移除 `alternative`/`clarify`） | `fulfillment_journey_assertions.py::assert_j06` | 交通供應、期限、替代方案與旅中異動 |
| J-07 | `work/follow-up`（`POST /v1/journeys/{id}/complain`，原 `aftercare/change` 已刪除） | `fulfillment_journey_assertions.py::assert_j07` | 天候、場次、名額與接送的正式來源結果 |
| J-08 | `travelerWork/reopen`（`POST /v1/journeys/{id}/complain`，原 `aftercare/redeliver` 已刪除） | `fulfillment_journey_assertions.py::assert_j08`；`test_j08_contact_denial.py` | 票券發行／送達 receipt、聯絡驗證 |
| J-09 | `traveler/accept`（`kind: 'agency'` 含換價重簽，原 `package/consent` 已刪除）；`FV1-UI-TRAVELER` `bookingSummary`／`test_booking.py`／`test_client.py::test_traveler_consents_to_revised_agency_package` | 既有 `assert_j09` 缺；新增 `workbench_decisions.test.mjs` 組合改版、換幣負差額與 `hold_until` DOM 測試 | 隔離 PG 實跑、Playwright 組合頁面（目前雙角色瀏覽器流程僅含單項）與四供應商真實回執未驗 |
| J-10 | `traveler/accept`（`purpose: 'refund'`，`POST /v1/refunds/{id}/{challenge,confirm}`，原 `aftercare/cancel` 已刪除） | `aftercare_journey_assertions.py::assert_j10`；`test_complaint_grants.py`（14/14）、`test_managed_refunds.py`、`test_traveler_complaint.py`、`test_client.py`、`workbench_decisions.test.mjs` | 隔離 PG、真實金流通知與 hosted 三瀏覽器 `ci-full` 待驗 |
| J-11 | `work/stop`（`GET /v1/workbench/works/{id}/status`、`POST /v1/workbench/works/{id}/stop`） | `journey_assertions.py::assert_j11`；`recurring_authorization_assertions.py::assert_recurring_authorization` | 跨渠道寫入、UNKNOWN 查回、人工回報與停止的實際 side effect |
| J-12 | `metrics`（`GET /v1/metrics`） | `improvement_journey_assertions.py::assert_j12` | Revenue／Profit 來源、成本口徑與成效資料 |
| J-13 | `metrics/plan`（`POST /v1/metrics/plan`） | `improvement_journey_assertions.py::assert_j13` | Operations／Customer 資料、渠道更新及歸因 |
| J-14 | `onboarding`（`POST /v1/onboarding/commands`） | `source_recovery_assertions.py::assert_j14` | 記憶範圍、來源撤回、歷史責任與權限 |
| J-15 | `thread/reply`、`work/take-over`（均改經 `fetchSession` 正式 HTTP 路徑） | `journey_assertions.py::assert_j15`；`handoff_revocation_assertions.py::assert_handoff_revocation` | 核心序列已有 `thread_timeline.test.mjs`／`thread_workbench_dom.test.mjs` 的 Node DOM-stub 證據；真人實際操作與真實語音／PBX 轉接收據仍未驗 |
| J-16 | `connection/renew` | `source_recovery_assertions.py::assert_j16` | 帳號／授權恢復、費用紀錄、受影響工作接續 |

## 可重跑的操作判定

下列步驟是對現有合成觀測的可重跑檢查；不是瀏覽器操作腳本。執行時不啟動服務。

| 需求 | 步驟 | 預期結果 | 覆蓋界線 |
| --- | --- | --- | --- |
| 手機決策（UI-12） | `python3 -m pytest tests/full_v1_interaction/test_accessibility_assertions.py tests/full_v1_interaction/test_mobile_decision_controls.py -q` | 有效控制項可操作；授權到期、切店或晚到結果後，決策內容與 controls 清空 | 合成 trace，無 viewport、DOM、觸控或螢幕閱讀器 |
| 鍵盤焦點（UI-03/12） | `python3 -m pytest tests/full_v1_interaction/test_accessibility_assertions.py tests/full_v1_interaction/test_draft_focus_identity.py -q` | 關閉後回 trigger 或 fallback；通知晚到不搶草稿焦點 | 合成 focus target，非真實 tab order／瀏覽器焦點 |
| 無音訊操作（UI-05） | `python3 -m pytest tests/full_v1_interaction/test_accessibility_assertions.py tests/full_v1_interaction/test_without_audio_controls.py -q` | `audio_available=False` 時仍見文字 transcript、結果及「查核保留」；通話結束不標完成 | 無音訊裝置／轉錄、沒有真實 player 或輔助科技 |
| 縮放（V1-AT-060） | 在桌面及窄螢幕各開啟必要決策、鍵盤操作和無音訊替代；瀏覽器縮放依序設為 `100%`、`200%`、`400%`，重做選項檢閱／送出或返回 | 原因、證據摘要、完整選項與目前焦點仍可辨識及操作；不以水平捲動或只靠顏色隱藏資訊 | Chromium、Firefox 與 WebKit 等效重排已執行（[ZOOM-100／200／400](../../verification/workbench-browser/README.md)），涵蓋接手確認。瀏覽器縮放功能與實機仍為 **NOT RUN** |
| 旅程正式路徑與據點規則（J-01～16） | `node --test tests/full_v1_interaction/interaction.test.mjs` | `formalJourneys` 11 條旅程（J-02～11、J-15）各 2 案（正常／HTTP 503）及 J-01／12／13／14／15／16 獨立案例經 `application(fetchSession)` 走正式 HTTP 路徑，驗證單次送出、`Idempotency-Key`、`CHECK_ORIGINAL`、舊 token 失效及淘汰群組／動作拒收 | 僅以 `fetchSession` 模擬網路邊界，非真實 HTTP service／DB／browser／外部 connector；完整工作台 DOM 與 WSGI 往返另見 `workbench_decisions.test.mjs`、`thread_workbench_dom.test.mjs` 與 `test_client.py` |
| Thread 工作台 DOM（UI-04/05/11/19、UCV-10） | `node --test tests/full_v1_interaction/thread_workbench_dom.test.mjs tests/full_v1_interaction/thread_timeline.test.mjs` | claim/reply/transfer/release 按鈕真的呼叫 `submit()`；焦點回 trigger 或 `tabindex="-1"` 備援；`CHECK_ORIGINAL` 期間停用可寫操作；無音訊時顯示具體原因文字 | Node 手造 DOM 替身（字串比對 `innerHTML` 取得 id，非真實 DOM tree／CSS／事件派送，見 `thread_workbench_dom.test.mjs:1-38`）；**不是瀏覽器、裝置、viewport 或縮放證據** |

## UCV-10／UCV-11 差距與證據狀態

| 規格項 | 現有靜態依據 | 本卡結論 |
| --- | --- | --- |
| UCV-10 統一真人工作台與 Timeline | 第一、二輪：`Interaction` 有 `take-over/return-to-ai`、草稿隔離與 `back()`；`assert_j15` 模擬 owner 競爭。**第三輪新增**：`clients/full_v1/thread-workbench.mjs`（1068 行）＋`thread-workbench.html` 把 `timeline_projection` 的 header／sessions／events／operations 投影成真的 DOM，claim/reply/transfer/release 按鈕直接接回既有 `Interaction.submit()`，`thread_workbench_dom.test.mjs`（2391 行，39 項）與 `thread_timeline.test.mjs`（803 行，29 項）以 Node DOM-stub／adapter 層驗證 | **部分完成，仍非最終驗收**：真的 Timeline／header／claim-reply-transfer-release DOM 元件、電話轉接 connected evidence（`connection_status` 徽章＋`transfer-evidence` 查核結果，`renderSession()`／`renderTransferReceipt()`）、role／purpose（`identity.status/method`、引用 `source.purpose`）及 retention 相關原因文字（`REDACTED`／`EXPIRED`）**已存在且為顯示用途**——但這些是唯讀呈現，不是可互動的 consent 控制項（沒有錄音同意的開關 UI）。事件正文／逐字稿文字端點（原第三輪已知缺口）已於 `FV1-UI-THREAD-CONTENT` 接通 `/v1/threads/{id}/content/{event_id}/{text|audio}`。第三輪只有 Node 手造 DOM 替身。後續已在 Chromium、Firefox 與 WebKit 以合成 API 驗證版面重排、等效縮放、鍵盤流程與可見焦點（[紀錄](../../verification/workbench-browser/README.md)），裝置與真實 API 仍是「未執行」 |
| UCV-11 跨渠道 E2E 與競態／故障 | J-01/J-11/J-15 合成序列及 `interaction.test.mjs` 的 11 條正式路徑旅程迴圈（各兩案，由 `fetchSession` 走正式路徑）及 J-01／12／13／14／15／16 獨立測試；第三輪疊加 `thread_timeline.test.mjs` 的 claim／take-over／reply／轉接未接／release／return-to-ai 端對端序列與 25 輪 Codex 獨審重現案例 | **未完成／待同版整合驗收**：沒有同 SHA DB migration、API/worker log、channel event ID、provider／operation receipt；`/v1/context` 已回傳 `actor_id`，但既有弱證據 fencing 本身仍不比對 `actor_id`（見 J-15 列），`transfer` 仍無可查核收據（只能由真人主動觸發 `transfer-evidence` 查詢，不是自動和解）。不得用本地 unit/DOM-stub pass 認列 12 項情境 |
| V1-AT-047（手機必要事項） | 規格 §11.3：手機可看原因、證據摘要及作出具體決定；現有合成 `assert_mobile_decision` 有同三類欄位。第三輪核對：`thread-workbench.html` 僅有一個 `@media (max-width:30rem)` 寬度斷點（按鈕改滿版），`thread-workbench.mjs`／`thread_workbench_dom.test.mjs` 全文無 `viewport`／`matchMedia`／窄螢幕渲染斷言（已查證：grep 無結果） | **未認列／NOT RUN**：實機以手機開啟必要決策，核對原因、證據摘要及選項完整可見並可作出一項具體決定；合成 trace 之外，工作台的 320／390 px 重排與接手確認已有三種瀏覽器引擎的模擬（[RWD 案例](../../verification/workbench-browser/README.md)），但不含決策卡、觸控或真實決策結果，不能認列本項 |
| V1-AT-060（鍵盤、手機、縮放、無音訊） | 規格 §11.3；合成 `assert_keyboard_focus`、`assert_mobile_decision`、`assert_without_audio`；本文件的 100/200/400% 步驟。第三輪新增：`thread-workbench.mjs` 的 `focusAfterRender()` 把關閉後焦點回 trigger／消失時回 `tabindex="-1"` 備援標題接成真的呼叫，`thread_workbench_dom.test.mjs` 以 DOM-stub 驗證兩種情境；`audioLine()` 把無音訊／不可播放時的文字替代接成真的 DOM，同檔驗證 7 種 `access_status` | **部分完成，實機仍 NOT RUN**：鍵盤流程、可見焦點、100／200／400% 等效重排與無音訊操作已有 DOM 替身與瀏覽器引擎模擬兩層證據（[紀錄](../../verification/workbench-browser/README.md)）。實體手機、瀏覽器縮放功能與輔助科技沒有證據，本項不認列通過 |

## 退修修正與複驗（候選 `469fd81a4270dbd1460731b27e88f827533ed82d`）

| Finding／驗收項 | 原始碼／規格依據與修正位置 | 舊版問題 → 修正版結論 | 命令、結果與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| ① V1-AT-047／060 的手機、鍵盤、縮放與無音訊 | 規格 `google-design-specification.md` §10.2、§11.3（V1-AT-047、060）；本文件「可重跑」及 UCV 表 | 舊候選無縮放操作／倍率，且將 047／060 合併成真人接手或外部語音待驗；修正版分列 047 的手機原因／證據摘要／決策，及 060 的鍵盤／手機／100%・200%・400% 縮放／無音訊 | 本文件靜態逐列核對；browser 實機命令不在 VM 執行，結果 `NOT RUN` | 沒有 DOM、代表尺寸、browser、裝置、audio 或輔助科技；不得認列驗收 |
| ② UI-01～23 與 J-01～16 Node 映射 | `tests/full_v1_interaction/interaction.test.mjs:26-96` 的 `journeys` loop；本文件兩張對照表 | 舊候選以規格關聯寫成 J loop 覆蓋（例如 J-11→UI-10、J-04→UI-03/UI-22）；修正版逐列列出唯一實測 route/action，其他標為規格關聯、非 J loop 或未測 | `node --test tests/full_v1_interaction/interaction.test.mjs`；結果見本文件「本次執行結果記錄」 | injected domain；非 23 UI runtime／browser／外部 connector |
| ③ Python 檔名與合成斷言範圍 | `test_without_audio_controls.py`；`contact_journey_assertions.py::assert_j02-04`、`fulfillment_journey_assertions.py::assert_j05-08`、`aftercare_journey_assertions.py::assert_j10`、`improvement_journey_assertions.py::assert_j12-13`、`source_recovery_assertions.py::assert_j14/j16` | 舊候選引用不存在的 `test_without_audio.py`，且未逐條標記合成 assertion；修正版改正檔名並在 J 表分列每個函式／J-09 缺件 | `python3 -m pytest tests/full_v1_interaction -q`；本 VM 結果 `NOT RUN`（缺 `pytest`），不得以讀碼當 pass | 合成 trace 不呼叫正式 UI／API；本 VM 無 pytest，未安裝替代依賴 |

## 第二輪退修修正與複驗（候選 `5d99886caac8675ae4f2273c26fdfd34843edf32`）

本節保留上一節候選 `469fd81a4270dbd1460731b27e88f827533ed82d` 的定位，再針對
`5d99886caac8675ae4f2273c26fdfd34843edf32` 的同一張 UI 表複驗。修正邊界僅為本文件
的「規格旅程關聯」與「Node 實測」文字；不修改 `clients/` 或 `tests/`，也不把非 J
loop 的群組測試擴稱為完整旅程或可渲染 UI 證據。

| Finding／驗收項 | 舊候選精確定位與實際路徑 | 本次修正／複驗結論 | 命令、結果與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| ②a 非 J loop route/action 被標為「未測」 | `5d99886` 的本檔 UI-06、10、15、16、18、20～22（舊 L36、40、45、46、48、50～52）稱未測；但 `interaction.test.mjs:269-292` 逐項呼叫 `Interaction.open`→`edit`→`submit`（`clients/full_v1/interaction.mjs:126,193,203,228`）→`application.mjs:151` injected `domain.command`，並驗必要欄位、未授權 action、`body`、`version` | 改列實測 `traveler/ask`、`works/schedule`、`outcomes/recalculate`、`knowledge/correct`、`relationships/report`、`rules/preview`、`settings/dispute`、`support/open`；保留它們是**非 J loop**，不推論對應 J 全旅程、23 UI、HTTP 或 browser | `node --test --test-name-pattern='其餘群組可讀寫' tests/full_v1_interaction/interaction.test.mjs`；本輪結果見「本次執行結果記錄」 | injected domain；未跑真實 HTTP／DOM／裝置／外部渠道 |
| ②b UI↔J 規格集合失準 | `5d99886` 的 UI-04 漏 J-06、UI-12 漏 J-10，UI-11 以 `J-03～16` 多列 J-14；權威來源為 `google-design-specification.md` §8 的 J-06 L644、J-10 L712、J-14 L780 與完整 16 條「對應畫面」集合 | UI-04 改含 J-06；UI-12 改含 J-10；UI-11 改為 J-03、04、05、06、07、08、09、10、11、12、13、15、16，明確排除 J-14。其餘 20 列反向以 §8 逐列核對 | 文件靜態反向比對 §8 的 16 組集合與本表 23 列；結果見「本次執行結果記錄」 | 這是規格映射完整性；不是 UI／旅程完成證據 |
| ②c 047／060 章節引用 | `5d99886` 的本檔 UCV 表與上輪修正表曾指 `§11.2`；`google-design-specification.md:978` 起為 §11.3，V1-AT-047/060 在 L1031、L1044 | 對應表及上輪修正表一律改為 §11.3；§10.2 保留為操作／可及性設計要求的來源 | 文件靜態核對規格標題與行號；結果見「本次執行結果記錄」 | browser／實機檢查仍為 `NOT RUN` |

## 本次執行結果記錄

原設計基線為 `origin/dev` 的 `61c0ff952063e26030b0a564e5817e04431f4393`。下列
Node 與 repository checks 已在本輪退修文件寫入後重新執行；最終 candidate SHA 以
交接時 Git 的完整 SHA 為準。

| 檢查 | 命令／版本 | 結果 | 證明與限制 |
| --- | --- | --- | --- |
| 第二輪最小重現 | `node --test --test-name-pattern='其餘群組可讀寫' tests/full_v1_interaction/interaction.test.mjs` | `PASS`，exit 0，1 pass／0 fail | 直接覆蓋第二輪退修所列八個 non-J route/action 的 read／缺欄拒絕／未授權拒絕／`edit`／`submit`／`body`／`version`；不含完整旅程或 UI runtime |
| Node controller 旅程 | `node --test tests/full_v1_interaction/interaction.test.mjs`；Node 既有系統版本 | `PASS`，exit 0，48 pass／0 fail（第二輪修正後重跑） | 每條 J-01～16 各有正常與例外 injected-domain case，另有切店、焦點、stale token、UNKNOWN 與 route 測試；不含 UI runtime／外部 I/O |
| adapter→WSGI 操作契約 | `/tmp/fv1-recovery-canary-review-venv/bin/python -m pytest tests/full_v1_interaction/test_client.py::test_application_client -vv`；Python `3.12.3`、pytest `8.3.4`、psycopg `3.2.3`、Node `v24.22.3` | `PASS`，exit 0；`test_application_client` 1 passed（執行整份 `test_client.py` 時為 2 passed／23 個既有 `jsonschema.RefResolver` deprecation warnings） | Node adapter 經 Python `call()` 直接進 WSGI，驗證範圍見 [application review](application-review.md)；非 listener、production repository、DB 或 UI。系統 `/usr/bin/python3` 沒有 pytest，故不把無 venv 命令列為通過 |
| Node journey 重跑（pytest wrapper 為 `test_interaction_journeys`） | `node --test tests/full_v1_interaction/interaction.test.mjs`；Node `v24.22.3` | `PASS`，exit 0，48 pass／0 fail；同一輪以 pytest 跑 `test_interaction_journeys` 亦為 1 passed | injected domain 層；不是 adapter→WSGI、HTTP service、browser 或外部 connector |
| 文件連結、原始檔與 prototype syntax | `python3 scripts/validate_repository.py` | `PASS`，exit 0；12 original files、1091 local links、5 JavaScript syntax checks（本輪重跑） | 此檢查明示不驗 browser UI、accessibility、DB、backend、external provider 或 deployment |
| UI/J 編號靜態核對 | 本文件兩張對照表及 `google-design-specification.md` §7、§8 | `PASS`（人工逐列比對） | UI-01～23 與 J-01～16 全列；這是文件完整性，不是畫面或旅程驗收 |

Google 設計、真實連結／尺寸／設計版本、browser、裝置、audio、DB、API、worker、
provider 和正式驗收仍為 `NOT RUN`，需由擁有相應環境的後續工作留下同 SHA 證據。

## DEV-2 補驗接回點

本卡新增的 [application review](application-review.md) 已把先前表格沒有逐項列出的
正式 adapter→WSGI 交界拆開：四種非法 proposal 欄位零 `POST`、有效 proposal 的
`WAITING_INPUT`、決策 options、revision／payload hash／nonce／idempotency key 綁定、
提交後 `RUNNING`，以及 partner／traveler 的可讀投影與 traveler 對 merchant work
`DENIED`（明記該次在 adapter `requireAccess` 即攔截，無該次 WSGI GET）。本機 Node
`v24.22.3` 的 controller suite 為 48 pass；具 pytest 的既有 venv 以同一工作樹實跑
`test_application_client`（adapter→WSGI）為 1 passed，整份 `test_client.py` 則由該項與
`test_interaction_journeys`（Node wrapper）構成 2 passed；另直測 WSGI
`test_http_entrypoint.py` 兩項關鍵案例（缺 nonce 403 與旅客投影白名單）為 2 passed。
系統 `/usr/bin/python3` 沒有 `pytest`，所以只有列出完整 venv 路徑的命令可重跑此結果。
相同未變更測試 source 的 #311 hosted validate run `50719979396`（commit
`684c7fc604a9522745b74d9efb6ddc72466c464d`）亦有 `test_application_client`、
`test_interaction_journeys` 各一項 `PASSED`；它僅作歷史 source 參考，並非本卡新候選的
CI（待 PR 推送後執行）。Google 設計、完整 Timeline、實機／browser／裝置、真實 DB／provider
與母卡驗收仍待原卡及後續同 SHA 證據。

## 第三輪：FV1-INTERACTION-TIMELINE 合併後複核

母卡 owner 由 Antigravity 改派 Claude 後，從最新 `origin/dev`（已含 #412
`54922d952c13b8897210ab8b0bb1ad672b54e81b`）接續。本輪只讀取並核對
`clients/full_v1/thread-workbench.mjs`／`.html`、`tests/full_v1_interaction/
thread_workbench_dom.test.mjs`、`thread_timeline.test.mjs` 與
`docs/sd/full-v1-interaction-contract.md` v2.1 節既有內容，更新上方兩張對照表與
UCV-10／11、V1-AT-047／060 差距表的「現有」與「結論」欄；不修改這些檔案本身（屬
`FV1-INTERACTION-TIMELINE` 已合併候選的 write_scopes）。

| 檢查 | 命令／版本 | 結果 | 證明與限制 |
| --- | --- | --- | --- |
| 全部 Node 回歸（含 Thread 工作台） | `node --test tests/full_v1_interaction/*.test.mjs`；Node `v24.22.3` | `PASS`，exit 0，142 pass／0 fail | 含既有 J-01～16、其餘群組與本輪新核對的 `thread_timeline.test.mjs`（29 項）、`thread_workbench_dom.test.mjs`（39 項）；injected domain／Node DOM-stub，非瀏覽器或外部 I/O |
| Python 既有觀測套件（排除需 `psycopg` 的 adapter 測試） | `python3 -m pytest -q tests/full_v1_interaction tests/full_v1/workbench/test_timeline_projection.py --ignore=tests/full_v1_interaction/test_client.py` | `PASS`，exit 0，876 pass（862＋14） | 本機 `/usr/bin/python3` 含 `pytest 8.3.4`，可直接執行；合成 trace／服務層 fixture，非真實 DB |
| adapter→WSGI 操作契約 | `python3 -m pytest -q tests/full_v1_interaction/test_client.py` | **SKIPPED（環境缺件）**：collection error，`ModuleNotFoundError: No module named 'psycopg'` | 本 VM 系統 Python 未安裝 `psycopg`；沿用既有做法，不以缺依賴的失敗結果冒充通過或不通過，留待具完整 venv 的環境重跑 |
| 文件連結、原始檔與 prototype syntax | `python3 scripts/validate_repository.py` | `PASS`，exit 0；12 original files、1266 local links、5 JavaScript syntax checks（本輪新增本文件及既有連結後的連結數上升） | 不驗 browser UI、accessibility、DB、backend、external provider 或 deployment |
| 既有前端回歸（非本卡範圍，確認未受影響） | `node tests/prototype-regression.cjs`；`node tests/workbench_frontend_test.cjs` | `PASS`，兩者 exit 0，分別 18/18、11/11 | 與 `thread-workbench` 無關的既有原型回歸，僅作旁證未被本輪文件變更影響 |
| 手機決策／鍵盤焦點／無音訊（既有合成觀測，確認未退化） | `python3 -m pytest tests/full_v1_interaction/test_accessibility_assertions.py tests/full_v1_interaction/test_mobile_decision_controls.py tests/full_v1_interaction/test_draft_focus_identity.py tests/full_v1_interaction/test_without_audio_controls.py -q` | `PASS`，exit 0 | 合成 trace，無 viewport／DOM／觸控／螢幕閱讀器，與第一、二輪結論一致 |

**本輪未發現可在本卡 `write_scopes` 內修正的可用性缺口**：142 項 Node 測試與 876 項
Python 測試全數通過，無失敗或回歸；`thread-workbench.mjs`／contract.md 已將已知缺口
（`transfer` 無可查核收據、事件正文無可讀端點、`conversation_content_grant` 子系統未
落地）明文記錄並交 Supervisor 協調，均需異動 `clients/full_v1/`、`tests/full_v1_interaction/`
以外的共用服務層檔案（`services/application/http.py`、新 migration），非本卡 `write_scopes`
可獨立修正，故不在本卡重複改動或冒充已修復。真正可修正、且在本卡範圍內的缺口，是本文件
第一、二輪遺留、經第三輪核對仍然不準確的「完全沒有 DOM 證據」表述——已於上方對照表與
UCV 差距表更正為「DOM-stub 證據已存在／手機與縮放仍完全缺席」的精確區分。

**手機（V1-AT-047）與縮放（V1-AT-060）仍是本卡唯一確認的真實缺口**：repo 內沒有任何
真實瀏覽器、裝置或 CSS／viewport 引擎可用（無 `package.json`、無 `node_modules`，未安裝
jsdom／playwright 等），且本次 dispatch 的 VM 限制明示不得啟動瀏覽器或 preview 伺服器；
引入新的 DOM／CSS 模擬套件本身屬新元件，需先依 OSS-02 走版本、授權、成本、測試、退出與
復原核可，不是本卡可在單一輪內靜默新增的依賴。因此這兩項維持誠實記錄為 `NOT RUN`，交
末卡或具瀏覽器／裝置環境的後續任務補齊，而不是降低驗收要求或以合成觀測頂替。

後續註記（2026-12-25）：上段是第三輪當時的狀態。`VOICE-E2E-TRAVEL-01-DEV-52` 已依 OSS-02 加入只作測試用的
Playwright，並在 GitHub 主機完成 Chromium 模擬，`VOICE-E2E-TRAVEL-01-DEV-60` 再加入 Firefox 與 WebKit，
見[驗證紀錄](../../verification/workbench-browser/README.md)。實機部分沒有改變，仍為 `NOT RUN`。

## 第四輪：FV1-UI-WORKSPACE（單一工作台整合，2026-12-27）

> 歷史紀錄。受管選店的原操作歸屬與 401 草稿處理已於第六輪修正，請以第六輪及現行接線契約為準。

基線：`origin/dev` `7c4303f9`（已含 `FV1-APP-SINGLE-ENTRY` PR #572 `f1ac4169` 與 `FV1-UI-WORKSPACE-DEV`
PR #561 `4b47701e`）。本輪將 `80612611..d2a406af` 中屬於 `FV1-UI-WORKSPACE` 的尚缺差異整合至單一
`thread-workbench.html/.mjs`、`application.mjs`、`interaction.mjs`、`forms.mjs` 與後端服務，不納入
未合併鄰近任務（`merchant`、`operations`、`onboarding`）或 `services/publication/*`（由 PR #592
負責）。

### 涵蓋範圍對照（UI／J／V1-AT）

| 編號 | 正式路徑與入口 | 驗證方式（本機模擬 vs 雲端 CI） |
| --- | --- | --- |
| UI-01 / UI-03 | `clients/full_v1/thread-workbench.html`、`thread-workbench.mjs`（`renderHome`、`renderStoreSwitch`、`renderWorks`、`searchFilters`）＋ `GET`/`POST /v1/context`、`GET /v1/workbench/home`、`GET /v1/search` | 本機：`interaction.test.mjs`（55）、`workbench_decisions.test.mjs`（52）、`test_client.py` 語法；雲端 CI：隔離 PG（`test_store_selection.py`、`test_workspace.py`、`test_client.py`）與 Playwright（`workbench.spec.mjs` 320/390/1280 選店重排） |
| UI-10 / UI-12 / J-11 | 服務改版交代（`#proposal-intent` 私有草稿與 `#proposal-merchant` 發布原文）、分次補件、換素材、免素材、重開核對、`request-decision` 重驗 nonce、沿用 DEV-71 決定卡與 `3c538a64` 渠道暫停 `#decisions-paused` 橫幅 | 本機：`tests/workbench_service_test.py`（含 `RightsConfirmationIsPerAsset` PR #561 基線 5/5）、`tests/full_v1_application_views/`、`decision-content.test.mjs`（6/6）、`workbench_decisions.test.mjs`；雲端 CI：`test_application_postgres.py`、`api.spec.mjs` `reviewProposalDraft`（鍵盤與窄屏觸控） |
| UI-11 / J-15 / J-16 | 工作詳情（`renderWork`、`renderProgress`、`renderSchedule`、`renderPeriod`、`renderManual`、`stop`、`schedule`、`REPORT_MANUAL`）與 `GET`/`POST /v1/works/{id}/notifications`（個人 `mark-read`／`snooze` 與收件人回執／完成證據分離） | 本機：`workbench_decisions.test.mjs`、`interaction.test.mjs`；雲端 CI：`test_workspace.py`、`test_notification_center_reconnect.py`、`test_client.py` |
| UI-23 / J-04 | 語音轉接失敗後以本地操作鍵（`localAttempt`）回到原案唯讀跟催（`VOICE_TRANSFER_FOLLOWUP`，`renderTransferFollowup`），拒顯跨店／換通話／換案／過期／無效動作 | 本機：`workbench_decisions.test.mjs`、`thread_workbench_dom.test.mjs`（89）、`thread_timeline.test.mjs`（31）；雲端 CI：`test_thread_http.py`、`test_workspace.py` |
| V1-AT-047 / 048 / 060 | 桌面與窄屏（320/390/1280）鍵盤焦點返回（`focusAfterRender`）、切店／登出／401／403 草稿清空、無水平捲動與重排 | 本機：Node DOM-stub 斷言；雲端 CI：Playwright `workbench.spec.mjs`（`switchStoreReflowed`）與 `api.spec.mjs`（`FLOW-01`、`TOUCH-ENV`） |

### 刪改清單與舊新差異（AI_COLLABORATION_GUIDE §0.7）

- **移除／替代**：
  - `clients/full_v1/thread-workbench.mjs`：移除自由輸入租戶 ID 切店表單（改由受管 `store_choices` 選單或外部已切店核對）、移除舊的 `transferReceiptKey()`（改由包含 `actor_id`、`login_ref`、`store_snapshot` 的 `resourceIdentity()`）、移除重複的未授權商家按鈕顯示。
  - `clients/full_v1/interaction.mjs`：`#fail()` 在 `401`／`SESSION_INVALID` 時改走 `#endSession('EXPIRED')` 徹底清空草稿與重試記憶（修復原本僅 `#reset` 未清草稿的缺口）；切店／補讀換人或快照不符一律撤回並清資料。
  - `tests/full_v1_interaction/workbench_decisions.test.mjs`：移除檔內重複的 `environment()` 替身，改共用 `tests/full_v1_interaction/workbench_dom.mjs`；保留 `thread_workbench_dom.test.mjs`（89）與 `thread_timeline.test.mjs`（31）不變動測試數以滿足固定版回歸核對。
  - `tests/full_v1_application_views/test_work_view_consistency.py`：移除 `warnings.warn`，補上共用摘要／決定卡／`asset_ref` 與無關決定不投影斷言。
- **既有缺陷核對**：
  - `df2f5424`／`bb4b7506`（字串 `"false"` 或空白素材不可進入 `WAITING_DECISION`）：已由 PR #561（`4b47701e`）併入 `origin/dev`，本機重驗 `RightsConfirmationIsPerAsset` 5/5 通過，未重套。
  - `3c538a64`（渠道暫停只影響該筆決定）：後端已隨 `FV1-APP-SINGLE-ENTRY` 併入；本輪補齊 UI `#decisions-paused` 橫幅（引導渠道恢復後重新整理，不誤導重新報價或重新試算）與 DOM 案例。
  - `aaa084a6`（`publication` 週期與排程後端）：已由 `FV1-UI-WORKSPACE-DEV-2` PR #592（`5d14764d`）併入 `origin/dev`；本輪未修改任何 `services/publication/*`、`specs/full_v1/publication/*` 或 `tests/*/publication/*` 檔案。

### 驗證結果分層（待 PR 雲端 CI 回填正式 SHA 與 run URL）

- **已執行（本機離線 VM，`/tmp/venv/bin/python` 含 `pytest` 與 `psycopg`，無 PostgreSQL 服務、無 Playwright／Docker）**：
  - `node --test` 五套：233 pass / 0 fail（`interaction` 55、`thread_timeline` 31、`thread_workbench_dom` 89、`workbench_decisions` 52、`decision-content` 6）。
  - `PYTHONPATH=. pytest -q tests/workbench_service_test.py tests/full_v1_application_views/`：68 pass。
  - `PYTHONPATH=. pytest -q tests/full_v1_interaction/test_node_tap.py tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py`：57 pass。
  - 完整靜態與其餘非 DB 檢查結果見 PR 說明與 CI 回填紀錄。
- **雲端 CI（Draft PR 建立後執行）**：隔離 PostgreSQL 測試（`tests/db/full_v1_application/*`、`tests/full_v1/application/*`、`tests/full_v1_interaction/test_client.py`）與 Playwright `Workbench browser`（`SHAPE-01`、`FLOW-01`、`TOUCH-ENV`、`RWD-320/390/1280`）。
- **明確列為未驗（NOT RUN）**：
  - Google Design 正式視覺稿核准與美學審查（本卡僅維持 UX 2.1 可操作互動與語意結構）。
  - 實體手機裝置與螢幕閱讀器實測。
  - 真實外部供應商、金流、退款與訊息派送（全數使用 mock）。
  - `services/execution/policy.py` 選用已送出任務的停止邊界（非本卡 `write_scopes`）。

### 候選 `d3c916c5` 修復與複驗（AI_COLLABORATION_GUIDE §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `0add4d4c` 退修阻擋｜驗收 3 補齊同案斷線接回與轉接未接 | `tests/db/full_v1_application/test_thread_content_pg.py`（`test_same_case_text_voice_ai_handoff_and_audio_message_distinction`）、`tests/full_v1_browser/api_server.py`（`disconnect_voice`、`reconnect_voice`、`evidence` 排除 `VOICE_TRANSFER_FOLLOWUP`、`facts` 新增 `voice_sessions`/`followup_works`）、`tests/full_v1_browser/api.spec.mjs`（`FLOW-01` 同案 `test.step`） | 舊版 `0add4d4c` 同案流程缺斷線接回與轉接未接，③、⑤ 僅引用他案案例 → 修正版於同一 `case`／`Thread`／`voice_session`（改口後、接手前）走正式 `TravelGateway`／`GatewayStore` 完成 `disconnected`→`DISCONNECTED`→`issue_resume_challenge`＋`reconnect`→`ACTIVE`（無新增案件或通話）與 `request_transfer`→`FAILED_NO_AGENT`→`FAILED`＋原案 `VOICE_TRANSFER_FOLLOWUP`＋未移交案件，每段後重讀時間線、逐字稿與 WAV 錄音 | 本機靜態與非 DB 檢查退出碼 0（`py_compile`、`node --check`、`symtable`、`inspect.signature`、`test_thread_content.py`、`test_thread_capture.py`、`test_node_tap.py`、`validate_repository.py`）；新 SHA 預跑 `ci-full` run ID 與 job 結果見交審摘要 | 真實電信通話、正式授權核發端、Google 設計稿與實體手機仍未驗 |
| `workbench-api-browser` `UndefinedColumn: store_role` | `tests/db/full_v1_execution/_helpers.py`（新增 `organization_admin` 鎖 `61` 安裝 `services/organization/install.sql`、`grant_proposal_operator` 改經該 helper 並斷言 `rowcount == 1`，移除重複定義之 `create_store_case`） | `run 52117311156` job `161153818936` 因未安裝組織擴充失敗；修正版保留 `setup_store(proposal_operator=True)` 預設以支援既有 DB 測試 | 靜態確認與 `d2a406af` 對齊；`test_thread_lease.py` 另已由 PR #581（`5e427bf8`）併入 `origin/dev` | 本 VM 無 PostgreSQL／Playwright，未本機實跑；PG 與瀏覽器待新候選 hosted CI 驗證 |
| `BoundSessions` 缺選店介面（`test_incomplete_directory_does_not_enable_selection` 3 案） | `services/application/threads.py`（`create_application` 內 `BoundSessions.__init__` 轉接 `store_choices`／`select_store`） | 舊版 3 failed (`DID NOT RAISE ValueError`) → 修正版全過 | `/tmp/venv/bin/python -m pytest tests/full_v1/application/ tests/full_v1_interaction/test_client.py -q` → 361 passed, 0 failed（exit 0） | 記憶體替身，非真實登入服務 |
| 回應標頭缺 `Cache-Control`／`nosniff` 與 `run_worker` 缺 `store_snapshot`（`test_store_selection.py` 41 案） | `services/application/http.py`（`Application.__call__` 補 `Cache-Control: private, no-store`、`X-Content-Type-Options: nosniff`；`Application.run_worker` 補 `store_snapshot` 參數與 `_check_snapshot`） | 舊版 `KeyError: 'Cache-Control'` 與 `TypeError: unexpected keyword argument 'store_snapshot'` → 修正版全過 | 同上 pytest → 361 passed, 0 failed（exit 0） | 記憶體替身，非真實 WSGI server／多行程 |
| `_RouteContractWorkbench`／`managed_store` 缺方法與 SQL stub（`test_http_entrypoint.py` 1 案、`test_workspace.py` 4 案） | `tests/full_v1/application/test_http_entrypoint.py`（補 `get_available_cases` 與 `open_tasks` SQL 分支） | 舊版 `AttributeError` 與 `AssertionError: Unexpected SQL` → 修正版全過 | 同上 pytest → 361 passed, 0 failed（exit 0） | 單元／fake conn 層 |
| `exerciseAttention[stale]` 缺 `ERROR` 斷言與 `recheck` | `tests/full_v1_interaction/application.mjs`（補回 `if (mode === 'stale') { assert.equal(ui.state.phase, 'ERROR'); await x.click('recheck'); }`） | 舊版 1 failed → 修正版全過 | 同上 pytest（含 `test_client.py`）→ 361 passed, 0 failed（exit 0） | Node 子行程對記憶體 WSGI |
| 無子任務工作停止後維持 `RUNNING` 及排程 `_store` 延後綁定（`test_application_client`） | `tests/full_v1/execution/memory.py`（`_aggregate_work_unlocked`）、`services/workbench/repository.py`（`stop_work`）、`services/workbench/service.py`（`control_schedule`／`_controls` 解析 `self._store_session or getattr(self._store, "session", None)`） | 舊版 `'RUNNING' != 'CANCELLED'` 及 `Cannot read properties of undefined (reading 'reconcile')` → 修正版全過 | 同上 pytest 361 passed；`workbench_service_test` + `full_v1_application_views` + `full_v1/workbench` + `full_v1/execution` → 191 passed（exit 0）；Node 五套 → 233 pass / 0 fail | `services/execution/policy.py` 不在本卡 `write_scopes`，故在 `repository.py` 與 `memory.py` 補齊停止彙整邊界 |

### 候選 `e54ca992` 整合 `origin/dev`（`324de116`）與剩餘 CI 失敗修復（2026-12-29，Antigravity2）

由 `Antigravity2` 於 `antigravity2/fv1-ui-workspace` 無衝突合併前候選 `origin/antigravity/fv1-ui-workspace`（`e54ca992`）與最新 `origin/dev` `324de116`（含 PR #581 `5e427bf8` `test_thread_lease.py` 修正、PR #592 `5d14764d` `FV1-UI-WORKSPACE-DEV-2`、PR #586 `62d8426d` 選案修正、PR #575 `c5cde669` `FV1-UI-MERCHANT-DEV-3` 與 PR #596 `324de116`）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `0add4d4c` 退修阻擋｜驗收 3 補齊同案斷線接回與轉接未接 | `tests/db/full_v1_application/test_thread_content_pg.py`（`test_same_case_text_voice_ai_handoff_and_audio_message_distinction`）、`tests/full_v1_browser/api_server.py`（`disconnect_voice`、`reconnect_voice`、`evidence` 排除 `VOICE_TRANSFER_FOLLOWUP`、`facts` 新增 `voice_sessions`/`followup_works`）、`tests/full_v1_browser/api.spec.mjs`（`FLOW-01` 同案 `test.step`） | 舊版 `0add4d4c` 同案流程缺斷線接回與轉接未接，③、⑤ 僅引用他案案例 → 修正版於同一 `case`／`Thread`／`voice_session`（改口後、接手前）走正式 `TravelGateway`／`GatewayStore` 完成 `disconnected`→`DISCONNECTED`→`issue_resume_challenge`＋`reconnect`→`ACTIVE`（無新增案件或通話）與 `request_transfer`→`FAILED_NO_AGENT`→`FAILED`＋原案 `VOICE_TRANSFER_FOLLOWUP`＋未移交案件，每段後重讀時間線、逐字稿與 WAV 錄音 | 本機靜態與非 DB 檢查退出碼 0（`py_compile`、`node --check`、`symtable`、`inspect.signature`、`test_thread_content.py`、`test_thread_capture.py`、`test_node_tap.py`、`validate_repository.py`）；新 SHA 預跑 `ci-full` run ID 與 job 結果見交審摘要 | 真實電信通話、正式授權核發端、Google 設計稿與實體手機仍未驗 |
| `test_decision_worker_reconnect[lost-approval]`／`[lost-approval-and-partner-response]` 跨租戶 404 detail 洩露 `work_id` | `services/application/http.py`（`Application._work()` 改為在 `self._journey` 存在時先呼叫 `self._journey(context, work_id, "trace", {}, "")`，再取 `self._workbench.get_work_status`）；回歸測試 `tests/full_v1/application/test_http_entrypoint.py::test_work_status_checks_journey_before_workbench_to_avoid_disclosing_work_id` | `e54ca992`（PR #576 run `52122327420` job `161169937429`）先呼叫 `workbench.get_work_status` 回傳 `no work {id} for this tenant` → 修正後先由 `journey` 拒絕並回傳 `404 WORK_NOT_FOUND`／`"查無工作"`，且未先呼叫 `workbench` | `/tmp/venv/bin/python -m pytest -q tests/full_v1/application/ tests/full_v1_interaction/test_client.py` → 364 passed（exit 0） | 單元回歸已過；PG `test_decision_worker_reconnect` 待新候選 hosted `db-repository-tests` |
| `test_personal_read_survives_reconnect_without_marking_channel_or_work_done` 洩露個人 `work.notification_attention` 事件 | `services/application/journey.py`（`trace()` 的 `work_event` 查詢加上 `AND event_type<>'work.notification_attention'`）；`tests/db/full_v1_execution/_helpers.py`（`organization_admin()` 以 `try...finally` 明確釋放 `pg_advisory_unlock(61)`）；回歸測試 `tests/full_v1/application/test_workspace.py::test_journey_trace_excludes_personal_notification_attention_events` | `e54ca992`（run `52122327420` job `161169937429`）將個人已讀註記事件混入共用 `detail["events"]` → 修正後 SQL 排除 `work.notification_attention` | 同上 pytest → 364 passed（exit 0） | 單元 SQL 檢查已過；PG `test_notification_center_reconnect` 待新候選 hosted `db-repository-tests` |
| `workbench-api-browser` `SHAPE-01`（chromium／firefox／webkit 失敗） | `tests/full_v1_browser/server.mjs`（`#work('status')` 對齊 `Application._work()` 對 `BOOKING` 的回應鍵：`journey.trace()` 鍵 + `status`、`threads`、`publication_tasks`、`available_actions`、`stop_requested`、`reconcile`）；契約測試 `tests/full_v1_interaction/test_client.py::test_browser_fixture_work_status_matches_formal_keys` | `e54ca992`（run `52122327416` job `161169828185`）的 `server.mjs` 仍回傳舊 `WorkbenchService` 欄位（`channels`、`waiting_input` 等），與 `Application._work()` 不符 → 修正後以 AST 核對鍵集合完全一致 | `test_browser_fixture_work_status_matches_formal_keys` 與 `test_browser_fixture_matches_projection` 皆 PASSED（於上述 364 passed，exit 0）；in-memory Node probe 驗證 `thread-workbench.mjs` 對 `server.mjs` 之 `login→openThread→claim→reply→transfer→check-transfer→refresh→release` 流程 | 本 VM 不啟動 Playwright／HTTP listener；真實瀏覽器 `SHAPE-01` 與 `workbench-api-browser` 待 hosted CI |
| PR #592（`5d14764d`）合入後 `test_application_client` 排程 fixture 相容 | `tests/full_v1_interaction/test_client.py`（`publication` fixture 補 `tenant_id=TENANT`、`publication_sources.tenant_id=TENANT` 並 mock `schedule.works.get_work`） | 合併後因 `schedule.load()` 新增 `current_work()` 與 `_source_work_id()` 拋出 `AttributeError: 'object' object has no attribute 'execute'` → 修正後通過 | 同上 pytest → 364 passed（exit 0） | 記憶體 fixture，非真實 PG |
| `test_thread_lease.py` 與 `FV1-UI-WORKSPACE-DEV-2` 相依狀態更新 | 已由 `origin/dev` 內 PR #581（`5e427bf8`）與 PR #592（`5d14764d`）併入；本分支未改動 `tests/db/full_v1_execution/test_thread_lease.py` 或 `services/publication/*` | 舊紀錄標示「不在 `write_scopes`／PR #568 未合併」已過時 → 本表更新為現行狀態 | `git diff --name-only origin/dev...HEAD` 確認全數 39 檔在 `write_scopes` 內 | PG 實跑待 hosted CI |

## 第五輪 FV1-UI-WORKSPACE（2026-12-29）

### 來源與交接範圍

沿用 [PR #576](https://github.com/ajoe734/travel-ai-platform/pull/576) 和原工作台。
接手時遠端是 `e54ca992`，本機 `antigravity2/fv1-ui-workspace` 的 `a331d2b6` 已含該提交、`40d0fe64`、#581、#592。
在指定 `codex/fv1-ui-workspace` 正常合併原歷史及 `origin/dev`，以 `6496f871` 查核先前失敗，
再以 `f00b107e` 同步 #597 的 `5b2e0837`。原本機分支保留，原 PR 只做可快轉的推送。
以 `git log --format='%h %s%n%b' origin/dev..HEAD` 核對本卡提交的實作者標記為 Antigravity、
Antigravity2 和 Codex。未見 Claude 實作或共同署名。Claude 的獨立審查須另依交接的完整 SHA 記錄。

### 舊 PR 首錯與整合提交的 hosted 結果

舊版兩次執行都是 attempt 1，PR head 為 `e54ca992da25c984cd53953db6364a4652edb183`，
實際檢出 `e3a5776676450c60699229a3e7c1378c831d65d0`。下表右欄為整合提交的 **PR 合併結果**，
head 為 `6496f87155b61f144fdc0088ce0bc9df04a65597`，實際檢出 `a0a091d4f03b06fdfda5f2a47188069d29c218a4`。
這批結果早於下方的新增修正。

| 驗收 | 原失敗與修正依據 | 整合提交的檢查 |
| --- | --- | --- |
| ENG-09 | [52122327420／validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/52122327420/job/161169937764) 首錯在 `test_selection_on_the_current_repository` 的 billing export，另有 common.py、AGENTS.md。共 3 失敗、8,712 通過。#586 已對齊動態檔案來源的保守選案，本卡未改選案或斷言。 | [52417014385／validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/52417014385/job/162143090898) 成功，非 DB 8,794 項通過，含六項選案。 |
| PostgreSQL 16 | [52122327420／db-repository-tests](https://github.com/ajoe734/travel-ai-platform/actions/runs/52122327420/job/161169937429) 首錯為 `lost-approval` 跨店 404 回顯工作識別。兩項決定重連、一項個人通知事件、兩項租約失敗，1,694 通過。`Application._work` 先查隔離旅程，`journey.trace` 排除個人註記，#581 修訂租約測資。組織擴充沿用 `_helpers.py` 的鎖 61 與 finally 解鎖。 | [DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/52417014385/job/162143090811) 1,719 項通過，逐筆核對決定重連 3 項、通知重連檔 4 項、租約拒絕重綁 2 項。[遷移與重建](https://github.com/ajoe734/travel-ai-platform/actions/runs/52417014385/job/162143090525) 成功。 |
| 三引擎瀏覽器 | [52122327416／API](https://github.com/ajoe734/travel-ai-platform/actions/runs/52122327416/job/161169828185) 首錯為 Chromium 的 SHAPE-01，合成工作詳情缺 `supply_label` 等正式欄位。Firefox、WebKit 同錯，99 通過、3 失敗。修正 `server.mjs` 的狀態回應，保留完整欄位比較。 | [合成 API](https://github.com/ajoe734/travel-ai-platform/actions/runs/52417014514/job/162143090388) 63/63，[正式 Application 加 PG](https://github.com/ajoe734/travel-ai-platform/actions/runs/52417014514/job/162143090730) 102/102，含三引擎 SHAPE-01。兩組均 0 失敗、0 不穩定、0 略過。 |

### 逐項重現、刪改與本機結果

| 情境 | 正式實作與調整 | 舊版 → 修正版，命令與退出碼 |
| --- | --- | --- |
| 搜尋及清單錯用來源，重複參數擴大範圍 | `Application._rows`、`Workspace.visible`、`WorkbenchService.get_home_view`。移除舊 `Journey.overview`，同案同店且明確關聯原單才命中。清單逐筆驗權後才投影。 | `6496f871` 6 失敗（1）→ `ea687691` 相關 83 通過（0）。`pytest -q tests/full_v1/application/test_workspace.py -k 'silently or offline_journey or before_projecting'` 可重現六案。 |
| 登出、決定、清單與分項 | `Interaction.#endSession` 清除草稿與原文，僅留原鍵查核必要欄位。工作已離開待決定後重新判讀，保留已送出待查核的分項。刪去兩份讀取選項與提交分支，沿用 DEV-71 的 `decisionPanel` 和單一 `submitDecision`。 | `fd99bd85` 的 DOM 5 失敗、49 通過（1）→ `5f35223a` 54 通過（0）。`node --test-reporter=tap tests/full_v1_interaction/workbench_decisions.test.mjs`。 |
| 晚到搜尋重繪新登入 | `thread-workbench.mjs` 的 `guarded` 核對登入世代，舊 200 或 403 均不得清掉新輸入。移除 `mount` 的 domain 參數和沒有呼叫者的返回分支。 | `e7f65629` 觸發多一次 DOM 重繪（1）→ `4af2f387` 同命令 55 通過（0）。 |
| 撤權後仍預載受限紀錄 | 工作詳情、通知、深連結共同通過 `get_work_row` 和 `work.trace` 再讀任務、證據與升級紀錄。移除 `Application` 的平行通知讀取 callback 和據點 session 別名。模擬邊界為資料庫查詢。 | `f00b107e` 三條路徑各多讀四次（1）。`20d18a1b` 繼續追到正式 repository，三案仍各多讀三次（1）。`b6a8663a` 三案與相鄰回歸共 154 通過（0）。`pytest -q tests/full_v1/application/test_workspace.py -k revoked_trace`。 |
| 工作完成條件、版本與期限缺漏 | `_work_summary`、`renderWorks`、`renderProgress`、`renderWork` 讀取實際版本、補件與決定期限、分項、通知與證據。未確認的必要通知保留未完狀態。 | `b6a8663a` 加入新斷言後 `test_application_client` 失敗（1）→ `a234ada8` 相關 74 通過（0）。`pytest -q tests/full_v1_interaction/test_client.py tests/full_v1_application_views/test_work_view_consistency.py tests/workbench_service_test.py`。 |

### UI、旅程與操作證據

正式入口為 `clients/full_v1/thread-workbench.html`。同源 `fetch` 由 `mount` 傳至 `application.mjs`，
經 `Interaction` 導覽和提交，伺服器由 `create_application` 組裝。後續接入位置及動作契約見
[單一工作台接線契約](../../../specs/full_v1/application/README.md) 和
[工作台 API](../../../specs/workbench/api-contract.md)。

| 範圍 | 操作與實際請求 | 證據與邊界 |
| --- | --- | --- |
| UI-01、03，V1-AT-048 | 登入讀取 `GET /v1/context`，選店只送 `POST /v1/context {selection_id}`，之後以新 `X-Store-Snapshot` 取 `GET /v1/workbench/home`。舊店草稿、切店中、快照過期、撤權與舊回應分開測。 | `exerciseStoreSwitch` 經 WSGI 測成功、失效、失聯、撤權。DOM 測部分清單、空白、來源錯誤及重試。RWD-320／390／1280 增驗延遲搜尋、登出、重新登入、保留輸入及 403。 |
| UI-03、10、11，J-11 | 從 `GET /v1/works` 到交代與補件。送 `POST /v1/workbench/works` 後以新 ID 查 `GET /v1/workbench/works/{id}/status`。同一路徑的 `input`、`request-decision`、`schedule`、`stop` 都使用 POST。排程以原分項、序號、狀態重驗，停止不撤回已成立結果。 | `test_application_client` 以 Node 與記憶體 WSGI 核對完整 body、動作、鍵與控制事件。#592 的來源與排程單採合成資料，涵蓋暫停、恢復、停止及中斷查核。 |
| UI-12，V1-AT-047、060 | 訂位、退款經 `GET /v1/decisions` 和各自的 `challenge` 後明選 `approve`／`decide`。服務改版重新核對相同決策與內容後送 `POST /v1/workbench/decisions/{id}/submit`。核對或返回不會代選。 | `decision-content.test.mjs` 六案含選項排序、改版、過期、撤權和雙送。KB-01、ZOOM、TOUCH-FLOW 檢查手機與鍵盤操作，核准不代表供應商已完成。 |
| UI-11、23，J-04、15 | 工作詳情只列有權開啟的對話。透過 `GET /v1/threads/{id}/timeline` 讀原串，真人接手與交還沿用原租約及原工作。未接通時以 `transfer-evidence` 和原鍵查核，只有原通話、同案且授權相符才開跟催。 | `thread_timeline`、`thread_workbench_dom`、`test_workspace.py`、`test_contact_journey_assertions.py` 及 `test_handoff_revocation_assertions.py`。電話和回撥未接真實渠道。 |
| UI-23，J-16，V1-AT-048、060 | 依 `GET /v1/search` 的目標、狀態、類型、UTC 日期、渠道與原訂單號篩選。工作通知用 `GET/POST /v1/works/{id}/notifications`，經 `GET /v1/links/work/{id}?source=notification` 重驗原工作。個人已讀與渠道回執、工作完成各自核對。 | `exerciseAttention` 七種情境從登入點進工作和通知，回原工作再返回通知列。來源失效、恢復及保留費用由 `test_source_recovery_assertions.py` 的合成事件驗證。PG 重連另驗搜尋、已讀、未送達和原工作不變。 |

### 驗證分層與重跑

- **本機，模擬與程式回歸**。程式及測試 `a234ada895dc894f904036f11c3a8703fd139e5e`，執行中僅新增契約文件
  `a6513914`。以下命令退出 0，1,495 通過，0 略過。內含 Node 四套 55、31、89、55 項，合計 230，
  未再加算。固定版 `867d35bb` 的預期反例另比對原失敗類型與案例名稱。模擬範圍含 DOM、資料庫回應、
  外部供應商與渠道。WSGI 測試直接傳遞請求，不啟動主機服務。

```bash
python3 -m pytest -q tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository \
  tests/eng09_scripts_test.py tests/full_v1/application tests/full_v1_interaction tests/workbench_service_test.py \
  tests/full_v1_application_views tests/full_v1/workbench tests/full_v1/execution \
  tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py --disable-warnings --tb=short
```

- **本機，靜態與原型**。`scripts/validate_repository.py`、`scripts/full_v1_inventory.py`、inventory 單測 12 項、
  `scripts/eng09_preflight.py --env-file .env.example --example`、`scripts/check_secret_hygiene.py`、
  `node tests/prototype-regression.cjs` 18 項、`node tests/workbench_frontend_test.cjs` 11 項、
  決定內容 6 項、`node --check` 和 `git diff --check` 均退出 0。原始 UX 2.1、原件及 CI 驗收清單未修改。
- **新候選的 PG 與瀏覽器**。本機受 VM 限制，未啟動 PG、瀏覽器或伺服器。以 [#576 的 checks](https://github.com/ajoe734/travel-ai-platform/pull/576/checks)
  和交接紀錄中的候選 SHA 對照 `pr-fast`／`pr-full`，僅採認對應提交的成功工作。新版 FLOW-01 以鍵盤輸入目標、
  選狀態及類型，核對 GET 查詢、建立的工作 ID 和通知，逐層返回原搜尋列。TOUCH-ENV 以 320 px 點開工作、
  對話、通知及返回按鈕，逐一核對焦點和無額外寫入。測資改由實際 WSGI 回應對比合成欄位，刪除 AST 猜測。
  不把快速檢查略過的工作、舊提交或本機語法檢查列作新候選的完整驗收。
- **設計稿**。沿用 UX 2.1 的工作台互動，核對 Google 設計規格中的資訊與動作。Google 正式稿及視覺簽核未驗。
- **實機**。手機瀏覽器、螢幕閱讀器及裝置縮放未驗。引擎模擬與等效重排另計。
- **外部及上線**。沒有部署、對外發送、付費、供應商實單、付款或退款，未代簽驗收。

### 交審前的瀏覽器重現與修正

PR head `84c902347acb1b5ec12e9557e8f6152a09b49bd7`，實際檢出 `7c4c4cd6ea6121163f9c1fdcd04c9a2588f850fd`。
[快速檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/52421207725/job/162157359595)
兩組各 1,128 和 2,007 項通過。[合成瀏覽器](https://github.com/ajoe734/travel-ai-platform/actions/runs/52421244146/job/162157492315)
57 通過、6 失敗、0 略過。在切店後輸入「山海」，Tab 從目標經狀態和類型走到更新日期，
Chromium 與 WebKit 的 320、390、1280 px 均在 `work-date` 外框失敗，後續未收到搜尋請求。
同次 [Application 與 PostgreSQL 瀏覽器](https://github.com/ajoe734/travel-ai-platform/actions/runs/52421244146/job/162157492753)
102/102 通過，0 不穩定、0 略過。三個引擎各自通過 SHAPE-01、FLOW-01 及 TOUCH-ENV。
前者核對合成與正式回應，後兩者覆蓋上列搜尋、工作詳情、原對話、通知和返回焦點的新增步驟。

`2aa7058d283460b1b8ffc3a1631a5356fb365a11` 在原生日期欄位用 `:focus-within` 涵蓋內部焦點。
`switchStoreReflowed` 明確要求 Tab 抵達日期欄位及搜尋按鈕。日期每一站皆驗焦點、3 px 實線、
2 px 外距，並以 `focusPixels` 要求對比至少 3:1 的變動像素達周長一半。其餘控制項保留原斷言。
另將唯讀通知的禁止操作檢查擴至舊名及 `mark-read`。同上本機回歸命令 1,495 通過，退出 0。
修正後的瀏覽器結果以交接 SHA 的完整檢查為準。

## 第六輪 FV1-UI-WORKSPACE（2026-12-29）

### 退修依據與修正邊界

Claude 退回 [#576 的 `90979f21`](https://github.com/ajoe734/travel-ai-platform/pull/576)。
沿用第五輪的 UI、旅程及 V1-AT 對照與正式入口。這一輪未新增畫面、導覽入口、後端模式或依賴。
受管選店的 `StoreSelection` 每次登入產生新 `login_ref`，同一登入由 A 切至 B 再回 A 時也會換發
`store_snapshot`。舊版把這些值當成操作歸屬的一部分，原店的待查鍵或收據因而找不到。

實作及測試基準為 `18d8245502aefd55a060e5431a05844b4eccc222`，已包含 `origin/dev` 的
`5b2e0837`。以下比較固定使用這版測試。正式路徑從 `thread-workbench.html` 的 `mount` 經
`application.mjs` 與 `Interaction` 讀寫。受管選店經 `services/application/store_selection.py`、
`GET /v1/context`、兩次只帶 `selection_id` 的 `POST /v1/context` 和 `GET /v1/workbench/home`。
每次選店用舊快照驗證請求，下一次讀寫用新 `X-Store-Snapshot`。用戶端未注入替代 domain。

| 退修與既有驗收 | 最小重現及舊結果 | 修正位置、刪改與新結果 |
| --- | --- | --- |
| P1-1　UI-01、03、11、23，J-11、16 | `90979f21` 交代失聯再登出或逾時，同人同店重登後查無原鍵，表單可再送。受管轉接、停止與已讀也遺失原鍵。 | `interaction.mjs` 移除含登入識別的私有 `#resource()`。控制器與畫面共用 `resourceKey()`，以 owner、店家、身分類型、actor、群組及資源隔離。`exerciseStoreSwitch` 的 logout 與 401-propose 各僅一次 `POST /v1/workbench/works`，查核時無建立按鈕、無原文、舊表單失效。DOM 第 56 至 62 案另驗不同人不能取回相同編號的轉接。 |
| P1-2　UI-01、11、12、23，J-04、15，V1-AT-047、060 | `90979f21` 的 A → B → A 遺失接手確認、交還續辦、轉接收據及決定查核。`9e1c34bd` 還會讓舊請求晚到的成功或拒絕解除查核。 | `thread-workbench.mjs` 移除 `resourceIdentity()`、`sameIdentity()`、單筆租約變數與 `unknownDecision`。收據及 `leases` 依原 Thread 取回，決定沿用控制器待查狀態與 `submitDecision()`。查核走 `POST /v1/threads/{id}/lease-evidence` 或 `transfer-evidence`。`53ddf7f7` 起舊快照回應不能解除新畫面的查核。DOM 第 64 至 68 案核對原租約、同編號隔離、續辦僅一次與重新選擇用新 `X-Approval-Nonce`。 |
| P2　UI-01、03，V1-AT-048 | `90979f21` 登入逾時直接刪掉原交代與回覆，原人原店重驗後仍是空白。 | 依[互動契約](../../sd/full-v1-interaction-contract.md)第 371 至 372 行，`#clearPrivate()` 區分 EXPIRED 與登出、撤權。401 當下畫面與導覽清空，讀稿得到 `STALE_FORM`。原身分、權限、資源與版本重驗後才可續填未送草稿。素材、同意、決定選項、已送原文及批准均不復原。控制器第 52 案、DOM 第 63、70、71 案與 401-draft 一起驗。 |
| 同類撤權與通知重試　UI-01、03、11、23，J-16 | `7d1f750a` 切回唯讀原店仍可讀取停止原因，恢復寫權可能自動交還舊摘要，已讀失聯又會因按鈕消失遺失原鍵。`68a176fb` 原案已從可交代清單移除，恢復後仍會出現舊稿。 | `#activate()`、`#load()` 與工作台 `render()` 按原店清除敏感內容，保留必要查核識別。總覽也用完整 `available_cases` 淘汰失效案件草稿。通知依版本、狀態及期限查核，授權恢復後須由本人用原鍵重試。DOM 第 72 至 75 案驗另一店草稿仍在、無舊摘要寫入、未拿已讀當工作完成。 |

[工作台接線契約](../../../specs/full_v1/application/README.md)與[對話續辦](../../../specs/full_v1/application/timeline.md)
一併更新。第四輪把 401 等同撤權及用快照辨識原操作的記述僅適用當時的版本。
`services/application/http.py` 的交代路徑沒有把請求鍵傳給 `propose_service_revision`。
這次驗證限同一分頁內阻止第二次建立。重新載入或跨裝置的持久去重未由本次變更提供。

### 固定測試比對與重跑

| 受測程式 | Interaction 通過／失敗 | 工作台 DOM 通過／失敗 | 正式 StoreSelection 通過／失敗 |
| --- | --- | --- | --- |
| `90979f21` | 54／1 | 59／16 | 4／3 |
| `9e1c34bd` | 55／0 | 69／6 | 未跑 |
| `53ddf7f7` | 55／0 | 70／5 | 未跑 |
| `7d1f750a` | 55／0 | 71／4 | 未跑 |
| `68a176fb` | 55／0 | 74／1 | 未跑 |
| `18d82455` | 55／0 | 75／0 | 7／0 |

各組有失敗時退出 1，全通過時退出 0，沒有略過。以 Node 24.22.3、pytest 8.3.4、psycopg 3.2.3
重跑，將比對目錄放在工作樹外。以下以退修版為例，將 `rev` 改成表中對應版本可重現各列。

```bash
rev=90979f21
fixed=18d82455
out=$(mktemp -d)
git archive "$rev" clients/full_v1 | tar -xC "$out"
git archive "$fixed" tests/full_v1_interaction/{interaction.test.mjs,workbench_decisions.test.mjs,workbench_dom.mjs} | tar -xC "$out"
node --test-reporter=tap "$out/tests/full_v1_interaction/interaction.test.mjs"
node --test-reporter=tap "$out/tests/full_v1_interaction/workbench_decisions.test.mjs"
git archive "$rev" services connectors db specs tests scripts support | tar -xC "$out"
git archive "$fixed" tests/full_v1/application/test_store_selection.py tests/full_v1_interaction/{application.mjs,test_client.py,workbench_dom.mjs} | tar -xC "$out"
(cd "$out" && python3 -m pytest -q tests/full_v1_interaction/test_client.py::test_store_switch_round_trip --tb=short --disable-warnings)
```

### 驗證結果與限制

- **本機模擬與回歸**　`18d82455` 執行第五輪「驗證分層與重跑」的 pytest 命令，1,498 通過，
  0 略過，退出 0。內含 Node 四套 55、31、89、75 項，共 250 項，不重複計數。舊版
  `867d35bb` 的預期反例仍核對原失敗類型。選店使用正式 WSGI 與 `StoreSelection`，
  資料庫及對外回應使用替身，交代 POST 在測試邊界回 504。其餘 DOM 測試替換 fetch。
- **本機靜態與原型**　沿用第五輪列出的命令，另執行變更 Python 檔的 `py_compile`。原件 12 份校驗、
  文件連結、清冊及其 12 項單測、預檢、敏感資訊檢查、原型 18 項、工作台 11 項、決定內容 6 項、
  語法和差異檢查均退出 0。最初系統 Python 缺 psycopg，收集階段退出 2，改用既有虛擬環境重跑。
  首次連結檢查掃到不完整的舊版比對副本而退出 1，移出工作樹後原命令通過。
- **桌面與窄屏**　`tests/full_v1_browser/workbench.spec.mjs` 的 `switchStoreReflowed` 沿用
  320、390、1280 CSS px。Tab、Enter 開工作清單及交代，填好案件與原文，返回遇 401，
  重登後核對新快照與原稿。逐層返回以交代按鈕、工作清單按鈕為焦點。再遇 403，重登後兩欄均空，
  這段只有 GET。以 Node 直接呼叫原 `Scenario.handle` 配合工作台 DOM 替身核對 12 次 GET，
  退出 0。此步未啟動伺服器，也未量測瀏覽器實際焦點、重排或觸控。
- **先前雲端紀錄**　僅適用 `90979f2148ce07f406032f0ad12fdac07f60bedf`，檢出
  `cb084fdc4bc8189c96e66e7b1a897b1c9d64a408`。
  [快速檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/52422735790/job/162162466033)
  兩組 1,128 和 2,007 項通過。
  [完整檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/52422786773)
  的 validate 8,814、遷移及 PG 1,719 項成功。
  [瀏覽器](https://github.com/ajoe734/travel-ai-platform/actions/runs/52422786776)
  合成 63、Application 與 PG 102 項通過。該版未覆蓋上表新增情境。
- **新候選**　最後文件提交、遠端分支、PR head 及其快速檢查以本卡交審紀錄為準。
  VM 未執行資料庫或瀏覽器。Claude 獨審、核准後的同 SHA 完整檢查及合併由派工流程另記。
  Google 正式稿與設計簽核未驗，手機實機與輔具未驗。未部署、發訊息、付費或執行供應商交易。

## 第七輪 FV1-UI-WORKSPACE（2026-12-29）

### 退修依據與最小重現

Claude 退回 [PR #598](https://github.com/ajoe734/travel-ai-platform/pull/598) 的
`393436088bc25734cffd8320777627aa3cc66b04`。前一輪 `90979f21` 的受管重登會遺失原操作。
第六輪保留了 Work 的待查鍵，卻在清除人工輸入時把查核所需的租約識別一起刪掉。
即使沒登出，從清單開啟也沒有原對話續辦路由。兩者都使已生效的工作無法解除查核。

以 `tests/full_v1_interaction/workbench_decisions.test.mjs` 的 `leaseDesk` 操作原
`thread-workbench.html` 掛載的 `mount`、`Interaction` 和 `application.mjs`，替換 DOM 和 fetch。
先令 `POST /v1/threads/t1/claim` 成立，再讓 `POST /v1/workbench/works/s1/take-over` 回 504。
登出重登後從清單開 s1，按重新查核。交還案例改由 `release` 成立後讓 `return-to-ai` 回 504。
把「已生效但回應遺失」和「尚未送達」分開，後者另讓原請求晚到，核對同一鍵仍可查明。
下表編號來自固定的 115 項 TAP，命令與版本見後文。

| 退修與驗收 | 舊版重現 → 修正版結果 | 原始碼依據、修正與證據 | 驗證邊界 |
| --- | --- | --- | --- |
| P1-A 重登，UI-01、11、23，J-04、15 | `39343608` 重登後 body 為空，不查原事件。新版受管與外部選店各驗登出、查核時 401、兩種動作及兩種送達結果。已核實就恢復詳情、停止與排程，未核實可返回並再查。 | `Interaction.#clearPrivate` 只保留動作、原鍵、資源內的 work_id、case_id 和原租約的 thread_id、attempt_id、owner_epoch。`pendingWork` 與 `checkWorkLease` 核對原資源。76–91、108–109、113–114。 | 換 owner、actor、店家或唯讀不能代查。403 或重登後畫面與 state 無原因、摘要和未完事項。只涵蓋同分頁。 |
| P1-A 由 Thread 交還，J-04、15 | 原版會先送 `release`，卻未送 `return-to-ai`。新版原接手未核實時維持 HUMAN_ACTIVE。查明後依序送交還與恢復 AI 各一次，到 AI_ACTIVE。 | `thread-workbench.mjs` 的 `beforeLeaseChange` 核對當前租約再查本人事件。92–95、112。補查發現 `02552bdb` 連按交還時兩次查核會互相中斷，115 固定驗證僅查一次。 | 換 attempt 或登出後晚到均零交還。租約與事件使用合成回應。 |
| P1-B 離頁，UI-03、11、23，J-11、16，V1-AT-048 | 原版在途返回後收到 504 或受管 A → B → A 後收到 200，重開同一工作仍無法解鎖。新版從清單、搜尋、通知深連結均能查回，返回原列，不重送。 | `Interaction.#load` 和 `#reset` 隔開原請求與新頁。96–107 核對新快照、原鍵、異店同編號零查核。進入點含 `GET /v1/works`、`GET /v1/search?q=tea`、`GET /v1/links/work/s1?source=notification`。 | 測試核對路徑、原鍵、內容與請求次數，沒有呼叫供應商。 |
| P2 空白原因，UI-11、J-04 | 原版先接手、第二段零送出，畫面卻要求查核。新版空字串或全空白時兩段零寫入，焦點回到原因，補正後各送一次。 | `handle` 沿用 `forms.mjs` 的 `text`，`continueWork` 只在已建立原鍵後移除 Thread 續辦。110、既有「併入 Work 前讀不到 Work」及 FLOW-01。 | DOM 已驗。瀏覽器焦點及 PG 指紋待驗。 |
| 主動重試與後續功能，UI-10、11、12，V1-AT-047、060 | `ae14dcc3` 可在查核前呼叫重試，交還也會誤認另一 attempt。新版僅查得 `verified:false` 且原原因仍在才可由真人同鍵重送。另一租約不能解鎖。 | `Interaction.resend` 與 `checkWorkLease`，111、114。決定、通知、排程、停止與草稿沿用第五、六輪的正式路徑和回歸。 | 不把已讀、API 受理或解除查核當成工作完成。DEV-71 與原型回歸另列。 |

### 入口、請求與刪改

- 沿用 UX 2.1 原工作台與[選店契約](../../../specs/full_v1/application/README.md)。
  以 Work 資源查核，移除 `continuation.unknown`、`onWork`、`sendWork`、`settleWork`、
  `checkTakeOver`、`takeOverOutcome`、`returnToAiConfirmed` 與先刪 pending 再送的分支。
  `leases` 只管理第一段及尚未送出的內容。`leaseThreadId` 只控制原對話的導覽與焦點。
  未新增 HTML、API、持久儲存或平行入口。伺服器沿用 `services/application/threads.py`、
  `services/conversations/work_takeover_evidence.py` 和原租約事件。
- 先 `GET /v1/workbench/works/{work_id}/status`，接手再
  `POST /v1/threads/{thread_id}/takeover-evidence`，只帶 `case_id`、`work_id`、`attempt_id`、
  `owner_epoch`。交還則 `GET /v1/threads/{thread_id}/timeline`，核對同店活動 Case、Work、
  `AI_ACTIVE`、原 epoch 加一及仍有值的 attempt。核實後從原對話續辦就回到 Thread，
  從其他入口進入則再讀工作詳情。查無時不清鍵、不自動重送。
- 桌面 FLOW-01 以 Enter 送出空白原因，檢查聚焦、無 POST 與資料庫指紋不變。CUT-RETURN
  另在 320 CSS px 以 Enter 接手及交還，分別中斷回應、登出、同人登入、清單開原工作、查核、
  返回原工作按鈕。斷言上列請求次序、欄位清除、無橫向溢出及零額外寫入。NEG-06 和
  LOST-TAKEOVER 核對再次送出的鍵及內容完全相同。沿用既有瀏覽器 CI 和案例編號。

### 固定測試比對與本機結果

本輪程式和測試基準為 `3ef16c70a609f3d65d4a6542119933b292395ca9`，含 `origin/dev` 的 `5b2e0837`。
最初的 35 個重現案例在 `aaf30739`，後續反例在 `87d9c6e9` 與 `d85e6843`。固定最後一版測試，
以 Node 24.22.3 在工作樹外逐版測試，全部零略過。各版都能載入正式模組並執行完整案例。

| 受測程式 | 通過 | 失敗 | 退出碼 | 失敗案例 |
| --- | ---: | ---: | ---: | --- |
| `39343608` | 75 | 40 | 1 | 76–115 |
| `af190a1c`、`2d913150` 各自 | 76 | 39 | 1 | 76–109、111–115 |
| `abd31336` | 107 | 8 | 1 | 92–95、111、112、114、115 |
| `ae14dcc3` | 112 | 3 | 1 | 111、114、115 |
| `02552bdb` | 114 | 1 | 1 | 115 |
| `3ef16c70` | 115 | 0 | 0 | 無 |

```bash
fixed=3ef16c70
for rev in 39343608 af190a1c 2d913150 abd31336 ae14dcc3 02552bdb "$fixed"; do
  out=$(mktemp -d)
  git archive "$rev" clients/full_v1 | tar -xC "$out"
  git archive "$fixed" tests/full_v1_interaction/{workbench_decisions.test.mjs,workbench_dom.mjs} | tar -xC "$out"
  code=0
  node --test-reporter=tap "$out/tests/full_v1_interaction/workbench_decisions.test.mjs" > "$out/compare.tap" || code=$?
  echo "$rev exit=$code $out/compare.tap"
  grep -E '^not ok|^# (pass|fail|skipped)' "$out/compare.tap"
done
```

- **本機回歸**　`3ef16c70` 使用 Python 3.12.3、pytest 8.3.4、psycopg 3.2.3，執行第五輪「驗證分層與重跑」的 pytest 命令，1,498 通過、0 略過、1,544 則警告，退出 0。四套 Node 各 55、31、89、115 項，共 290 項，已包含在回歸內。
  固定版 `867d35bb` 的預期失敗另核對。WSGI 直接傳入請求，資料庫和外部服務使用替身。
  另以既有 `Scenario.handle` 搭配合成清單回應與 DOM，重跑清單、從 Thread 交還及連按三路，
  每次僅寫入 claim、take-over、release、return-to-ai 各一次，查明後均為 AI_ACTIVE，退出 0。
- **靜態與原型**　第五輪所列靜態命令、`py_compile`、`node --check`、`git diff --check`
  退出 0。原件校驗 12 份、清冊單測 12 項、原型 18 項、工作台 11 項及決定內容 6 項通過。
- **候選及未驗範圍**　最終提交、遠端與 PR head、快速檢查和實際檢出版本記於本卡交審紀錄及
  [PR #598 checks](https://github.com/ajoe734/travel-ai-platform/pull/598/checks)。
  VM 禁止啟動服務，未執行 PG 或瀏覽器。Claude 獨審、核准後同 SHA 完整 CI、合併及外部驗收另記。
  Google 正式稿及視覺簽核未驗。手機實機與輔具未驗。未部署、付費、對外送訊息或執行真實交易。

## 第八輪 FV1-UI-WORKSPACE（2026-12-29）

### 原租約失效後工作與對話仍被鎖住

Claude 獨審 [PR #598](https://github.com/ajoe734/travel-ai-platform/pull/598) 的
`be2eff23d1fac49fd12921bab6daaa3bcffffc7f`，確認前輪重登、離頁和空白原因已修正，退回以下兩種觸發。
第七輪所述「另一租約不能解鎖」已由本輪[續辦查核契約](../../../specs/full_v1/application/timeline.md)
取代。解除原請求的重送限制與認定接手或交還成功須分別判斷。

依據為 `services/execution/engine.py` 的 `take_over_work`、`return_work_to_ai`，兩者在鎖內核對
原租約。`services/conversations/timeline_projection.py` 的 `_project_ownership` 提供有效性和 epoch。
`services/application/threads.py` 的 `ThreadRuntime.workbench` 以據點交易核對登入者，
`read_work_takeover_evidence` 以原事件及歷史租約核對本人。這輪未變更伺服器、資料表或授權。

| 觸發與驗收 | 舊版實際結果 → 修正版結果 | 修改位置及固定 TAP 案號 | 證據層級與限制 |
| --- | --- | --- | --- |
| P1 a，UI-10、11，J-11、15 | `claim` 成立，`take-over` 未送達回 504。查無後租約到期、epoch 改變、attempt 改變、停用或換人。重送遇 409，舊版仍在查核頁。新版再讀租約、查無原事件後回到最新對話，明示無法確認。重開工作可看分項進度、停止及排程。 | `Interaction.checkWorkLease`、`recheckWork`、`finishWork`，116–120。121 核對 409 時若已有本人事件仍認為成功。130 核對租約未變時留原鍵，原事件晚到仍可查回。 | 正式 HTTP client、DOM 與 HTTP 回應替身。409 來自模擬，PG 另驗。 |
| P1 b，UI-01、03、11，J-04、15 | `release` 後 `return-to-ai` 生效但回應中斷，旅客再次排隊到 epoch 7、attempt-2。舊版新 `claim` 送出 0 次。新版清單查核及對話接手都能結束舊鍵，連按只送一次 epoch 7 的 `claim`，再以 epoch 8、新 attempt 及新原因送一次 `take-over`。 | `beforeLeaseChange`、`checkWorkLease`，122–129 同時涵蓋原接手未送達、交還後再排隊及兩入口重登。114 改驗另一 attempt 的 `AI_ACTIVE` 只提示衝突。135 在按下接手後又換租約，兩段均零寫入。 | 同分頁受管選店。Case 或 Work 已換或關聯不明時仍不可冒認原交還，原 89 項 Thread DOM 回歸保留。 |
| 反向及前輪 P1-A、P1-B、P2，UI-01、03、23，J-16，V1-AT-048 | 舊版接手查核略過租約讀取。新版逾時、503、回應不完整均留原鍵，禁止重送。讀取途中登出，舊回應不再發查核請求。 | 131–134 及 76–115。保留換人、換 owner、跨店、401、403、降唯讀、離頁、重登、連按與空白原因反例。 | 服務回應模擬。原原因已清除而租約仍有效、事件仍查無時，只能返回或再查，不能補送舊內容。 |
| UI-12、23，J-04、11、15、16，V1-AT-047、060 | 既有決定、搜尋、通知、交代與排程仍由相同入口抵達。已讀及解除查核均不改變工作完成條件。 | 第五輪「UI、旅程與操作證據」、第六輪選店及第七輪重登入口。保留 DEV-71 決定內容 6 項和原鍵查核案例。 | 本機非 DB 及原型檢查。瀏覽器、正式設計稿與實機分列如下。 |

### 正式請求、操作與刪改

- 續用 `clients/full_v1/thread-workbench.html`、`application.mjs`、`interaction.mjs` 和
  `thread-workbench.mjs`。移除只認 `VERIFIED` 才解除、接手直接查事件及新 `claim` 一律轉待查頁的分支。
  查核回傳是否已可解除、是否與按下按鈕時的租約相符及判定結果。衝突提示只屬於該次重讀。
  未新增入口、儲存、旗標開關或依賴。失聯重試仍由 `Interaction.resend` 使用原鍵與完整原內容。
- 工作頁重送 `POST /v1/workbench/works/s1/take-over` 遇 409，依序
  `GET /v1/workbench/works/s1/status`、`GET /v1/threads/t1/timeline`、
  `POST /v1/threads/t1/takeover-evidence`。最後一筆帶原 `case_id`、`work_id`、`attempt_id`、`owner_epoch`。
  先查事件會漏掉兩次讀取間才落地的接手。交還只需重讀原對話。從對話續辦回原 Thread，
  清單、搜尋及通知則重讀原工作。查核中換店或離頁，舊回應不能解除當前待查鍵。
- 沿用瀏覽器 CI 的工作與案例。桌面 `NEG-06` 以 Tab、Enter 驗交還中斷後再排隊及新接手。
  `CUT-RETURN` 在 320 CSS px 重登後核對新增的 timeline 讀取與返回焦點。`MOVED-TAKEOVER` 另在
  320 CSS px 以 Enter 操作，第一筆於網路邊界攔下，另一分頁的同人以原 epoch 交還，再由原頁
  重送。檢查 409、租約及事件的先後次序、原鍵與內容、返回標題焦點、重開工作及資料庫指紋。
  本機只直接呼叫 `Scenario.handle` 和正式 `mount`，模擬兩路分別得到 `AI_RESUME_PENDING` 和
  `HUMAN_ACTIVE`，退出 0。此探針沒有啟動伺服器或瀏覽器，沒有驗證焦點或 PG。

### 相同測試重跑與結果

原 `be2eff23` 的 115 項全部通過。先在 `099264b3` 固定 `leaseDesk` 回歸並同步 `node_tap.py`
的精確數量，再由 `079a2b81` 修正，`2d74302dcb1a43a7de5dab89c5ea823a28d7c0be` 補瀏覽器案例。
以相同 135 項重跑，`be2eff23` 通過 115、失敗 20（114、116–129、131–135），退出 1。
121 的失敗是舊版少讀一次 Thread。新版 135 通過，退出 0。兩版均無略過或取消。

```bash
fixed=2d74302d
for rev in be2eff23 "$fixed"; do
  out=$(mktemp -d)
  git archive "$rev" clients/full_v1 | tar -xC "$out"
  git archive "$fixed" tests/full_v1_interaction/{workbench_decisions.test.mjs,workbench_dom.mjs} | tar -xC "$out"
  code=0
  node --test-reporter=tap "$out/tests/full_v1_interaction/workbench_decisions.test.mjs" > "$out/compare.tap" || code=$?
  echo "$rev exit=$code $out/compare.tap"
  grep -E '^not ok|^# (pass|fail|skipped|cancelled)' "$out/compare.tap"
done
```

- **本機回歸**　`2d74302d`，Python 3.12.3、pytest 8.3.4、psycopg 3.2.3、Node 24.22.3。
  使用第五輪「驗證分層與重跑」命令，1,498 通過、0 略過、1,544 則警告，退出 0。
  內含 Node 四套 55、31、89、135 項。舊版 `867d35bb` 的預期失敗另核對。WSGI 直接傳遞請求，
  資料庫與供應商為替身。第五輪靜態命令、`py_compile`、`node --check`、`git diff --check` 退出 0，
  原件 12 份、清冊 12 項、原型 18 項、前端 11 項、決定內容 6 項通過。
- **交審與未驗範圍**　最終文件提交、遠端與 PR head、快檢及檢出 SHA 見原卡交審紀錄與
  [PR #598 checks](https://github.com/ajoe734/travel-ai-platform/pull/598/checks)。VM 未開服務。
  Claude 獨審及核准後同 SHA 完整 CI（含 PG、遷移、兩套瀏覽器）待驗，合併與驗收由派工器記錄。
  Google 正式稿與視覺簽核未驗。手機實機與輔具未驗。未部署、付費、對外發訊息或執行交易。

## 第九輪 FV1-UI-WORKSPACE（2026-12-29）

### P1 原工作在活動關聯改變後無法解除待查

Claude 自 `be2eff23` 退修後複驗 `d3c47082`，上輪兩路在原活動工作不變時已通過。這次先同步 `origin/dev` 的
`f54a7035`，查過工作台、Thread 投影及租約鎖內判斷，再固定重現於 `1b7a04c5`。
`services/application/__main__.py` 依同案執行中的 Work 投影當前關聯，可能由 s1 改成 s2。
`services/execution/engine.py` 的 `take_over_work`、`return_work_to_ai` 鎖內核對原租約。
即使畫面顯示另一工作，已推進的租約仍會拒絕原請求。這段依程式核對，PG 另驗。

- **最小重現**　以正式 `mount`、`application.mjs` 和 `leaseDesk` 的 HTTP 替身操作。
  `claim` 生效，`take-over` 未送達回 504。旅客再排隊為 `HUMAN_QUEUED`、epoch 7、attempt-2，
  `active_work` 換成 s2，查本人事件為 `verified:false`。原頁查一次，返回清單重開 s1 再查三次。
  舊版四次讀取都成功卻都顯示查核暫時失敗，無法停止或排程。新版第一次即提示原租約變更、無法確認，
  重開 s1 可看分項進度、停止和排程。兩版皆無額外寫入，未觸發預設的重送 409。
- **修正及刪改**　`f7d3ec1b` 移除 `Interaction.checkWorkLease()` 以 `sameWork` 阻擋
  `CLEARED` 的兩處判斷。接手先讀原 Thread，再查本人事件。查到即核實，查無且租約已變則解除。
  交還只在原案、原工作且狀態、epoch 和 attempt 均符合時核實。epoch 已推進但無法核實時解除並提示。
  沒有成功證據且只有活動關聯改變時保留原鍵，顯示結果尚未確認。缺欄、跨店、逾時、5xx 仍保留原鍵。
  `sameLease` 仍須同案同工作，舊畫面不能續送。沿用原查核頁、工作詳情及對話，未新增入口、旗標、
  儲存或 API。詳見[續辦 Work 的查核](../../../specs/full_v1/application/timeline.md)。

### 操作、請求與驗收

| 原工作台入口與驗收 | 查核及不可發生的結果 | 固定案例 |
| --- | --- | --- |
| UI-10、11，J-11、15，原查核頁和清單重開 s1 | 接手及交還各驗換工作、換案件、無活動工作、無活動案件。從原頁回最新對話，從清單回 s1。兩路皆提示無法確認，無成功訊息、無重送，恢復進度、停止及排程。 | `workbench_decisions.test.mjs` 136–139、141–144、146–149、151–154 |
| UI-01、03、11，J-04、15，交還兩段均失聯 | 第一次失聯後查兩次，由真人確認才送交還。即使 `AI_ACTIVE` 恰加一，活動關聯不同仍不可認成成功。提示無法確認並解除，兩段各只送一次。原租約未推進時留原鍵。 | 刪去 `thread_workbench_dom.test.mjs` 50–52 三段重複流程，改為參數化驗未推進。已推進的原情境移入 140、145、155，150 補無活動工作，保留固定版回放檢查。 |
| UI-01、03、23，J-16，V1-AT-048 | 原租約未變時不能重送，回原工作仍可查回。缺欄或跨店不可解除。按下按鈕後換工作不可寫入。換工作仍查到本人接手事件則核實。 | 156–162，保留第八輪的離頁、重登、連按和 409 反例 |
| UI-12、23，J-04、11、15、16，V1-AT-047、060 | 交代、決定、排程、搜尋與通知續用同一工作台。解除待查不會把工作標為完成。 | 見第五輪「UI、旅程與操作證據」及第六至八輪。原型和 DEV-71 決定內容另驗。 |

從 `clients/full_v1/thread-workbench.html` 查核依序讀 `GET /v1/workbench/works/s1/status`、
`GET /v1/threads/t1/timeline`。只有接手加送唯讀的 `POST /v1/threads/t1/takeover-evidence`，
帶原 `case_id=c1`、`work_id=s1`、`attempt_id=attempt-1`、`owner_epoch=4`。最後依入口重讀
原對話或 s1 狀態，核對全程沒有再次送出 `take-over` 或 `return-to-ai`。

`82bc90cc` 在既有瀏覽器 CI 補桌面 `NEG-06` 的 Tab、Enter 操作，查核讀到無活動工作時禁止重送，
回到原工作後由真人沿用原鍵。320 CSS px 的 `MOVED-TAKEOVER` 保留原工作場景，另驗另一分頁交還後
同案改由第二份工作執行。`CUT-RETURN` 補交還已生效、回應中斷、換工作後從清單查核。
兩路以 Enter 操作並核對提示、焦點、請求和資料庫指紋。測試端透過既有 repository 將原工作改為
`VERIFYING` 並建立同案 `RUNNING` 工作。本機直接呼叫 `Scenario.handle` 和 `mount` 重跑桌面分支，
查核期間未重送、回原工作後同鍵只重試一次，退出 0。這是 HTTP 模擬，未驗真實焦點或 PG。

### 同一批測試的舊新結果

`d3c47082` 原兩套 89、135 項全通過。固定測試版 `1b7a04c5` 後重跑，舊版分別通過 86、138，
失敗 3（50–52）和 24（136–157、159、161），均為斷言失敗，兩套退出 1。
`82bc90cc` 分別通過 89、162，兩套退出 0。舊新均無略過或取消。同步 `node_tap.py` 精確項數，
固定基線 `867d35bb` 的 Thread DOM 仍為 65 通過、24 項預期失敗，未改歷史失敗比對規則。

```bash
fixed=1b7a04c5
for rev in d3c47082 82bc90cc; do
  out=$(mktemp -d)
  git archive "$rev" clients/full_v1 | tar -xC "$out"
  git archive "$fixed" tests/full_v1_interaction/{thread_workbench_dom.test.mjs,workbench_decisions.test.mjs,workbench_dom.mjs} | tar -xC "$out"
  for suite in thread_workbench_dom workbench_decisions; do
    code=0
    node --test-reporter=tap "$out/tests/full_v1_interaction/$suite.test.mjs" > "$out/$suite.tap" || code=$?
    echo "$rev $suite exit=$code $out/$suite.tap"
    grep -E '^not ok|^# (pass|fail|skipped|cancelled)' "$out/$suite.tap"
  done
done
```

- **本機**　`82bc90ccaa239a0d8816f7b2e193f05fe8a53002`，Python 3.12.3、pytest 8.3.4、
  psycopg 3.2.3、Node 24.22.3。第五輪「驗證分層與重跑」的 pytest 命令 1,498 通過、0 略過、
  1,544 則警告，退出 0，含 Node 四套 55、31、89、162。WSGI 直接傳遞請求，資料庫及供應商為替身。
  同節靜態檢查、`py_compile`、`node --check`、`git diff --check` 退出 0。原件 12 份、清冊 12 項、
  原型 18 項、前端 11 項、決定內容 6 項通過。
- **交審及未驗**　最終提交、遠端、PR head、快檢與實際檢出 SHA 見原卡交接及
  [PR #598 checks](https://github.com/ajoe734/travel-ai-platform/pull/598/checks)。VM 未啟動服務。
  Claude 獨審及核准後同 SHA 完整 CI（PG、遷移與兩套瀏覽器）待驗。Google 正式稿及視覺簽核未驗。
  手機實機、輔具未驗。真實供應商與正式上線未驗，未發送、付費、交易或代簽。

## 第十輪 FV1-UI-OPERATIONS（2027-01-01，基線 `0b5cb68c`）

### 範圍與沿用

接續 `origin/dev@0b5cb68c`（含 `FV1-UI-MERCHANT` #667 與既有後端 `DEV` #552、`DEV-2` #566、`DEV-3` #570、`DEV-4` #599、`DEV-5` #605、`DEV-6` #608、#618、`DEV-7` #627、`DEV-8` #642、`DEV-9` #647），僅從本機草稿 `be109db4`／`eaaa62d7` 逐檔移植尚缺的前端營運介面、後端 `run_worker` 重驗缺口與測試，保留 `FV1-UI-MERCHANT`／`FV1-UI-TRAVELER`／`FV1-UI-THREAD-CONTENT`／`FV1-UI-WORKSPACE` 全部行為與原作者歸屬（`Codex`）。不改動 `db/repository/*`、`services/insights/*`、`prototypes/*` 或任何 `write_scopes` 外檔案。

### UI／旅程、正式路徑與操作對照

| 需求／旅程 | 正式工作台入口與 HTTP 請求 | 關鍵不變條件與覆蓋案例 | 實機／未驗限制 |
| --- | --- | --- | --- |
| UI-13 經營總覽／J-12 | 商家工作台 → 經營總覽：`GET /v1/metrics`、`GET /v1/metrics?start=...&end=...` | 四面向 Revenue／Profit／Operations／Customer 分列來源、期間、當地日界、分母、工時涵蓋、人工補救原因與顧客主題分母；區分無資料、失敗、缺成本、部分結果與零值；過期／缺少匯率或量尺時不顯示換算合計；重讀失敗僅留 `lastReport` 摘要、撤權即清除。覆蓋 `interaction.test.mjs`、`workbench_decisions.test.mjs`、`test_client.py::test_operational_views[metrics|separate|scale|source-failed]`、`api.spec.mjs`（`FLOW-01` 桌面鍵盤、`TOUCH-FLOW` 320px）。 | 瀏覽器 CI（PG 16 + 三引擎）、Google 視覺稿、實機與真實資料源待驗。 |
| UI-14 改善方案／J-13 | 經營總覽 → 比較與交辦：`POST /v1/metrics/plan`（帶 `Idempotency-Key`）；改善商業決定：`POST /v1/workbench/works/{id}/request-decision`、`POST /v1/workbench/decisions/{id}/submit` | 保留草稿（`#retainPlanDrafts`），僅以同版 `option_id`／`option_version` 與目標送出；交辦已受理但清單延遲讀回時顯示原 `work_id`，只重查 `GET /v1/metrics` 不重送，撤權或離頁即清除；超出持續授權時轉既有 `IMPROVEMENT_COMMERCIAL_DECISION` 決策卡且不吐 nonce。覆蓋 `interaction.test.mjs`、`workbench_decisions.test.mjs`、`test_client.py::test_improvement_views`、`api.spec.mjs::operationsFlow`（`FLOW-01` 桌面鍵盤與 320px 鍵盤、`TOUCH-FLOW` 320px 觸控）。 | 瀏覽器 CI（PG 16 + 三引擎）、Google 視覺稿、實機與真實供應商授權待 hosted `ci-full`／外部驗收。 |
| UI-15 成效追蹤／J-11、J-13 | 經營總覽／維運 → 工作詳情：`GET /v1/workbench/works/{id}/status`、`POST /v1/metrics/observe`（註：後端 `journey.trace` 透過 `works/{id}/status` 合併輸出，非獨立前端改善工作查詢路徑） | 依原工作呈現分項渠道進度、核准／部分生效／待觀察／樣本不足／歸因限制、當地日界兩期比較與 `business_fee_charge` 原幣量尺十進位字串（訂位、退款等非改善工作亦統一由 `renderFees` 呈現）；支援店長在原工作延長或停止觀察，拒絕無權、過期、跨店與舊版；從 `metrics`／`support` 進入返回按鈕分別顯示「返回經營總覽」／「返回操作查核」。覆蓋 `workbench_decisions.test.mjs`、`test_client.py::test_booking_work_detail_displays_fees_and_scale`、`test_recovery_operations.py::test_work_trace_retains_original_fee_scale_and_bigint`、`api.spec.mjs::operationsFlow`（桌面鍵盤、320px 鍵盤、320px 觸控之 `EXTEND`→`STOP`）。 | 瀏覽器 CI（PG 16 + 三引擎）、實庫並行鎖、正式發布與真實成效比較待 hosted `ci-full`／外部驗收。 |
| UI-22 維運與受控支援／J-16 | 商家工作台 → 維運與查核：`GET /v1/support`、`GET /v1/support?task_id=...`、`POST /v1/support/{reconcile,resend}`；支援票登入：`GET /v1/context` → `POST /v1/support/inspect` | 未知操作僅可查核原鍵；僅確認失敗的 `notification.send` 可依授權補送；詳情驗證並投影 `source`（`account_id`、`environment`，為 `null` 標示「原來源帳號　待查」）與 `fees`（保留十進位字串與量尺），查核／補送前後費用不變；統一共用 `TASK_STATUS`／`TASK_OPERATION`／`ATTEMPT_KIND`／`OUTCOME`／`ENVIRONMENT`；單次支援票允許 `checked_at: null` 並顯示「尚無查核紀錄」；`reconcile`／`resend` 受理後記錄 `acceptedRevision`，讀回舊版回 `STALE_TASK` 不允許再補送；支援票不保留 `approval_id` 於 `pending.body`／畫面／錯誤且禁止 `POST /v1/context` 與所有商家端點。覆蓋 `workbench_decisions.test.mjs`、`test_client.py::{test_original_operation_controls,test_operational_views}`、`test_recovery_operations.py::test_support_login_cannot_borrow_merchant_authority`、`api.spec.mjs::operationsFlow`（桌面鍵盤、320px 鍵盤、320px 觸控之 `publication.update` 查核與支援票）。 | 瀏覽器未單獨覆蓋項目：`notification.send` 失敗補送、`booking.create`／`aftercare.refund` 查核、`source: null` 待查、訂位工作詳情 `fees`，以及支援票 `checked_at: null`（「尚無查核紀錄」）（`OperationsScenario` 票券目標帳號含兩筆能力紀錄，`checked_at` 非 `null` 並核對對應時間；`null` 變體由正式 WSGI→Node `ticket-unchecked` 與 Node 單元測試覆蓋）；本 VM 未跑 Playwright／PG 16。 |

### 刪改清單

- **新增**：`clients/full_v1/operations.mjs`（672 行，來自 `be109db4`）。
- **修改**：
  - `clients/full_v1/forms.mjs`：移除舊群組 `plan`、`outcomes` 與舊 `metrics`／`support` 動作；新增 `supportSession`、`work.observe`、`metrics.plan`、`support.{inspect,reconcile,resend}`。
  - `clients/full_v1/application.mjs`：移除 `case 'outcomes':`、`case 'plan':`；接通 `SUPPORT` 查閱、`metrics`／`support` 正式讀寫、`work.observe` 與 `IMPROVEMENT` `revisionCard`；保留 `FV1-UI-MERCHANT` 全部邏輯。
  - `clients/full_v1/interaction.mjs`：移除 `scoped` 中的 `'plan'`、`'outcomes'`；新增 `observe` 查核、`#acceptReceipt`、`#retainPlanDrafts`、`metrics` `lastReport`／`receipt` 保留、`support` `resourceKey`、`IMPROVEMENT` `request-decision` 驗證及 `inspect` `pending.body` 淨化（不保留 `approval_id`）。
  - `clients/full_v1/thread-workbench.mjs`：接通 `STORE_VIEWS`（`metrics`、`support`）、`STORE_CONFIRM`、`WORK_WRITES`（`observe`）、`WRITES`（`inspect`）、`renderRevisionDecision`（改善決定）、`renderWork`（改善成果與返回按鈕）、`renderError`（`lastReport`／`receipt`／`STALE_TASK`）、`refreshStore`（`metrics` 不覆寫 `storeReceipt`）、`submitWork`／`submitStore`／`handle`／`goal-*` 草稿。
  - `services/application/http.py`：`Application.run_worker(..., "publication")` 在 `publication.tick` 授權後重驗 `store_session_time` 與 `_check_snapshot`；`Application._dispatch` 允許 `SUPPORT` 讀取 `GET /v1/context`（仍拒絕 `POST /v1/context` 與商家端點）。
  - `tests/full_v1_interaction/{workbench_dom.mjs,interaction.test.mjs,workbench_decisions.test.mjs,thread_timeline.test.mjs,application.mjs,test_client.py,node_tap.py}`：移除未使用 `deferred` 與舊 `plan`／`outcomes` 測試，移植營運測試與 Python→Node 往返案例；更新 `node_tap.py` `CASES` 為 `{interaction: 91, thread_timeline: 31, thread_workbench_dom: 89, workbench_decisions: 258}`。
  - `tests/full_v1_browser/{workbench.spec.mjs,api.spec.mjs}`：`SRC-01` 改用 `clientFiles` 自動涵蓋 `operations.mjs`；在 `FLOW-01`（桌面鍵盤）與 `TOUCH-FLOW`（320px 觸控）加入唯讀 `operationsViews`（UI-13 期間查詢、UI-22 任務查核、零寫入、焦點返回）。
  - `tests/full_v1/application/{test_store_selection.py,test_recovery_operations.py}`：補回 `test_switch_back_between_header_check_and_store_command_requires_new_request`、`test_operations_reject_changed_selection_after_snapshot_validation`、`test_publication_rechecks_selection_and_login_after_tick_grant`、`test_work_trace_retains_original_fee_scale_and_bigint` 及 `SUPPORT` `GET`/`POST /v1/context` 斷言。
  - `specs/full_v1/application/README.md` 與本文件。

### 交付品質與退修規範（§0.7）核對表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `run_worker("publication")` 等鎖／授權後未重驗登入到期與選店切回 | `services/application/http.py::Application.run_worker`、`tests/full_v1/application/test_store_selection.py` | 舊版 `0b5cb68c` 執行 `test_publication_rechecks_selection_and_login_after_tick_grant[switch|expiry]` 2 失敗（未拋出 `PermissionError`）、122 通過 → 修後全過 | `/home/hsinping_hung_cctech_support_com/.cache/fv1-ui-operations-dev-venv/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/application/{test_store_selection,test_recovery_operations,test_improvement_operations,test_http_entrypoint}.py`：193 passed、0 failed、exit 0 | 實庫並行交易與鎖等待待 hosted `db-repository-tests`。 |
| 一次性支援票 `inspect` 不可殘留 `approval_id`、且 `SUPPORT` 須可讀 `GET /v1/context` | `clients/full_v1/interaction.mjs::submit`、`services/application/http.py::_dispatch`、`test_recovery_operations.py`、`test_client.py::test_operational_views[ticket]` | 舊版 `0b5cb68c` `SUPPORT` 呼叫 `GET /v1/context` 回 `403`；移植初期 `pending.body` 殘留 `approval_id` 致 2 項 Node 測試失敗 → 修後 `GET /v1/context` 回 `200`（`available_views: []`）、`POST /v1/context` 回 `403`、`pending.body` 為 `{}` | Node 四套 469/469 passed（exit 0）；`test_client.py::test_operational_views[ticket]` 通過 | 實庫稽核交易 `ENTER`/`INSPECT`/`EXIT` 待 hosted `db-repository-tests`。 |
| UI-13～15、22 與 J-11～13、16 工作台介面及往返驗證 | `clients/full_v1/{operations,forms,application,interaction,thread-workbench}.mjs`、`tests/full_v1_interaction/*` | 舊版缺 `operations.mjs`、仍留 `plan`／`outcomes` 假群組；初版返回按鈕未區分 `metrics`／`support` 且 `refreshStore` 未略過 `metrics` → 修後 469 項 Node 與 2,044 項 Python（含往返）全過 | `node --check clients/full_v1/*.mjs tests/full_v1_interaction/*.mjs tests/full_v1_browser/{workbench,api}.spec.mjs`（exit 0）；`node --test` 469 passed、0 fail、0 skip（exit 0）；venv `pytest -p no:cacheprovider -q tests/full_v1_interaction tests/full_v1/application/{test_improvement_operations,test_recovery_operations,test_store_selection,test_http_entrypoint,test_single_entry_assembly}.py tests/full_v1/{improvement,ops}` 2,044 passed、0 fail、0 skip、384 warnings（exit 0） | 外部邊界皆為 mock／合成替身；hosted `ci-full`（PG 16、遷移、兩套三引擎瀏覽器）待獨審核准後觸發。 |
| PG 測試收集與靜態檢查 | `tests/db/full_v1_{application/test_managed_operations.py,improvement/test_improvement_end_to_end.py,recovery}`、`scripts/validate_repository.py` | 收集無匯入或語法錯誤 | venv `pytest --collect-only -q ...` 149 collected（exit 0）；`python3 scripts/validate_repository.py` 結果見本機最終驗證 | 本 VM 限制不可啟動 PostgreSQL／Playwright／Docker／dev server；未執行 PG 實跑與瀏覽器實跑。 |
| 視覺設計、實機與外部交易界限 | `docs/ux/google-design-specification.md`、`tests/full_v1_browser/{workbench,api}.spec.mjs` | 未修改原型與既有設計系統 | 已改由受管 `OperationsScenario` 的 `operationsFlow` 接進 `FLOW-01`（桌面鍵盤、320px 鍵盤）與 `TOUCH-FLOW`（320px 觸控），`clientFiles` 自動驗 SHA-256 | Google 正式視覺稿與簽核、手機實機／輔具、真實供應商、付款退款與部署均未執行。 |

#### 退修 `9b5e0231`（Claude 獨審，1～4 項）§0.7 修復與驗證

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `9b5e0231` 重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **【1】瀏覽器步驟掛 `DecisionShop`（`threads=None`）必 403（驗收 4、5）** | `tests/full_v1_browser/{api_server.py,api.spec.mjs}`；保留 `services/application/recovery.py::Recovery.require` 403 契約不變 | 舊版 `operationsViews` 在 `DecisionShop` 要求 `GET /v1/support?task_id=` 回 200；既定契約 `test_offline_merchant_can_only_read_the_store_backlog` 通過（清單 200、指定任務 403）→ 新增 `OperationsScenario`（配置 `ThreadRuntime`、受管 `StoreSelection`、`reporting`、`plans`、`SUPPORT` 票券），移除 `DecisionShop` 處錯誤 `operationsViews` 呼叫並改由 `operationsFlow` 執行；`7ca9b67a` 本機未跑 Playwright／PG 16 | venv `pytest -k test_offline_merchant_can_only_read_the_store_backlog`（1 passed, exit 0）；`py_compile` 與 `OperationsScenario` 匯入斷言（exit 0）；`api.spec.mjs` 頂層 `test(` = **32** | 本 VM 禁止啟動 Playwright／PG 16，`7ca9b67a` 未實跑；由修正後候選的手動 `ci-full` 驗證。 |
| **【2】維運詳情遺失 `source`／`fees`，非改善工作不顯示費用（驗收 3）** | `clients/full_v1/{operations,application,thread-workbench}.mjs`、`tests/full_v1_interaction/{workbench_decisions.test.mjs,test_client.py,application.mjs}` | `9b5e0231` Node 探針：`has_source_in_view: false`、`has_fees_in_view: false`、`html_has_account: false`、`html_has_env: false`、`html_has_fee: false`、`booking_renderImprovementResults_empty: true`、`inspect_checked_at_null: REJECTED INVALID_RESPONSE` → 修正後新增 `supportSource`（`null` 標示「原來源帳號　待查」）、共用 `workFees`／`renderFees`（所有工作詳情與維運詳情均保留十進位字串與幣別量尺）、允許 `support.inspect` 的 `checked_at: null` 並顯示「尚無查核紀錄」。並比對 DEV-5～DEV-9（`git diff be109db4..0b5cb68c`）：除 `source`、`fees`、`checked_at: null` 外，其餘回應欄位已相容 | 探針與新增 4 項 Node 測試、`_support_trace`（含 `trace-no-source`）、`exerciseRecovery` 查核／補送前後 `fees` 不變、`test_booking_work_detail_displays_fees_and_scale`、`ticket-unchecked`；venv `pytest` **2,047 passed, 0 failed, 0 skip**（exit 0，含四套 Node **473/473** 與 WSGI→Node 往返）、PG `--collect-only` **149 collected**（exit 0） | 實庫 `business_fee_charge` 查詢與三引擎畫面渲染待 hosted `ci-full`。 |
| **【3】UI-14、UI-15、UI-22 寫入缺乏桌面與 320px 鍵盤瀏覽器覆蓋（驗收 4）** | `tests/full_v1_browser/{api_server.py,api.spec.mjs}`、`docs/ux/unified-conversation/interaction-evidence.md` | 舊版僅唯讀 `metrics`／`support`、主機未配 `plans` 且缺窄屏鍵盤 → 已於 `7ca9b67a` 新增 `operationsFlow` 涵蓋桌面鍵盤、320px 鍵盤（`FLOW-01`）與 320px 觸控（`TOUCH-FLOW`）之 UI-13 兩期報表 → UI-14 比較與交辦（`clarify`／`extend`）→ 改善決定 → `dispatch_improvement` 失聯 `UNKNOWN` → UI-22 原操作 `reconcile` → UI-15 同一 Work `EXTEND`→`STOP` → 支援票 `inspect` 與 PG 事實核對；**`7ca9b67a` 本機未實際執行瀏覽器／PG**，獨審退修抓出兩處斷言不符（見下表），已於本次候選修正 | `node --check` 全部 `.mjs`／`.spec.mjs`（exit 0）；`py_compile`／`OperationsScenario` 匯入通過（exit 0） | `7ca9b67a` 未執行 Playwright／PG 16，實際執行結果以修正後候選之 hosted `ci-full` 為準；`notification.send` 補送、`aftercare.refund` 查核、`source: null`、訂位工作詳情 `fees` 與支援票 `checked_at: null` 由正式 WSGI→Node 覆蓋，未在 `OperationsScenario` 重複建單。 |
| **【4】重複 `taskStates` 缺 `NEW`／`READY`／`VALIDATING` 與 UI-15 路徑誤差** | `clients/full_v1/{operations,thread-workbench}.mjs`、本文件 UI-15 列 | `9b5e0231` 探針：`list_shows_raw_NEW: true`、`list_shows_raw_op: true`、`detail_shows_raw_DISPATCH: true` → 刪除重複 `taskStates`，由 `operations.mjs` 統一匯出 `TASK_STATUS`、`TASK_OPERATION`（補 `aftercare.refund`）、`ATTEMPT_KIND`、`OUTCOME`、`ENVIRONMENT` 供 `thread-workbench.mjs` 共用；UI-15 更正為 `GET /v1/workbench/works/{id}/status`、`POST /v1/metrics/observe` | 更新 `workbench_decisions.test.mjs` 3 處斷言並新增中文對照測試；`node_tap.py` `workbench_decisions` 258 → **262**；Node 四套 **473/473** passed（exit 0）；`validate_repository.py` passed（exit 0；12 原檔、1751 連結、5 JS） | — |

#### 退修 `7ca9b67a`（Claude 獨審，1～3 項）§0.7 修復與驗證

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `7ca9b67a` 依據 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **【1 阻擋，驗收 4、5】支援票 `checked_at` 斷言與情境能力紀錄不符** | `tests/full_v1_browser/{api_server.py,api.spec.mjs}`（保留 `services/organization/install.sql` 與 `capability_evidence` 寫入不變） | `7ca9b67a` 的 `OperationsScenario.build` 經 `_prepare_plans` 對 `north["account"]` 寫入兩筆 `capability_evidence`（`checked_at=now`），`support_action` 回傳 `max(c.checked_at)`，故 `api.spec.mjs` 要求「尚無查核紀錄」必失敗 → `now` 取 `date_trunc('second', clock_timestamp())` 並透過 `self.ids["checked_at"]` 回傳 ISO 字串；`api.spec.mjs` 改為核對 `inspect` 回應 `{ channel: 'OTA', checked_at: host.checked_at }` 非 `null`、畫面不含「尚無查核紀錄」，且 `<time datetime>` 與顯示文字皆等於 `host.checked_at` | `py_compile`／`OperationsScenario` 匯入、`node --check`、頂層 `test(` = **32**；hosted `ci-full`（`workbench-api-browser`）實跑結果記於交審 handoff | `checked_at: null` 變體瀏覽器未涵蓋，由正式 WSGI→Node `ticket-unchecked` 與 Node 單元測試覆蓋。 |
| **【2 阻擋，驗收 3、4】計費事實斷言漏算種子資料 `fee:1`** | `tests/full_v1_browser/api.spec.mjs`（保留 `db/seeds/full_v1::baseline` 種子資料不變） | `7ca9b67a` 要求 `facts.fees` 恰為 1 筆，但 `baseline` 已寫入 `fee:1`（`MESSAGE`、`3`、`TWD`、`iso4217-TWD`），加上 `dispatch_improvement` 共 2 筆必失敗 → 在 `reconcile` 前擷取 `beforeReconcileFees`，於 `reconcile` 後與步驟 7 兩度比對全店 `facts.fees` 完全等於 `beforeReconcileFees`，並依 `dispatched.fee_id` 精確核對 `WORK_COMPLETED` `9007199254740993` `TWD` `iso4217-TWD` | `node --check`、頂層 `test(` = **32**；hosted `ci-full`（`workbench-api-browser`）實跑結果記於交審 handoff | 實際 PG 16 與三引擎瀏覽器以本次手動 `ci-full` 預跑紀錄為準。 |
| **【3 次要】`exerciseRecovery` 來源比對自我比較** | `tests/full_v1_interaction/application.mjs::exerciseRecovery` | `7ca9b67a` 使用 `assert.deepEqual(ui.state.data.source.account_id, ui.state.data.source.account_id)` 永遠通過 → 操作前以 `beforeSource = structuredClone(ui.state.data.source)` 存下來源物件，操作後比對 `assert.deepEqual(ui.state.data.source, beforeSource)` 並核對畫面顯示原來源帳號與環境中文標籤 | `node --test` 四套 **473/473** 與 venv `pytest`（含 `test_original_operation_controls`）**2,047 passed, 0 failed, 0 skip**；`validate_repository.py` 與 `git diff --check origin/dev` 通過 | 本機為 WSGI→Node 往返模擬，PG 16 與三引擎瀏覽器待 hosted `ci-full` 預跑驗證。 |
