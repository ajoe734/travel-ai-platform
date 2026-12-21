# FV1-CHANNELS-TEXT-DEV 文字渠道共用事件與投遞收據映射 v1

- **基線 commit**：`525f1ea411924867bc9f8af48d821abed1941a8d`（`origin/dev`，含 FV1-CONTRACT-THREAD 共用增量 1.1 / PR #284）
- **設計來源**：[#27 指定版本 `20d55580c830a55f6616b92825ba7850fe0ca8d8`](https://github.com/ajoe734/travel-ai-platform/tree/20d55580c830a55f6616b92825ba7850fe0ca8d8/docs) `docs/collaboration/unified-conversation-implementation-tasks.md` § UCV-07、[Full V1 共用契約差異 1.0／1.1](../../../docs/sd/full-v1-contract-delta.md)、[conversation-event.schema.json](../shared/conversation-event.schema.json)、[validation.py](../shared/validation.py) 與 [thread_scope.py](../shared/thread_scope.py)。
- **母卡與接回位置**：原卡 `FV1-CHANNELS-TEXT` 保留原交付、既有依賴與外部驗收；本卡只交付可獨立驗證的無狀態映射與測試，不修改母卡或其候選。

## 邊界與重用策略

本實作沿用現有模組，不重建第二套系統：

| 既有資產 | 本次沿用方式 | 明確不重建 |
| --- | --- | --- |
| [connectors/base.py](../../../connectors/base.py)、[types.py](../../../connectors/types.py)、[errors.py](../../../connectors/errors.py) | `TextChannelAdapter` 繼承 `Connector`，以 `ensure_capability` 獨立核對 `support`、`authorization_state`、`merchant_consent`、`operational_availability` 四維度。 | 不另造能力狀態機或略過撤權檢查。 |
| [services/conversations/inbound.py](../../../services/conversations/inbound.py) | `build_inbound_capture` 產出與 `receive_inbound_message` 相容的 `raw_payload`（`source`＋`receipt`）與 `_canonical_hash` SHA-256。 | 不重建 inbox 持久表或簽章驗證服務。 |
| [services/conversations/identity_resolution.py](../../../services/conversations/identity_resolution.py) | `ingest_text_inbound` 僅在 `CREATED` 時呼叫唯讀 `resolver.resolve(message)`；重播回 `continuation=None`。 | 不以訊息文字、顯示名稱或 `raw_source` 宣稱已驗證身分。 |
| [services/conversations/handoff.py](../../../services/conversations/handoff.py)、[outbound.py](../../../services/conversations/outbound.py) | `prepare_text_ai_reply_event` 透過 `prepare_reply`、`ReplyAccess` 與 `AiOutput` 重判權限並產生公開純文字。 | 不讓模型擬稿或過期 `owner_revision` 直接輸出。 |
| [validation.py](../shared/validation.py)、[thread_scope.py](../shared/thread_scope.py) | 每次追加與重播皆通過 `validate(..., previous_thread=...)`（1.0 → 1.1 可升級）；回傳的 `thread` 維持符合 schema 的原始物件（不含投影用 `operations` 欄）。`OwnerLease` 透過 `check_lease` 核對。 | 不建立文字專用對話狀態表或交易執行器。 |

## 檔案交付

- [connectors/messaging/text.py](../../../connectors/messaging/text.py) 與 [connectors/messaging/\_\_init\_\_.py](../../../connectors/messaging/__init__.py)：`VerifiedInboundTextEnvelope`、`VerifiedTextAttachment`、`VerifiedDeliveryReceiptEnvelope`、`TextChannelAdapter`、能力查詢／缺件摘要與錯誤型別。
- [services/conversations/text.py](../../../services/conversations/text.py)：`TextThreadBinding`、`ingest_text_inbound`、`prepare_text_ai_reply_event`、`record_text_human_reply_event`、`apply_text_delivery_receipt`。
- [tests/full_v1/conversations/test_text_mapping.py](../../../tests/full_v1/conversations/test_text_mapping.py)：LINE／WEB／EMAIL 入站文字與附件映射、來源追溯、重播／衝突、撤權、接手與 OTA 停止。
- [tests/full_v1/conversations/test_text_delivery_mapping.py](../../../tests/full_v1/conversations/test_text_delivery_mapping.py)：投遞狀態演進、`UNKNOWN` 查核、已讀能力邊界、重播保真與範圍／內部備註拒絕。

## 渠道能力矩陣與 OTA 缺件

| 渠道 | `channel_type` | `text.inbound` | `text.outbound` | `text.delivery_receipt` | `text.read_receipt`（預設） | 共用契約狀態 |
| --- | --- | --- | --- | --- | --- | --- |
| LINE | `LINE` | 支援（READ） | 支援（WRITE） | 支援（READ） | 不支援（`UNAVAILABLE`，不偽造已讀） | 支援（`1.0`／`1.1`） |
| Web Chat | `WEB` | 支援（READ） | 支援（WRITE） | 支援（READ） | 支援（READ；未收到前為 `NOT_REPORTED`） | 支援（`1.0`／`1.1`） |
| Email | `EMAIL` | 支援（READ） | 支援（WRITE） | 支援（READ） | 不支援（`UNAVAILABLE`，不偽造已讀） | 支援（僅 `1.1`） |
| OTA（如 `OTA`、`BOOKING_COM`、`AGODA`、`EXPEDIA`、`AIRBNB`、`KLOOK`、`TRIP_COM` 及 `OTA_`／`OTA:`／`OTA-` 前綴） | 未列舉 | 停止 | 停止 | 停止 | 停止 | 未支援（拋 `UnsupportedChannelError` 並附 `missing_items`） |

`OTA_MISSING_CAPABILITIES` 明列五項缺件：

1. `canonical_schema_channel_type`：`conversation-event.schema.json` 的 `ChannelConversation.channel_type` 僅列舉 `LINE`、`WEB`、`VOICE`、`EMAIL`。
2. `provider_webhook_and_signature_contract`：尚未綁定經過驗證的 OTA webhook 封套、簽章驗證方式與耐久 ACK 協定。
3. `account_capability_evidence`：缺少逐帳號 `capability_evidence`（支援、授權、商家同意、營運可用性與 API 產品版本）。
4. `delivery_and_read_receipt_semantics`：OTA 投遞／已讀回執保證與外部訊息識別持久性尚未驗證。
5. `attachment_and_pii_retention_policy`：OTA 附件下載授權、用途限制與保留期限／到期清除邊界尚未契約化。

## 附件用途、可見性與保留規則

| 附件 `purpose` | 允許的 `visibility` |
| --- | --- |
| `INQUIRY_ATTACHMENT` | `traveler_visible`、`internal`、`restricted` |
| `BOOKING_DOCUMENT` | `internal`、`restricted` |
| `COMPLAINT_EVIDENCE` | `internal`、`restricted` |
| `IDENTITY_PROOF` | `restricted` |
| `PAYMENT_PROOF` | `restricted` |

- 未列於白名單的用途（例如 `MARKETING`、`PROMOTION`、`AD_CREATIVE`、`PUBLIC_CATALOG`）一律以 `EnvelopeValidationError` 拒絕。
- `RETAINED` 必須帶小寫 UUID `content_ref_id`；`METADATA_ONLY` 禁止帶 `content_ref_id`。
- `AI_RESPONSE` 附加 `evidence_links` 時，拒絕 `usage == "HISTORICAL_ONLY"` 或 `visibility != "traveler_visible"`。
- 每筆附件映射為獨立 `EvidenceLink`（`1.1`，必帶 `evidence_ref`）搭配 `SourceRef`（`1.0`，綁定 `adapter.account_id`）。

## 投遞與已讀收據語意

- `QUEUED`／`ACCEPTED`：`delivery_confirmed=False`、`next_action="WAIT"`；受理回應不得滿足 `Work.completion_conditions`（已與 `notification_blocks_completion` 交叉驗證）。
- `UNKNOWN`：`reconciliation_required=True`、`can_auto_resend=False`、`next_action="RECONCILE"`、`delivery_confirmed=False`，必須先查核原操作，不得直接當失敗重送。
- `FAILED`：`can_auto_resend=False`、`next_action="CHECK_RESEND_POLICY"`，須另走重送政策。
- `DELIVERED`：須具備可呼叫的 `text.delivery_receipt` 能力與非空白 `external_ref`；`work_notification_verified` 固定為 `False`（單一渠道回執不直接等於 Work 通知條件驗證完成）。
- `READ`：不偽造；僅在帳號具備可呼叫 `text.read_receipt` 能力、已有相同 `external_ref` 的 `DELIVERED` 紀錄，且封套帶 `read_at` 與 `read_evidence_ref_id` 時回傳 `ReadReceiptEvidence(status="CONFIRMED")`。非 `READ` 回執禁止夾帶 `read_at` 或 `read_evidence_ref_id`。
- 內部備註（`HUMAN_RESPONSE` 且 `visibility="internal"`）拒絕掛載任何 `DELIVERY`。
- 重播相同來源五元鍵 `(tenant_id, account_id, environment, producer, source_event_id)`：內容完全相符回 `DUPLICATE` 且保留既定較新狀態（如重播舊 `ACCEPTED` 不倒退 `DELIVERED`）；內容或歸屬不同拋出 `ReplayConflictError`。

## 母卡 `FV1-CHANNELS-TEXT` 接回項目

以下項目不在本卡範圍，留待母卡與後續環境驗收接回：

1. 正式各渠道 webhook 簽章驗證與 raw body 擷取。
2. 資料庫交易內先耐久寫入 `inbox_event` 再回覆 provider ACK，及 ACK timeout 查核。
3. 跨渠道同案（LINE／WEB／EMAIL／VOICE）的 DB 外鍵、RLS、並發鎖競態與工作台 UI 時間線整合。
4. 端到端真人接手／交還、發送前重判與實際對客發訊／收據寫回。
5. 真實帳號沙盒／正式環境驗證（含 OTA 若未來完成契約補齊）。

## 驗證紀錄（§0.7）

環境：Linux、Python `3.12.3`、`/tmp/fv1channels-venv/bin/python`（pytest `8.3.4`、jsonschema）。僅使用合成資料；無前輪退修。最終候選完整 SHA 與 hosted CI 另見本卡 handoff 與 PR 紀錄。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 基線缺口：缺少文字渠道映射入口 | `connectors/messaging/text.py`、`services/conversations/text.py` | 基線 `525f1ea411924867bc9f8af48d821abed1941a8d` 執行 import probe：`MISSING_MODULE: connectors.messaging.text`、`MISSING_MODULE: services.conversations.text`、`RAW_VALIDATE_REJECTED: ValidationError` → 新模組可映射並通過 `shared.validation.validate`。 | `/tmp/fv1channels-venv/bin/python -c ...`（exit 0 印出缺模組與拒絕訊息）→ 本表下兩列 pytest 全數通過。 | 正式渠道簽章驗證與 webhook server 未接入。 |
| LINE、WEB、EMAIL 文字及附件映射與來源追溯 | `TextChannelAdapter.map_inbound`、`ingest_text_inbound`；`test_line_web_email_text_and_attachment_mapping_and_traceability`、`test_upgrade_v1_0_thread_by_appending_email`、`test_inbound_capture_is_compatible_with_existing_durable_inbox` | 初次實作誤將 `validate` 回傳的含 `operations` 投影直接當作 `previous_thread`（10 failed）；修正為回傳符合 schema 的原始 `candidate` 後全數通過。 | `/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations/test_text_mapping.py tests/full_v1/conversations/test_text_delivery_mapping.py --tb=short`：exit 0，21 passed、0 failed、0 skipped。 | 僅記憶體合成資料，未連 PostgreSQL `inbox_event`。 |
| 拒絕帳號／租戶／環境／session 不符與附件用途／可見性限制 | `VerifiedTextAttachment`、`VerifiedInboundTextEnvelope`、`_validate_existing_conversation_and_session`、`prepare_text_ai_reply_event`；`test_rejects_mismatched_...`、`test_raw_source_spoofing_...`、`test_attachment_purpose_...`、`test_provisional_verified_revocation_...` | 錯租戶／帳號／環境／渠道／producer／session／case、未驗簽、偽造 `raw_source`、禁止用途／可見性、`HISTORICAL_ONLY`、撤權、接手後 AI 回覆均拒絕。 | 同上 21 passed；整體 `/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations tests/full_v1/contracts --tb=short`：exit 0，420 passed、0 failed、0 skipped、4 warnings（既有 `jsonschema.RefResolver` DeprecationWarning）。 | 未連真實 IdP、內容庫到期刪除或跨程序併發。 |
| 區分受理、送達、未知與不可取得的已讀證據 | `TextChannelAdapter.map_delivery_receipt`、`read_receipt_status_without_event`、`apply_text_delivery_receipt`；`test_line_and_email_delivery_progression_...`、`test_web_read_receipt_...`、`test_unknown_requires_reconciliation_...` | LINE／EMAIL 缺已讀能力回 `UNAVAILABLE` 且拒 `READ`；WEB 未收前 `NOT_REPORTED`、須 matching `DELIVERED`＋能力可呼叫才 `CONFIRMED`；`UNKNOWN` 要求 `RECONCILE` 且 `can_auto_resend=False`。 | 同上 21 passed / 420 passed（exit 0）。 | 未接真實 LINE／Web／Email 回執 webhook。 |
| 重播不產生第二筆交易或冒造送達／已讀 | `ingest_text_inbound`、`apply_text_delivery_receipt`；`test_same_source_replay_conflict_...`、`test_replay_preserves_delivered_...`、`test_receipt_rejects_internal_note_...` | 相同來源重播回 `DUPLICATE`、`continuation=None`、`operations == []`，且重播舊 `ACCEPTED` 保留 `DELIVERED`；異內容拋 `ReplayConflictError`。 | 同上 21 passed / 420 passed（exit 0）。 | 未驗證跨程序耐久鎖與資料庫唯一約束。 |
| OTA 缺件明列並停止操作 | `OTA_MISSING_CAPABILITIES`、`UnsupportedChannelError`、`describe_channel_support`；`test_ota_channels_list_missing_capabilities_and_stop`、`test_receipt_rejects_internal_note_...` | 7 種 OTA 識別皆回 5 項明確缺件並於建構 adapter／envelope 時拋 `UnsupportedChannelError(stopped=True)`。 | 同上 21 passed（exit 0）。 | 尚未有 OTA 官方契約或帳號驗證。 |
| Repository 靜態驗證與差異格式 | 本文件與新增檔案 | 不適用（靜態檢查）。 | `python3 scripts/validate_repository.py`：exit 0（12 原檔、949 本機文件連結、5 JavaScript）；`git diff --check`：exit 0。 | 不驗證 DB、瀏覽器、外部供應商或正式部署。 |

### 未執行項目（NOT RUN）

- PostgreSQL 遷移、FK、RLS 與並發鎖競態測試（`tests/db/**`；本 VM 未啟動資料庫服務）。
- 瀏覽器／前端 UI 與工作台時間線測試。
- 真實 LINE、Web Chat、Email、OTA 供應商 webhook、簽章驗證、耐久 ACK 與對客發訊。
- 部署、觀測告警與正式上線驗收（留母卡與 `VOICE-E2E-TRAVEL-01`）。
