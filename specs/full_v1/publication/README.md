# FV1-PUBLISH　跨渠道差異與週期接續 v1

基線為 dev 5d5814f。沿用 [草稿核對](draft_guard.md)、[原渠道接續](channel_handoff.md)、
[中斷復原](dispatch_recovery.md) 與 [統一執行](../execution/README.md)。
對應完整系統 §10、F08／F10、J-11／14、UI-03／10–12／19–20 的服務端資料。

## 從批准到排程

在同一據點的 StoreSession.command 中，將 channel_changes 放進洞察提案的 content_diff。
以 approve_proposal_for_service_version 取得待批准的完整版本，沿原決策核准內容與各渠道帳號。
每個渠道各有一份差異。以下為單一渠道的合成範例。

```json
{
  "channel_changes": {
    "OTA": {
      "account": "00000000-0000-4000-8000-000000000001",
      "environment": "MOCK",
      "external_ref": "tour-1",
      "if_match": "etag-1",
      "contract_version": "v1",
      "api_product_version": "mock-v1",
      "patch": {"description": "集合地改至北門", "listed": true, "sales_terms": "前一日可改期"},
      "mode": "UPDATE",
      "due_at": "2026-12-20T00:00:00Z",
      "expires_at": "2026-12-31T00:00:00Z",
      "interval_seconds": 3600,
      "notify": "EXCEPTIONS"
    }
  }
}
```

- services/publication/schedule.py 的 prepare(ctx, **command) 接受 InsightService.create_and_prepare_publications 的提案、版本、批准、目標及連接器參數，從 ctx 導出租戶及 PublicationService。回傳 service_version_id 與 publication_id 到 task_id 的 tasks。已經準備的分項可用 register(ctx, publication_id) 重讀原任務。
- 原入口與條件版號必須對到渠道引用的 SYSTEM 來源。僅傳 title、description、listed、sales_terms 中明列的欄位和該渠道已驗證 MARKETING 素材雜湊。未列欄位保持原狀。價格、容量和新交易不在此操作範圍。
- UPDATE 允許一次業務異動，成功後只做週期查回。CHECK 永遠只讀。正整數間隔以秒計。SUMMARY 只入摘要，EXCEPTIONS 的異常另列 alerts，供通知端取用。沒有送達證據不標示已通知。
- control(ctx, task_id, command) 限主管使用 PAUSED、ACTIVE、STOPPED。重新選店後須主管在新範圍 ACTIVE 接回，仍核對原始批准、來源、決策與素材。停止後不能重新啟動。已完成項保留原證據，反向變更另開新版本與批准。
- detail、summary 由已保存的操作、工作事件與渠道證據重建。status 是 ENG-08 原投影，LIVE 表示目標版本已核對，另由 listed 和查回的銷售狀態區分上下架。唯讀渠道由 report_manual(ctx, task_id, evidence_ref) 保存人工證據，獨立查回才可 VERIFIED。follow_order_change(ctx, task_id, order_id, evidence_ref) 核對原案件與成交快照，追加待檢視與通知責任，不改寫原訂單。

## 排程器與渠道邊界

使用 worker.run_due(session, scope, work_id, resolve, authorize=...) 或按 task_id 及 connector 呼叫 tick。
resolve 依租戶、渠道、帳號、環境取得可信 adapter。authorize(ctx, work, task, operation, now) 是由服務組裝端注入的現行政策與帳號授權查詢，必須回傳布林真值。模型輸出不能提供這兩個函式。寫入前另查 ENG-08 完整批准、Work、Case 所有權、資料庫能力證據、連接器身分、來源與素材。查核使用獨立讀取權限。

1. 在短交易內用 operation_schedule、execution_task 與渠道 CAS 同步領取，寫入 execution_attempt。五分鐘租約到期後，仍在派送中的分項只允許查核。第二個短交易重查 fence、控制狀態、批准與能力，離開交易才呼叫渠道。
   `register`（含重播）、`load` 與領取前均核對批准來源、渠道分項、任務及原 Work 的租戶與工作識別。
   原 Work 缺失、跨租戶或識別不符時拋出 `SCHEDULE_CONFLICT`。衝突時不得繼續呼叫渠道、寫入渠道結果或觀測，也不得推進排程。
   若領取後才發現衝突，按原 fence 釋放租約並提交，再拋出衝突。保留既有 attempt 與在途狀態，恢復後以原操作鍵查回，不重送。逾期租約仍回報 `STALE_ATTEMPT`。
2. submit_conditional(tenant, business_key, channel, external_ref, if_match, patch, version, now) 必須由渠道原子比對版號與套用差異，重播沿用原鍵。人工異動造成不符時回覆有證據的不可重試 NOT_APPLIED。沒有條件寫入能力即拒絕。交易逾時轉 UNKNOWN，透過原 token 或有唯一性保證的業務鍵查回。PENDING 遵守 next_check_at。只有帶證據、可重試且確定未套用的失敗才重新領取。
3. read_channel(tenant, channel, external_ref, now) 與原 reconcile 使用 Succeeded 查回，external_reference 為原商品識別，source_revision 為目標版號。data 須含 tenant_id、account、environment、channel、content 與 observed_sales_state。上架使用 LIVE_VERIFIED，下架使用 OFFLINE_VERIFIED。只比較本次指定欄位，保留其他渠道差異。工作事件保留分項結果與證據引用，工作完成由統一彙整核對其他既有責任。

若 Work 已綁定 execution_authorization_id，寫入還須通過統一執行的授權與請求雜湊重驗。
異常與訂單異動分別追加 publication.exception、publication.order_change 到 publication_schedule
outbox，僅攜帶工作、任務與工作事件序號。相同分項、原單與證據引用重播不重建通知。
排程頻率由批准內容決定，呼叫 run_due 的外部時鐘、真實渠道 adapter 與通知投遞由組裝端提供。

## FV1-PUBLISH 驗收與重跑

此為母卡新增功能，沒有前輪退修。5d5814f 的 ENG-08 有獨立分項、核對與人工證據，
缺少本版 prepare、register、run_due 與條件異動介面，舊版無可重跑的相同入口。
下表對應測試檔位於 tests/full_v1/publication 與 tests/db/full_v1_publication。
政策端點與渠道 SDK 使用模擬，資料庫測試走正式 migration、app_role、StoreSession 與 repository。

### FV1-UI-WORKSPACE-DEV-2 原 Work 衝突保護

母卡 `FV1-UI-WORKSPACE` 從 `schedule.prepare/register` 及 `worker.run_due/tick` 接回。
原始設計來自 Codex 的 `80612611..d2a406af` 草稿，對照 `aaa084a6`、`3ea6a8af` 與 `6bbb32f8`。
本次沿用 [#568](https://github.com/ajoe734/travel-ai-platform/pull/568) 的五檔歷史，未引入草稿的
`_register_missing` 或第二套派送流程。應用組裝、受管登錄、UI 與實機驗收仍由母卡接續。

#### 重現與修正

以 `f2879caf3b025d4e73bfc7f1890b4bef1aa47e1d` 的 [守衛測試](../../../tests/full_v1/publication/test_check_guard.py) 對照下列版本。
每個舊版以 `git archive <SHA> services db connectors specs` 解到獨立空目錄，放入
`git show f2879caf:tests/full_v1/publication/test_check_guard.py` 的輸出，命名為 `test_check_guard.py`。
在該目錄以 `python -m pytest -q test_check_guard.py --tb=short -k '<下表篩選式>'` 執行。
單測模擬儲存、批准與能力查詢、外部渠道。已領取案例提供已提交的 `Claim`，實跑
`tick → _perform → _save` 及正式 `load`，模擬交易例外時還原租約。實際交易另以 PostgreSQL 驗證。

| Finding／驗收 | 原始碼與修正 | 舊版重現 → 修正結果 | pytest 篩選式與證據 | 驗證邊界 |
| --- | --- | --- | --- | --- |
| F1 領取後或渠道回覆後衝突 | `worker._save` 按原 fence 釋放，`tick` 提交後才拋錯，不在同一交易重讀 `detail`。 | `a4bf2fe5` 的 18 例中，交易回滾導致租約仍屬原持有者。修正後 18 例均已清除，原 attempt 保留。 | `post_claim_conflict and (after_claim or after_reply)` | 三種動作、三種錯配、兩個時點。回覆後才發現衝突時已有一次 I/O，不追加結果或重送。 |
| F2、F4 登錄重播與領取前衝突 | `schedule.current_work/require_work` 檢查 `get_work` 的租戶與 ID。`_claim` 讓衝突直接退出一般拒絕處理。 | `7c4303f9` 的重播 3 例與到期處理 9 例皆未拋錯。修正後全數拋出 `SCHEDULE_CONFLICT`。 | `formal_run_due_rejects or (register_rejects_invalid and True)` | 另以 `claim_uses_formal_action` 9 例驗證 `load` 通過、`_gate` 才失配。 |
| F3 租約逾期 | `_perform` 在政策例外處理外拒絕逾期 lease。 | `a4bf2fe5` 3 例未拋錯，修正後皆為 `STALE_ATTEMPT`，沒有渠道結果與排程異動。 | `expired_lease` | 不借用過期 fence 代下一位持有者寫入。 |
| 原工作在呼叫端重讀時不符 | `run_due` 比對請求的工作，`follow_order_change` 在讀訂單前再次核對，`_claim.approved` 核對執行層鎖內重讀，另處理 `WORK_NOT_FOUND`。 | `7320146b` 的 7 例中 5 例未拒絕，缺失工作導致一次 `TypeError`，跨租戶重讀走到模擬的渠道領取才發生版本衝突。`0d83077c` 起 7 例均依契約拒絕。 | `order_followup or task_from_another_work or rechecks_parent` | 在儲存邊界注入錯配，未改共用執行引擎。 |
| 已批准來源、既存任務或最後一次重讀失配 | `_source_work_id` 核對來源與渠道列，登錄和讀取均核對任務租戶。`_save` 涵蓋 `record_connector_result → _require_schedule → load`。 | `2637073d` 3 例重播未拒絕、1 例缺少工作識別拋 `KeyError`、6 例未釋放租約。`f2879caf` 10 例通過。 | `inconsistent_work_binding or during_save` | `DISPATCH` 與 `RECONCILE` 會進入結果入庫前的再次核對，`CHECK` 在 `_owned` 核對。 |

上表舊版各組均退出 1，`f2879caf` 同組合計 50 例通過、退出 0。
在 `test_formal_run_due_rejects_before_resolver_or_channel_io` 的 `scheduled` fixture 內，時間固定在有效期內，能力證據查詢回傳 `False`。
在 `run_due` 返回或拒絕後讀取各 mock 的 `call_count`，含 `ensure_capability`、`append_work_event`、`observe_publication`、`append_observation`、`advance_schedule` 及渠道讀寫。
以下每格為每一種錯配各自的次數，分別注入缺失、同 ID 跨租戶及同租戶錯 ID。

| 版本與分項 | resolver | 渠道能力判定 | 結果事件 | BLOCKED 觀測 | attempt 觀測 | 排程推進 | 渠道讀寫 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `7c4303f9` NOT_STARTED → DISPATCH | 1 | 1 | 1 | 1 | 0 | 1 | 0 |
| `7c4303f9` LIVE → CHECK | 1 | 1 | 1 | 0 | 0 | 1 | 0 |
| `7c4303f9` UNKNOWN → RECONCILE | 1 | 1 | 1 | 0 | 0 | 1 | 0 |
| `f2879caf` 三種分項各自拒絕 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

#### 獨審與檢查紀錄

- Claude 在 `bb527ee4` 複驗前輪退修。Antigravity 對 [#568](https://github.com/ajoe734/travel-ai-platform/pull/568)
  的 `7320146b77ef0bad6dc1e567a8e6a71b7b259e59` 核准。該 PR 的 CI 模擬合併檢出
  `88f67387541746a2d46c505b120ebe415e03de73`。[migration](https://github.com/ajoe734/travel-ai-platform/actions/runs/52185324206/job/161372168462)
  與 [PostgreSQL 16](https://github.com/ajoe734/travel-ai-platform/actions/runs/52185324206/job/161372168524)
  成功，1707 例含週期發布 41 例，另有兩項 [Workbench](https://github.com/ajoe734/travel-ai-platform/actions/runs/52185324134) 成功。
- [52185324206 第 1 次執行](https://github.com/ajoe734/travel-ai-platform/actions/runs/52185324206/job/161372168129)
  的 `validate` 為 8645 通過、3 失敗。第一個失敗在 `tests/ci/test_ci_select_tests.py:1624`，
  `services/billing/export.py` 變更仍選入 `tests/voice_evidence_test.py`，違反原先的排除斷言。
  `tools/development-orchestrator/common.py` 與 `AGENTS.md` 同樣失敗。
  `python -m pytest -q tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository`
  在乾淨的 `dev 7c4303f9` 與 `f2879caf` 各 3 失敗、3 通過，退出 1。共用選案驗收由
  [#586](https://github.com/ajoe734/travel-ai-platform/pull/586) 處理，本卡未改動選案器或其測試。
- [#592](https://github.com/ajoe734/travel-ai-platform/pull/592) 的 `2637073d` 檢查由後續提交取代，
  取消結果不計入通過。`f2879caf` 的 `python -m pytest -q tests/full_v1/publication` 為 184 例通過，
  其中守衛單檔 75 例。加跑 `tests/full_v1/execution`、`tests/publication_service_test.py` 與
  `tests/connector_{result_status_consistency,success_reference,pending_unknown_reference,reconciliation_token}_test.py`
  合計 382 例通過。以上及四個 Python 檔的 `py_compile`、`python3 scripts/validate_repository.py`、
  `git diff --check origin/dev...HEAD` 均退出 0。
- `f2879caf` 的 PR 模擬合併檢出 `3eaad66460df137cabc0733c47b890d6799163f8`。
  [migration](https://github.com/ajoe734/travel-ai-platform/actions/runs/52371458562/job/161988658469) 通過。
  [PostgreSQL 16](https://github.com/ajoe734/travel-ai-platform/actions/runs/52371458562/job/161988657806)
  執行 `pytest tests/db -v` 退出 0，1711 例通過，含發布 65 例。兩項 [Workbench](https://github.com/ajoe734/travel-ai-platform/actions/runs/52371458559)
  也通過。[validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/52371458562/job/161988658472)
  為 8694 通過、3 失敗，退出 1，失敗位置與 #568 的三例相同。
- [週期發布](../../../tests/db/full_v1_publication/test_periodic_publication.py) 共 45 例通過。
  `test_prepare_rolls_back_version_and_proposal_if_register_rejects_work` 三例比對登錄拒絕前後的提案、版本、渠道、任務與排程，再用原批准完成登錄。
  `test_run_due_rolls_back_original_work_conflict_then_resumes_with_same_task_and_key` 九例逐一經 `register`、`tick` 與 `run_due`，
  驗證任務及九張表不變，恢復後依原任務與操作鍵派送、查詢或查回。
  `test_post_claim_work_conflict_commits_lease_release_without_mutating_publication_state` 三例在領取後、回覆後及入庫前拒絕，
  僅釋放原租約，既有嘗試及排程保持領取時快照，以原鍵查回，無第二次寫入。
  另通過有效批准、過期、撤回、批准與雜湊錯配、政策拒絕、暫停、停止及雙連線競爭復原測試。
- `a46c67e5` 曾有兩例復原失敗，因為 `set_updated_at` 會覆寫測試回填的時間。
  現保留首次領取的五分鐘租約，釋放後才將測試的復原門檻縮為一秒並等待 1.1 秒。
  上述資料庫測試以正式 migration 與 repository 執行，在 `get_work` 注入異常回傳，渠道與政策端點模擬。
  本機未啟動服務。未執行真實渠道操作、通知投遞與部署。新候選的獨審及完整 CI 以該 SHA 的紀錄為準。

#### 同步 #586 前後

- `ae566b4c` 在舊基線 `7c4303f9` 執行
  `python scripts/ci_select_tests.py --base origin/dev --head HEAD --run -q --tb=short --disable-warnings`，
  選入 85 檔，3413 通過、3 失敗，退出 1。失敗仍是上述三個選案斷言。
  在隔離目錄以 `git archive` 匯出 #586 的 `bae932c2`，加上本卡五檔並建立暫存 Git 索引，
  兩個選案相關檔案均與 #586 原版相同。單跑上述選案函式六例通過，退出 0。
- #586 以 `62d8426d3dc2ac636beb1a14bedaccf10299483e` 合入 `dev` 後，本卡在原分支
  `git merge origin/dev` 產生 `be8f73578836cb93480b39cbd244eb7a2d15ebe9`。
  再跑 `test_selection_on_the_current_repository` 為 6 例通過，發布、執行與渠道回歸 382 例通過，
  `py_compile`、`python3 scripts/validate_repository.py` 與 `git diff --check origin/dev...HEAD` 均退出 0。
  與 `origin/dev` 比對僅本卡五檔，四個 Python 檔與 `f2879caf` 相同。
  交審版本的快速檢查、PR 合併檢出與同版獨審紀錄見 [#592](https://github.com/ajoe734/travel-ai-platform/pull/592) 及本卡交接。

### FV1-PUBLISH 情境對照

| 情境 | 正式位置與修正 | 驗證案例 |
| --- | --- | --- |
| 028、029、032 寫入逾時、三成功兩失敗及授權恢復 | worker._claim、_perform、_save，plan.next_action、result_state，service.claim_reconciliation 保留原鍵、租約及既有結果 | test_periodic_plan 的五渠道案例、test_channel_resume、test_dispatch_recovery、test_periodic_work 的 retry、timeout、revoked |
| 030 停止與部分生效 | schedule.control、detail 及 worker._owned，未送出取消，已送出持續查回，復原須另批准 | stop_before、stop，test_in_flight_reconcile_even_after_expiry |
| 031 唯讀原系統及人工證據 | schedule.report_manual、channel_handoff._evidence，人工與渠道查回分存 | manual、check、test_channel_handoff |
| 046 到期、政策與登入切換 | worker._gate、engine.validate_dispatch_preconditions、draft_guard._resumed，每輪及送出前重查 | policy、relogin、test_periodic_plan 的到期案例 |
| 053、057 素材撤權、來源改版及人工異動 | draft_guard.check_draft、publication_repository.channel_source、plan.target、matches 與渠道 if_match | test_draft_guard、changed、stale、test_offline_requires_the_exact_channel_content_and_evidence |
| 訂單異動與彙整 | schedule.follow_order_change、event、summary，未變更原成交條件 | test_periodic_work 核對同案、跨租戶拒絕、重播及異常 outbox |

- 5b3fc93 [初版 PostgreSQL 16](https://github.com/ajoe734/travel-ai-platform/actions/runs/50590838977/job/156104214733) 的 pytest tests/db -v 退出 0，816 通過。dd335a9 [擴充批次與人工接續](https://github.com/ajoe734/travel-ai-platform/actions/runs/50591269416/job/156105548923) 同命令退出 0，821 通過，含全部 11 個排程情境。
- d7eb1dab75f8cb324a7544cfb2ac8f800d3ed1a8 加入 outbox 與已綁定執行授權的核對。Python 虛擬環境採 db/requirements.txt。python -m pytest -q tests/full_v1/publication 為 109 通過，python -m pytest -q tests --ignore=tests/db 為 2956 通過，以上均退出 0。python3 scripts/validate_repository.py 通過，原件 12、連結 827、JavaScript 5。git diff --check origin/dev 退出 0。
- VM 未設定 ENG02_ADMIN_DATABASE_URL，本機先前 DB 專項 40 略過，擴充後單檔 11 略過，均不計入通過。未執行瀏覽器、真實渠道寫入、通知送達或正式部署。真實供應商的條件寫入及查回語意仍需外部驗收。
- d7eb1da 的 [PostgreSQL 16 與 outbox 重播檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/50591586187/job/156106487503) 以 pytest tests/db -v 退出 0，821 通過，包含上述 11 例。該次 validate、db-migration-lifecycle 也通過。交審提交僅續補本節證據，候選 SHA 的 CI 以同版 PR 為準。

## PR #250 第一輪退修與驗收

Antigravity 退修基線為 ecacccee35d6d4d6558bc57ae5d73eb53496ba05。dc278ce17d2d407920ee7a64a9b592d61610e0c3 只加測試，保留原服務、repository 與 migration。下表案例均在 tests/db/full_v1_publication/test_periodic_publication.py，除五渠道外均為 test_periodic_work 的參數。CI 使用 PostgreSQL 16、正式 app_role、StoreSession、repository 與 worker，外部渠道和政策端點模擬。make_due 只移動排程與任務的下次執行時間。

| 退修與驗收 | 觸發與修改位置 | 驗收案例與判準 |
| --- | --- | --- |
| F1、046 | schedule.register 以同租戶 Work 與 Case 讀鎖取得 owner_revision，重播不刷新舊任務 | owner 接手交還後首次送出，owner_stale 註冊後又接手則拒絕 |
| F2、029、032 | publication_repository.reopen_restricted 保留送出版本。重試遭拒後限同渠道業務鍵、同分項 READY 任務、同目標、無查回版本或在途 token 才重開 | retry_guard 先有證據確認 NOT_APPLIED，重試領取後政策拒絕，恢復時沿用原鍵 |
| F3、031 | plan.observed、worker._save 拒絕缺證據、空白引用、時間無效或越界。schedule.detail 將 CHECK 與人工 UPDATE 分開 | empty、blank、bad_time 不寫完成證據並釋放租約。readonly_diff、readonly_bad、readonly_match 分別顯示 DIFFERENT、UNVERIFIED、MATCH，查前為 AWAITING_VERIFICATION。manual 仍分列人工與系統證據 |
| F4、046 | worker._authorization_task 取同 Work 的執行授權及原批准，依服務、版本、渠道與帳號選出原項目，交 engine._default_schedule_auth_check 重驗。schedule.load 仍核對完整執行快照，_check_dispatch 重驗批准內容 | auth_ok 可送出。auth_expired、auth_revoked、auth_mismatch、auth_hash 分別拒絕過期、撤回、不同批准、錯誤清單雜湊 |
| F5、030 | worker._save 在渠道 I/O 前遭拒時保存原因並釋放租約，schedule.event 不產生渠道異常，detail 保留 LIVE | live_pause、live_stop、live_denied 核對原因及 outbox，check_stop 在首次唯讀領取後仍能停止 |
| 028、029、032 | worker.run_due 由正式排程接續 | timeout 用原 business_key 查回 UNKNOWN，僅寫一次。test_five_channels_resume_only_two_failed 同 Work 五個帳號與來源，首輪三 LIVE 兩 FAILED，次輪只重試兩筆並核對每個寫入鍵 |
| 053、057 | 沿用上表 draft_guard、channel_source、if_match 與查回比對 | changed、stale 與既有素材及來源回歸，舊版不得覆寫 |

執行授權的 manifest_hash 依 AuthorizationService.issue_execution_authorization 將 item_id 排序後計算。批准型授權可綁完整批准清單或當前渠道單項。若只持有其他子集的雜湊，無法證明該渠道包含在內，拒絕派送。執行任務和 attempt 仍保留含 publication_id 的計畫雜湊。批准型測試以既有 ENG-08 批准和 PostgresAuthorizationRepository.put_authorization 寫入授權，驗證範圍為排程重驗，未測外部授權簽發服務。

### 退修前後證據

- [舊程式加回歸案例 dc278ce](https://github.com/ajoe734/travel-ai-platform/actions/runs/50593474784/job/156112265008) 執行 pytest tests/db -v 退出 1，824 通過、12 失敗。F1 owner、F2 retry_guard、F4 auth_ok 卡在 BLOCKED。F3 empty 與 blank 誤判 MATCH，bad_time 拋 ValueError，readonly_diff 與 readonly_bad 待查時誤判 RESTRICTED。另四例因模擬渠道未提供 lookup_publication 及三個 LIVE 案例多等一次 PENDING，不能作為產品缺陷證據。前者於 c0aee16 補齊，後者於 84a6bad 修正。中間版 [657de76](https://github.com/ajoe734/travel-ai-platform/actions/runs/50593737130/job/156113069930) 與 [0c7752b](https://github.com/ajoe734/travel-ai-platform/actions/runs/50593872749/job/156113496053) 分別 834、837 通過，各有上述三例失敗，均退出 1。
- F5 以 git archive 匯出 ecacccee，加入 84a6bad 的 tests/full_v1/publication/test_check_guard.py，執行 python -m pytest -q tests/full_v1/publication/test_check_guard.py 退出 1，正式 _save 與 event 將 POLICY_DENIED 遺失為 None。此單測以替身接收持久化呼叫，正式 PG 覆蓋見下。F3 在 c1d8fe7 加入 800e57e 的 test_periodic_plan.py 以相同 pytest 選項重跑，空引用仍命中 matches，1 失敗、13 通過，退出 1。
- 84a6baddb6b379e774a51a578ed7c1cce1ffa1a5 的 [提交 CI](https://github.com/ajoe734/travel-ai-platform/actions/runs/50594325413/job/156114863686) 和 [PR CI](https://github.com/ajoe734/travel-ai-platform/actions/runs/50594332214) 均通過。提交的 pytest tests/db -v 退出 0，840 通過，含上述 30 個排程案例，無失敗或略過。validate 及 db-migration-lifecycle 均通過。本機 python -m pytest -q tests/full_v1/publication 為 110 通過，python -m pytest -q tests --ignore=tests/db 為 2957 通過，均退出 0。交審提交只補此驗收紀錄，最終 CI 以 PR 同版結果為準。
- 本機未設定 ENG02_ADMIN_DATABASE_URL，排程單檔在 0c7752b 略過 30 例，未計入通過。未啟動本機資料庫、瀏覽器或產品服務，未執行真實渠道寫入、通知送達與部署。
