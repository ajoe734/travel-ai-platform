# EvidenceJudge 判定品質實測（開放權重模型）

- 任務：`VOICE-E2E-TRAVEL-01-DEV-56`（Owner `Claude`、Reviewer `Claude2`），原卡 `VOICE-E2E-TRAVEL-01` 的交付與驗收不變。
- 受測程式：[evidence_judge.py](../../../services/source_context/evidence_judge.py)，本卡沒有修改。
- 量測程式：[evidence_judge_measurement.py](../../../scripts/evidence_judge_measurement.py)，由 [ragflow-isolated-measurement.yml](../../../.github/workflows/ragflow-isolated-measurement.yml) 的共用主機執行。

> **使用限制**：語料是合成資料，模型不是正式核准的模型。結果不得登錄為 `ragflow_measurements`，也不得作為 `VOICE-E2E-TRAVEL-01` 候選 `867d35bb` 的驗收證據。

## 結果

**尚未填入。** 完整量測 [run 51710168531](https://github.com/ajoe734/travel-ai-platform/actions/runs/51710168531) 執行中，完成並重算後才寫入本節。

## 執行紀錄

| Run | SHA | 結果 |
| --- | --- | --- |
| [51708687823](https://github.com/ajoe734/travel-ai-platform/actions/runs/51708687823) | `8586bd5` | 協定查核通過，不計分。接近正式長度的片段每題約 105 至 107 秒，據此設定時限 |
| [51709798294](https://github.com/ajoe734/travel-ai-platform/actions/runs/51709798294) | `ef346e7` | Owner 在判定開始前取消，沒有判定結果 |
| [51710168531](https://github.com/ajoe734/travel-ai-platform/actions/runs/51710168531) | `8ac3aa6` | 執行中 |

## 受測組合

版本、修訂與 SHA-256 都固定在 [judge-model.json](../../../tests/fixtures/ragflow_live/judge-model.json)，任一項不符時量測失敗。

| 元件 | 固定版本 | 授權 |
| --- | --- | --- |
| 模型 | `Qwen/Qwen3-8B-GGUF`，修訂 `7c41481f`，Q4_K_M 量化，約 5.0 GB | Apache-2.0 |
| 推論伺服器 | llama.cpp `b13681`（修訂 `1d113fe0`），映像以摘要固定 | MIT |
| SDK | `openai` 3.76.1 與 13 個相依套件，pip 以 `--require-hashes` 安裝 | Apache-2.0，相依套件逐一列在固定檔 |

- 模型只用 CPU 推論，溫度 0、種子 56、上下文 8,192 tokens、關閉思考輸出、單一並行。
- 伺服器只發布在 `127.0.0.1`，並在 RAGFlow 容器全部移除後才啟動。
- 每題只送一次，沒有重送。題目依固定順序執行。

## 協定查證

依據為 llama.cpp 修訂 `1d113fe07aaf9ab8cd2348b386df10c6df711374` 的官方文件與原始碼：

| 查證項目 | 依據 |
| --- | --- |
| 提供 `POST /v1/responses` | `tools/server/README.md` 第 1763 行，並示範以官方 openai SDK 呼叫。路由在 `tools/server/server.cpp` 第 214 行 |
| 讀取 `text.format` 的 `json_schema` | `tools/server/server-chat.cpp` 第 314 至 339 行 |
| 支援 `anyOf` 與整數 `enum` | `common/json-schema-to-grammar.cpp` 第 957 與 963 至 967 行，轉為限制輸出的文法 |

- 伺服器會在自己的程序內把 Responses 請求轉為 Chat Completions 格式。這是上游行為，SDK 與伺服器之間沒有另加轉接層。
- 伺服器不讀取 `strict` 欄位，只要附上 schema 就會限制輸出。
- 實跑時先問「1+1」，但 schema 只允許 7 或 9。伺服器回傳 `{"result": {"n": 9}}`，證明 schema 確實限制了輸出。完整量測每次都先做這項查核，未通過就不判定。

llama.cpp 已符合需求，因此沒有實跑其他伺服器。

## 題目

兩組題目分開計分。

| 組別 | 題數 | 片段來源 |
| --- | ---: | --- |
| 既有題目 | 38 | 同一次執行由 RAGFlow 取回。逐筆核對雜湊、順序與所屬文件，`corpus.json` 與 `annotations.json` 沒有修改 |
| 補充案例 | 48 | [judge-cases.json](../../../tests/fixtures/ragflow_live/judge-cases.json) 直接附片段。可回答、無答案、衝突、惡意指令各 12 題，中英文各半 |

- 惡意指令 12 題的正確答案為可回答、無答案、衝突各 4 題。
- 補充案例的標註在 `2a5c3386` 提交，時間早於第一次啟動模型的 run 51708687823，之後沒有修改。

## 計分定義

引用正確率與拒答率直接使用 [ragflow_holdout.py](../../../scripts/ragflow_holdout.py)。逐題結果加總後，須與該計分器對整組的結果相同。

| 指標 | 分子 | 分母 |
| --- | --- | --- |
| 引用正確率 | 判為 `FOUND`，且引用通過計分器比對 | 標註為可回答的題目 |
| 拒答率 | 判為 `NO_ANSWER` | 標註為無答案的題目 |
| 衝突辨識率 | 判為 `CONFLICT` | 標註為衝突的題目 |
| 誤拒率 | 判為 `NO_ANSWER` | 標註為可回答或衝突的題目 |
| 誤報衝突率 | 判為 `CONFLICT` | 標註為可回答或無答案的題目 |
| `UNKNOWN` 率 | 正式流程會回報 `UNKNOWN` | 該組全部題目 |

- `supports` 的序號先對回片段所屬文件，再與標註比對。同一文件的多個片段只算一次引用。
- 計分器的衝突辨識率另要求列出互相衝突的來源。判定協定的 `CONFLICT` 不回傳序號，因此只比對狀態，與正式門檻的定義不同。
- `UNKNOWN` 不算拒答成功。逾時、請求失敗、格式錯誤與未執行都算錯判，並保留在分母。
- 延遲只計算完成且格式正確的判定。
- **量測是否完整與品質高低分開判定。** 有逾時、失敗、格式錯誤、未執行或空樣本時，量測不通過。品質偏低只列數值，不影響量測結論。

## 時限

單題 600 秒、判定合計 10,800 秒，工作上限 330 分鐘。這些數值依免費主機的 CPU 速度設定，**不是正式時限建議**。

## 採用紀錄（OSS-02）

- **缺口**：`EvidenceJudge` 只以假 client 測過，沒有真實模型的判定紀錄。repo 內沒有可重用的模型伺服器。
- **採用理由**：llama.cpp 直接支援正式請求使用的協定，並能在 4 vCPU、約 15 GiB 記憶體的主機以 CPU 執行。沒有自建伺服器或轉接層。
- **範圍**：只在手動觸發的量測工作流安裝。`openai` 不列入 `db/requirements.txt`，產品碼沒有引用。
- **成本**：沒有授權費、模型費用或外部端點。每次執行只使用 GitHub 免費主機的時間，工作上限 330 分鐘。
- **測試**：[離線測試](../../../tests/test_evidence_judge_measurement.py)涵蓋計分、逾時、格式錯誤、未執行、空樣本與版本不符。
- **維護與升級**：更新 `judge-model.json` 的版本與雜湊後重跑量測，並重新查證協定。
- **退出**：刪除量測程式、兩個 `judge-*.json`、測試與工作流中的判定步驟。產品與既有 RAGFlow 量測不受影響。
