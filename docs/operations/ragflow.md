# RAGFlow `v1.1.0` 隔離部署與維運手冊

- 對應任務：`RAG-ENGINE-01`（`[engine_pin]`、`[dataset_isolation]`）
- 機械設定：
  - [deploy/ragflow/engine-pin.json](../../deploy/ragflow/engine-pin.json)
  - [deploy/ragflow/docker-compose.isolated.yml](../../deploy/ragflow/docker-compose.isolated.yml)
  - [deploy/ragflow/docker-compose.dedicated-tenant.yml](../../deploy/ragflow/docker-compose.dedicated-tenant.yml)
  - [deploy/ragflow/.env.example](../../deploy/ragflow/.env.example)
  - [deploy/ragflow/gcp-topology.json](../../deploy/ragflow/gcp-topology.json)
- 安全與授權清冊：[docs/architecture/oss-inventory/ragflow/README.md](../architecture/oss-inventory/ragflow/README.md)

> [!CAUTION]
> 本手冊描述目標 GCP staging／production 拓撲與作業流程。**禁止在開發／Supervisor VM 上啟動 `docker compose` 或常駐服務**；實際部署與實測由 `VOICE-E2E-TRAVEL-01` 執行。

## 1. GCP 拓撲與網路隔離

- **零公開 IP**：RAGFlow API（`9380`）僅掛載於內部負載平衡器／Private VPC subnet，管理 Web UI（`80`/`443`）與 `sandbox-executor-manager` 預設關閉且不納入部署藍圖。
- **服務間最小權限**：僅允許 Travel API service account 透過 VPC 防火牆連線 TCP `9380`；Cloud NAT 僅放行已核准之 embedding／rerank 模型端點出站。
- **Compose 部署的連線路徑**：Travel API 與 RAGFlow 同主機時，連線到發布埠 `127.0.0.1:9380`（`RAGFLOW_HTTP_PORT`）；專屬租戶使用各自的 `TENANT_RAGFLOW_HTTP_PORT`。
  - 只有 `ragflow-api` 接上 `ragflow-host` 網路，資料庫、文件引擎、物件儲存、快取與佇列都只在 `internal: true` 的 `ragflow-internal`。
  - `ragflow-host` 關閉 IP masquerade，容器主動連外時收不到回應。這不會擋下送出的封包，正式主機仍須以 VPC 或主機防火牆限制出站。
  - `ragflow-api` 的 `dns` 設為 `127.0.0.1`，使容器無法解析公開網域；服務名稱仍可解析。移除此設定後，Docker 會從宿主代為查詢，查詢內容可藉此流出。
  - 需要連到外部模型端點時，須另行核准出站路徑，不得直接開啟 masquerade。
- **Docker Compose 最低版本為 `v2.26.0`**（兩種部署共用）：`ragflow-api` 以 `required: false` 等待 OpenSearch。此欄位自 `v2.20.2` 支援，而 `v2.26.0` 起使用的 compose-go 才明確容許選用的相依服務未啟用（[compose-go #609](https://github.com/compose-spec/compose-go/pull/609)），較舊版本沒有驗證。隔離主機實測版本為 `2.38.2`。
- **高敏感租戶實體拆分（`DEDICATED_INSTANCE`）**：
  - 使用 [docker-compose.dedicated-tenant.yml](../../deploy/ragflow/docker-compose.dedicated-tenant.yml)配合 `TENANT_ISOLATION_ID` 與獨立 `TENANT_RAGFLOW_HTTP_PORT`：以 `ports: !override` 替換 base 檔共用 `9380` 避免雙租戶埠衝突，同步覆寫 `ragflow-api.MYSQL_DBNAME` 與 `mysql.MYSQL_DATABASE` 為 `rag_flow_<tenant>`，並配置獨立內部網路（`ragflow-net-<tenant>`）、獨立對宿主網路（`ragflow-host-<tenant>`）、獨立 volume（含 `ragflow-kvrocks-<tenant>` 與 `ragflow-nats-<tenant>`）。
  - **每個租戶各用一份 env 檔**，由 `docker compose -p ragflow-<tenant> --env-file <檔案>` 帶入，密碼與 `RAGFLOW_CONNECTOR_KEY` 都不得與其他租戶相同。`pin.py::validate_dedicated_tenant_compose_pair` 會拒收相同的值。
  - **不要掛載金鑰檔。** `v1.1.0` 只從環境變數讀取秘密。舊版部署檔掛載的 `tenant_crypto_key` 與 `tenant_ragflow_api_key` 從未生效，已移除；若曾依舊檔部署，租戶實際使用的是 env 檔內的 `RAGFLOW_CONNECTOR_KEY`，請確認各租戶不同。
  - Travel 使用的 API key 由引擎啟動後建立，存入 Secret Manager 並以 `credential_ref` 登記，不傳入 RAGFlow 容器。
  - 資料庫層由 `ragflow_tenant_dataset` 的 `DEDICATED_INSTANCE` 局部唯一索引與混合模式 trigger（`guard_ragflow_tenant_dataset_isolation`）強制保證高敏感租戶之實例與憑證參照不可與其他租戶共用（含混合 `DEDICATED_INSTANCE` / `DEDICATED_DATASET` 雙向插入與更新）。
- **相依服務啟動與健康檢查契約（兩種部署共用）**：
  - **Kvrocks**：`apache/kvrocks:2.16.0` 預設監聽 `6666` 且未啟用 `requirepass`，亦不展開設定檔環境變數或接受 `--requirepass`。部署藍圖掛載 [kvrocks-entrypoint.sh](../../deploy/ragflow/kvrocks-entrypoint.sh) 並以 `user: "0:0"` 啟動，於容器啟動時將 `REDIS_PASSWORD` 與 `KVROCKS_PORT=6379` 渲染至 `/var/lib/kvrocks/kvrocks.conf`（`umask 077`），healthcheck 顯式以 `REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli -h 127.0.0.1 -p 6379 ping | grep -qx PONG` 驗證正確憑證通過、錯誤或缺少憑證失敗。
  - **NATS**：`nats:2.14.2`（`FROM scratch`）無 `/bin/sh` 與 `wget`，且 `nats-server` `v2.14.2` 未實作 `--health-check` CLI 旗標。部署藍圖固定官方 `nats:2.14.2-alpine3.22@sha256:952d157e28d5394a211229bd57a7b37ff9f184e58e2c8486a08fa909fd254e32`（同版 `nats-server` 二進位），以 `-js -sd /data --http_port 8222` 啟用 JetStream 並掛載持久卷 `nats_data:/data`（專屬租戶隔離為 `ragflow-nats-<tenant>`），採原生 `["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8222/healthz"]` 探測就緒狀態且不對宿主暴露埠。
  - **啟動順序**：`ragflow-api` 啟動時連不到文件引擎就會退出，因此等 OpenSearch 健康後才啟動。此順序只在 `docker compose up`／`start` 時生效；主機或 Docker 重新啟動時不保證，`ragflow-api` 可能重啟數次，待 OpenSearch 就緒後恢復。`elasticsearch` 與 `infinity` profile 未加入等待，也未實測。
  - **OpenSearch 與物件儲存**：`ragflow-api` 顯式傳入 `OS_HOST=opensearch`／`OS_USER=admin` 對齊 `v1.1.0` `service_conf.yaml.template`；`object-store` 顯式指定 `command: ["server", "--console-address", ":9001", "/data"]` 與原生 `CMD curl` 健康檢查。

## 2. 資源配置與備份還原

- **最低啟動規格**（對齊上游 `v1.1.0` quickstart，DeepDoc ONNX Runtime CPU 推論）：`4 vCPU`、`16 GiB RAM`、`50 GiB disk`（不含獨立文件引擎叢集與模型權重）。
- **建議 HA 生產拓撲**（詳見 `deploy/ragflow/gcp-topology.json`）：
  - `ragflow-api`：2 replicas × `4 vCPU` / `8 GiB RAM`
  - 文件引擎：OpenSearch `3.9.0`（3 nodes × `4 vCPU` / `16 GiB RAM` / `200 GiB SSD`）
  - 中繼資料 DB：Cloud SQL MySQL 8.0 HA（自動備份 + PITR，目標 RPO 5 分鐘 / RTO 30 分鐘）
  - 物件儲存：GCS regional bucket（Uniform bucket-level access、物件版本控制、可選 CMEK）
  - 快取／佇列：Kvrocks `2.16.0` StatefulSet + NATS `2.14.2` StatefulSet
- **權威備份原則**：Travel PostgreSQL（`source_version`、`source_consent`、`ragflow_tenant_dataset`、`ragflow_document_sync`）與核准原始檔（GCS）為唯一權威來源；RAGFlow 索引屬可重建衍生資料。每日執行 OpenSearch 快照至 GCS；此快照的還原演練仍為 `DESIGNED_NOT_EXECUTED`；已在隔離主機完成的是停機磁碟區備份還原，見第 6 節。

## 3. 憑證管理與輪替（不影響即時交易）

- 所有密碼、加密金鑰（`RAGFLOW_CONNECTOR_KEY`）與 API key 均存放於 GCP Secret Manager，**嚴禁**寫入 Git、前端、模型 prompt 或日誌。
- **`RAGFLOW_CONNECTOR_KEY` 只加密資料來源連接器的憑證**，不加密文件、索引或資料庫的其他內容。文件與索引的靜態加密須由磁碟或 CMEK 提供，資料庫的其他內容也一樣。
- **`RAGFLOW_CRYPTO_ENABLED`、`RAGFLOW_CRYPTO_ALGORITHM` 與 `RAGFLOW_CRYPTO_KEY` 已從部署檔移除。** `v1.1.0` 從不讀取這三個設定，也沒有用它們加密過任何資料，因此移除不影響既有資料，不需要解密、轉換或重建索引。舊 env 檔或 Secret Manager 若仍留有這些欄位，可直接刪除。查證依據見[專屬租戶實測](../verification/ragflow-live/README.md#金鑰設定的查證與修正)。
- 以下兩種輪替互不相關，請分開執行：

| | Travel 使用的 API key | `RAGFLOW_CONNECTOR_KEY` |
| --- | --- | --- |
| 新舊並存 | 可以 | **不可以** |
| 停機 | 不需要 | 需要停止該實例的所有 `ragflow-api`，期間查詢回報 `UNKNOWN` |
| 既有資料 | 不受影響 | 既有連接器憑證無法解密，須重新輸入 |

兩種輪替都已在隔離主機的專屬租戶完成一次演練，結果見[量測紀錄](../verification/ragflow-live/README.md#兩種金鑰輪替voice-e2e-travel-01-dev-49)。正式環境與 Secret Manager 都沒有測試。下文附原始碼連結的說明，依據為固定提交 `43ee1ef65c11b15f6979c7a487fed7cc47a3da98`。

### 輪替 API key

`RAGFLOW_API_KEY` 建議每 90 天輪替。引擎把每個 API key 各存一列，[收到請求時以 key 查詢資料庫](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/dao/api_token.go#L89)，所以新舊 key 可同時使用，過程不需要停機。每個引擎租戶[預設最多 16 個](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/dao/api_token.go#L31)，達到上限時無法新增。

1. **新增 key。** 以建立原 key 的帳號呼叫 `POST /api/v1/system/tokens`，把新 key 寫入 Secret Manager 新版本。新版本的參照必須與舊的不同，例如 `…/versions/2`。
2. **切換參照。** 以 `MANAGER` 身分呼叫正式入口：

   ```python
   with session.command(session.switch(tenant_id)) as ctx:
       ragflow_sync.rotate_tenant_credential_ref(
           ctx, instance_id=instance_id,
           expected_credential_ref=old_ref, new_credential_ref=new_ref)
   ```

   - 傳入的是秘密的參照，**不是 API key 本身**。參照會寫入登記與稽核紀錄。
   - 它在同一交易內更新該據點在該實例的全部登記，包括已停用的，因為待撤回的文件仍要經停用的登記送出。
   - 不得以 SQL 直接修改 `credential_ref`。同一實例的登記若留有不同參照，檢索會拒絕查詢，須[修復參照](#修復不一致的憑證參照)。
   - 切換後，在該實例登記新的 dataset 必須使用新參照，舊參照會被拒絕。
   - 共用實例的每個據點都要各執行一次。
3. **驗證。** 重新建立連接器，再完成一次查詢與一份文件的同步。沿用舊參照的連接器會被拒絕，不會送出請求。
4. **刪除舊 key。** 確認使用同一把 key 的據點全部切換完成後，以建立該 key 的帳號呼叫 `DELETE /api/v1/system/tokens/{key}`。
5. **確認舊 key 已失效。** 以舊 key 查詢必須得到 HTTP 401。[刪除條件包含使用者](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/api_token.go#L150)，帳號不符時引擎一樣回報成功，但 key 仍然有效。

切換入口拒絕時，所有登記都維持原狀：

| 回報 | 原因 | 處理 |
| --- | --- | --- |
| `PermissionError`：找不到登記 | 實例名稱錯誤，或不屬於這個據點 | 以 `list_tenant_datasets(ctx, active_only=False)` 核對 |
| `PermissionError`：與預期的舊參照不符 | 已有人先完成輪替，或登記的參照不一致 | 先查稽核紀錄與目前登記的參照，確認是誰切換的，再決定是否需要重做。登記彼此不一致時，改走[修復參照](#修復不一致的憑證參照) |
| `PermissionError`：據點角色不符 | 不是 `MANAGER` | 改由 `MANAGER` 執行 |
| `UniqueViolation` | 新參照已被其他登記使用，且任一方是專屬實例 | 專屬實例須使用自己的參照 |

刪除舊 key 之前，對調新舊參照再呼叫一次即可退回。

**刪除失敗時，舊 key 會寫入引擎日誌。** 刪除端點[把 key 放在網址路徑](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/router/router.go#L645)：

- 引擎[預設只記錄警告以上](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/server/config/log_config.go#L132)，實測刪除成功時日誌沒有 key。
- 刪除被拒時（實測以無效登入權杖得到 HTTP 401），完整的 key 會同時寫入容器輸出與 `ragflow_logs` 磁碟區。此時 key 仍然有效，須先排除原因並完成刪除，再依第 5 步確認失效。
- 若把引擎的日誌層級改為 `info`，刪除成功也會留下 key（依[原始碼](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/common/logger.go#L525)判斷，沒有實測）。輪替時不要調高日誌層級。
- 引擎前方的負載平衡器或代理也可能記錄網址路徑，沒有實測。

若需遷移至不同實體端點（`base_url`），**禁止**原地修改既有 `base_url`；須先將舊 mapping 設為 `active = false` 並另建新 `instance_id`／`base_url` mapping，以確保既有 `WITHDRAW_PENDING` 撤回與重試仍精準送往原實體端點。

### 登記 dataset 時的憑證參照

同一據點在同一實例的全部登記必須使用同一個 `credential_ref`。`register_tenant_dataset` 會先比對既有登記，包括已停用的，任一筆不同就拒絕。不同據點共用同一實例，或同一據點使用不同實例時，可以使用不同參照。

登記被拒時，既有登記維持原狀，也不寫入 `RAGFLOW_DATASET_REGISTER` 稽核。兩種錯誤的處理不同：

| 回報 | 原因 | 處理 |
| --- | --- | --- |
| `PermissionError`：既有登記使用不同的 `credential_ref` | 傳入的參照與本據點在此實例的登記不一致，例如輪替後仍使用舊參照 | 以 `list_tenant_datasets(ctx, instance_id=instance_id, active_only=False)` 查看現有參照。應沿用時改傳現有參照；確實要更換時，先完成[參照輪替](#輪替-api-key)再登記 |
| `UniqueViolation` | 參照比對已通過，但 dataset 已登記過、實例識別已綁定其他端點，或與專屬實例共用了實例、憑證參照或端點 | 停止並查明歸屬，不得換 `instance_id` 或參照再試 |

- 參照比對在資料庫約束之前執行。兩種問題同時存在時，只會先看到 `PermissionError`。
- 據點角色不是 `MANAGER` 時同樣回報 `PermissionError`，訊息為「據點角色不符」。
- 既有登記的參照若已彼此不一致，不論傳入哪一個參照都會拒絕，須先[修復參照](#修復不一致的憑證參照)。

### 修復不一致的憑證參照

適用情況：同一據點在同一實例的登記使用兩種以上的 `credential_ref`。此時檢索、登記與輪替都會拒絕。正式入口不會造成這種狀態，通常是舊資料或以 SQL 直接改寫的結果。

1. **取得完整現況。** 必須包括已停用的登記：

   ```python
   with session.command(session.switch(tenant_id)) as ctx:
       rows = ragflow_sync.list_tenant_datasets(ctx, instance_id=instance_id, active_only=False)
   current_refs = {row["dataset_id"]: row["credential_ref"] for row in rows}
   ```

2. **決定目標參照。** 對照稽核紀錄與 Secret Manager，選出一個參照，可以是現有的其中一個，也可以是新的。入口不會代為判斷。
3. **確認目標 key 在該實例有效。** 以目標參照對應的 key，對第 1 步的每個 dataset（包括已停用的）呼叫 `GET /api/v1/datasets/{dataset_id}/documents`，都必須得到 HTTP 200 且 `code` 為 0。入口不檢查 key 是否有效。
4. **執行修復。** 以 `MANAGER` 身分執行，`current_refs` 使用已核對過的內容，不要在同一段程式重新查詢後直接帶入：

   ```python
   with session.command(session.switch(tenant_id)) as ctx:
       ragflow_sync.reconcile_tenant_credential_refs(
           ctx, instance_id=instance_id,
           expected_credential_refs=current_refs, credential_ref=target_ref)
   ```

   - 傳入的是秘密的參照，**不是 API key 本身**。修復前後的參照都會寫入 `RAGFLOW_CREDENTIAL_RECONCILE` 稽核。
   - 它只更新這個據點在這個實例的登記，並在同一交易內完成。共用實例的其他據點須各自核對。
   - 一個交易只處理一個實例。
5. **驗證。** 再執行一次第 1 步，確認全部登記都是目標參照。重新建立連接器，並完成一次查詢，確認能引用既有文件。沿用舊參照的連接器會被拒絕。
6. 不再使用的 key，依[輪替 API key](#輪替-api-key) 第 4、5 步刪除並確認失效。

修復被拒時，所有登記都維持原狀，也不寫入稽核：

| 回報 | 原因 | 處理 |
| --- | --- | --- |
| `PermissionError`：與登記不符 | 對照表缺少或多出 dataset，或參照已被更改 | 從第 1 步重新開始，不要只補上缺少的項目 |
| `PermissionError`：已使用同一個 `credential_ref` | 登記已經一致，例如另一人已完成修復 | 確認現有參照是否正確。需要更換時改用[參照輪替](#輪替-api-key) |
| `PermissionError`：找不到登記 | 實例名稱錯誤，或不屬於這個據點 | 核對實例名稱與據點 |
| `PermissionError`：據點角色不符 | 不是 `MANAGER` | 改由 `MANAGER` 執行 |
| `UniqueViolation` | 目標參照已由其他據點的專屬實例使用 | 改用自己的參照 |
| `RuntimeError`：更新筆數不符 | 修復期間有人直接改動資料庫 | 讓交易回滾，查明來源後從第 1 步重新開始 |

選錯目標參照時，登記已經一致，可用參照輪替改成正確的參照。

### 更換 `RAGFLOW_CONNECTOR_KEY`

引擎的實際行為：

- **只接受一把金鑰。** 引擎[只讀取這一個環境變數](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/common/connector_credentials.go#L44)，且值必須剛好解碼為 32 bytes。密文開頭只有[格式版本 `enc:v1:`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/common/connector_credentials.go#L33)，沒有金鑰識別，無法分辨由哪一把加密。
- **不會重新加密。** 引擎的資料庫升級程式只處理明文憑證，[已加密的一律略過](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/dao/connector_credentials_migration.go#L65)。
- **啟動時不會發現金鑰換錯。** 啟動[只檢查格式](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/server/config/environments.go#L134)。讀取舊憑證時才回報 [`cannot decrypt connector credentials`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/common/connector_credentials.go#L40)，該連接器的[同步工作也會失敗](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/syncer/connector/builtin.go#L92)。
- **可以直接覆寫。** 更新連接器時若附上新的 `config`，引擎[不會先解密舊值](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/connector.go#L1078)，因此金鑰遺失後仍可重新輸入。

Travel 以上傳 API 匯入文件，不使用 RAGFlow 的資料來源連接器。以 `GET /api/v1/connectors` 確認沒有連接器時，略過步驟 1 的設定紀錄與步驟 4。此清單[只列出目前帳號在目前租戶建立的連接器](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/dao/connector.go#L66)，每個帳號都要查。

以下步驟 1 至 5 已實機演練，但沒有測試連接器的實際同步。

1. 更換前，逐一記下每個連接器的識別與 `config` 中憑證以外的設定，並備妥原始憑證。換金鑰後 `GET /api/v1/connectors/{connector_id}` 會失敗，無法再查出設定。此端點會回傳明文憑證，回應不得寫入日誌或工單。
2. 停止該實例的**所有** `ragflow-api`。新舊金鑰的副本同時執行時，會各自寫入對方無法解密的憑證。
3. 以 `openssl rand -base64 32` 產生新值並寫入 Secret Manager 新版本，更新 env 檔後以 `docker compose up -d` **重新建立**容器。`docker compose restart` 不會套用新值。實測只有 `ragflow-api` 會重建，其餘服務不受影響。重建會把 `RestartCount` 歸零，需要保留時先記下。專屬租戶的新值不得與其他租戶相同。
4. 對每個連接器以 `PATCH /api/v1/connectors/{connector_id}` 送出完整的 `config`，包括明文的 `credentials`。此操作會[整份取代 `config`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/connector.go#L1103)，漏填的設定會遺失。也可以刪除後重新建立。
5. 逐一查詢連接器，確認不再出現解密錯誤且其他設定不變，並確認下一次同步成功。既有文件不受影響，不需要重建索引。
6. 還原更換前的資料庫備份時，需要當時的舊金鑰才能讀取其中的憑證。舊金鑰須保留到這些備份全部過期；若因外洩而更換，不應保留，還原後改為重新輸入憑證。

### 對交易的影響

- 輪替與故障期間，Travel 的即時訂位、報價、付款與退款 API **完全獨立運作**，不得受 RAGFlow 輪替或中斷影響。

## 4. TCO 規劃假設（非實測報價）

下表來自 `deploy/ragflow/gcp-topology.json`，**僅為容量規劃假設（`PLANNING_ASSUMPTION_NOT_LIVE_MEASURED`）**，不得冒充 GCP 正式報價或實測成本：

- 單一隔離 VM 基線（開發／驗證環境估算）：Compute 4 vCPU / 16 GiB ≈ `$140`/月、100 GiB PD-SSD ≈ `$17`/月、GCS 50 GiB ≈ `$2`/月（另計 embedding/rerank API 變動費用）。
- HA 生產叢集估算：不含模型 API 變動費用之基礎設施小計 ≈ `$1,310`/月（OpenSearch 3 節點為主體）。
- **每千次查詢成本（`cost_per_1k_queries_usd`）**：目前為 `null`，須於 `VOICE-E2E-TRAVEL-01` 以真實工作負載搭配 `scripts/ragflow_holdout.py` 實測取得（第 6 節的隔離量測沒有成本數據）。

## 5. 故障降級、撤回傳播與索引重建

- **故障降級**：當 RAGFlow 逾時、5xx、連線中斷或索引落後時，`RagflowRetrievalConnector` 一律回傳 `status="UNKNOWN"` 且 `fallback_used=false`。**不得**啟用任何自製分段、embedding、BM25 或向量備用管線。
- **引擎錯誤能否重試**：RAGFlow 以 `code` 回報的錯誤一律為 `UNKNOWN`／`RAGFLOW_API_ERROR`。`retryable` 依下表設定，平台不會自動重送：

  | 情況 | `retryable` | 處理 |
  | --- | --- | --- |
  | 文件引擎停止，且訊息符合 `v1.1.0` 的實測格式 | `true` | 恢復文件引擎後可重新查詢 |
  | 其他引擎錯誤，包括資料集不存在與無法辨識的訊息 | `false` | 先查 RAGFlow 日誌並排除原因，不要直接重試 |

  - 文件引擎連線遭拒或逾時沒有實測，目前仍為 `false`。遇到 `RAGFLOW_API_ERROR` 時，仍應檢查文件引擎是否正常。
  - 升級 RAGFlow 前須重跑隔離量測，確認訊息格式沒有改變。依據見[量測紀錄](../verification/ragflow-live/README.md#文件引擎停止時的判定voice-e2e-travel-01-dev-40)。
- **檢索時限**：`RagflowConfig.timeout_seconds`（預設 5 秒）限制整次檢索請求，連線、TLS 握手、送出、標頭與內容共用同一個上限。逾時即關閉連線，回報 `RAGFLOW_TIMEOUT`，沒有背景請求，也不自動重送。
  - 語音提案的 `deadline_ms` 只會縮短這個上限。送出前已用完時不送出請求，連接器回報 `DEADLINE_EXHAUSTED`。計算起點與適用範圍見 [Voice Gateway 邊界規格 5.3](../sd/voice-gateway-boundary.md#53-deadline_ms-的實際作用)。
  - 文字渠道沒有 `deadline_ms`，沿用 `timeout_seconds`。
  - 有兩種情況仍可能超過上限，都發生在連線建立之前：系統的網域名稱解析無法中途取消；名稱對應多個位址且都沒有回應時，各位址分別計時。正式環境的 `base_url` 應使用 IP 位址，或只對應單一位址且能快速解析的名稱。
  - 目前沒有熔斷。引擎持續無回應時，每次查詢仍會等到各自的上限。
- **判定時限**：檢索取得片段後，`EvidenceJudge` 分步送出模型請求，判斷片段能否回答問題。採用三步模型協定。取得 N 筆片段並開始判定後，請求數為 1 至 N+2。沒有取回可用片段時，不送判定請求。`timeout_seconds` 沒有預設值，組裝時必須設定，正式數值尚未核准。

  | 判定經過 | 請求數 |
  | --- | --- |
  | 整組核對列出兩個以上互相矛盾的片段 | 1 |
  | 逐片段核對後沒有可採用的答案 | 2 |
  | 逐片段核對後有答案，再對寫出答案的片段各單獨核對一次 | 2 加上寫出答案的片段數 |
  | 另有片段的原句與準備引用的原句矛盾，但沒有寫出答案 | 上一列再加這類片段數 |
  | 原句出處、同句改寫的時刻、數量或可否互斥 | 程式比對，不另計模型請求 |

  - 單獨核對一律保留完整問題。已核對的片段不重問，包含後來發現可能矛盾的片段。
  - 每個請求送出前都重讀授權、渠道與來源。期間撤回、改版或到期時不再送出後續請求，結果為 `UNKNOWN`。重讀的時間也計入時限。
  - 題庫讀原文、出題、盲標及檢索觀測同樣逐次檢查授權。來源或映射變更時整批回報 `STALE`，不寫入失效結果。據點或成員授權失效時須重新確認權限。模型逾時仍依既有缺題與未完成量測機制重播。
  - 所有請求依序送出，共用同一個 `timeout_seconds`，不是每個請求各自計時。設定時須容納整組請求，片段越多所需時間越長。
  - 文字渠道的等待上限約為檢索與判定兩個時限相加。語音的 `deadline_ms` 同時涵蓋兩者。
  - 任一請求逾時或失敗時，後續請求不再送出，知識結果為 `UNKNOWN`，不自動重送，也不退回只看相似度的結果。
  - 時限由注入的模型 SDK 執行，可能分段計時。超過時限才收到的判定不採用，但實際等待時間可能較長，尚未以真實 SDK 驗證。
  - 每次取得片段的查詢，模型費用依上表的請求數計算，前兩個請求都含全部片段。逾時前已送出的請求仍可能計費。第 4 節的估算沒有包含這些費用。
- **文件同步時限**：文件同步與檢索共用同一套時限機制（`connectors/ragflow/request_limits.py`），計時範圍與上述兩種例外都相同。上限由 `TenantInstanceBoundary` 或 `create_ingestion_connector` 設定，每個請求各自計時：

  | 參數 | 預設 | 適用操作 |
  | --- | --- | --- |
  | `timeout_seconds` | 10 秒 | 上傳以外的所有同步操作，包括停用、刪除與查詢 |
  | `upload_timeout_seconds` | 120 秒 | 只有 `upload_document` |

  - 120 秒是工程預設，不是實測值。請依最大檔案與可用頻寬調整，並預留引擎處理時間。例如 100 MB 檔案經 10 Mbps 連線，光是送出就要約 80 秒。
  - 任何階段逾時都會關閉連線並回報 `UNKNOWN`／`TIMEOUT`（`retryable=true`）。連線遭拒或回應中斷則回報 `UNKNOWN`／`TRANSPORT_ERROR`。沒有背景請求，也不自動重送。
  - 逾時只表示平台沒有收到完整回應，引擎可能已經執行。依操作處理：
    - 上傳：紀錄為 `upload_state='UNKNOWN'`。以相同參數重跑 `sync_source_document`，它會先以檔名查詢引擎，不會再次上傳。
    - 更新中繼資料：紀錄為 `upload_state='UPLOADED'`、`metadata_synced=false`。以相同參數重跑 `sync_source_document`，它會沿用同一份文件補完更新並觸發解析。
    - 觸發解析：紀錄為 `parse_state='UNKNOWN'`。以相同參數重跑 `sync_source_document`，它會先查詢引擎，不會再次送出解析。引擎沒有收到請求時會一直停住，依下方「解析結果不明而停住」處理。
    - 撤回時的停用或刪除：紀錄維持 `WITHDRAW_PENDING`，檢索持續阻擋。以 `retry_pending_delete` 重跑，確認引擎查無文件後才會改為 `DELETED`。
    - 建立 dataset：平台沒有留下紀錄，也不會自動重送。依下方「建立 dataset 結果不明」處理。
  - 驗證範圍（正式環境都尚未量測）：
    - 停用、刪除與上傳逾時已在隔離主機以真實引擎確認。停用或刪除逾時後，紀錄停在 `WITHDRAW_PENDING`，恢復後以 `retry_pending_delete` 收斂為 `DELETED`。上傳逾時後，重跑 `sync_source_document` 沒有再次上傳，引擎沒有收件時維持 `UNKNOWN`。
    - 引擎已收件但平台沒有收到回應時，重跑同步可接回同一份文件，直接撤回也能依檔名找到並刪除。這部分的回應遺失由量測端製造，不是真實逾時。
    - 更新中繼資料與觸發解析逾時已在隔離主機以真實引擎確認，兩次引擎都沒有執行暫停期間送出的請求。前者重跑同步後完成索引；後者停在 `UNKNOWN`，以新版次重新同步後恢復可用。
    - 建立 dataset 逾時已在隔離主機以真實引擎確認。引擎沒有執行暫停期間送出的請求，確認查無後另送一次即建立成功。引擎已建立但回應遺失時，可依名稱接回同一個 dataset，這部分由量測端製造，不是真實逾時。
    - 詳見[撤回逾時](../verification/ragflow-live/README.md#舊版清除撤回逾時與上傳遭拒voice-e2e-travel-01-dev-41)、[刪除、上傳逾時](../verification/ragflow-live/README.md#刪除逾時上傳逾時與上傳結果不明voice-e2e-travel-01-dev-43)、[更新中繼資料、觸發解析](../verification/ragflow-live/README.md#更新中繼資料逾時與觸發解析結果不明voice-e2e-travel-01-dev-44)與[建立 dataset](../verification/ragflow-live/README.md#建立-dataset-逾時與解析中斷voice-e2e-travel-01-dev-45)的量測紀錄，包括沒有出現的分支。
- **建立 dataset 結果不明**：`create_dataset` 回 `UNKNOWN` 時，引擎可能已經建立。**不要直接重送**：`v1.1.0` 遇到同名 dataset 不會拒絕，而是另建一個 `名稱(1)` 並回報成功。

  建立之前先做三件事，逾時後才能判斷查到的是不是這次建立的：

  - 每個據點使用專屬名稱，不與其他租戶相同，例如包含 `tenant_id`。共用實例的 API key 看得到所有租戶的 dataset。
  - 以同一名稱呼叫 `find_datasets_by_name`，確認回 `DATASET_NOT_FOUND`。已有同名 dataset 時不要建立，先查明來源。
  - 記下嵌入模型的完整名稱，建立、接回與登記都用同一個值，大小寫也要相同：
    - 內建模型：`模型@Builtin`，例如 `BAAI/bge-m3@Builtin`。
    - 其他供應商：`模型@實例@供應商`，例如 `BAAI/bge-m3@travel-a@VLLM`。實例是在 RAGFlow 登記供應商時自訂的名稱，沒有預設值，不可省略。
    - 省略實例時連接器會直接拒絕（`ValueError`），不送出請求。不要改填 `default` 重試，除非該供應商確實有名為 `default` 的實例。

  登記前還沒有 `dataset_id`，連接器的 `dataset_id` 先填占位文字。以下兩個查詢方法都是唯讀，不使用這個值：

  ```python
  connector = RagflowIngestionConnector(TenantInstanceBoundary(
      tenant_id=tenant_id, instance_id=instance_id, dataset_id="pending-provision",
      base_url=base_url, api_key=api_key, credential_ref=credential_ref))
  result = connector.resolve_created_dataset(name, embedding_model=embedding_model)
  ```

  逾時後的步驟：

  1. 確認 RAGFlow 已恢復（`connector.healthz()` 回 `SUCCEEDED`）。
  2. 以建立時的名稱與嵌入模型完整名稱呼叫 `resolve_created_dataset`，依結果處理：

     | `status`／`reason` | 意義 | 處理 |
     | --- | --- | --- |
     | `SUCCEEDED`／`OK` | 名稱唯一、模型相同且沒有文件 | 取 `result.data["dataset_id"]`，做第 4 步 |
     | `FAILED`／`DATASET_NOT_FOUND` | 引擎明確回報查無 | 做第 3 步 |
     | `FAILED`／`DATASET_NAME_AMBIGUOUS` | 有多個同名 dataset | 不登記，由維運人員查明 |
     | `FAILED`／`EMBEDDING_MODEL_MISMATCH` | 模型、實例或供應商與指定的不同，或引擎無法解析模型 | 不登記，以 `find_datasets_by_name` 查看清單顯示的名稱並查明原因 |
     | `FAILED`／`DATASET_NOT_EMPTY` | 已有文件，不是剛建立的 dataset | 不登記，由維運人員查明 |
     | 其他 `UNKNOWN` 或 `FAILED`（例如 `TIMEOUT`、`HTTP_502`、`HTTP_401`） | 查詢未確認，**不是查無** | 不登記也不重送，排除原因後重做第 2 步 |

  3. 至少隔 30 秒再查一次，仍為 `DATASET_NOT_FOUND` 才再呼叫一次 `create_dataset`。30 秒是量測採用的等待時間，不是正式時限；引擎忙碌時應等更久。成功後核對 `result.data["raw_data"]["name"]` 與要求的名稱完全相同，再重做第 2 步。名稱變成 `名稱(1)` 表示前一次請求其實已建立，多出的這個不要登記。
  4. 以 `MANAGER` 身分呼叫 `register_tenant_dataset`，`embedding_model` 填入與第 2 步相同的完整名稱。`credential_ref` 必須與本據點在此實例的既有登記相同，否則回報 `PermissionError`。資料庫回報唯一約束衝突（`UniqueViolation`）時，停止並查明歸屬，不得換 `instance_id` 再試。兩者的差別見[第 3 節](#登記-dataset-時的憑證參照)。
  5. 登記後先匯入一份文件，確認 `INDEXED` 且查詢可引用。

  - 多出的空 dataset 由維運人員在引擎端移除。移除前確認它沒有文件，且 `ragflow_tenant_dataset` 沒有登記這個識別。正式連接器沒有刪除 dataset 的方法。
  - 查詢只比對完整名稱，大小寫不同也視為不同名稱，其他名稱的 dataset 不會出現在結果中。
  - 建立後在 RAGFlow 改了實例名稱時，清單會顯示新名稱，以舊名稱接回會回 `EMBEDDING_MODEL_MISMATCH`。確認是同一個實例後，才改用新名稱接回。這項依原始碼判斷，沒有實測。
  - 供應商的模型紀錄已被刪除時，引擎會改為顯示建立時填入的名稱，因此接回成功不代表供應商仍可使用。以第 5 步的匯入確認。這項同樣沒有實測。
  - 內建模型與一種自架供應商（`OpenAI-API-Compatible`）已在隔離主機實測，見[量測紀錄](../verification/ragflow-live/README.md#非內建嵌入模型的接回voice-e2e-travel-01-dev-46)。其他供應商依原始碼適用相同規則，沒有實測。
- **題庫通知**：`reconcile_document_index` 與 `withdraw_source_document` 預設必須帶 `on_index_change`，缺少時在送出任何請求前以 `ValueError` 拒絕。受管入口的派送器會自動帶入，以低階函式執行本節步驟時，傳入與受管入口相同的題庫通知。只有下方「清除被取代的舊版」與隔離量測可明示 `require_index_change=False`。回應含 `index_change_error` 或 `index_change.retryable=true` 時，索引或撤回已完成但題庫未更新，以 `replay_document_index_change` 補送。
- **解析結果不明而停住**：引擎沒有收到解析請求時，平台不會重送，該版次會一直不能引用。處理方式是撤回這個版次，再以新版次重新同步。以 `MANAGER` 身分執行：
  1. 列出候選紀錄。以 `parse_state` 判斷，不要看 `index_state`：重跑同步後它是 `LAGGING`，索引對帳後會變成 `PENDING`，看起來像正常排程。

     ```sql
     SELECT source_id, revision, parse_state, index_state, dataset_id, ragflow_document_id, updated_at
     FROM ragflow_document_sync
     WHERE tenant_id = :tenant_id AND upload_state = 'UPLOADED' AND parse_state IN ('DISPATCHING', 'UNKNOWN')
       AND revoked_at IS NULL
     ORDER BY source_id, revision;
     ```

  2. 確認 RAGFlow 已恢復，並以相同參數重跑 `sync_source_document`。回 `SUCCEEDED` 表示引擎其實有收到請求，繼續呼叫 `reconcile_document_index` 直到 `INDEXED`，不需要下面的步驟。回 `FAILED` 表示引擎明確解析失敗，排除原因後可再重跑一次，此時才會重新送出解析。
  3. 同時符合以下條件才判定停住：
     - 重跑同步回 `UNKNOWN`／`PARSE_STATUS_UNCONFIRMED`。
     - 以連接器的 `get_document_status` 查詢，`ingestion_status` 為 `UNSTART`。
     - 引擎恢復後至少隔 30 秒再查一次，結果相同。30 秒是量測採用的等待時間，不是正式時限；引擎忙碌時應等更久。

     其他原因（例如 `RECONCILE_PARSE_TIMEOUT`、`PARSE_STOPPING`）不適用，先排除原因再重跑第 2 步。
  4. 對停住的版次呼叫 `withdraw_source_document(..., revision=<停住的版次>, withdraw_governance=False, on_index_change=<題庫通知>)`，確認回傳 `index_state='DELETED'`。此時新版尚未索引，題庫仍以舊版為依據，因此不得以 `require_index_change=False` 略過。通知後舊題目會暫停，新版次索引後才重測。若為 `WITHDRAW_PENDING`，以 `retry_pending_delete` 接續。
  5. 以下一個版次重新登記來源（內容可以相同）、同意與批准，再執行 `sync_source_document` 與 `reconcile_document_index` 直到 `INDEXED`。批准內容包含版次，舊批准不能沿用。`source_revision` 不可與既有版次相同，`observed_at` 必須晚於既有版次。
  6. 查詢一次，確認引用的是新版次。
  - 若已用預設值撤回（`withdraw_governance=True`），來源本身也會撤回並多佔用一個版次。例如第 1 版停住時，新版次是第 3 版。新來源的 `observed_at` 必須晚於撤回時間，否則會以「版本已變更或事件過舊」拒絕。
  - 不得手動修改 `parse_state`，也不得直接以連接器再次觸發解析。
  - 兩種撤回方式都已在隔離主機實測可行，見[量測紀錄](../verification/ragflow-live/README.md#更新中繼資料逾時與觸發解析結果不明voice-e2e-travel-01-dev-44)。
  - 程序在解析送出前後中斷時，紀錄停在 `parse_state='DISPATCHING'`，處理步驟相同。已實測兩種情況：引擎有收到請求時，第 2 步即可收斂；沒有收到時，第 2 步後紀錄變為 `UNKNOWN`，以 `withdraw_governance=False` 撤回並同步新版次後恢復可用。見[量測紀錄](../verification/ragflow-live/README.md#建立-dataset-逾時與解析中斷voice-e2e-travel-01-dev-45)。
- **撤回傳播**：呼叫 `services/source_context/ragflow_sync.py::withdraw_source_document(session, scope, ...)` 時，採三段式 `StoreSession` 流程：TX1 執行 `governance.withdraw` 並立即提交 `ragflow_document_sync` 之 `revoked_at` 與 `index_state='WITHDRAW_PENDING'`（檢索端立即停止回傳），連線釋放至 `IDLE` 後才於交易外執行嚴格歸屬確認、RAGFlow `PATCH enabled=0` 與 `DELETE /api/v1/datasets/{dataset_id}/documents`，再以文件識別複查引擎確已查無文件，最後 TX2 重開命令複核身分並回寫回執。若遠端文件尚未確認歸屬（例如延遲可見或同名異件無匹配識別），維持 `WITHDRAW_PENDING` 禁止誤刪或宣稱已刪；即使外部刪除逾時或崩潰，原來源亦不會再被檢索。已成交訂單（`order_terms`）與法定／商務稽核（`historical_evidence`）維持不變。
- **撤回沒有文件識別的紀錄**：上傳遭拒或結果不明時，紀錄沒有 `ragflow_document_id`。撤回與 `retry_pending_delete` 會先以檔名查詢引擎一次，依回傳的 `reason` 處理：
  - `UPLOAD_NEVER_ACCEPTED_CONFIRMED`：上傳曾被引擎明確拒絕（`upload_state='FAILED'`），且引擎查無此檔名。已結案為 `DELETED`，不需處理。
  - `REMOTE_DOCUMENT_NOT_CONFIRMED`：上傳結果不明（`DISPATCHING` 或 `UNKNOWN`），文件可能稍後才出現。紀錄留在 `WITHDRAW_PENDING`，檢索持續阻擋。稍後以 `retry_pending_delete` 重跑，不得手動改為 `DELETED`。
  - `RECONCILE_LIST_*`：查詢未成功。排除原因後重跑 `retry_pending_delete`。
  - 舊版會把查無檔名當成查詢失敗，讓上傳遭拒的紀錄永遠停在 `WITHDRAW_PENDING`。更新後對這些紀錄各執行一次 `retry_pending_delete` 即可結案。以 `MANAGER` 身分逐據點列出：

    ```sql
    SELECT source_id, revision, base_url, instance_id, dataset_id, delete_receipt
    FROM ragflow_document_sync
    WHERE tenant_id = :tenant_id AND index_state = 'WITHDRAW_PENDING'
      AND upload_state = 'FAILED' AND ragflow_document_id IS NULL
    ORDER BY source_id, revision;
    ```
- **還原舊備份後對帳**：備份之後才撤回的文件會隨舊備份重新出現在引擎內。平台不會引用，但必須清除。還原完成且引擎可用後，對每個據點以 `MANAGER` 身分執行：
  1. 列出要對帳的紀錄。這些紀錄都已撤回，順序不影響結果：

     ```sql
     SELECT source_id, revision, index_state, base_url, instance_id, dataset_id
     FROM ragflow_document_sync
     WHERE tenant_id = :tenant_id AND index_state IN ('DELETED', 'WITHDRAW_PENDING')
     ORDER BY source_id, revision;
     ```

  2. 以 `create_ingestion_connector(..., require_active=False)` 建立該 dataset 的連接器，逐筆呼叫 `ragflow_sync.reconcile_deleted_document(session, scope, source_id=..., revision=..., ingestion_connector=...)`。
  3. 依回傳處理。只有 `engine_cleared=true` 算完成：
     - `retryable=true`：引擎查詢或刪除未成功，或另一次執行剛更新紀錄。排除原因後重跑同一筆。紀錄若停在 `WITHDRAW_PENDING`，也可用 `retry_pending_delete` 接續。
     - `REMOTE_DOCUMENT_STILL_PRESENT`（屬 `retryable=true`）：引擎回報刪除成功但文件仍在，常見於文件引擎（OpenSearch）尚未可用。先確認它已恢復再重跑。
     - `AMBIGUOUS_REMOTE_DOCUMENT`、`REMOTE_DOCUMENT_ID_MISMATCH`、`REMOTE_DOCUMENT_OWNERSHIP_MISMATCH`：無法證明歸屬，不會刪除。由維運人員核對引擎內的文件，不得直接以連接器刪除。
  4. 全部完成後再跑一次，每筆都應為 `engine_cleared=true` 且 `resurfaced=false`。
- **清除被取代的舊版**：來源更新後，舊版不會自動從引擎刪除。確認新版已為 `INDEXED` 且題庫已更新後，對舊版次呼叫 `withdraw_source_document(..., revision=<舊版次>, withdraw_governance=False, require_index_change=False)`。此處僅清除已被取代的舊版，正式索引和治理撤回仍須通知題庫。必須帶 `withdraw_governance=False`；預設值會要求撤回來源的最新版次，因此對舊版次會被拒絕。失敗時以 `retry_pending_delete` 接續。
- **索引重建與退出**：
  1. 依 `deploy/ragflow/engine-pin.json` 部署新固定摘要實例（或核准替代引擎）。
  2. 從 Travel PostgreSQL 篩選所有 `confirmed=true`、`usage='ACTIVE'`、有效且具同意紀錄的 `source_version`。
  3. 從 GCS 讀回核准原檔，經 `sync_source_document` 重新上傳並附帶可信伺服器 `meta_fields`，待 `reconcile_document_index` 全部收斂為 `INDEXED`。
  4. 以人工標註 holdout 語料執行 `python3 scripts/ragflow_holdout.py evaluate ...`，確認跨租戶洩漏為 `0` 與品質／延遲指標達標後切換流量。
  5. 保留回滾視窗完成對帳後，再移除舊索引磁碟區。

## 6. 隔離主機實測

[ragflow-isolated-measurement.yml](../../.github/workflows/ragflow-isolated-measurement.yml) 在拋棄式 GitHub 主機上啟動第 1 節的隔離設定，執行匯入、檢索計分、租戶互查與十八項演練。另一台主機同時啟動兩個專屬租戶，核對彼此隔離，並演練第 3 節的兩種金鑰輪替。共用主機移除 RAGFlow 後，另以本機的開放權重模型執行 `EvidenceJudge`，見[判定量測](../verification/ragflow-live/evidence-judge.md)。觸發時 `mode` 預設為 `full`，執行全部步驟。`judge_only` 只比較不同提交的判定器，不啟動 RAGFlow，不能代替完整量測。只能手動觸發，不使用正式憑證，結束時移除全部容器、網路與磁碟區。

2026-12-24 的結果、十項門檻的建議值與限制見[量測紀錄](../verification/ragflow-live/README.md)。語料為合成資料，結果不能作為採用核准，也不代表 GCP 正式環境。

依該次實測，維運時須注意：

- **連線路徑**：從宿主連線 `127.0.0.1:9380`，量測也走這個發布埠，不使用容器位址。實測宿主可連入，`ragflow-api` 容器無法解析公開網域，也無法連到公開位址或雲端中繼資料位址。連不上時先確認 `ragflow-api` 已接上 `ragflow-host`；Docker 不會替只接 `internal: true` 網路的容器發布連接埠。
- **啟動後檢查**：`docker inspect --format '{{.RestartCount}}'` 查 `ragflow-api` 應為 `0`。大於 `0` 時查容器日誌的 `Failed to start RAGFlow`，常見原因是文件引擎尚未就緒。
- **專屬租戶**：兩套引擎不含 embedding 時，記憶體合計峰值約 7.6 GiB。實測時兩個租戶共用一個量測專用的 embedding 容器，正式部署不得比照；embedding 服務的隔離尚未實測。租戶代號可含連字號。
- **金鑰格式**：`RAGFLOW_CONNECTOR_KEY` 必須是 base64 編碼的 32 bytes（`openssl rand -base64 32`），格式錯誤時 RAGFlow 不會啟動。
- **還原後對帳**：備份之後才撤回的文件會隨舊備份重新出現在引擎內。平台不會引用，但須依第 5 節以 `reconcile_deleted_document` 逐筆對帳，不得改用連接器直接刪除。
- **更新後的舊版**：舊版文件不會自動從引擎刪除，依第 5 節清除。
- **無答案判斷**：連接器的 `FOUND` 只表示有片段達到相似度門檻，不表示問題有答案。平台另以 `EvidenceJudge` 分步判定並核對引用原句，`knowledge.search` 回傳的 `FOUND` 才表示片段支持答案。開放權重模型在[第二批保留集](../verification/ragflow-live/evidence-judge.md#新保留集結果run-52131259880)的引用正確率為 21/26，未達 95%。仍可能受片段內指令影響或以加床費用誤答嬰兒床問題。正式模型的品質、時限與費用待 `VOICE-E2E-TRAVEL-01` 的 `ragflow_measurements` 驗證。
