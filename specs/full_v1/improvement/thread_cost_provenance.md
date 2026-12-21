# FV1-IMPROVEMENT-COST：Thread／渠道成本溯源與四面向經營改善 §0.7 驗收紀錄

- **基線 SHA**：`2b16298e811df8fd602446ef667fa43c5f9218e6`（`origin/dev`）
- **對應規格**：UCV-05、UCV-12、ADR 0007–0009、F09、F11、`V1-AT-037..042`、`V1-AT-048`、`V1-AT-054`、`V1-AT-056`、`ENG-11`、`ENG-12`、`AOH-07`、`AOH-08`
- **無新增外部元件**：本次未新增任何第三方套件、服務或 migration（符合 OSS-02 既有邊界）。
- **接回原則**：沿用既有 `services/insights/`、`services/billing/`、`db/repository/{insight,billing}_repository.py` 單一分析與計費帳本，保留 #27 草稿及 `FV1-IMPROVEMENT-COST-DEV*` 全部既有契約與回歸歷史。

## 1. 本次補強內容

### 1.1 `db/repository/insight_repository.py`
- `read_improvement_order_rows`：在 `operational_cost_record` 查詢補回 `quantity::text AS quantity`、`unit`、`evidence`（既有消費者忽略多餘欄位）。
- `read_improvement_work_rows`：
  - `has_human_ownership` 納入 `HUMAN_MERCHANT` 與 `REPLY` scope（`o.scope = 'REPLY' AND o.case_id = w.case_id AND o.work_id IS NULL`）。
  - 新增時間截止（`<= as_of`）欄位：`has_thread_handoff`（`Thread.LeaseEvent` 人工接手狀態、無對應 outbox 之 raw `reply_lease`、`Conversation.TAKEOVER`）、`has_human_reply`（`conversation_event.event_type='HUMAN_RESPONSE'`）、`has_voice_transfer`（`voice_transfer`）。
- `read_improvement_case_rows`：補回 `thread_ids` 與 `channels`（合併 `channel_session` 與 `voice_session`）。
- `read_proposal_execution_state`：補回同租戶驗證的 `source_channels`（涵蓋 `proposal.case_id` 與 `evidence_refs` 中合法 UUID `thread_id`）。

### 1.2 `services/insights/`
- `sources.py`：
  - `_is_manual_recovery` 與 `summarize_operations_breakdown` 納入 `thread_handoff`、`human_reply`、`voice_transfer`（僅在為 `True` 時列於 `manual_recovery_reasons`，維持 100% 向下相容）。
  - `summarize_customer_breakdown` 新增 `channel_counts`，保留沉默／未知案件為 `None`（不計滿意）。
  - 新增 `summarize_cost_provenance(order_data, period_start=..., period_end=...)`（並由 `services/insights/__init__.py` 匯出）：依 `(currency, currency_scale_ref)` 分開彙整 `GMV`／`PLATFORM_REVENUE`／`CHANNEL_COMMISSION`／`SUPPLIER_PAYABLE`（含沖回），依 `cost_kind`（`MODEL`/`VOICE`/`QUERY`/`MESSAGE`/`HUMAN`）與 `channel` 列出 `ACTUAL`/`ESTIMATED`/`INCOMPLETE`、未成交成本、`supersedes_cost_id` 補正鏈與截止點缺價，明示 `gmv_is_not_revenue=True` 與 `missing_cost_is_not_zero=True`。
- `workflow.py::launch_improvement_work`：新增 `evidence_refs` 跨租戶 fail-closed 驗證（`IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH`）。
- `review.py::build_effect_review` 與 `workflow.py::review_improvement_effect`：將 `source_channels` 與 `proposal_evidence_refs` 暴露於 `review["execution"]`，維持既有 `evidence_refs`（完成證據）與 `causality="not_established"` 不變。

### 1.3 `services/billing/results.py` 與 `db/repository/billing_repository.py`
- 契約詳見 [thread_usage_cost.md](../billing/thread_usage_cost.md)。

## 2. §0.7 驗收與證據核對表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `[metric_provenance]`（F09、V1-AT-037/038/041/042/048/056）：來源／期間／幣別／時區／覆蓋率／去重鍵，GMV≠收入≠淨利，缺價不填零，未成交與人工接手納入成本與排除全自動 | [insight_repository.py](../../../db/repository/insight_repository.py)、[sources.py](../../../services/insights/sources.py)、[billing_repository.py](../../../db/repository/billing_repository.py)；既有 `improvement_metrics.py` | 舊版未讀取 `operational_cost_record.evidence`／`channel_session`／`Thread.LeaseEvent`／`HUMAN_RESPONSE`／`voice_transfer`，導致人工接手與渠道分布缺漏。修正後離線單測與 PG E2E 覆蓋全部訊號與缺價截止點 | `test_thread_cost_provenance.py`（exit 0，4 passed）；`tests/full_v1/billing/ tests/full_v1/improvement/`（exit 0，492 passed, 2 warnings）；PG E2E [test_thread_cost_improvement_e2e.py](../../../tests/db/full_v1_improvement/test_thread_cost_improvement_e2e.py) 本機略過（待 hosted CI） | 本機 VM 無 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，PostgreSQL 16 實跑待 hosted CI `db-repository-tests`；無真實銀行匯率／外部 OTA 或部署環境 |
| `[cost_replay]`（F11、V1-AT-054）：重送／重連／失敗／退款沖回／補發時技術耗用可查且相同業務操作不重收，缺價保留 `INCOMPLETE` | [results.py](../../../services/billing/results.py)（`record_thread_usage_cost`）、[thread_usage_cost.md](../billing/thread_usage_cost.md)；既有 `reconciliation.py`、`settlement.py` | 舊版僅有 `record_usage_cost`（`work_id`）與 `record_notification_usage_cost`，無法直接核實 `CONVERSATION_EVENT`／`REPLY_DELIVERY`／`VOICE_MEDIA`／`ASYNC_MEDIA`／`KNOWLEDGE_RETRIEVAL`／`HUMAN_HANDOFF`。修正後六類來源均驗證歸屬並寫入同一 `operational_cost_record`，UUID 別名重播同列、`INCOMPLETE→ACTUAL` 保留補正鏈 | [test_thread_usage_cost.py](../../../tests/full_v1/billing/test_thread_usage_cost.py)（exit 0，2 passed）；上述 492 passed；PG E2E（2 collected, 2 skipped） | 真實供應商帳單回執、電信分鐘數、RAGFlow 實價與 hosted PG16 並發／RLS 實跑待後續 `VOICE-E2E-TRAVEL-01` 與本 PR hosted CI |
| `[improvement_work]`（F09、V1-AT-039/040）：改善建議沿既有授權形成可追查 `Work`，超權要求決策，證據回溯原渠道與結果 | [workflow.py](../../../services/insights/workflow.py)、[review.py](../../../services/insights/review.py)、[insight_repository.py](../../../db/repository/insight_repository.py) | 舊版未阻擋 `evidence_refs` 跨租戶欄位，且 `review_improvement_effect` 未帶出原渠道 `source_channels`。修正後跨租戶 `evidence_refs` 拒絕於寫入前，`source_channels` 與 `proposal_evidence_refs` 可追查回原 `LINE`／`VOICE` 主線 | `test_thread_cost_provenance.py::test_launch_improvement_work_rejects_cross_tenant_evidence_and_review_exposes_channels`（exit 0，pass）；PG E2E `test_improvement_work_traces_back_to_source_channels_and_cross_tenant_fails_closed`（待 hosted CI） | 真實商家發布渠道、UI-13～15 前端畫面與正式驗收由 `VOICE-E2E-TRAVEL-01` 承接 |

## 3. 本機驗證紀錄（VM 環境）

- 執行環境：Python 3.12.3（`/tmp/aftercare2env/bin/python`，含 `pytest 8.3.4`、`psycopg 3.2.3`）；依 VM 限制不啟動 Docker Compose、dev server、Playwright 或本地 PostgreSQL。
- `py_compile`（7 產品檔 + `test_thread_cost_improvement_e2e.py`）：exit 0。
- `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest tests/full_v1/billing/ tests/full_v1/improvement/ -q`：exit 0，`492 passed, 2 warnings in 1.42s`。
- `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest tests/db/full_v1_billing/ tests/db/full_v1_improvement/ -q`：exit 0，`197 skipped, 11 warnings in 1.46s`（因未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`）。
- `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest tests --ignore=tests/db -q`：exit 0，`4122 passed, 1422 warnings in 114.34s`。
- `python3 scripts/full_v1_inventory.py`：exit 0。
- `python3 -m unittest discover -s tests/full_v1/inventory -v`：exit 0，`Ran 11 tests in 1.056s OK`。
- `python3 scripts/eng09_preflight.py --env-file .env.example --example`：exit 0。
- `python3 scripts/check_secret_hygiene.py`：exit 0。
- `node tests/prototype-regression.cjs`：exit 0，`18 passed, 0 failed`。
- `node tests/workbench_frontend_test.cjs`：exit 0，`11 passed, 0 failed`。
- `git diff --check`：exit 0。
- `python3 scripts/validate_repository.py`：exit 0（`Repository checks: passed`，12 original files verified，1204 local documentation links checked，5 JavaScript scripts checked）。
- 未執行項：真實供應商／電信／RAGFlow／金流交易、瀏覽器 E2E、本地 PostgreSQL 16（交本 PR hosted CI `db-migration-lifecycle` 與 `db-repository-tests`）。
