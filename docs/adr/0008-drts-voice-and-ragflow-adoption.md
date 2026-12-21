# ADR 0008：重用 DRTS 語音能力並採用成熟 RAG 引擎

日期：2026-12-18。狀態：提出供工程審查；RAGFlow 為首選整合方案，正式部署需完成版本、租戶隔離、效能及成本驗收。

## 背景

使用者明確要求：旅行平台語音客服須參考另一個專案 DRTS 的優秀做法，不重新造輪子；店家知識檢索必須採用成熟 RAG 工具，不自行拼裝 chunking、embedding、索引與 reranker。

Travel 目前有 services/voice/、voice repository 與 migration 0006，但其規格明示真實 SIP、電話帳號、錄音保存、STT、WebRTC signaling 尚未完成。services/source_context/ 有來源、事實、用途、revision 與租戶範圍治理，但不是完整 RAG engine。

DRTS 已有目標原生語音架構與 voice-media-worker、PBX／Asterisk、native duplex provider composition、recording／consent、handoff、tool execution 等程式資產；但其 2026-12-16 進度報告仍記錄整通測試失敗及 ARI loopback media 限制，故只能作為重用來源，不可宣稱已 production-ready。

## 決策

### 1. Voice runtime
- 以 DRTS voice architecture 與既有程式為重用基線。
- 優先抽取 provider-neutral voice runtime／media lifecycle／tool result bridge／handoff／recording consent；可用 shared package 或獨立 Voice Gateway service，依固定 SHA 的 caller/dependency/operational map 決定。
- Travel 保留自己的 Case／Work／Execution／Approval、旅客身份、旅遊業 tool catalog、PMS／OTA／供應商／付款規則及 source-of-truth reconciliation。
- 不複製 DRTS taxi booking、dispatch、fare、vehicle、Geo 及 passenger business logic。
- 語音與文字客服使用同一 Travel tool contracts、同一工作及授權；原生語音模型維持同一持續 session，不另建傳統 intent classifier／FAQ bot／第二個客服 Agent。

### 2. RAG engine
- RAGFlow 作為 Travel 的第一優先成熟 RAG 引擎與正式整合對象。
- RAGFlow 負責 document parsing、chunking、embedding/index、hybrid retrieval、reranking、metadata filtering 與 citation。
- Travel server 負責 tenant／store／channel／purpose／visibility／approval／validity 的可信授權及 dataset mapping。
- LLM 不可自行指定 dataset_id、tenant、metadata condition 或 RAG API key。
- 文字與語音共用 knowledge.search read-only tool；RAGFlow 回傳 evidence package 給原本 LLM session，不以 RAGFlow chat／agent 取代 Travel 主客服 Agent。
- 即時價格、庫存、可售狀態、訂單、付款、退款永遠查原系統／domain API，不由 RAG 文件回答。

### 3. 不採用的替代方式
- 不自行開發 production chunking／embedding／hybrid search／reranker。
- 不把 pgvector 單獨當成完整 RAG 產品；若使用，只作經證實需要的底層索引元件。
- 不同時部署 RAGFlow 與 Haystack 形成兩套 RAG pipeline。Haystack 是 Apache-2.0 RAG／Agent framework，可在未來需要 Python 內嵌自訂 pipeline 時重新評估。
- Dify 的 Open Source License 有額外多租戶 SaaS 條件；未取得書面商業授權前，不選作本平台多租戶 RAG 核心。

## 採用條件與驗收

RAGFlow 正式使用前需固定版本與 image digest，檢查主程式及傳遞依賴 license、SBOM、CVE、備份復原、GCP 資源與 TCO；完成繁中／英文／混合文件 holdout、metadata hard filter、citation correctness、跨租戶負向測試、文件更新與刪除、p95 latency 及成本測量。若租戶隔離不足，採獨立 instance／credential boundary；不得只靠 prompt 或 metadata filter 宣稱隔離。

Voice runtime 重用前需固定 DRTS SHA，完成可重用模組、caller、dependency、license、deploy、secret、CI、observability、rollback map；通過 DRTS／Travel 各自 domain adapter contract tests。DRTS 現有 E2E 結果不代替 Travel 真實語音驗收。

## 影響

本 ADR 新增架構決策與工程工作，不代表本次已安裝 RAGFlow、部署 voice gateway、接通 SIP／OTA／PMS 或正式開啟語音自動化。實作前需更新 backlog、契約與 CI，保留單一工作／交易權威。
