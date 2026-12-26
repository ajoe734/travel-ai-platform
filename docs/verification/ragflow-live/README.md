# RAGFlow v1.1.0 實機量測與四項演練

- 任務：`VOICE-E2E-TRAVEL-01-DEV-31`（Owner `Claude2`、Reviewer `Claude`），原卡 `VOICE-E2E-TRAVEL-01` 的交付與驗收不變。
- 參考執行：[run 51428143936](https://github.com/ajoe734/travel-ai-platform/actions/runs/51428143936)，SHA `06d68044c1b678b22324ab4b8082af00eef2701c`，2026-12-24。
- 原始證據：[run-51428143936/](run-51428143936/measurement.json)。Actions 附件保留至 2027-03-23，SHA-256 `712ffbdf7eb9817ddfaf3c7db9a7a3675fb093ddc817535d32fafabcc5f5c7b2`。
- 計分對照：[語料](../../../tests/fixtures/ragflow_live/corpus.json)、[標註](../../../tests/fixtures/ragflow_live/annotations.json)。

## 結論

固定摘要的 RAGFlow 已在 GitHub 免費主機實際啟動，經正式連接器完成匯入、索引與查詢。隔離與四項演練均通過。

**這不代表可以採用。** 語料是 28 份短篇合成文件，檢索分數已達這份語料的理論上限，分不出設定好壞。本次沒有量測回答品質與成本，當時十項門檻也尚未核准。後續（DEV-56）已用開放權重模型實測判定品質，見[判定品質實測](evidence-judge.md)。DEV-57 嘗試調整提示，但沒有通過新題目的採用規則。DEV-59 讓 `CONFLICT` 附上互相矛盾的片段序號，通過採用規則。後續（2026-12-26，`DOC-RAGFLOW-THRESHOLDS-20261226`）使用者已核准十項門檻（由雲端對話轉達，見[十項門檻](#十項門檻)與 [approved-thresholds.json](approved-thresholds.json)），但引用正確率與拒答率目前的參考值均未達標，且核准門檻不等於通過驗收。這些結果都不改變本頁結論。計分器對本次的正式結論是 `incomplete`，`live_acceptance_eligible` 為 `false`。

## 執行紀錄

| Run | SHA | 結果 |
| --- | --- | --- |
| [51422877702](https://github.com/ajoe734/travel-ai-platform/actions/runs/51422877702) | `9f82b13` | 失敗。量測工具產生的 `RAGFLOW_CONNECTOR_KEY` 不是 base64 的 32 bytes，RAGFlow 拒絕啟動，等待 600 秒後停止。沒有量測結果，容器全數移除 |
| [51425646328](https://github.com/ajoe734/travel-ai-platform/actions/runs/51425646328) | `09e1d0f` | 全部步驟通過 |
| [51428143936](https://github.com/ajoe734/travel-ai-platform/actions/runs/51428143936) | `06d6804` | 全部步驟通過，為參考執行。補記理論上限、無答案問句、查詢方命中數與容器狀態 |
| [51456893040](https://github.com/ajoe734/travel-ai-platform/actions/runs/51456893040) | `f2b0113` | 全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-32` 執行，還原演練改用正式對帳入口，見[還原後對帳](#還原後對帳voice-e2e-travel-01-dev-32)。本頁其他數值仍取自參考執行 |
| [51464256009](https://github.com/ajoe734/travel-ai-platform/actions/runs/51464256009) | `439654b` | 全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-32` 退修後執行，刪除後增加引擎複查，見[退修紀錄](#退修紀錄刪除回報成功但文件仍在) |
| [51471023084](https://github.com/ajoe734/travel-ai-platform/actions/runs/51471023084) | `72f3d75` | 全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-33` 執行。只加診斷、部署設定未修正，作為對照，見[連線路徑與重啟原因](#連線路徑與重啟原因voice-e2e-travel-01-dev-33) |
| [51472881378](https://github.com/ajoe734/travel-ai-platform/actions/runs/51472881378) | `fdafeb5` | 全部步驟通過。已修正連線路徑與啟動順序，但對外探測尚未分辨名稱能否解析 |
| [51474771516](https://github.com/ajoe734/travel-ai-platform/actions/runs/51474771516) | `36a9bfa` | 失敗，退出碼 1，停在啟動步驟，量測沒有執行。新增的檢查發現 `ragflow-api` 能解析公開網域。容器與磁碟區全數移除 |
| [51475686422](https://github.com/ajoe734/travel-ai-platform/actions/runs/51475686422) | `264f24a` | 全部步驟通過，為 DEV-33 的修正後結果 |
| [51539358235](https://github.com/ajoe734/travel-ai-platform/actions/runs/51539358235) | `ce5b93d` | 全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-40` 執行。只加記引擎訊息與對照查詢、判定未修正，見[文件引擎停止時的判定](#文件引擎停止時的判定voice-e2e-travel-01-dev-40) |
| [51541434917](https://github.com/ajoe734/travel-ai-platform/actions/runs/51541434917) | `2af91da` | 全部步驟通過，為 DEV-40 的修正後結果 |
| [51549198154](https://github.com/ajoe734/travel-ai-platform/actions/runs/51549198154) | `9134d0a` | 全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-41` 執行。新增舊版清除、撤回逾時與上傳遭拒的演練，見[舊版清除、撤回逾時與上傳遭拒](#舊版清除撤回逾時與上傳遭拒voice-e2e-travel-01-dev-41) |
| [51567759054](https://github.com/ajoe734/travel-ai-platform/actions/runs/51567759054) | `29a12b0` | 全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-43` 執行。新增刪除逾時、上傳逾時與上傳結果不明的演練，見[刪除逾時、上傳逾時與上傳結果不明](#刪除逾時上傳逾時與上傳結果不明voice-e2e-travel-01-dev-43) |
| [51577205760](https://github.com/ajoe734/travel-ai-platform/actions/runs/51577205760) | `ea9c8e3` | 全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-44` 執行。新增更新中繼資料逾時、觸發解析結果不明與解析狀態取樣的演練，見[更新中繼資料逾時與觸發解析結果不明](#更新中繼資料逾時與觸發解析結果不明voice-e2e-travel-01-dev-44) |
| [51588685159](https://github.com/ajoe734/travel-ai-platform/actions/runs/51588685159) | `87c0aeb` | 全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-45` 執行。新增建立 dataset 逾時、回應遺失、依名稱查詢與解析中斷的演練，見[建立 dataset 逾時與解析中斷](#建立-dataset-逾時與解析中斷voice-e2e-travel-01-dev-45) |
| [51600874005](https://github.com/ajoe734/travel-ai-platform/actions/runs/51600874005) | `efc0d69` | 全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-46` 執行。新增以自架供應商登記非內建模型的演練，見[非內建嵌入模型的接回](#非內建嵌入模型的接回voice-e2e-travel-01-dev-46) |
| [51611968010](https://github.com/ajoe734/travel-ai-platform/actions/runs/51611968010) | `efab1c0` | 兩台主機的全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-47` 執行。新增兩個專屬租戶同時在線的隔離檢查，見[兩個專屬租戶同時在線](#兩個專屬租戶同時在線voice-e2e-travel-01-dev-47) |
| [51626360558](https://github.com/ajoe734/travel-ai-platform/actions/runs/51626360558) | `3291a4d` | 兩台主機的全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-48` 執行。移除引擎不讀取的加密設定，並檢查容器環境，見[移除不讀取的加密設定](#移除不讀取的加密設定voice-e2e-travel-01-dev-48) |
| [51637511241](https://github.com/ajoe734/travel-ai-platform/actions/runs/51637511241) | `bfac5a2` | 失敗，由 `VOICE-E2E-TRAVEL-01-DEV-49` 執行。共用實例全部通過；專屬租戶只有日誌檢查的對照不成立，見[兩種金鑰輪替](#兩種金鑰輪替voice-e2e-travel-01-dev-49) |
| [51639293544](https://github.com/ajoe734/travel-ai-platform/actions/runs/51639293544) | `18230d4` | 兩台主機的全部步驟通過，為 DEV-49 修正對照後的結果 |
| [51710168531](https://github.com/ajoe734/travel-ai-platform/actions/runs/51710168531) | `8ac3aa6` | 兩台主機的全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-56` 執行。移除 RAGFlow 後，另以開放權重模型判定取回的片段，見[判定品質實測](evidence-judge.md) |
| [51811683314](https://github.com/ajoe734/travel-ai-platform/actions/runs/51811683314) | `deb3e45` | 兩台主機的全部步驟通過，由 `VOICE-E2E-TRAVEL-01-DEV-59` 執行。以附序號的 `CONFLICT` 協定重跑完整量測，見[判定品質實測](evidence-judge.md#完整量測) |

`VOICE-E2E-TRAVEL-01-DEV-57` 另以同一工作流的 `judge_only` 模式執行三次，只比較判定器，沒有啟動 RAGFlow，見[提示調整與新題目對照](evidence-judge.md#提示調整與新題目對照voice-e2e-travel-01-dev-57)。DEV-59 也以此模式執行兩次，見[衝突片段序號](evidence-judge.md#衝突片段序號voice-e2e-travel-01-dev-59)。

另有一筆 [51422802985](https://github.com/ajoe734/travel-ai-platform/actions/runs/51422802985) 由 push 觸發，結果為 `skipped`。GitHub 只能派送已登記的 workflow，而本檔尚未進入 `main`，因此在任務分支暫加一次 push 觸發完成登記，下一個提交即移除。該次沒有執行任何步驟。

語料與標註在 `3e1dc34` 提交，早於第一次執行，之後沒有修改。

## 量測條件

| 項目 | 內容 |
| --- | --- |
| 主機 | `ubuntu-24.04`，4 vCPU、15.61 GiB 記憶體，清理後可用磁碟 110.49 GiB |
| 引擎 | RAGFlow `v1.1.0`，摘要取自實際拉取的映像，與 `engine-pin.json` 相符。文件引擎為 OpenSearch |
| 記憶體上限 | `RAGFLOW_MEM_LIMIT=5g`、`DOC_ENGINE_MEM_LIMIT=4g`（預設 8g、6g，為配合主機調低） |
| Embedding | `BAAI/bge-m3`，MIT，修訂 `5617a9f61b028005a4858fdac845db406aefb181`，CPU 執行，逐檔核對 SHA-256。沒有付費 API |
| 生成模型 | 沒有。查詢預設開啟的關鍵字擴充因此未生效，引擎日誌有對應警告 |
| 語料 | 合成資料，非人工標註的正式語料。兩個租戶各 14 份，zh-TW 與 en，格式為 HTML（含表格）、DOCX、PDF |
| 問句 | 38 題，含 4 題無答案與 2 題條款衝突。每題只查一次，首輪即計分 |
| 查詢參數 | `knowledge_search` 的正式預設值，沒有調整 |

相關性以文件為單位。引擎的 chunk id 含隨機文件識別碼，無法事先標註，所以同一文件的後續片段計為重複，仍佔用名次。

計分器只計算同時有檢索與回答的問句，本次沒有回答，因此[正式報告](run-51428143936/holdout-report.json)的檢索指標為空值。檢索指標另以同一計分器填入固定的佔位回答取得，見 [retrieval-metrics.json](run-51428143936/retrieval-metrics.json)。佔位回答不影響檢索分數，其回答指標與閘門結論都已捨棄。

## 十項門檻

- **核准狀態與日期**：2026-12-26 已核准（`DOC-RAGFLOW-THRESHOLDS-20261226`），十項數值均照原建議值定案，機器可讀檔見 [approved-thresholds.json](approved-thresholds.json)（僅含 `scripts/ragflow_holdout.py` 之 `validate_thresholds` 允許的十個鍵，故核准來源與成本註記記於本節）。
- **核准來源（如實記載轉達與原話）**：由雲端對話的 Claude 工作階段（`session_01VDobmZz9HurBB2PdnBaLEZ`）轉達，再由 travel 主機的遠端控制 Claude 工作階段代為登錄（非 Supervisor 審定）。該雲端對話先向使用者說明同意即為「門檻照建議」、引用正確率與拒答率目前未達標、核准門檻不等於通過驗收；使用者的原話回覆為「都同意」。登錄者與本卡實作者均沒有直接看到該則回覆，本節如實寫明係由上述雲端對話轉達。
- **範圍與界線**：僅核准下表十項門檻值；不調低門檻，不代表驗收通過，不登錄 `ragflow_measurements`，不修改計分器、測試、題目、母卡或歷史量測。這項決定不包含付費測試、公開測試網址、代簽驗收或合併授權。人工標註語料完成後須以正式核准模型重新量測，並完成採用審查。
- **目前未達標項目**：開放權重模型（`Qwen/Qwen3-8B-GGUF`，非正式核准模型）與合成語料的參考值中，**引用正確率與拒答率均尚未達標**（皆低於 0.95）：
  - `min_citation_correctness`（門檻 ≥ 0.95）：合成題目 27/32（0.84375）、補充案例 15/16（0.9375），**未達標**。
  - `min_abstention_rate`（門檻 ≥ 0.95）：補充案例 14/16（0.875），**未達標**（合成題目 4/4 樣本僅 4 題，且為合成語料與非正式模型）。
  - （註：`min_conflict_detection_rate` 門檻 ≥ 0.90，合成題目 1/2 樣本過少、補充案例 15/16、新題目 30/32，正式值均未量測。）

| 門檻 | 實測值 | 核准門檻（照原建議值） | 理由 |
| --- | --- | --- | --- |
| `min_recall_at_k` | @1 0.941、@3 1.000、@5 1.000 | @5 ≥ 0.90 | 實測等於理論上限，只能證明流程可用。先容許一成漏找，正式語料的干擾文件會更多 |
| `min_precision_at_k` | @1 1.000、@3 0.373、@5 0.224 | @1 ≥ 0.80，不設 @3、@5 | 多數問句只有一份相關文件，@3、@5 的上限就是 0.373、0.224，設限沒有意義 |
| `min_ndcg_at_k` | @1、@3、@5 皆 1.000 | @5 ≥ 0.85 | 與 recall@5 搭配檢查排序。實測達上限，無法支持更高的值 |
| `min_mrr` | 1.000 | ≥ 0.85 | 語音通常只唸第一個答案，首筆正確最重要。實測達上限 |
| `min_citation_correctness` | 正式值未量測。合成題目 27/32（0.84375）、補充案例 15/16（0.9375）— **目前參考值未達標** | ≥ 0.95 | 參考值來自非正式核准的模型，見[判定品質實測](evidence-judge.md)。引用錯誤會直接誤導旅客，應從嚴 |
| `min_abstention_rate` | 正式值未量測。合成題目 4/4（樣本僅 4 題）、補充案例 14/16（0.875）— **目前參考值未達標** | ≥ 0.95 | 參考值來源同上。4 題無答案問句全部仍取得片段，拒答須由回答層負責，見下方發現 1 |
| `min_conflict_detection_rate` | 正式值未量測。DEV-59 依正式定義，新題目 30/32，合成題目 1/2，補充案例 15/16 | ≥ 0.90 | 參考值來源同上。2 題衝突問句的兩份文件都排在前兩名，回答層有足夠資料可判斷，但樣本太少 |
| `max_p95_latency_ms` | 362.7（前一次 437.8） | ≤ 1,000 | 兩次相差約兩成，取較高值再留約一倍餘裕。只含檢索，不含生成與語音，且為單一並行 |
| `max_index_lag_p95_ms` | 5,579.9（前一次 5,395.0） | ≤ 60,000 | 單頁 PDF 約 6 至 8 秒，其他多為 2 至 4 秒。正式文件較長且會排隊，本次未測多頁與並行 |
| `max_cost_per_1k_queries_usd` | 未量測 | ≤ 15（暫定，不含模型費用） | 免費主機沒有可代表正式環境的費用。依 `gcp-topology.json` 的規劃假設每月 1,310 美元、並另行假設每月 10 萬次查詢，換算為 13.10 美元，不含模型費用。查詢量改變時須重算 |

### 門檻檔與計分器載入驗證（DOC-RAGFLOW-THRESHOLDS-20261226）

本節驗證 [approved-thresholds.json](approved-thresholds.json) 可由既有計分器與收證工具直接載入，**不代表正式量測或驗收通過**。

```bash
# 1. 對既有歷史量測 run-51428143936 載入門檻（退出碼 1，非 2；格式有效但觀測不完整且缺成本）
python3 scripts/ragflow_holdout.py evaluate \
  --annotations tests/fixtures/ragflow_live/annotations.json \
  --observations docs/verification/ragflow-live/run-51428143936/observations.json \
  --ks 1,3,5 \
  --thresholds docs/verification/ragflow-live/approved-thresholds.json

# 2. 對內建合成資料載入門檻（退出碼 0，synthetic_only=true，live_acceptance_eligible=false）
tmpdir=$(mktemp -d)
python3 scripts/ragflow_holdout.py export-synthetic --out-dir "$tmpdir" >/dev/null
python3 scripts/ragflow_holdout.py evaluate \
  --annotations "$tmpdir/annotations.json" \
  --observations "$tmpdir/observations.json" \
  --ks 1,3,5 \
  --thresholds docs/verification/ragflow-live/approved-thresholds.json
rm -rf "$tmpdir"

# 3. 核對收證工具 check_holdout_thresholds 無 pending_threshold_* 或 invalid_holdout_thresholds（退出碼 0）
python3 -c '
import json
from pathlib import Path
from scripts import ragflow_holdout as h, verify_travel_voice as v
t = json.loads(Path("docs/verification/ragflow-live/approved-thresholds.json").read_text(encoding="utf-8"))
ann, obs = h.build_synthetic_holdout()
rep = h.evaluate_holdout(ann, obs, ks=(1, 3, 5), thresholds=t)
issues = v.check_holdout_thresholds(rep, True)
assert issues == [], issues
print("check_holdout_thresholds issues:", issues)
'
```

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 十項數值與核准內容逐項一致且成本標明暫定與不含模型費用 | [approved-thresholds.json](approved-thresholds.json)、本節表格、`docs/operations/unified-conversation.md` 第 8 節 | 原先標示「都不是已核准的門檻」→ 逐項登錄十項核准值，並標明 `max_cost_per_1k_queries_usd` ≤ 15 為暫定且不含模型費用 | 文件與 JSON 內容逐項核對一致（Python `validate_thresholds` 輸出十鍵皆符） | 正式環境成本未量測，查詢量改變時須重算 |
| 核准來源如實寫明由雲端對話轉達並附原話 | 本節「核准來源」與「結論」 | 原無核准來源紀錄 → 載明由 `session_01VDobmZz9HurBB2PdnBaLEZ` 轉達、原話「都同意」，並註明登錄者與實作者未直接看到該則回覆 | 文件內容核對；`python3 scripts/validate_repository.py` 退出碼 `0` | 屬轉達紀錄，非直接截圖或 Supervisor 審定 |
| 門檻 JSON 可由現有計分器載入並附命令與退出碼 | [approved-thresholds.json](approved-thresholds.json)（僅含 `THRESHOLD_METRICS` 允許的十鍵） | 原先無機器可讀門檻檔 → 新增後可由 `--thresholds` 載入並通過 `check_holdout_thresholds` | 上方命令 1 退出碼 `1`（`gate.status="fail"`、`live_acceptance_eligible=false`；延遲 p95 362.7 ms 與索引延遲 p95 5,579.9 ms 在上限內，其餘 8 項因答案為 `null`／缺成本無法評估）；命令 2 退出碼 `0`（`synthetic_only=true`、`live_acceptance_eligible=false`）；命令 3 退出碼 `0`（`issues: []`） | 歷史量測無回答與成本，合成資料不得冒充實測 |
| 引用正確率與拒答率明列尚未達標且仍缺的正式量測與採用審查沒有被移除 | 本節、下方「發現與後續」、「驗收對照」與 `docs/operations/unified-conversation.md` 第 8 節 | 原僅記分數與未核准 → 明列引用正確率（27/32、15/16）與拒答率（補充案例 14/16）低於 0.95 未達標，保留正式題庫、達標量測、四項演練與採用審查等全部缺件 | 文件內容核對；`ragflow_measurements` 狀態維持 `待驗` | 尚未以人工標註正式題庫與核准模型重測 |
| 沒有修改計分器或測試或題目或母卡或歷史量測 | `write_scopes` 僅含本頁、`approved-thresholds.json` 與 `docs/operations/unified-conversation.md` | 不適用（純文件與門檻檔登錄） | 僅變更上述三檔；未動 `scripts/`、`tests/`、`run-51428143936/`、`evidence-judge.md` 或母卡 | 待 CI 與 `Codex2` 核對最終 diff |
| 同候選完成 CI 及獨立審查 | 本候選分支 `antigravity/doc-ragflow-thresholds-20261226` | 交接前待辦 | 本機驗證通過；同候選 hosted CI 與 `Codex2` 獨立審查為 handoff 後 pending | 合併與驗收狀態不由本卡宣告通過 |

其他實測值：

- 計分輪延遲 p50 212.8 ms、最大 414.1 ms。重複五輪共 190 次的 p95 為 269.6 ms，沒有 `UNKNOWN`。
- 匯入 28 份共 72.7 秒，每秒 0.39 份。查詢每秒 3.55 次，單一並行。
- 記憶體合計峰值 8.24 GiB，其中 embedding 4.10、OpenSearch 2.83、RAGFlow 0.85。CPU 峰值 4.08 核，等於用滿主機。磁碟使用 7.12 GiB。還原演練前與結束時各讀一次容器狀態，都沒有因記憶體不足被終止的紀錄。

## 租戶隔離

兩個租戶共用同一個 RAGFlow 實例與 API key，各用一個 dataset（`DEDICATED_DATASET`）。

- 以對方租戶的 34 題可回答問句互查，取得對方文件 **0 筆**。未經平台過濾的引擎原始回應中，也沒有對方的片段。
- 對照組：同樣 34 題在自己的租戶全部找到目標文件。
- 互查時仍會回傳查詢方自己的文件，每題至少 8 筆，表示查詢確實有執行，不是因故障而沒有結果。
- 呼叫端指定對方 dataset 時直接被拒，沒有送出請求。
- 沒有測 `DEDICATED_INSTANCE`。後續（DEV-47）已實測，見[兩個專屬租戶同時在線](#兩個專屬租戶同時在線voice-e2e-travel-01-dev-47)。

證據：[isolation.json](run-51428143936/isolation.json)

## 四項演練

| 演練 | 結果 | 證據 |
| --- | --- | --- |
| 更新 | 3 份文件改版後都引用第 2 版的新內容，舊版命中 0。第 2 版核准後、上傳引擎前各查一次，也沒有引用舊版；索引進行中沒有取樣。延遲 1.4 至 2.2 秒 | [drill-update.json](run-51428143936/drill-update.json) |
| 撤回 | 2 份文件撤回前可查到，撤回後命中 0，引擎端文件也已刪除 | [drill-withdrawal.json](run-51428143936/drill-withdrawal.json) |
| 故障降級 | API 停止、API 無回應、文件引擎停止，三種情況各查 2 題，全部回傳 `UNKNOWN`、`fallback_used=false`、0 筆內容，且只呼叫正式檢索端點。恢復後都能再查到 | [drill-outage.json](run-51428143936/drill-outage.json) |
| 備份還原 | 刪除全部容器與磁碟區後還原，25 份文件全數恢復，38 題的文件排序與備份前相同（不計備份後刻意撤回的 1 份），跨租戶命中 0。備份 3.7 秒，還原到可用 52.8 秒 | [drill-restore.json](run-51428143936/drill-restore.json) |

備份方式是停機後以 tar 備份五個狀態磁碟區。**沒有測** OpenSearch 快照至 GCS、Cloud SQL 時間點還原，也沒有測 Travel PostgreSQL 的還原，不能當作正式環境的 RPO 或 RTO。

## 發現與後續

以下都在本卡可修改的檔案之外，交原卡 `VOICE-E2E-TRAVEL-01` 分派。

1. **無答案的問句仍回傳 `FOUND`。** 4 題各取得 15 筆片段，最高相似度 0.317，高於部分可回答問句的 0.238，所以調整相似度門檻無法區分。回答層不能把 `FOUND` 當成有答案。
   - 後續（DEV-42）：`knowledge.search` 已改為先判定整組片段能否回答問題，再回報 `FOUND`、`NO_ANSWER`、`CONFLICT` 或 `UNKNOWN`，見[知識工具契約](../../../specs/full_v1/source_context/knowledge.md#結果及引用)。當時只以假模型 client 驗證，沒有重跑實機量測，本頁數值不變。
   - 後續（DEV-56）：已用開放權重模型實測判定品質，4 題無答案問句全部判為 `NO_ANSWER`，見[判定品質實測](evidence-judge.md)。語料是合成資料，模型也不是正式核准的模型，結果不得登錄為 `ragflow_measurements`，三項回答品質門檻仍待核准。
   - 後續（2026-12-26，`DOC-RAGFLOW-THRESHOLDS-20261226`）：十項門檻已核准（由雲端對話轉達，見[十項門檻](#十項門檻)），引用正確率與拒答率目前的參考值仍未達標；正式語料與核准模型的量測及採用審查仍待完成，結果仍不得登錄為 `ragflow_measurements`。
2. **`docker-compose.isolated.yml` 對宿主發布的 `9380` 連不上。** 實測 `published_port_reachable=false`。該檔只使用 `internal: true` 網路，研判是 Docker 不對這類網路發布連接埠。量測改以固定容器位址連線。正式部署前須決定 Travel API 的連線路徑。
   - 後續（DEV-33）：已修正，宿主可從 `127.0.0.1:9380` 連入，量測也改走此埠，見[下節](#連線路徑與重啟原因voice-e2e-travel-01-dev-33)。
3. **更新後，舊版文件仍留在引擎內。** 平台不會引用，但 `sync_source_document` 不會自動刪除。依程式可另以 `withdraw_source_document(..., withdraw_governance=False)` 清除，本次未驗證。
   - 後續（DEV-32）：已在隔離 PostgreSQL 以假引擎驗證，舊版刪除後新版仍可查詢。
   - 後續（DEV-41）：已在實機以此入口清除 3 份舊版，新版仍可引用，見[下文](#舊版清除撤回逾時與上傳遭拒voice-e2e-travel-01-dev-41)。
4. **還原舊備份會讓備份後才撤回的文件重新出現在引擎內。** 平台仍不引用，命中 0。依程式 `retry_pending_delete` 會因紀錄已是 `DELETED` 而略過，本次改用連接器的 `disable_and_delete_documents` 清除成功。還原後須對帳引擎端的多餘文件。
   - 後續（DEV-32）：已新增正式對帳入口並在實機清除成功，見下節。
5. **引擎完全無回應時，每次查詢都等滿 5 秒。** 語音通話需要更短的逾時或熔斷。
   - 後續（DEV-34）：`knowledge.search` 已遵守 Gateway 傳入的 `deadline_ms`，並限制整次請求的總時間，見[檢索時限](../../operations/ragflow.md#5-故障降級撤回傳播與索引重建)。只以本機合成伺服器驗證，沒有重跑實機量測。正式語音時限的數值仍待核准，也沒有加入熔斷。
6. **文件引擎停止時標為 `retryable=false`**（`RAGFLOW_API_ERROR`），但服務恢復後可重查成功。呼叫端若依此欄位決定是否重試，會過早放棄。
   - 後續（DEV-40）：已修正。實機訊息可與資料集不存在明確區分，文件引擎連不上時改為 `retryable=true`，見[下文](#文件引擎停止時的判定voice-e2e-travel-01-dev-40)。
7. **`ragflow-api` 在還原演練重建容器後重啟 8 次，原因未查明。**
   - 還原演練前讀數為 0（[containers-before-restore.json](run-51428143936/containers-before-restore.json)），結束時為 8（[resources.json](run-51428143936/resources.json) 的 `containers_at_end`）。演練以 `down -v` 刪除並重建容器，所以這 8 次都發生在重建後到結束之間。兩次讀取都沒有記憶體不足的紀錄。
   - 還原前的 0 不是全程累計。故障演練曾手動停止再啟動該容器，而 Docker 手動啟動時會將計數歸零（依 [Moby v28.0.4 原始碼](https://github.com/moby/moby/blob/v28.0.4/daemon/start.go#L170-L173)，主機的 Docker 版本沒有記錄）。先前是否重啟過，無法從現有證據得知。
   - 附件中的容器日誌摘錄只留最後 40 筆警告或錯誤，沒有涵蓋重啟當時。基礎設定的 `depends_on` 沒有包含 OpenSearch，只是可能原因，尚未驗證。
   - 後續（DEV-33）：原因已證實為 OpenSearch 未就緒。修正後，首次啟動與還原重建的重啟次數都是 0。

## 還原後對帳（VOICE-E2E-TRAVEL-01-DEV-32）

任務 `VOICE-E2E-TRAVEL-01-DEV-32`（Owner `Claude`、Reviewer `Claude2`）處理發現 3、4。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由原卡在合併後更新 `ragflow_measurements` 的缺件說明。原卡候選 `867d35bb` 不含本修正，以下結果不能作為該候選的驗收證據。

- 執行：[run 51456893040](https://github.com/ajoe734/travel-ai-platform/actions/runs/51456893040)，手動觸發，SHA `f2b011322e361f1c98382ecfb15de8e8c55f559b`。
- 附件：`ragflow-live-51456893040-1`，SHA-256 `24df7462ba35e01a585279868186303fa572dadd5ec96a9cedfd9dea63ad47af`，保留至 2027-03-23。原始檔未提交到 repo。
- 七個階段全部通過，秘密掃描命中 0，容器與磁碟區全數移除。

備份後撤回的文件 `south/wifi-en` 在還原演練中的變化：

| 時點 | 引擎端 | 平台查詢命中 |
| --- | --- | --- |
| 撤回後 | 查無文件 | 未查詢 |
| 還原舊備份後 | 重新出現，1 個片段 | 0 |
| 呼叫 `reconcile_deleted_document` 後 | 查無文件（`resurfaced=true`、`engine_cleared=true`） | 0 |
| 再次呼叫 | 查無文件（`REMOTE_DOCUMENT_ABSENT`，沒有送出刪除） | 未查詢 |

演練不再直接呼叫連接器刪除，並新增四項必要檢查：文件確實重新出現、對帳回報已清除、引擎端查無文件、重複執行結果一致。其他還原結果與參考執行相同：25 份全數恢復、排序無變動、跨租戶命中 0。備份 2.1 秒，還原到可用 77.6 秒。

| 驗收項 | 依據 | 限制 |
| --- | --- | --- |
| 重現缺口 | `test_restored_document_is_missed_by_retry_and_cleared_by_deleted_reconcile`、`test_restored_document_is_cleared_after_partial_failure_and_audited`：引擎仍有文件，`retry_pending_delete` 送出 0 個請求卻回報已刪除 | 該函式行為未改，由新入口補上 |
| 歸屬確認、不誤刪 | `test_deleted_reconcile_never_deletes_unproven_documents`、`test_deleted_reconcile_without_recorded_id_deletes_only_proven_match` | 假引擎 |
| 查詢失敗為未確認 | `test_deleted_reconcile_list_failure_is_unconfirmed_and_retryable` | 假引擎 |
| 部分失敗可接續 | `test_deleted_reconcile_partial_failure_resumes_from_durable_state`、`test_lost_delete_response_converges_on_rerun`，PostgreSQL 同上 | 假引擎 |
| 檢索阻擋、交易外 I/O、稽核 | 上述測試在每次外部請求時檢查連線閒置、`revoked_at` 與查詢命中 0；PostgreSQL 測試核對 `scope_event` | — |
| 並行與權限 | `test_concurrent_deleted_reconcile_keeps_newer_result`、`test_deleted_reconcile_denies_other_tenant_and_non_manager`（PostgreSQL） | — |
| 清除舊版 | `test_superseded_version_cleanup_keeps_current_version_searchable`（PostgreSQL），沿用 `withdraw_source_document(withdraw_governance=False)` | 本卡實機未執行，後由 [DEV-41](#舊版清除撤回逾時與上傳遭拒voice-e2e-travel-01-dev-41) 補驗 |

`f2b0113` 的 [CI](https://github.com/ajoe734/travel-ai-platform/actions/runs/51455034062) 通過：一般測試 6,740 項、PostgreSQL 測試 1,382 項。之後的提交只改文件，最終候選以該 SHA 的 CI 為準。

執行中另外確認：

- **`v1.1.0` 依檔名查無文件時回錯誤，不回空清單。** 對帳入口已處理。既有刪除流程在紀錄沒有文件識別時仍把它當成查詢失敗，紀錄會停在 `WITHDRAW_PENDING`。這不會誤報已刪除，本卡未改。
  - 後續（DEV-38）：已修正，見[後續處理](#後續處理撤回沒有文件識別的紀錄voice-e2e-travel-01-dev-38)。只以假引擎驗證，沒有重跑實機量測。
- **刪除已生效但回應遺失時，原本的重試永遠無法結案。** 引擎對已不存在的文件拒絕停用。現在只有引擎以同一識別明確回報不存在時才結案為 `DELETED`。
- **`ragflow-api` 在重建容器後仍會重啟。** run 51456893040 為 9 次，run 51464256009 為 8 次。還原前讀數都是 0，也都沒有記憶體不足的紀錄。原因仍未查明（發現 7），不在本卡範圍。

### 退修紀錄：刪除回報成功但文件仍在

審查候選 `08ad9e7` 時發現（F1）：`v1.1.0` 逐筆刪除失敗時只記錄並略過，仍回 `code` 0、`deleted` 0，對帳因此在文件仍在時回報 `engine_cleared=true` 並把紀錄結案。

- **修正**：`execute_source_document_delete_io` 在刪除回報成功後，以文件識別再查一次引擎，明確查無才結案。文件仍在（`REMOTE_DOCUMENT_STILL_PRESENT`）或查詢未確認（`DELETE_UNCONFIRMED:*`）時留在 `WITHDRAW_PENDING`，`retryable=true`。撤回、`retry_pending_delete` 與對帳共用這段程式，連接器未改。
- **代價**：每次刪除多一個查詢請求。

| 情境 | 測試 | `08ad9e7` 的程式 | `439654b` |
| --- | --- | --- | --- |
| 首次對帳，或先逾時留在 `WITHDRAW_PENDING` 再執行，引擎都回 `deleted` 0 | `test_delete_reported_success_without_removal_stays_pending` | 失敗 | 通過 |
| 一般撤回遇到相同回應 | `test_withdrawal_stays_pending_when_engine_keeps_document` | 失敗，回 `DELETED` | 通過 |
| 刪除後複查逾時、503、401 或回其他錯誤 | `test_unconfirmed_delete_check_stays_pending_and_converges` | 失敗 | 通過 |
| 同上兩情境，紀錄留在 `WITHDRAW_PENDING`，之後可清除 | `test_delete_reported_success_without_removal_stays_pending_until_cleared`（PostgreSQL） | 未執行 | 通過 |
| `deleted` 1 的正常路徑 | `test_restored_document_is_missed_by_retry_and_cleared_by_deleted_reconcile` | 不適用，請求序列已改 | 通過 |

- **實機**：[run 51464256009](https://github.com/ajoe734/travel-ai-platform/actions/runs/51464256009)，手動觸發，SHA `439654ba3856941e55fb1f5e7e3ddb3df6d65fea`。附件 `ragflow-live-51464256009-1`，SHA-256 `9e82b6185553fe9961341c20757d0805d0e9b4c3862af9c11da9e2b4ac41528c`，保留至 2027-03-23，未提交到 repo。
  - 七個階段全部通過，秘密掃描命中 0，容器與磁碟區全數移除。
  - 還原演練 11 項檢查全部通過。`south/wifi-en` 還原後重新出現，對帳回 `OK`、`engine_cleared=true`，引擎端查無文件；再次對帳為 `REMOTE_DOCUMENT_ABSENT`。平台命中始終為 0。
  - 25 份全數恢復，排序無變動，跨租戶命中 0。備份 1.7 秒，還原到可用 57.1 秒。
- **限制**：實機只走到正常刪除並複查成功的路徑。引擎回 `deleted` 0 的情境以假引擎驗證，沒有在實機製造。
- **CI**：`439654b` 的 [PR CI](https://github.com/ajoe734/travel-ai-platform/actions/runs/51464264577) 通過，一般測試 6,743 項、PostgreSQL 測試 1,383 項。之後的提交只改文件，最終候選以該 SHA 的 CI 為準。

### 後續處理：撤回沒有文件識別的紀錄（VOICE-E2E-TRAVEL-01-DEV-38）

任務 `VOICE-E2E-TRAVEL-01-DEV-38`（Owner `Claude2`、Reviewer `Antigravity2`），成果接回原卡 `VOICE-E2E-TRAVEL-01`。**以下結果全部來自假引擎，不是實機量測，不得登錄為 `ragflow_measurements`。** 本頁既有實測數值未變動。

- **問題**：上傳遭引擎拒絕的紀錄沒有文件識別。撤回時引擎以 `code` 102 回報查無檔名，程式卻當成查詢失敗，紀錄永遠停在 `WITHDRAW_PENDING`。
- **修正**：`execute_source_document_delete_io` 與 `execute_source_document_sync_io` 的 `RECONCILE_UPLOAD` 改用對帳入口既有的 `_reports_document_absent`，把檔名完全相同的查無訊息當成零筆清單。連接器與資料表未改。
- **界線**：只有 `upload_state='FAILED'` 會結案。`DISPATCHING` 與 `UNKNOWN` 維持待確認。

修正前為 `fd133c011f6c5d7f83b9cb498f303a990bb20dc2`（只加測試），修正後為 `7e312510ecdf1d0db1141e036202e959aeb9231b`。單元測試在 `tests/full_v1/source_context/test_ragflow_sync_unit.py`，PostgreSQL 測試在 `tests/db/full_v1_source_context/test_ragflow_isolation.py`。

| 驗收項 | 測試 | 修正前 | 修正後 |
| --- | --- | --- | --- |
| 上傳遭拒後撤回，結案為 `DELETED`，只送一次 GET | `test_withdrawing_rejected_upload_closes_when_engine_reports_name_absent` | 失敗，停在 `WITHDRAW_PENDING` | 通過 |
| 已停在 `WITHDRAW_PENDING` 的紀錄由 `retry_pending_delete` 收斂，再次執行不送請求 | `test_previously_stuck_rejected_upload_converges_on_retry` | 失敗 | 通過 |
| `DISPATCHING`、`UNKNOWN` 維持待刪除，原因為 `REMOTE_DOCUMENT_NOT_CONFIRMED` | `test_withdrawing_unconfirmed_upload_stays_pending_when_name_absent` | 失敗，原因為 `RECONCILE_LIST_*` | 通過 |
| `RECONCILE_UPLOAD` 維持 `UNKNOWN`，不重送上傳，文件稍後出現可接回 | `test_reconcile_upload_stays_unknown_when_name_absent_and_attaches_later` | 失敗，原因為 `RECONCILE_LIST_*` | 通過 |
| 逾時、連線錯誤、503、401、dataset 錯誤、檔名不同一律未確認 | `test_unconfirmed_name_lookup_never_closes_or_attaches` | 通過（防止放寬） | 通過 |
| 撤回與重試兩個入口的最終狀態、`revoked_at`、稽核紀錄與檢索命中 0 | `test_rejected_upload_closes_when_engine_reports_name_absent`（PostgreSQL，兩種情境） | 失敗 | 通過 |
| 上傳結果不明時，兩個入口都維持待刪除 | `test_unconfirmed_upload_stays_pending_when_engine_reports_name_absent`（PostgreSQL） | 失敗 | 通過 |

| 命令 | 環境 | 修正前 | 修正後 |
| --- | --- | --- | --- |
| `python3 -m unittest tests.full_v1.source_context.test_ragflow_sync_unit` | 本機 Python 3.12.3 | 39 項中 4 項失敗 | 39 項通過，略過 0 |
| `pytest tests/db -v`（含上述 PostgreSQL 測試檔） | hosted CI、PostgreSQL 16 | [run 51521408984](https://github.com/ajoe734/travel-ai-platform/actions/runs/51521408984)：3 項失敗、1,384 項通過 | [run 51521460645](https://github.com/ajoe734/travel-ai-platform/actions/runs/51521460645)：1,387 項通過，略過 0 |
| `python3 scripts/validate_repository.py` | 本機 | 不適用 | 通過 |

本機沒有 PostgreSQL，資料庫測試只在 hosted CI 執行。之後的提交只改本頁，最終候選以該 SHA 的 CI 為準。

後續（DEV-41）：已在實機確認上傳遭拒後撤回可結案，見[下文](#舊版清除撤回逾時與上傳遭拒voice-e2e-travel-01-dev-41)。上傳結果不明（`DISPATCHING`、`UNKNOWN`）後由 [DEV-43](#刪除逾時上傳逾時與上傳結果不明voice-e2e-travel-01-dev-43) 補驗。

## 連線路徑與重啟原因（VOICE-E2E-TRAVEL-01-DEV-33）

任務 `VOICE-E2E-TRAVEL-01-DEV-33`（Owner `Claude2`、Reviewer `Claude`）處理發現 2、7。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由原卡在合併後更新缺件說明。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements`，也不是固定候選 `867d35bb` 的驗收證據。**

兩次執行都使用 Docker `28.0.4` 與 Compose `2.38.2`：

| 項目 | 修正前 `72f3d75` | 修正後 `264f24a` |
| --- | --- | --- |
| 從宿主連 `127.0.0.1:9380` 的 `healthz` | 失敗 | 成功 |
| 首次啟動的 `ragflow-api` 重啟次數 | 8 | 0 |
| 還原重建的 `ragflow-api` 重啟次數 | 9 | 0 |
| 還原到可用 | 77.4 秒 | 51.0 秒 |
| 七個階段 | 全部通過 | 全部通過 |
| 秘密掃描命中、殘留容器與磁碟區 | 0、無 | 0、無 |

附件都保留至 2027-03-24，未提交到 repo：

- 修正前 `ragflow-live-51471023084-1`，SHA-256 `4a965530989f83e44baccf3d0e22079475681ad095a222033be1eac850ceba42`。
- 修正後 `ragflow-live-51475686422-1`，SHA-256 `dc8e03dcff6ccc9d6897a7a0a71537d28744385b6fc24c4cfc7fd9a85f2e0d5b`。

### 重啟原因

`ragflow-api` 啟動時連不到 OpenSearch 就以退出碼 1 結束，再由 Docker 重啟。修正前兩個階段共退出 17 次，全部早於 OpenSearch 首次健康。17 次的最後一行日誌都是同一個錯誤，只有容器位址不同：

```text
Failed to start RAGFlow: initialize doc engine: failed to create doc engine: failed to ping OpenSearch: dial tcp 172.30.93.2:9201: connect: connection refused
```

原因是 `depends_on` 沒有包含 OpenSearch。加入 `service_healthy` 後，`ragflow-api` 都在 OpenSearch 健康後約 0.5 秒才啟動。沒有調整重啟上限或等待時間。

完整時間軸與每次退出前的日誌在附件的 `engine-restarts-startup.json`、`engine-restarts-restore.json`。

### 連線路徑

`ragflow-api` 另接 `ragflow-host` 網路，其他服務不變。以下取自修正後的執行中容器（附件 `network.json`）：

- 只有 `ragflow-api` 接上非 internal 網路，也只有它發布連接埠，位址為 `127.0.0.1:9380`。
- 容器主動連外全部失敗。宿主連同一組目標都成功，容器連 OpenSearch 也成功，表示探測本身有效：

| 目標 | 修正前（只有 internal 網路） | 修正後 |
| --- | --- | --- |
| 公開位址 `1.1.1.1:443` | 連線失敗 | 逾時 |
| 公開網域 `github.com` | 無法解析 | 無法解析 |
| 雲端中繼資料 `169.254.169.254:80` | 連線失敗 | 逾時 |

中途發現一個缺口：只關閉 IP masquerade 時，容器仍能解析公開網域（run 51474771516）。依 [Moby v28.0.4 原始碼](https://github.com/moby/moby/blob/v28.0.4/libnetwork/resolver.go#L531-L542)，接上非 internal 網路後，Docker 會從宿主代為查詢，查詢內容可藉此流出。因此將 `ragflow-api` 的 `dns` 設為容器自身，並列為必要檢查。

### 驗收對照

| 驗收項 | 依據 | 限制 |
| --- | --- | --- |
| 發布埠可連且為必要檢查 | `published_port_reachable=true`；`test_start_requires_published_port_and_no_restart` 驗證連不上時 `start` 失敗 | — |
| 只有 API 對宿主開放 | `network.json` 的實際網路與連接埠；`test_only_ragflow_api_is_reachable_from_host_and_tenants_share_no_network` 的負例包含資料庫接錯網路、發布連接埠與監聽 `0.0.0.0` | — |
| 容器不能主動連外 | 上表 | 只測 TCP 與名稱解析。關閉 masquerade 是讓回應回不來，沒有證明封包不會送出，正式主機仍需出站防火牆 |
| 專屬租戶不共用網路 | 主機上的 Compose 實際合併兩個租戶，網路名稱與連接埠各自獨立（`compose-config.json`）；缺少覆寫、共用名稱的負例會被拒收 | 只解析設定，沒有啟動專屬租戶 |
| 重啟次數為 0 | 上表，兩個階段都列為必要檢查 | 主機或 Docker 重新啟動時，`depends_on` 不保證順序 |
| 未啟用 OpenSearch 時仍可解析 | `elasticsearch`、`infinity` profile 都由主機上的 Compose 解析成功 | 沒有啟動這兩種引擎，也沒有替它們加入等待 |
| 只保留一條連線路徑 | `BASE_URL` 為 `127.0.0.1:9380`，overlay 不再設定位址。embedding 的就緒檢查改由 `ragflow-api` 容器內查詢 | — |
| 故障演練未放寬 | 停止 API 時由等滿 5 秒的 `RAGFLOW_TIMEOUT` 變成立即的 `RAGFLOW_TRANSPORT_ERROR`。三種故障都仍為 `UNKNOWN`、`fallback_used=false`、0 筆內容 | 發現 1、5、6 不在本卡範圍 |

離線測試：`tests/test_ragflow_live_measurement.py` 與 `tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py` 共 83 項通過。`python3 scripts/validate_repository.py` 通過。候選 SHA 的 hosted 量測與 CI 結果列在 PR。

## 文件引擎停止時的判定（VOICE-E2E-TRAVEL-01-DEV-40）

任務 `VOICE-E2E-TRAVEL-01-DEV-40`（Owner `Claude2`、Reviewer `Antigravity2`）處理發現 6。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由原卡在合併後更新缺件說明。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements`，也不能代替其他外部驗收。**

### 實機回應

兩次執行的回應相同，每次在文件引擎停止時查 2 題：

| 情境 | HTTP | `code` | 去識別後的引擎訊息 |
| --- | --- | --- | --- |
| 文件引擎停止 | 200 | 102 | `retrieval search failed: search failed: search failed: opensearch: search index "ragflow_[ID]": search failed: search request failed: dial tcp: lookup [ADDRESS] on [ADDRESS]: server misbehaving` |
| 對照：引擎正常，資料集不存在 | 200 | 404 | `Resource not found` |

- 對照組沿用正式請求，只換成不存在的 dataset。結果另存在 `missing_dataset_control`，不計入 `only_official_retrieval_attempted`。
- 訊息先遮蔽秘密，再遮蔽位址與識別碼，最後截至 400 字。

### 判定

兩者可以區分，所以放寬這一種情況。只看 `code` 不夠：依 [`v1.1.0` 原始碼](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/handler/dataset.go#L1195-L1202)，檢索過程中權限以外的錯誤都回 102。

- `_parse_response_payload` 只在 `code` 為 102 且整段訊息符合上述格式時回 `retryable=true`。
- 其他引擎錯誤維持 `false`，包括訊息缺漏或型別錯誤、文件引擎有回應但拒絕查詢、embedding 服務連不上。
- 狀態仍為 `UNKNOWN`、原因仍為 `RAGFLOW_API_ERROR`、`fallback_used=false`、0 筆內容。引擎訊息不寫入檢索結果或日誌。
- 沒有加入自動重送或熔斷。

**限制**：只涵蓋實測到的一種格式，即容器停止後服務名稱無法解析。連線遭拒、連線逾時，以及以固定 IP 連線的文件引擎都沒有量測，仍為 `false`。升版後訊息可能改變，須重新量測；故障演練已將此判定列為必要檢查。

### 呼叫端

目前沒有正式程式依檢索結果的 `retryable` 重送查詢，因此這項修改不會造成重複查詢：

| 呼叫端 | 處理方式 |
| --- | --- |
| `ragflow_sync.knowledge_search` | 原樣回傳結果，稽核紀錄不含 `retryable`。每次呼叫只送一個請求 |
| `services/source_context/knowledge.py` 的 `search`（文字、語音與商家工作） | 只回傳 `KnowledgeResult`，不含 `retryable` |
| `services/voice/gateway.py` 的 `TravelGateway._execute` | 固定回 `retryable=False`，不讀取檢索結果的值 |

### 執行結果

| 項目 | 修正前 `ce5b93d` | 修正後 `2af91da` |
| --- | --- | --- |
| 文件引擎停止時的 `retryable` | `false` | `true` |
| 資料集不存在時的 `retryable` | `false` | `false` |
| 匯入、計分、隔離 | 通過 | 通過 |
| 更新演練 | 通過 | 通過，3 份文件，舊版命中 0 |
| 撤回演練 | 通過 | 通過，2 份文件，撤回後命中 0 |
| 故障演練 | 通過（當時沒有此項檢查） | 通過，7 項檢查，三種故障各 2 題 |
| 還原演練 | 通過 | 通過，12 項檢查，38 題，跨租戶命中 0 |
| 秘密掃描命中、殘留容器與磁碟區 | 0、無 | 0、無 |

- 修正前：[run 51539358235](https://github.com/ajoe734/travel-ai-platform/actions/runs/51539358235)，SHA `ce5b93d258b16261c5a128d57caa6b3500232582`。附件 `ragflow-live-51539358235-1`，SHA-256 `d02be3fc519d4f33affce0b4024cd2f6ea0d2061c808710802cc194b26c4817a`。
- 修正後：[run 51541434917](https://github.com/ajoe734/travel-ai-platform/actions/runs/51541434917)，SHA `2af91daf9f84ed03196bbe77722a2850e4c30c16`。附件 `ragflow-live-51541434917-1`，SHA-256 `5d5ce4c327444aa324d180e055ec0ad5b64dcdbe09d283bc142dc44980efb06d`。
- 兩份附件都保留至 2027-03-24，未提交到 repo。
- `2af91da` 是量測所屬的最終程式版本，之後的提交只改文件。

### 驗收對照

| 驗收項 | 依據 | 修正前 `1c5367c`（只加測試） | 修正後 `2af91da` |
| --- | --- | --- | --- |
| 只有實測的文件引擎故障可重試；資料集錯誤、訊息缺漏或型別錯誤等 14 種情況不可重試 | `test_only_measured_doc_engine_outage_is_retryable` | 失敗，實測故障回 `false` | 通過 |
| 所有引擎錯誤為 `UNKNOWN`、無備援、0 筆，結果與日誌不含引擎訊息 | 同上，逐項檢查 | 同上 | 通過 |
| 故障演練要求文件引擎停止時可重試 | `test_outage_drill_requires_doc_engine_outage_to_be_retryable` | 失敗，沒有此項檢查 | 通過 |
| 對照組與故障查詢分開，結果異常時演練失敗 | `test_outage_drill_keeps_control_apart_from_outage_rows`、`test_outage_drill_rejects_unexpected_control` | 通過 | 通過 |
| 訊息遮蔽秘密、位址與識別碼後才截短 | `test_wire_facts_handles_error_bodies`、`test_engine_message_hides_addresses_and_ids`、`test_engine_message_redacts_before_truncating` | 通過 | 通過 |

本機以 Python 3.12.3 執行 `tests/full_v1/source_context/test_ragflow_retrieval.py` 與 `tests/test_ragflow_live_measurement.py`：修正前 155 項中 2 項失敗，修正後 155 項通過。`python3 scripts/validate_repository.py` 通過。最終候選以該 SHA 的 CI 為準。

## 舊版清除、撤回逾時與上傳遭拒（VOICE-E2E-TRAVEL-01-DEV-41）

任務 `VOICE-E2E-TRAVEL-01-DEV-41`（Owner `Claude2`、Reviewer `Antigravity2`）補驗先前只有假引擎或合成伺服器結果的三種情境。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由原卡在合併後更新缺件說明。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements`，也不是固定候選 `867d35bb` 的驗收證據。**

- 執行：[run 51549198154](https://github.com/ajoe734/travel-ai-platform/actions/runs/51549198154)，手動觸發，SHA `9134d0ae975af67613fc2b7a5d2654b6e3c0cfbd`。這是量測所屬的最終程式版本，之後的提交只改文件。
- 附件：`ragflow-live-51549198154-1`，SHA-256 `be71077007ac6d36ee37cb41a17c5fee5ba3336956e554f594d9f11eeba14dd2`，保留至 2027-03-24，未提交到 repo。
- 九項必要結果全部通過，沒有未量測的項目。秘密掃描比對 14 項，命中 0。容器與磁碟區全數移除。

### 實機結果

三種情境都走正式入口，沒有發現產品缺陷，產品程式未修改。

| 情境 | 步驟 | 引擎與紀錄的實際結果 |
| --- | --- | --- |
| 清除舊版，3 份文件 | 新版 `INDEXED` 且查詢已引用第 2 版後，對第 1 版呼叫 `withdraw_source_document(withdraw_governance=False)` | 清除前舊版仍在引擎內。清除後 3 份都回 `DELETED`／`OK`，引擎查無舊版，第 2 版仍為 `COMPLETED`。查詢仍引用第 2 版的新內容，舊版命中 0 |
| 撤回逾時，1 份文件 | 暫停 `ragflow-api` 時撤回 | 等滿 30.0 秒後回 `DISABLE_FAILED:TIMEOUT`，紀錄為 `WITHDRAW_PENDING`，`retryable=true` |
| | 恢復後、重試前查詢 | 文件仍在引擎內，但平台命中 0 |
| | 呼叫 `retry_pending_delete` | 回 `DELETED`／`OK`，引擎查無文件，平台命中 0 |
| 上傳遭拒，1 份 `.bin` 檔 | 經 `sync_source_document` 上傳 | 引擎拒收：`This type of file has not been supported yet!`，紀錄為 `upload_state='FAILED'` |
| | 撤回 | 以 `UPLOAD_NEVER_ACCEPTED_CONFIRMED` 結案為 `DELETED` |

「引擎查無文件」指引擎對該文件識別明確回覆 `you don't own the document`。逾時、授權或其他錯誤都不算。

既有項目的檢查沒有刪除或放寬，本次結果如下：

| 項目 | 結果 |
| --- | --- |
| 匯入、計分、隔離 | 通過，28 份文件全部索引完成，跨租戶命中 0 |
| 撤回演練 | 通過，2 份文件，撤回後命中 0 |
| 故障演練 | 通過，三種故障各 2 題 |
| 還原演練 | 通過，25 份文件全數恢復，38 題排序無變動，跨租戶命中 0 |

### 量測方式

- 後兩種情境使用補充合成文件，內容寫在量測腳本內，不參與計分，並在還原演練前清除。`corpus.json` 與 `annotations.json` 未修改，雜湊記在附件的 `measurement.json`。
- 新演練排在計分、延遲與隔離之後。
- 三種情境都列入 `measurement.json` 的必要結果。檢查未通過、沒有樣本或步驟未執行時，整體為 `failed`。引擎若接受 `.bin` 檔，該項標為 `not_measured` 並單獨列出，整體同樣不算通過。

### 限制

- 30 秒是量測連接器設定的 `timeout_seconds`，正式預設為 10 秒。本次只證明逾時後的狀態與重試結果，不能用來決定時限。
- 只測到停用請求逾時。刪除請求逾時、上傳逾時與建立 dataset 逾時都沒有實機量測。
  - 後續（DEV-43）：刪除與上傳逾時已補驗，見[下文](#刪除逾時上傳逾時與上傳結果不明voice-e2e-travel-01-dev-43)。
  - 後續（DEV-45）：建立 dataset 逾時已補驗，見[下文](#建立-dataset-逾時與解析中斷voice-e2e-travel-01-dev-45)。
- 重試時文件仍在引擎內，所以 `REMOTE_DOCUMENT_ALREADY_ABSENT`（重試前文件已消失）只有離線測試，實機沒有出現。DEV-43 也沒有出現。
- 上傳遭拒只測不支援的副檔名。檔案過大等其他拒收原因，以及上傳結果不明（`DISPATCHING`、`UNKNOWN`）都沒有實機量測。
  - 後續（DEV-43）：上傳結果不明已補驗，見[下文](#刪除逾時上傳逾時與上傳結果不明voice-e2e-travel-01-dev-43)。其他拒收原因仍未量測。
- 三種情境的文件都很短，進入引擎的每份只有一個片段，且沒有並行操作。

### 驗收對照

「修正前」是以 `adfe5c7` 的量測腳本執行本卡的測試，「修正後」為 `9134d0a`。

| 驗收項 | 離線測試 | 修正前 | 修正後 |
| --- | --- | --- | --- |
| 清除每一份舊版；清除不完整、新版遺失或沒有樣本時失敗；新版未索引完成時保留舊版 | `test_update_drill_clears_every_superseded_version`、`test_update_drill_rejects_incomplete_cleanup`、`test_update_drill_without_samples_fails`、`test_update_drill_keeps_old_version_until_new_one_is_indexed` | 失敗 | 通過 |
| 撤回逾時後收斂，兩種收斂原因都接受；各項缺陷逐一判定失敗；發生例外時仍恢復引擎 | `test_withdrawal_timeout_drill_converges_after_recovery`、`test_withdrawal_timeout_drill_accepts_delete_that_already_took_effect`、`test_withdrawal_timeout_drill_rejects_each_defect`、`test_withdrawal_timeout_drill_always_resumes_the_engine` | 失敗 | 通過 |
| 上傳遭拒後結案；各項缺陷逐一判定失敗；引擎接受檔案時標為未量測並清除 | `test_rejected_upload_drill_closes_the_record`、`test_rejected_upload_drill_rejects_each_defect`、`test_accepted_upload_is_reported_as_not_measured_and_removed` | 失敗 | 通過 |
| 整體結果要求每一項都通過 | `test_overall_result_requires_every_drill` | 失敗 | 通過 |
| 演練順序與補充文件不影響語料 | `test_new_drills_run_after_scored_phases_and_before_restore`、`test_supplementary_documents_stay_out_of_the_corpus` | 失敗 | 通過 |
| 撤回與重試使用正式入口，引擎訊息遮蔽後才寫入 | `test_withdraw_and_retry_use_the_official_entry_points`、`test_ingest_records_the_engine_rejection_without_secrets` | 失敗 | 通過 |

本機以 Python 3.12.3 執行 `pytest tests/test_ragflow_live_measurement.py`：修正前 165 項中 36 項失敗，修正後 165 項通過。離線測試使用假引擎，只驗證演練的判定；實機結果以上述 run 為準。`python3 scripts/validate_repository.py` 通過。最終候選以該 SHA 的 CI 為準。

## 刪除逾時、上傳逾時與上傳結果不明（VOICE-E2E-TRAVEL-01-DEV-43）

任務 `VOICE-E2E-TRAVEL-01-DEV-43`（Owner `Claude2`、Reviewer `Antigravity2`）補驗 DEV-41 列為未量測的逾時與結果不明情境。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由原卡在合併後更新缺件說明。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements`，也不是固定候選 `867d35bb` 的驗收證據。**

- 執行：[run 51567759054](https://github.com/ajoe734/travel-ai-platform/actions/runs/51567759054)，手動觸發，SHA `29a12b0cc49d55d7483afd98b53451438805ccff`。這是量測所屬的最終程式版本，之後的提交只改文件。
- 附件：`ragflow-live-51567759054-1`，SHA-256 `0b9a8dd428d90aacef7534b9af9a1d3fc034e320a68b8f0a7f55f46975c06dcb`，保留至 2027-03-24，未提交到 repo。
- 十二項必要結果全部通過。秘密掃描比對 14 項，命中 0。容器與磁碟區全數移除。
- 量測步驟共 6 分 47 秒（上限 70 分鐘），其中新演練 78.6 秒。

所有情境都走正式入口，沒有發現產品缺陷，產品程式未修改。

### 真實逾時

量測端只在指定請求送出前暫停 `ragflow-api`，逾時由真實連線等滿時限產生（附件標示 `evidence_kind=real_timeout`）。

| 情境 | 步驟 | 實際結果 |
| --- | --- | --- |
| 刪除逾時 | 撤回：停用成功後，刪除請求送出時引擎已暫停 | 停用回 `code` 0。刪除等滿 30.0 秒後回 `DELETE_UNKNOWN:TIMEOUT`，紀錄為 `WITHDRAW_PENDING`，`retryable=true` |
| | 恢復後、重試前查詢 | 文件仍在引擎內，平台命中 0 |
| | 呼叫 `retry_pending_delete` | 回 `DELETED`／`OK`，引擎明確回報查無文件，平台命中 0 |
| 上傳逾時 | 上傳請求送出時引擎已暫停 | 等滿 10.0 秒後回 `TIMEOUT`，已提交紀錄為 `upload_state=UNKNOWN` |
| | 恢復後查詢引擎，最多等 30 秒 | 引擎內沒有這份文件 |
| | 以相同參數與同一筆批准重跑同步 | 沒有再次上傳，維持 `UNKNOWN`／`REMOTE_DOCUMENT_NOT_CONFIRMED` |
| | 撤回 | 維持 `WITHDRAW_PENDING`，沒有宣稱已刪除，平台命中 0 |

### 量測端注入

以下的上傳結果由量測端製造（附件標示 `evidence_kind=injected_by_measurement`），不能當作真實逾時的證據。每種情境使用不同文件，注入之後的請求都由真實引擎處理。

| 情境 | 注入方式 | 已提交紀錄 | 收斂結果 |
| --- | --- | --- | --- |
| 回應遺失後重跑同步 | 引擎收件並回 `code` 0 後，丟棄回應並拋出 `TimeoutError` | `UNKNOWN` | 接回同一份文件並觸發解析，`INDEXED` 且查詢可引用。之後撤回為 `DELETED` |
| 回應遺失後直接撤回 | 同上 | `UNKNOWN` | 依檔名找到文件並刪除，`DELETED`／`OK`，引擎查無文件 |
| 呼叫端中斷 | 引擎收件後拋出連接器不攔截的例外 | `DISPATCHING` | 重跑同步接回同一份文件，`INDEXED` 且可引用。之後撤回為 `DELETED` |
| 引擎沒有收件 | 不送出請求就拋出 `TimeoutError` | `UNKNOWN` | 重跑同步維持 `UNKNOWN`，撤回維持 `WITHDRAW_PENDING`，平台命中 0 |

引擎收件的三種情境中，尚未解析的文件都回報 `ingestion_status=UNSTART`，因此重跑同步會觸發解析。`RECONCILE_UPLOAD` 遇到 `CREATED` 時會視為已排程而不觸發解析，但本次沒有出現這個狀態，文件也沒有停住。

### 送出的請求

欄位為實際送出的次數。量測端自己的查詢使用另一個連接器，不計入。

| 情境 | 上傳 | 依檔名查詢 | 更新或停用 | 觸發解析 | 刪除 | 依識別查詢 | 引擎內文件數的最大值 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 刪除逾時（撤回與重試） | 不計入 | 0 | 2 | 0 | 2 | 1 | 1 |
| 上傳逾時 | 1 | 2 | 0 | 0 | 0 | 0 | 0 |
| 回應遺失後重跑同步 | 1 | 1 | 2 | 1 | 1 | 3 | 1 |
| 回應遺失後直接撤回 | 1 | 1 | 1 | 0 | 1 | 1 | 1 |
| 呼叫端中斷 | 1 | 1 | 2 | 1 | 1 | 3 | 1 |
| 引擎沒有收件 | 0（嘗試 1） | 2 | 0 | 0 | 0 | 0 | 0 |

- 刪除逾時的文件先以一般連接器匯入，該次上傳不在紀錄範圍內。
- `v1.1.0` 會把同名的重複上傳改名為 `檔名(1)`，所以文件數以檔名中的操作標記計算，改名後的重複文件也會算入。
- 紀錄只有方法、路徑類別、是否送出、耗時、HTTP 狀態與 `code`，沒有標頭、內容、識別碼或憑證。

### 未量測的分支

以下分支本次沒有出現，只有離線測試，**不得推定實機通過**。附件的 `unmeasured_branches` 也有列出前兩項。

- 刪除逾時後，引擎在恢復時自行完成刪除，重試回 `REMOTE_DOCUMENT_ALREADY_ABSENT`。
- 真實上傳逾時後引擎已收件，由重跑同步接回。注入的回應遺失走過同一段程式，但不能代替真實逾時。
- 引擎對尚未解析的文件回報 `CREATED`。
  - 後續（DEV-44）：在觸發解析前後取樣，仍沒有出現，見[下文](#更新中繼資料逾時與觸發解析結果不明voice-e2e-travel-01-dev-44)。

### 限制

- 上傳時限 10 秒與其他操作的 30 秒都是量測設定，不是正式時限。正式預設分別為 120 秒與 10 秒，本次結果不能用來決定時限。
- 逾時是以暫停容器製造，沒有測網路中斷、引擎處理過慢或大型檔案傳到一半。
- 「引擎內沒有這份文件」依據文件清單查詢。引擎若留下未列入清單的殘餘資料，本次無法得知。
- 沒有收件的兩份紀錄依契約停在 `WITHDRAW_PENDING`，沒有測長時間後的處理。
- 建立 dataset、更新中繼資料與觸發解析的逾時都沒有實機量測。
  - 後續（DEV-44）：後兩項已補驗，見[下文](#更新中繼資料逾時與觸發解析結果不明voice-e2e-travel-01-dev-44)。
  - 後續（DEV-45）：建立 dataset 逾時已補驗，見[下文](#建立-dataset-逾時與解析中斷voice-e2e-travel-01-dev-45)。
- 每種情境只執行一次，各用一份短文件，沒有並行操作。

### 驗收對照

新測試以記憶體資料庫與假引擎執行正式的 `ragflow_sync` 與連接器，只驗證演練的判定；實機結果以上述 run 為準。

| 驗收項 | 實機依據 | 離線測試 |
| --- | --- | --- |
| 刪除逾時後收斂 | `drill-delete-timeout.json`，8 項檢查 | `test_delete_timeout_drill_*`，含 12 種缺陷 |
| 上傳逾時後不重送 | `drill-upload-timeout.json`，9 項檢查 | `test_upload_timeout_drill_*`，兩種收斂結果與 7 種缺陷 |
| 回應遺失的兩條路徑、`DISPATCHING` 中斷、未收件 | `drill-upload-unknown.json`，4 種情境 | `test_upload_unknown_drill_*`，含重複上傳、`CREATED`、誤報已刪除與缺少任一情境 |
| 記錄請求方法與次數，文件數不超過 1 | 上節表格 | `test_fault_transport_acts_once_and_records_no_sensitive_values` |
| 真實逾時與注入分開 | 各檔的 `evidence_kind` 與每個請求的 `fault`、`seconds` | 沒有等滿時限的逾時會被判定失敗 |
| 列為必要結果，例外時恢復引擎 | `measurement.json` 的十二項結果 | `test_overall_result_requires_every_drill`、`test_timeout_drills_always_resume_the_engine` |
| 既有檢查未放寬 | 既有九項全部通過：匯入 28 份、故障演練 6 次、還原 25 份且排序無變動、跨租戶命中 0 | 以 `7095489` 的測試檔執行新腳本，165 項中 164 項通過。唯一失敗的是列舉演練順序的測試，已改為包含新演練 |
| 語料與標註不變 | 附件記錄的雜湊與檔案相符：語料 `ee8cd48d…`、標註 `11fc0ac2…` | `test_supplementary_documents_stay_out_of_the_corpus` |

本機以 Python 3.12.3 執行 `pytest tests/test_ragflow_live_measurement.py`，208 項通過。以 `7095489` 的腳本執行同一測試檔時，因沒有新演練而在載入階段失敗。`python3 scripts/validate_repository.py` 通過。最終候選以該 SHA 的 CI 為準。

## 更新中繼資料逾時與觸發解析結果不明（VOICE-E2E-TRAVEL-01-DEV-44）

任務 `VOICE-E2E-TRAVEL-01-DEV-44`（Owner `Claude2`、Reviewer `Antigravity2`）補驗 DEV-43 列為未量測的兩種逾時。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由 Supervisor 在合併後核對並更新缺件說明。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements`，也不是固定候選 `867d35bb` 的驗收證據。**

- 執行：[run 51577205760](https://github.com/ajoe734/travel-ai-platform/actions/runs/51577205760)，手動觸發，SHA `ea9c8e350cc06c8ef3310388a06f39c3d0492f4d`。這是量測所屬的最終程式版本，之後的提交只改文件。
- 附件：`ragflow-live-51577205760-1`，SHA-256 `90da75366e6aa8adad780f3754e65cc223796116a0e4f8472b4785e5653bf1ce`，保留至 2027-03-24，未提交到 repo。
- 十六項必要結果全部通過。秘密掃描比對 14 項，命中 0。容器與磁碟區全數移除。
- 量測步驟共 10 分 11 秒（上限 70 分鐘），其中新演練 3 分 23 秒。

**解析請求沒有送達引擎時，文件會停在 `UNKNOWN`，重跑同步與索引對帳都不會恢復。** 演練「通過」表示停住有如實記錄，且恢復步驟有效，不表示它會自行收斂。

這是「不得重送解析」契約的預期結果，不是與契約不符的缺陷，因此產品程式與規格都沒有修改。撤回停住的版次，再以新版次同步，可讓同一來源重新可用。步驟見[維運手冊第 5 節](../../operations/ragflow.md#5-故障降級撤回傳播與索引重建)的「解析結果不明而停住」。

### 真實逾時的結果

量測端只在指定請求送出前暫停 `ragflow-api`，由真實連線等滿 30 秒（附件標示 `evidence_kind=real_timeout`）。

| 情境 | 步驟 | 實際結果 |
| --- | --- | --- |
| 更新中繼資料逾時 | 上傳成功後，更新請求送出時引擎已暫停 | 等滿 30.0 秒後回 `TIMEOUT`。已提交紀錄為 `UPLOADED`、`metadata_synced=false`、`parse_state=NOT_REQUESTED`，文件識別與引擎內的文件相同 |
| | 恢復後查詢引擎，最多等 30 秒 | 引擎沒有執行暫停期間送出的更新 |
| | 以相同參數與同一筆批准重跑同步 | 沿用同一份文件，補完更新並觸發解析，`INDEXED` 且可引用。上傳與解析各送出一次 |
| 觸發解析逾時 | 解析請求送出時引擎已暫停 | 等滿 30.0 秒後回 `TIMEOUT`。已提交紀錄為 `parse_state=UNKNOWN`、`parse_attempt=1`、`metadata_synced=true` |
| | 恢復後取樣 30 秒，共 31 次 | `ingestion_status` 都是 `UNSTART`，引擎沒有執行這次請求 |
| | 重跑同步兩次 | 都先查詢引擎，回 `UNKNOWN`／`PARSE_STATUS_UNCONFIRMED`，沒有再次送出解析 |
| | 索引對帳一次 | `parse_state` 仍為 `UNKNOWN`，平台命中 0。`index_state` 由 `LAGGING` 變為 `PENDING` |
| | 撤回第 1 版（`withdraw_governance=False`），以第 2 版重新核准並同步 | 舊文件已從引擎清除。第 2 版 `INDEXED` 且可引用，第 1 版命中 0 |

### 量測端注入的結果

以下由量測端製造（附件標示 `evidence_kind=injected_by_measurement`），不能當作真實逾時的證據。三種情境的已提交紀錄都是 `parse_state=UNKNOWN`、`parse_attempt=1`。

| 情境 | 注入方式 | 重跑同步的結果 | 最終結果 |
| --- | --- | --- | --- |
| 解析回應遺失 | 引擎收件並回 `code` 0 後丟棄回應 | 先查詢引擎，狀態為 `RUNNING`，回 `PARSE_ALREADY_RUNNING` | 收斂。`INDEXED` 且可引用 |
| 解析請求未送達 | 不送出請求就拋出 `TimeoutError` | 兩次都是 `UNKNOWN`／`PARSE_STATUS_UNCONFIRMED`，對帳後仍為 `UNKNOWN` | 停住。撤回第 1 版（`withdraw_governance=False`）後，第 2 版可引用 |
| 解析請求未送達，連同來源一起撤回 | 同上 | 同上 | 停住。以預設參數撤回後，第 3 版可引用。第 2 版是撤回來源時寫入的版次 |

### 正常觸發解析時的狀態

另以一份文件正常同步，只在解析請求前後查詢狀態，不注入故障。

| 時間 | 取樣 | `ingestion_status` |
| --- | --- | --- |
| 觸發前 1.0 秒 | 10 次 | `UNSTART` |
| 收到回應後 0.02 至 0.49 秒 | 13 次 | `RUNNING` |
| 收到回應後 0.52 秒 | 1 次 | `COMPLETED` |

**`CREATED` 在觸發前後都沒有取樣到，標為未量測。** 送出請求到收到回應之間沒有取樣，`CREATED` 與 `SCHEDULED` 可能在這段時間短暫出現。

依 [`v1.1.0` 原始碼](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/entity/document.go#L114-L145)，文件狀態取自最近一次解析工作，沒有工作時為 `UNSTART`。據此推論 `CREATED` 只會在觸發之後出現，與現行程式把它視為已排程一致。這是讀碼推論，不是實測結果。

### 各情境送出的請求

欄位為停住或收斂為止實際送出的次數，不含之後的撤回與新版次。量測端自己的查詢不計入。

| 情境 | 上傳 | 更新中繼資料 | 觸發解析 | 依識別查詢 | 引擎內文件數 |
| --- | --- | --- | --- | --- | --- |
| 更新中繼資料逾時 | 1 | 2 | 1 | 2 | 1 |
| 觸發解析逾時 | 1 | 1 | 1 | 3 | 1 |
| 解析回應遺失 | 1 | 1 | 1 | 3 | 1 |
| 解析請求未送達（兩種撤回方式相同） | 1 | 1 | 0（嘗試 1） | 3 | 1 |

三次恢復都由新版次另送上傳與解析各一次，沒有對停住的文件重送。

### 沒有出現的分支

以下分支只有離線測試或沒有測試，**不得推定實機通過**。前五項也列在附件的 `unmeasured_branches`。

- 更新中繼資料逾時後，引擎在恢復時自行完成更新。
- 觸發解析逾時後，引擎在恢復時自行開始解析，由重跑同步接回。注入的回應遺失走過同一段程式，但不能代替真實逾時。
- 重跑同步時解析已完成（`PARSE_ALREADY_DONE`）。
- 觸發前出現 `CREATED`。
- 觸發後出現 `CREATED` 或 `SCHEDULED`。
- 解析結果不明後，引擎回報 `FAILED`、`STOPPED` 或 `STOPPING`。
- 程序在解析送出前後中斷，紀錄停在 `parse_state=DISPATCHING`。
  - 後續（DEV-45）：兩種中斷都已補驗，見[下文](#建立-dataset-逾時與解析中斷voice-e2e-travel-01-dev-45)。

### 本次限制

- 30 秒的請求時限與 30 秒的等待時間都是量測設定，不是正式時限，不能用來決定正式值。
- 停住的情況只觀察約 30 秒，並重跑同步兩次、對帳一次，沒有長時間觀察。
- 逾時是以暫停容器製造，沒有測網路中斷或引擎忙碌。
- 建立 dataset 逾時仍未量測。
  - 後續（DEV-45）：已補驗，見[下文](#建立-dataset-逾時與解析中斷voice-e2e-travel-01-dev-45)。
- 每種情境只執行一次，各用一份短文件，沒有並行操作。

### 本卡驗收對照

新測試以記憶體資料庫與假引擎執行正式的 `ragflow_sync` 與連接器，只驗證演練的判定；實機結果以上述 run 為準。

| 驗收項 | 實機依據 | 離線測試 |
| --- | --- | --- |
| 更新中繼資料逾時 | `drill-metadata-timeout.json`，7 項檢查 | `test_metadata_timeout_drill_*`，兩種結果與 11 種缺陷 |
| 觸發解析逾時 | `drill-parse-timeout.json`，11 項檢查 | `test_parse_timeout_drill_*`，收斂、停住與 15 種缺陷 |
| 解析回應遺失、解析請求未送達 | `drill-parse-unknown.json`，三種情境共 34 項檢查 | `test_parse_unknown_drill_*`，5 種缺陷與缺少任一情境 |
| 停住不得寫成已收斂 | 附件的 `outcome=stuck_unknown` 與 `record_after_resync` | 紀錄或對帳回報 `SCHEDULED` 時判定失敗 |
| 停住後以正式入口恢復 | 附件的 `recovery`，三次都成功 | 舊文件未清除、新版不能引用時判定失敗 |
| 解析前後的狀態順序 | `drill-parse-status.json`，5 項檢查 | `test_parse_status_drill_*`，三種狀態順序與 4 種缺陷 |
| 真實逾時與注入分開 | 各檔的 `evidence_kind` 與每個請求的 `fault`、`seconds` | 沒有等滿時限的逾時會被判定失敗 |
| 列為必要結果，例外時恢復引擎 | `measurement.json` 的十六項結果 | `test_overall_result_requires_every_drill`、`test_timeout_drills_always_resume_the_engine` |
| 既有十二項未刪除或放寬 | 十二項全部通過：匯入 28 份、故障演練 6 次、還原 25 份且排序無變動、跨租戶命中 0 | 以 `5eb2aa6` 的測試檔執行新腳本，208 項中 207 項通過。唯一失敗的是列舉演練順序的測試，已改為包含新演練 |
| 語料與標註不變 | 附件記錄的雜湊與前次相同：語料 `ee8cd48d…`、標註 `11fc0ac2…` | `test_supplementary_documents_stay_out_of_the_corpus` |

本機以 Python 3.12.3 執行，退出碼都是 0，沒有略過：

| 命令 | 通過 | 失敗 | 略過 |
| --- | --- | --- | --- |
| `pytest tests/test_ragflow_live_measurement.py` | 257 | 0 | 0 |
| `pytest tests/full_v1/source_context/test_ragflow_sync_unit.py` | 42 | 0 | 0 |
| `python3 scripts/validate_repository.py` | 通過 | | |

以 `5eb2aa6` 的腳本執行同一份量測測試時，因沒有新演練而在載入階段失敗。最終候選以該 SHA 的 CI 為準。

## 建立 dataset 逾時與解析中斷（VOICE-E2E-TRAVEL-01-DEV-45）

任務 `VOICE-E2E-TRAVEL-01-DEV-45`（Owner `Claude2`、Reviewer `Antigravity2`）新增依名稱查詢 dataset 的唯讀入口，並補驗前面列為未量測的建立逾時與解析中斷。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由 Supervisor 在合併後核對並更新缺件說明。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements`，也不是固定候選 `867d35bb` 的驗收證據。**

- 執行：[run 51588685159](https://github.com/ajoe734/travel-ai-platform/actions/runs/51588685159)，手動觸發，SHA `87c0aebbaaecd4390a38d337fac44986f00c7901`。這是量測所屬的最終程式版本，之後的提交只改文件。
- 附件：`ragflow-live-51588685159-1`，SHA-256 `8040f21eb200f57d9d9edbb8d2484ed47aa7027da999afc025bf3fe5ccc56b7a`，保留至 2027-03-24，未提交到 repo。
- 二十項必要結果全部通過。秘密掃描比對 14 項，命中 0。容器與磁碟區全數移除。
- 量測步驟共 13 分 18 秒（上限 70 分鐘），其中新演練 2 分 12 秒。

### 引擎的查詢與建立行為

契約依固定提交 `43ee1ef6` 的原始碼擬定，再由實機確認。讀碼與實測結果一致，產品程式因此沒有在量測後修改。

| 問題 | 原始碼 | 實測結果 |
| --- | --- | --- |
| 依名稱查詢存在的 dataset | [`ListByQuery`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/dao/kb.go#L266) 以 `name = ?` 比對 | `code` 0，一筆，識別與建立時相同。嵌入模型顯示為 `BAAI/bge-m3@Builtin`，與建立時相同 |
| 查詢不存在的名稱 | [`ListDatasets`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/dataset/crud.go#L700) 回傳空清單 | `code` 0，0 筆，**不是錯誤**。這點與依檔名查詢文件不同，後者回 `code` 102 |
| 同名重複建立 | [`dedupeDatasetName`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/dataset/crud.go#L347) 自動改名 | HTTP 200、`code` 0，另建一個 `ragflow-live-drill-lookup(1)`。原名稱仍只對應原本的 dataset |
| 只有大小寫不同的名稱 | 由資料庫的比對規則決定，讀碼無法確定 | 引擎回傳一筆，連接器因名稱不完全相同而捨棄，回 `DATASET_NOT_FOUND` |
| 部分相符的名稱（`ragflow-live`） | 不相符 | 0 筆，沒有取得兩個計分用的 dataset |

以不同的嵌入模型接回時回 `EMBEDDING_MODEL_MISMATCH`，沒有取得識別。

### 建立逾時（真實逾時）

量測端只在建立請求送出前暫停 `ragflow-api`，由真實連線等滿 30 秒（附件標示 `evidence_kind=real_timeout`）。

| 步驟 | 實際結果 |
| --- | --- |
| 建立前以同一名稱查詢 | `DATASET_NOT_FOUND` |
| 建立請求送出時引擎已暫停 | 等滿 30.0 秒後回 `UNKNOWN`／`TIMEOUT` |
| 暫停期間查詢 | 同樣等滿 30.0 秒後回 `UNKNOWN`／`TIMEOUT`，沒有誤報為查無 |
| 恢復後取樣 30 秒，共 31 次 | 都是 `DATASET_NOT_FOUND`。**引擎沒有建立** |
| 依維運手冊另送一次建立 | 成功，回傳的名稱與要求的相同，接著以名稱查得同一個識別 |

第二次建立由量測端依手冊步驟送出，不是連接器自動重送。這項演練沒有登記 dataset；登記與匯入由下一項涵蓋。

### 建立回應遺失與解析中斷（量測端注入）

以下由量測端製造（附件標示 `evidence_kind=injected_by_measurement`），不能當作真實逾時或程序當機的證據。注入之後的請求都由真實引擎處理。

| 情境 | 注入方式 | 已提交紀錄或回傳 | 結果 |
| --- | --- | --- | --- |
| 建立 dataset 的回應遺失 | 引擎建立並回 `code` 0 後丟棄回應 | `UNKNOWN`／`TIMEOUT` | 依名稱接回同一個識別並完成登記。匯入一份文件後 `INDEXED` 且可引用。整個情境只送出一次建立請求 |
| 另一個租戶登記同一個 dataset | 無 | PostgreSQL 回 `UniqueViolation` | 拒絕，該租戶沒有留下登記 |
| 解析送出後中斷 | 引擎收件後拋出連接器不攔截的例外 | `parse_state=DISPATCHING`、`parse_attempt=1` | 重跑同步先查詢引擎，狀態為 `RUNNING`，回 `PARSE_ALREADY_RUNNING`。之後 `INDEXED` 且可引用，沒有再次送出解析 |
| 解析送出前中斷 | 不送出請求就拋出同一種例外 | 同上 | 停住。引擎狀態 30 秒內都是 `UNSTART`，重跑同步兩次都回 `PARSE_STATUS_UNCONFIRMED`，紀錄變為 `UNKNOWN`，平台命中 0，沒有重送解析 |
| 　停住後依維運手冊恢復 | 無 | 第 1 版 `DELETED` | 撤回第 1 版（`withdraw_governance=False`）後，第 2 版 `INDEXED` 且可引用，第 1 版命中 0 |

停住是「不得重送解析」契約的預期結果，與 DEV-44 相同。實機結果沒有與契約不符之處。

### 清理

- 三項 dataset 演練使用專用名稱，排在計分、延遲與隔離之後、還原演練之前，沒有使用計分用的兩個租戶 dataset。
- 共建立 4 個演練 dataset，全部從引擎刪除，再以名稱查詢確認查無。唯一登記過的一筆已停用；文件紀錄仍參照它，因此不刪除資料列。
- 正式連接器沒有刪除 dataset 的方法，清理由量測工具直接呼叫 `DELETE /api/v1/datasets`。發生例外時同樣會恢復引擎並清理，由離線測試確認。
- 之後的還原演練 25 份文件全數恢復，38 題排序無變動。

### 仍未量測的分支

以下分支本次沒有出現，只有離線測試，**不得推定實機通過**。前四項也列在附件的 `unmeasured_branches`。

- 建立逾時後，引擎在恢復時自行完成建立。注入的回應遺失走過同一段程式，但不能代替真實逾時。
- 引擎拒絕同名建立。
- 引擎允許同名並存，查詢因此回 `DATASET_NAME_AMBIGUOUS`。
- 中斷後重跑同步時解析已完成（`PARSE_ALREADY_DONE`）。
- 清單滿一頁時的 `INCOMPLETE_DATASET_LIST`。

`DATASET_NOT_EMPTY` 與非內建嵌入模型的顯示名稱，已由 `VOICE-E2E-TRAVEL-01-DEV-46` 補驗，見[非內建嵌入模型的接回](#非內建嵌入模型的接回voice-e2e-travel-01-dev-46)。

### 新演練的限制

- 30 秒的時限與等待時間都是量測設定，不是正式時限，不能用來決定正式值。
- 逾時是以暫停容器製造，中斷是以例外模擬，沒有實際終止程序或中斷網路。
- `resolve_created_dataset` 只能確認名稱唯一、模型相同且沒有文件，不能證明是誰建立的。因此維運手冊要求名稱專屬於單一據點，且建立前先確認查無。
- 每種情境只執行一次，沒有並行操作。

### 新增項目的驗收對照

離線測試以記憶體資料庫與假引擎執行正式的 `ragflow_sync` 與連接器，只驗證判定；實機結果以上述 run 為準。

| 驗收項 | 實機依據 | 離線測試 |
| --- | --- | --- |
| 唯讀查詢能分辨一筆、多筆、查無與未確認 | `drill-dataset-lookup.json`，11 項檢查 | `TestDatasetLookupByName`，含逾時、5xx、授權錯誤與格式錯誤 |
| 端點列入固定清單且一致 | 不適用 | `test_lookup_endpoint_is_part_of_the_pinned_contract` |
| 真實建立逾時 | `drill-dataset-create-timeout.json`，7 項檢查 | `test_dataset_create_timeout_drill_*`，兩種結果與 5 種缺陷 |
| 回應遺失後接回、登記、匯入與引用，只建立一次 | `drill-dataset-create-lost.json`，9 項檢查 | `test_dataset_create_lost_drill_*` |
| 同名重複建立的實際回應；結果不明確不登記 | `drill-dataset-lookup.json` 的 `duplicate_create` | 改名、拒絕與同名並存三種回應，以及無法接回時不登記 |
| 名稱不同、模型不符或已由其他租戶登記時拒絕 | `other_case`、`partial_name`、`other_model` 與 `other_tenant_registration` | `test_only_a_unique_empty_dataset_with_the_same_model_is_resolved`、`test_dataset_found_by_name_cannot_be_registered_by_another_tenant` |
| 解析送出前後中斷，不重送；停住後恢復 | `drill-parse-interrupted.json`，兩種情境共 22 項檢查 | `test_parse_interrupted_drill_*` |
| 列為必要結果；例外時恢復引擎並清理 | `measurement.json` 的二十項結果 | `test_overall_result_requires_every_drill`、`test_dataset_drills_always_resume_the_engine_and_remove_their_datasets` |
| 既有十六項未刪除或放寬 | 十六項全部通過：匯入 28 份、故障演練 6 次、跨租戶命中 0 | 以 `5512565` 的測試檔執行新程式，見下方說明 |
| 語料與標註不變 | 附件記錄的雜湊與前次相同：語料 `ee8cd48d…`、標註 `11fc0ac2…` | `test_supplementary_documents_stay_out_of_the_corpus` |

本機以 Python 3.12.3 執行，沒有略過：

| 命令 | `87c0aeb` | 新測試配 `5512565` 的程式 | `5512565` 的測試配新程式 |
| --- | --- | --- | --- |
| `pytest tests/test_ragflow_live_measurement.py` | 289 通過 | 載入階段失敗，沒有新演練 | 257 項中 256 項通過 |
| `pytest tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py` | 31 通過 | 6 失敗、25 通過 | 25 通過 |
| `python3 -m unittest tests.full_v1.source_context.test_ragflow_sync_unit` | 43 通過 | 1 失敗、42 通過 | 42 通過 |
| `python3 scripts/validate_repository.py` | 通過 | | |

- 最後一欄唯一失敗的是列舉演練順序的測試，已改為包含新演練。
- 比較用的後兩欄都以 `pytest` 執行，包括第三列。
- `services/source_context/ragflow_sync.py` 查證後不需要修改。
- 最終候選以該 SHA 的 CI 為準。

## 非內建嵌入模型的接回（VOICE-E2E-TRAVEL-01-DEV-46）

任務 `VOICE-E2E-TRAVEL-01-DEV-46`（Owner `Claude2`、Reviewer `Antigravity2`）處理前一節留下的缺口：以非內建模型建立的 dataset，在回應遺失後無法接回。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由 Supervisor 在合併後核對並更新缺件說明。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements`，也不代表選定正式嵌入模型或供應商。**

### 原始碼查證

以固定提交 `43ee1ef65c11b15f6979c7a487fed7cc47a3da98` 為準，這一節都是讀碼結果。

| 問題 | 原始碼 | 結論 |
| --- | --- | --- |
| 建立時接受哪種名稱 | [`validateDatasetEmbeddingModel`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/dataset/helpers.go#L153) 只要求含 `@` 且兩側非空；上游測試 [`helpers_model_ref_test.go`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/dataset/helpers_model_ref_test.go#L31) 明列三段式合法 | **兩段式與三段式都接受。** 官方 API 文件只寫兩段式 |
| 名稱如何切分 | [`ParseCompositeModelName`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/common/model.go#L80) | 最右兩段是實例與供應商，其餘（可含 `@`）是模型名稱 |
| 省略實例時用哪一個 | 同上，[第 87 行](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/common/model.go#L87) | 固定使用名為 `default` 的實例。沒有這個實例時，[建立會失敗](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/model_factory.go#L885) |
| 實例名稱從何而來 | [`CreateProviderInstanceRequest`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/model_service.go#L434) 必填，[格式](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/model_service.go#L421)限英數、底線、連字號與漢字 | 由登記供應商的人自訂，**登記時沒有預設值** |
| 建立時存下什麼 | [`CreateDataset`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/dataset/crud.go#L254) | 原樣存下請求中的名稱，並另存模型紀錄的識別。建立回應顯示請求中的名稱 |
| 清單如何顯示 | [`ListDatasets`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/dataset/crud.go#L900) 呼叫 [`ResolveTenantModelDisplayName`](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/memory.go#L1795) | 有模型紀錄時，以目前的模型、實例與供應商組成 `模型@實例@供應商`。內建模型沒有模型紀錄，原樣顯示存下的名稱 |

### 做法

建立端點接受三段式，因此連接器從建立、接回到登記都使用引擎的完整名稱，並保留全等比對，沒有新增第二套比對規則。

- `create_dataset` 與 `resolve_created_dataset` 只接受 `模型@實例@供應商`，內建模型為 `模型@Builtin`。省略實例時拋出 `ValueError`，不送出請求。
- 舊程式的缺陷在於建立時接受兩段式名稱，而清單顯示三段式，之後以同一名稱接回必定得到 `EMBEDDING_MODEL_MISMATCH`。舊程式若一開始就用三段式，其實已可接回；修正是在建立前就擋下無法確認實例的名稱。
- 不把兩段式自動補成 `default`。`default` 只是引擎在省略時的假設，不能證明呼叫端要的是這個實例。
- `register_tenant_dataset` 沒有修改。它只記錄名稱，不參與接回判定。

### 實機結果

- 執行：[run 51600874005](https://github.com/ajoe734/travel-ai-platform/actions/runs/51600874005)，手動觸發，SHA `efc0d69d1780b48d63f90a19e03b1d6e5d3f8e24`。這是量測所屬的最終程式版本，之後的提交只改文件。
- 附件：`ragflow-live-51600874005-1`，SHA-256 `7f78cdbb69379de48f7195b4725800b1c356a34805ccf9b9ee01eac0fc042d85`，保留至 2027-03-24，未提交到 repo。
- 二十一項必要結果全部通過，其中二十項是既有項目。秘密掃描比對 14 項，命中 0。容器與磁碟區全數移除。
- 量測步驟共 12 分 10 秒（上限 70 分鐘），其中新演練 2.1 秒。

演練把既有的 `text-embeddings-inference` 容器登記為 RAGFlow 的 `OpenAI-API-Compatible` 供應商，模型權重與內建模型相同。登記兩個實例：`travel-drill` 與 `default`。此供應商[不要求金鑰](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/entity/models/vllm.go#L41)，因此沒有填入金鑰，也沒有使用付費 API。

| 建立時的名稱 | 建立回應 | 清單顯示 |
| --- | --- | --- |
| `BAAI/bge-m3@travel-drill@OpenAI-API-Compatible` | 相同 | 相同 |
| `BAAI/bge-m3@OpenAI-API-Compatible`（省略實例） | 相同 | `BAAI/bge-m3@default@OpenAI-API-Compatible` |

第二列由量測工具直接呼叫引擎建立，因為連接器會拒絕送出這種名稱。

第一個 dataset 的建立回應由量測端丟棄（附件標示 `evidence_kind=injected_by_measurement`），不是真實逾時。之後的結果都來自真實引擎：

| 接回時指定的名稱或情況 | 結果 |
| --- | --- |
| 完整名稱相同 | `SUCCEEDED`，與引擎建立的是同一個識別。登記後匯入一份文件，`INDEXED` 且可引用 |
| 只有實例不同（`default`，實際存在） | `EMBEDDING_MODEL_MISMATCH`，沒有回傳識別 |
| 只有供應商不同（`VLLM`） | 同上 |
| 同一模型的內建名稱（`BAAI/bge-m3@Builtin`） | 同上 |
| 只有模型不同 | 同上 |
| 省略實例 | 連接器拒絕，沒有送出請求 |
| 完整名稱相同，但已匯入文件 | `DATASET_NOT_EMPTY`，沒有回傳識別 |
| 省略實例所建立的 dataset，以 `default` 的完整名稱接回 | `SUCCEEDED`。以 `travel-drill` 接回則回 `EMBEDDING_MODEL_MISMATCH` |

清理：兩個演練 dataset 都已從引擎刪除，登記已停用，供應商與兩個實例已移除並再次查詢確認。之後的還原演練 12 項檢查全部通過。

### 限制與未量測

- 只測過 `OpenAI-API-Compatible` 一種供應商。其他供應商走同一段名稱處理程式，屬讀碼推論。
- 以下只有讀碼或離線測試，沒有實機結果：模型名稱含 `@`、實例在建立後改名、供應商在建立後被刪除，以及名稱只有大小寫不同。
- 供應商的模型紀錄被刪除後，清單會[改為顯示建立時存下的名稱](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/memory.go#L1811)。連接器無法分辨這種情況，因此維運手冊要求登記後先匯入一份文件。
- 同一據點同時使用兩個 dataset 時，引擎會比對模型的基本名稱，[不同就拒絕查詢](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/service/chunk/chunk.go#L216)。本次兩個 dataset 的基本名稱相同，查詢正常；更換成不同模型的情況沒有實測。
- 每種情境只執行一次，沒有並行操作。

### 本卡的驗收對照

| 驗收項 | 依據 | 離線測試 |
| --- | --- | --- |
| 記錄建立端點與清單端點的名稱格式 | [原始碼查證](#原始碼查證)，附檔案與行號 | 不適用 |
| 完整名稱相符且名稱唯一、沒有文件時可接回 | `drill-dataset-provider-model.json` 的 `same_dataset_resolved` | `test_every_name_accepted_at_creation_can_be_resolved_from_the_engine_listing`，含斜線與 `@` |
| 模型、供應商或實例不同，或無法辨識時拒絕 | 同檔的四項 `*_refused` 與 `short_name_*` | `test_model_provider_and_instance_must_all_match`（15 種清單名稱）、`test_model_name_without_a_confirmed_instance_is_refused_before_sending`（12 種輸入） |
| 內建模型與既有拒絕行為不變 | 三項既有 dataset 演練全部通過 | `test_only_a_unique_empty_dataset_with_the_same_model_is_resolved` 沒有修改 |
| 舊程式重現、修正版通過 | 不適用 | 見下表。`f389cd6` 接受兩段式建立，之後接回失敗 |
| 自架供應商實測 | 上節兩張表 | `test_dataset_provider_drill_*` |
| 既有二十項未刪除或放寬；例外時清理 dataset 與供應商 | 二十項全部通過，語料與標註雜湊不變（`ee8cd48d…`、`11fc0ac2…`） | `test_dataset_drills_always_resume_the_engine_and_remove_their_datasets`、`test_dataset_provider_drill_failure_registers_nothing_and_cleans_up` |
| 清冊與 `engine-pin.json` 一致 | 不適用 | `test_inventory_lists_exactly_the_pinned_endpoints` 逐一移除十個端點，漏列任何一個都會失敗，包括合併在同一列的兩個 |

本機以 Python 3.12.3 執行，沒有略過：

| 命令 | `efc0d69` | 新測試配 `f389cd6` 的程式 | `f389cd6` 的測試配新程式 |
| --- | --- | --- | --- |
| `pytest tests/test_ragflow_live_measurement.py` | 304 通過 | 未執行，舊腳本沒有新演練 | 2 失敗、287 通過 |
| `pytest tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py` | 35 通過 | 3 失敗、32 通過 | 4 失敗、27 通過 |
| `pytest tests/full_v1/source_context/test_ragflow_sync_unit.py` | 43 通過 | 43 通過 | 1 失敗、42 通過 |
| `python3 scripts/validate_repository.py` | 通過 | | |

- 最後一欄的失敗都在預期內：兩項是列舉演練清單的測試，五項在建立或接回時使用兩段式的非內建名稱，已改為完整名稱，斷言沒有放寬。
- `services/source_context/ragflow_sync.py` 查證後不需要修改。
- 最終候選以該 SHA 的 CI 為準。

## 兩個專屬租戶同時在線（VOICE-E2E-TRAVEL-01-DEV-47）

任務 `VOICE-E2E-TRAVEL-01-DEV-47`（Owner `Claude2`、Reviewer `Antigravity2`）首次實際啟動專屬部署檔，並核對兩個租戶互相隔離。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由 Supervisor 在合併後核對並更新 RAGFlow 缺件說明。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements` 或 `real_channels`。原卡的正式驗收、門檻核准與人工標註語料都不因此解除。**

### 三個假設的查證

| 假設 | 結果 |
| --- | --- |
| 含連字號的資料庫名稱能否使用 | **可以。** 兩個租戶分別建立並使用 `rag_flow_tenant-alpha` 與 `rag_flow_tenant-beta`，各有 50 張資料表，沒有共用的 `rag_flow`。不需要限制租戶代號 |
| 掛載的 `tenant_crypto_key` 與 `tenant_ragflow_api_key` 是否有作用 | **沒有。** 引擎不讀取，已移除，見下節 |
| 兩套引擎能否放進 15.61 GiB 的主機 | **共用一個 embedding 時可以。** 記憶體合計峰值 11.78 GiB，主機可用記憶體最低 2.84 GiB。embedding 峰值 4.11 GiB，再加一份約為 15.9 GiB，超過主機總量，因此沒有嘗試各跑一份 |

### 金鑰設定的查證與修正

以固定提交 `43ee1ef65c11b15f6979c7a487fed7cc47a3da98` 的原始碼為準，並在執行中的容器核對：

| 設定 | 原始碼 | 執行中的引擎程式 |
| --- | --- | --- |
| `/run/secrets` 的兩個掛載檔 | [啟動程式](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/docker/entrypoint.sh#L37)只用環境變數產生設定檔，原始碼沒有讀取 `/run/secrets` 的程式 | 兩個檔名都沒有出現 |
| `RAGFLOW_CONNECTOR_KEY` | [讀取環境變數](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/common/connector_credentials.go#L44)，[啟動時檢查格式](https://github.com/infiniflow/ragflow/blob/43ee1ef65c11b15f6979c7a487fed7cc47a3da98/internal/server/config/environments.go#L134) | 有出現，作為對照 |
| `RAGFLOW_CRYPTO_KEY` | 整份原始碼沒有 `RAGFLOW_CRYPTO` 字樣 | 沒有出現 |

修正後，每個租戶只有一個秘密來源，就是自己的 env 檔。部署檔驗證會拒收掛載檔，以及任何與其他租戶相同的密碼或金鑰。

**`RAGFLOW_CONNECTOR_KEY` 確實讓兩個租戶不能解開彼此的內容。** 各租戶先建立一筆合成的資料來源憑證，資料庫內都是密文。把對方的密文換入後，引擎回報 `cannot decrypt connector credentials`；換回原密文即恢復可讀。這把金鑰只加密資料來源憑證，不加密文件、索引或資料庫的其他內容。

**留待原卡處理：** `docker-compose.isolated.yml` 仍要求填寫 `RAGFLOW_CRYPTO_KEY`，`gcp-topology.json` 也仍把它列為加密金鑰。兩個檔案不在本卡可修改的範圍，因此只在 `.env.example` 與維運手冊註明它沒有作用。建議另行移除，避免誤以為資料已加密。

**後續（`VOICE-E2E-TRAVEL-01-DEV-48`）：** 三個設定已從部署檔、範本與拓撲移除，見[移除不讀取的加密設定](#移除不讀取的加密設定voice-e2e-travel-01-dev-48)。上一段是 DEV-47 當時的狀態。

### 實機結果

- 執行：[run 51611968010](https://github.com/ajoe734/travel-ai-platform/actions/runs/51611968010)，手動觸發，SHA `efab1c0d89ba9c46656eb7f6530cd1d2a90ba512`。這是量測所屬的最終程式版本，之後的提交只改文件。第一次執行即通過，沒有失敗的 run。
- 共用實例與專屬租戶各用一台主機，步驟相同，任一台失敗則整次失敗。附件保留至 2027-03-24，未提交到 repo：
  - 專屬租戶 `ragflow-dedicated-51611968010-1`，SHA-256 `0696ec1389e0ea486c5abfda145196a57e4a62b3c232a828bdd2d4d9a08f1e2a`。九項必要結果全部通過。
  - 共用實例 `ragflow-live-51611968010-1`，SHA-256 `f6208350db19d6ba143d3ceeb26be1e51b656501d468727797868ea0e4d6cf92`。既有二十一項全部通過，語料與標註雜湊不變（`ee8cd48d…`、`11fc0ac2…`）。
- 專屬租戶的量測步驟共 3 分 14 秒，啟動到兩套都就緒約 1 分 39 秒（不含下載映像）。

| 項目 | `tenant-alpha` | `tenant-beta` |
| --- | --- | --- |
| 發布埠（只有 `ragflow-api`） | `127.0.0.1:19381` | `127.0.0.1:19382` |
| 網路 | `ragflow-net-tenant-alpha`、`ragflow-host-tenant-alpha` | `ragflow-net-tenant-beta`、`ragflow-host-tenant-beta` |
| 磁碟區 | 六個，名稱都以 `-tenant-alpha` 結尾 | 六個，名稱都以 `-tenant-beta` 結尾 |
| 記憶體峰值（OpenSearch／RAGFlow） | 2.65／0.75 GiB | 2.69／0.67 GiB |
| 重啟次數、記憶體不足 | 0、無 | 0、無 |

兩套引擎都在執行時，`healthz` 均成功。RAGFlow 映像摘要都是 `sha256:98de5858…`，其餘映像也與 `engine-pin.json` 相符。

**量測專用的共用點：** `ragflow-live-embedding-tei-1` 同時接上兩個租戶的 internal 網路，是唯一跨租戶的容器。它只存在於 [docker-compose.dedicated.yml](../../../tests/fixtures/ragflow_live/docker-compose.dedicated.yml)，正式部署檔沒有。兩個租戶的文字都會送到這個容器計算向量，因此本次**沒有證明** embedding 服務的隔離。

隔離檢查：

- **網路位址：** 以容器位址直連對方的 OpenSearch 與 `ragflow-api` 都逾時。各租戶連自己的同一個位址都成功。
- **API key：** 以對方的 key 查詢管理與檢索兩條路徑都得到 HTTP 401，檢索結果為 `UNKNOWN`、`fallback_used=false`、0 筆。改用正確的 key 都成功。兩個方向都測。
- **匯入與互查：** 兩租戶以 `DEDICATED_INSTANCE` 登記，28 份文件全部 `INDEXED`。兩租戶各 17 題可回答問句都找到目標文件；這 34 題互查時平台結果與引擎原始回應都沒有對方內容，請求也只送往自己的連接埠。引擎內查不到對方的 dataset。
- **第三個據點：** 分別共用兩個租戶的 `instance_id`、`credential_ref`、`base_url`，並以兩種隔離模式登記，共 12 次都被資料庫拒絕（`23505`），拒絕後登記數為 0。完全不共用的登記會被接受，檢查後已回滾。
- **停止一個租戶：** 停止全部六個容器後，該租戶回 `UNKNOWN`、`fallback_used=false`。另一租戶仍可引用，容器也沒有重啟。恢復後兩者都可查詢。兩個方向都測。

結束後兩租戶的容器、網路與磁碟區全部移除。秘密掃描比對 41 項，命中 0，其中兩租戶各 15 項。

### 仍未量測

- embedding 服務的隔離，以及兩個租戶各跑一份 embedding。
- `elasticsearch` 與 `infinity` 文件引擎，以及專屬租戶的備份還原。
- 並行負載。記憶體餘裕只有 2.84 GiB，這台主機的數字不能當作正式規格。
- 只測容器之間的 TCP 連線，沒有測試取得宿主權限後的情況。兩套引擎共用同一個 Docker 與核心。
- 每種情境只執行一次。

### 本卡驗收結果

| 驗收項 | 實機證據（專屬附件） | 離線負例 |
| --- | --- | --- |
| 兩個專屬租戶同時在線 | `startup-*.json`、`images-*.json`、`dedicated-runtime.json` | `test_dedicated_start_requires_both_tenants_online_together`、`test_dedicated_runtime_requires_samples_and_no_restart` |
| 網路、磁碟區、連接埠與資料庫各自獨立 | `dedicated-separation.json` | `test_separation_checks_reject_each_defect` |
| 密碼、加密金鑰與 API key 不同，對方的 key 被拒 | `dedicated-credentials.json`、`dedicated-encryption-key.json` | `test_dedicated_phases_reject_each_defect` |
| 以正式入口登記、匯入與查詢，互查沒有對方內容 | `ingestion.json`、`dedicated-retrieval.json`、`dedicated-isolation.json` | 同上 |
| 第三個據點不能共用，且沒有留下登記 | `dedicated-registry.json` | 同上，另含「權限不足不算因共用被拒」 |
| 停止一個租戶不影響另一個 | `dedicated-outage.json` | 同上、`test_outage_phase_always_restarts_the_stopped_tenant` |
| 掛載檔查證並改為單一設定 | `dedicated-encryption-key.json` 與上方原始碼連結 | `test_dedicated_tenants_use_one_effective_secret_source_each` |
| 新檢查為必要結果 | `measurement.json` | `test_dedicated_results_are_required_and_shared_ones_unchanged`、`test_dedicated_phases_without_samples_fail` |
| 既有二十一項不變、資源全部移除、秘密命中 0 | 兩份附件的 `measurement.json`、`teardown.json`、`secret-scan.json` | `test_stop_reports_every_leftover_of_both_tenants`、`test_secrets_of_every_tenant_are_independent_and_scanned` |

在基準版 `ad3b542` 重現的缺陷：

- 主機殘留 `ragflow-mysql-tenant-alpha` 磁碟區時，清理步驟仍回報全部移除（退出碼 0）。
- 兩個租戶使用同一把 `RAGFLOW_CONNECTOR_KEY` 時，部署檔驗證仍通過。
- 新的 `test_ragflow_pin_and_ingestion.py` 配基準版程式為 4 失敗、32 通過，失敗原因都是舊版要求掛載檔。

本機以 Python 3.12.3 執行，沒有略過：

| 命令 | 結果 |
| --- | --- |
| `pytest tests/test_ragflow_live_measurement.py` | 377 通過 |
| `pytest tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py` | 36 通過 |
| `python3 scripts/validate_repository.py` | 通過 |

- 最終候選以該 SHA 的 CI 為準。

## 移除不讀取的加密設定（VOICE-E2E-TRAVEL-01-DEV-48）

任務 `VOICE-E2E-TRAVEL-01-DEV-48`（Owner `Claude2`、Reviewer `Antigravity2`）移除 DEV-47 查出沒有作用的 `RAGFLOW_CRYPTO_ENABLED`、`RAGFLOW_CRYPTO_ALGORITHM` 與 `RAGFLOW_CRYPTO_KEY`，並依原始碼改寫金鑰輪替說明。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由 Supervisor 在合併後核對。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements` 或 `real_channels`。原卡的正式驗收、門檻核准與人工標註語料都不因此解除。**

### 變更

- 部署檔、`.env.example` 與 `gcp-topology.json` 不再出現這三個設定，加密金鑰只列 `RAGFLOW_CONNECTOR_KEY`。沒有保留相容欄位或開關。
- 引擎從未讀取這些設定，因此移除不影響既有資料。
- 量測的啟動步驟新增檢查：執行中的 `ragflow-api` 不得有 `RAGFLOW_CRYPTO` 開頭的環境變數，且必須讀得到 `RAGFLOW_CONNECTOR_KEY`。後者用來證明檢查確實讀到了容器環境。證據只記錄變數名稱，不記錄值。
- 輪替說明改寫於[維運手冊第 3 節](../../operations/ragflow.md#3-憑證管理與輪替不影響即時交易)，附固定提交的檔案與行號。舊版 `gcp-topology.json` 寫的「新舊金鑰並存」只適用於 API key。`RAGFLOW_CONNECTOR_KEY` 只接受一把，更換後須重新輸入既有連接器的憑證。

### 本卡實機結果

- 執行：[run 51626360558](https://github.com/ajoe734/travel-ai-platform/actions/runs/51626360558)，手動觸發，SHA `3291a4dd9d1ab059883055d19ff3cef2f7789b6a`。這是量測所屬的最終程式版本，之後的提交只改文件。第一次執行即通過。
- 附件保留至 2027-03-24，未提交到 repo。語料與標註雜湊都沒有改變（`ee8cd48d…`、`11fc0ac2…`）。

| 項目 | 共用實例 | 專屬租戶 |
| --- | --- | --- |
| 附件 | `ragflow-live-51626360558-1` | `ragflow-dedicated-51626360558-1` |
| SHA-256 | `501c886bddecb21e076bd8999be808be540e2d98d240628f78b8e64f1a1530d7` | `5957322ed5342d28b07639a6f804dbf8d7ba345c6af7e21a59821e430f47d1c1` |
| 必要結果 | 二十一項全部通過 | 九項全部通過 |
| 容器環境檢查 | 通過（`environment.json`） | 兩個租戶都通過（`environment-tenant-*.json`） |
| 秘密掃描 | 比對 13 項，命中 0 | 比對 38 項，命中 0 |
| 容器、網路與磁碟區 | 全部移除 | 全部移除 |

秘密掃描的比對項數比 DEV-47 少，因為不再產生 `RAGFLOW_CRYPTO_KEY`。

### 尚未驗證

- 兩種輪替流程都沒有實機演練，步驟依原始碼撰寫。DEV-47 只證明金鑰不同時舊密文無法讀取，沒有測試更換金鑰後重新輸入憑證。
  - 後續（DEV-49）：兩種流程都已實機演練，見[下節](#兩種金鑰輪替voice-e2e-travel-01-dev-49)。
- 沒有以舊 env 檔（仍留有 `RAGFLOW_CRYPTO_KEY`）實機啟動。部署檔已不引用該欄位，多餘的值不會進入容器。

### 本卡驗收依據

| 驗收項 | 依據 |
| --- | --- |
| 部署檔、範本與拓撲不再列出這些設定 | `test_deployment_lists_only_the_encryption_key_the_engine_reads` |
| 該測試能發現缺陷 | 配 `f1f7a77` 的部署檔為 1 失敗、36 通過，並列出三個檔案。把三個變數分別加回兩份 compose 檔與 `.env.example`，共 9 種情況全部失敗 |
| 量測腳本不再產生此值，並檢查容器環境 | `test_engine_keys_decode_to_32_bytes`、`test_environment_report_*`、兩個啟動測試的新負例，以及上表的實機結果 |
| 缺少 `RAGFLOW_CONNECTOR_KEY` 時仍被拒絕 | 同第一列的測試，涵蓋未設定與空值、共用與專屬部署 |
| 兩個租戶使用相同值時仍被拒絕 | 既有的 `test_dedicated_tenants_use_one_effective_secret_source_each`，沒有修改 |
| 輪替說明與靜態加密說明 | 維運手冊第 3 節 |

本機以 Python 3.12.3 執行，退出碼都是 0：

| 命令 | 通過 | 失敗 | 略過 |
| --- | --- | --- | --- |
| `pytest tests/test_ragflow_live_measurement.py` | 386 | 0 | 0 |
| `pytest tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py` | 37 | 0 | 0 |
| `python3 scripts/validate_repository.py` | 通過 | | |

- 本機沒有執行其他測試，最終候選以該 SHA 的 CI 為準。

## 兩種金鑰輪替（VOICE-E2E-TRAVEL-01-DEV-49）

任務 `VOICE-E2E-TRAVEL-01-DEV-49`（Owner `Claude2`、Reviewer `Antigravity2`）新增憑證參照輪替的正式入口，並實機演練 API key 與 `RAGFLOW_CONNECTOR_KEY` 的輪替。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由 Supervisor 在合併後核對。操作步驟見[維運手冊第 3 節](../../operations/ragflow.md#3-憑證管理與輪替不影響即時交易)。

**結果來自合成語料與拋棄式 GitHub 主機，不得登錄為 `ragflow_measurements` 或 `real_channels`。原卡的正式驗收、門檻核准與人工標註語料都不因此解除。**

### 正式入口

`ragflow_sync.rotate_tenant_credential_ref` 限 `MANAGER` 使用，在同一交易內更新該據點在同一實例的全部登記，包括已停用的，並寫入 `RAGFLOW_CREDENTIAL_ROTATE` 稽核。回傳與稽核只有參照，沒有金鑰內容。沒有修改資料表或觸發器。

原本只能以 SQL 逐筆修改。同一實例只改到部分登記時，檢索會以「多個 RAGFlow 實例或憑證邊界」拒絕查詢，離線測試已重現。

### 輪替演練結果

- 執行：[run 51639293544](https://github.com/ajoe734/travel-ai-platform/actions/runs/51639293544)，手動觸發，SHA `18230d49a023fce51fa7dc6b069aed27147a664a`。這是量測所屬的最終程式版本，之後的提交只改文件與拓撲檔的說明文字。
- 附件保留至 2027-03-24，未提交到 repo。語料與標註雜湊都沒有改變（`ee8cd48d…`、`11fc0ac2…`）。

| 項目 | 共用實例 | 專屬租戶 |
| --- | --- | --- |
| 附件 | `ragflow-live-51639293544-1` | `ragflow-dedicated-51639293544-1` |
| SHA-256 | `b17ed341da5941a71db6cef2bcd993433b808d5b50de327c57c6371663f134a7` | `0cb5dad1f9eec5b04cea51f4710304e0e9d6d9e459540ef843488e55ec7dc6e8` |
| 必要結果 | 既有二十一項全部通過 | 既有九項與新增兩項全部通過 |
| 秘密掃描 | 比對 13 項，命中 0 | 比對 43 項，命中 0 |
| 容器、網路與磁碟區 | 全部移除 | 全部移除 |

兩種演練都在 `tenant-alpha` 執行。`tenant-beta` 在每個步驟後各查詢兩題，兩種演練各三次，全部引用到自己的文件，六個容器的啟動時間都沒有改變。

**API key（6.1 秒）：**

| 步驟 | 實測 |
| --- | --- |
| 新增第二個 key | 新舊 key 的管理與檢索請求都得到 HTTP 200 |
| 以正式入口切換參照 | 登記只有 `credential_ref` 改變 |
| 以新參照查詢與同步 | 查詢引用到目標文件；補充文件完成同步、引用與撤回 |
| 刪除舊 key | 舊 key 的管理與檢索請求都得到 HTTP 401，新 key 仍可查詢 |
| 容器 | `tenant-alpha` 的六個容器都沒有重啟或重建 |

**`RAGFLOW_CONNECTOR_KEY`（9.9 秒）：**

| 步驟 | 實測 |
| --- | --- |
| 建立合成連接器 | 憑證可讀，設定已記錄 |
| 停止 `ragflow-api` 並更換 env 檔的金鑰 | 停止前的重啟次數為 0。其餘五個容器持續執行，沒有重建 |
| 重新建立容器 | 容器內為新金鑰。引擎正常啟動，重啟 0 次 |
| 讀取舊憑證 | HTTP 500，`cannot decrypt connector credentials` |
| 以 `PATCH` 送出完整 `config` | 憑證可讀，資料庫內的密文已改變。名稱、來源、頻率、逾時與其他 `config` 設定都相同 |
| 查詢既有文件 | 17 題可回答問句全部引用到目標文件 |
| 刪除合成連接器 | 清單內已不存在 |

### 刪除 API key 是否寫入引擎日誌

刪除端點把 key 放在網址路徑。實測分兩種情況：

| 情況 | 容器輸出 | `ragflow_logs` 磁碟區 |
| --- | --- | --- |
| 刪除成功（HTTP 200） | 沒有 key | 沒有 key |
| 刪除被拒（無效登入權杖，HTTP 401） | **1 行含完整 key** | **`ragflow_standalone.log` 1 行含完整 key** |

引擎預設只記錄警告以上，因此只有被拒的請求留下路徑。實際影響是：刪除失敗時，仍然有效的 key 會留在日誌。被拒的請求使用從未存在的合成 key，不是演練中的新舊 key。

最小重現：對執行中的 `v1.1.0` 以無效的 `Authorization` 送出 `DELETE /api/v1/system/tokens/<任意字串>`，再查詢容器輸出。這是引擎的行為，平台無法修正，處理方式寫在維運手冊。

第一次執行（[run 51637511241](https://github.com/ajoe734/travel-ai-platform/actions/runs/51637511241)，SHA `bfac5a27d6d5aa9961c169db26b55173d5b078fb`）的專屬部署因此失敗。當時假設成功的請求也會留下紀錄，以端點路徑作為「日誌讀得到」的對照，結果查無任何一行。改以被拒的請求作對照後通過，檢查項目沒有減少。該次其餘檢查都通過，容器與磁碟區也全部移除。

### 限制與未量測的部分

- 專屬實例只能有一筆登記。「一次更新多筆，包括停用的登記」由 PostgreSQL 測試驗證，沒有實機量測。
- 另一個租戶是在每個步驟後查詢，不是不間斷監測。
- 每種輪替只執行一次，只測 `tenant-alpha`，並各只有一個 `ragflow-api`。
- 沒有測試共用實例上多個據點依序切換、多副本、連接器的實際同步，以及還原舊備份後使用舊金鑰。
- 沒有使用 Secret Manager，參照由量測程式對應到臨時金鑰。
- `RAGFLOW_CONNECTOR_KEY` 輪替的實際停機時間沒有單獨量測。
- 刪除端點的日誌只測了成功與 401 兩種回應，沒有測試 `info` 層級。
- 登記的參照已經不一致時，輪替入口會拒絕，目前沒有正式的修復入口。登記入口的參照比對不在本卡範圍，已由 `VOICE-E2E-TRAVEL-01-DEV-50` 處理，見[登記時的憑證參照比對](#登記時的憑證參照比對voice-e2e-travel-01-dev-50)。
  - 後續（DEV-51）：已新增正式修復入口，見[參照不一致的正式修復入口](#參照不一致的正式修復入口voice-e2e-travel-01-dev-51)。輪替入口仍照舊拒絕。

### 輪替項目的驗收對照

| 驗收項 | 證據 | 負例 |
| --- | --- | --- |
| 限 `MANAGER`，同一交易更新全部登記並寫入稽核 | `test_credential_rotation_updates_all_own_registrations_in_one_transaction`（PostgreSQL） | 同一測試的回滾案例 |
| 五種拒絕都不改動登記，並行只有一方成功 | `test_credential_rotation_refusals_leave_every_registration_unchanged`、`test_concurrent_credential_rotation_has_one_winner`（PostgreSQL） | 並行測試另略過據點命令鎖執行一次，仍只有一方成功 |
| API key 演練 | `dedicated-api-key-rotation.json` | `test_rotation_drills_reject_each_defect`、`test_interrupted_api_key_rotation_keeps_only_the_registered_key` |
| `RAGFLOW_CONNECTOR_KEY` 演練 | `dedicated-connector-key-rotation.json` | `test_rotation_drills_reject_each_defect`、`test_interrupted_connector_key_rotation_restores_service` |
| 另一個租戶持續可查詢，容器沒有重啟或重建 | 兩份演練檔的 `other_tenant_*` | 同上 |
| 新演練為必要結果，既有檢查不變 | 兩份附件的 `measurement.json` | `test_dedicated_results_are_required_and_shared_ones_unchanged`、`test_rotation_drills_need_answers_from_both_tenants` |
| 新舊金鑰都納入遮蔽與掃描，資源全部移除 | 兩份附件的 `secret-scan.json`、`teardown.json` | `test_rotated_secrets_keep_both_values_for_masking_and_scanning`、`test_secret_names_cannot_be_reused_for_a_new_value` |

新的入口測試在實作前為 5 失敗、42 通過，失敗原因都是入口不存在。

本機以 Python 3.12.3 執行，退出碼都是 0：

| 命令 | 通過 | 失敗 | 略過 |
| --- | --- | --- | --- |
| `pytest tests/test_ragflow_live_measurement.py` | 434 | 0 | 0 |
| `pytest tests/full_v1/source_context/test_ragflow_sync_unit.py` | 47 | 0 | 0 |
| `pytest tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py` | 37 | 0 | 0 |
| `python3 scripts/validate_repository.py` | 通過 | | |

本機沒有 PostgreSQL。資料庫測試由 [CI run 51639294081](https://github.com/ajoe734/travel-ai-platform/actions/runs/51639294081) 在同一個 SHA `18230d4` 執行，四個輪替案例都實際執行並通過，沒有略過。最終候選以該 SHA 的 CI 為準。

## 登記時的憑證參照比對（VOICE-E2E-TRAVEL-01-DEV-50）

任務 `VOICE-E2E-TRAVEL-01-DEV-50`（Owner `Claude2`、Reviewer `Antigravity2`）處理 DEV-49 留下的登記入口限制。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由 Supervisor 在合併後核對。操作說明見[維運手冊](../../operations/ragflow.md#登記-dataset-時的憑證參照)。

**本卡沒有執行實機量測，也沒有改動真實登記、憑證或環境。結果不得登錄為 `ragflow_measurements` 或其他原卡驗收。**

### 登記入口的變更

- **原本的問題：** 同據點在同一實例以不同參照登記第二個 dataset 會成功，之後 `knowledge_search` 以「多個 RAGFlow 實例或憑證邊界」拒絕查詢。
- **修正：** `register_tenant_dataset` 在寫入前鎖定並比對本據點在該實例的全部登記，包括已停用的。任一筆參照不同就以 `PermissionError` 拒絕，不寫入登記或稽核，訊息不含任何參照。
- **與輪替共用查詢：** 登記與 `rotate_tenant_credential_ref` 都呼叫 `_lock_instance_registrations`，先取得列鎖，寫入時才由觸發器取得 advisory lock。
- 沒有修改資料表、觸發器、RLS 或 `scripts/`。

### 登記比對的限制

- 尚無登記時沒有列可鎖，首次並行登記只由 `StoreSession.command` 的據點命令鎖序列化。略過該鎖時沒有這項保護，也沒有測試。
- 「同據點同實例只有一個參照」由正式入口保證，資料庫沒有對應的約束。以 SQL 直接寫入仍可能造成不一致。
- 舊資料的參照若已不一致，登記與輪替都會拒絕，仍沒有正式的修復入口。
  - 後續（DEV-51）：已新增正式修復入口，見[參照不一致的正式修復入口](#參照不一致的正式修復入口voice-e2e-travel-01-dev-51)。登記與輪替仍照舊拒絕。
- 略過據點命令鎖時，若登記在輪替等待列鎖期間完成，新的一筆也會改用新參照，但輪替回傳的 `dataset_ids` 與稽核的 `updated_registrations` 不含這一筆（依程式與 `READ COMMITTED` 的行為判斷，測試只核對參照）。正式入口有命令鎖，不會出現這個情況。

### 登記比對的驗收對照

下列 PostgreSQL 測試都在 `tests/db/full_v1_source_context/test_ragflow_isolation.py`。

| 驗收項 | 修改前 `102cf66` | 修改後 `b0d0c6c` 的證據 |
| --- | --- | --- |
| 不同參照登記第二個 dataset 後檢索被拒 | `test_registering_with_another_ref_is_refused_and_keeps_retrieval_working` 失敗：登記成功，檢索拋出 `PermissionError`（多個 RAGFlow 實例或憑證邊界） | 同一測試通過：登記被拒，登記與稽核不變，檢索仍引用到文件 |
| 停用的登記同樣比對；輪替後新參照成功、舊參照被拒 | `test_registration_compares_inactive_and_rotated_refs` 失敗：沒有拋出 `PermissionError` | 同一測試通過 |
| 相同參照、不同據點、不同實例不受影響 | `test_registration_allows_same_ref_and_unrelated_scopes` 通過 | 同一測試通過 |
| 登記與輪替並行，兩種先後順序，保留與略過據點命令鎖 | 未執行，測試隨修正加入 | `test_concurrent_registration_and_rotation_leave_one_ref` 四個組合都通過，只剩一種參照，沒有死結 |
| 首次並行登記由據點命令鎖序列化 | 未執行，測試隨修正加入 | `test_first_registrations_are_serialized_by_store_command_lock` 通過 |
| 唯一約束與專屬實例仍以原本的錯誤類型拒絕 | 通過 | `test_registration_allows_same_ref_and_unrelated_scopes` 內的三種 `UniqueViolation`，以及既有隔離測試都通過 |

CI 的 PostgreSQL 測試（`pytest tests/db -v`）：

| 執行 | SHA | 退出碼 | 通過 | 失敗 | 略過 |
| --- | --- | --- | --- | --- | --- |
| 修改前，[run 51652200614](https://github.com/ajoe734/travel-ai-platform/actions/runs/51652200614) | `102cf664edd637896d34f88e167fcd80de626a09` | 1 | 1393 | 2（上表兩項） | 0 |
| 修改後，[run 51652390553](https://github.com/ajoe734/travel-ai-platform/actions/runs/51652390553) | `b0d0c6c9c42cd08051d06dd7a346fe2ba0a74bad` | 0 | 1400 | 0 | 0 |

修改後的同一次執行另跑 `pytest tests --ignore=tests/db`，7276 通過、0 失敗、0 略過。

本機以 Python 3.12.3 執行。程式與測試和 `b0d0c6c` 相同，之後的提交只改文件。退出碼都是 0：

| 命令 | 通過 | 失敗 | 略過 |
| --- | --- | --- | --- |
| `pytest tests/full_v1/source_context/test_ragflow_sync_unit.py` | 51 | 0 | 0 |
| `pytest tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py` | 37 | 0 | 0 |
| `pytest tests/test_ragflow_live_measurement.py` | 434 | 0 | 0 |
| `python3 scripts/validate_repository.py` | 通過 | | |

- 把 `ragflow_sync.py` 換回 `b31e16a` 後，同一份同步單元測試為 3 失敗、48 通過，三項都是沒有拋出 `PermissionError`。
- 本機沒有 PostgreSQL。最終候選以該 SHA 的 CI 為準。

## 參照不一致的正式修復入口（VOICE-E2E-TRAVEL-01-DEV-51）

任務 `VOICE-E2E-TRAVEL-01-DEV-51`（Owner `Claude2`、Reviewer `Antigravity2`）處理 DEV-49 與 DEV-50 留下的限制。成果接回原卡 `VOICE-E2E-TRAVEL-01`，由 Supervisor 在合併後核對，原卡的阻塞、驗收與審查紀錄不變。操作步驟見[維運手冊](../../operations/ragflow.md#修復不一致的憑證參照)。

**本卡是離線驗證，沒有執行實機量測，也沒有改動真實登記、憑證或環境。結果不得登錄為 `ragflow_measurements` 或其他原卡驗收。**

### 修復入口的變更

- **原本的問題：** 同據點同實例的登記一旦有兩種參照，檢索、輪替與登記都會拒絕，據點無法自行恢復。
- **新增：** `ragflow_sync.reconcile_tenant_credential_refs` 限 `MANAGER` 使用。呼叫端提供全部登記（含已停用）的目前參照，並指定目標參照。逐筆比對相符才更新，並在同一交易寫入一筆 `RAGFLOW_CREDENTIAL_RECONCILE`。
- **不變：** 檢索、輪替與登記遇到不一致仍然拒絕。輪替與登記的錯誤訊息增加修復入口的名稱，既有測試的斷言沒有修改。
- 輪替與修復共用同一個更新函式。沒有修改 `install.sql` 或 `scripts/`。

### 與共用實例其他據點的死結

第一版沒有預先取鎖，並行測試確認會發生死結，保留與略過據點命令鎖都一樣：

1. 據點 A 的兩筆登記分別使用參照 X 與 Y，據點 B 在同一共用實例使用 Y。
2. B 輪替時先取得 Y 的鎖，接著等待實例的鎖。
3. A 修復時，更新第一筆就取得實例的鎖，更新第二筆時才等待 Y。
4. 兩者互等，PostgreSQL 以 `DeadlockDetected` 中止 A 的修復。

觸發器只在單列內排序，因此只有 Y 的鍵值小於實例或端點時才會發生。測試會先挑出符合條件的名稱，再由第三條連線固定排隊順序，不靠時間差。

修正後，入口在更新前以觸發器相同的鍵公式，依序一次取得全部所需的鎖。`test_reconcile_locks_every_trigger_key_before_updating` 核對更新期間沒有再取得其他 advisory lock，鍵公式日後若與觸發器不同就會失敗。

### 修復入口的限制

- 入口不檢查目標參照對應的 key 是否有效，也不判斷哪一個參照正確。維運步驟要求先人工確認。
- 維運步驟中以 key 逐一查詢 dataset 的做法沒有實機執行。
- 「同據點同實例只有一個參照」仍由正式入口保證，資料庫沒有對應的約束。以 SQL 直接寫入仍可能造成不一致。
- 死結測試只涵蓋一個據點修復、另一個據點輪替。同一交易內連續處理多個實例沒有測試，請一個交易只處理一個實例。

### 修復入口的驗收對照

下列 PostgreSQL 測試都在 `tests/db/full_v1_source_context/test_ragflow_isolation.py`。

| 驗收項 | 修改前的結果 | 修改後 `6567f3c` 的證據 |
| --- | --- | --- |
| 兩種參照時檢索、輪替與登記都被拒，修正前無法恢復 | `da2e710`：`test_reconcile_restores_retrieval_after_refs_diverged` 三個案例都通過拒絕的斷言，接著因入口不存在而失敗 | 同一測試通過 |
| 成功時收斂全部登記並寫入一筆稽核，其他據點與實例不變 | 同上 | 同一測試通過，目標參照涵蓋既有的兩個與新的一個 |
| 修復後可再引用既有文件，啟用與停用的登記都能建立連接器，之後登記與輪替成功 | 同上 | 同一測試通過 |
| 限 `MANAGER`；對照表缺少、多出或不符時整批拒絕，錯誤訊息不含參照 | 入口不存在 | `test_reconcile_refusals_leave_registrations_and_audits_unchanged` 通過 |
| 原本已一致時拒絕並指向輪替；目標屬於其他據點的專屬實例時 `UniqueViolation` | 入口不存在 | 同一測試通過 |
| 呼叫端交易失敗時一起回滾；更新筆數不符時拋錯並回滾 | 入口不存在 | `test_reconcile_rolls_back_with_the_callers_transaction` 通過 |
| 兩個修復並行只有一方成功 | 入口不存在 | `test_concurrent_reconcile_has_one_winner` 兩個案例都通過 |
| 另一據點在同一共用實例輪替時沒有死結 | `a2e854b`：`test_reconcile_does_not_deadlock_with_another_tenant_rotating_on_the_shared_instance` 兩個案例都是 `DeadlockDetected` | 同一測試通過 |

並行測試的兩個案例，分別是保留與略過據點命令鎖。

CI 的 PostgreSQL 測試（`pytest tests/db -v`）：

| 執行 | SHA | 退出碼 | 通過 | 失敗 | 略過 |
| --- | --- | --- | --- | --- | --- |
| 重現，沒有入口，[run 51662347199](https://github.com/ajoe734/travel-ai-platform/actions/runs/51662347199) | `da2e710b61e2549ca12e636869a56be324b1d30e` | 1 | 1400 | 3 | 0 |
| 有入口，沒有預先取鎖，[run 51662588366](https://github.com/ajoe734/travel-ai-platform/actions/runs/51662588366) | `a2e854b0c4488977127228b2b7bc05f791299286` | 1 | 1407 | 2 | 0 |
| 修正後，[run 51665211668](https://github.com/ajoe734/travel-ai-platform/actions/runs/51665211668) | `6567f3cb4e14bb25d2228eee514391c3b3eae851` | 0 | 1410 | 0 | 0 |

修正後的同一次執行另跑 `pytest tests --ignore=tests/db`，7280 通過、0 失敗、0 略過。重現版本的同一命令為 7276 通過、1 失敗，失敗的是同步單元測試中對應的重現案例。

本機以 Python 3.12.3 執行。程式與測試和 `6567f3c` 相同，之後的提交只改文件。退出碼都是 0：

| 命令 | 通過 | 失敗 | 略過 |
| --- | --- | --- | --- |
| `pytest tests/full_v1/source_context/test_ragflow_sync_unit.py` | 55 | 0 | 0 |
| `pytest tests/full_v1/source_context/test_ragflow_pin_and_ingestion.py` | 37 | 0 | 0 |
| `pytest tests/test_ragflow_live_measurement.py` | 434 | 0 | 0 |
| `python3 scripts/validate_repository.py` | 通過 | | |

本機沒有 PostgreSQL。最終候選以該 SHA 的 CI 為準。

## 驗收對照

| 驗收項 | 結果與依據 | 限制 |
| --- | --- | --- |
| 只能手動觸發、映像相符、容器全部停止 | 觸發條件只有 `workflow_dispatch`，由離線測試固定。[images.json](run-51428143936/images.json) 七個映像全部相符，[teardown.json](run-51428143936/teardown.json) 沒有殘留容器或磁碟區 | 登記時曾有一次略過的 push run |
| 實際啟動並經正式連接器匯入、索引、查詢 | [ingestion.json](run-51428143936/ingestion.json) 28 份全部 `INDEXED`，查詢經 `knowledge_search` | 註冊帳號與建立 API key 沒有對應的連接器，直接呼叫引擎 API |
| 互查 0 筆且有對照組 | 34 題通過 | 只測共用實例模式 |
| 四項演練各有獨立證據 | 四份檔案，結果均為 `passed` | 見各項說明 |
| 計分由 `ragflow_holdout.py` 產生 | 離線測試以已提交的觀測資料重算，結果與已提交報告相同 | 檢索指標使用佔位回答 |
| 不含密碼、金鑰或權杖 | 上傳前比對本次產生的 14 項秘密，命中 0（[secret-scan.json](run-51428143936/secret-scan.json)） | 掃描只比對這 14 項的原值，不含其他金鑰格式，也不含 Actions 執行日誌。執行日誌靠 GitHub 遮蔽這些值。API key 格式只用來遮蔽容器日誌摘錄與錯誤訊息，不是掃描項目 |
| 十項門檻附實測、建議與理由 | 見上表，四項標示未量測 | DEV-31 交付時均未核准；十項門檻已於 2026-12-26 核准（見[十項門檻](#十項門檻)），但引用正確率與拒答率參考值未達標，正式量測與採用審查仍待完成 |
| 離線測試、既有 CI 與獨立審查 | 離線測試通過 | CI 與審查以候選 SHA 的結果為準 |

第一次執行的失敗原因保留在執行紀錄。重現方式：在 Actions 手動執行 `RAGFlow isolated measurement`。工具拒絕在 GitHub 主機以外啟動容器。

## 退修紀錄

審查候選 `79f1ca6`（PR #480）後修正以下文字。量測、程式與已提交的證據都沒有變更，因此沒有重跑 hosted 量測。

| 退修項 | 依據 | 修正 |
| --- | --- | --- |
| 發現 7 的重啟階段寫反 | 兩份容器狀態檔的 `restarts` 為 0 與 8，`drill_restore` 在兩次讀取之間重建容器 | 改為還原前讀數 0、重建後 8 次，並註明 0 不是全程累計 |
| 秘密掃描範圍寫得過大 | `command_scan` 只把 `secret_values()` 交給 `find_secret_leaks`，API key 格式只出現在 `redact` | 改寫驗收對照的限制欄 |
| 更新中的取樣點不明（建議項） | `ingest` 的 `before_sync` 在核准後、同步前執行一次 | 演練表註明取樣點，以及索引進行中沒有取樣 |
