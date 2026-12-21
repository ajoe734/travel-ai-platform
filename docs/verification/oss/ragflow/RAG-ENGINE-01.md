# RAG-ENGINE-01 驗證與 §0.7 驗收紀錄

- 任務：`RAG-ENGINE-01`（Owner: `Antigravity`、Reviewer: `Codex`）
- 分支：`antigravity/rag-engine-01`（基線 `origin/dev` `b109be51852c1081f6ed67ecfc6d8e5cb1dbfdcb`）
- 狀態：進行中（階段 anchor commit；子卡 `RAG-ENGINE-01-DEV-2` PR #300 尚未合併至 `origin/dev`，尚未交審）
- 相關文件：
  - [specs/full_v1/source_context/ragflow.md](../../../../specs/full_v1/source_context/ragflow.md)
  - [docs/architecture/oss-inventory/ragflow/README.md](../../../architecture/oss-inventory/ragflow/README.md)
  - [docs/operations/ragflow.md](../../../operations/ragflow.md)
  - [deploy/ragflow/engine-pin.json](../../../../deploy/ragflow/engine-pin.json)

## §0.7 逐項驗收矩陣

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `engine_pin` | `connectors/ragflow/pin.py`、`deploy/ragflow/{engine-pin.json,docker-compose.isolated.yml,docker-compose.dedicated-tenant.yml,.env.example,gcp-topology.json}`、`docs/architecture/oss-inventory/ragflow/{README.md,source-manifests.cdx.json}`、`docs/operations/ragflow.md` | 基線無 RAGFlow 版本固定與部署設定 → 固定 `infiniflow/ragflow` `v1.1.0`（commit `43ee1ef65c11b15f6979c7a487fed7cc47a3da98`，OCI index `sha256:98de5858...`）與 7 項相依映像摘要、API 契約、8 筆 GHSA、GCP 拓撲／輪替／備份／TCO 假設 | Python 3.12.3；`python3 -B -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_pin_and_ingestion.py' -v`（exit 0，含 `engine-pin.json`／Compose／`.env.example`／`gcp-topology.json`／SBOM 驗證）；`validate_repository.py`、`check_secret_hygiene.py`、`full_v1_inventory.py` 皆 exit 0 | 容器 OS/二進位 Syft/Trivy 掃描、模型授權與權重來源、GCP 實測報價與備份還原演練交 `VOICE-E2E-TRAVEL-01` |
| `dataset_isolation` | `services/source_context/{install,uninstall}.sql`、`connectors/ragflow/ingestion.py` | 基線僅有 `context_fact`／`context_dependency` → 新增 `ragflow_tenant_dataset`、`ragflow_document_sync`（唯一約束、高敏感 `DEDICATED_INSTANCE` 局部唯一索引、FORCE RLS、`MANAGER` 寫入限制）及 `RagflowIngestionConnector`（`parse_type=1`、SSRF 防護、SHA-256 校驗、`PATCH enabled=0` + `DELETE` 刪除傳播回執） | Python 3.12.3；同上 `test_ragflow_pin_and_ingestion.py`（exit 0，覆蓋建立 dataset、local/web SSRF、hash 校驗、跨 dataset 拒絕、停用後刪除遇 503 不假報成功、逾時 `UNKNOWN`） | PostgreSQL 實測（`tests/db/full_v1_source_context/test_ragflow_isolation.py`）與 `services/source_context/ragflow_sync.py` 待 PR #300 合併後接回並交 hosted CI 驗證 |
| `retrieval_contract` | 子卡 `RAG-ENGINE-01-DEV-2`（PR #300，`f323dfc7ca0e5c3e7f5eaf456ab0d5ea2f7171f8`） | 待 PR #300 合併至 `origin/dev` 後，於本卡將 `connectors/ragflow/retrieval.py` 升級固定 `v1.1.0`（`keywords_similarity_weight`、`knn_top_k`、`include_knowledge_compilation: false`）並接線 `services/source_context/ragflow_sync.py::knowledge_search` | PR #300 push CI run `50714322494` 3/3 SUCCESS，PR CI run `50714326506` 排隊中，Codex 已核准 `f323dfc7ca0e5c3e7f5eaf456ab0d5ea2f7171f8` | 待 PR #300 合併完成接線與回歸；真實 RAGFlow 引擎檢索／解析／rerank 延遲交 `VOICE-E2E-TRAVEL-01` |
| `holdout_runner` | `scripts/ragflow_holdout.py`（`RAG-ENGINE-01-DEV` PR #288 + 本卡新增 `build_observation_entry_from_retrieval` / `build_observations_from_retrieval_outcomes`）、`tests/full_v1/source_context/test_ragflow_holdout.py` | 既有 17 項離線評分測試通過，新增檢索 payload 轉觀測 JSON 橋接（預設 `synthetic_only: true`、`live_acceptance_eligible: false`，僅顯式固定 `v1.1.0` release 與 `sha256:` digest 可標記 `recorded_ragflow`） | Python 3.12.3；`python3 -B -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_*.py' -v`（exit 0，26/26 OK） | 人工標註真實商家語料、PDF/掃描/OCR/圖片實測與每千次查詢真實成本交 `VOICE-E2E-TRAVEL-01` |

## 階段本機檢查總表（等待 PR #300 合併前）

| 命令 | 退出碼 | 結果摘要 |
| --- | --- | --- |
| `python3 -B -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_*.py' -v` | `0` | 26 passed（17 `test_ragflow_holdout.py` + 9 `test_ragflow_pin_and_ingestion.py`） |
| `python3 scripts/validate_repository.py` | `0` | 12 份原檔、1106 個本機文件連結、5 段 JS |
| `python3 scripts/check_secret_hygiene.py` | `0` | `secret hygiene passed` |
| `python3 scripts/full_v1_inventory.py` | `0` | 無未登錄外部 Python import |
| `tests/db/full_v1_source_context/*` | 未執行 | 本機無 PostgreSQL / psycopg；留待 PR #300 合併後補齊 `test_ragflow_isolation.py` 並由 hosted CI 執行 |

## 交給 `VOICE-E2E-TRAVEL-01` 的環境缺件

1. 隔離 GCP 專案與私有 VPC（Zero public IP）上的 RAGFlow `v1.1.0`（`@sha256:98de5858...`）與 OpenSearch `3.9.0`／Cloud SQL MySQL 8.0／GCS／Kvrocks／NATS 實例。
2. 正式容器映像 Syft 完整傳遞 SBOM 與 Trivy CVE 掃描報告（本機 VM 禁啟容器環境）。
3. 核准之 Embedding／Rerank 模型供應商帳號、授權條款、資料駐留證明與計費單價。
4. 獨立人工標註之真實繁中／英文／混語／多格式商家語料與對應 `recorded_ragflow` 觀測報告、p50/p95 延遲與每千次查詢實測 TCO。
5. `pgsty/silo`（`AGPL-3.0`）改由 GCS 取代之正式驗證，以及備份還原與 API key 輪替實機演練。
