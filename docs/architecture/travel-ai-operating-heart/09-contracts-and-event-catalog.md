# 09｜核心資料契約與事件目錄

> Full V1版本說明：目前完整範圍與狀態以[完整系統](12-first-release-complete-system.md)、[UI／UX](13-full-v1-uiux.md)及[驗收](14-full-v1-acceptance.md)為準。以下保留分題設計與示例；民宿不是業態限制，Capability產品化等延伸不是本版依賴，未驗證平台能力不代表已接通。

本文件是設計層契約草案，供後續與既有 SA／SD API、資料庫 migration 逐項對齊；不是已部署 schema。既有 Case／Work／Execution／Approval 權威定義仍以 docs/sd 為準。

## 1. 核心物件

| Object | 用途 | 不代表 |
|---|---|---|
| Tenant | 商家／企業隔離邊界 | 商家職位 |
| SourceConnection | 已授權外部資料來源 | 已取得所有操作權 |
| SourceReference | 原系統物件 ID、URL、版本 | 平台主檔 |
| ContextAssertion | 有來源的企業理解 | 正式交易狀態 |
| Relationship | 來源物件間的關係 | 全域商品 schema |
| Evidence | 決策／執行／成果證據 | 模型自評 |
| AgentIdentity | 可撤銷執行身分 | 人類使用者 |
| ToolCapability | 工具可提供操作 | 商家已授權 |
| WorkLease | AI／人／外部系統控制權 | 工作完成 |
| Opportunity | 改善假說與證據 | 已核准專案 |
| CapabilityPackage | 可版本化能力資產 | 可自動跨租戶發布 |
| CostEvent | 模型／工具／人工成本 | 完整財務報表 |
| ValueEvent | 已驗證效益 | 預測效益 |
| Approval | 綁定特定 payload 的核准 | 永久授權 |
| Entitlement | 契約內可用能力與計費規則 | 付款完成 |

所有 tenant-owned rows 必須有 tenant_id；跨租戶引用需明確授權且通過 service-level policy。禁止只依靠向量搜尋 filter 做租戶隔離。

## 2. Event Envelope

欄位草案：event_id、tenant_id、source_connection_id、source_event_id、event_type、event_version、occurred_at、received_at、correlation_id、causation_id、resource_refs、payload_ref、signature_verified、dedupe_key。

不得把不必要旅客個資直接放進 event bus；敏感 payload 使用加密物件參照及 purpose-bound access。

## 3. 事件類型

channel.message.received / delivery_updated；voice.call.started / ended / transferred；reservation.created / modified / cancelled / status_changed；availability.changed；guest.checkin_due / checked_in / checked_out；supplier.task.created / accepted / completed / failed；calendar.reminder.due；payment.status_changed；refund.requested / submitted / verified；connector.health_changed；tool.version_available / regression_failed；agent.budget_threshold_reached；work.approval_required / approved / denied / taken_over / returned；opportunity.detected / accepted / dismissed；capability.cost_recorded / outcome_verified / reuse_proposed。

## 4. Tool call contract

每次工具呼叫需有 tenant_id、agent_identity_id、tool_id、tool_version、operation、typed input、data_scope、business_operation_key、policy_version、approval_ref、lease_ref、deadline、expected_postcondition。

回傳 provider_request_id、accepted_at、provider_state、result_reference、evidence、cost_events、retry_class、verification_state。

## 5. Outcome Contract

Outcome definition 必須版本化：outcome_id、tenant、capability、start condition、success criteria、exclusions、measurement window、source-of-truth evidence requirements、pricing rule／contract reference、dispute／adjustment policy。

Outcome unknown 不計為 verified success；若採 outcome pricing，需按契約處理 pending、reopen、duplicate 及退款沖回。

## 6. API 邊界（名稱草案）

POST /onboarding/sessions；POST /onboarding/sessions/{id}/answers；POST /connections/{id}/authorize；POST /connections/{id}/test；GET /operating-heart/feed；GET /works/{id}；POST /works/{id}/takeover；POST /works/{id}/return-to-ai；POST /decision-requests/{id}/approve；POST /decision-requests/{id}/reject；GET /opportunities；POST /opportunities/{id}/experiments；GET /capabilities/{id}/economics；POST /capabilities/{id}/quote-acceptance；POST /capabilities/{id}/reuse-proposals。

API 必須由 server side tenant/actor authorization 驗證；前端帶入 tenant_id 不能作為信任依據。

