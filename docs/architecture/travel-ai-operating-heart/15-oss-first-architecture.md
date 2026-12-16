# OSS-First 架構原則與重用清單

- 狀態：Architecture decision supplement，候選技術需依實際版本、授權、維護狀況及整合測試再核准。
- 日期：2026-12-15
- 適用：Travel AI Platform 與 Self-Evolving Business Control Plane
- 核心原則：**Buy / Adopt / Integrate before Build。不得因為可以用 LLM 寫程式，就自行重造成熟基礎設施。**

## 1. 強制決策順序

每個新功能或工程需求，在開發前必須依序提出：

1. **既有客戶工具是否已能完成？** 優先使用客戶原有 PMS、OTA、Channel Manager、CRM、ERP、日曆、支付、Email 與通訊工具。
2. **供應商官方 API／SDK／Webhook 是否足夠？** 優先採官方介面，不用 Browser 模擬已有的穩定 API。
3. **是否已有成熟 OSS 可直接部署或整合？** 查 GitHub 活躍度、正式文件、release、issue、security advisory、license、SBOM、社群與 production 使用證據。
4. **是否已有成熟商業服務比自行維護更划算？** 比較總持有成本，包含值班、升級、安全、備份、HA 與事故責任。
5. **只在以上均不適合時才自建。** 自建必須提出差異化理由、成本、替代方案、退出策略與維護 owner。

不得把「LLM 能產生程式碼」當成自建理由，也不得把「開源」直接等同免費、無限制或可商用。

## 2. Build / Adopt / Integrate / Buy 判斷

| 決策 | 適用情況 | 例子 |
|---|---|---|
| Integrate | 客戶已經有正式系統且功能足夠 | PMS、OTA、Calendar、Email、CRM、支付 |
| Adopt OSS | 成熟開源專案已解決通用技術問題 | workflow runtime、observability、policy engine |
| Buy / Managed | 自管成本、可靠性或合規成本高於服務費 | managed database、telephony、email delivery、object storage |
| Build | 這是產品差異化且沒有適合替代品 | Business Context、Evidence semantics、Opportunity economics、Capability P&L、Reuse/IP governance |

每次決策需留下 ADR：候選方案、license、成熟度、功能缺口、整合成本、運維成本、資料控制、供應商鎖定、替換難度、選擇理由及重評日期。

## 3. 建議重用的技術領域與候選專案

以下是**候選清單，不是已核准依賴或最終技術選型**。各專案版本、license、企業版功能邊界與安全公告在實際採用時須重新查核。

| 能力 | 優先評估的 OSS／標準 | 建議用途 | 我們仍需自己做的部分 |
|---|---|---|---|
| Durable workflow / orchestration | Temporal；LangGraph（按需求選一個主責層） | 長時間工作、重試、checkpoint、human-in-the-loop；LangGraph 適合有狀態 Agent 控制流，Temporal 適合跨服務耐久交易工作 | Work／Case／Approval 的領域語意、租戶政策、外部結果 reconciliation |
| Agent framework / harness | LangGraph、PydanticAI、現有模型供應商 SDK；先做小型比較 | Agent loop、tool call、structured output、stateful execution | 商家工作定義、能力授權、商業決策，不造通用 agent framework |
| Model gateway / routing | LiteLLM | 多模型統一 API、routing、fallback、key／budget／成本歸集 | 依租戶／Capability 的商業成本模型與價格政策 |
| Agent/RAG observability & eval | Langfuse、OpenTelemetry | trace、prompt/version、dataset、eval、成本追蹤；OTel 作跨工具標準 telemetry | 外部交易 outcome、人工接手正確性、客戶 ROI 的獨立驗證 |
| Authorization / policy | OpenFGA、OPA | OpenFGA 管理關係式授權；OPA 執行 policy-as-code | 租戶商業授權模型、Approval 不可變規則、Work Lease 與 action gate |
| Retrieval / vector search | PostgreSQL full-text / pgvector、Qdrant（依規模與需求選擇） | 關鍵字、向量與 hybrid retrieval | Source authority、validity、scope、conflict resolution、tenant data policy |
| Identity / SSO | Keycloak 或雲端 IAM／OIDC 服務 | 使用者登入、OIDC、SSO、身份聯邦 | Per-agent workload identity、agent owner、capability-specific grants |
| Browser automation | Playwright；在必要情境評估 Computer Use | 可測試的 browser automation、UI regression、受限操作 | 網站操作政策、權限邊界、交易核對與人工 fallback |
| Telephony / voice infrastructure | Asterisk、LiveKit 等依電話／即時語音場景評估；搭配正式電信供應商 | SIP/PBX、media transport、real-time voice infrastructure | 旅遊業對話流程、旅客身份驗證、通話工作接續、客服 outcome |
| Secrets / secrets lifecycle | OpenBao 或雲端 Secret Manager | 憑證保存、輪替、存取稽核 | 每個 tenant／agent 的 credential binding 與撤銷流程 |
| Audit / metrics / tracing | OpenTelemetry、Prometheus、Grafana（依既有平台能力） | metrics、logs、traces、dashboard | Evidence Graph 與 Capability P&L 的業務語意 |
| Document parsing | Apache Tika、Unstructured 等候選；先評估雲端 Document AI | PDF、Office、HTML、掃描文件解析 | 文件來源權威、商家差異、適用期間與政策確認 |
| Event / messaging | 先用現有雲端 Pub/Sub 或既有 message broker；需要跨環境再比較 NATS／Kafka | event transport、buffer、replay | Event contracts、dedupe、correlation、business idempotency |
| Billing / metering | 先評估 Lago、Kill Bill 或既有 billing provider | usage metering、subscription、invoice primitives | Outcome definition、Capability P&L、客戶 ROI 與客製化報價 |

### 3.1 特別避免同類元件重複引入

- Durable execution 只選一個主權威系統。Temporal 與 LangGraph 不是直接互相替代：若兩者同時使用，必須明確規定 Temporal 管跨服務長工作，LangGraph 僅管單次 Agent reasoning subgraph，並證明必要性。
- Retrieval 不要一開始同時部署多個 vector database。先用既有 PostgreSQL／pgvector 或一個 Qdrant，依資料量、hybrid search、filtering、運維及效能測試決定。
- Observability 以 OpenTelemetry 作標準輸出，Langfuse 作 LLM trace/eval UI 候選；不要再自建另一套 prompt trace dashboard。
- Model gateway 先選 LiteLLM 或雲端原生模型路由，不自行建立多供應商 API proxy。
- Identity 與 authorization 分開：Keycloak/OIDC 解決人類登入，OpenFGA/OPA 解決資源與政策判斷；per-agent workload credential 仍需清楚設計。
- Browser automation 優先 Playwright 等可測試工具；只有網站無可用 API 且使用者授權時才使用 Computer Use。不可同時維護多套無明確用途的 browser automation。
- 電話系統採成熟 PBX／media／電信服務；不自建 SIP stack。AI 對話與工作接續才是產品層。
- Billing OSS 只處理 metering/subscription/invoice primitive，不把它當成 outcome pricing 或商業價值計算引擎。

## 4. 我們應該自行開發的差異化核心

以下列出可能需要自行實作的領域邏輯。第一版只交付 [完整系統規格](12-first-release-complete-system.md) 與 [驗收矩陣](14-full-v1-acceptance.md) 確認的範圍。第 9 項的跨產業產品化沿用 [08 延伸構想](08-capability-evolution.md) 的提案身分。

1. **Travel Business Context Resolver**：理解旅遊商家的來源、方案、渠道、旅客條件、有效期間及差異；不重建商品主檔。
2. **Guided Onboarding Playbook Engine**：依業態逐步問、讀取、連接、測試、確認授權、啟用能力；每步可暫停及恢復。
3. **Operating Heart Work Model**：把多渠道事件轉成工作，整合 Work／Case／Conversation／Execution／Approval，支援人工接手與交還。
4. **Source-of-Truth Reconciliation**：確認 OTA、PMS、支付及供應商操作的真實結果，處理 PENDING／UNKNOWN／部分成功。
5. **Evidence Graph semantics**：Observation → Hypothesis → Decision → Action → Outcome → Economic Impact 的業務證據關係。
6. **Opportunity Engine**：從店家實際工作、旅客未滿足需求、外部案例及工具更新提出可驗證機會。
7. **Capability Economics / P&L**：分開客戶 ROI 與平台單位經濟，歸集模型、工具、人工監督、開發、維護及事故成本。
8. **Outcome & Pricing Contract**：定義可計價成果、排除條件、爭議處理、合約 entitlement 及客戶同意。
9. **Capability Evolution / Reuse Governance**：客製化分 tenant／industry／platform 層，處理 IP、license、資料隔離及產品化。
10. **Travel vertical playbooks**：住宿、旅行社、交通、體驗與票券的工作語境、導入問題及驗收案例。

這些核心應以成熟 OSS 為底座，而不是重寫底層通用能力。

## 5. 明確禁止自行造輪子的項目

除非 ADR 證明現有方案不足，否則禁止自行開發：
- 通用 Agent runtime／tool calling framework。
- 通用 workflow scheduler／durable execution engine。
- 通用 vector database／search engine。
- 通用 OIDC／SSO／identity provider。
- 通用 policy engine。
- 通用 LLM gateway／token counter。
- 通用 tracing／metrics／logging platform。
- 通用 browser automation engine。
- 通用 SIP／PBX／media server。
- 通用 billing ledger／subscription engine。
- 通用文件解析引擎。

## 6. License、供應鏈與維運檢查

採用任何 OSS 前必須：
1. 確認實際 repository、release tag 與 license file；不能只看專案網站寫「open source」。
2. 區分 OSI-approved open source、source-available、community edition 與商業授權模組。
3. 確認 AGPL、SSPL、Elastic License、Sustainable Use License 等特殊條款對 SaaS、修改、再散布及商業使用的影響；有疑慮先法務審查。
4. 產生 SBOM，掃描 CVE、惡意套件、依賴混淆與供應鏈風險。
5. 檢查最近 release、維護者數量、issue 回應、security policy、升級路徑及備份還原。
6. 評估 self-host 的 HA、monitoring、patching、on-call、backup、disaster recovery 的真實人力成本。
7. 記錄替代方案與退出方式，避免核心資料被單一 OSS 專案綁死。
8. 對每個 tenant 追蹤 license／用量／部署模式限制。

## 7. OSS 評分與決策門檻

候選專案以 100 分評估：
- 功能符合度 20
- production maturity／採用證據 15
- 維護活躍與 release 品質 10
- license／商用權利清晰 15
- 安全與供應鏈 15
- 整合成本 10
- 可觀測、可測試、可回復 10
- 可替換性／避免 lock-in 5

低於 70 分不得直接成為核心依賴；70–84 分可在隔離範圍試用；85 分以上可進正式採用審查。涉及授權不清或高風險漏洞者，不論分數均不得採用。

## 8. 對本專案的實際落地要求

新增工程工作包 **OSS-01：OSS Inventory & Architecture Fit**：
- 盤點 repository 現有程式與依賴，找出已經重複造輪子的地方。
- 讀取既有 GCP、Pantheon OSS 整合規範與 CI 報告，優先沿用已驗證的基礎設施。
- 為上表每一類列出「已存在／已採用／候選／不採用」。
- 對照目前 SA／SD，指出可刪除的自製重複元件，但刪除前必須證明無呼叫者、無資料依賴及有遷移／回復方案。
- 產出 dependency map、license inventory、SBOM、ADR 及總持有成本比較。

新增 **OSS-02：Adopt Before Build Gate**：
- 所有新功能 PR 必須填寫：現有能力、OSS 搜尋結果、採用／不採用理由、license、維護成本、替換策略。
- 若要自行開發通用基礎設施，必須取得架構 ADR 核准。
- AI coding agent 在產生新模組前，先搜尋 repository 內既有套件、skills、MCP、connector 及已核准 OSS 清單。
- 發現重複功能時，先提整併方案，不得再新增第二套入口。

## 9. 驗收標準

- 每個基礎設施類別都有 OSS／managed／build 決策及理由。
- 沒有未經審查的 license 或 source-available 套件被標成 OSS。
- 同類 workflow、agent runtime、vector store、identity、observability 不存在無理由的多套並行。
- 每個核心依賴有版本、owner、更新策略、security scan、backup／restore 及退出方案。
- 新增自製基礎設施有 ADR 與量化理由。
- 自製核心對應已確認的旅遊營運需求與驗收項目，產品演化提案另行評估。

## 10. 參考官方文件（採用前仍須重查）

- Temporal：<https://docs.temporal.io/>
- LangGraph：<https://docs.langchain.com/oss/python/langgraph/overview>
- LiteLLM：<https://docs.litellm.ai/>
- Langfuse：<https://langfuse.com/docs>
- OpenTelemetry：<https://opentelemetry.io/docs/>
- OpenFGA：<https://openfga.dev/docs>
- OPA：<https://www.openpolicyagent.org/docs>
- Qdrant：<https://qdrant.tech/documentation/>
- Keycloak：<https://www.keycloak.org/documentation>
- Playwright：<https://playwright.dev/docs/intro>
- Asterisk：<https://docs.asterisk.org/>
- LiveKit：<https://docs.livekit.io/>
- OpenBao：<https://openbao.org/docs/>
- PostgreSQL：<https://www.postgresql.org/docs/>

以上是候選評估起點，不是全部已通過 license／production 審查。
