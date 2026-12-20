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
2. submit_conditional(tenant, business_key, channel, external_ref, if_match, patch, version, now) 必須由渠道原子比對版號與套用差異，重播沿用原鍵。人工異動造成不符時回覆有證據的不可重試 NOT_APPLIED。沒有條件寫入能力即拒絕。交易逾時轉 UNKNOWN，透過原 token 或有唯一性保證的業務鍵查回。PENDING 遵守 next_check_at。只有帶證據、可重試且確定未套用的失敗才重新領取。
3. read_channel(tenant, channel, external_ref, now) 與原 reconcile 使用 Succeeded 查回，external_reference 為原商品識別，source_revision 為目標版號。data 須含 tenant_id、account、environment、channel、content 與 observed_sales_state。上架使用 LIVE_VERIFIED，下架使用 OFFLINE_VERIFIED。只比較本次指定欄位，保留其他渠道差異。工作事件保留分項結果與證據引用，工作完成由統一彙整核對其他既有責任。
