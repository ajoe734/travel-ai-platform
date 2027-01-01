# 統一文字與語音客服：分租戶放量、遙測、回復演練與舊入口退役手冊（UCV-12）

本文件是 `FV1-RECOVERY-CANARY` 的開發交付與操作程序，對應 `20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/collaboration/unified-conversation-implementation-tasks.md § UCV-12` 與 [ADR 0007](../adr/0007-canonical-inbound-conversation-projection.md)。備份還原、租約查核與舊入口逐項盤點以 [full-v1-recovery.md](./full-v1-recovery.md) 為準，本文只補放量開關、遙測與停止條件。

> [!IMPORTANT]
> 這是開發環境交付與隔離演練，不代表真實渠道、供應商或正式環境的放量已獲批准。真實整合與正式驗收由 `VOICE-E2E-TRAVEL-01` 承接。

## 1. 基線與既有成果

- 來源成果為 `d7c08681a24864feb38cf4175d9e4b0907a55367`，合併基線為 `dev` 的 `d9a28c0510aed18d6169f4d4422cda7addbf1ceb`，已含 DEV-20。
- 追溯 `FV1-RECOVERY`、`FV1-EXECUTION`、`ENG-09`、`ENG-12`、`AOH-06`、`AOH-08`、`AOH-10`、`OSS-02`，以及 `F10`、`F11`、`F12`、`V1-AT-028`、`V1-AT-032`、`V1-AT-044..045`、`V1-AT-048`、`V1-AT-051`、`V1-AT-055`、`UCV-AT-005..008`、`UCV-AT-011..012`。
- OSS-02：[canary.py](../../services/ops/canary.py)、[telemetry.py](../../services/ops/telemetry.py) 與 [cross_tenant_metrics.py](../../services/ops/cross_tenant_metrics.py) 只用 Python 標準函式庫及既有相依，沒有新增第三方元件、授權或費用。退出方式是停止掛上 `TelemetryHandler`，並把渠道設為 `DISABLED`。沒有資料表變更，不需資料回復。

### DEV 至 DEV-20 已合併成果盤點（不重做）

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
| DEV-20 | `d9a28c0`（#466） | 逾期停用租約的再停用、關閉與受權操作入口（[threads.py](../../services/application/threads.py)） | `recovery_drill` |

### 接續 `d7c0868` 時的整併

| 原狀 | 處理 |
| --- | --- |
| `CanaryGate` 只由測試建立，`http.py` 只攔截它的例外，正式入口沒有實際閘門 | 閘門併入 [ThreadRuntime](../../services/application/threads.py)，由 `Application` 的對話入口與 `run_thread_worker`（現行由 `Application.run_worker(..., operation="turn")` 承接）共用。刪除 `canary_gate.py` |
| 回退判定重寫了計數與識別碼規則 | 與 [retirement.py](../../services/ops/retirement.py) 共用 `count_blockers`、`is_identifier` |
| 回退計數由呼叫端填入 | `measure_unresolved` 由資料庫讀取，範圍見第 4 節 |
| 跨店觀測自成一種日誌格式 | 改為與其他 `*_metrics.py` 相同的結構日誌，統一由 `TelemetryHandler` 轉成 OTel 格式 |
| 收件、攔截與跨店次數沒有來源，須由呼叫端提供 | `TelemetryHandler` 由既有觀測 logger 依租戶彙總 |
| 未列入 `unknown_task_ids` 的 UNKNOWN 不會告警 | 未結任務一律由復原責任清單補入 |

## 2. 分租戶、分渠道開關

部署端把同一個登錄表讀取函式提供給 `ThreadRuntime(canary=...)` 與 `GatewayStore(canary=...)`。兩者共用 [canary.py](../../services/ops/canary.py) 的 `canary_open`，每次判定都呼叫它取得目前的 `CanaryRegistry`。登錄表不可變，變更時整份替換，所有副本須換到同一版本才算停寫。渠道由資料庫的 `channel_session` 或 `source_account` 決定，不採信請求或 provider 自報。

| 狀態 | inbound、reply、transfer | turn | 讀取、lease-evidence、transfer-evidence、claim、release、expire、close |
| --- | --- | --- | --- |
| 未登錄、`DISABLED`、環境不符 | 422 | 只接續未決收據 | 沿用既有授權 |
| `ENABLED`（須明確設定 `single_owner=True`） | 放行 | 放行 | 沿用既有授權 |
| `STOPPED` | 422 | 只接續未決收據 | 沿用既有授權 |

- 拒絕沿用既有契約 `422 CAPABILITY_UNAVAILABLE`。沒有設定 `canary` 時，只有 `MOCK` 測試組裝不設限，`SANDBOX` 與 `PRODUCTION` 一律關閉。`TEST` 租戶在對話 runtime 的環境代碼是 `MOCK`。
- **inbound 未放行時不寫入也不 ACK。** 轉送者須保留原事件，開放後以原 `source_event_id` 重送。轉送者沒有保留能力時，不可停這個渠道，須先改由既有入口接手。
- **turn 在每次重讀授權時重新判定。** 停寫後，同一 binding 沒有 `PENDING`、`UNKNOWN` 或 `ACCEPTED` 收據就不呼叫模型。有未決收據時移除全部提案，只能用 `receipt.lookup` 以原鍵查核。模型執行期間停寫，也不會再投遞回覆。已送往供應商的操作不會中斷，結果照常記錄。
- **語音閘道的即時工具呼叫**由 `GatewayStore` 判定，見下節。
- **轉接受理結果未落帳時**，`transfer-evidence` 僅以原鍵查核。`PRODUCTION` 租戶的可信路由與閘道會話均須為 `REAL_MEDIA_CARRIER`。掛斷或程序重啟後，仍可在授權有效時核對原會話與收據。層級、會話歸屬、傳輸或版本不一致時，結果維持未知，不補記也不重送。
- **接通與真人交還回覆遺失時**，`transfer_result` 與 `release` 僅在交接收據查核路徑比對向前一代的閘道會話狀態，一般操作（`ingest`、工具執行、續接、錄音、新轉接、`query_progress`、`correct` 與非接通狀態）仍維持原 `_current()` 檢查。接通重播以原操作鍵查回 `TransferRecord` 收據，交還重播以唯一且相符的 `human_owner_released` 回呼、原轉接之 `attempt_evidence`（含已驗證的接通證據）、`RETURN` 原始操作證據與當次五組證據重讀確認，僅補缺失的本機紀錄且不重送外部轉接或交還；交還後晚到的舊接通回報不倒退通話及 Thread 版本。
- 租約動作不受開關限制，停寫時仍可由真人接手、停用或關閉。停寫期間交還 AI 不會恢復 AI 回覆。

### 語音閘道的工具呼叫

通話中的工具提案不經 HTTP 入口，由 [gateway_store.py](../../services/voice/gateway_store.py) 套用同一開關。環境讀自資料庫的 `tenant`，渠道讀自 `channel_session`。

| 停寫時點 | 新提案、報價、知識查詢 | `receipt.lookup` |
| --- | --- | --- |
| 提案送達前（含未登錄、`DISABLED`、環境不符） | `ingest` 拋出 `CanaryClosed`，代碼 `CAPABILITY_UNAVAILABLE`。不占用業務鍵與 `call_id`，也沒有收據。恢復後以同一事件或同一業務鍵送出 | 放行，只以原鍵查核 |
| 前置檢查通過後、送出前 | 送出前重讀時擋下，本地受理整筆回滾，回報 `rejected` 與 `CAPABILITY_UNAVAILABLE`。原鍵先前已有收據時，讀回原收據 | 放行 |
| 已提交受理或已開始讀取 | 不中斷，結果照常記錄。供應商逾時仍為 `UNKNOWN` | 放行 |

- **競態中被拒的業務鍵有恢復限制。** Gateway 在前置檢查後已保留該鍵。同一 Gateway 程序內，即使恢復 `ENABLED`，以該鍵重送也只讀回舊的 `rejected`，不會送出。先以原鍵確認沒有受理紀錄，再於 Gateway 程序重建並重新驗身後以原鍵送出，或由已開放的文字渠道處理。不得換鍵重送。
- 其他例外仍記為 `UNKNOWN`，包括讀不到登錄表，須以原鍵查核。
- 轉接、交還、斷線續接與錄音不經此檢查。經 HTTP 發起的轉接仍由上表的 `transfer` 控制。

### 放量步驟（逐 tenant、逐 channel）

| 階段 | 範圍 | 進入下一階段的條件 |
| --- | --- | --- |
| 0 開發隔離 | 合成 `TEST` 租戶與隔離 PostgreSQL 16 | 本文第 6 節案例與 14 步演練在同一候選通過 |
| 1 單店單渠道 | `VOICE-E2E-TRAVEL-01` 核准的一店一渠道，其餘不登錄 | 單一 owner 已核定，收集器收得到該租戶紀錄，沒有停止條件，未決操作歸零 |
| 2 同店第二渠道 | 逐一增加渠道，共用 Thread 與 reply_lease | 跨渠道接續、交接與舊 AI 攔截正常，雙回覆為零 |
| 3 其他租戶 | 逐店重做階段 1、2 | 前一店完成觀測窗口並保留回退判定紀錄 |

### 停止條件

[evaluate_canary_alerts](../../services/ops/telemetry.py) 只產生告警，不會自行改開關。`stop_rollout=True` 時，值班人員須立即以 `stop_mutations` 產生新登錄表並替換。`UNKNOWN` 門檻預設 300 秒，由部署端依渠道調整。

| 告警 | 要求停寫 | 責任域 | 條件與處置 |
| --- | --- | --- | --- |
| `DUAL_REPLY_DETECTED` | 是 | `conversation_ownership` | AI 在非 `AI_ACTIVE` 租約回覆，或同一 epoch 有 AI 與真人回覆。保存事件與租約 |
| `CROSS_TENANT_REJECTION` | 是 | `tenant_isolation_boundary` | 領域層判定跨店參照。核查登入範圍與 RLS |
| `DUPLICATE_OPERATION_DISPATCH` | 是 | `execution_idempotency` | 同一業務操作有額外派送。查核原 `business_key` 與外部收據，額外派送不等於重複成交 |
| `UNKNOWN_OPERATION_OVERDUE` | 是 | `reconciliation_ops` | 任一 `UNKNOWN` 等待達門檻。維持停寫，以原鍵查核 |
| `OVERDUE_RECONCILIATION` | 是 | `reconciliation_ops` | 任務已過查核時間或期限 |
| `EXPIRED_EXECUTION_LEASE` | 是 | `reconciliation_ops` | 執行租約過期而任務未收尾 |
| `INBOX_EXCEPTION` | 是 | `ingress_projection` | 收件隔離、死信或異內容衝突 |
| `STALE_OWNER_EPOCH_FENCED` | 否 | `conversation_ownership` | 晚到回覆已被攔截。追查來源 |
| `SCOPE_DENIED` | 否 | `tenant_isolation_boundary` | 登入身分沒有該範圍。RLS 不揭露資源屬於他店或不存在，須人工判讀 |
| `STUCK_PUBLICATION` | 否 | `publication_delivery` | 發布逾時未決。依原鍵查核，不重送 |

## 3. OTel 相容遙測

部署端呼叫 `TelemetryHandler(export).attach()`，把既有觀測日誌、請求 span 與交易收據紀錄交給收集器。本卡只產生 OTel 相容結構，沒有內建網路匯出，也沒有接上任何收集器。

- `/v1/threads/*` 每次請求輸出一個 span，`trace_id` 是回應標頭 `X-Trace-Id` 去掉連字號，期間的日誌共用同一 trace。背景 `Application.run_worker`（含 `operation="turn"` 等五種受管工作）有自己的 trace。
- `canary_gate` 帶 `thread_id`、`channel_session_id`，並在已知時帶 `case_id`、`event_id`、`owner_epoch`。交易收據提交後的 `conversation_operation` 帶齊六個關聯欄位，`operation_ref` 與語音閘道一致，使用收據識別碼。
- 輸出一律再經 [logging.py](../../services/ops/logging.py) 白名單，值只接受單一識別碼。憑證、個資、音檔、錄音、逐字稿、提示詞與模型原文以 `[REDACTED]` 取代，未列入的欄位捨棄。路徑上只有標準 UUID 與已知動作會進入 span。
- 計數只涵蓋本程序，`drain(tenant_id)` 取走一個觀測窗口。多副本須由收集器彙總。`export_failures` 大於零表示觀測有缺口，不可用來證明零流量。INFO 日誌不是耐久稽核。

| 量測 | 來源 | 指標 |
| --- | --- | --- |
| 驗證與接續 | `measure_identity_link_metrics`、`observe_text_inbound` | `travel.identity_links`、`travel.inbound.continuation` |
| 重送與補送 | `observe_text_inbound`、`measure_delivery_metrics` | `travel.inbound.events`、`travel.delivery.dispatches` |
| 晚到攔截、雙回覆 | `observe_rejection`、`detect_dual_reply_anomalies` | `travel.reply_fence.rejections`、`travel.reply.dual_reply_anomalies` |
| 人工轉接 | `measure_transfer_metrics` | `travel.voice.transfers` |
| 重複操作 | `measure_operation_metrics` | `travel.operations.dispatches` |
| 跨店拒絕 | `observe_scope_rejection` | `travel.security.cross_tenant_rejections`、`travel.security.scope_denied` |
| UNKNOWN 等待 | `measure_reconciliation` | `travel.reconciliation.unknown_open_count`、`unknown_resolved_count`、`unknown_open_max_wait_seconds`、`unreadable_count` |
| 投遞延遲 | `measure_delivery_metrics` | `travel.delivery.valid_samples`、`latency_avg_seconds`、`observation_delay_avg_seconds`，沒有有效樣本時不輸出平均值 |

## 4. 停寫、復原與回退

備份、還原、租約查核與重播步驟依 [full-v1-recovery.md](./full-v1-recovery.md)。加入放量開關後的順序如下。

1. **停寫。** 以 `stop_mutations` 停止該租戶渠道並替換所有副本的登錄表。發布 worker 另以 `OperationPolicy.stopped_channels` 停止，兩者管理不同渠道，不能互相代替。舊入口不受本開關控制，須依原手冊逐一停止。
2. **查核。** 以 `measure_unresolved` 及 `incident_report` 清點，用原 `business_key` 查核 `PENDING` 與 `UNKNOWN`。對話交易可繼續以 `turn` 查核，投遞 `UNKNOWN` 由部署端以 `submit_customer_reply` 的 `reconcile_unknown` 補查。不得換鍵重送。計數範圍與須另查的項目見下表。
3. **還原與重播。** 只在已標記的隔離空庫演練。遷移、回填、投影重建與重播去重依原手冊，重播後事件、outbox、計費及通知不得增加。
4. **判定。** 以目前開關設定呼叫 `assess_rollback_readiness`。未決數依整個租戶計算，因為任務沒有對話渠道欄位，其他渠道的未決操作也會阻擋。

`measure_unresolved` 的計數範圍如下，任何一項不為零都會阻擋回退。

| 資料 | 計為 `pending` | 計為 `unknown` | 解除條件 |
| --- | --- | --- | --- |
| `recovery_backlog` 的任務、退款與通知 | 等待、排隊或已受理 | 結果 `UNKNOWN` | 原鍵查得結果並收尾。其餘未結任務計為 `in_flight` |
| 客戶回覆投遞 | 已要求但未派送 | 已開始但沒有紀錄，或 `UNKNOWN` 未補查 | 派送並取得結果，或以 `reconcile_unknown` 補查 |
| `voice_transfer` | `REQUESTED`、`RINGING` | `CONNECTED` 但缺供應商結果或通話未關閉，以及無法判讀的列 | 轉接為 `FAILED`，或 `CONNECTED` 且證據完整 |
| `inbox_event` | `RECEIVED`，不含通知回執 | — | 經原入口以原 `source_event_id` 重送並處理完成，成為 `PROCESSED` |

- 通知回執由重播器直接讀取，會一直停在 `RECEIVED`，未決與否看 `recovery_backlog` 的通知狀態。
- 執行結果與訂位回呼不受停寫影響，可直接重送。對話收件與投影在同一交易提交，正常不會留下 `RECEIVED`。停寫時對話入口會拒絕重送，若仍有這種殘留，維持 `BLOCKED` 並追查來源。
- 通話在轉接未決時先關閉，計數不會自行歸零，須取得供應商結果：
  - **未接通或已取消：** 以供應商回執經原轉接入口送入失敗。轉接記為 `FAILED` 並建立跟催，通話維持關閉，該筆不再阻擋。
  - **已接通或無法確認：** 正式入口拒收關閉後的接通結果。須向供應商查證真人是否接通，維持 `BLOCKED` 並向前修復。
  - **入口拒收失敗結果：** 通話授權已到期或撤銷，或 Gateway 程序重啟後不再持有該通話時，仍無法入帳，同樣維持 `BLOCKED`。停寫後先取得在途轉接的結果，再重啟 Gateway。
  - 任何情況都不得放寬授權，或直接改寫狀態來解除。
- 轉接接通後交還 AI 的通話，在關閉前也會阻擋，須先向供應商查證。
- **以下不在計數內，判定前須另查：** 隔離與死信收件（`operational_alerts` 的 `inbox_exceptions`，告警為 `INBOX_EXCEPTION`）、進行中的通話、媒體處理、回覆租約，以及客戶回覆以外的 outbox 積壓。步驟依[原手冊](./full-v1-recovery.md)的「排空並查原鍵」。計數歸零不代表這些項目已排空。

| 條件 | 結果 | 可執行 |
| --- | --- | --- |
| 未停寫，未決數不為零或缺少，相容性或外部成交未核實 | `BLOCKED` | 維持停寫並續查 |
| 已停寫且排空，但舊版不相容或外部已成交 | `FORWARD_FIX_REQUIRED` | 保留帳本，向前修復。禁止以舊備份覆寫 |
| 已停寫且排空，舊版相容且外部未成交 | `ROLLBACK_READY` | `registry.rollback` 改為 `DISABLED` |

判定後開關又有變更，`rollback` 會拒絕舊判定，須重新核對。

5. **恢復。** 解除停止條件並經原卡核准後，才以新的 `policy_version` 設為 `ENABLED`。停用期間被拒的收件由轉送者以原事件重送，操作以原業務鍵提出。

正式入口的 `ENABLED` → `STOPPED` → `DISABLED` → `ENABLED` 隔離演練見 [test_canary_thread_gate.py](../../tests/db/full_v1_recovery/test_canary_thread_gate.py)，四步各用不同的 `policy_version`。渠道與供應商為模擬，結果不得登錄為 `canary_recovery` 或 `real_channels`。

- 收件：`test_rolled_back_inbound_channel_reopens_with_new_version_and_redelivers_once`
- 操作：`test_operation_first_proposed_while_rolled_back_submits_once_after_reenable`

## 5. 舊入口退役盤點

2027-01-02 `FV1-RETIRE-DUPLICATES` 接續 `origin/dev@9ffb51b8`（含 `#624`、`#626`、`#629`–`#638`、`#641`、`#655`、`#667`、`#668`）實修與重查，完成下列內部重複路徑退役：

- 移除 `services/application/journey.py::Journey`、`Application._journey` 及 `create_application` 的獨立 `journey`/`booking`/`refunds` 合成注入參數；隔離據點改由 `services/application/channels.py::OfflineWorkspace` 經 `mock_workspace` 單一注入，並拒絕混用受管對話、旅客綁定或其他收件來源。受管工作詳情與 `trace` 皆經 `ThreadRuntime.work_trace`。
- 移除 `services/application/__main__.py::SameOriginWorkbenchWSGI` 及 `create_same_origin_workbench_wsgi`／`PhoneAcceptanceHarness` 的可偽造 `env` 參數；`allow_synthetic_login` 預設改為 `False`，無登入模式仍核對 `os.environ`、`127.0.0.1`、`offline` 與 `MOCK`。錯誤訊息不再輸出原始環境變數值。**模組路徑 `services/application/__main__.py` 暫予保留**，因範圍外檔案 `tests/db/full_v1_booking/test_demand_revision.py:16` 仍匯入 `services.application.__main__.create_dev_application`。
- `services/conversations/text.py` 移除重複的 `_NEXT_ACTION_BY_STATUS`（改由 `connectors.messaging.text` 匯入），改自 `services.conversations.inbound` 匯入 `_canonical_hash`，並整併 `apply_text_delivery_receipt` 重複的 `TextDeliveryResult` 分支。
- 工作台前端（`clients/full_v1/`）移除 `application(fetchSession, domains)` 的 `domains` 參數、`domainFor` 與兩處注入分支（僅保留網路邊界 `fetchSession`）；移除無畫面的五組舊群組 `quote`、`package`、`conversation`、`voice`、`aftercare`（連同 `journeys:offline` 放寬條件、`resolved_key`、`consent`）與四個零呼叫動作 `work.verify`／`work.report`、`decision.clarify`／`decision.alternative`；補齊 `thread` `header.revision` 守門與 `command()` 群組動作白名單；`threadActions` 改私有，移除未使用的 `Interaction.remember()`、`recheck-verify` 及分散分支；`mount(doc, ...)` 以 `WeakSet` 拒絕重複掛載；`Interaction` 的 `travelerMessageAllowed` 統一涵蓋 `submit`、`resend` 與 `#load`；`ERROR` 狀態明確提供 `canGoBack`。
- 測試呼叫端 `tests/full_v1/integration/session.mjs` 已遷至 `GET /v1/workbench/works/{id}/status`（`group: 'work'`），`tests/full_v1_interaction/interaction.test.mjs` 已移除所有假 `domains` 注入並改走 `thread`、`work`、`traveler`、`travelerWork`、`decision` 正式路徑。
- 以下舊外部／跨模組入口**目前不可退役，維持相容**：仍有直接 caller，且缺乏逐租戶、逐渠道現場 `RUNTIME` 零流量、零在途與 `PENDING`／`UNKNOWN` 清零證據。逐項取證與回復步驟見 [DEV-3 盤點](./full-v1-recovery.md#fv1-recovery-canary-dev-3舊入口退役前覆核)。

```bash
git grep -nE 'journeys|OfflineWorkspace|inbound_event|run_worker_tick|dispatch_due_notifications|VoiceContinuationRequested' -- clients services scripts
git grep -nE 'receive_(verified_text_inbound|inbound_message)|ingest_text_inbound|TextChannelAdapter|prepare_text_ai_reply_event|record_text_human_reply_event|apply_text_delivery_receipt|queue_customer_reply|VoiceService|VoiceGatewayBoundary|booking_confirmation|receive_asynchronous_media|verify_consent' -- services scripts
```

| 入口 | 直接與間接 caller（2027-01-02 重查） | 在途資料 | 遷移與回退依據 | 判定 |
| --- | --- | --- | --- | --- |
| `POST /v1/journeys/{work}/{action}` | **產品呼叫端**：`clients/full_v1/application.mjs` 僅餘客訴 `POST /v1/journeys/{id}/complain`（`travelerWork.reopen`、`work.follow-up`／`resolve`），已移除 `/trace` 與離線 `inquire`／`book`／`text`／`call`／`end`／`refund` 呼叫。**測試呼叫端**：`tests/db/full_v1_integration/test_application_journey.py` 與 `tests/full_v1/application/*` 直呼 HTTP（`session.mjs` 已遷至 `GET /v1/workbench/works/{id}/status`，不再是 `/v1/journeys` caller）。後端由 `http.py` → `channels.py` 的 `OfflineWorkspace.apply` 承接 | `work_event`、`inbox_event`、`voice_session`、`outbox_event` | 客訴入口保留；離線動作限合成 `TEST` 租戶與 `journeys:offline`。重播前重驗據點、權限與原 `Idempotency-Key` | 保留客訴與後端隔離測試端點；前端舊五組與 `/trace` caller 已歸零 |
| `services/application/__main__.py` | `scripts/run_full_v1.py` 及範圍外 `tests/db/full_v1_booking/test_demand_revision.py:16` | 無 | 須待跨範圍任務同步更新匯入後才能更名／移除模組路徑 | 暫留模組路徑，實作已去重 |
| `receive_inbound_message` | `channels.py`、`threads.py` 的 `_Ingress.persist_inbound`、`traveler.py`、`ingress.py` 的 `receive_verified_text_inbound` | `inbox_event`、`conversation_event` | 新入口仍委派它，依 `source_event_id` 與 `raw_hash` 去重 | 保留，核心函式 |
| `receive_verified_text_inbound` | `thread_channels.py`、`scripts/full_v1_recovery.py` | `inbox_event`、`conversation_event`、`outbox_event` | ADR 0007 的標準入口 | 保留，現行標準 |
| 文字回覆 `record_text_human_reply_event`、`queue_customer_reply` | 前者由 `threads.py` 的 `reply` 呼叫，後者見於測試與相容路徑 | `conversation_event`、`outbox_event`、`reply_lease` | 綁定 `owner_epoch`，回退前核對未派送回覆 | 保留。無靜態 caller 不等於零流量 |
| 語音 `VoiceService`、`VoiceContinuationRequested` | `channels.py`、`gateway_store.py`、`booking.py`、`continuation.py`、`__main__.py` | `voice_session`、`voice_transfer`、`outbox_event` | `0016_voice_transport`。斷線不取消未完成工作 | 保留，有直接 caller |
| `POST /v1/conversations/inbound` | `http.py` → `__main__.py` → `WorkbenchService` → `engine.py` 的 `process_inbound_event` | `inbox_event`、`execution_task`、`execution_attempt` | 這是執行結果回呼，不是旅客訊息，停寫時仍須保留以查核 | 保留，查核必要 |
| `run_worker_tick`、`dispatch_due_notifications` | `runtime.py`、`receipts.py`，由 `scripts/run_full_v1.py` 排程 | `execution_task`、`notification_condition`、`outbox_event` | 未裝配 `RecoveryWorker`，不能推定已停寫 | 保留，有直接 caller |

送人工覆核與正式下線前，部署端須以獨立清冊通過 [assess_retirement_inventory](../../services/ops/retirement.py)，並完成母卡 `VOICE-E2E-TRAVEL-01` 的 `canary_recovery` 現場證據。該函式只判定證據，不會刪除入口。

## 6. 驗收與證據對照（AI Collaboration Guide §0.7）

候選完整 SHA、hosted run、退出碼與通過、失敗、略過、未跑數記錄在 PR。本表不預填尚未取得的結果。

| 驗收項 | 修改位置 | `d7c0868` 的缺口 → 本版 | 驗證 | 未驗項 |
| --- | --- | --- | --- | --- |
| `telemetry` | `services/ops/telemetry.py`、`canary.py`、`cross_tenant_metrics.py`、`operation_metrics.py`、`logging.py`，`http.py` 的 `__call__` | OTel 紀錄沒有匯出接點，執行期計數沒有來源 → 既有 logger 統一彙總與轉換，同一請求共用 trace | `tests/full_v1/ops/test_canary_flags_and_telemetry.py`，以及 PG 案例 `test_canary_thread_gate.py` 核對實際收據的關聯欄位 | 真實收集器與告警管線 |
| `recovery_drill` | `services/application/threads.py`、`services/ops/canary.py` | 正式入口未呼叫閘門，回退計數寫死 → 四種新操作都受檢，計數由 PG 讀取 | PG 案例 `test_canary_thread_gate.py`（回退停用後再啟用的兩個案例見第 4 節）、`test_canary_rollout_recovery_drill.py`，連同既有 14 步、租約、通知與計費還原測試。舊資料遷移由 CI 的 `db-migration-lifecycle` 執行 | 本機沒有 PostgreSQL 16，PG 案例以 hosted CI 為準。演練的供應商與渠道均為合成 |
| `recovery_drill`，F1：轉接未決仍判定可回退 | `measure_unresolved` 沿用 `measure_transfer_metrics`，並計入 `RECEIVED` 收件。範圍見第 4 節 | `c822b7d` 對 `REQUESTED`、`RINGING` 回 `ROLLBACK_READY` → `BLOCKED`，直到 `FAILED` 或證據完整的 `CONNECTED` | PG 案例 `test_open_voice_transfer_blocks_rollback_until_terminal`、`test_unresolved_counts_received_inbox_until_processed`，離線案例 `test_unresolved_includes_transfers_without_trusted_terminal`。`ffcad47` 只加測試，用來在舊產品碼上重現 | 供應商轉接結果為合成 |
| `retirement_inventory` | 本文第 2、4、5 節、`services/ops/retirement.py` | 盤點停在 `ddd3d92` → 於 `d9a28c0` 重查 | `test_retirement.py`、`test_retirement_inventory.py` 與第 5 節命令 | 沒有現場 `RUNTIME` 零流量證據 |

### `DEV-FIX-2F105EA692F92339`：語音閘道停寫

原卡為 `VOICE-E2E-TRAVEL-01`，接回位置是第 7 節與該卡的 `canary_recovery`。基準 `a3de9f6b84e5940059c8cb3cd7816923494fb60e`。重現提交 `ace4d6d39d9667727af1a341472243f44fa542c7` 只加測試，產品碼與基準相同。候選 SHA、命令、退出碼與計數記錄在 PR。

| 驗收項 | 修改位置 | 基準 → 本版 | 驗證 |
| --- | --- | --- | --- |
| 停寫後不送出 | `GatewayStore.turn` | `STOPPED` 時仍呼叫供應商一次 → 零次 | 離線 `test_closed_channel_refuses_before_gateway_reserves_anything`，PG `test_closed_voice_channel_never_reaches_provider_and_resumes_once` |
| 拒絕不占用業務鍵，恢復後只送出一次 | 同上，在 `ingest_media_event` 之前判定 | 無閘門 → 同一事件恢復後送出一次 | 同上 |
| 停寫後以原鍵查核 | `GatewayStore.turn`、`execution` | 新行為 | 離線 `test_stopped_channel_still_looks_up_original_operation`，PG `test_stopped_voice_channel_reconciles_unknown_with_original_key` |
| 檢查後才停寫 | `GatewayStore.execution`、`TravelGateway._execute` | 無重讀 → 明確拒絕並回滾，其他例外仍為 `UNKNOWN` | 離線 `test_stop_after_admission_is_rejected_not_unknown`、`test_only_the_gate_is_reported_as_rejected`，PG `test_stop_after_admission_rolls_back_and_rejects` |
| 共用判定、租戶隔離與紀錄 | `canary_open` | 規則只在 `ThreadRuntime` → 兩個入口共用 | 離線 `test_thread_runtime_and_voice_gateway_share_one_decision`、`test_missing_registry_only_opens_mock`、`test_channel_and_environment_come_from_database` |

媒體傳輸、供應商與登入均為合成，沒有部署、撥號或啟用渠道。

### `DEV-FIX-DE5EEA8BEB3D1F41`：通話先關閉的轉接失敗

原卡為 `VOICE-E2E-TRAVEL-01`，接回位置是該卡 `canary_recovery` 的在途核對與回退步驟。規則、重現提交與逐項證據見[轉接契約](../../specs/full_v1/voice/transfer_followup.md#dev-fix-de5eea8beb3d1f41-通話先關閉的轉接結果)。`measure_unresolved` 沒有修改，計數由轉接的正式結果歸零。

### `FV1-RETIRE-DUPLICATES-DEV-4`：語音轉接及真人交還的原鍵查核與交易復原

原卡為 `FV1-RETIRE-DUPLICATES`。本子卡接回 `codex/fv1-application-integrated-draft` 中 `518359d3`、`c8170100`、`728093a49b9af974c504bc0243601e2697d73f69`（`c34a2418` 為同一增量）的語音轉接與真人交還差異，保留 Codex 作者紀錄及 `#574`（`8f930318`）的 `audio_available` API 與回歸，未合併工作台或受管錄音草稿。原母卡保留營運前置、`5316085f` 的最終入口遷移、整體 UI／J 回歸，以及真實渠道退役與 `canary_recovery` 條件。

依本節規則，候選完整 SHA、hosted `pr-fast` 與 `ci-full`（含 `db-repository-tests` 本檔 13 例）的 run／job ID、退出碼與通過／失敗／略過數記於 PR #602，本表不預填尚未取得的結果。`47a3fb29` 獨審退修後已將 `test_formal_thread_runtime_reconcile_after_hangup_restart_and_tier_check` 的 `ThreadRuntime(environment="TEST")` 修正為 `"MOCK"`（對齊 `conversation_repository.scope()`），並於 `test_handback_replay_rejects_wrong_actor_revoked_grant_and_cross_tenant` 補齊步驟 1（本機路由 admission 層拒絕 `admission identity changed`，未進資料庫；資料庫跨租戶證據攔截由步驟 2 驗證）與步驟 3（`return owner`／`unverified transfer handback`）之精確例外比對。

| 驗收項 | 原始碼依據與修改位置 | 舊版 `f54a7035` 重現 → 修正版結果 | 驗證方式與範圍 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 轉接原會話與媒體層級查核（`518359d3`） | `TravelGateway._verified_session`、`reconcile_transfer`、`GatewayStore._lock` | 舊版 `PRODUCTION` 接受非真實媒體層級且未先核對會話即查收據（4 例失敗）→ 須路由與閘道均為 `REAL_MEDIA_CARRIER` 且歸屬相符才補記；`47a3fb29` 修正 PG 案例 `ThreadRuntime(environment="MOCK")` | 模擬：`test_production_transfer_lookup_after_hangup_and_restart_requires_real_tier`、`test_transfer_lookup_rejects_mismatched_gateway_session_before_reading_receipt`；PG 測試：`test_formal_thread_runtime_reconcile_after_hangup_restart_and_tier_check` | 本機無 PostgreSQL 16；隔離 PG 實跑與完整 CI 由同 SHA hosted `ci-full`（`db-repository-tests`）驗證，run／job 與 13 例結果記於 PR #602 |
| 原鍵補記接通與交還後防倒退（`c8170100`） | `TravelGateway._handoff_session`、`_bridge_receipt`、`transfer_result` | 舊版接通提交失敗／回覆遺失回 `stale gateway binding` 或 `admission identity changed`，交還後舊接通重播失敗，空字串 `connected_ref=""` 誤穿透 → 以原操作收據補記一次且不倒退新世代，拒絕空白／非空不符之 `connected_ref` | 模擬：`test_bridge_replay_*`、`test_non_connected_transfer_rejects_connected_evidence`；PG 測試：`test_bridge_commit_failure_recovers_by_original_receipt_in_pg` | 同上；外部閘道為合成 `VoiceGatewayBoundary` |
| 真人交還交易復原與五組證據重讀（`728093a4`／`c34a2418`） | `TravelGateway._handback_receipt`、`release`、`GatewayStore.handback`、`_verify_resume` | 舊版 `test_handback_replays_once_with_the_same_human_and_fresh_reads[gateway-False]` 回 `PermissionError: stale gateway binding` → 閘道回覆遺失、提交前失敗與提交後回覆遺失均以唯一回呼與原轉接查核，重讀五組證據並保留一次 `RETURN`／`RESUME`；PG 錯誤身分與跨租戶例已補精確例外比對 | 模擬：`tests/full_v1/voice/test_gateway_handback.py`；PG 測試：`tests/db/full_v1_voice/test_gateway_handback.py`（步驟 1 驗本機路由 admission，步驟 2 驗資料庫跨租戶證據攔截，步驟 3 驗 `return owner`／`unverified transfer handback`） | 同上；不含真實電話與真實渠道流量 |
| 移除重複查核與保留 `#574` | `GatewayStore.handback` 統一走 `attempt_evidence()`（移除手寫 `SELECT 1 FROM voice_transfer`）；保留 `TravelGateway.query_progress(..., audio_available: bool)` | 統一收斂接通證據驗證，且 `_verify_resume` 嚴格檢查 `reads` 僅含五組鍵、`_handback_receipt` 檢查非空白字串 | 模擬：168 項（`test_travel_gateway.py` + `test_gateway_handback.py`，含 `#574` 全數回歸）通過 | 同 SHA 隔離 PG 實跑與完整 CI 由 hosted `ci-full` 驗證，結果記於 PR #602 |
| 操作說明與獨立 PG 回歸檔 | 本文第 2 節與本節；新增 `tests/db/full_v1_voice/test_gateway_handback.py`（未改 `test_travel_gateway_pg.py`） | 文件同步並覆蓋所有既有呼叫端（`threads.py`、`__main__.py`、`api_server.py`）；`47a3fb29` 退修項已於測試檔修正並補齊斷言 | 本機：`validate_repository.py`、非 DB 回歸與 PG `--collect-only`；hosted：`pr-fast`（`validate-fast`）與手動預跑 `ci-full`（`db-repository-tests`） | 真實供應商、逐租戶零流量、`UNKNOWN` 清零與 `canary_recovery` 保留於母卡 `FV1-RETIRE-DUPLICATES` |

## 7. 限制與後續交接（`VOICE-E2E-TRAVEL-01`）

- 語音閘道的即時工具呼叫自 `DEV-FIX-2F105EA692F92339` 起受同一開關控制。**此修正不在候選 `867d35bb051211f51088048266e9557c6a30ea83` 內。** 該候選的語音提案不受停寫控制，不得宣稱語音已停寫，也不得以本修正的測試結果作為該候選的驗收證據。收證工具會將此候選的 `VOICE` 放量收據列為 `voice_gate_not_in_candidate`，處理方式見第 8 節。
- 通話先關閉後仍可記錄轉接失敗，自 `DEV-FIX-DE5EEA8BEB3D1F41` 起生效。**此修正不在候選 `867d35bb051211f51088048266e9557c6a30ea83` 內。** 該候選遇到這種轉接會一直停在 `BLOCKED`，不得以本修正的測試結果作為該候選的驗收證據。若原卡改用含此修正的候選，七項驗收都須以新候選重新收證。
- 報價的需求版本核對自 `VOICE-E2E-TRAVEL-01-DEV-53`（`10a28bf6`，訂位）與 `VOICE-E2E-TRAVEL-01-DEV-54`（`541bb21d`，旅行社組合與語音確認）起生效。**這兩項修正不在候選 `867d35bb051211f51088048266e9557c6a30ea83` 內。** 依候選程式碼靜態核對，旅客改需求後，訂位舊報價仍可確認、核准與派送，舊組合仍可同意並向供應商詢價，改版後的新通話輪次也仍可替舊報價記下同意。[dev `541bb21d` 的同版重驗](../verification/full-v1-evidence/release-541bb21/README.md)不得登錄為該候選的 `release_matrix` 或 `canary_recovery`，也不得登錄為 `real_channels`。是否更換固定候選由原卡決定，更換後七項驗收都須以新候選重新收證。
- 舊旅程、訂位、工作台與發布入口不受本開關控制，依 [full-v1-recovery.md](./full-v1-recovery.md) 的既有方式停寫。
- 登錄表的儲存、多副本同步與變更授權由部署端提供，本卡沒有管理介面。
- 尚缺真實 LINE、Web Chat、Email 驗簽與回執，DRTS Voice Gateway、PBX、SIP、WebRTC 媒體與錄音授權，RAGFlow 實機，供應商、金流、OTA 帳號，正式環境 RPO／RTO，收集器接線，以及舊入口的現場零流量窗口。

## 8. 合併後收證與缺件報告（`VOICE-E2E-TRAVEL-01`）

[verify_travel_voice.py](../../scripts/verify_travel_voice.py) 只做離線核對，不撥號、不發訊，也不修改開關。欄位說明以 `--help` 為準。受測候選與驗證工具是兩個版本，分開記錄：

| 版本 | 取值 | 決定的內容 | 報告欄位 |
| --- | --- | --- | --- |
| 候選 SHA | 固定為原卡的 merge SHA `867d35bb051211f51088048266e9557c6a30ea83` | 部署與受測的版本。預期的 migration 與 RAGFlow release、映像摘要，由工具從此提交的 `db/migrations` 與 `deploy/ragflow/engine-pin.json` 讀取 | `candidate_sha` |
| 工具 SHA | 已獨立審查、CI 通過並合併的工具版本 | 驗收矩陣、收據欄位與檢查規則 | `tool_sha`、`tool_dirty` |

工具更新後不必改候選，但須以新的工具 SHA 重跑並重新記錄。收據的 `candidate_sha` 一律填候選 SHA，不填工具 SHA。

1. 在隔離環境部署候選 SHA。以 `component_versions` 固定 migration、部署元件、模型、供應商、Gateway 與 RAGFlow 映像，版本不符就停止。
2. 逐項取得測試租戶與帳號的書面授權，才可在隔離租戶實測渠道、語音、檢索、設計及實機操作。每列保存去識別收據。設計審查的 `design_review.receipt.review.conclusion` 照審查者的實際結論填寫，只有確實核准才填 `accepted`，大小寫與內容須完全相同。退回、附條件核准或其他文字會列為 `unaccepted_design`，須待條件解除並重新審查後才可改填。一般設計交付清單的結論仍可用自由文字，但不能直接當作驗收收據。
   `ragflow_measurements` 的十項門檻已於 2026-12-26 核准（由雲端對話轉達，見 [RAGFlow 實機量測報告](../verification/ragflow-live/README.md#十項門檻)與 [approved-thresholds.json](../verification/ragflow-live/approved-thresholds.json)；其中 `max_cost_per_1k_queries_usd` ≤ 15 為暫定且不含模型費用），計分時須以 `--thresholds docs/verification/ragflow-live/approved-thresholds.json` 帶入並摘錄報告。核准門檻不等於通過驗收：目前引用正確率與拒答率的參考值仍未達標，正式人工標註題庫、達標的正式量測、四項獨立演練與採用審查仍待完成。四項演練各留一筆獨立證據。計分也用工具 SHA 的 `scripts/ragflow_holdout.py`，候選提交內的舊版沒有輸出必要欄位。報告的引擎版本若與候選提交不同，會列為 `invalid_holdout_source`，須停止並查明。`pending_threshold_*` 與 `pending_adoption_review` 表示仍待人員決定，不得自行填值消除。欄位與通過條件見 [holdout 契約第 3.7 節](../../specs/full_v1/source_context/ragflow-holdout.md)。
3. 以同一候選 SHA 重驗發布矩陣。`release_items` 逐列填實際層級，未執行、模擬或只到資料庫的項目照實填寫，工具會列為缺件。
4. 前六項沒有缺件後，另取核准，再依第 2 節對單一租戶渠道放量，並依第 4 節演練停寫、核對、還原、回退與再啟用。結果填入 `rollout_steps`。工具不判定核准是否晚於前六項，由核准人核對前六項報告。
   - `stop_writes` 的 `observed` 恰填下列兩欄，計數期間都從停寫生效起算，不含停寫前已受理的操作。缺少任一欄或計數不符都列為 `invalid_observed`，不接受空物件。停寫前已受理操作的原鍵查核結果填在 `reconciliation`。

     | 欄位 | 內容 | 通過條件 |
     | --- | --- | --- |
     | `rejected_operations` | 停寫生效後實際送出並被拒的新操作數 | 正整數，須實際送出新操作來驗證 |
     | `dispatched_operations` | 同一段時間仍送達供應商的新操作數 | 整數零 |

   - 每次變更開關都用新的 `policy_version`。`approval`、`owner`、`stop_writes`、`rollback`、`reenable` 五步的版本須兩兩不同，沿用較早的版本會列為該步的 `reused_policy_version`。`monitoring` 沿用 `owner` 的版本，`reconciliation` 與 `restore` 沿用 `stop_writes` 的版本，不同則列為 `policy_version_mismatch`。版本須照登錄表的實際設定填寫，重複時應以新版本重做演練，不得只改收據。

   渠道為 `VOICE` 時，工具另從候選提交靜態讀取 `services/voice/gateway_store.py`，確認 `GatewayStore` 的 `turn` 與 `execution` 都直接或經 `_canary_open` 呼叫 `canary_open`。沒有呼叫、缺檔、讀不到或無法解析，都列為 `voice_gate_not_in_candidate`。其他渠道不做此檢查。
   - 出現此缺件時，停止該候選的語音放量，不得改填渠道或候選 SHA 來消除。固定候選 `867d35bb` 不含開關，屬於這種情形。改以其他渠道演練須重新核准並實際執行。若要放量語音，由原卡決定是否改用含開關的候選，改用後七項驗收都須以新候選重新收證。
   - 沒有此缺件，只表示候選含有開關呼叫，不證明停寫有效。仍須實測停寫後新提案不送出，並以原鍵查核未決操作。
5. 在工具 SHA 的乾淨工作樹執行下列命令。收據放在工作樹外，`EVIDENCE_DIR` 填絕對路徑。設計匯出檔若以本機檔案申報，須已包含在工具版本內。

```bash
CANDIDATE_SHA=867d35bb051211f51088048266e9557c6a30ea83
git fetch origin
git worktree add --detach ../travel-voice-tool "$TOOL_SHA"
cd ../travel-voice-tool
git cat-file -e "$CANDIDATE_SHA^{commit}"
python3 scripts/verify_travel_voice.py "$CANDIDATE_SHA" "$EVIDENCE_DIR/rows.json"
```

`git cat-file` 失敗表示本機沒有候選提交，先執行 `git fetch origin "$CANDIDATE_SHA"`。工具不連線補抓，也不會改用自己的工作樹代替。

| 退出碼 | 意義與處理 |
| --- | --- |
| 0 | 結構齊備，仍待獨立審查與外部驗收 |
| 1 | `gaps` 逐鍵列出缺件，補齊後重跑，不得改寫結果來通過。模擬收據也固定退出 1 |
| 2 | 清單無法解析，或讀不到候選提交、其基準檔或工具版本，原因在 stderr |

正式收證前確認 `tool_sha` 等於 `TOOL_SHA` 且 `tool_dirty` 為 `false`，並保存整份報告。`tool_dirty` 為 `true` 不影響退出碼，但該報告不得用於正式收證。

即使退出 0，`external_acceptance` 仍為 `external_pending`。收據真偽由獨立審查核對原始來源後，才以 `record-acceptance` 逐鍵回填，正式發布由人員決定。

| 驗收鍵 | 目前狀態 | 尚缺 |
| --- | --- | --- |
| `operational_acceptance_sha` | 待驗 | 候選 SHA 的部署紀錄，以及模型、供應商與執行環境版本 |
| `real_channels` | 待驗 | LINE、Web、Email、PMS、通知、金流的測試帳號與授權，OTA 是否適用的決定 |
| `native_voice_media` | 待驗 | DRTS Gateway 部署、測試門號或 SIP-PBX、WebRTC 撥測與錄音授權 |
| `ragflow_measurements` | 待驗 | 十項門檻已核准（見 [approved-thresholds.json](../verification/ragflow-live/approved-thresholds.json)，`max_cost_per_1k_queries_usd` 為暫定且不含模型費用），目前引用正確率與拒答率參考值未達標；仍缺 RAGFlow 實機與人工標註的正式題庫（語言、文件格式各至少兩種）、達標的正式量測、更新／撤回／故障降級／備份復原四項演練，以及採用審查 |
| `design_and_devices` | 待驗 | Google 設計成果、審查紀錄與實機操作 |
| `release_matrix` | 待驗 | 同版 60 列 V1、12 列 UCV、功能群、服務、故障與負向結果 |
| `canary_recovery` | 待驗 | 前六項完成後的另行核准、遙測收集器與單一渠道演練 |
