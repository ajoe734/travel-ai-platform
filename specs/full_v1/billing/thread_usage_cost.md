# FV1-IMPROVEMENT-COST：Thread／媒體／訊息／檢索／模型／人工接手耗用歸屬契約 v1

- **基線 SHA**：`2b16298e811df8fd602446ef667fa43c5f9218e6`（`origin/dev`）
- **對應規格**：UCV-05、UCV-12、ADR 0007–0009、F09、F11、`V1-AT-037..042`、`V1-AT-048`、`V1-AT-054`、`V1-AT-056`
- **接回原則**：沿用既有 `operational_cost_record` 單一帳本、`billing_repository.record_operational_cost`、`services/billing/reconciliation.py` 與 `services/billing/audit.py`，不建立第二套計費引擎或帳本，且保留既有 `record_usage_cost` 與 `record_notification_usage_cost` 契約不變。

## 1. 入口：`services/billing/results.py::record_thread_usage_cost`

在 `app_role` 的 `READ COMMITTED` 租戶交易內呼叫，租戶取自交易上下文（`tenant(conn)`）。所有 UUID（`thread_id`、`usage_id`、`source_ref_id`、`case_id`、`session_id`、`reply_event_id`、`work_id`、`order_id`）皆正規化為標準 UUID 字串，避免大小寫或去連字號別名產生重複成本列。

| `source_kind` | 允許 `cost_kind` | 正式驗證來源 | `source_manual` |
| --- | --- | --- | --- |
| `CONVERSATION_EVENT` | `MODEL`、`MESSAGE`、`QUERY`、`VOICE`、`HUMAN`（依 `event_type` 與 `channel` 限制相容性） | `conversation_event` JOIN `channel_session`（`tenant_id`, `thread_id`, `id`） | `event_type == 'HUMAN_RESPONSE'` 或 `cost_kind == 'HUMAN'` |
| `REPLY_DELIVERY` | 僅 `MESSAGE` | `conversation_event`（`AI_RESPONSE`／`HUMAN_RESPONSE`）與 `outbox_event`（`CustomerReplyDelivery`／`CustomerReplyDispatch`） | 回覆事件為 `HUMAN_RESPONSE` |
| `VOICE_MEDIA` | `VOICE`、`MODEL` | `channel_session`（`channel='VOICE'`）JOIN `voice_session`；有 `source_ref_id` 時核對 `outbox_event`（`VoiceGateway.Media`） | `False` |
| `ASYNC_MEDIA` | `VOICE`、`MODEL`、`MESSAGE` | `asynchronous_media_intake` JOIN `thread_case`（`tenant_id`, `thread_id`） | `False` |
| `KNOWLEDGE_RETRIEVAL` | 僅 `QUERY` | `conversation_event`（含非空 `evidence_links`）或 `outbox_event`（`aggregate_type='VoiceQuery'`, `correlation_id=voice_session.id`, `event_type LIKE 'VoiceQuery%'`） | `False` |
| `HUMAN_HANDOFF` | 僅 `HUMAN` | 依序核對 `Thread.LeaseEvent`（人工接手相關狀態）、`voice_transfer`、`Conversation.TAKEOVER`、`conversation_event`（`HUMAN_RESPONSE`） | `True` |

## 2. 關鍵不變條件

1. **案件與主線一致**：`resolved_case` 必須存在於同租戶 `thread_case`；若有 `order_id` 須屬於該案件。
2. **結果狀態與未成交成本**：
   - 有 `work_id` 時由終態 `work` 推導（`COMPLETED`→`SUCCEEDED`、`FAILED`→`FAILED`、`CANCELLED`→`CANCELLED`），指定 `outcome` 若不符即拒絕。
   - 無 `work_id` 時預設 `UNCONVERTED`；標示 `SUCCEEDED` 須有已確認／完成訂單或已驗證完成之 `Work`；已收款訂單不得標示 `UNCONVERTED`。
3. **缺價不填零與跨期補正**：
   - `amount_minor_units is None` 時禁止帶幣別與尺度，記為 `INCOMPLETE`。
   - `amount_minor_units` 為非負整數時須帶 `currency`、`currency_scale_ref`、`provider_usage_ref`，記為 `ACTUAL`。
   - 同一 `usage_id` 沿用 `business_key = usage:{usage_id}`，後續取得實價時追加 `usage:{usage_id}:final`（`supersedes_cost_id` 指向原 `INCOMPLETE` 列）。
   - **補正身分穩定性**：非人工接手類耗用不讀取可變的後續 `reply_lease` 狀態，確保跨期人工接手不會改變原 `INCOMPLETE` 列的 `manual_remediation` 身分。
4. **業務費與技術耗用分離**：技術耗用（含重送、重連跨 `generation`、失敗與未成交案件）皆記於 `operational_cost_record`；業務費仍由 `charge_result`（`WORK_COMPLETED`、`NOTIFICATION_DELIVERED`）按穩定業務操作鍵單次計費。
5. **無副作用重讀與租戶隔離**：所有查詢均限定 `tenant_id`，失敗時 fail-closed 零寫入；觀測時間不得早於來源事件發生時間。

## 3. `db/repository/billing_repository.py::cost_summary_by_outcome`

`automatic_success_case_count` 除排除 `manual_remediation`／`HUMAN` 成本列外，同步排除在 `period_end` 之前具備下列任一正式人工接手證據的案件：
- `outbox_event`：`aggregate_type='Case'`, `event_type='Conversation.TAKEOVER'`
- `thread_case` JOIN `outbox_event`：`aggregate_type='Thread'`, `event_type='Thread.LeaseEvent'`, `payload->>'state' IN ('HUMAN_REQUESTED', 'HUMAN_QUEUED', 'HUMAN_ACTIVE', 'AI_RESUME_PENDING')`
- `thread_case` JOIN `conversation_event`：`event_type='HUMAN_RESPONSE'`
- `voice_session` JOIN `voice_transfer`：`status='CONNECTED'`, `updated_at < period_end`

## 4. 驗證位置

- 離線單元測試：[test_thread_usage_cost.py](../../../tests/full_v1/billing/test_thread_usage_cost.py)
- PostgreSQL 16 整合驗收：[test_thread_cost_improvement_e2e.py](../../../tests/db/full_v1_improvement/test_thread_cost_improvement_e2e.py)
- 完整 §0.7 核對表：[thread_cost_provenance.md](../improvement/thread_cost_provenance.md)
