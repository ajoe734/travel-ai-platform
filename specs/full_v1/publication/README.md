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
   `register`、`load` 與領取前必須各自確認原 Work 仍屬目前 tenant 且 ID 完全相同；缺失、跨 tenant 或識別不符一律為 `SCHEDULE_CONFLICT`。此衝突在一般渠道拒絕處理前退出：不得呼叫渠道、寫入渠道結果／觀測或推進排程。若已領取後才發現衝突，只釋放該 lease 與保留既有 attempt，不建立渠道結果或新的排程狀態。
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

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| F1：領取後 Work 衝突曾在同一 TX 的 `detail` reload 回滾 lease release | `worker.tick` 將 `_save`（含 release）與 `detail` 分成兩個 `session.command`；`_save` 回傳衝突標記，commit 後才拋 `SCHEDULE_CONFLICT`。 | `test_post_claim_work_conflict_commits_lease_release_without_mutating_publication_state` 只替換 `get_work` 邊界，在 claim 後或渠道回覆後注入缺失：預期 lease 已清，publication／schedule／work_event／outbox 保持領取後快照；恢復 Work 後以原 key RECONCILE、無第二次 write。舊候選 `a4bf2fe5` 的精確靜態路徑為 `tick: _save; return detail` 同一 command，故 detail 的 `load→current_work` 例外會回滾 release。 | a46c67e5 hosted `db-repository-tests` 的兩個 recovery 例失敗，原因是正式 `set_updated_at` trigger 將手動回填的過去時間改回現在，尚未滿足 stale window。測試現僅將 worker 的 lease 時窗縮短至 100ms、自然等待其過期，再以正式 schema、repository 和 `run_due` 查回。 本機 `test_check_guard.py`：26 passed；正式 PG 命令列為 41 skipped（未設 DB，非通過）。 | 外部渠道為 mock；修訂後 hosted PG 結果前不得宣稱 PG 驗收完成。 |
| F2：原 Work 缺失／跨 tenant／同 tenant 錯 ID 的正式排程拒絕 | `schedule.current_work`，`schedule.register/load`，`worker.run_due`。 | PG 案例以 `store["store"]` 組同 tenant 錯 ID，跨 tenant 保留正確 work ID；NOT_STARTED→DISPATCH、LIVE→CHECK、UNKNOWN→RECONCILE 各自拒絕，resolver／渠道均不呼叫，六張表完全不變，恢復 Work 後接回原 task／key。另含 F1 的 claim 後兩個注入時點。 | 本機 PG 未設定時僅會 skipped，非通過；同 SHA hosted `db-repository-tests` 待本輪推送後讀取。 | VM 無隔離 PostgreSQL；不得將 skipped 算通過。 |
| F3：逾期 lease 不得降級成 guard rejection | `worker._perform` 只捕捉 `SCHEDULE_CONFLICT`；lease 到期的 `STALE_ATTEMPT` 留在 guard 外拋出。 | DISPATCH／CHECK／RECONCILE 的 `test_expired_lease_remains_stale_attempt_and_writes_nothing` 均維持 `STALE_ATTEMPT`，零渠道 I/O；因此不會寫 BLOCKED、結果事件或推進排程。 | `/tmp/fv1-publication-venv-codex2/bin/python -m pytest -q tests/full_v1/publication/test_check_guard.py`：23 passed；`tests/full_v1/publication`：132 passed。 | 渠道為 mock；PG lifecycle 由 hosted workflow。 |
| F4：領取前 Work 衝突的可重跑舊版重現，以及既存任務重播 | `schedule.current_work`，`worker.run_due`，`schedule.register`；`test_check_guard.py` 使用完整 publication row。 | `/tmp/claude-review-568/probe3.py`（`PYTHONPATH=. python probe3.py 15a63fa2`）透過正式 `run_due` 在領取前讓 `get_work` 依序回傳缺失、跨 tenant、同 tenant 錯 ID；能力證據固定回 `False` 使其走一般拒絕分支。舊版三種錯配均未拋錯：NOT_STARTED 為 capability 1／event 1／BLOCKED observe 1／schedule advance 1／channel I/O 0；LIVE、UNKNOWN 均為 capability 1／event 1／observe 0／advance 1／channel I/O 0。本候選三種狀態均在 `load→current_work` 拋 `SCHEDULE_CONFLICT`，上述計數全為 0。另合法既存 task 回傳原 ID；既存 task 正確但 repository Work 缺失／跨 tenant／錯 ID 皆拒絕。 | probe 命令如左（review 提供，外部邊界為 mock）；本輪 `test_check_guard.py` 26 passed、`tests/full_v1/publication` 135 passed、`git diff --check` exit 0。 | probe 位於 review 暫存路徑，需在本機保留時才可執行；PG 行為仍以同候選 hosted 驗證。 |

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
