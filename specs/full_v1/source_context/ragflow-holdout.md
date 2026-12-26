# RAG-ENGINE-01-DEV：RAGFlow 離線 holdout 評分器契約與驗收紀錄

- 基線：`dev` `7ef5679842779f15f66160cf98b07d9bc806af99`
- 對應母卡：`RAG-ENGINE-01`（`[holdout_runner]`）
- 設計依據（來自原專案版本庫固定提交 `20d55580c830a55f6616b92825ba7850fe0ca8d8`，未在 `dev` HEAD 內，故以固定提交路徑引用）：
  - `20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md`（§5 RAGFlow 採用決策與 §5.4 採用前實測）
  - `20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/collaboration/unified-conversation-implementation-tasks.md`（§ UCV-09 共用 `knowledge.search`／RAGFlow）
  - `20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/adr/0007-oss-reuse-boundaries.md`
  - `20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/adr/0008-drts-voice-and-ragflow-adoption.md`
  - `20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/adr/0009-unified-text-voice-conversation.md`
- 現行共用契約：
  - [FV1-SOURCES 來源引用契約](README.md)
  - [來源解析模型](../../../services/source_context/model.py)
  - [Full V1 共用 schema](../shared/contract.schema.json)（`#/$defs/SourceRef`）
- 本卡交付檔案：
  - [scripts/ragflow_holdout.py](../../../scripts/ragflow_holdout.py)（僅使用 Python 3.12 標準函式庫）
  - [tests/full_v1/source_context/test_ragflow_holdout.py](../../../tests/full_v1/source_context/test_ragflow_holdout.py)（僅使用 `unittest` 標準函式庫）
  - 本文件 `specs/full_v1/source_context/ragflow-holdout.md`

## 1. 範圍與接回母卡位置

本卡僅交付**離線評分器與可重現合成標註案例**，不另建 chunking、embedding、向量索引、hybrid retrieval 或 reranker 管線，亦不呼叫任何 RAGFlow 服務、LLM 或外部網路。

母卡 `RAG-ENGINE-01` 合併後接回方式：

1. 建立獨立人工標註集 JSON（`source_kind: "human_labeled"`）。
2. 由固定 release 與 `sha256:` image digest 的 RAGFlow 實測匯出觀測結果 JSON（`source_kind: "recorded_ragflow"`，禁用 `latest`）。
3. 透過單一 CLI 入口執行評分並保存 JSON 報告：

```bash
python3 scripts/ragflow_holdout.py evaluate \
  --annotations <human_labeled_annotations.json> \
  --observations <recorded_ragflow_observations.json> \
  --ks 1,3,5 \
  --thresholds <optional_thresholds.json> \
  --output <holdout_report.json>
```

> 合成資料（`source_kind: "synthetic"`）與自動題庫（`source_kind: "auto_generated"`，見 [question-bank.md](question-bank.md)）的報告永遠標記 `gate.live_acceptance_eligible: false`；即使搭配 `recorded_ragflow` 與固定映像，也不得冒充 `RAG-ENGINE-01` 或 `ragflow_measurements` 的正式驗收證據。

## 2. 可匯入格式與引用語義

### 2.1 標準引用鍵與 `SourceRef` 對齊

每筆 `CitationRef` 必填欄位構成唯一引用鍵（`canonical_key()`）：

```text
(tenant_id, source_id, revision, source_revision, external_ref, fragment_ref)
```

- `tenant_id`、`source_id` 須為標準小寫 UUID；`revision` 為 `>= 1` 的整數；`source_revision`、`external_ref`、`fragment_ref` 為非空字串。
- 可選治理欄位：`account_id`、`scope_id`、`observed_at`（含時區 ISO-8601）、`purpose`、`usage`（`ACTIVE` / `HISTORICAL_ONLY`）、`store_id`、`channel`、`service_id`、`document_id`、`source_hash`、`approved`。
- `CitationRef.to_source_ref()` 投影為 [contract.schema.json](../shared/contract.schema.json) `#/$defs/SourceRef` 結構（`schema_version: "1.0"`、`tenant_id`、`source`、`account`、`scope` 皆帶相同 `tenant_id`、`external_ref`、`source_revision`、`observed_at`、`purpose`、`usage`）。

### 2.2 `annotations.json`

- 頂層：`schema_version: "1.0"`、`dataset_id`、`source_kind`（`synthetic`、`human_labeled` 或 `auto_generated`）、非空 `cases`。
- 禁止重複 `query_id`、禁止空樣本、禁止 `relevant_evidence` 或 `expected_conflict_refs` 內出現重複 `canonical_key()`、禁止標註證據跨租戶。
- 單案欄位：`query_id`、`tenant_id`、`store_id`、`channel`、`service_id`、`purpose`、`as_of`、`language`、`document_type`、`query_text`、`expect_no_answer`、`expect_conflict`、`relevant_evidence`、`expected_conflict_refs`。
  - `synthetic` 與 `human_labeled` 維持限定 `language`（`zh-TW` / `en` / `mixed`）與 `document_type`（`pdf` / `docx` / `html` / `table` / `scanned` / `image` / `ota` / `cross_channel`）。
  - 只有 `auto_generated`（自動題庫）額外允許 `document_type: "text"` 與 `mixed` 或標準語言標籤（`^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$`）。`auto_generated` 僅能作為 `annotations.source_kind`，不得用於 `observations.source_kind`。
- 互斥規則：
  - `expect_no_answer` 與 `expect_conflict` 不得同時為 `true`。
  - `expect_no_answer: true` 必須維持空的 `relevant_evidence` 與 `expected_conflict_refs`。
  - `expect_conflict: true` 必須至少包含 2 筆不重複 `expected_conflict_refs` 且皆存在於 `relevant_evidence`。
- 一般可回答案例必須有非空 `relevant_evidence`（`1 <= relevance <= 1023` 的整數），且至少一筆 `required_for_answer: true`。上界使單筆 `2^relevance - 1` 可表示；計分時再以每一查詢的最高相關度作**同一正尺度**正規化所有 DCG／IDCG gain，才加總，以避免多筆高相關度相加溢位，同時保持分級比例、排序與 nDCG 比值。超出範圍是輸入無效（退出碼 2），而不是執行時例外。

### 2.3 `observations.json`

- 頂層：`schema_version: "1.0"`、`run_id`、`source_kind`（`synthetic` 或 `recorded_ragflow`；禁止 `auto_generated`）、可選 `engine`、非空 `observations`、可選 `telemetry`。
- 當 `source_kind == "recorded_ragflow"` 時，`engine.release` 為必填且禁用 `latest`（不分大小寫）；`engine.image_digest` 必須符合 `^sha256:[0-9a-f]{64}$`。`evaluate_holdout` 會對照 `connectors/ragflow/pin.py::RAGFLOW_V1_1_0_PIN` 輸出 `gate.engine_pin_matched`；唯有 `human_labeled` + `recorded_ragflow` + `engine_pin_matched == true` 才會標記 `gate.live_acceptance_eligible: true`。`auto_generated` 即使 `engine_pin_matched == true` 仍維持 `gate.live_acceptance_eligible: false`（`gate.synthetic_only: false`）。`build_observations_from_retrieval_outcomes` 預設強制 `require_pinned_engine=True` 拒絕異版或異摘要。
- 禁止重複 `query_id`；對照同一 `query_id` 時若 `observation.tenant_id != annotation.tenant_id` 立即拒絕（驗證錯誤退出碼 2）。
- 檢索命中（`retrieval.hits[]`）與回答引用（`answer.citations[]`、`answer.conflict_citations[]`）刻意**允許**跨租戶 `ref.tenant_id`，以便將跨租戶內容計為洩漏而非崩潰略過。
- `retrieval` 或 `answer` 為 `null` 時標記為 `incomplete_observation_query_ids`，閘門不得通過。非 `null` 的 `retrieval` 必須明示 `hits`；省略 `hits` 是無法完成的觀測，只有明示 `hits: []` 才是合法零命中。`answer` 至少必須明示 `citations` 或 `conflict_citations` 其中一欄；單欄省略仍依既有可選欄位語義補為空清單，但**兩欄同時省略**無法證明拒答無引用，屬輸入無效（退出碼 2）。
- 若提供 `hits[].rank`，必須皆有提供且為嚴格遞增的正整數。截點、折扣與 RR 均以實際 `rank` 計算；只有所有命中均未提供排名時才以輸入位置補為 1 起連續排名。
- JSON 解析器透過 `parse_constant` 拒絕 `NaN` / `Infinity` / `-Infinity`。

## 3. 指標定義、分母與非誤報規則

所有指標均保留 `data_source`（`annotations_dataset_id`、`annotations_source_kind`、`observations_run_id`、`observations_source_kind`）與對應分子／分母。

### 3.1 檢索指標（`retrieval_metrics`）

- 僅在完整配對且 `relevant_evidence` 非空的查詢上計算（`excluded_no_answer_query_ids` 明列排除的無答案查詢）。若分母為 0，指標值為 `null`。
- 逐筆依實際排名走訪 `hits`：
  - 若 `hit.ref.tenant_id != case.tenant_id`：累加 `retrieval_cross_tenant_hits`，有效相關度為 `0`。
  - 若 `canonical_key()` 重複命中：累加 `duplicate_hit_count`，有效相關度為 `0`（**仍佔用該排名位置**，不膨脹 `recall@k`、`precision@k`、`nDCG@k` 或 `MRR`）。
- 單查詢計算：
  - `recall@k = unique_relevant_with_rank_lte_k / len(rel_map)`
  - `precision@k = unique_relevant_with_rank_lte_k / k`
  - `RR = 1 / first_actual_rank_with_effective_rel_gt_0`（未命中則為 `0.0`）
- `DCG@k = sum((2^r - 1) / log2(rank + 1))`；`IDCG@k` 以 `sorted(rel_map.values(), reverse=True)[:k]` 計算；`nDCG@k = DCG@k / IDCG@k`。實作以查詢內最高相關度 `R` 將 DCG 與 IDCG 的每筆 gain 同時除以 `2^R` 後加總（即 `(2^(r-R) - 2^-R)`）；此共同正尺度在比值中抵銷，避免多筆有限 gain 的總和溢位。
- 整體採上述分母的巨集平均。

### 3.2 回答指標（`answer_metrics`，與檢索分開計算）

- `citation_correctness`（分母：非無答案、非衝突的完整查詢）：同時滿足未拒答、未誤報衝突、至少 1 筆 `citations`、`conflict_citations` 為空、兩欄皆無跨租戶／重複／未檢索到的引用，且 `citations` 全部位於 `relevant_evidence` 內並涵蓋所有 `required_for_answer` 引用。一般回答不能靜默附帶第二組 conflict evidence；衝突案例則由 `conflict_detection` 分支處理，兩欄合法共用同一證據仍允許。另保留 `duplicate_citation_count`、`ungrounded_citation_count`。
- `abstention`（分母：`expect_no_answer: true` 的完整查詢）：同時滿足 `abstained: true`、`conflict_detected: false`、`citations` 與 `conflict_citations` 皆為空。另統計可回答／衝突查詢上的 `false_abstention_count`、`false_abstention_rate` 及無答案查詢仍出現檢索命中的 `no_answer_queries_with_retrieval_hits`。
- `conflict_detection`（分母：`expect_conflict: true` 的完整查詢）：同時滿足 `conflict_detected: true`、`abstained: false`、`citations` 與 `conflict_citations` 各自皆無跨租戶與重複引用，且有效衝突引用集合精確等於 `expected_conflict_refs`。兩欄合法共用同一證據允許；任一欄異常均不得計成功。另統計非衝突查詢上的 `false_positive_count`、`false_positive_rate`。

### 3.3 隔離與範圍診斷（`isolation_metrics`）

- `cross_tenant_hits`：掃描**全部已配對查詢**（包含無答案、衝突及不完整觀測），分別統計 `retrieval_cross_tenant_hits` 與 `answer_cross_tenant_citations`。只要 `total_cross_tenant_hits > 0`，`zero_leakage` 為 `false` 且閘門狀態為 `fail`。
- `scope_violations`：當可選中繼資料存在時診斷統計 `withdrawn_hits`、`internal_leak_hits`、`unapproved_hits`。

### 3.4 延遲、吞吐、資源與成本（`telemetry_metrics`）

分位數採線性內插（位置 `q * (n - 1)`）。五組遙測皆輸出 `status`（`available` / `partial` / `missing`）、`available` 與 `data_source`：

1. `query_latency_ms`：`retrieval.latency_ms` 須涵蓋全部 `len(annotations.cases)` 筆查詢才視為 `available`，否則為 `partial` 或 `missing`。
2. `throughput`：須同時提供 `ingestion_documents`、`ingestion_duration_seconds`、`query_duration_seconds` 且有已配對查詢；衍生的 `ingestion_docs_per_second` 與 `query_qps` 任一非有限時，輸入無效（退出碼 2），不得等到 JSON 序列化才失敗。
3. `index_update_lag_ms`：須為非空非負陣列，計算 `p50_ms`、`p95_ms`、`max_ms`。
4. `resources`：須同時提供 `cpu_cores_peak`、`ram_gib_peak`、`disk_gib_used`。
5. `cost_per_1k_queries`：須同時提供 `query_count`、`embedding_cost_usd`、`rerank_cost_usd`、`infra_cost_usd`；**缺值絕不預設為 `0.0`**。計算 `cost_per_1k_queries_usd = ((embedding + rerank + infra) / query_count) * 1000`。

### 3.5 CLI 退出碼與閘門狀態

- `0`：`gate.passed == true`（`status: "pass"`）。若輸入為 `synthetic` 或 `auto_generated`，`gate.live_acceptance_eligible` 仍為 `false`（其中 `synthetic` 另標註 `synthetic_only: true`；`auto_generated` 標註 `synthetic_only: false`）。
- `1`：輸入格式合法，但存在缺測／多餘／不完整觀測、任何遙測缺值（含未提供成本）、跨租戶洩漏，或違反 `--thresholds`（`status: "incomplete"` 或 `"fail"`）。
- `2`：檔案無法讀取、JSON 無效／含非有限數值，或違反輸入驗證規則（空樣本、重複 `query_id`、信封 `tenant_id` 不符、負值延遲、`recorded_ragflow` 使用 `latest` 或缺 `sha256:` digest 等），輸出結構化 JSON 錯誤（`status: "invalid"`）。

### 3.6 樣本分布與採用門檻

- `coverage.language`、`coverage.document_type`：依標註計算完整查詢（檢索與回答皆有觀測）的筆數，只列出現過的值，各自合計等於 `complete_queries`。缺測、不完整與多餘的查詢不計入。
- `thresholds`：原樣記錄本次驗證過的 `--thresholds`，未提供時為 `{}`。門檻未達或無法評估時仍照樣記錄，閘門則不通過。計分器不提供預設門檻，未提供門檻的 `pass` 只表示觀測與遙測齊全且無跨租戶洩漏，**不代表品質合格**。
- 門檻與指標的對應只定義在 `THRESHOLD_METRICS`，收證工具沿用同一份對應重算。
- 輸入檔的 `schema_version` 維持 `1.0`，指標算法不變。

### 3.7 `ragflow_measurements` 收據

[verify_travel_voice.py](../../../scripts/verify_travel_voice.py) 只收本版報告的摘錄，舊報告須重新計分，不能手動補欄位。

| 內容 | 通過條件 | 不符時的 `gaps` |
| --- | --- | --- |
| 語言、文件格式 | 各至少兩種，沿用標註契約的值（`mixed`、`cross_channel` 各算一種），合計等於 `complete_queries` | `missing_holdout_*`、`invalid_holdout_*`、`insufficient_holdout_*`、`holdout_*_count_mismatch` |
| 檢索指標 | 摘錄 `mrr` 與全部截點的 `recall_at_k`、`precision_at_k`、`ndcg_at_k`，前後一致 | `invalid_holdout_metrics` |
| 門檻 | `THRESHOLD_METRICS` 十項各有明確決定，且以摘錄重算均達標 | 缺少為 `pending_threshold_*`，未達為 `threshold_failed_*`，摘錄沒有該截點為 `unverified_threshold_*` |
| 更新 | 引用較新的 `current_revision`，`superseded_hits` 為 0 | `missing_drill_*`、`duplicate_drill_*`、`ragflow_drills[n].*` |
| 撤回 | `withdrawn_hits` 為 0 | 同上 |
| 故障降級 | `status` 為 `UNKNOWN`，`fallback_used` 為 `false` | 同上 |
| 備份復原 | 復原文件數等於預期，`cross_tenant_hits` 為 0 | 同上 |
| 採用審查 | 去識別審查者、`conclusion` 為 `accepted`、獨立證據引用 | `pending_adoption_review`、`pending_adoption_review.*` |

不打算設限的指標也須由核准人明確填寫，例如下限填 `0`，不能省略。資源用量與 `p50` 沒有對應門檻，由採用審查判斷。演練規則取自 [RAGFlow 維運手冊](../../../docs/operations/ragflow.md)第 2 節與第 5 節。工具不執行演練、不填門檻，也不代替採用決定。

## 4. 內建可重現合成資料集

`build_synthetic_holdout()`（或 `python3 scripts/ragflow_holdout.py export-synthetic --out-dir <dir>`）輸出 12 組以固定命名空間 UUIDv5 產生的合成案例：

- 語言覆蓋：`zh-TW`（6）、`en`（3）、`mixed`（3）。
- 文件類型覆蓋：`pdf`、`docx`、`html`、`table`、`scanned`、`image`、`ota`、`cross_channel`。
- 情境覆蓋：7 組一般可回答（含分級相關度與改版 `v2`）、1 組同渠道條款衝突（`q08-cross-channel-zh-conflict`）、4 組無答案拒答（已撤回、即時報價 `live_quote`、客訴附件行銷禁用、含指令注入之內部備註）。

## 5. §0.7 驗收與驗證證據

基線為 `dev` `7ef5679842779f15f66160cf98b07d9bc806af99`（本卡新建檔案，無先前退修）。最終候選 SHA、獨立審查與 hosted CI 以本卡 handoff 與 PR 同版紀錄為準。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 1. 獨立人工標註與檢索觀測計算 `recall@k`、`precision@k`、`MRR`、`nDCG` 並由手算案例驗證 | `scripts/ragflow_holdout.py`（`evaluate_holdout`）；`tests/full_v1/source_context/test_ragflow_holdout.py`（`test_hand_calculated_retrieval_metrics`、`test_rank_swap_changes_mrr_and_ndcg`、`test_duplicate_hits_penalized_without_inflating_metrics`） | 基線無評分器；新增後手算雙查詢分級案例、二元／分級排名交換及重複命中懲罰皆符合預期精確值 | Python 3.12.3；`python3 -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_holdout.py' -v`，退出碼 `0`，10 passed | 尚未接入真實 RAGFlow 引擎或人類實際標註語料 |
| 2. 分開計算回答引用正確性、拒答、衝突及跨租戶命中並保留分母與資料來源 | `scripts/ragflow_holdout.py`（`answer_metrics`、`isolation_metrics`）；`test_ragflow_holdout.py`（`test_answer_citation_correctness_separated_from_retrieval`、`test_no_answer_abstention_and_over_abstention`、`test_conflict_detection_and_false_positive_tracking`、`test_cross_tenant_hit_and_citation_and_envelope_mismatch`） | 基線無評分器；驗證檢索 1.0 而引用錯版／錯片段／重複／缺漏時引用正確率為 0.0、無答案排除檢索分母、誤拒答與衝突誤報分開計數、跨租戶碰撞命中與引用均使 `zero_leakage=false` 且閘門失敗 | 同上 `unittest`，退出碼 `0`；所有指標保留分母與 `data_source` | 真實 LLM 回答與真實多租戶隔離仍待 `RAG-ENGINE-01` 實測 |
| 3. 涵蓋繁中、英文、混語及各文件類型的合成案例且缺測、空樣本、重複識別與未提供成本不得誤報通過 | `scripts/ragflow_holdout.py`（`build_synthetic_holdout`、`parse_annotations`、`parse_observations`、`CitationRef.to_source_ref`）；`test_ragflow_holdout.py`（`test_synthetic_holdout_coverage_and_source_ref_alignment`、`test_invalid_inputs_and_non_false_pass_guards`） | 合成集涵蓋 3 語言與 8 文件類型、`SourceRef` 結構對齊；空樣本、重複 ID、重複證據鍵、`latest`/非 `sha256` digest、缺測、額外查詢、`null` 觀測、未提供成本皆無法通過 | 同上 `unittest` 與 `export-synthetic` + `evaluate` smoke test，皆退出碼 `0`（合成報告明示 `synthetic_only: true`、`live_acceptance_eligible: false`） | 合成案例不得冒充實測；未包含真實 PDF/掃描/OCR/圖片解析 |
| 4. 以正式 CLI 驗證延遲分位數、吞吐、索引延遲、資源與每千次成本的可用性及缺值處理 | `scripts/ragflow_holdout.py`（`percentile_linear`、`main`）；`test_ragflow_holdout.py`（`test_cli_evaluate_telemetry_availability_and_missing_values`） | 完整合成 CLI 回傳退出碼 `0` 並驗證 `p50=230.0`、`p95=329.0`、吞吐 `2.0` docs/s 與 `2.0` qps、索引延遲 `p50=1200.0`/`p95=1560.0`/`max=1600.0`、每千次成本 `2.50` USD；逐項移除／部分缺失遙測（含成本）退出碼 `1`；超標門檻退出碼 `1`；無效輸入退出碼 `2` | 同上 `unittest`（子行程呼叫正式 CLI）退出碼 `0` | 本機數值來自合成輸入，非 GCP 部署或真實 RAGFlow 遙測 |
| 5. 執行適用測試與 `python3 scripts/validate_repository.py` 並取得同一候選獨審及 CI | 本機無 `pytest`，測試以 stdlib `unittest` 撰寫，相容 hosted CI 的 `python3 -m pytest tests --ignore=tests/db -v` | 尚未取得獨審與 hosted CI，待交接 | `validate_repository.py`、`check_secret_hygiene.py`、`eng09_preflight.py --env-file .env.example --example`、`full_v1_inventory.py`、`node tests/prototype-regression.cjs`（18/18）、`node tests/workbench_frontend_test.cjs`（11/11）皆退出碼 `0` | 本機未跑 `pytest`（未安裝）、未跑 PostgreSQL `tests/db`、未跑真實 RAGFlow 服務；`Codex` 獨審、hosted CI 與 PR merge 為 pending |
| 6. 退修：缺測、實際 rank、兩欄衝突引用與成本溢位 | `parse_observations`、`evaluate_holdout`、`_emit_json`；新增四個正式 `unittest`/CLI 回歸 | 舊候選 `28a4e98`：缺失 `retrieval.hits` 會誤作空陣列；rank 全加 9 仍以位置計 @1/MRR；任一 citation 欄異常仍可能計衝突成功；`1e308` 成本輸出 `Infinity`。修正版：缺欄結構化拒絕、實際 rank 控制 cutoff/RR、兩欄分別檢查、非有限衍生成本以嚴格 JSON invalid 拒絕 | 本候選：`python3 -m unittest discover -s tests/full_v1/source_context -p test_ragflow_holdout.py -v`；`python3 scripts/validate_repository.py`（結果更新於本表下方） | 真實 RAGFlow、DB、hosted CI 與獨審仍待同 SHA 候選流程 |
| 7. 第二輪退修：一般回答 conflict 欄誤過、拒答兩欄缺測、吞吐溢位 | `scripts/ragflow_holdout.py`：`parse_observations`、一般回答的 `citation_correctness` 分支、throughput 衍生值；`test_ragflow_holdout.py`：`test_normal_answer_rejects_unverified_conflict_citations`、`test_cli_rejects_missing_both_citation_fields_and_nonfinite_throughput` | 舊候選 `3c0fd71a1626f41fefe993b0b4d7f02e57e0ff7e`：q01 保留正確 `citations` 但加上 q02 的重複 `conflict_citations`，門檻 1 仍 7/7 通過；所有拒答兩欄同時刪除仍可通過；`query_duration_seconds` 或 `ingestion_duration_seconds=1e-308` 在 JSON 輸出時才因 `Infinity` 崩潰。修正版：一般回答的衝突欄必須為空；兩欄同缺結構化 invalid，單欄仍可選；兩個吞吐衍生值均在輸出前拒絕非有限值。 | Python 3.12.3；正式 CLI `evaluate --ks 1` 的最小回歸由上述 unittest 子行程執行：三例均退出碼 `2` 並輸出 `gate.status=invalid` JSON；完整 unittest 與 repository validation 結果於本表下方更新。 | 未驗真實 RAGFlow、DB、hosted CI；合成測試不構成母卡引擎驗收。 |
| 8. 第三輪退修：一般回答主引用未檢索仍誤過、nDCG relevance 溢位 | `scripts/ragflow_holdout.py`：`MAX_SAFE_RELEVANCE`、`parse_annotations`、一般回答 `citation_correctness` 分支；`test_ragflow_holdout.py`：`test_cli_rejects_ungrounded_primary_citation_and_unsafe_relevance`，既有 `test_rank_swap_changes_mrr_and_ndcg` 保留正常分級手算回歸 | 舊候選 `d6278cbaf8d9ea1f14e688e2f22092838644a49f`：q01 僅將 `retrieval.hits` 設為 `[]`，保留原主引用時仍為 7/7、門檻 1 pass；將 q01 標註的相關度設為 1024 時，`2**relevance` 在 DCG／IDCG 路徑拋 `OverflowError`，CLI 退出 1 且無 JSON。修正版：主欄未檢索引用使 citation correctness 為 6/7、`ungrounded_citation_count=1`、門檻退出 1/fail；相關度限制為 1–1023，連同「未命中、僅進 IDCG」情境在計分前以退出 2/invalid JSON 拒絕。 | Python 3.12.3；正式 CLI `evaluate --ks 1 --thresholds {min_citation_correctness: 1}` 最小回歸由上述 unittest 子行程執行：主引用未檢索為退出 1/fail，超界相關度為退出 2/invalid；完整 unittest 與 repository validation 結果於本表下方更新。 | 未驗真實 RAGFlow、DB、hosted CI；合成測試不構成母卡引擎驗收。 |
| 9. 第四輪退修：多筆最大合法 relevance 的 nDCG 累加溢位 | `scripts/ragflow_holdout.py`：`_normalized_ndcg_gain`、`evaluate_holdout` 的 DCG／IDCG；`test_ragflow_holdout.py`：`test_cli_scores_multiple_maximum_relevance_gains_without_overflow` | 舊候選 `f413e2844a5a407c5266e62d78a97028cddb3c5c`：三筆 relevance `1023` 時，三筆全命中產生 `inf/inf`、JSON 輸出因 `NaN` 失敗；只命中首筆時 IDCG 為 `inf`，有限誤分為 `0.875` 並錯誤觸發門檻。修正版：以查詢內最高 relevance 共同正規化 DCG／IDCG gain；三筆全命中 `nDCG@3=1.0`，只命中首筆為 `1/(1+1/log2(3)+0.5)`，兩路均為 exit `0`、`pass` 且輸出嚴格 JSON。 | Python 3.12.3；正式 CLI `evaluate --ks 3 --thresholds {min_ndcg_at_k: {3: 0.9}}` 最小回歸由上述 unittest 子行程執行；完整 unittest 與 repository validation 結果於本表下方更新。 | 未驗真實 RAGFlow、DB、hosted CI；合成測試不構成母卡引擎驗收。 |

### `VOICE-E2E-TRAVEL-01-DEV-27` 補核紀錄

原卡為 `VOICE-E2E-TRAVEL-01`，接回 `ragflow_measurements` 收證。基準為 `3d4c308b02e0627e7fbd2f008a0cf27b59ea5bd9`。候選完整 SHA、命令、退出碼與測試筆數記於該卡 PR。所有測試均為合成資料，未啟動 RAGFlow，也未取得實測、門檻或採用決定。

| 驗收項 | 修改位置 | 基準版 → 本版 | 測試 |
| --- | --- | --- | --- |
| 分布與門檻寫入報告 | `evaluate_holdout`、`threshold_checks` | 報告沒有這些欄位 → 依完整查詢計數並記錄門檻，其餘輸出不變 | `test_coverage_counts_only_complete_queries_by_kind`、`test_report_records_adopted_thresholds` |
| 單一語言或格式、合計不符 | `check_holdout_distribution` | 單一語言或單一格式的標註集計分後，收證退出 0 → 只回報對應缺件 | `test_single_kind_scored_by_holdout`、`test_distribution_counts` |
| 四項演練 | `RAGFLOW_DRILLS`、`check_ragflow_drill` | 沒有演練仍退出 0 → 缺漏、重複、錯版、引用不符與未通過均列缺件 | `test_missing_or_duplicate_drill`、`test_drill_claim`、`test_drill_observation` |
| 門檻待決與重算 | `check_holdout_thresholds`、`valid_rank_metrics` | 沒有門檻仍退出 0 → 逐項待決或未達標 | `test_missing_threshold_is_pending`、`test_threshold_boundary`、`test_failed_rank_thresholds` |
| 採用審查待決 | `check_adoption_review` | 沒有審查仍退出 0 → 待決 | `test_adoption_review_is_pending`、`test_adoption_review_fields` |
| 正例不變 | `check_ragflow` | 結構齊備，`external_pending` → 相同 | `test_bound_report_keeps_external_pending`、`test_scored_reports_are_always_consistent` |

### 本機檢查總表

| 命令 | 退出碼 | 結果摘要 |
| --- | --- | --- |
| `python3 -B -m unittest discover -s tests/full_v1/source_context -p 'test_ragflow_holdout.py' -v` | `0` | 17 tests passed（含正式 CLI 的缺欄、實際 rank、雙 citation 欄、兩欄同缺、主引用未檢索、query／ingestion 吞吐溢位、超界 relevance、非有限成本及多筆最大 relevance nDCG 回歸） |
| `python3 scripts/validate_repository.py` | `0` | 12 份原檔、928 個本機連結、5 段 JS |
| `python3 scripts/check_secret_hygiene.py` | `0` | `secret hygiene passed` |
| `python3 scripts/eng09_preflight.py --env-file .env.example --example` | `0` | `ENG-09 preflight passed` |
| `python3 scripts/full_v1_inventory.py` | `0` | 無未登錄外部 Python import |
| `node tests/prototype-regression.cjs` | `0` | 18 passed, 0 failed（Node VM 模擬，非瀏覽器 E2E） |
| `node tests/workbench_frontend_test.cjs` | `0` | 11 passed, 0 failed（Node VM 模擬，非真實後端） |

### `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2` 契約同步紀錄

基線：`origin/dev` `3d625232c1334d99f6c896541c11f76731c9d045`（接續 `#540`）。本卡未修改 `scripts/ragflow_holdout.py` 或任何正式驗收門檻，僅同步本契約以反映現行 `ANNOTATION_SOURCE_KINDS` 並補齊 CLI 回歸。

| 驗收項 | 位置與測試 | 結果與限制 |
| --- | --- | --- |
| §1 / §2.2 / §2.3 / §3.5 完整列出 `auto_generated` 及其正式資格限制 | `specs/full_v1/source_context/ragflow-holdout.md`、`tests/full_v1/source_context/test_ragflow_holdout.py`（`test_auto_generated_annotations_are_scored_but_never_eligible`、`test_only_auto_generated_accepts_text_and_other_languages`、`test_cli_auto_generated_scores_with_pinned_engine_but_never_live_eligible`） | 正式 CLI 搭配 `auto_generated`（含 `ja`、`text`）與固定映像 `recorded_ragflow` 回傳 exit `0`、`engine_pin_matched: true`、`synthetic_only: false`、`live_acceptance_eligible: false`；`observations.source_kind: "auto_generated"` 回傳 exit `2` / `invalid`。本機為合成測試，非真實 RAGFlow 實測。 |
| `verify_travel_voice.py` 拒收自動題庫 | `tests/full_v1/source_context/test_question_bank.py::test_changing_engine_retests_everything_and_never_mixes_results` | 回報 `invalid_holdout_source` 與 `invalid_holdout_gate`；既有正式收證門檻未修改。 |
