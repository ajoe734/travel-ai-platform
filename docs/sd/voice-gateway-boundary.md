# Voice Gateway 跨領域中立邊界規格（DRTS-VOICE-REUSE-01）

- 版本：2026-12-21（契約版本 `2026-12-21.v1`，媒體事件版本 `1.0`）
- 狀態：開發交付與離線契約／loopback 模擬驗證；**尚未**抽取 DRTS 上游套件、**尚未**接通真實電話／SIP／WebRTC 媒體或正式語音供應商。
- 上游固定參照（唯讀）：[`ajoe734/drts-fleet-platform` @ `5dc60feff7d3b0c087433b3a985906cf35c091de`](https://github.com/ajoe734/drts-fleet-platform/tree/5dc60feff7d3b0c087433b3a985906cf35c091de)
- Travel 基線：`dev` @ `bae6e8c98914518bf7d1b25fc92fc68311639d40`
- 相關任務邊界：本卡定義中立 Gateway API 邊界、雙 catalog 隔離實作與契約測試；Travel 對話整合交由 `FV1-VOICE-GATEWAY`；真實供應商／電信／端到端驗收交由 `VOICE-E2E-TRAVEL-01`。

## 1. 整合方式決策：獨立版本化 Gateway API（非套件抽取、非複製 worker）

依盤點結果，選擇**獨立版本化 Gateway API 邊界（`voice-gateway/v1`）**，明確標記 `extracted_upstream: false`、`production_enabled: false`：

1. DRTS `5dc60fef` 的 `@drts/contracts` 與 `@drts/voice-media-worker` 皆為 `private: true`，且 repo 根目錄無 `LICENSE` 檔案，無法合法宣稱已直接抽取並發布共用套件。
2. `voice-media-worker` 內有 349 處涉及 `dispatch`/`taxi`/`pickup`/`dropoff`/`fare`/`booking` 的領域耦合；若整份複製將形成長期分叉，違反 [跨專案重用盤點](https://github.com/ajoe734/travel-ai-platform/blob/20d55580c830a55f6616b92825ba7850fe0ca8d8/docs/architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md) 與 `UCV-08` 規定。
3. 本交付透過既有 [Connector SDK](../../connectors/base.py) 與 [IdempotencyStore](../../connectors/idempotency.py) 建立領域中立邊界 [connectors/voice_gateway/](../../connectors/voice_gateway/boundary.py) 及機器可讀契約 [specs/full_v1/voice/gateway/](../../specs/full_v1/voice/gateway/README.md)，維持 Travel 端對任何領域工具與外部供應商的隔離。

### 不宣稱事項

- **不宣稱**已從 DRTS 抽取或發布可安裝的共用 NPM／Python 套件。
- **不宣稱** DRTS 語音產品已 production-ready，或 Travel 已接通真實電話、SIP trunk、WebRTC、STT／TTS、即時 LLM provider 或錄音保存服務。
- **不宣稱**離線契約與合成 loopback 測試等同於正式電信／真媒體驗收。

## 2. DRTS `5dc60fef` 實碼、授權、Caller 與依賴盤點

以下逐檔依據 DRTS `5dc60feff7d3b0c087433b3a985906cf35c091de` 唯讀查核（詳見 [upstream-gaps.json](../../specs/full_v1/voice/gateway/upstream-gaps.json)）：

| 上游檔案（固定 SHA `5dc60fef`） | 可重用中立能力／設計 | 領域耦合／缺口 | 處置 |
| --- | --- | --- | --- |
| [`apps/voice-media-worker/package.json`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/package.json) | `node 22-alpine` 映像建置與 `pnpm deploy` 模式 | `private: true`；依賴 `@aws-sdk/client-s3` (`^3.1094.0`, Apache-2.0)、`@drts/contracts` (`workspace:*`) | 獨立服務 API 邊界；禁止複製整份 worker |
| [`apps/voice-media-worker/Dockerfile`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/Dockerfile) | 獨立容器部署、`/health` 檢查、port `3002` | 無正式 SBOM／映像 digest 交付 | 正式採用前固定映像 digest 並補 OSS-01 盤點 |
| [`apps/voice-media-worker/src/providers/native-voice/duplex-transport.ts`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/src/providers/native-voice/duplex-transport.ts) | `NativeAudioDuplexSession`、causal utterance、at-most-once `submitToolResultOnce`、diagnostic 事件 | 實碼尚缺具 `Authorization` header 的正式網路 WS client（`accountCapabilityVerified: false`） | 對應至 [media-event.schema.json](../../specs/full_v1/voice/gateway/media-event.schema.json) `1.0` |
| [`apps/voice-media-worker/src/media/output-fence.ts`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/src/media/output-fence.ts) | `outputEpoch`/`generation` 圍欄、XOFF `queued`/`sent` 分離、不從 `sent` 推論 `played`/`recorded` | 無直接領域耦合，但受制於 worker 內部型別 | 對應至 [media.py](../../connectors/voice_gateway/media.py) `PlaybackOutputFence` |
| [`apps/voice-media-worker/src/pbx/external-media-protocol.ts`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/src/pbx/external-media-protocol.ts) | Asterisk `22.6.0` `chan_websocket` `MEDIA_START`／`MEDIA_XON`／`MEDIA_XOFF`、`ulaw`/`alaw`、ptime `10/20/30` | 綁定 Asterisk 外部程序（GPL-2.0，透過 HTTP/WS 通訊） | 契約固定 `ALLOWED_PBX_CODECS` 與 `ALLOWED_PBX_PTIME_MS` |
| [`apps/voice-media-worker/src/server/media-worker-server.ts`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/src/server/media-worker-server.ts) | `/health`、`/ready`、`/drain`、`POST /sessions`、`POST /recording/finalize`、單次 grant TTL | 無 `tenant_id`/`catalog_id`/`conversation_thread_id` | 需上游補中立 admission 信封（`UPSTREAM-GAP-04`） |
| [`apps/voice-media-worker/src/server/internal-auth.ts`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/src/server/internal-auth.ts) | Timing-safe 驗證與 rotation window 設計 | 單一全域 `x-drts-internal-key` 無法隔離多呼叫端 | 列入 `UPSTREAM-GAP-03` |
| [`apps/voice-media-worker/src/server/voice-api-client.ts`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/src/server/voice-api-client.ts) | Tool execution 與 handoff/recording checkpoint 交互模式 | 硬編碼 `/callcenter/voice/*` 路徑與叫車資料型別 | 列入 `UPSTREAM-GAP-02`（禁止複製） |
| [`apps/voice-media-worker/src/providers/native-voice/shared-gate-bridge.ts`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/src/providers/native-voice/shared-gate-bridge.ts) | Barge-in 取消與截斷協調 | 綁定 `@drts/contracts` 19 個叫車工具 | 列入 `UPSTREAM-GAP-01` |
| [`packages/contracts/src/voice-agent-tools.ts`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/packages/contracts/src/voice-agent-tools.ts) | `TrustedExecutionContext`、`VoiceToolExecutionResult` outcome／error code 語意 | `VOICE_AGENT_TOOL_REGISTRY` 與 `VOICE_BASELINE_SYSTEM_INSTRUCTIONS` 屬叫車領域；依賴 `zod` (`^4.6.6`, MIT) | 不直接重用工具定義；以中立 schema 重建介面 |
| [`apps/voice-media-worker/src/server/pbx-recording-consent.ts`](https://github.com/ajoe734/drts-fleet-platform/blob/5dc60feff7d3b0c087433b3a985906cf35c091de/apps/voice-media-worker/src/server/pbx-recording-consent.ts) | 先播放告知音檔再取得 DTMF／語音同意證據的競態流程 | 綁定 Asterisk 與 DRTS API | 契約保留告知證據前置條件與拒錄可通話語意 |

### 授權審查發現

- DRTS 根目錄無 `LICENSE` 檔案，僅 `apps/api/assets/fonts/LICENSE`（字型授權），且所有相關套件皆標記 `private: true`。
- 狀態固定為 `INTERNAL_UNLICENSED_CLEARANCE_REQUIRED`：正式抽取套件或部署共用語音服務映像前，必須先取得跨專案書面授權與法務確認。
- 傳遞依賴：`@aws-sdk/client-s3` (`^3.1094.0`, Apache-2.0)、`zod` (`^4.6.6`, MIT)；外部獨立程序：`asterisk` (`22.6.0`, GPL-2.0，僅以 HTTP/WS 邊界通訊)。

## 3. 上游缺口清單（`UPSTREAM-GAP-01`～`07`）

完整機器可讀定義見 [upstream-gaps.json](../../specs/full_v1/voice/gateway/upstream-gaps.json)：

1. `UPSTREAM-GAP-01`：工具註冊表與系統提示詞硬編碼 DRTS 19 個叫車工具 → 需改為可注入 `CatalogManifest` / `ToolDefinition`。
2. `UPSTREAM-GAP-02`：`VoiceApiClient` 綁定 `/callcenter/voice/*` 與叫車前綴 → 需改為可注入 domain callback 與中立 `ToolExecutionRequest`/`ToolExecutionResult`/`CallbackEnvelope`。
3. `UPSTREAM-GAP-03`：單一全域 `x-drts-internal-key` → 需改為 per-caller／per-catalog scoped mTLS 或 OIDC token，綁定 `(tenant_id, catalog_id, admission_epoch)`。
4. `UPSTREAM-GAP-04`：`TrustedExecutionContext` 缺中立 `tenant_id`/`catalog_id`/`conversation_thread_id`/`case_id` → 需以中立信封補齊。
5. `UPSTREAM-GAP-05`：DRTS `apps/voice-media-worker/` 在 `5dc60fef` **完全無 WebRTC 實作** → 需上游新增或評估獨立 LiveKit bridge，並維持相同 `MediaEventEnvelope 1.0`。
6. `UPSTREAM-GAP-06`：缺正式網路 WS client 與真實 provider／SIP trunk 帳號驗收（`accountCapabilityVerified=false`，僅 `ari_loopback`）。
7. `UPSTREAM-GAP-07`：缺根目錄 `LICENSE` 與可發布套件封裝。

## 4. 部署、更新、回復、退出與 OSS-02 依據

| OSS-02 項目 | 說明 |
| --- | --- |
| 元件與固定版本 | `ajoe734/drts-fleet-platform` 唯讀參照 SHA `5dc60feff7d3b0c087433b3a985906cf35c091de`；Travel 端新增純 Python 標準函式庫＋既有 `jsonschema` 之 [connectors/voice_gateway/](../../connectors/voice_gateway/__init__.py)（無新增第三方套件） |
| 授權 | DRTS：`INTERNAL_UNLICENSED_CLEARANCE_REQUIRED`；本 repo 新增模組沿用專案自身原始碼；外部傳遞依賴見 §2 |
| 部署拓樸 | 開發／契約階段僅於離線進程內執行；未來正式整合採獨立容器服務（DRTS worker／Asterisk 與 Travel API 分離），僅透過版本化 HTTP/WS API 通訊，嚴禁共用資料庫 |
| 成本驅動因子（未虛構金額） | Asterisk/worker 常駐運算、SIP trunk 通話分鐘數、即時語音 LLM input/output audio tokens、物件儲存錄音容量與 egress；實際 TCO 待 `VOICE-E2E-TRAVEL-01` 取得正式負載與報價後填寫 |
| 更新與版本策略 | 以 `pinned_drts_sha` 與 `contract_version` (`2026-12-21.v1`) / `event_version` (`1.0`) 雙重鎖定；重大變更須升版並先跑雙 catalog 與媒體契約測試 |
| 回復與退出方式 | Travel 端 [VoiceGatewayBoundary](../../connectors/voice_gateway/boundary.py) 受四維 `CapabilityDescriptor` 守門（`production_enabled=False`）。異常時立即關閉 `voice.gateway.*` 能力開關或切換至既有 `services/voice/` 與文字客服；在途操作保留原 `business_operation_key` 與 `reconciliation_token` 先查核、禁止重送；移除此邊界不影響 Travel 既有 Case/Work/Order 主檔 |

## 5. 雙 catalog 隔離與媒體契約設計

### 5.1 `[dual_catalog]` 七面向隔離保證

同一 `VoiceGatewayBoundary` 實例可注入多個互斥 catalog（測試中以 `catalog_synthetic_alpha` / Tenant A 與 `catalog_synthetic_travel` / Tenant B 驗證）：

- **Session 隔離**：所有讀寫強制比對 `(tenant_id, catalog_id, voice_session_id)`。
- **Tenant 隔離**：`allowed_tenant_ids` 不可跨 catalog 重複綁定；模型參數夾帶 `tenant_id`、`catalog_id`、`owner_epoch`、`control_owner`、`confirmed` 等特權欄位一律在呼叫 executor 前拒絕。
- **Tool call 隔離**：僅允許呼叫所屬 catalog 宣告的工具，並嚴格驗證必填／允許參數；呼叫另一 catalog 工具回 `UNKNOWN_TOOL`。
- **Operation 隔離**：`IdempotencyStore` 作用域包含 `(tenant_id, catalog_id, environment, tool_name, business_operation_key)`；跨租戶查詢收據拒絕；同租戶同鍵異內容拋 `BUSINESS_KEY_CONFLICT`。
- **Callback 隔離**：各 catalog 擁有獨立 `callback_endpoint_ref` 與 sink；查詢與投遞嚴格過濾 `(tenant_id, catalog_id)`。
- **Recording consent 隔離**：強制獨立 `recording_policy_namespace`；須先具備告知播放證據才能 `GRANTED`（`DTMF` 或 `SPOKEN_ATTESTATION`）；拒錄／撤回不影響即時通話且 `manifest_ref=None`（`V1-AT-019`）。
- **Transfer / Handoff 隔離**：強制獨立 `transfer_queue_namespace`；等待人工期間阻擋 AI 寫入型工具（`HANDOFF_WAIT_ACTIVE`）；`BRIDGED_CONNECTED` 須附接通證據並遞增 `owner_epoch` 圍欄晚到 AI 回覆（`UCV-AT-005`）；`FAILED_NO_AGENT` 保留跟催責任（`V1-AT-018`）；斷線時保留 `HUMAN` 控制權；交還須附 `refreshed_state_ref` 並遞增 `owner_epoch`（`UCV-AT-008`）。

### 5.2 `[media_contract]` 分層標示與各環境缺件

`VerificationTier` 顯式區分三層證據，且非正式模式會拒絕 `REAL_MEDIA_CARRIER`：

| 層級 | 範圍 | 本卡狀態 |
| --- | --- | --- |
| `CONTRACT_UNIT` | JSON Schema、四維能力守門、grant 權威、雙 catalog 隔離、事件版本、replay/conflict、timeout→`UNKNOWN` | **已實跑通過** |
| `LOOPBACK_SIMULATION` | 合成 `PBX_ARI_EXTERNAL_MEDIA` 握手、`MEDIA_XOFF`/`MEDIA_XON`、barge-in 截斷圍欄、斷線重連 generation fence | **已實跑通過（純進程內合成，非真實 Asterisk）** |
| `REAL_MEDIA_CARRIER` | 真實 Asterisk ARI、SIP trunk、電信號碼、WebRTC signaling/ICE、即時語音 LLM provider、錄音物件儲存 | **未執行（缺正式環境／帳號／授權；交 `VOICE-E2E-TRAVEL-01`）** |

## 6. 追溯矩陣

| 來源／驗收鍵 | 對應契約或實作 | 測試覆蓋 |
| --- | --- | --- |
| `FV1-VOICE` / `ENG-10` / `F04` | [specs/voice/README.md](../../specs/voice/README.md)、[voice-gateway-boundary.md](voice-gateway-boundary.md) | 邊界對齊，不取代 `services/voice/` 持久化 |
| `FV1-REUSE` / `OSS-01` / `OSS-02` | [upstream-gaps.json](../../specs/full_v1/voice/gateway/upstream-gaps.json)、§2–§4 | `test_upstream_gaps_and_license_audit_pinned` |
| `AOH-01` / `AOH-03` / `AOH-06` / `UCV-01` / `UCV-08` | [gateway-boundary.schema.json](../../specs/full_v1/voice/gateway/gateway-boundary.schema.json)、[boundary.py](../../connectors/voice_gateway/boundary.py) | `test_dual_catalog_isolation.py` |
| `V1-AT-015` | `barge_in_truncated` + `PlaybackOutputFence` + 晚到 chunk 圍欄 | `test_barge_in_xoff_xon_playback_timing_and_late_chunk_fenced` |
| `V1-AT-016` | `ToolOutcome.PENDING` + `reconciliation_token` | `test_pending_outcome_and_replay_protection` |
| `V1-AT-017` | `disconnect_session` → `reconnect_session` + `business_operation_key` 重用原收據 + timeout → `UNKNOWN` | `test_disconnect_reconnect_generation_fence_and_idempotent_tool`、`test_timeout_records_unknown_and_never_retries` |
| `V1-AT-018` | `FAILED_NO_AGENT` 設 `followup_preserved=True` 並退出等待 | `test_transfer_no_agent_preserves_followup` |
| `V1-AT-019` | `DECLINED`/`REVOKED` 保持 `live_voice_allowed=True`、`recording_active=False`、`manifest_ref=None` | `test_recording_consent_isolation_and_declined_keeps_live_voice` |
| `V1-AT-058` | `confirmation_evidence_ref`、`owner_epoch` 與模型禁止傳入 `confirmed` | `test_tool_call_isolation_and_forbidden_privilege_keys`（口語同意完整資料庫驗收仍由 `services/voice/consent.py` 承接） |
| `V1-AT-059` | 四維 `CapabilityDescriptor` 與 `production_enabled=False` | `test_four_dimension_capability_gating`、`test_real_media_rejected_in_dev_and_webrtc_gap_fails_closed` |
| `UCV-AT-005` / `UCV-AT-007` / `UCV-AT-008` | `BRIDGED_CONNECTED` 接通證據、`owner_epoch` 遞增圍欄、`release_human_owner` 需 `refreshed_state_ref` | `test_transfer_isolation_handoff_wait_and_owner_epoch_fencing` |
| `UCV-AT-006` | 斷線重連不重送外部操作、以原鍵查回原收據 | `test_disconnect_reconnect_generation_fence_and_idempotent_tool` |
| `UCV-AT-009` | `transcript_retention_allowed` 與 `recording_active`/`manifest_ref` 分離 | `test_recording_consent_isolation_and_declined_keeps_live_voice` |

## 7. 交付與驗證證據表（依 `AI_COLLABORATION_GUIDE.md` §0.7）

執行環境：Linux 離線 VM，`Python 3.12.3`、`jsonschema 4.10.3`、`Node v24.22.3`；Travel 基線 `bae6e8c98914518bf7d1b25fc92fc68311639d40`。

| 驗收項／檢查 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `gateway_boundary` | [upstream-gaps.json](../../specs/full_v1/voice/gateway/upstream-gaps.json)、[gateway-boundary.schema.json](../../specs/full_v1/voice/gateway/gateway-boundary.schema.json)、[boundary.py](../../connectors/voice_gateway/boundary.py) | 新增中立邊界（原 repo 無此模組）→ 6/6 通過（0 fail / 0 skip） | `PYTHONPATH=. python3 -m unittest discover -s tests/full_v1/voice/gateway_contract -v`；exit 0（20/20 total, 0.037s, Python 3.12.3, jsonschema 4.10.3） | DRTS 根目錄無 `LICENSE`；正式抽取未執行；待 Codex 同 SHA 審查與 hosted CI |
| `dual_catalog` | [boundary.py](../../connectors/voice_gateway/boundary.py)、[test_dual_catalog_isolation.py](../../tests/full_v1/voice/gateway_contract/test_dual_catalog_isolation.py) | 新增雙 catalog 隔離 → 8/8 通過（0 fail / 0 skip） | 同上；exit 0（Python 3.12.3） | 僅記憶體契約實作，不含 PostgreSQL RLS 測試 |
| `media_contract` | [media-event.schema.json](../../specs/full_v1/voice/gateway/media-event.schema.json)、[media.py](../../connectors/voice_gateway/media.py)、[test_media_contract.py](../../tests/full_v1/voice/gateway_contract/test_media_contract.py) | 新增 native duplex 媒體契約 → 6/6 通過（0 fail / 0 skip） | 同上；exit 0（Python 3.12.3） | 未跑真實 Asterisk/SIP/WebRTC/供應商；交 `VOICE-E2E-TRAVEL-01` |
| 語法與 repo 完整性 | 新增檔案全數位於 4 個授權 `write_scopes` | 初次實跑發現 `boundary.py` 漏匯入 `TrustedExecutionContext`（7 errors）→ 補匯入後 20/20 通過 | `python3 -m py_compile ...` exit 0；`python3 scripts/validate_repository.py` exit 0（12 sources / 952 links / 5 JS）；`python3 scripts/eng09_preflight.py --env-file .env.example --example` exit 0；`python3 scripts/check_secret_hygiene.py` exit 0 | 離線 VM 無 `pytest` 執行檔與 PostgreSQL 16；`pytest tests --ignore=tests/db`、`db-migration-lifecycle` 與 `db-repository-tests` 由 PR 推送觸發之 hosted CI 執行 |
| 既有回歸 | [test_conversation_event.py](../../tests/full_v1/contracts/test_conversation_event.py)、`tests/prototype-regression.cjs`、`tests/workbench_frontend_test.cjs` | — | `unittest` 8/8 exit 0；prototype 18/18 exit 0；workbench 11/11 exit 0（Node v24.22.3） | Node VM 模擬非瀏覽器 E2E |
