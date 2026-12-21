# FV1-IMPROVEMENT-COST：Thread／渠道成本溯源與四面向經營改善 §0.7 驗收紀錄

- **基線 SHA**：`2b16298e811df8fd602446ef667fa43c5f9218e6`（`origin/dev`）
- **修訂沿革**：初版候選 `8af8c3e3db4c2358bf0615fb1f4c6d48a9e49915`（Codex 唯讀獨審退修 3 項）→ 修復提交 `7607acd7851ab711158acfab616707a55224a675`
- **對應規格**：UCV-05、UCV-12、ADR 0007–0009、F09、F11、`V1-AT-037..042`、`V1-AT-048`、`V1-AT-054`、`V1-AT-056`、`ENG-11`、`ENG-12`、`AOH-07`、`AOH-08`
- **無新增外部元件**：本次未新增任何第三方套件、服務或 migration（符合 OSS-02 既有邊界）。
- **接回原則**：沿用既有 `services/insights/`、`services/billing/`、`db/repository/{insight,billing}_repository.py` 單一分析與計費帳本，保留 #27 草稿及 `FV1-IMPROVEMENT-COST-DEV*` 全部既有契約與回歸歷史。

## 1. 本次補強與退修修復內容

### 1.1 `db/repository/insight_repository.py`
- `read_improvement_order_rows`：在 `operational_cost_record` 查詢補回 `quantity::text AS quantity`、`unit`、`evidence`（既有消費者忽略多餘欄位）。
- `read_improvement_work_rows`：
  - `has_human_ownership` 納入 `HUMAN_MERCHANT` 與 `REPLY` scope（`o.scope = 'REPLY' AND o.case_id = w.case_id AND o.work_id IS NULL`）。
  - 新增時間截止（`<= as_of`）欄位：`has_thread_handoff`（`Thread.LeaseEvent` 人工接手狀態、無對應 outbox 之 raw `reply_lease`、`Conversation.TAKEOVER`）、`has_human_reply`（`conversation_event.event_type='HUMAN_RESPONSE'` 並補 `JOIN case_conversation` 避免跨案外溢）、`has_voice_transfer`（`voice_transfer`）。
- `read_improvement_case_rows`：補回 `thread_ids` 與 `channels`（合併 `channel_session` 與 `voice_session`），並補 `JOIN case_conversation` 避免 `case_id IS NULL` 文字 session 配給同 Thread 全部案件。
- 新增 `validate_proposal_evidence_refs_syntax`、`verify_proposal_evidence_refs`、`classify_proposal_evidence_refs`：
  - 遞迴核對 `tenant_id`、`case_id` 與 UUID 格式（先核 scope mismatch 再核格式），並向 `thread_case`、`channel_session`+`case_conversation`、`operational_cost_record`、`settlement_entry`、`operating_insight` 查詢本租戶權威關聯。
  - 強制接回 `create_insight` 與 `create_proposal` 寫入前驗證。
- `read_proposal_execution_state`：移除 `OR tc.thread_id = ANY(...)`、改為僅依 `tc.case_id` 並 `JOIN case_conversation` 列出案件權威 `source_channels`；另回傳 `verified_proposal_evidence_refs` 與 `unverified_proposal_evidence_refs`。

### 1.2 `services/insights/`
- `sources.py`：
  - `_is_manual_recovery` 與 `summarize_operations_breakdown` 納入 `thread_handoff`、`human_reply`、`voice_transfer`（僅在為 `True` 時列於 `manual_recovery_reasons`，維持 100% 向下相容）。
  - `summarize_customer_breakdown` 新增 `channel_counts`，保留沉默／未知案件為 `None`（不計滿意）。
  - 新增 `summarize_cost_provenance(order_data, period_start=..., period_end=...)`（並由 `services/insights/__init__.py` 匯出）：依 `(currency, currency_scale_ref)` 分開彙整 `GMV`／`PLATFORM_REVENUE`／`CHANNEL_COMMISSION`／`SUPPLIER_PAYABLE`（含沖回），依 `cost_kind`（`MODEL`/`VOICE`/`QUERY`/`MESSAGE`/`HUMAN`）與 `channel` 列出 `ACTUAL`/`ESTIMATED`/`INCOMPLETE`、未成交成本、`supersedes_cost_id` 補正鏈與截止點缺價，明示 `gmv_is_not_revenue=True` 與 `missing_cost_is_not_zero=True`。
- `service.py`：`record_observation` 與 `propose_change`（替代建立入口）均於寫入前執行 `repo.verify_proposal_evidence_refs`。
- `workflow.py::launch_improvement_work`：寫入前先執行 `validate_proposal_evidence_refs_syntax`，並於交易內鎖定 `case_record` 後、`create_work` 前執行 `verify_proposal_evidence_refs`（偽造／不存在／他租戶／他案 `thread_id` 皆零寫入）。
- `review.py::build_effect_review` 與 `workflow.py::review_improvement_effect`：將 `source_channels`（案件權威渠道）、`proposal_evidence_refs`（僅含 DB 核實通過之引用）與 `unverified_proposal_evidence_refs`（未核實或原始透明引用）明確分離；未傳核實結果時不原樣回傳原始 `proposal["evidence_refs"]` 冒充已核實。

### 1.3 `services/billing/results.py` 與 `db/repository/billing_repository.py`
- 契約與 `REPLY_DELIVERY` 穩定起點、`_verify_session_for_case` 詳見 [thread_usage_cost.md](../billing/thread_usage_cost.md)。

## 2. §0.7 驗收與 Codex 退修核對表（`8af8c3e3` → `7607acd7`）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`8af8c3e3`）→ 修正版結果（`7607acd7`） | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Finding 1 / `[cost_replay]`（F11、V1-AT-054）：`REPLY_DELIVERY` 回執到達後改以 `received_at` 作為起點，導致同參數重播報錯 | [results.py](../../../services/billing/results.py) `_verify_reply_delivery_usage`；[thread_usage_cost.md](../billing/thread_usage_cost.md) | 舊版 `8af8c3e3db4c2358bf0615fb1f4c6d48a9e49915`（Codex 退修並經本機 probe 重現）：`T0` `DeliveryAttemptStarted` 寫入 `INCOMPLETE` 後加入同 attempt `T1` `DeliveryAttemptRecorded DELIVERED` 並重播，實得 `PROBE1_AFTER_RECEIPT: RepositoryError: 耗用觀測時間早於回覆投遞嘗試時間`（`services/conversations/delivery.py:232–253` 兩筆本就分時寫）。修正版 `7607acd7851ab711158acfab616707a55224a675` 同時查核 `Started` 與 `Recorded` 並保留穩定 `Started.occurred_at`；回執前後同列重播、早於開始拒絕與 `INCOMPLETE→ACTUAL` 補正皆通過 | `tests/full_v1/billing/test_thread_usage_cost.py`（exit 0，`3 passed`）；`tests/full_v1/billing/ tests/full_v1/improvement/ tests/insight_service_test.py`（exit 0，`512 passed, 2 warnings`）；PG16 回歸見 [test_thread_cost_improvement_e2e.py](../../../tests/db/full_v1_improvement/test_thread_cost_improvement_e2e.py)（本機 `198 skipped`） | 本機 VM 無 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，hosted PG16 CI 待 PR #399 執行；真實供應商帳單回執、電信分鐘數與 RAGFlow 實價待 `VOICE-E2E-TRAVEL-01` |
| Finding 2 / `[metric_provenance]`（F09、V1-AT-037/038/041/042/048/056）：分案 session 錯配跨案寫入與 `case_id IS NULL` 文字 session 配給同 Thread 全案件 | [results.py](../../../services/billing/results.py) `_verify_session_for_case`／`_verify_async_media_usage`／`_verify_human_handoff_usage`／`record_thread_usage_cost`；[insight_repository.py](../../../db/repository/insight_repository.py) `read_improvement_case_rows`／`read_improvement_work_rows`；[billing_repository.py](../../../db/repository/billing_repository.py) `cost_summary_by_outcome` | 舊版 `8af8c3e3` probe：同 Thread 下案件 A 專屬 `VOICE` session、案件 B 的 `ASYNC_MEDIA` 帶入 A session，實得 `PROBE2_CROSS_CASE_VOICE: case_id_matches_b= True channel= VOICE`；靜態核對 `insight_repository.py:470–483, 610–624` 缺 `case_conversation` JOIN。修正版 `7607acd7` 強制核對 `cs.case_id` 與 `case_conversation`，涵蓋 `ASYNC_MEDIA`／`Thread.LeaseEvent`／`Conversation.TAKEOVER`／`CONVERSATION_EVENT`／`HUMAN_RESPONSE` 排除，跨案錯配零寫入，合法分案與共用房通過 | `tests/full_v1/billing/`（exit 0，`28 passed, 2 warnings`）；上述 `512 passed`；PG16 新增 `test_thread_split_cases_shared_channels_and_session_mismatch_pg`（待 hosted CI） | hosted PG16 實跑待 PR #399 `db-repository-tests`；無真實銀行匯率／外部 OTA 或部署環境 |
| Finding 3 / `[improvement_work]`（F09、V1-AT-039/040）：僅比對呼叫者自填 `tenant_id`、`propose_change` 旁路直寫、`source_channels` `case OR thread` 混入無關渠道、`review` 原樣回傳未核實引用 | [insight_repository.py](../../../db/repository/insight_repository.py) `validate_proposal_evidence_refs_syntax`／`verify_proposal_evidence_refs`／`classify_proposal_evidence_refs`／`create_insight`／`create_proposal`／`read_proposal_execution_state`；[service.py](../../../services/insights/service.py) `record_observation`／`propose_change`；[workflow.py](../../../services/insights/workflow.py) `launch_improvement_work`／`review_improvement_effect`；[review.py](../../../services/insights/review.py) `build_effect_review` | 舊版 `8af8c3e3` probe：`launch_improvement_work` 帶入本租戶加偽造 `thread_id` 越過檢核至 `conn.transaction()`（`PROBE3_LAUNCH_SPOOFED_THREAD: AttributeError 'NoneType' object has no attribute 'transaction'`）；`propose_change` 繞過檢核（`PROBE3_PROPOSE_CHANGE_BYPASS: accepted_foreign_tenant= True`）；`build_effect_review` 原樣回傳未核實引用（`PROBE3_REVIEW_ECHO: [{'tenant_id': 't-b', 'thread_id': 'fake'}]`）。修正版 `7607acd7` 於全入口寫入前查本租戶權威關聯、`source_channels` 改僅依 `case_id` + `case_conversation`、並分離 `proposal_evidence_refs`（核實）與 `unverified_proposal_evidence_refs`（未核實） | `tests/full_v1/improvement/test_thread_cost_provenance.py`（exit 0，`4 passed`）；`tests/full_v1/improvement/ tests/insight_service_test.py`（exit 0，`484 passed`）；PG16 擴充 `test_improvement_work_traces_back_to_source_channels_and_cross_tenant_fails_closed` 覆蓋合法、偽造本租戶+他租戶/不存在/他案 thread、畸形 UUID 與混雜舊提案隔離（待 hosted CI） | hosted PG16 實跑待 PR #399 CI；UI-13～15 前端畫面與正式商家發布驗收由 `VOICE-E2E-TRAVEL-01` 承接 |

## 3. 本機驗證紀錄（VM 環境）

### 3.1 修復版 `7607acd7851ab711158acfab616707a55224a675` 檢查結果
- 執行環境：Python 3.12.3（`/tmp/aftercare2env/bin/python`，含 `pytest 8.3.4`、`psycopg 3.2.3`）；系統 `python3` 缺 pytest。依 VM 限制不啟動 Docker Compose、dev server、Playwright 或本地 PostgreSQL。
- `python3 -m py_compile services/billing/results.py db/repository/billing_repository.py db/repository/insight_repository.py services/insights/service.py services/insights/workflow.py services/insights/review.py tests/full_v1/billing/test_thread_usage_cost.py tests/full_v1/improvement/test_thread_cost_provenance.py tests/db/full_v1_improvement/test_thread_cost_improvement_e2e.py`：exit 0。
- `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/billing/test_thread_usage_cost.py`：exit 0，`3 passed in 0.22s`。
- `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/billing/`：exit 0，`28 passed, 2 warnings in 0.50s`。
- `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/improvement/ tests/insight_service_test.py`：exit 0，`484 passed in 1.77s`。
- `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/billing/ tests/full_v1/improvement/ tests/insight_service_test.py`：exit 0，`512 passed, 2 warnings in 1.63s`。
- `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest -p no:cacheprovider -q tests/db/full_v1_billing/ tests/db/full_v1_improvement/`：exit 0，`198 skipped, 11 warnings in 1.69s`（未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`）。
- `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest -p no:cacheprovider -q tests --ignore=tests/db`：exit 0，`4124 passed, 1422 warnings in 119.91s`。
- `git diff --check`：exit 0。
- `python3 scripts/validate_repository.py`：exit 0（`Repository checks: passed`，12 original files verified，1204 local documentation links checked，5 JavaScript scripts checked）。
- 未執行項：真實供應商／電信／RAGFlow／金流交易、瀏覽器 E2E、本地 PostgreSQL 16（交本 PR #399 hosted CI `db-migration-lifecycle` 與 `db-repository-tests`）。

### 3.2 前輪 `8af8c3e3db4c2358bf0615fb1f4c6d48a9e49915` 紀錄（保留歷史）
- Codex 審查結論：退修（上述三項 finding，其中 1、2 經合成 probe 重現，3 經本輪補 probe 與靜態核對確認）。
- Codex 本機檢查：`python3 scripts/validate_repository.py`、`git diff --check HEAD~2` 均 exit 0；`/tmp/aftercare2env/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/{billing,improvement} --disable-warnings`（`492 passed, 2 warnings, exit 0`）。
- 前輪 Antigravity 本機完整非 DB 回歸：`4122 passed, 1422 warnings in 114.34s`（exit 0）；`tests/db/full_v1_billing/ tests/db/full_v1_improvement/`（`197 skipped, 11 warnings`）。
