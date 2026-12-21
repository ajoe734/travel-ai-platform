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
| [validation.py](../shared/validation.py)、[thread_scope.py](../shared/thread_scope.py) | 每次追加與重播皆通過 `validate(..., previous_thread=...)`（1.0 → 1.1 可升級）；回傳的 `thread` 維持符合 schema 的原始物件（不含投影用 `operations` 欄）。`prepare_text_ai_reply_event` 與 `record_text_human_reply_event` 無條件要求服務端可信 `OwnerLease`，經 `_validate_lease`／`check_lease` 核對租戶、主線、`owner`、`owner_epoch`、狀態（`AI_ACTIVE`／`HUMAN_ACTIVE`）與期限。 | 不建立文字專用對話狀態表或交易執行器。 |

## FV1-CHANNELS-TEXT-DEV-2：提案回覆的當前快照綁定

`prepare_text_ai_reply_event` 不再接受裸 `proposal_id`／`proposal_revision`。若 AI 回覆要引用提案，呼叫端必須同時提供服務端讀取的 `proposal`、`current_proposal`、`agent_context` 與 `identity_link`，並明確傳入服務端取得的可信 `now`；不得以排隊事件的 `received_at` 代替目前時鐘。函式以同一次 `owner_lease` 和可信時間呼叫 `check_proposal`，再核對該 binding 與實際要寫入的 tenant、thread 與 revision、session／conversation、subject、Case、AI owner、owner epoch 及 owner revision。任一資料遺漏、缺可信時鐘、已改期／需求版本不同、過期、撤權、跨案或 owner epoch 不符均在建構事件前拒絕；函式沒有交易呼叫，拒絕也不變更輸入 thread。

無提案的純文字 AI 回覆同樣必須明確傳入服務端取得的可信 `now`（`FV1-CHANNELS-TEXT-DEV-3`）；真人對客回覆與 `visibility="internal"` 的內部備註也一律如此。兩個文字入口均以此時鐘核驗 `OwnerLease`，從不以 `received_at` 補值；缺少 `now`（省略拋 `TypeError`、`now=None` 拋 `EnvelopeValidationError`）、到期邊界或到期後（拋 `ReplyAuthorizationError`）均在建構事件前拒絕且不變更輸入 thread。合法有效租約回覆仍保留原事件 `received_at` 並成功追加。有效提案寫入的是已通過比對的 `proposal.proposal` 與 `proposal_revision`，而不是呼叫端另傳的識別碼。

## 檔案交付

- [connectors/messaging/text.py](../../../connectors/messaging/text.py) 與 [connectors/messaging/\_\_init\_\_.py](../../../connectors/messaging/__init__.py)：`VerifiedInboundTextEnvelope`、`VerifiedTextAttachment`、`VerifiedDeliveryReceiptEnvelope`、`TextChannelAdapter`、能力查詢／缺件摘要與錯誤型別。
- [services/conversations/text.py](../../../services/conversations/text.py)：`TextThreadBinding`、`ingest_text_inbound`、`prepare_text_ai_reply_event`、`record_text_human_reply_event`、`apply_text_delivery_receipt`。
- [tests/full_v1/conversations/test_text_mapping.py](../../../tests/full_v1/conversations/test_text_mapping.py)：LINE／WEB／EMAIL 入站文字與附件映射、來源追溯、重播／衝突、撤權、接手與 OTA 停止。
- [tests/full_v1/conversations/test_text_delivery_mapping.py](../../../tests/full_v1/conversations/test_text_delivery_mapping.py)：投遞狀態演進、`UNKNOWN` 查核、已讀能力邊界、重播保真與範圍／內部備註拒絕。
- [tests/full_v1/conversations/test_text_proposal_binding.py](../../../tests/full_v1/conversations/test_text_proposal_binding.py)：提案回覆當前快照綁定、裸參數拒絕、改期／撤權／缺可信時鐘與 `now=None` 拒絕。
- [tests/full_v1/conversations/test_text_lease_clock.py](../../../tests/full_v1/conversations/test_text_lease_clock.py)：無提案 AI、真人對客與內部備註的可信 `now` 必填核對、到期邊界／到期後拒絕與 owner／舊 epoch 保留。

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
- `READ`：不偽造；僅在帳號具備可呼叫 `text.read_receipt` 能力、已有同一 `(session_id, response_event_id, attempt, external_ref)` 的 `DELIVERED` 紀錄，且封套帶 `read_at` 與 `read_evidence_ref_id` 時回傳 `ReadReceiptEvidence(status="CONFIRMED")`。非 `READ` 回執禁止夾帶 `read_at` 或 `read_evidence_ref_id`。
- `READ` 重播：inbox 以來源五元鍵索引，但保存並比對 `ReadReceiptReplay` 完整快照（`payload_hash`、`session_id`、`response_event_id`、`attempt`、`external_ref`、已讀證據），不可只比較顯示用的 `ReadReceiptEvidence`。重播回 `DUPLICATE` 前仍須重新檢查當前 `text.read_receipt` 能力與同一筆 `DELIVERED`；任何綁定或原始內容差異均拒絕，且不新增事件或交易。
- 收據來源鍵衝突：`apply_text_delivery_receipt` 在分支前同時查核 Thread 已保存事件及提供的 READ replay 索引。完全相同的來源五元鍵不得跨入站、一般投遞回執與 READ 重用：Thread 已有來源事件時 `READ` 一律 `ReplayConflictError`，已知 READ 時一般投遞回執一律 `ReplayConflictError`。只有鍵不同的合法 READ 可以確認；其完整快照重播才回 `DUPLICATE`，仍重驗當前能力和同一筆 DELIVERED 綁定。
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

環境：Linux、Python `3.12.3`、`/tmp/fv1channels-venv/bin/python`（pytest `8.3.4`、jsonschema）。僅使用合成資料。前輪候選 `0f467a0bc172dfb82f18ee25c2d38c3266d89fe8`（PR #291）經 Codex2 獨立審查退修 finding F1，本版已修復並保留基線與退修追溯。`FV1-CHANNELS-TEXT-DEV-3` 前次 Codex2 候選 `ddfec9c9a9962607ba012de469958231304e0e30`（PR #315）因舊基線缺少 `#346` 語音冪等收據修正而在 hosted `validate` 失敗；本次 Antigravity 改於最新 `origin/dev` `aae05d4f2e760f13f1d685ad7d657f340a6de9d7`（含 `#346` `e6bb498` 與 `#348` `434c07c`）重新交付獨立分支與 PR，不修改 PR #315，母卡 `FV1-CHANNELS-TEXT` 保留外部驗收。最終候選完整 SHA 與 hosted CI 另見本卡 handoff 與 PR 紀錄。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| FV1-CHANNELS-TEXT-DEV-3：無提案 AI／真人回覆以舊 `received_at` 當租約時鐘 | `services/conversations/text.py`（`prepare_text_ai_reply_event`、`record_text_human_reply_event`）；`tests/full_v1/conversations/test_text_lease_clock.py`（`_reply_bases`、`test_delayed_reply_needs_trusted_clock_and_never_uses_old_received_at`、`test_trusted_clock_preserves_owner_and_epoch_checks`）；`tests/full_v1/conversations/test_text_proposal_binding.py` | 以 `git show b109be51852c1081f6ed67ecfc6d8e5cb1dbfdcb:services/conversations/text.py` 在記憶體載入基線正式函式，與候選共用 `_reply_bases` 跑三路（`ai/traveler_visible`、`human/traveler_visible`、`human/internal`）：基線三路於省略 `now` 與 `now=None` 皆 `ACCEPTED rev=2 received_at=2026-12-21T10:00:00Z input_unchanged=True`，於到期邊界 `2026-12-21T12:00:00Z` 與到期後一秒 `2026-12-21T12:00:01Z` 皆 `REJECTED ReplyAuthorizationError input_unchanged=True`，`now=LATER` 皆 `ACCEPTED`。修正版三路：省略 `now` 皆 `REJECTED TypeError`、`now=None` 皆 `REJECTED EnvelopeValidationError`、到期邊界與到期後一秒皆 `REJECTED ReplyAuthorizationError`（全部 `input_unchanged=True`）；`now=LATER` 皆 `ACCEPTED rev=2 received_at=2026-12-21T10:00:00Z input_unchanged=True`。另於三路驗證換 owner、`owner_epoch=99` 與舊 epoch 皆拒絕且 thread 不變。 | Python `3.12.3`、`/tmp/fv1channels-venv/bin/python`（pytest `8.3.4`）：in-memory 基線 vs 候選三路 probe exit 0（30 組輸出）；`/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations/test_text_lease_clock.py tests/full_v1/conversations/test_text_proposal_binding.py tests/full_v1/conversations/test_text_mapping.py tests/full_v1/conversations/test_text_delivery_mapping.py --tb=short`：exit 0，38 passed、0 failed、0 skipped、4 warnings（2.29s）；`/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations tests/full_v1/contracts --tb=short`：exit 0，443 passed、0 failed、0 skipped、4 warnings（5.48s）；`/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/voice/gateway_contract --tb=short`：exit 0，56 passed、0 failed、0 skipped、2 warnings（0.59s）；`py_compile` exit 0；`python3 scripts/validate_repository.py` exit 0；`git diff --check` exit 0。 | 僅合成記憶體租約與事件；未連 PostgreSQL、真實渠道、ingress queue 或交易執行器。 |
| FV1-CHANNELS-TEXT-DEV-2：舊提案裸引用或舊事件時間可在過期後附加 | `services/conversations/text.py` 的 `prepare_text_ai_reply_event`、`_validate_reply_proposal_binding`；`tests/full_v1/conversations/test_text_proposal_binding.py` | 基線 `70ac774fa127289a1b1960244e09dfa3adaa9450` 動態載入正式舊函式，以相同回覆傳入舊 `proposal_id`／`proposal_revision`：印出 `OLD_BARE_PROPOSAL_ACCEPTED …0010 2`；退修前候選 `31489a3967d9b0cbdaadfd263c55c367ed66ccc4` 省略 `now` 並以舊 `received_at` 呼叫時仍可產生 `AI_RESPONSE`，明傳到期邊界則拒絕。修正版裸參數不再是函式介面，帶提案需經 `check_proposal`、實際回覆 binding 與明確可信 `now`；兩份相同到期快照在邊界、以及缺時鐘但 `received_at` 較舊時，皆在追加前拒絕且 thread 不變。 | Python `3.12.3`；`/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations/test_text_proposal_binding.py --tb=short`：exit 0，10 passed、4 warnings（0.65s）；`/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations tests/full_v1/contracts --tb=short`：exit 0，431 passed、4 warnings（4.51s）；`/tmp/fv1channels-venv/bin/python -m py_compile services/conversations/text.py tests/full_v1/conversations/test_text_proposal_binding.py`：exit 0；`python3 scripts/validate_repository.py`：exit 0（12 原檔、963 文件連結、5 JavaScript）；`git diff --check 31489a3 HEAD`：exit 0。 | 合成資料驗證，未接 PG、真實渠道或外部交易；這個純事件編排函式本身不發送／不執行交易。 |
| F1（候選 `0f467a0bc172`，Codex2 退修）：AI／真人回覆缺少強制 `OwnerLease` 驗證 | `services/conversations/text.py`（`_validate_lease`、`prepare_text_ai_reply_event`、`record_text_human_reply_event`）；`docs/sd/full-v1-contract-delta.md` §1.1；`tests/full_v1/conversations/test_text_mapping.py`（`test_reply_events_require_valid_owner_lease_for_ai_and_human`）；`tests/full_v1/conversations/test_text_delivery_mapping.py`（`_human_lease` 與兩處呼叫） | 舊候選 `0f467a0bc172` 省略 `owner_lease`、傳 `owner_epoch=999` 執行 probe：輸出 `AI_LEASE_BYPASS_ACCEPTED 999 traveler_visible` 與 `HUMAN_LEASE_BYPASS_ACCEPTED 999 traveler_visible`（exit 0）→ 修正版：`owner_lease` 改為必填且無條件核對；省略拋 `TypeError`，傳 `None`/非 dict、錯 epoch、錯狀態（含缺 `connected_evidence`/`accepted_evidence`）、過期（含邊界 `EXPIRES`）、錯 `thread`/`tenant_id`/`owner` 皆拋 `ReplyAuthorizationError`；明確傳 `now=""` 拋 `EnvelopeValidationError`；合法 `AI_ACTIVE`/`HUMAN_ACTIVE`（含 `traveler_visible` 與 `internal`）通過。 | `/tmp/fv1channels-venv/bin/python -c ...`（Python `3.12.3`）exit 0 印出 `AI_OMITTED_REJECTED TypeError`、`AI_NONE_REJECTED ReplyAuthorizationError`、`HUMAN_OMITTED_REJECTED TypeError`、`HUMAN_NONE_REJECTED ReplyAuthorizationError`；scoped `pytest -q tests/full_v1/conversations/test_text_mapping.py tests/full_v1/conversations/test_text_delivery_mapping.py --tb=short`：exit 0，22 passed、0 failed、0 skipped、4 warnings（1.61s）；整體 `pytest -q tests/full_v1/conversations tests/full_v1/contracts --tb=short`：exit 0，421 passed、0 failed、0 skipped、4 warnings（4.11s）。 | 僅記憶體合成租約資料；DB/PG RLS、線上 handoff/PBX 租約儲存與真實渠道仍留母卡 `FV1-CHANNELS-TEXT`。 |
| 基線缺口：缺少文字渠道映射入口 | `connectors/messaging/text.py`、`services/conversations/text.py` | 基線 `525f1ea411924867bc9f8af48d821abed1941a8d` 執行 import probe：`MISSING_MODULE: connectors.messaging.text`、`MISSING_MODULE: services.conversations.text`、`RAW_VALIDATE_REJECTED: ValidationError` → 新模組可映射並通過 `shared.validation.validate`。 | `/tmp/fv1channels-venv/bin/python -c ...`（exit 0 印出缺模組與拒絕訊息）→ 本表 pytest 全數通過。 | 正式渠道簽章驗證與 webhook server 未接入。 |
| LINE、WEB、EMAIL 文字及附件映射與來源追溯 | `TextChannelAdapter.map_inbound`、`ingest_text_inbound`；`test_line_web_email_text_and_attachment_mapping_and_traceability`、`test_upgrade_v1_0_thread_by_appending_email`、`test_inbound_capture_is_compatible_with_existing_durable_inbox` | 初次實作誤將 `validate` 回傳的含 `operations` 投影直接當作 `previous_thread`（10 failed）；修正為回傳符合 schema 的原始 `candidate` 後全數通過。 | `/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations/test_text_mapping.py tests/full_v1/conversations/test_text_delivery_mapping.py --tb=short`：exit 0，22 passed、0 failed、0 skipped、4 warnings。 | 僅記憶體合成資料，未連 PostgreSQL `inbox_event`。 |
| 拒絕帳號／租戶／環境／session 不符與附件用途／可見性限制 | `VerifiedTextAttachment`、`VerifiedInboundTextEnvelope`、`_validate_existing_conversation_and_session`、`prepare_text_ai_reply_event`；`test_rejects_mismatched_...`、`test_raw_source_spoofing_...`、`test_attachment_purpose_...`、`test_provisional_verified_revocation_...`、`test_reply_events_require_valid_owner_lease_for_ai_and_human` | 錯租戶／帳號／環境／渠道／producer／session／case、未驗簽、偽造 `raw_source`、禁止用途／可見性、`HISTORICAL_ONLY`、撤權、缺／錯／過期 `OwnerLease`、接手後 AI 回覆均拒絕。 | 同上 22 passed；整體 `/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations tests/full_v1/contracts --tb=short`：exit 0，421 passed、0 failed、0 skipped、4 warnings（既有 `jsonschema.RefResolver` DeprecationWarning）。 | 未連真實 IdP、內容庫到期刪除或跨程序併發。 |
| 區分受理、送達、未知與不可取得的已讀證據 | `TextChannelAdapter.map_delivery_receipt`、`read_receipt_status_without_event`、`apply_text_delivery_receipt`；`test_line_and_email_delivery_progression_...`、`test_web_read_receipt_...`、`test_unknown_requires_reconciliation_...` | LINE／EMAIL 缺已讀能力回 `UNAVAILABLE` 且拒 `READ`；WEB 未收前 `NOT_REPORTED`、須 matching `DELIVERED`＋能力可呼叫才 `CONFIRMED`；`UNKNOWN` 要求 `RECONCILE` 且 `can_auto_resend=False`。 | 同上 22 passed / 421 passed（exit 0）。 | 未接真實 LINE／Web／Email 回執 webhook。 |
| FV1-CHANNELS-TEXT-DEV-4：READ 重播跨投遞次數／回覆事件被誤認為已讀 | `connectors/messaging/text.py`（`ReadReceiptReplay`、`TextChannelAdapter.map_delivery_receipt`）、`services/conversations/text.py`（`apply_text_delivery_receipt`）、`test_text_read_replay.py` | 基線 `a5182919db85503e101493fd9a5df1f3bd588e40`：同一 source key、相同 external ref 僅將 `attempt` 改為 2，舊正式函式輸出 `DUPLICATE CONFIRMED UNKNOWN`；修正版在回傳重播前重驗能力與同一 `DELIVERED`，attempt／external ref／回覆事件／session／raw payload 變動均拒絕，完全相同重播才維持 Thread 且回 `DUPLICATE`。 | 基線 probe：`PYTHONPATH=<baseline>:tests/full_v1/conversations /tmp/fv1channels-venv/bin/python -c ...` exit 0（輸出如左）；修正版 scoped pytest：`/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations/test_text_delivery_mapping.py tests/full_v1/conversations/test_text_read_replay.py --tb=short` exit 0，8 passed、0 failed、0 skipped（Python 3.12.3；4 warnings）。 | 僅合成記憶體 Thread／能力資料；未驗證耐久 inbox、跨程序鎖或真實渠道 webhook。 |
| FV1-CHANNELS-TEXT-DEV-5：READ 與 Thread 事件／既有 READ 索引跨類型重用來源五元鍵 | `services/conversations/text.py`（`apply_text_delivery_receipt` 在分支前的 `existing_thread_event`／`existing_read` 查核）；`tests/full_v1/conversations/test_text_receipt_source_collision.py` | 基線 `1d31f8a9eddb4cf58878eb46a07a36ed0f98200a`：先建立 `DELIVERED` 後，以相同 `delivery-1` 或入站 `in-1` 來源鍵提交 READ、以及以既有 `read-1` snapshot 反向提交 attempt 2 `DELIVERED`，三例均未拋出 `ReplayConflictError`（新增最小回歸 3 failed）。修正版先統一查 Thread event 與提供的 READ index；三種重用均拒絕且輸入 Thread 不變。不同 producer 的同文字 source id 仍可合法確認，完整快照重播仍為 `DUPLICATE`。 | Python `3.12.3`、`/tmp/fv1channels-venv/bin/python`（pytest `8.3.4`）：修前 `pytest -q tests/full_v1/conversations/test_text_receipt_source_collision.py --tb=short` exit 1（3 failed）；修後 scoped `pytest -q tests/full_v1/conversations/test_text_receipt_source_collision.py tests/full_v1/conversations/test_text_read_replay.py tests/full_v1/conversations/test_text_delivery_mapping.py --tb=short` exit 0（12 passed、4 warnings）；完整 `pytest -q tests/full_v1/conversations tests/full_v1/contracts --tb=short` exit 0（451 passed、4 warnings）；`python3 scripts/validate_repository.py` exit 0（12 原檔、1156 文件連結、5 JavaScript）；`git diff --check origin/dev...HEAD` exit 0。 | 僅合成記憶體 Thread／READ index；未驗證耐久 inbox、跨程序鎖、PostgreSQL RLS、真實渠道 webhook 或外部交易。 |
| FV1-CHANNELS-TEXT-DEV-4 退修：候選 `1b6323237b883bcee42c94896c18e6e34a2b336d` 的 package facade 越出 write scope | `connectors/messaging/__init__.py` 的 `ReadReceiptReplay` import／`__all__` 在本卡 5 檔 scope 外；服務已直接從 `connectors.messaging.text` 匯入，`git grep` 未發現依賴該 facade 的呼叫端。 | 移除該兩項越界匯出後，對 `a41008ce721ec2b5d3ad63b279ed79969248a02b` 的最終差異只剩本卡五個授權檔案；不改變 READ replay 的正式函式或測試情境。 | Python `3.12.3`、`/tmp/fv1channels-venv/bin/python`（pytest `8.3.4`）：scoped pytest exit 0，8 passed、0 failed、0 skipped、4 warnings；`/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations tests/full_v1/contracts --tb=short` exit 0，447 passed、0 failed、0 skipped、4 warnings（6.57s）；`python3 scripts/validate_repository.py` exit 0（12 原檔、1148 文件連結、5 JavaScript）；`git diff --check a41008ce721ec2b5d3ad63b279ed79969248a02b..HEAD` exit 0。 | 僅合成資料；未驗耐久 inbox、跨程序鎖、真實渠道或完整 hosted CI。 |
| 重播不產生第二筆交易或冒造送達／已讀 | `ingest_text_inbound`、`apply_text_delivery_receipt`；`test_same_source_replay_conflict_...`、`test_replay_preserves_delivered_...`、`test_receipt_rejects_internal_note_...` | 相同來源重播回 `DUPLICATE`、`continuation=None`、`operations == []`，且重播舊 `ACCEPTED` 保留 `DELIVERED`；異內容拋 `ReplayConflictError`。 | 同上 22 passed / 421 passed（exit 0）。 | 未驗證跨程序耐久鎖與資料庫唯一約束。 |
| OTA 缺件明列並停止操作 | `OTA_MISSING_CAPABILITIES`、`UnsupportedChannelError`、`describe_channel_support`；`test_ota_channels_list_missing_capabilities_and_stop`、`test_receipt_rejects_internal_note_...` | 7 種 OTA 識別皆回 5 項明確缺件並於建構 adapter／envelope 時拋 `UnsupportedChannelError(stopped=True)`。 | 同上 22 passed / 421 passed（exit 0）。 | 尚未有 OTA 官方契約或帳號驗證。 |
| Repository 靜態驗證與差異格式 | 本文件與修改檔案 | 不適用（靜態檢查）。 | `python3 scripts/validate_repository.py`：exit 0（12 原檔、949 本機文件連結、5 JavaScript）；`/tmp/fv1channels-venv/bin/python -m py_compile ...`：exit 0；`git diff --check`：exit 0。 | 不驗證 DB、瀏覽器、外部供應商或正式部署。 |

### 未執行項目（NOT RUN）

- PostgreSQL 遷移、FK、RLS 與並發鎖競態測試（`tests/db/**`；本 VM 未啟動資料庫服務）。
- 瀏覽器／前端 UI 與工作台時間線測試。
- 真實 LINE、Web Chat、Email、OTA 供應商 webhook、簽章驗證、耐久 ACK 與對客發訊。
- 部署、觀測告警與正式上線驗收（留母卡與 `VOICE-E2E-TRAVEL-01`）。
