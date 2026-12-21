# RAG-ENGINE-01 驗證與 §0.7 驗收紀錄

- 任務：`RAG-ENGINE-01`（Owner: `Antigravity`、Reviewer: `Codex`）
- 分支：`antigravity/rag-engine-01`（已 rebase 至 `origin/dev` `427bb8da38efb9d190d3ba1c6d9bd6667fc0f046`，含 PR #300 `0ff2522726a934aae5d3deb89632074dfe0a819d`）
- 狀態：完成開發交付與本機驗證，準備提交 PR 交審（PostgreSQL 16 隔離測試交由 hosted CI `db-repository-tests` 同候選 SHA 執行；真實引擎與部署驗收交 `VOICE-E2E-TRAVEL-01`）
- 相關文件：
  - [specs/full_v1/source_context/ragflow.md](../../../../specs/full_v1/source_context/ragflow.md)
  - [docs/architecture/oss-inventory/ragflow/README.md](../../../architecture/oss-inventory/ragflow/README.md)
  - [docs/operations/ragflow.md](../../../operations/ragflow.md)
  - [deploy/ragflow/engine-pin.json](../../../../deploy/ragflow/engine-pin.json)

## §0.7 逐項驗收矩陣

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `engine_pin` | `connectors/ragflow/pin.py`、`deploy/ragflow/{engine-pin.json,docker-compose.isolated.yml,docker-compose.dedicated-tenant.yml,.env.example,gcp-topology.json}`、`docs/architecture/oss-inventory/ragflow/{README.md,source-manifests.cdx.json}`、`docs/operations/ragflow.md` | 基線無 RAGFlow 版本固定與部署設定 → 固定 `infiniflow/ragflow` `v1.1.0`（commit `43ee1ef65c11b15f6979c7a487fed7cc47a3da98`，OCI index `sha256:98de5858...`）與 7 項相依映像摘要、API 契約、8 筆 GHSA、GCP 拓撲／輪替／備份／TCO 假設 | Python 3.12.3；`test_ragflow_pin_and_ingestion.py` exit 0；`validate_repository.py`、`check_secret_hygiene.py`、`full_v1_inventory.py`、`eng09_preflight.py` 皆 exit 0 | 容器 OS/二進位 Syft/Trivy 掃描、模型授權與權重來源、GCP 實測報價與備份還原演練交 `VOICE-E2E-TRAVEL-01` |
| `dataset_isolation` | `services/source_context/{install,uninstall}.sql`、`services/source_context/ragflow_sync.py`、`connectors/ragflow/ingestion.py`、`tests/db/full_v1_source_context/test_ragflow_isolation.py` | 基線僅有 `context_fact`／`context_dependency` → 新增 `ragflow_tenant_dataset`、`ragflow_document_sync`（唯一約束、高敏感 `DEDICATED_INSTANCE` 局部唯一索引、FORCE RLS、`MANAGER` 寫入限制、8 欄 `indexed_*` provenance 完整性 CHECK）、`RagflowIngestionConnector` 與 `ragflow_sync.py`（`register_tenant_dataset`、`sync_source_document`、`reconcile_document_index`、`withdraw_source_document`、`retry_pending_delete`） | Python 3.12.3；`test_ragflow_pin_and_ingestion.py` 與 `test_ragflow_sync_unit.py` exit 0（含 `VIEWER` 阻擋、`PENDING -> INDEX_LAG -> INDEXED`、8 欄 provenance、503 撤回維持 `WITHDRAW_PENDING` 並立即停止檢索、重試刪除成功） | PG 16 實測（`tests/db/full_v1_source_context/test_ragflow_isolation.py`）由 hosted CI `db-repository-tests` 執行（本機無 PG / `psycopg`） |
| `retrieval_contract` | `connectors/ragflow/retrieval.py`、`connectors/ragflow/__init__.py`、`services/source_context/ragflow_sync.py::knowledge_search`、`tests/full_v1/source_context/test_ragflow_retrieval.py` | PR #300 原為 `UNPINNED_OFFLINE_CONTRACT`（v0.23.0）且未含 `WITHDRAW_PENDING`/`DELETED` 狀態 → 已升級固定 `PINNED_V1_1_0`（`RAGFLOW_ENGINE_RELEASE="v1.1.0"`、`RAGFLOW_IMAGE_DIGEST`）、補上 `keywords_similarity_weight`、`knn_top_k`、`include_knowledge_compilation: false`、禁止覆寫欄位、`WITHDRAW_PENDING`/`DELETED` 視同 `REVOKED`（非 `INDEX_LAG`）、統一匯出並接線 `knowledge_search`（禁向上提權） | Python 3.12.3；`test_ragflow_retrieval.py`（16/16 OK）與 `test_ragflow_sync_unit.py` exit 0 | 真實 RAGFlow `v1.1.0` 引擎檢索／解析／rerank 延遲與跨渠道實測交 `VOICE-E2E-TRAVEL-01` |
| `holdout_runner` | `scripts/ragflow_holdout.py`（PR #288 + `build_observation_entry_from_retrieval` / `build_observations_from_retrieval_outcomes`）、`tests/full_v1/source_context/test_ragflow_holdout.py` | 既有 17 項離線評分測試通過，新增檢索 payload 轉觀測 JSON 橋接（預設 `synthetic_only: true`、`live_acceptance_eligible: false`，僅顯式固定 `v1.1.0` release 與 `sha256:` digest 可標記 `recorded_ragflow`） | Python 3.12.3；`test_ragflow_holdout.py`（17/17 OK）與 `test_ragflow_pin_and_ingestion.py` exit 0 | 人工標註真實商家語料、PDF/掃描/OCR/圖片實測與每千次查詢真實成本交 `VOICE-E2E-TRAVEL-01` |

## 本機驗證總表（Python 3.12.3）

| 命令 | 退出碼 | 結果摘要 |
| --- | --- | --- |
| `python3 -B -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_*.py' -v` | `0` | 43 passed（17 `test_ragflow_holdout.py` + 9 `test_ragflow_pin_and_ingestion.py` + 16 `test_ragflow_retrieval.py` + 1 `test_ragflow_sync_unit.py`） |
| `python3 -B -m unittest discover -s tests/full_v1/source_context -p 'test_*.py' -v` | `1`（既有環境缺 `pytest`） | 43 passed、0 failed、2 import errors（`test_resolution.py`、`test_source_cases.py` 需 `pytest`，由 hosted CI `validate` 執行） |
| `python3 -B -m unittest discover -s tests/full_v1/inventory -v` | `0` | 11 passed |
| `python3 -m py_compile services/source_context/ragflow_sync.py tests/db/full_v1_source_context/test_ragflow_isolation.py connectors/ragflow/__init__.py connectors/ragflow/retrieval.py connectors/ragflow/ingestion.py connectors/ragflow/pin.py scripts/ragflow_holdout.py` | `0` | 語法檢查通過 |
| `python3 scripts/validate_repository.py` | `0` | 12 份原檔、1113 個本機文件連結、5 段 JS |
| `python3 scripts/check_secret_hygiene.py` | `0` | `secret hygiene passed` |
| `python3 scripts/full_v1_inventory.py` | `0` | 無未登錄外部 Python import |
| `python3 scripts/eng09_preflight.py --env-file .env.example --example` | `0` | `ENG-09 preflight passed` |
| `git diff --cached --check origin/dev` | `0` | 無空白／格式錯誤，22 變更檔全數落於 `write_scopes` |
| `tests/db/full_v1_source_context/test_ragflow_isolation.py` | 未於本機執行 | 本機無 PostgreSQL / `psycopg`；交由 PR hosted CI `db-repository-tests` 執行並於 merge 後依同版 SHA 回填證據 |

## 交給 `VOICE-E2E-TRAVEL-01` 的環境缺件

1. 隔離 GCP 專案與私有 VPC（Zero public IP）上的 RAGFlow `v1.1.0`（`@sha256:98de5858...`）與 OpenSearch `3.9.0`／Cloud SQL MySQL 8.0／GCS／Kvrocks／NATS 實例。
2. 正式容器映像 Syft 完整傳遞 SBOM 與 Trivy CVE 掃描報告（本機 VM 禁啟容器環境）。
3. 核准之 Embedding／Rerank 模型供應商帳號、授權條款、資料駐留證明與計費單價。
4. 獨立人工標註之真實繁中／英文／混語／多格式商家語料與對應 `recorded_ragflow` 觀測報告、p50/p95 延遲與每千次查詢實測 TCO。
5. `pgsty/silo`（`AGPL-3.0`）改由 GCS 取代之正式驗證，以及備份還原與 API key 輪替實機演練。
