# ADR 0006　Full V1 通用依賴的採用與退出

2026-12-16，提出供審查。依 [OSS-First §2–9](../architecture/travel-ai-operating-heart/15-oss-first-architecture.md) 及 [基線清冊](../architecture/oss-inventory/README.md) 延伸既有能力，不新增平台服務。2027-03-16 重評，遇到授權、重大公告、SLO 或客戶介面改變提前重評。既有功能延伸可並行。

## 選擇與缺口

從左到右先查客戶現況、官方契約，再評估 OSS、商用及必要的領域實作。客戶工具與介面為待確認路徑。候選取自架構 §3，尚缺精確版次、授權、維護及實測證據，均未評分或核准。表中「保留」指基線已有程式，「缺」指未取得對應通用設施的使用證據。商用欄列出付費條件與主要成本。各列均不採用自行開發通用引擎。

| 能力與現狀 | 客戶工具 → 官方入口 | OSS 評估候選與取捨 | 商用評估 | 決策、資料控制與退出 |
|---|---|---|---|---|
| workflow 保留 db/repository/execution_repository.py，缺跨服務 runtime | PMS 任務 → 狀態 API | Temporal 待跨服務重播需求，LangGraph 不並行掌控長工作 | 託管工作流按執行量付費，省叢集值班 | 保留 Work 與 Attempt 權威，切換先停領取、清查 UNKNOWN，以原 key 接續，歷史遷移難 |
| agent 保留 WorkbenchService，缺通用 agent loop | 客服台 → 模型工具 SDK | LangGraph 或 PydanticAI 僅在單次推理需狀態時比較 | 託管 agent 按呼叫付費，須能匯出 trace | 優先接 SDK，工具參數仍經執行授權，保留去識別測例以替換模型 |
| model gateway 缺路由 | 客戶模型端點 → 官方模型 API | LiteLLM 待多模型切換確有需求 | 雲端路由按 token 與外傳量計，須符合區域限制 | 單一路徑先接官方端點，保留租戶成本與請求契約，匯出用量後切換 |
| retrieval 已用 PG，缺向量檢索 | 知識庫 → 搜尋 API | 先測 PG 全文，召回不足才比較 pgvector 或 Qdrant，擇一 | 代管搜尋按索引與查詢量，注意資料外移 | 保留 tenant、來源有效期與權威性，從原文重建索引，禁止推定名額與價格 |
| identity 缺登入供應商 | 企業 IdP → OIDC | Keycloak 僅在聯邦規則需自管時試評 | IAM 依活躍帳號，減少登入維運 | 優先整合，保留 issuer、subject 與 tenant 映射，遷移須重新綁定並撤銷舊 session |
| authorization 保留 AuthorizationService.precheck_before_dispatch | 客戶角色 → IdP claims | 關係圖複雜才評 OpenFGA，規則外置才評 OPA | 代管政策按判定量，增加延遲 | 保留決策版本、撤回和上下文驗證，外部政策僅供判定，匯出規則並重播允拒案例 |
| observability、audit、eval 保留 services/ops/logging.py 的 structured_operation_log，缺 trace 平台 | 監控台 → 匯入 API | 優先評 OpenTelemetry 作輸出，Langfuse 僅補模型評估，無平台才比 Prometheus/Grafana | 代管按寫入及保留期付費 | 去識別後匯出，業務證據獨立保存，換 exporter 並比對 correlation ID，不建第二個儀表板 |
| browser 只有 Node VM，缺瀏覽器 | 商家後台 → 優先 API | Playwright 供互動驗證，無 API 且已授權才評操作 | 雲端瀏覽器按分鐘，須隔離工作階段 | 無授權不操作，失去 UI 契約轉人工查核，保留操作證據 |
| voice 保留 VoiceService.create_session 與 0006，缺電信傳輸 | 原 PBX → 電信 webhook | Asterisk 或 LiveKit 依 SIP 或媒體需求比較，值班成本高 | 優先電信服務，按分鐘、號碼與錄音計 | 保留同意、驗身與交接，匯出 session 對照、清退錄音，號碼移轉難 |
| secrets 僅 scripts/eng09_preflight.py validate，缺託管 | 客戶 vault → 官方短期憑證 API | OpenBao 待自管要求，需輪替及復原演練 | 雲端 Secret Manager 按版本及讀取量 | 優先沿用受控儲存，平台只綁租戶引用，換庫重發、驗證後撤銷舊憑證 |
| billing 保留 billing_repository.record_business_fee、record_operational_cost，缺訂閱供應商 | ERP → 帳單 API | Lago 或 Kill Bill 待計量缺口，先查模組權利 | 代管按帳單量或金額，須比較對帳工時 | 保留成果歸因與結算沖銷，匯出合約與明細、逐筆對帳後切換，遷移難 |
| document parsing 缺通用解析 | 文件庫 → 匯出文字 API | Tika 或 Unstructured 需以版面語料評估 | Document AI 按頁，敏感文件先確認區域 | 保留來源與權利，原件可重跑，禁止將解析值直接當交易事實 |
| event messaging 保留 0005 及 append_outbox_event、record_inbound_event | 原 broker → 訂閱 API | 跨環境才比 NATS 或 Kafka，避免多套重播 | Pub/Sub 按傳輸及留存量 | 保留事件版本、去重與水位，停消費後從 outbox 核對並重播 |

依 ADR 0001–0003 與 SD，商家責任、不可變批准和結果查核需要領域語意。保留執行前拒絕與核對，驗收看跨 tenant 拒絕、批准變更失效、查核後同筆外部結果。既有 `services/{authorization,workbench}/canonical_json.py` 的 `payload_hash`、`decision_payload_hash` 及兩份 schema_validation 有整併機會。先比對嚴格解析、編碼、既存批准雜湊與 schema store，再提共用底層及舊入口相容方案。未證明無呼叫者、無資料依賴、遷移與回復可行前不刪除。

## 同口徑成本比較

以同一租戶數、流量、SLO、保存期與區域比較首年 TCO。計入一次整合與退出工時、每月升級、安全、HA、監控、值班、備份復原工時，另加訂閱、用量、儲存、外傳與預期事故損失。以下是試算假設，無報價或實測時不作採購承諾。以每小時 NT$1,000 計，金額另加各方案非人力成本。

| 路徑 | 整合 + 退出 + 12 × 月工時 | 首年人力 NT$ | 主要變數 |
|---|---|---:|---|
| 既有工具 | 8 + 4 + 12 × 1 | 24,000 | 合約增購席位 |
| 官方介面 | 24 + 8 + 12 × 2 | 56,000 | 配額與版本淘汰 |
| 自管 OSS | 64 + 24 + 12 × 12 | 232,000 | HA、備援、值班與授權義務 |
| 商用託管 | 32 + 24 + 12 × 3 | 92,000 | 最低消費、資料匯出與鎖定 |
| 自建通用服務 | 240 + 40 + 12 × 20 | 520,000 | 長期相容、事故與維護責任 |

若語音託管與自管同樣符合資料及復原需求，託管首年額外非人力成本低於 NT$140,000 時較省。各能力應代入上表計費單位與真實工時重算。

## OSS-02 功能 PR 檢核（可複製）

- [ ] 需求、驗收、tenant／部署模式與 owner ＿＿。已搜尋套件、skills、MCP、connector、核准清單及 callers ＿＿。重複入口整併或並存理由 ＿＿。
- [ ] 客戶工具 ＿＿ → 官方 API／SDK／Webhook ＿＿ → OSS 搜尋結果與缺口 ＿＿ → 商用方案 ＿＿ → Integrate／Adopt／Buy／Build 及取捨 ＿＿。自建通用設施附已核准架構 ADR、量化差異與維護責任 ＿＿。
- [ ] repo、tag、license file、版本、模組與商用權證據 ＿＿。分開 OSI、source-available、社群與商業版。逐租戶列用量、SaaS、修改及散布限制，AGPL、SSPL、Elastic 或 Sustainable Use 等疑義附法務結論 ＿＿。
- [ ] release、維護者、issue 回應、production 案例、安全政策、SBOM 差異、CVE、惡意套件及依賴混淆檢查證據 ＿＿。未知不得填通過。
- [ ] OSS 分數依序填功能 /20、成熟 /15、維護 /10、授權 /15、安全 /15、整合 /10、可觀測測試復原 /10、可替換 /5，合計 ＿＿。低於 70 不入核心，70–84 限隔離試用，85 起可送正式審查。授權不清或高風險漏洞一律不採用。
- [ ] 首年 TCO、資料位置與外傳、值班、更新、回歸、備份還原證據、替代方案、遷移與退出成本、重評日 ＿＿。無新增依賴可引用既有證據並說明不適用項。沿用現有 PR 審查。
