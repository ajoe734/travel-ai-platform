# RAGFlow `v1.1.0` OSS-02 依賴清冊與安全／授權稽核

- 對應任務：`RAG-ENGINE-01`（`[engine_pin]`、OSS-01、OSS-02、ADR 0008）
- 機械可讀固定清單：[deploy/ragflow/engine-pin.json](../../../../deploy/ragflow/engine-pin.json)
- Manifest 級 CycloneDX 1.5 SBOM：[source-manifests.cdx.json](source-manifests.cdx.json)
- 維運與 GCP 拓撲：[docs/operations/ragflow.md](../../../operations/ragflow.md)
- 整體清冊入口：[docs/architecture/oss-inventory/README.md](../README.md)

## 1. 正式版本與映像摘要固定

直接以 `gh api repos/infiniflow/ragflow` 與 Docker Hub Registry v2 查核（禁止使用 `latest` 或 `nightly`）：

| 項目 | 查核值 |
| --- | --- |
| Release tag | `infiniflow/ragflow` `v1.1.0` |
| Published at | `2026-12-07T11:54:31Z` |
| Commit SHA | `43ee1ef65c11b15f6979c7a487fed7cc47a3da98` |
| 主程式授權 | `Apache-2.0` |
| OCI Index digest | `sha256:98de5858713e8194747a555876b4eaceb66af961f21926fe510948bcb325e1fc` |
| `linux/amd64` digest | `sha256:e469f9b718d006ca22c92cb8dc6e030a60ca59896411c697797c8d09ffd80b47` |
| `linux/arm64` digest | `sha256:1367a1be5b5cc0197fc2be9680ab608d6e7f8ffa3265acb1d700edc944bd8ba2` |
| `v1.1.0-slim` 查核 | 不存在（Docker Hub 回傳 HTTP 404）；`v1.1.0` 為整合 Go + Python 多架構單一映像，內嵌 DeepDoc ONNX Runtime `1.29.0` CPU 推論 |
| API 契約依據 | `docs/references/http_api_reference.md@v1.1.0`（REST API v1） |

## 2. 相依服務映像與授權評估

| 角色 | 映像與固定摘要 | 上游 SPDX 授權 | SaaS／合規備註與建議 |
| --- | --- | --- | --- |
| 主引擎 | `infiniflow/ragflow:v1.1.0@sha256:98de5858713e8194747a555876b4eaceb66af961f21926fe510948bcb325e1fc` | `Apache-2.0` | 僅以內部 REST API 整合，禁用管理 UI 對外暴露與 Chat/Agent completion 端點 |
| 文件檢索引擎（預設建議） | `opensearchproject/opensearch:3.9.0@sha256:3bf4fe26aeb9f7b03c0ebcb1302bb24e855ee6b89fd926d26a71a83ef6f7e076` | `Apache-2.0` | 避免 Elasticsearch 雙授權爭議，列為 `docker-compose.isolated.yml` 預設 profile |
| 文件檢索引擎（選配） | `elasticsearch:8.11.3@sha256:58a3a280935d830215802322e9a0373faaacdfd646477aa7e718939c2f29292a` | `Elastic-2.0 OR SSPL-1.0`（GitHub API `NOASSERTION`） | 上游預設引擎；若做多租戶 SaaS／託管服務，啟用前須法務審查 |
| 文件檢索引擎（選配） | `infiniflow/infinity:v0.7.5-x64-v3@sha256:1ef4343acd44e99162d70a8ce45a73c235a5ec1cfa5e53a3a0a638b1cc17ece8` | `Apache-2.0` | 僅支援 x86-64 AVX2/v3 CPU |
| 中繼資料 DB | `mysql:8.0.40@sha256:d58ac93387f644e4e040c636b8f50494e78e5afc27ca0a87348b2f577da2b7ff` | `GPL-2.0-only` | 隔離部署範本使用固定映像；GCP 正式環境改用 Cloud SQL MySQL 8.0 |
| 物件儲存 | `pgsty/silo:RELEASE.2026-08-06T00-00-00Z@sha256:29a498b24669cae1fed11c1a2fb2b3d73c68829a0a9c0b14e71b386671d38fac` | `AGPL-3.0` | 上游替換 MinIO 之 S3 相容容器；**AGPL-3.0 具網路散布揭露義務，GCP 正式環境應改用 GCS 或經法務核准後再啟用** |
| 快取／佇列 | `apache/kvrocks:2.16.0@sha256:9e632c317c83c80d92f1c9d22ac6aa9f64d149e1f04ff2af5f15a5768a01c4b7` | `Apache-2.0` | Go 服務層唯一快取／佇列後端；經 `deploy/ragflow/kvrocks-entrypoint.sh` 渲染 `port 6379` 與 `requirepass` |
| 訊息佇列 | `nats:2.14.2-alpine3.22@sha256:952d157e28d5394a211229bd57a7b37ff9f184e58e2c8486a08fa909fd254e32` | `Apache-2.0` | API 與 ingestion worker 內部 JetStream 佇列（`-js -sd /data --http_port 8222`）；選用官方 `2.14.2-alpine3.22` 以避免 `nats:2.14.2`（`FROM scratch`）無 shell/wget 且 `nats-server` `v2.14.2` 無 `--health-check` 旗標 |

> [!WARNING]
> 本專案 Python 核心 `db/requirements.txt` **未**新增任何 RAGFlow 或第三方套件（`connectors/ragflow/` 僅使用 Python 標準函式庫與既有內部契約）。RAGFlow 以獨立容器服務透過 HTTP API 接入。模型（embedding / rerank）之授權、權重來源與供應商條款須於 `VOICE-E2E-TRAVEL-01` 正式選型時補齊，目前標記為「未取得」。

## 3. 匹配的 `v1.1.0` REST API 契約

必要端點（納入 `deploy/ragflow/engine-pin.json` 驗證）：
- `POST /api/v1/datasets`（必傳 `parse_type: 1`、`parser_id`；`v1.x` 拒收建立時傳 `chunk_method`；非內建模型的 `embedding_model` 必須使用 `模型@實例@供應商`）
- `GET /api/v1/datasets?name={name}`（建立回應遺失後依完整名稱唯讀查詢）
- `POST /api/v1/datasets/{dataset_id}/documents`（`type=local` multipart / `type=web` / `type=empty`）
- `PATCH /api/v1/datasets/{dataset_id}/documents/{document_id}`（`meta_fields`、`enabled: 1|0`）
- `GET /api/v1/datasets/{dataset_id}/documents?id={document_id}`（索引狀態輪詢）
- `DELETE /api/v1/datasets/{dataset_id}/documents`（刪除傳播）
- `POST /api/v1/datasets/{dataset_id}/chunks` / `DELETE /api/v1/datasets/{dataset_id}/chunks`（觸發／停止解析）
- `POST /api/v1/retrieval`（支援 `keywords_similarity_weight`、`vector_similarity_weight`、sum-to-1 約束、`knn_top_k`、`rerank_id`、`metadata_condition`、`include_knowledge_compilation: false`）
- `GET /api/v1/system/healthz`（`v1.0+` 已移除舊別名 `/v1/system/healthz`）

禁用或已移除端點（不得作為 Travel 客服主控或取代主 LLM）：
- `GET /v1/system/healthz`、`PUT .../chunks/{chunk_id}`
- `POST /api/v1/chats/{chat_id}/completions`、`POST /api/v1/chat/completions`、`POST /api/v1/agents/chat/completions`、`POST /api/v1/openai/{chat_id}/chat/completions`

## 4. 已知安全公告（GitHub Security Advisories）與緩解

以下為查核 `infiniflow/ragflow` 公開已發布的 8 筆 GHSA（查詢日期 2026-12-21）：

| GHSA / CVE | 嚴重度 | 受影響版本範圍 | 摘要與對 `v1.1.0` 之緩解狀態 |
| --- | --- | --- | --- |
| `GHSA-c6q8-23rp-32cv` / `CVE-2026-119337` | High | `>= 0.25.2, <= 0.27.2` | OpenAI 相容 Agent completion 繞過私有 canvas 授權。`v1.1.0` 晚於受影響上限，且 Travel 禁用 Agent completion 端點 |
| `GHSA-wpg4-h5g2-jxm6` / `CVE-2026-45312` | Critical | `<= 0.24.0` | Prompt Generator SSTI 導致 RCE。`v1.1.0` 晚於受影響上限，且 UI 不對外開放 |
| `GHSA-vvwj-fvwh-4whx` / `CVE-2026-28797` | Critical | `v0.24.0` | Agent Text Processing SSTI RCE。`v1.1.0` 晚於受影響上限，且禁用 Agent 流程 |
| `GHSA-v7cf-w7gj-pgf4` / `CVE-2026-24770` | Critical | `0.23.1` | MinerUParser Zip Slip RCE。`v1.1.0` 晚於受影響版本；上傳仍應限制副檔名與大小 |
| `GHSA-8xw3-v6c2-j84j` / `CVE-2025-68700` | High | `<= v0.22.0-31-g13e212c8` | RCE。`v1.1.0` 晚於受影響版本，並移除 `sandbox-executor-manager` |
| `GHSA-9j5g-g4xm-57w7` / `CVE-2025-69286` | Critical | `< 0.20.5` | 可預測 token 導致驗證繞過。`v1.1.0` 已修復；API key 僅存伺服器 Secret Manager |
| `GHSA-3gqj-66qm-25jq` / `CVE-2025-27135` | Critical | `<= v0.15.1` | SQL injection。`v1.1.0` 已修復；僅內網存取 |
| `GHSA-wc5v-g79p-7hch` / `CVE-2025-25282` | High | `v0.13.0`（已於 `v0.14.1` 修復） | IDOR。`v1.1.0` 已修復，且 Travel server 額外強制每租戶 dataset 與 DB 雙讀複核 |

上游 `pyproject.toml` `[tool.uv].constraint-dependencies` 另已顯式約束下列修補版本：
- `pyasn1>=0.6.4`（`CVE-2026-30922`、`CVE-2026-59884..59886`）
- `urllib3>=2.7.0`（`CVE-2026-44431`、`CVE-2026-44432`）
- `lxml>=6.1.0`（`CVE-2026-41066`）

**未完成供應鏈證據（交 `VOICE-E2E-TRAVEL-01`）**：
- 容器映像 OS 套件與 Go/Python 完整傳遞依賴之 Syft SBOM 與 Trivy CVE 掃描報告（本機 VM 禁啟容器拉取與掃描基礎設施）。
- Embedding / Rerank 模型供應商之版本、授權、SLA 與資料不落地條款。
- 上游 `pgsty/silo`（AGPL-3.0）於生產環境由 GCS 取代之實測驗收。

## 5. 維護責任、退出與索引重建

- **責任分工**：平台基礎設施組維護映像固定、漏洞修補與 GCP 部署；`source_context`／後端組維護租戶 dataset 映射、同步與撤回；安全／法務組審查模型條款與 ES／Silo 授權。
- **退出與索引重建**：Travel PostgreSQL 保存權威 `source_version`、`source_consent`、`ragflow_tenant_dataset`、`ragflow_document_sync` 與原始核准檔（GCS）。RAGFlow `dataset_id` / `ragflow_document_id` 僅為可替換索引映射。退出或更換引擎時，可從權威來源全量重建索引，經 `scripts/ragflow_holdout.py` 人工標註 holdout 驗收與跨租戶洩漏 `0` 驗證後切換流量。
