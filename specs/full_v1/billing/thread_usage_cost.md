# FV1-IMPROVEMENT-COST：Thread／媒體／訊息／檢索／模型／人工接手耗用歸屬契約 v1

- **基線 SHA**：`2b16298e811df8fd602446ef667fa43c5f9218e6`（`origin/dev`）
- **修訂沿革**：初版候選 `8af8c3e3db4c2358bf0615fb1f4c6d48a9e49915`（Codex 唯讀獨審退修 3 項）→ 修復提交 `7607acd7851ab711158acfab616707a55224a675` → `20d11f29f638cb68552e79c44b17c35d4a382132`（Codex 唯讀獨審新增同渠道異 session 補正歸屬 finding；同 SHA hosted CI run `50818550504` 三項 job 全綠）→ 本輪修復提交 `35f1c8a1b6a76bf1257f8938e3b84fcd6bcc06ea`
- **對應規格**：UCV-05、UCV-12、ADR 0007–0009、F09、F11、`V1-AT-037..042`、`V1-AT-048`、`V1-AT-054`、`V1-AT-056`
- **接回原則**：沿用既有 `operational_cost_record` 單一帳本、`billing_repository.record_operational_cost`、`services/billing/reconciliation.py` 與 `services/billing/audit.py`，不建立第二套計費引擎或帳本，且保留既有 `record_usage_cost` 與 `record_notification_usage_cost` 契約不變。

## 1. 入口：`services/billing/results.py::record_thread_usage_cost`

在 `app_role` 的 `READ COMMITTED` 租戶交易內呼叫，租戶取自交易上下文（`tenant(conn)`）。所有 UUID（`thread_id`、`usage_id`、`source_ref_id`、`case_id`、`session_id`、`reply_event_id`、`work_id`、`order_id`）皆正規化為標準 UUID 字串，避免大小寫或去連字號別名產生重複成本列。

| `source_kind` | 允許 `cost_kind` | 正式驗證來源 | `source_manual` |
| --- | --- | --- | --- |
| `CONVERSATION_EVENT` | `MODEL`、`MESSAGE`、`QUERY`、`VOICE`、`HUMAN`（依 `event_type` 與 `channel` 限制相容性） | `conversation_event` JOIN `channel_session`（`tenant_id`, `thread_id`, `id`）＋ `_verify_session_for_case` | `event_type == 'HUMAN_RESPONSE'` 或 `cost_kind == 'HUMAN'` |
| `REPLY_DELIVERY` | 僅 `MESSAGE` | `conversation_event`（`AI_RESPONSE`／`HUMAN_RESPONSE`）並同時查詢 `CustomerReplyDispatch`（`Conversation.DeliveryAttemptStarted`）與 `CustomerReplyDelivery`（`Conversation.DeliveryAttemptRecorded`）；有 `DeliveryAttemptStarted` 時以其最早 `occurred_at` 為穩定嘗試起點，僅無 `Started` 時退回 `Recorded.occurred_at` | 回覆事件為 `HUMAN_RESPONSE` |
| `VOICE_MEDIA` | `VOICE`、`MODEL` | `channel_session`（`channel='VOICE'`）JOIN `voice_session`；有 `source_ref_id` 時核對 `outbox_event`（`VoiceGateway.Media`） | `False` |
| `ASYNC_MEDIA` | `VOICE`、`MODEL`、`MESSAGE` | `asynchronous_media_intake` JOIN `thread_case`（`tenant_id`, `thread_id`）；帶 `session_id` 時須通過 `_verify_session_for_case` | `False` |
| `KNOWLEDGE_RETRIEVAL` | 僅 `QUERY` | `conversation_event`（含非空 `evidence_links`）或 `outbox_event`（`aggregate_type='VoiceQuery'`, `correlation_id=voice_session.id`, `event_type LIKE 'VoiceQuery%'`） | `False` |
| `HUMAN_HANDOFF` | 僅 `HUMAN` | 依序核對 `Thread.LeaseEvent`（須帶 `case_id`，帶 `session_id` 時須通過 `_verify_session_for_case`）、`voice_transfer`、`Conversation.TAKEOVER`（帶 `session_id` 時須通過 `_verify_session_for_case`）、`conversation_event`（`HUMAN_RESPONSE`） | `True` |

## 2. 關鍵不變條件

1. **案件、主線與 session 歸屬一致**：
   - `resolved_case` 必須存在於同租戶 `thread_case`；若有 `order_id` 須屬於該案件。
   - 凡解析出 `resolved_session`（涵蓋 `ASYNC_MEDIA`、`Thread.LeaseEvent`、`Conversation.TAKEOVER`、`CONVERSATION_EVENT`、`REPLY_DELIVERY`、`KNOWLEDGE_RETRIEVAL`、`HUMAN_RESPONSE`），皆透過 `_verify_session_for_case` 核對同租戶 `channel_session` 與 `case_conversation`（`cc.case_id = resolved_case AND cc.conversation_id = cs.conversation_id`）且 `cs.case_id IS NULL OR cs.case_id = resolved_case`；錯配時 fail-closed 零寫入。
2. **結果狀態與未成交成本**：
   - 有 `work_id` 時由終態 `work` 推導（`COMPLETED`→`SUCCEEDED`、`FAILED`→`FAILED`、`CANCELLED`→`CANCELLED`），指定 `outcome` 若不符即拒絕。
   - 無 `work_id` 時預設 `UNCONVERTED`；標示 `SUCCEEDED` 須有已確認／完成訂單或已驗證完成之 `Work`；已收款訂單不得標示 `UNCONVERTED`。
3. **缺價不填零、回執起點穩定與跨期補正**：
   - `amount_minor_units is None` 時禁止帶幣別與尺度，記為 `INCOMPLETE`。
   - `amount_minor_units` 為非負整數時須帶 `currency`、`currency_scale_ref`、`provider_usage_ref`，記為 `ACTUAL`。
   - `REPLY_DELIVERY` 兩筆事件（`DeliveryAttemptStarted` 與 `DeliveryAttemptRecorded`）在 `services/conversations/delivery.py:232–253` 本就分時寫入；起點固定採 `DeliveryAttemptStarted.occurred_at`（`ORDER BY occurred_at ASC, id ASC LIMIT 1`），回執到達前後以相同參數重播皆回傳同一列，早於開始時間在回執前後皆拒絕，`INCOMPLETE→ACTUAL` 補正保留 `delivery_status` 與 `supersedes_cost_id`。
   - 同一 `usage_id` 沿用 `business_key = usage:{usage_id}`，後續取得實價時追加 `usage:{usage_id}:final`（`supersedes_cost_id` 指向原 `INCOMPLETE` 列）。
   - **session 身分綁定（重播與補正）**：`record_thread_usage_cost` 正規化 `resolved_session = _optional_uuid(resolved_session, "session_id")` 並納入 `request_hash`（緊接 `channel` 之後）。`db/repository/billing_repository.py::record_operational_cost` 另透過 `_normalize_evidence_session` 與 `_evidence_session_key` 將 `evidence.session_id` 正規化（含 UUID 大小寫與去連字號別名，不變動無 `session_id` 之既有呼叫）並納入 `_same_cost` 與 `correction_identity`／`incoming_identity` 比對，寫入前統一存為標準小寫 UUID 字串；同渠道不同 session（例如同房兩個合法 `LINE` session）或有無 session 混用，在重播與 `INCOMPLETE→ACTUAL` 補正時皆拋 `IdempotencyConflict` 零新增列。
   - **補正身分穩定性**：非人工接手類耗用不讀取可變的後續 `reply_lease` 狀態，確保跨期人工接手不會改變原 `INCOMPLETE` 列的 `manual_remediation` 身分。
4. **業務費與技術耗用分離**：技術耗用（含重送、重連跨 `generation`、失敗與未成交案件）皆記於 `operational_cost_record`；業務費仍由 `charge_result`（`WORK_COMPLETED`、`NOTIFICATION_DELIVERED`）按穩定業務操作鍵單次計費。
5. **無副作用重讀與租戶隔離**：所有查詢均限定 `tenant_id`，失敗時 fail-closed 零寫入；觀測時間不得早於來源事件發生時間。

## 3. `db/repository/billing_repository.py::cost_summary_by_outcome`

`automatic_success_case_count` 除排除 `manual_remediation`／`HUMAN` 成本列外，同步排除在 `period_end` 之前具備下列任一正式人工接手證據的案件：
- `outbox_event`：`aggregate_type='Case'`, `event_type='Conversation.TAKEOVER'`
- `thread_case` JOIN `outbox_event`：`aggregate_type='Thread'`, `event_type='Thread.LeaseEvent'`, `payload->>'state' IN ('HUMAN_REQUESTED', 'HUMAN_QUEUED', 'HUMAN_ACTIVE', 'AI_RESUME_PENDING')`
- `thread_case` JOIN `conversation_event` JOIN `case_conversation`：`event_type='HUMAN_RESPONSE'` 且 `(ce.case_id IS NULL OR ce.case_id=p.case_id)`（避免未指定 `case_id` 之他案房間事件外溢）
- `voice_session` JOIN `voice_transfer`：`status='CONNECTED'`, `updated_at < period_end`

## 4. Codex 退修核對

### 4.1 本輪（`20d11f29` → `35f1c8a1`）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`20d11f29`）→ 修正版結果（`35f1c8a1`） | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `cost_replay`／`metric_provenance`：同渠道換 session 可改寫補正歸屬 | [results.py](../../../services/billing/results.py) `record_thread_usage_cost`；[billing_repository.py](../../../db/repository/billing_repository.py) `_evidence_session_key`／`_normalize_evidence_session`／`_same_cost`／`record_operational_cost`；[test_thread_usage_cost.py](../../../tests/full_v1/billing/test_thread_usage_cost.py)；[test_operational_cost_uuid_replay.py](../../../tests/db/full_v1_billing/test_operational_cost_uuid_replay.py)；[test_thread_cost_improvement_e2e.py](../../../tests/db/full_v1_improvement/test_thread_cost_improvement_e2e.py) | 舊版 `20d11f29` probe（`t,A,X,C,S1,S2,M,U = UUID(int=1..8)`，正式 `record_thread_usage_cost` → `record_operational_cost`）：`BEFORE_BUG_REPRO: orig_sess= 0005 fin_sess= 0006 same_hash= True supersedes_orig= True rows= 2`。修正版 `35f1c8a1`：`AFTER_S1_TO_S2: IdempotencyConflict: final provider usage must retain its incomplete cost identity rows= 1`、`AFTER_S1_ALIAS_FINAL: orig_sess= 0005 fin_sess= 0005 same_hash= True supersedes_orig= True replay_same= True rows= 2`；涵蓋 `ASYNC_MEDIA`、`Thread.LeaseEvent`、`Conversation.TAKEOVER` 與 direct `billing_repository` 路徑 | `tests/full_v1/billing/test_thread_usage_cost.py`（exit 0，`6 passed in 0.23s`）；`tests/full_v1/billing/ tests/full_v1/improvement/ tests/insight_service_test.py`（exit 0，`517 passed, 2 warnings in 1.97s`）；`tests/db/full_v1_billing/ tests/db/full_v1_improvement/`（本機無 PG：`201 skipped, 11 warnings in 1.48s`） | 本機 VM 無 PostgreSQL，新增 PG16 回歸待 PR #399 新候選 hosted CI `db-repository-tests` |

### 4.2 前輪（`8af8c3e3` → `7607acd7`，保留歷史）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`8af8c3e3`）→ 修正版結果（`7607acd7`） | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `cost_replay`（Finding 1）：`REPLY_DELIVERY` 回執到達後改以 `received_at` 為起點導致同參數重播失敗 | [results.py](../../../services/billing/results.py) `_verify_reply_delivery_usage`；[test_thread_usage_cost.py](../../../tests/full_v1/billing/test_thread_usage_cost.py) | 舊版 `8af8c3e3db4c2358bf0615fb1f4c6d48a9e49915` 模擬 probe：`PROBE1_BEFORE_RECEIPT: INCOMPLETE 67a7a2e1-74a7-4dd7-bd04-b26fd8432949 rows= 1` → 加入同 attempt `T1` 之 `DeliveryAttemptRecorded DELIVERED` 後重播：`PROBE1_AFTER_RECEIPT: RepositoryError: 耗用觀測時間早於回覆投遞嘗試時間`。修正版 `7607acd7851ab711158acfab616707a55224a675` 同時查詢 `Started` 與 `Recorded` 並固定採 `Started.occurred_at`；回執前後同列重播、早於開始拒絕與 `INCOMPLETE→ACTUAL` 補正均通過 | `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/billing/test_thread_usage_cost.py`（exit 0，`3 passed`）；`tests/full_v1/billing/`（exit 0，`28 passed, 2 warnings`）；PG 回歸已補於 [test_thread_cost_improvement_e2e.py](../../../tests/db/full_v1_improvement/test_thread_cost_improvement_e2e.py)（本機 `198 skipped`） | 本機 VM 無 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，hosted PG16 CI 待 PR #399 執行；真實供應商回執待 `VOICE-E2E-TRAVEL-01` |
| `metric_provenance`（Finding 2）：分案 `VOICE`／`LINE` session 錯配跨案寫入與 `case_conversation` 缺漏 | [results.py](../../../services/billing/results.py) `_verify_session_for_case`／`_verify_async_media_usage`／`_verify_human_handoff_usage`／`record_thread_usage_cost`；[billing_repository.py](../../../db/repository/billing_repository.py) `cost_summary_by_outcome`；[insight_repository.py](../../../db/repository/insight_repository.py) `read_improvement_case_rows`／`read_improvement_work_rows` | 舊版 `8af8c3e3` 模擬 probe：同 Thread 下案件 A 專屬 `VOICE` session、案件 B 的 `ASYNC_MEDIA` 帶入 A session，實得 `PROBE2_CROSS_CASE_VOICE: case_id_matches_b= True channel= VOICE`（靜態核對 SQL 亦缺 `case_conversation` JOIN）。修正版 `7607acd7` 強制核對 `cs.case_id` 與 `case_conversation`，`ASYNC_MEDIA`／`Thread.LeaseEvent`／`Conversation.TAKEOVER`／`CONVERSATION_EVENT` 跨案錯配皆拋 `RepositoryError` 零寫入，合法專屬與共用房通過 | `PYTHONPATH=. /tmp/aftercare2env/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/billing/`（exit 0，`28 passed, 2 warnings`）；新增 PG16 測試 `test_thread_split_cases_shared_channels_and_session_mismatch_pg`（待 hosted CI） | hosted PG16 實跑與真實渠道流量待 PR #399 CI 與 `VOICE-E2E-TRAVEL-01` |

完整三項退修（含 `improvement_work`）與全量驗證紀錄見 [thread_cost_provenance.md](../improvement/thread_cost_provenance.md)。

## 5. 驗證位置

- 離線單元測試：[test_thread_usage_cost.py](../../../tests/full_v1/billing/test_thread_usage_cost.py)
- PostgreSQL 16 整合驗收：[test_thread_cost_improvement_e2e.py](../../../tests/db/full_v1_improvement/test_thread_cost_improvement_e2e.py)
- 完整 §0.7 核對表：[thread_cost_provenance.md](../improvement/thread_cost_provenance.md)
