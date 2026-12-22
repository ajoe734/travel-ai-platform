# 統一文字與語音客服：分租戶放量、遙測、回復演練與舊入口退役手冊（UCV-12）

本文件彙整 canonical task `FV1-RECOVERY-CANARY` 的開發交付與作業程序，對應 `20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/collaboration/unified-conversation-implementation-tasks.md § UCV-12` 與 ADR 0007–0009（來源基線 `20d55580` 及現行 [ADR 0007](../adr/0007-canonical-inbound-conversation-projection.md)）。

> [!IMPORTANT]
> 本文件與配套程式碼屬於**開發環境交付與隔離演練**。不代表真實渠道、真實供應商、RAGFlow 實機、生產環境 canary 放量或舊入口刪除已獲批准執行。真實整合與正式驗收統一交由 `VOICE-E2E-TRAVEL-01` 承接。

## 1. 基線、追溯與已合併子卡對照

- **作業基線**：`origin/dev` `ddd3d9280627030fd487e9fb3694486081a60283`（已含 `FV1-ACCEPT-CROSS` PR #463 與 `FV1-RECOVERY-CANARY-DEV` 至 `DEV-19`）。
- **關聯任務與規格**：`FV1-RECOVERY`、`FV1-EXECUTION`、`ENG-09`、`ENG-12`、`AOH-06`、`AOH-08`、`AOH-10`、`OSS-02`、`UCV-12`。
- **驗收對照編號**：`F10`、`F11`、`F12`、`V1-AT-028`、`V1-AT-032`、`V1-AT-044..045`、`V1-AT-048`、`V1-AT-051`、`V1-AT-055`、`UCV-AT-005..008`、`UCV-AT-011..012`。
- **OSS-02 相依門檻**：本卡新增模組（[canary.py](../../services/ops/canary.py)、[telemetry.py](../../services/ops/telemetry.py)、[canary_gate.py](../../services/application/canary_gate.py)）僅使用 Python 標準函式庫與既有釘選相依（`psycopg==3.2.3`、`pytest==8.3.4`、`jsonschema==4.23.0`），**零新增第三方套件、零額外授權成本**；退出方式為停止引用並維持預設關閉／`DISABLED`，不影響資料庫結構或歷史資料。
- **DEV-20 協調邊界**：`FV1-RECOVERY-CANARY-DEV-20` 正於獨立分支修正逾期 `SUSPENDED` 租約再停用與關閉入口；其合併前本卡不修改 `services/application/threads.py`、[full-v1-recovery.md](./full-v1-recovery.md) 與 `tests/db/full_v1_recovery/test_owner_lease_expiry_restore.py`。

### DEV 至 DEV-19 已合併成果盤點（不重做）

| 子卡 | 合併提交 | 已交付範圍與模組 | 對應驗收項 |
| --- | --- | --- | --- |
| DEV | `579e4ff`（#285） | 補齊 `thread_id`／`case_id`／`channel_session_id`／`event_id`／`owner_epoch`／`operation_ref` 日誌白名單並排除巢狀敏感值（[logging.py](../../services/ops/logging.py)） | `telemetry` |
| DEV-2 | `61c0ff9`（#302） | `RecoveryWorker` 依 `(tenant, account, environment, operation, DISPATCH)` 停寫發布渠道並保留 `RECONCILE` 查詢（[recovery.py](../../services/ops/recovery.py)） | `recovery_drill` |
| DEV-3 | `aca5889`（#312） | 舊文字與語音入口直接／間接 caller 盤點及單組 `assess_retirement` 唯讀守衛（[retirement.py](../../services/ops/retirement.py)） | `retirement_inventory` |
| DEV-4 | `0baf4ad`（#322） | 分租戶唯讀量測 `UNKNOWN` 等待區間與查核恢復（[reconciliation_metrics.py](../../services/ops/reconciliation_metrics.py)） | `telemetry` |
| DEV-5 | `49956bf`（#360） | 由正式通知回執重播量測投遞延遲與回執觀測延遲（[delivery_metrics.py](../../services/ops/delivery_metrics.py)） | `telemetry` |
| DEV-6 | `20f7943`（#364） | 由持久化語音轉接收據量測轉接結果（[transfer_metrics.py](../../services/ops/transfer_metrics.py)） | `telemetry` |
| DEV-7 | `d928c62`（#368） | 由 `identity_link` 最新修訂量測身分連結狀態（[identity_metrics.py](../../services/ops/identity_metrics.py)） | `telemetry` |
| DEV-8 | `103f9ae`（#374） | 由正式通知重播量測首次派送與補送次數（[delivery_metrics.py](../../services/ops/delivery_metrics.py)） | `telemetry` |
| DEV-9 | `f9b9d5b`（#379） | 依租戶與業務操作量測首次與額外派送（[operation_metrics.py](../../services/ops/operation_metrics.py)） | `telemetry` |
| DEV-10 | `9693105`（#382） | 依 PostgreSQL UUID 規範去重未派送與不可見任務（[operation_metrics.py](../../services/ops/operation_metrics.py)） | `telemetry` |
| DEV-11 | `f8605c7`（#384） | 由正式提交入口量測舊 `owner_epoch` 與 `HUMAN_HANDLING` 攔截（[reply_fence_metrics.py](../../services/ops/reply_fence_metrics.py)） | `telemetry` |
| DEV-12 | `5dabddd`（#386） | 依租戶記錄正式文字收件 `CREATED`／`DUPLICATE`（[inbound_metrics.py](../../services/ops/inbound_metrics.py)） | `telemetry` |
| DEV-13 | `248fb99`（#388） | 依租戶記錄正式文字收件案件接續結果（[inbound_metrics.py](../../services/ops/inbound_metrics.py)） | `telemetry` |
| DEV-14 | `2b16298`（#395） | 依獨立部署清冊逐組核對 `assess_retirement_inventory`（[retirement.py](../../services/ops/retirement.py)） | `retirement_inventory` |
| DEV-15 | `f250992`（#402） | 隔離雙庫合成計費全欄位備份還原與多欄位異內容重播拒絕（[test_billing_restore.py](../../tests/db/full_v1_recovery/test_billing_restore.py)） | `recovery_drill` |
| DEV-16 | `a8f3779`（#404） | 同步復原手冊與演練步數自動檢查（[test_recovery_runbook_steps.py](../../tests/full_v1/ops/test_recovery_runbook_steps.py)） | `recovery_drill` |
| DEV-17 | `9287310`（#419） | 隔離雙庫 14 步演練納入對話收件投影還原與重播冪等（[full_v1_recovery.py](../../scripts/full_v1_recovery.py)） | `recovery_drill` |
| DEV-18 | `f389a1d`（#461） | 還原後回覆租約單一 owner、舊 epoch 攔截與跨租戶隔離（[test_owner_lease_restore.py](../../tests/db/full_v1_recovery/test_owner_lease_restore.py)） | `recovery_drill` |
| DEV-19 | `ad96adb`（#465） | 停機期間到期租約的還原攔截與單次停用（見 [full-v1-recovery.md](./full-v1-recovery.md)） | `recovery_drill` |

**本卡補齊的缺口**：
1. 預設關閉的 `(tenant_id, channel)` 放量開關、單一 owner 啟用約束與回退前查核閘門（[canary.py](../../services/ops/canary.py)、[canary_gate.py](../../services/application/canary_gate.py)）。
2. 音檔、錄音、逐字稿與原始模型輸出／提示詞遮罩（[logging.py](../../services/ops/logging.py)）。
3. OTel 相容日誌／span／8 類低基數指標輸出、跨店拒絕觀測（接入 [http.py](../../services/application/http.py)）、雙回覆異常唯讀偵測與可定位責任域的告警評估（[telemetry.py](../../services/ops/telemetry.py)）。
4. 隔離 PostgreSQL 16 分租戶放量、停寫、備份還原、重播、跨店隔離、回退／向前修復及雙回覆異常演練（[test_canary_rollout_recovery_drill.py](../../tests/db/full_v1_recovery/test_canary_rollout_recovery_drill.py)）。

## 2. 分租戶／分渠道開關與逐步放量手冊

開關由 [CanaryRegistry](../../services/ops/canary.py) 與應用層 [CanaryGate](../../services/application/canary_gate.py) 管理：

- **預設關閉（fail-closed）**：未登錄的 `(tenant_id, channel)` 一律回傳 `allowed=False, mode="DISABLED", reason="DEFAULT_DISABLED"`；`environment` 不符回傳 `ENVIRONMENT_MISMATCH`；`ENABLED` 強制要求 `single_owner=True`。
- **停寫保留查核**：切換為 `STOPPED` 後阻擋 `MUTATION`（HTTP 邊界將 `CanaryBlockedError` 轉為 `422 CANARY_MUTATIONS_STOPPED`），保留 `READ` 與 `RECONCILE`，讓既有 `PENDING`／`UNKNOWN` 操作可繼續查核。
- **跨店保護**：`CanaryGate.check` 發現 `target_tenant_id != context.tenant_id` 時立即記錄 `CROSS_TENANT_SCOPE_DENIED` 並拋出 `PermissionError`；[http.py](../../services/application/http.py) 攔截 `CROSS_TENANT_REFERENCE_REJECTED`（含 `WorkbenchError`、`FulfillmentError`、`AuthorizationError`）時同步呼叫 `observe_cross_tenant_rejection`，不輸出他店識別碼。

### 逐步放量階段（逐 tenant／channel 執行）

| 階段 | 範圍與前提 | 開關狀態 | 必要證據與進入下一階段條件 |
| --- | --- | --- | --- |
| Stage 0（開發隔離） | 合成 `TEST` 租戶與離線 mock／隔離 PG16 | 預設 `DISABLED`，僅演練目標設 `ENABLED`（`single_owner=True`） | `test_canary_rollout_recovery_drill.py` 與 14 步演練全數通過，告警可觸發 |
| Stage 1（單店單渠道 Canary） | 由 `VOICE-E2E-TRAVEL-01` 核准之單一試點租戶與單一渠道 | 僅該 `(tenant_id, channel)` 為 `ENABLED`，其餘維持 `DISABLED` | 真實憑證與單一 owner 核定完成、監控管線正常、`PENDING`/`UNKNOWN` 歸零 |
| Stage 2（單店跨渠道） | 同租戶擴充第二渠道（例如 `WEB` + `VOICE`） | 逐渠道啟用並維持共用 `Thread` 與 `reply_lease` | 跨渠道接續、交接、舊 AI 攔截與雙回覆異常為 `0` |
| Stage 3（多租戶逐步擴大） | 新增其他租戶前完成前批觀測窗口 | 逐批替換不可變 `CanaryRegistry` | 無觸發下方任何停止條件，並保留獨立回退評估紀錄 |

### 停止條件與責任域告警表

由 [evaluate_canary_alerts](../../services/ops/telemetry.py) 判定（全部輸出僅含 OTel 去識別化結構）：

| 告警代碼 | 嚴重度 | 自動停寫 (`stop_rollout`) | 責任域 (`owner_domain`) | 觸發條件與處置 |
| --- | --- | --- | --- | --- |
| `DUAL_REPLY_DETECTED` | `CRITICAL` | 是 | `conversation_ownership` | AI 於非 `AI_ACTIVE` 租約回覆，或同一 `owner_epoch` 同時出現 AI 與真人回覆。立即切 `STOPPED`、保存事件與租約快照 |
| `CROSS_TENANT_REJECTION` | `CRITICAL` | 是 | `tenant_isolation_boundary` | `cross_tenant_rejections > 0`。立即切 `STOPPED`、核查授權上下文與 RLS |
| `DUPLICATE_OPERATION_DISPATCH` | `CRITICAL` | 是 | `execution_idempotency` | `additional_dispatches > 0`。立即切 `STOPPED`、查核原 `business_key` 與外部收據 |
| `UNKNOWN_OPERATION_OVERDUE` | `CRITICAL` | 是 | `reconciliation_ops` | 任一 `UNKNOWN` 開放等待時間 `>= max_unknown_wait_seconds`（預設 300s）。維持停寫，走唯讀 lookup |
| `OVERDUE_RECONCILIATION` | `CRITICAL` | 是 | `reconciliation_ops` | `operational_alerts.overdue_reconciliation` 非空 |
| `INBOX_EXCEPTION` | `CRITICAL` | 是 | `ingress_projection` | `operational_alerts.inbox_exceptions`（`QUARANTINED`／`DEAD_LETTER`／`CONFLICT`）非空 |
| `EXPIRED_EXECUTION_LEASE` | `CRITICAL` | 是 | `reconciliation_ops` | `operational_alerts.expired_execution_lease` 非空 |
| `STALE_OWNER_EPOCH_FENCED` | `WARNING` | 否 | `conversation_ownership` | `stale_epoch_fenced > max_stale_epoch_fenced`（預設 0）。確認 fencing 正常阻擋並追查晚到來源 |
| `STUCK_PUBLICATION` | `WARNING` | 否 | `publication_delivery` | `stuck_publications > max_stuck_publications`（預設 0）。依原鍵向渠道查核，禁止重送 |

## 3. OTel 相容遙測與隱私規範（`[telemetry]`）

- **六大關聯欄位**：`structured_operation_log`、`otel_log_record` 與 `otel_span` 統一接受並轉出 `travel.thread_id`、`travel.case_id`、`travel.channel_session_id`、`travel.event_id`、`travel.owner_epoch`（非負整數且排除 `bool`）、`travel.operation_ref`。
- **W3C Trace Context 驗證**：`trace_id` 須為非全零 32 位小寫十六進位字串，`span_id`／`parent_span_id` 須為非全零 16 位小寫十六進位字串；拒絕任意字串以防夾帶個資。
- **敏感內容遮罩**：[logging.py](../../services/ops/logging.py) 強制遮罩憑證、個資（`email`、`phone`、`traveler_name`、`card_number`、`pii`）、語音與媒體（`audio`、`audio_bytes`、`recording`、`recording_url`、`transcript`）及模型原始內容（`prompt`、`model_output`、`raw_model_output`、`llm_response`、`completion`、`message_body`、`raw_payload`）為 `[REDACTED]`，且不輸出巢狀 dict/list。
- **空樣本不偽造零（`V1-AT-048`）**：`to_otel_metrics` 在 `valid_delivery_samples == 0` 時不輸出 `travel.delivery.latency_avg_seconds` 與 `travel.delivery.observation_delay_avg_seconds`，僅輸出 `travel.delivery.valid_samples = 0`。

| UCV-12 量測面 | 正式函式／來源 | OTel 指標名稱 | 備註 |
| --- | --- | --- | --- |
| 驗證與跨渠道接續 | `measure_identity_link_metrics`、`observe_text_inbound` | `travel.identity_links`、`travel.inbound.continuation` | 唯讀 `identity_link` 最新修訂；不推斷未接續原因 |
| 重送與補送 | `observe_text_inbound`、`measure_delivery_metrics` | `travel.inbound.events`、`travel.delivery.dispatches` | `CREATED`／`DUPLICATE`；首次派送與補送次數 |
| 晚到攔截與雙回覆 | `observe_rejection`、`detect_dual_reply_anomalies` | `travel.reply_fence.rejections`、`travel.reply.dual_reply_anomalies` | `STALE_OWNER_EPOCH` INFO 為觀測，雙回覆偵測直查 PG |
| 人工轉接 | `measure_transfer_metrics` | `travel.voice.transfers` | 只認 `CLOSED` session 與非空 provider ref 為 `connected` |
| 重複操作派送 | `measure_operation_metrics` | `travel.operations.dispatches` | 按 `(tenant, operation, business_key)` 分組 |
| 跨店拒絕 | `observe_cross_tenant_rejection` | `travel.security.cross_tenant_rejections` | 接入 `CanaryGate` 與 `Application.__call__` |
| `UNKNOWN` 等待時間 | `measure_reconciliation` | `travel.reconciliation.unknown_open_count`、`unknown_resolved_count`、`unknown_open_max_wait_seconds` | 不跨越缺序或時間倒置樣本推算 |
| 投遞與觀測延遲 | `measure_delivery_metrics` | `travel.delivery.valid_samples`、`latency_avg_seconds`、`observation_delay_avg_seconds` | 無有效樣本時省略平均延遲點 |

## 4. 隔離備份還原、事件重播與回退／向前修復手冊（`[recovery_drill]`）

完整 14 步隔離雙庫 `pg_dump`／`pg_restore` 流程、租約歷史還原與停機到期租約查核順序沿用 [full-v1-recovery.md](./full-v1-recovery.md)（DEV-16／17／18／19）。本卡額外提供 [test_canary_rollout_recovery_drill.py](../../tests/db/full_v1_recovery/test_canary_rollout_recovery_drill.py) 驗證單一 owner canary 生命週期。

### 標準復原與回退判定順序

1. **停寫保留查詢**：以 `CanaryRegistry.stop_mutations(tenant_id, channel, policy_version=...)` 停止該租戶／渠道新 mutation；已接線之發布 worker 同步更新 `OperationPolicy.stopped_channels`。
2. **查核 `PENDING`／`UNKNOWN` 與在途事件**：以 `collect_tenant_telemetry`、`ops_repository.operational_alerts` 及 `incident_report` 清點所有未決操作與 `inbox_exceptions`。嚴禁換 `business_key` 重送。
3. **備份還原與遷移回填**：僅在確認隔離之空庫執行 `pg_dump --format=custom --no-owner` 與 `pg_restore --exit-on-error --single-transaction --no-owner`。遷移版本依 `db/migrations/0001`–`0017`；回填保留原 `conversation_id`、`case_id`、`owner_epoch`、授權與撤回歷史（見 `0015_conversation_thread.up.sql`）。
4. **事件重播與投影還原**：以新連線重播已驗證收件事件（`receive_verified_text_inbound`），確認皆回傳 `DUPLICATE` 且 `conversation_event`、`outbox_event` 與 `business_fee_charge` 無新增或覆寫。
5. **回退或向前修復判定（`assess_rollback_readiness`）**：

| 條件 | `action` | 允許操作 |
| --- | --- | --- |
| `mode != "STOPPED"`，或 `pending`／`unknown`／`in_flight` 任一 `> 0`、缺失或非法，或相容／成交旗標缺失 | `BLOCKED` | 維持停寫，繼續查核與排空；`registry.rollback` 強制拋錯 |
| 已停寫排空，但 `schema_compatible=False` 或 `external_committed=True` | `FORWARD_FIX_REQUIRED` | 保留現有帳本向前修復映射與投影；禁止以舊備份覆寫或直接回退 |
| 已停寫排空，且 `schema_compatible=True` 與 `external_committed=False` | `ROLLBACK_READY` | 執行 `registry.rollback(..., assessment=..., policy_version=...)` 退回 `DISABLED`，保留歷史與 `RECONCILE` |

6. **故障告警與責任定位**：核對 `evaluate_canary_alerts` 輸出之 `owner_domain` 與去識別化 `otel_log`；解除所有 `CRITICAL` 告警並取得核准後才可重新啟用。

## 5. 舊入口退役盤點清冊（`[retirement_inventory]`）

> [!WARNING]
> **目前判定：禁止刪除任何舊入口，維持全部相容。** 本版仍有直接與間接 caller，且缺乏現場 `RUNTIME` 零流量與零未核操作證據。禁止自動刪除。

### 重查命令（於 `origin/dev` `ddd3d92` 執行）

```bash
git grep -nE 'journeys|channels\.apply|inbound_event|run_worker_tick|dispatch_due_notifications|VoiceContinuationRequested' -- clients services scripts
git grep -nE 'receive_(verified_text_inbound|inbound_message)|ingest_text_inbound|TextChannelAdapter|prepare_text_ai_reply_event|record_text_human_reply_event|apply_text_delivery_receipt|queue_customer_reply|VoiceService|VoiceGatewayBoundary|booking_confirmation|receive_asynchronous_media|verify_consent' -- services scripts
```

### 直接／間接 Caller、在途資料與回退清冊

| 舊入口／路徑 | 直接／間接 callers（現行 `dev` `ddd3d92`） | 在途事件／資料表 | 遷移與回退依據 | 退役狀態 |
| --- | --- | --- | --- | --- |
| 隔離旅程 `POST /v1/journeys/{work_id}/{action}` | `clients/full_v1/application.mjs:94,153,196` → `services/application/http.py:346` → `services/application/journey.py:171` → `services/application/channels.py:28` | `work_event`、`inbox_event`、`voice_session`、`outbox_event` | 限合成 `TEST` 租戶；切換前須停寫並核對原 `Idempotency-Key` | **保留相容**（有直接 caller，無現場零流量證據） |
| 未經 verified ingress 的文字收件 `receive_inbound_message` | `services/application/channels.py`、`services/application/threads.py:463,482`（由 `_Ingress.persist_inbound` 呼叫） | `inbox_event`、`conversation_event` | 與 `0015` 投影與 `0017` 內容分離共用；`receive_verified_text_inbound` 內部仍委派它 | **保留相容**（核心委派入口，不可刪） |
| 已驗證文字收件 `receive_verified_text_inbound` | `services/application/thread_channels.py`、`scripts/full_v1_recovery.py`、`services/conversations/ingress.py:278` | `inbox_event`、`conversation_event`、`outbox_event` | 依 ADR 0007 寫入單一 capture 與原子投影 | **保留（現行標準）** |
| 文字回覆／回執輔助 `text.py`、`durable.py:queue_customer_reply` | `services/application/threads.py:296`（`record_text_human_reply_event`）、`tests/full_v1/conversations/` | `conversation_event`、`outbox_event`、`reply_lease` | 與 `reply_lease` epoch fencing 綁定，回退需核對未派送 outbox | **保留相容**（仍有 caller） |
| `VoiceService` 與 `VoiceContinuationRequested` | `services/application/channels.py`、`services/voice/booking.py:10,18`、`services/voice/gateway_store.py:10,240`、`services/voice/thread_binding.py:10,68`、`services/voice/continuation.py:40` | `voice_session`、`voice_transfer`、`outbox_event`（`VoiceContinuationRequested`） | `0016_voice_transport` 擴充 transport；斷線不取消未完成 Work | **保留相容**（有直接 caller） |
| `POST /v1/conversations/inbound`（易混淆的執行結果 webhook） | `services/application/http.py:454` → `services/application/__main__.py:92,106,144` → `services/workbench/repository.py:889` → `services/execution/engine.py:871` | `inbox_event`、`execution_task`、`execution_attempt` | 非旅客文字收件入口，屬執行結果回呼通道 | **保留相容**（查核必要入口） |
| 背景工作 `run_worker_tick`、`dispatch_due_notifications` | `services/application/runtime.py:95`、`services/application/receipts.py:135`、`services/fulfillment/service.py:870` | `execution_task`、`notification_condition`、`outbox_event` | `runtime.tick` 尚未強制裝配 `RecoveryWorker`；不得推定已停寫 | **保留相容**（有直接 caller） |

### 退役人工覆核閘門

只有當部署端以**獨立清冊 `expected`**（唯一 `(tenant_id, channel, assessment_id)` 清單）收集並通過 [assess_retirement_inventory](../../services/ops/retirement.py)（要求 `traffic_source="RUNTIME"`、非空 `runtime_ref`、`remaining_callers=0`、`calls=0`、`in_flight=0`、`pending=0`、`unknown=0`、且 `writes_stopped`／`migration_verified`／`replay_verified`／`rollback_verified` 全數明確為 `True`），`result.ready_for_review` 才為 `True` 可送人工覆核；函式本身永不自動刪除入口。

## 6. 驗收與證據對照表（AI Collaboration Guide §0.7）

| 驗收項 | 原始碼依據與修改位置 | 舊版缺口 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `telemetry` | `services/ops/logging.py`、`services/ops/telemetry.py`、`services/application/canary_gate.py`、`services/application/http.py`、`tests/full_v1/ops/test_canary_flags_and_telemetry.py` | 既有 `DEV`..`DEV-13` 缺 OTel trace/span 驗證、音檔／錄音／逐字稿／模型原文遮罩、跨店拒絕觀測與雙回覆異常偵測 → 已補齊 6 關聯欄位、8 類低基數指標（空樣本不填 0.0）、`observe_cross_tenant_rejection`、`detect_dual_reply_anomalies` 與 9 類責任域告警 | 基線 `ddd3d92` 本機（Python 3.12.3、`/tmp/ci_venv` pytest 8.3.4 / jsonschema 4.23.0 / psycopg 3.2.3）：專項 `pytest -v tests/full_v1/ops/ tests/ops_logging_test.py tests/full_v1/integration/test_application_routes.py` 退出 0（`235 passed, 15 warnings`）；完整離線 `pytest tests --ignore=tests/db -q` 退出 0（`5409 passed, 1422 warnings`）；`validate_repository.py` 退出 0（12 原始檔、1326 連結、5 JS）；`full_v1_inventory.py` 退出 0；`unittest discover -s tests/full_v1/inventory -v` 退出 0（11/11）；`eng09_preflight.py` 與 `check_secret_hygiene.py` 皆退出 0 | 本機無 PostgreSQL 16，`detect_dual_reply_anomalies` 實庫查詢與 `test_pg16_dual_reply_anomaly_detection_and_clean_single_owner_baseline` 本機略過（`2 skipped`），須由同版 hosted CI `db-repository-tests` 實跑 |
| `recovery_drill` | `services/ops/canary.py`、`services/application/canary_gate.py`、`tests/db/full_v1_recovery/test_canary_rollout_recovery_drill.py`、`docs/operations/unified-conversation.md` | 既有 14 步演練與 DEV-18/19 未涵蓋預設關閉分租戶開關、停寫後回退 vs 向前修復閘門及雙回覆告警整合演練 → 已補齊 `CanaryRegistry`／`assess_rollback_readiness` 與隔離雙庫 PG16 演練案例 | 本機：`pytest tests/db/full_v1_recovery/test_canary_rollout_recovery_drill.py -v -rs` 退出 0（`0 passed, 2 skipped`，原因：缺 `ENG02_ADMIN_DATABASE_URL`）；`node tests/prototype-regression.cjs` 退出 0（18/18）；`node tests/workbench_frontend_test.cjs` 退出 0（11/11）；完整離線 `5409 passed` 與靜態門檻皆退出 0 | 本 VM 無 PostgreSQL 16 與 `pg_dump`／`pg_restore`，2 個新增 PG16 案例本機略過，須以同版 hosted CI `db-repository-tests` 為準；`DEV-20` 逾期停用租約修正尚未合併 |
| `retirement_inventory` | `services/ops/retirement.py`（沿用 DEV-3／DEV-14）、`docs/operations/unified-conversation.md` §5 | 更新至 `origin/dev` `ddd3d92` 的直接／間接 caller 重查清冊、資料遷移／在途／回退依據及逐 tenant/channel 放量與停止條件手冊，明示保留相容、禁止刪除 | `git grep` 重查命令見 §5；既有 `test_retirement.py` 與 `test_retirement_inventory.py` 納入上方 `235 passed` 與 `5409 passed`（退出 0）；`validate_repository.py` 退出 0 | 無現役環境 `RUNTIME` 零流量／零未核操作取證，禁止刪除任何舊入口 |

## 7. 環境缺件與後續交接（`VOICE-E2E-TRAVEL-01`）

以下項目在本卡開發範圍外，維持未執行，交 `VOICE-E2E-TRAVEL-01` 於核准環境取證：

- 真實 LINE、Web Chat、Email webhook 驗簽憑證與投遞回執。
- 真實 DRTS Voice Gateway、PBX／SIP／WebRTC 媒體、錄音授權與真人轉接。
- 真實 RAGFlow 實例、固定 image digest、跨租戶 dataset 隔離與 holdout 延遲／成本量測。
- 真實供應商訂位、金流退款、OTA 發布帳號與生產環境 RPO／RTO 及現場 canary 流量證據。
- 正式部署環境的 OTel Collector／監控告警接線與現役舊入口 `RUNTIME` 零流量視窗取證。
