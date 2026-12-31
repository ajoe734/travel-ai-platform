# RAG-ENGINE-01：RAGFlow `v1.1.0` 整合契約與隔離規格

- 任務：`RAG-ENGINE-01`（`UCV-09`、ADR 0008、`16-oss-adoption-and-integration.md` §10、`17-cross-project-reuse-and-progress-audit.md` §5）
- 規劃參考：`20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/collaboration/unified-conversation-implementation-tasks.md` § UCV-09
- 相關交付與固定元件：
  - 版本固定模組：[connectors/ragflow/pin.py](../../../connectors/ragflow/pin.py)
  - 隔離同步連接器：[connectors/ragflow/ingestion.py](../../../connectors/ragflow/ingestion.py)
  - 隔離部署與拓撲：[deploy/ragflow/engine-pin.json](../../../deploy/ragflow/engine-pin.json)、[deploy/ragflow/docker-compose.isolated.yml](../../../deploy/ragflow/docker-compose.isolated.yml)、[deploy/ragflow/docker-compose.dedicated-tenant.yml](../../../deploy/ragflow/docker-compose.dedicated-tenant.yml)、[deploy/ragflow/gcp-topology.json](../../../deploy/ragflow/gcp-topology.json)
  - OSS-02 清冊與 SBOM：[docs/architecture/oss-inventory/ragflow/README.md](../../../docs/architecture/oss-inventory/ragflow/README.md)、[source-manifests.cdx.json](../../../docs/architecture/oss-inventory/ragflow/source-manifests.cdx.json)
  - 維運與復原手冊：[docs/operations/ragflow.md](../../../docs/operations/ragflow.md)
  - 離線 holdout 評分契約：[ragflow-holdout.md](ragflow-holdout.md)
  - 既有來源治理契約：[README.md](README.md)（`FV1-SOURCES`）
  - 檢索與同步整合層：[connectors/ragflow/retrieval.py](../../../connectors/ragflow/retrieval.py)（接回 `RAG-ENGINE-01-DEV-2` PR #300 並升級固定 `v1.1.0`）、[connectors/ragflow/__init__.py](../../../connectors/ragflow/__init__.py)、[services/source_context/ragflow_sync.py](../../../services/source_context/ragflow_sync.py)
  - 隔離與整合測試：[tests/full_v1/source_context/test_ragflow_retrieval.py](../../../tests/full_v1/source_context/test_ragflow_retrieval.py)、[tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py](../../../tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py)、[tests/full_v1/source_context/test_ragflow_sync_unit.py](../../../tests/full_v1/source_context/test_ragflow_sync_unit.py)、[tests/db/full_v1_source_context/test_ragflow_isolation.py](../../../tests/db/full_v1_source_context/test_ragflow_isolation.py)

## 1. 固定引擎版本（`engine_pin`）

- 正式 release：`infiniflow/ragflow` `v1.1.0`（commit `43ee1ef65c11b15f6979c7a487fed7cc47a3da98`，published `2026-12-07T11:54:31Z`，授權 `Apache-2.0`）。
- 映像摘要：`infiniflow/ragflow:v1.1.0@sha256:98de5858713e8194747a555876b4eaceb66af961f21926fe510948bcb325e1fc`（`linux/amd64` `sha256:e469f9b718d006ca22c92cb8dc6e030a60ca59896411c697797c8d09ffd80b47`、`linux/arm64` `sha256:1367a1be5b5cc0197fc2be9680ab608d6e7f8ffa3265acb1d700edc944bd8ba2`）。
- 所有相依映像皆鎖定版本標籤與 `@sha256:` 摘要，禁用 `latest` 與 `nightly`；預設文件引擎採 OpenSearch `3.9.0`（`Apache-2.0`），避免 Elastic License 2.0 / SSPL 疑慮。
- 不啟用 `sandbox-executor-manager`、不暴露管理 Web UI（80/443）、不使用 RAGFlow chat／agent completion 取代 Travel 主 LLM。

## 2. 租戶隔離與 PostgreSQL 權威結構（`dataset_isolation`）

於 `services/source_context/install.sql` 保留既有 `context_fact` 與 `context_dependency`，新增兩張強制 RLS 表：

1. `ragflow_tenant_dataset`：
   - 紀錄 `(tenant_id, instance_id, dataset_id, isolation_mode, credential_ref, base_url, embedding_model, active)`，並以 `CHECK` 強制 `instance_id`、`dataset_id`、`credential_ref` 為無前後空白之非空字串。
   - 新增 `IMMUTABLE STRICT` 函式 `normalize_ragflow_base_url(text)`（與 `connectors/ragflow/pin.py::normalize_ragflow_base_url` 逐項等價，拒絕非 `http(s)`、空白／控制字元／`\?#%`、帳密或空 userinfo、IPv4-mapped IPv6、前導零 IPv4／埠號與 `.`/`..`/`//` 路徑；統一 scheme／host 小寫、去 DNS 尾端單一點、去預設埠 `:80`/`:443`、壓縮 IPv6 與移除路徑尾端斜線），並強制 `CHECK (base_url = normalize_ragflow_base_url(base_url))`（對 `app_role` 授權 `EXECUTE`）。
   - `UNIQUE (instance_id, dataset_id)`、`UNIQUE (base_url, dataset_id)` 與 `UNIQUE (tenant_id, instance_id, dataset_id, base_url)` 防止不同租戶或同租戶以不同 `instance_id` 別名重複登記同一實體 dataset，並支援同步表 4 欄複合外鍵綁定；同一 `instance_id` 僅能對應單一正規化 `base_url`。
   - **正規化端點不可變**：`UPDATE` 禁止變更已登記之正規化 `base_url`（`RAGFLOW_ENDPOINT_IMMUTABLE`、`ERRCODE 23514`）；等價正規化變體（大小寫、尾端斜線、預設埠、展開 IPv6）仍正規化回 `OLD.base_url` 可正常通過；憑證輪替（`credential_ref`）與停用（`active = false`）仍可原地更新；端點遷移必須停用舊 mapping 並另建新 mapping。
   - `isolation_mode = 'DEDICATED_INSTANCE'` 時，局部唯一索引 `ragflow_dedicated_instance_unique`、`ragflow_dedicated_credential_unique` 與 `ragflow_dedicated_endpoint_unique` 強制保證高敏感租戶之實例、憑證參照與正規化端點皆不可共用。
   - 同實體端點不同 `dataset_id`（兩側皆為 `DEDICATED_DATASET`）合法共用；不同實體端點可合法使用同名 `dataset_id`。
   - RLS：`SELECT` 限有效 `store_membership`；`INSERT`/`UPDATE` 限 `MANAGER`。
   - **同據點同實例只能使用一個 `credential_ref`**，由正式入口保證，資料表沒有對應的約束：
     - `register_tenant_dataset` 在 `INSERT` 前鎖定並讀取本據點在該實例的全部登記（含已停用）。任一筆的參照與傳入值不同即拋 `PermissionError`，不寫入登記或稽核，訊息不含任何參照。不同據點或不同實例不比對。
     - `rotate_tenant_credential_ref` 共用同一個 `ORDER BY dataset_id FOR UPDATE` 查詢，在同一交易更新全部登記。
     - `reconcile_tenant_credential_refs` 處理參照已彼此不一致的登記，例如曾以 SQL 直接改寫的舊資料。登記與輪替遇到這種情況仍一律拒絕：
       - 限 `MANAGER`。呼叫端須提供該實例全部登記（含已停用）的 `dataset_id` 與目前參照，並指定唯一的目標參照。入口不判斷哪一個參照正確。
       - 以同一個查詢鎖列後逐筆比對。缺少、多出或任一參照不符即拋 `PermissionError`，不更新登記，也不寫入稽核，訊息不含任何參照。
       - 登記原本已一致時拒絕，並指向 `rotate_tenant_credential_ref`。
       - 成功時在同一交易收斂全部登記，寫入一筆 `RAGFLOW_CREDENTIAL_RECONCILE`，內容為實例、修復前各 dataset 的參照、目標參照與筆數。更新筆數與對照表不符即拋 `RuntimeError`，由呼叫端交易回滾。
     - 三者都先取得列鎖，再取得觸發器的 advisory lock，因此同據點的操作不會互鎖。
     - 觸發器只在單列內排序 advisory lock。修復時各列的目前參照不同，跨列取鎖的順序可能與共用實例的其他據點相反，因此修復會在更新前以相同的鍵公式，依鍵值順序一次取得全部所需的鎖。修改 `guard_ragflow_tenant_dataset_isolation` 的鍵公式時，必須同步修改 `_lock_reconcile_keys`。
     - 尚無登記時沒有列可鎖，首次並行登記只由 `StoreSession.command` 的據點命令鎖序列化。略過該鎖時不保證只有一種參照。
     - 參照相同時，重複登記與專屬實例衝突仍由資料庫以 `UniqueViolation`（`23505`）拒絕。
2. `ragflow_document_sync`：
   - 紀錄來源對應、穩定操作識別與檢索範圍：`source_id`、`revision`、`instance_id`、`dataset_id`、`base_url`（`CHECK (base_url = normalize_ragflow_base_url(base_url))`）、`operation_key`（`UNIQUE (tenant_id, operation_key)`）、`upload_state`（`DISPATCHING`/`UPLOADED`/`UNKNOWN`/`FAILED`）、`metadata_synced`（`boolean`）、`parse_state`（`NOT_REQUESTED`/`DISPATCHING`/`SCHEDULED`/`UNKNOWN`/`FAILED`/`DONE`）、`parse_attempt`（`integer NOT NULL DEFAULT 0 CHECK (parse_attempt >= 0)`）、`reconcile_version`（`bigint NOT NULL DEFAULT 0 CHECK (reconcile_version >= 0)`）、`ragflow_document_id`（`UPLOADED` 狀態前可為 `NULL`）、`store_id`、`channel`、`service_id`、`language`、`purpose`、`source_context_purpose`、`visibility`、`source_mode`（`local`/`web`）、`snapshot_verified`（`boolean`）、`snapshot_size`（`integer` 正整數或 `NULL`）、`source_uri`、`source_hash`（SHA-256）、`document_name`、`approval_id`、`approved_at`、`effective_from`、`effective_until`。
   - 紀錄索引狀態與刪除傳播：`index_state`（`PENDING`/`INDEXED`/`LAGGING`/`FAILED`/`WITHDRAW_PENDING`/`DELETED`）、`indexed_dataset_id`、`indexed_document_id`、`indexed_document_name`、`indexed_source_uri`、`indexed_source_hash`、`indexed_source_revision`、`indexed_revision`、`indexed_at`、`revoked_at`、`delete_requested_at`、`deleted_at`、`delete_receipt`；並以 `CHECK` 約束強制：
     - `(upload_state = 'UPLOADED') = (ragflow_document_id IS NOT NULL)`；
     - `parse_state <> 'NOT_REQUESTED'` 或 `metadata_synced = true` 或 `parse_attempt > 0` 時，必已 `upload_state = 'UPLOADED'` 且 `ragflow_document_id IS NOT NULL`；
     - `parse_state IN ('DISPATCHING', 'UNKNOWN')` 時，`parse_attempt >= 1`；
     - `reconcile_version > 0` 時，必已 `upload_state = 'UPLOADED'` 且 `ragflow_document_id IS NOT NULL`；
     - `index_state = 'INDEXED'` 時，`upload_state = 'UPLOADED'`、`metadata_synced = true`、`parse_state = 'DONE'`、`snapshot_verified = true`、`reconcile_version >= 1`、`ragflow_document_id` 與全部 8 個 `indexed_*` provenance 欄位均不可為 `NULL`。
   - `UNIQUE (instance_id, dataset_id, ragflow_document_id)` 與 `UNIQUE (base_url, dataset_id, ragflow_document_id)` 防止跨租戶或跨別名文件識別碰撞。
   - 外鍵強制綁定 `(tenant_id, source_id, revision) -> source_version`、`(tenant_id, instance_id, dataset_id, base_url) -> ragflow_tenant_dataset` 與 `(tenant_id, approval_id) -> approval_record`；`ragflow_document_sync_endpoint_guard`（`guard_ragflow_document_sync_endpoint`）強制 `UPDATE` 不得變更 `(tenant_id, instance_id, dataset_id, base_url, operation_key)`。
   - 混合模式與實體端點隔離：除 `UNIQUE (base_url, dataset_id)`、`UNIQUE (tenant_id, instance_id, dataset_id, base_url)` 與 `ragflow_dedicated_{instance,credential,endpoint}_unique` 局部唯一索引外，由 `SECURITY DEFINER` trigger `guard_ragflow_tenant_dataset_isolation` 於雙向 `INSERT`／`UPDATE` 先正規化 `NEW.base_url`、拒絕原地變更正規化 `base_url`（`RAGFLOW_ENDPOINT_IMMUTABLE`），再依排序後之 `DISTINCT` `pg_advisory_xact_lock`（涵蓋 `NEW` 與 `OLD` 的 `credential_ref`、`instance_id`、`base_url`）防止並行競態與死結，強制阻止：同正規化 `(base_url, dataset_id)` 重複登記、同一 `instance_id` 混用不同 `base_url`，以及 `DEDICATED_INSTANCE` 與任何其他租戶或模式共用同一 `instance_id`／`credential_ref`／正規化 `base_url`（兩租戶皆採 `DEDICATED_DATASET` 且同端點不同 `dataset_id`，或不同實體端點同名 `dataset_id` 時合法放行）。
   - RLS 與授權：`ragflow_source_index_allowed`（`SECURITY DEFINER`）供檢索端（含 `VIEWER`）複核 `allow_derivation = true` 而不暴露 `source_consent`；`SELECT` 僅對 `traveler_visible` + `guest_terms` 開放給一般成員，其餘限 `MANAGER`/`OPERATOR`；`INSERT`/`UPDATE` 一律限 `MANAGER`。
   - `services/source_context/uninstall.sql` 依外鍵反向順序移除 `ragflow_document_sync`、`ragflow_tenant_dataset`、`context_dependency`、`context_fact` 與四個新增函式（含 `guard_ragflow_document_sync_endpoint()` 與 `normalize_ragflow_base_url(text)`）。

### 來源同步與撤回傳播規則

- `RagflowIngestionConnector` 沿用 `connectors.base.Connector` 四維度能力檢查（`knowledge.sync` / `SideEffect.WRITE`）；`ragflow_sync` 讀、寫、對帳、撤回與重試刪除皆強制核對 `ragflow_tenant_dataset` 登記之 `instance_id`、`dataset_id`、`base_url`、`credential_ref` 與 `isolation_mode`，並核對 `ragflow_document_sync.base_url` 與現行登記端點及計畫／connector 端點完全一致（`synced_base_url`）；不符即拒且零外送，絕不將撤回改送新端點或誤記 `DELETED`。
- 同步前置驗證：驗證 `source_allowed(..., 'DERIVE')`、`context_fact` 涵蓋目標渠道／服務／有效期間，以及未撤銷／未取代且 `payload_hash` 完全相符的 `approval_record`（`build_sync_approval_payload` 明確納入 `source_mode` 與 `actual_source_uri`）。
- 同步、對帳、撤回與重試刪除一律採多段式 `StoreSession` 交易邊界：TX1 提交上傳／撤回意圖（`DISPATCHING`／`WITHDRAW_PENDING`）→ 連線 `IDLE` 執行上傳與 `PATCH` → TX2 於送出 `POST /chunks` 前耐久提交 `metadata_synced=true` 與 `parse_state='DISPATCHING'` → 連線 `IDLE` 觸發／對帳解析 → TX3 重開 `session.command(scope)` 複核身分後回寫結果（期間若已撤回絕不覆寫為 `PENDING`；交錯對帳不得將 `UNKNOWN`/`UPLOADED`/`SCHEDULED`/`DONE`/`INDEXED` 降級或遺留無效狀態）。
- 解析狀態機：
  - `trigger_parse=False` 上傳並完成 `PATCH` 後標記 `metadata_synced=true, parse_state='NOT_REQUESTED', index_state='LAGGING'`（不得誤標 `PENDING`）；後續 `trigger_parse=True` 精準送出一次 `POST /chunks` 轉 `SCHEDULED/PENDING`，再呼叫回 `ALREADY_SYNCED` 零外送。
  - `POST /chunks` 遇 `504`／逾時／回應遺失／缺 `code` 或本地崩潰時維持 `parse_state='DISPATCHING'/'UNKNOWN'`；重試先 `GET /documents?id=...` 對帳：官方 `v1.1.0` `docs[].ingestion_status`（或舊版 `run` 相容欄位）正規化為 `CREATED`/`SCHEDULED`/`RUNNING`（舊 `1`）收斂 `SCHEDULED`、`COMPLETED`（舊 `DONE`/`3`）收斂 `DONE`（均不得再次解析）；`STOPPING`、未啟始 `UNSTART`、未知狀態、缺 `docs`、`504`、`TimeoutError` 維持 `UNKNOWN`（不得重送）；僅明確失敗（`code!=0`、HTTP `400`、遠端 `FAILED`/舊 `FAIL`/`4`/`STOPPED`/舊 `CANCEL`/`2`）轉 `FAILED` 並允許重試一次 `POST /chunks`。
  - 每次解析送出（`NOT_REQUESTED`/`FAILED` → `DISPATCHING`）前必須耐久遞增 `parse_attempt`（同時維持穩定不變的 `operation_key`）；`commit_source_document_sync_result` 與 `commit_document_index_reconcile_result` 鎖列（`FOR UPDATE`）後必須核對 `operation_key` 與 `parse_attempt`，拒絕任何舊次解析或對帳回寫（回 `STALE_RESULT_IGNORED`，不修改既有 `parse_state`、`parse_attempt` 或 `index_state`）。
  - 每次 `reconcile_document_index` 的 TX1（`prepare_document_index_reconcile`）與 `RECONCILE_PARSE` 的 TX1（`prepare_source_document_sync`）於 `FOR UPDATE` 鎖列後皆耐久遞增 `reconcile_version` 作為單調一次性 fencing token；TX2（`commit_document_index_reconcile_result` 及 `commit_source_document_sync_result` 的 `RECONCILE_PARSE` 分支）必須同時核對 `operation_key`、`upload_state`、`ragflow_document_id`、`parse_attempt` 與 `reconcile_version`（`>= 1` 且與當前資料列相等），寫入 `INDEXED`、清除 provenance 或完成 `RECONCILE_PARSE` 時再次遞增消費該 token（早退清除或 `UPLOADED` 列之 sync 狀態轉移亦同步遞增既有 `reconcile_version > 0`），拒絕同一 `parse_attempt` 的過時 `DONE` 覆寫較新停用判定、過時 `RECONCILE_PARSE` `FAILED` 覆寫較新 `STOPPING`/`UNKNOWN`、重播已完成 plan 或過時並發對帳（一律回 `STALE_RESULT_IGNORED`，保留 `LAGGING` 與空 `indexed_*`），同時保留穩定 `operation_key` 並允許後續新鮮合法對帳恢復 `INDEXED`。
- 首次外部上傳即以綁定 `operation_key` 之遠端檔名（`build_remote_document_name`）與 `X-Idempotency-Key` 外送；遇逾時／回應遺失／本地崩潰轉 `DISPATCHING`／`UNKNOWN`，重試先呼叫 `list_documents` 嚴格對帳：僅確證 `meta_fields.operation_key` 或精確匹配綁定遠端檔名之未標記文件可命中。單次清單缺席（含引擎明確回報查無此檔名）或同名異件一律維持 `UNKNOWN`／`WITHDRAW_PENDING`（`REMOTE_DOCUMENT_NOT_CONFIRMED`），禁止重送、改寫、刪除或宣稱已刪；唯一例外是 `upload_state='FAILED'` 的撤回，見下方撤回規則；已 `PENDING`/`INDEXED` 且已排程解析之相同版本重跑冪等回傳 `ALREADY_SYNCED`。
- 對帳（`reconcile_document_index`）嚴格核對 `snapshot_verified=true`、遠端 `status`（`1`）、綁定遠端檔名、快照長度（`size`）／`content_sha256`（不得採信無雜湊證據之遠端 `source_type='web'/'url'` 即時抓取）與完整 15 欄 `meta_fields`（含 `operation_key`、`tenant_id`、`store_id`、`source_id`、`revision`、`source_revision`、`source_mode`、`source_uri`、`source_hash`、`channel`、`service_id`、`language`、`purpose`、`source_context_purpose`、`visibility`）；缺失、停用或漂移時清除 8 欄 `indexed_*` 並設為 `LAGGING` 禁止引用。
- 專屬租戶部署覆寫（`deploy/ragflow/docker-compose.dedicated-tenant.yml`，需 Compose v2.26.0+）以 `ports: !override` 替換共用 `9380` 並同步覆寫 `ragflow-api.MYSQL_DBNAME` 與 `mysql.MYSQL_DATABASE` 為 `rag_flow_<tenant>`。
  - 秘密只有一個來源：各租戶自己的 env 檔。`MYSQL_PASSWORD`、`OPENSEARCH_PASSWORD`、`MINIO_PASSWORD`、`REDIS_PASSWORD` 與 `RAGFLOW_CONNECTOR_KEY` 任一項缺少，或與其他租戶相同，即拒收。
  - 不得宣告或掛載 `secrets` 檔案。`v1.1.0` 不讀取掛載檔，掛載後只會讓人誤以為租戶已有獨立金鑰。
- 部署網路契約（由 `pin.py::validate_compose_network_exposure` 驗證，共用與專屬部署皆適用）：
  - 只有 `ragflow-api` 同時接上 `ragflow-internal` 與 `ragflow-host`，並只發布一個 `127.0.0.1` 連接埠。其他服務僅在 `ragflow-internal`，不得發布連接埠或使用 `network_mode`。
  - `ragflow-internal` 必須為 `internal: true`。`ragflow-host` 必須為 `bridge` 且關閉 IP masquerade。兩者都不得引用外部既有網路。
  - `ragflow-api` 的 `dns` 必須恰為 `127.0.0.1`。否則接上 `ragflow-host` 後，Docker 內建 DNS 會從宿主代查公開網域。服務名稱解析不受影響。
  - 專屬租戶的兩個網路須各自命名為 `ragflow-net-<tenant>` 與 `ragflow-host-<tenant>`，名稱缺少或重複即拒收。
- `ragflow-api` 須等待 `opensearch` 為 `service_healthy`，並設 `required: false`，使未啟用 `opensearch` profile 的部署仍可解析。
- 建立 dataset 使用 `v1.1.0` 契約 `parse_type: 1` + `parser_id`（不送 1.x 已拒收之建立期 `chunk_method`）。
- 嵌入模型一律使用引擎清單顯示的完整名稱，建立、接回與登記都用同一個值：
  - 非內建模型為 `模型@實例@供應商`，內建模型為 `模型@Builtin`。模型名稱可含斜線與 `@`，因此由右側切分。
  - `create_dataset` 與 `resolve_created_dataset` 收到省略實例或格式不完整的名稱時拋出 `ValueError`，不送出請求。`v1.1.0` 建立時其實接受省略實例的名稱，但會改用名為 `default` 的實例，清單則顯示三段式，建立後就無法以原名稱確認。
  - `register_tenant_dataset` 只記錄名稱，不向引擎查證，仍接受舊登記使用的兩段式名稱。呼叫端須傳入與接回時相同的完整名稱。
- 建立 dataset 的結果不明時，連接器不自動重送，改以兩個唯讀方法確認。兩者都只送一次 `GET /api/v1/datasets?name={name}`，沿用 `timeout_seconds` 與既有錯誤分類：
  - `find_datasets_by_name(name)`：只有 `SUCCEEDED` 是確定的答案，`reason` 為 `DATASET_FOUND`、`DATASET_NAME_AMBIGUOUS` 或 `DATASET_NOT_FOUND`。逾時、5xx、授權或引擎錯誤、格式錯誤與滿一頁（100 筆，可能不完整）都是查詢未確認，不得當成查無。
  - 共用實例的 API key 看得到其他租戶的 dataset，引擎比對名稱也不分大小寫。因此名稱不完全相同的項目一律捨棄，不寫入結果；相同者只保留識別、名稱、嵌入模型與文件數。
  - `resolve_created_dataset(name, embedding_model=...)`：名稱唯一、嵌入模型的完整名稱完全相同且沒有文件時才回傳 `dataset_id`，否則回 `FAILED`。模型、實例或供應商任一不同，或清單顯示的名稱無法辨識時，都回 `EMBEDDING_MODEL_MISMATCH`，比對區分大小寫。它不登記，也無法得知 dataset 是否已屬於其他租戶；重複歸屬由 `register_tenant_dataset` 與資料庫唯一約束阻擋。
  - `v1.1.0` 依名稱查無 dataset 時回 HTTP 200、`code` 0 與空清單，與依檔名查詢文件不同。同名重複建立會改名為 `名稱(1)` 並回報成功。兩者都已實測。
- `type=web` 來源先經 `validate_external_web_url` 阻擋非 `http(s)`、認證內嵌、loopback／private／link-local／metadata IP，並強制 `source_uri == web_url` 且必須提供與 `source_hash` 一致之已驗證快照 `content_bytes`；缺少驗證快照一律拋 `UnverifiedWebSnapshotError`／`PermissionError` 零外送。已驗證快照改走 multipart 檔案上傳（不送 `?type=web` 讓遠端自行即時抓取未核實內容）。
- `type=local` 上傳核對 `sha256(content_bytes) == source_hash`，不符即拒。
- 更新 metadata 與停用使用 `PATCH /api/v1/datasets/{dataset_id}/documents/{document_id}`；觸發／停止解析使用 `POST`／`DELETE /api/v1/datasets/{dataset_id}/chunks`；`get_document_status` 與 `list_documents` 統一於 connector 層正規化官方 `v1.1.0` `docs[].ingestion_status`（權威優先於舊版 `run`；若 `ingestion_status` 鍵存在且非 `null`，絕不回退至 `run`），映射規則為：`COMPLETED -> INDEXED`、`UNSTART`/`CREATED`/`SCHEDULED`/`RUNNING -> PENDING`、`STOPPING`/`STOPPED -> LAGGING`、`FAILED -> FAILED`、未知／空值／非法型別一律映射 `UNKNOWN`／`LAGGING`（絕不判完成），並保留舊版 `run` 相容（`DONE`/`3 -> COMPLETED`、`UNSTART`/`0 -> UNSTART`、`RUNNING`/`1 -> RUNNING`、`CANCEL`/`2 -> STOPPED`、`FAIL`/`4 -> FAILED`）。`RECONCILE_PARSE`、`RECONCILE_UPLOAD` 與 `reconcile_document_index` 全路徑共用該正規化結果：`RECONCILE_UPLOAD` 與 `reconcile_document_index` 遇 `STOPPING`、未知遠端狀態、`UNSTART`（既有狀態非 `NOT_REQUESTED`/`SCHEDULED`）或既有 `parse_state != 'NOT_REQUESTED'` 時查核不確定（`504`／逾時等），一律將 `parse_state` 轉為 `'UNKNOWN'` 並原子保證 `parse_attempt >= 1`（符合 `install.sql` CHECK），清除舊 `FAILED` 以阻止直接 `POST /chunks` 並強制下次 `sync_source_document(trigger_parse=True)` 先 `GET` 查核（`RECONCILE_PARSE`）。
- 撤回時：先於資料庫寫入 `governance.withdraw` 並將 `ragflow_document_sync` 標為 `revoked_at` 與 `index_state='WITHDRAW_PENDING'`（立即阻擋檢索），再依序呼叫 `PATCH enabled=0` 與 `DELETE /api/v1/datasets/{dataset_id}/documents`。刪除遇逾時或 5xx 回傳 `DISABLED_DELETE_FAILED` 或 `FAILED`（絕不假報刪除成功）。`v1.1.0` 逐筆刪除失敗時只記錄並略過，仍回 `code` 0（上游 `internal/service/document/document_crud.go` 的 `DeleteDocuments`），所以刪除回報成功後一律再以文件識別查詢引擎：明確查無此識別才結案為 `DELETED`；文件仍在（`REMOTE_DOCUMENT_STILL_PRESENT`）或查詢未確認（`DELETE_UNCONFIRMED:*`）時維持 `WITHDRAW_PENDING`，`retryable=true`。撤回、`retry_pending_delete` 與還原後對帳共用此規則。前次刪除已生效但回應遺失時，重試的停用請求會得到引擎回覆 `can't find this document`；僅此訊息可結案為 `DELETED`（`REMOTE_DOCUMENT_ALREADY_ABSENT`），其他停用失敗仍維持 `WITHDRAW_PENDING`。**已成交承諾（`order_terms`）與稽核依據（`historical_evidence`）不受撤回影響。**
- 撤回沒有 `ragflow_document_id` 的紀錄時，`withdraw_source_document` 與 `retry_pending_delete` 先以綁定遠端檔名查一次清單，再依 `upload_state` 判定：

    | 清單結果 | `upload_state` | `index_state` | `reason` | `retryable` |
    | --- | --- | --- | --- | --- |
    | 沒有歸屬相符的文件 | `FAILED` | `DELETED` | `UPLOAD_NEVER_ACCEPTED_CONFIRMED` | `false` |
    | 沒有歸屬相符的文件 | `DISPATCHING`／`UNKNOWN` | `WITHDRAW_PENDING` | `REMOTE_DOCUMENT_NOT_CONFIRMED` | `true` |
    | 查詢失敗、逾時或其他錯誤訊息 | 任一 | `WITHDRAW_PENDING` | `RECONCILE_LIST_*` | `true` |

  - 「沒有歸屬相符的文件」包含引擎以 `code` 102 回報查無此檔名，判定條件見下方還原後對帳。同步重試（`RECONCILE_UPLOAD`）、撤回、`retry_pending_delete` 與還原後對帳共用 `_reports_document_absent`。
  - `FAILED` 表示引擎已明確拒絕上傳，所以查無文件即可結案，`ragflow_document_id` 維持 `NULL`。`DISPATCHING` 與 `UNKNOWN` 的文件可能稍後才出現，不得結案。
- 還原舊備份後對帳（`reconcile_deleted_document`，限 `MANAGER`）：引擎還原到撤回之前的備份時，`DELETED` 紀錄對應的文件會重新出現，而 `retry_pending_delete` 對 `DELETED` 紀錄不送任何請求。此入口逐筆處理：
  1. TX1 鎖列核對角色、狀態、dataset 與端點邊界，記下 `deleted_at` 與 `delete_receipt`。
  2. 交易外以遠端檔名呼叫 `list_documents`，用 `_match_remote_documents_for_reconcile` 確認歸屬，並與紀錄中的 `ragflow_document_id` 比對。
  3. TX2 鎖列複核。唯一相符才轉回 `WITHDRAW_PENDING` 並清空 `deleted_at`，再由 `retry_pending_delete` 停用及刪除。`revoked_at` 全程保留，檢索持續阻擋。
  - 回傳的 `engine_cleared=true` 才表示已確認引擎內沒有該文件；`index_state='DELETED'` 只是平台紀錄。

    | 清單結果 | `reason` | `engine_cleared` | `retryable` |
    | --- | --- | --- | --- |
    | 查無此檔名，或只有識別不同的同名異件 | `REMOTE_DOCUMENT_ABSENT` | `true` | `false` |
    | 唯一相符，已停用並刪除，且複查查無此識別 | `OK` | `true` | `false` |
    | 唯一相符，停用時引擎回報查無此識別 | `REMOTE_DOCUMENT_ALREADY_ABSENT` | `true` | `false` |
    | 唯一相符，刪除回報成功但文件仍在 | `REMOTE_DOCUMENT_STILL_PRESENT`，紀錄留在 `WITHDRAW_PENDING` | `false` | `true` |
    | 唯一相符，刪除回報成功但複查失敗或逾時 | `DELETE_UNCONFIRMED:*`，紀錄留在 `WITHDRAW_PENDING` | `false` | `true` |
    | 唯一相符，停用或刪除失敗 | 失敗原因，紀錄留在 `WITHDRAW_PENDING` | `false` | `true` |
    | 查詢失敗或逾時 | `RECONCILE_LIST_*` | `false` | `true` |
    | 多筆相符 | `AMBIGUOUS_REMOTE_DOCUMENT` | `false` | `false` |
    | 相符文件的識別與紀錄不同 | `REMOTE_DOCUMENT_ID_MISMATCH` | `false` | `false` |
    | 識別相同但歸屬不符，或紀錄無識別而只有同名異件 | `REMOTE_DOCUMENT_OWNERSHIP_MISMATCH` | `false` | `false` |
    | 查詢期間紀錄已被另一次執行更新 | `STALE_RECONCILE_RESULT_IGNORED` | `false` | `true` |

  - `v1.1.0` 依檔名查無文件時不回空清單，而是回 HTTP 200、`code` 102 與 `you don't own the document <檔名>`（上游 `internal/handler/document.go` 的 `ListDocuments`）。只有檔名完全相同的此訊息視為查無文件，其他錯誤一律為未確認。
  - 紀錄已是 `WITHDRAW_PENDING` 時直接交由 `retry_pending_delete` 接續。每次對帳寫入 `RAGFLOW_DOC_DELETED_RECONCILE_PREPARE`，查過清單的另寫 `RAGFLOW_DOC_DELETED_RECONCILE`，內含先前的刪除時間與回執。
- 來源更新後，被取代的舊版以 `withdraw_source_document(..., withdraw_governance=False)` 從引擎清除。此參數不撤回來源治理，新版維持 `INDEXED` 且可查詢。題庫已在新版索引時更新，清除舊版可明示 `require_index_change=False`，未提供通知也未明示時會拒絕執行。

## 3. 共用檢索契約與安全邊界（`retrieval_contract`）

- 文字與語音渠道共用單一唯讀 `knowledge.search` 入口，呼叫 RAGFlow `POST /api/v1/retrieval`。
- `v1.1.0` 檢索請求固定帶出：
  - `keywords_similarity_weight = round(1.0 - vector_similarity_weight, 6)`（與 `vector_similarity_weight` 總和為 `1.0`）。
  - `knn_top_k`（相容 `top_k`）。
  - `include_knowledge_compilation: false`（排除未綁定單筆來源證據之彙編產物）。
- 模型與呼叫端**不得**指定或覆寫 `tenant_id`、`dataset_id(s)`、`kb_id(s)`、`document_id(s)`、`metadata_condition`、`filter`、`store`、`channel`、`purpose`、`source_context_purpose`、`visibility`、`api_key`。
- 不可信文件內嵌指令（prompt injection）僅作純文字片段處理，不可改寫查詢範圍、授權、確認狀態或工具呼叫。
- 即時交易事實（`LIVE`：`price`、`availability`、`inventory`、`payment`、`redemption`、`refund`、`order_status`）一律由正式 API／connector 查詢，禁止由 RAG 回答。
- 逾時、5xx、連線錯誤或索引落後一律回傳 `UNKNOWN` 且 `fallback_used=false`；**嚴禁**自製分段、embedding、BM25 或向量備用管線。
- 引擎以非 0 `code` 回報錯誤時，回傳 `UNKNOWN`／`RAGFLOW_API_ERROR`，`retryable=false`。唯一例外是 `code` 102 且整段訊息符合 `v1.1.0` 實測的文件引擎連不上格式，此時 `retryable=true`。引擎訊息不寫入檢索結果或日誌。

## 4. Holdout 評測接回（`holdout_runner`）

- [scripts/ragflow_holdout.py](../../../scripts/ragflow_holdout.py) 新增 `build_observation_entry_from_retrieval` 與 `build_observations_from_retrieval_outcomes`，將檢索結果 payload 轉換為可匯入之觀測 JSON。
- 預設 `source_kind="synthetic"`，強制報告標記 `synthetic_only: true` 與 `live_acceptance_eligible: false`；`build_observations_from_retrieval_outcomes` 與 `evaluate_holdout` 對照權威固定 `RAGFLOW_V1_1_0_PIN`（`v1.1.0` + `sha256:98de5858...`），異版或異摘要不得列為本版 `live_acceptance_eligible: true`（`engine_pin_matched: false`）。

## 5. 需求與驗收追溯

| 追溯項目 | 對應契約與證據 | 本卡狀態與限制 |
| --- | --- | --- |
| `FV1-SOURCES` / `F02` / `V1-AT-004..008` | `services/source_context/{install,uninstall}.sql`、`services/source_context/ragflow_sync.py`、`order_terms`／`historical_evidence` 保留規則 | 離線／SQL 與編排單元測試完成；PG 實測由 hosted CI `db-repository-tests` 執行 |
| `FV1-REUSE` / `OSS-01` / `OSS-02` | [docs/architecture/oss-inventory/ragflow/README.md](../../../docs/architecture/oss-inventory/ragflow/README.md)、`source-manifests.cdx.json`、`deploy/ragflow/*` | Manifest 級 SBOM 與 8 筆 GHSA 核對完成；容器 OS/二進位 Trivy/Syft 掃描交 `VOICE-E2E-TRAVEL-01` |
| `FV1-SCOPE` / `F11` / `V1-AT-050..052` | `ragflow_tenant_dataset`／`ragflow_document_sync` RLS 與局部唯一索引、`MANAGER` 寫入限制、`traveler_visible`／`guest_terms` 分流、`tests/db/full_v1_source_context/test_ragflow_isolation.py` | 離線單元與跨租戶零洩漏測試通過；PG RLS 實測交 hosted CI `db-repository-tests` 執行 |
| `AOH-01` / `AOH-04` / `F01` / `UCV-AT-010` / `UCV-AT-012` | 共用唯讀 `knowledge.search`、文字／語音同範圍同引用、`RAGFLOW_V1_1_0_PIN`、`ragflow_holdout.py` 橋接 | 完整真實文字／語音跨渠道 E2E 與真實模型／TCO 量測交 `VOICE-E2E-TRAVEL-01` |
