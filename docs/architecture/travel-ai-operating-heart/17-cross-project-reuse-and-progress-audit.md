# 17｜跨專案重用、DRTS 語音整合、成熟 RAG 引擎與完整進度複核

- 複核日期：2026-12-18（Asia/Taipei）
- Travel AI Platform 基線：dev 5b42f16408d9010fc9f0fe1330586e5741ee6c09
- DRTS 程式基線：main 35cf3d43d0b3e3965809ad8219b7f0f5639702e5
- DRTS 最新進度文件：PR #4072 head codex/supervisor-continuation-20261216，draft/open；報告基線 59c65d7c50be389d734a69ec584f69de7c1b943b
- 性質：唯讀進度與程式盤點 + 架構修正建議；本文件提交不代表任何第三方服務已連線或部署。

## 1. 先回答兩個問題

### 1.1 語音客服應參考 DRTS，不應另造一套

**是。Travel AI Platform 的語音客服應以 DRTS 已完成的目標架構、voice runtime、PBX／媒體接續、原生語音 session、工具呼叫、人工接手、錄音與恢復設計作為主要重用來源。**

Travel 不應再開發第二套：
- 即時語音媒體／WebRTC／SIP session runtime。
- 原生 speech-to-speech provider adapter。
- 音訊輪次、插話中止、播放佇列及 tool result 回送。
- 語音 session reconnect／checkpoint／恢復。
- PBX／Asterisk ARI／media bridge 基礎能力。
- 通話錄音告知、同意證據、錄音接續與保存流程。
- 真人轉接、排隊、接手及媒體交接機制。

應重用 DRTS 的成熟設計及已存在程式，透過版本化介面接入 Travel 的業務服務。**重用不等於把 DRTS 的叫車訂單、車隊派遣、Geo、費率或乘客政策搬進旅行平台。**

### 1.2 店家知識檢索應採成熟 RAG 引擎

**本平台不自行實作完整 RAG pipeline。RAGFlow 列為第一優先的正式 RAG 引擎整合方案。**

RAGFlow 負責文件解析、chunking、embedding/index、hybrid retrieval、reranking、metadata filtering、引用與檢索 API。Travel 自己只負責：
- 哪個租戶可以查哪個 dataset。
- 哪個渠道／商品／服務／期間適用。
- 來源權威、核准狀態、版本與用途。
- 旅客可見與內部資料隔離。
- 即時交易事實改查 PMS／OTA／支付等正式系統。
- 把檢索證據送回同一個文字或原生語音 LLM session。

不再自行寫 chunk splitter、embedding pipeline、vector index、hybrid search 或 reranker。RAGFlow 的 dataset、retrieval API、metadata condition 與引用能力有官方文件可核對；其 GitHub repository 宣告 Apache-2.0。正式採用仍需針對部署版本、相依套件、租戶隔離及資源成本驗收。

## 2. DRTS 可重用成果盤點

### 2.1 DRTS 已有的設計與程式資產

以下以 DRTS 固定程式／文件基線為依據；「已有程式」不等於已通過正式電話驗收。

| DRTS 資產 | Travel 可重用的部分 | Travel 不應複製的部分 |
|---|---|---|
| apps/voice-media-worker | Voice runtime、session composition、provider adapter 邊界、audio lifecycle | DRTS 專屬租戶／車隊服務設定 |
| apps/voice-media-worker/src/dialogue/ | 同一原生語音 LLM session、持續對話、tool call/result correlation | 叫車專用對話指令與 tool catalog |
| native-voice-route 及相關 wiring | native duplex route、音訊事件、session route 與執行接線模式 | DRTS 乘客與派遣 domain service |
| apps/voice-media-worker/src/pbx/ | PBX call authority、Asterisk ARI／Stasis、ExternalMedia 與通話 admission 模式 | DRTS 專屬號碼、租戶及車隊映射 |
| apps/voice-media-worker/src/recording/ | 錄音來源、告知／同意、recording continuation、證據與恢復模式 | 只適用 DRTS 的錄音業務政策 |
| apps/voice-media-worker/src/handoff/ | 真人接手、轉接 worker、handoff 狀態及媒體控制權模式 | DRTS 真人客服席位與派遣排班 |
| native-confirmation-wiring、native-booking-output | 權威覆誦、播放完成證據、確認綁定及 tool execution 邊界 | 叫車費率、車種、上車點及 booking 欄位 |
| DRTS target voice architecture | 同一 LLM 持續對話、工具選擇、同一 session 接收工具結果、barge-in、人工轉接 | 交通服務政策、派車與乘客業務流程 |
| DRTS dialogue/tool contracts | 工具 schema、可信 runtime envelope、proposal／confirmation／receipt、非同步結果契約 | DRTS 專屬工具參數與交易 schema |
| DRTS voice acceptance／holdout | 語音、工具、人工接手、錯誤與負向案例的驗收方法 | 將叫車案例直接當旅遊業驗收 |

### 2.2 必須明確保留的 DRTS 限制

DRTS 是重用來源，不代表已經有一套可直接宣稱 production-ready 的通用語音服務。

2026-12-16 DRTS 進度報告記錄：
- 原生語音與正式 API／隔離 PostgreSQL 已進入整通測試。
- 最新完整叫車測試執行兩通，但兩通均未完成業務閉環。
- 該次測試 media_path=ari_loopback，不能視為真實電信 PSTN／正式 Asterisk 媒體路徑已驗收。
- 同一報告指出錄音同意 API authority、task binding、qualification、真人轉接及其他工作仍有接續缺口。
- PR #4072 是 2026-12-16 的進度證據與 Supervisor 接續文件，當前觀察為 draft/open；它不是所有接續工作已派工或已完成的證明。

因此 Travel 的重用策略是：**重用 DRTS 架構與既有程式，先抽出／封裝 provider-neutral voice runtime，再以 Travel tool adapter 接入旅遊業務；不把 DRTS 的測試成功或程式存在當成 Travel 的正式電話驗收。**

### 2.3 DRTS 與 Travel 的責任邊界

- 旅客電話／網站即時語音進入共用 Voice Gateway（來源：DRTS voice-media-worker）。
- Voice Gateway 負責 native speech-to-speech provider session、audio／barge-in／reconnect／session lifecycle、PBX／SIP／media bridge、recording／consent evidence、human handoff／transfer lifecycle。
- Travel Voice Adapter 負責 Travel Case／Work／Execution、旅客身份與訂單範圍、旅遊業 tool catalog、授權、政策與外部結果核對。
- Travel APIs 負責 booking／quote／change／cancel／refund／aftercare。
- RAGFlow Retrieval 只提供旅客／店家知識 evidence。
- 外部 Connector 負責 PMS／OTA／供應商／payment／channel。

共用語音服務不得直接連到 DRTS 的 taxi booking／dispatch API。Travel 的 domain adapter 只呼叫 Travel 自己的權威 API、Work／Execution 與 connector。文字客服與語音客服使用相同的 Travel tool contracts、Case／Work 與授權規則；語音只增加媒體與通話生命週期。

### 2.4 抽取與重用方式

1. 先對 DRTS 目標架構、實際 caller/callee、package dependencies、部署入口、測試及 license 做固定 SHA 盤點。
2. 將 provider-neutral 的 voice session／media／tool bridge／handoff／recording contract 抽成可版本化 shared package 或獨立 Voice Gateway service。
3. 讓 DRTS 與 Travel 各自提供 domain tool adapter；不共用業務政策。
4. 以 contract tests 驗證同一 Voice Gateway 可接 DRTS／Travel adapter，並驗證 tenant／session／operation 隔離。
5. 只有在抽取會造成過大改動時，才先以獨立服務 API 整合；禁止複製整份 DRTS voice worker 後各自改成兩套長期分支。

禁止把 DRTS taxi tool schema 直接當 Travel tool schema；禁止把 DRTS 內部資料庫／租戶憑證直接交給 Travel；禁止另造 ASR→intent classifier→FAQ bot→TTS 的傳統語音管線與 DRTS 原生語音 session 並行；禁止以「DRTS 有程式」宣稱 Travel 真電話已接通。

## 3. Travel 現有語音實作盤點

固定基線 dev 5b42f164... 可確認：
- services/voice/service.py 已有 durable session、voice turn、播放／中斷、查詢進度、轉接與接續等業務邊界。
- services/voice/consent.py 有可信確認證據與 quote target 綁定的設計。
- services/voice/query_progress.py 有查詢進度與事件的持久化邏輯。
- services/voice/transfer_followup.py 有轉接後的聯絡安排紀錄。
- db/repository/voice_repository.py 與 migration 0006_voice_multimedia_handoff 保存語音 session／turn／handoff 等資料。
- specs/voice/README.md 明確說明：目前只接受 WEBRTC 與 SIP_TEST；真實 SIP／電話帳號、錄音保存服務、STT、支付 provider 與 WebRTC signaling 尚不在本輪；SIP_TEST 不是正式電信連線。

**判定：Travel 已有語音業務狀態與部分持久化能力，但沒有可據以宣稱已完成的正式語音媒體／電信 provider 路徑。** 這正是應接 DRTS Voice Gateway，而不是重新寫 transport 的理由。

## 4. DRTS 的 RAG 經驗：重用治理，不重用自製檢索引擎

DRTS 2026-11-30 的舊知識治理設計及 UV-RAG-004 holdout 已有可重用概念：
- 乘客可見與內部知識分離。
- metadata hard filter：tenant、line、product、language、approval、visibility、effective dates。
- 查詢回傳來源、版本、有效期與可引用事實。
- 即時訂單、車況、費率等仍查正式 domain API。
- 無依據／來源衝突時拒答或交由人處理。
- 用人工撰寫 ground truth 的 holdout，分開測 retrieval 與模型回覆，不以模型自評當真值。

但 DRTS 目前的歷史檢索實作是自製 lexical bigram／exact alias 與條件式向量評估；其 21 份 holdout 是合成資料，只能證明演算法與判分流程可重跑，不能證明真實旅客語料品質。

**Travel 不應複製 DRTS 的 lexical／embedding／rerank pipeline 作為新產品的 RAG 引擎。**應重用其資料治理與驗收設計，檢索本身改採成熟 RAGFlow。

## 5. RAGFlow 的採用決策

### 5.1 責任分工

| 能力 | 正式責任 |
|---|---|
| 文件上傳、解析、表格／版面理解 | RAGFlow |
| chunking、embedding、indexing | RAGFlow |
| hybrid retrieval、keyword、vector、rerank | RAGFlow |
| metadata filter | RAGFlow 提供檢索能力；Travel server 產生可信條件 |
| chunk／source reference／citation | RAGFlow 回傳；Travel 保存業務來源關聯 |
| tenant、store、channel、purpose、effective date 的授權 | Travel server／既有 authorization |
| 哪個 dataset 可以被查 | Travel server 依登入者、租戶與案件範圍決定；模型不得指定 dataset |
| 即時價格、房況、名額、訂單、付款、退款 | Travel 正式 API／connector，不經 RAG |
| 同一文字／原生語音 LLM session | Travel agent runtime；RAGFlow 只作 retrieval tool，不另起一個客服 LLM |

### 5.2 服務整合方式

- RAGFlow 作為獨立 RAG service，以正式 REST API 整合；不把 RAGFlow 的管理 UI 直接暴露給一般旅客。
- Ingestion 由 Travel 的已授權 source connector 將原始來源與必要 metadata 送入 RAGFlow；保留 source URI、source hash、revision、tenant、store、channel、service/product ref、purpose、visibility、approval status、effective dates、language。
- Retrieval 由 Travel server 先判斷 tenant／user／case／channel scope，再從服務端 mapping 取得允許的 dataset IDs 與 metadata conditions，呼叫 RAGFlow POST /api/v1/retrieval。
- dataset_ids、metadata conditions、API key 均不得由 LLM 任意提供。LLM 只提供自然語言查詢；Travel server 組裝可信範圍。
- Retrieval 結果整理成 evidence package：chunk、document ref、version、source hash、適用條件、有效期、citation、retrieval metadata；再回送同一個 LLM session。
- 不使用 RAGFlow chat／agent completion 作為第二個主客服 Agent，避免文字客服與原生語音客服出現兩套不同的 LLM 決策與工作狀態。

### 5.3 多租戶隔離

- 至少以 tenant 專屬 dataset 作第一層隔離；店點／渠道／服務／語言／用途／有效期以 metadata filter 限縮。
- API key 僅由 server-side secret store 持有，前端與 LLM 不得取得。
- 平台資料庫保存 tenant_id → dataset_id 可信映射；每次 query 由 server 驗證，不接受使用者／模型傳入任意 dataset。
- metadata filter 是第二層限制，不取代平台自己的 authorization。
- 必須執行跨租戶、跨店點、內外部資料、過期文件、撤回文件及多渠道衝突的 negative tests；cross-tenant leakage = 0。
- 若 RAGFlow 在所選部署模式下無法提供足夠的租戶資料隔離與刪除證據，高敏感租戶採獨立 instance／credential boundary；不得以 prompt 說明代替隔離。

### 5.4 採用前必須完成的實測

- 版本與部署：固定正式 release、image digest、SBOM、license、security advisories、依賴服務、備份與還原。
- 語料：繁中、英文、混合語言、PDF、Word、HTML、表格、掃描文件、圖片與 OTA 頁面。
- 差異：同店多渠道方案、同名不同商品、不同有效期間、已成交訂單快照、撤回／過期／草稿文件。
- Retrieval：keyword、vector、hybrid、rerank、metadata filter、cross-language query、citation correctness。
- 安全：tenant isolation、internal/public knowledge separation、prompt injection 文件、惡意 URL、文件更新與刪除傳播。
- 品質：人工標註 holdout；recall@k、precision@k、MRR／nDCG、引用正確率、無答案拒答率、衝突檢出率；模型自評只作輔助。
- 效能與成本：ingestion throughput、query p50/p95、索引更新延遲、CPU／RAM／disk、embedding/rerank 費用、每千次 query TCO。
- 失效：RAGFlow timeout／5xx、embedding provider outage、索引落後、來源撤回、API key rotation；不得使即時交易 API 失效。

### 5.5 不選其他方案的理由

- **Dify：** 有知識庫與 RAG，但其 Dify Open Source License 對多租戶 SaaS 有額外限制，未取得書面商業授權前不作本平台多租戶 RAG 基礎。
- **Haystack：** Apache-2.0、模組化 RAG／Agent framework；適合要在 Python 服務內自行組 pipeline 的情境，但本案目標是採成熟 RAG engine，避免自己拼裝 ingestion／chunking／index／retrieval／citation，因此不與 RAGFlow 同時部署。
- **pgvector：** 可作 PostgreSQL 的向量擴充，但它不是完整 RAG ingestion／parsing／reranking／citation 產品。可以作 RAGFlow 的底層技術候選或其他查詢用途，不得把「裝 pgvector」稱為完成 RAG。
- **自製 lexical／embedding／reranker：** 不採用作正式主引擎；只保留在測試／比較需要的最小基準，避免形成第二套 production pipeline。

RAGFlow 的官方文件版本與 repository release 需在實際採用時再核對；不得以浮動 latest 部署。其 quickstart 對 x86、CPU／RAM／disk、Elasticsearch 或 Infinity 等有明確要求，必須把這些納入 GCP TCO，而不是假設它是零成本輕量套件。

## 6. 完整專案進度複核（2026-12-18）

### 6.1 GitHub PR 與分支

| PR | 範圍 | 目前狀態 | CI／證據判讀 |
|---|---|---|---|
| #22 | Full V1、Google 規格入口、初步 OSS 選型 | 2026-12-16 已合併至 dev | 文件已進 dev；不代表 Google 已產出介面 |
| #23 | 共用契約、Full V1 驗收歸屬 | 2026-12-17 已合併 | Repository validation success |
| #25 | PostgreSQL 授權消耗、政策與旅客同意 | 2026-12-17 已合併 | Repository validation success；不等於正式外部登入／付款 |
| #26 | 逐帳號操作能力與五類服務 mock | 2026-12-17 已合併 | Repository validation success；五類 mock 不等於正式供應商 |
| #24 | Full V1 dependency inventory、SBOM、OSS CI gate | open，非 draft | head 5212b372... 的 Repository validation success；尚未合併 |
| #27 | OSS adoption／整合邊界文件 | open，draft | head a8ec242d... 的 Repository validation success；尚未合併 |

本次觀察的 dev HEAD 為 5b42f164...；main 為 e0908fb...，開發整合與近期 PR 以 dev 為準。PR merge、dev 整合、main 發布、部署及 production 驗收分開追蹤。

### 6.2 產品與工程實際狀態

| 領域 | 已有證據 | 尚未證實／缺口 | 判定 |
|---|---|---|---|
| Full V1 產品規格 | 12 組功能、23 組 UI 需求、16 條旅程、60 項驗收文件已存在 | Google 工具產出、完整設計審查尚未交付 | 規格已建立，設計交付未完成 |
| PostgreSQL／領域契約 | repository、migration、Case／Work／Execution／Approval 相關契約及 PR #23 | 需完整實跑各正式環境、回復與端到端交易 | 部分工程已落地 |
| 授權 | PR #25 合併，授權消耗、政策與同意有資料庫／服務測試 | 正式外部身份、OAuth／旅客身份驗證、真實支付授權 | 核心授權程式有進展，外部整合未完成 |
| Connectors | PR #26 合併，能力描述與五類 mock：體驗預訂、PMS 房晚、延遲 OTA 發布等 | 真實 OTA／PMS／支付／供應商帳號、正式 API、rate limit、商用權限 | 目前以 mock／adapter 契約為主 |
| 文字客服 | Conversation／Case／Work、handoff／outbound 等服務與測試 | 真正 LINE、Email、OTA Messaging provider 連接及多渠道真實 E2E | 部分 domain service，非正式渠道完成 |
| 語音客服 | services/voice、voice repository、migration 0006；session、turn、consent、query progress、transfer follow-up | 真正 STT、TTS／native realtime、WebRTC signaling、SIP/PBX、電話號碼、錄音服務 | 有語音業務持久化，不具正式媒體／電信證據 |
| 知識與 RAG | services/source_context 有來源解析、事實、revision、purpose、authority 及租戶交易範圍 | 沒有 RAGFlow、Haystack 或其他完整 RAG engine；沒有 chunking／embedding／hybrid retrieval／reranking／citation production pipeline | **RAG 引擎尚未整合** |
| 經營洞察 | services/insights 有 observation／proposal 等業務服務及多項測試 | 真實來源資料覆蓋、實際 ROI 歸因、持續改善成效 | 領域邏輯有進展，真實資料與效果待驗 |
| 語音與工具 OSS | OSS 清冊與選型規格 PR #24／#27 | 尚未把 DRTS voice runtime 與成熟 RAG engine 納入已核准整合 | 本次補正缺口 |

### 6.3 OSS 清冊的限制

PR #24 已將 inventory script 接入 CI，檢查直接依賴、版本快照、SBOM 與指定 Python 目錄的靜態 imports；7 項盤點測試通過。但它不等於完整供應鏈盤點，尚不能自動涵蓋所有動態載入、Node／TypeScript、容器映像、系統套件、模型權重、外部 API、license 的實際使用條款或 production image digest。PR #24 仍 open，不能寫成已合併。

本次盤點也發現：services/source_context 是有來源治理的結構化事實抽取／解析，不是成熟 RAG 引擎；services/voice 是持久化與交易邊界，不是 DRTS 原生語音 transport。這兩項不能因檔案名稱或已有測試而誤標完整。

## 7. 接續工程任務與依賴

### DRTS-VOICE-REUSE-01｜DRTS voice runtime 可重用性與抽取設計
- 依據：DRTS target-voice-customer-service-architecture.md、target-voice-dialogue-and-tool-contracts.md、server.ts、PR #4072 進度證據。
- 產出：固定 SHA 的 module/caller/dependency/ownership map；標記可直接重用、需抽取、不可重用；決定 shared package 或獨立 Voice Gateway service。
- 驗收：不複製 DRTS taxi domain；Travel domain tool adapter 獨立；同一 runtime 可注入 DRTS／Travel tool catalog；voice session、tool call、human handoff、recording consent 及 tenant scope 有 contract tests。
- 不得宣稱：DRTS 的完整語音產品已 production-ready，或 Travel 已接通電話。

### RAG-ENGINE-01｜RAGFlow 部署與旅遊語料驗證
- 依據：RAGFlow official HTTP API、quickstart、Apache-2.0 license；本文件 §5。
- 產出：固定 release／image digest、SBOM、部署拓樸、GCP TCO、tenant dataset mapping、metadata schema、API adapter、ingestion pipeline、retrieval endpoint。
- 驗收：繁中／英文／混合文件 holdout；citation correctness；metadata hard filter；cross-tenant leakage=0；文件更新／撤回生效；p95 latency 與每千次 query 成本有實測。
- 禁止：自製 chunker／embedding／reranker 作正式 pipeline；以 pgvector 安裝代替完整 RAG；讓模型任意傳 dataset_id。

### RAG-VOICE-TOOL-01｜同一 LLM session 的知識搜尋工具
- 依賴：RAG-ENGINE-01、DRTS-VOICE-REUSE-01。
- 產出：共用 knowledge.search tool contract，供文字與原生語音 session 使用；server side 注入可信 tenant／store／channel／purpose／effective scope。
- 驗收：同一 LLM session 收到 retrieval evidence 後繼續對話；不另起第二個客服 Agent；每個回答可查引用；即時價格／房況／訂單／付款仍查正式 domain API。

### VOICE-E2E-TRAVEL-01｜旅行平台語音端到端
- 依賴：DRTS-VOICE-REUSE-01、Travel Voice Adapter、RAG-VOICE-TOOL-01。
- 產出：網站即時語音、真實 SIP／電話（若選用）、插話改口、工具呼叫、預訂／改期／取消、真人接手、斷線接續、同意與結果核對。
- 驗收：真實 provider／媒體／domain API 同版證據；改口不重複交易；接手後 AI 不競爭；未知結果先查 receipt；語音與文字共享同一 Case／Work。

### OSS-01／OSS-02 接續
- OSS-01：擴大清冊範圍到 TypeScript、容器、OS packages、模型與 external services；不把 PR #24 的 Python inventory 當全供應鏈完成。
- OSS-02：每個新增元件 PR 填來源、license、版本、整合責任、TCO、測試、rollback 與退出策略；自建通用引擎需 ADR。
- 以上任務不取代既有 AOH／ENG 工作；應映射至既有 canonical tasks，避免第二套任務看板。

## 8. 本次結論

1. Travel 語音不重做：以 DRTS voice runtime／PBX／native voice／handoff 作重用來源，Travel 只提供 domain adapter。
2. Travel RAG 不土法煉鋼：RAGFlow 為首選整合引擎，Travel 保留來源權限、適用範圍、交易真值與工作語意。
3. 不同 LLM session 不重複：語音與文字共用 Travel tools；RAGFlow 只回檢索證據，不另做一個主客服 Agent。
4. DRTS 不是完成證據：最新記錄的語音整通測試仍有失敗及 loopback media 限制，需依其最新固定 SHA 再驗。
5. Travel 也不是 production-ready：現有語音是業務持久化、外部渠道是 mock／contract，RAG engine 尚未整合。
6. 下一步應先完成 DRTS 重用抽取與 RAGFlow integration design／部署評估，再接正式語音及知識工具；不要重新開發通用語音或 RAG 基礎設施。


## 9. 固定來源與官方參考

### DRTS 程式與進度
- [DRTS target voice architecture](https://github.com/ajoe734/drts-fleet-platform/blob/main/docs/02-architecture/target-voice-customer-service-architecture.md)
- [DRTS target voice dialogue/tool contracts](https://github.com/ajoe734/drts-fleet-platform/blob/main/docs/02-architecture/target-voice-dialogue-and-tool-contracts.md)
- [DRTS voice-media-worker composition](https://github.com/ajoe734/drts-fleet-platform/blob/main/apps/voice-media-worker/src/server.ts)
- [DRTS 2026-12-16 progress verification](https://github.com/ajoe734/drts-fleet-platform/blob/codex/supervisor-continuation-20261216/docs/04-uat/project-progress-verification-20261216.md)
- [DRTS Supervisor continuation PR #4072](https://github.com/ajoe734/drts-fleet-platform/pull/4072)

### RAGFlow 官方來源
- [RAGFlow GitHub repository and declared Apache-2.0 license](https://github.com/infiniflow/ragflow)
- [RAGFlow HTTP API reference](https://ragflow.io/docs/http_api_reference)
- [RAGFlow quickstart and deployment prerequisites](https://ragflow.io/docs)
- [RAGFlow repository LICENSE](https://github.com/infiniflow/ragflow/blob/main/LICENSE)

官方 HTTP API 文件明列 dataset 建立、document parsing、retrieval API、dataset_ids、metadata_condition、rerank_id、keyword、cross_languages 及 reference metadata；這些是本案選擇 RAGFlow 作成熟 RAG 引擎的主要功能依據。Quickstart 的資源需求與 Elasticsearch／Infinity 依賴也必須納入正式 TCO。官方文件版本與 repository release 如有差異，實際採用時需固定 release/tag 與 image digest，不能使用浮動 latest。
