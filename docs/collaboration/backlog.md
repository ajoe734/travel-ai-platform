# 可交付的開發任務

2026-11-22 建立；2026-12-15 新增 AI Operating Heart 設計工作包。以下是工程任務，不是已完成清單。工作目錄可於對應任務建立；本次不以空檔案偽裝實作。

原 SA 的首輪範圍完整保留：文字與語音接單、售後／客訴、數據洞察與商家討論、素材取得、服務新版核准、兩個授權入口發布、訂單與成本回流。ENG-01～09 是先行工程依賴，ENG-10～12 同屬首輪必要工作；第一條接單流程完成或 ENG-09 完成，不等於整個首輪驗收通過。完整需求仍以 SA 的 FR-01～32 與驗收矩陣為準。

## ENG-01～ENG-12：既有工程任務

既有 ENG-01～ENG-12 原文與驗收維持不變，見本文件原有任務內容；本次新增的 AI Operating Heart 工作包須與其合併排依賴，不得另建第二套 Case／Work／Execution／Approval。

## AOH-01：既有領域與新設計對齊

**依賴：** ENG-01；讀取 AI Operating Heart 設計文件。
**產出：** 新增概念與既有 SA／SD 對照矩陣：OnboardingSession、SourceConnection、ContextAssertion、Evidence、WorkLease、Opportunity、CapabilityPackage、CostEvent、ValueEvent。明確標記新增、沿用、映射與不應新增的重複物件。
**驗收：** 每個概念有唯一資料 owner、tenant scope、API／事件、保留期限及測試案例；不覆蓋既有 Case、Complaint、Work、ExecutionTask、Approval。

## AOH-02：Guided Onboarding Engine

**依賴：** AOH-01、ENG-02、ENG-04。
**產出：** Playbook／step／branch／resume／completion evidence／activation grant 契約；第一個 accommodation.hosted-stay playbook，包含接單渠道、PMS、OTA 分工、客服、電話、入住旅程、供應商、日曆提醒、收款成本及自主權限。
**驗收：** 每步可暫停、恢復、跳過；每完成一段即可啟用已驗證能力；重複提問率可測量；不支援工具有 manual fallback；連接成功不等於寫入授權。

## AOH-03：Operating Heart 前端與 Work Lease

**依賴：** ENG-06、AOH-01、ENG-03。
**產出：** Activity timeline、Decision Queue、AI work progress、Opportunity cards、Work Composer、human takeover／return、原系統 deep links；不按客服／營運／財務職位切頁。
**驗收：** 單人經營者可完成主要工作；人工接手後 AI outbound lock 由後端執行層強制；交還前讀回正式狀態；前端狀態不得將 PENDING／UNKNOWN 顯示為完成。

## AOH-04：Context Resolver 與 Evidence Graph

**依賴：** ENG-02、AOH-01。
**產出：** ContextAssertion、source authority、validity、scope、conflict resolution、Evidence Graph 與 Memory governance。
**驗收：** 每個對外回答可追溯來源；即時價格／房況不由 RAG 提供；衝突資料並存且可升級；跨租戶檢索隔離；人工修正建立新版本。

## AOH-05：Tool Registry、Learning 與 Lifecycle

**依賴：** ENG-04、ENG-09、AOH-01。
**產出：** Tool Registry、能力 manifest、版本追蹤、schema diff、sandbox、contract/regression/security tests、shadow/canary、rollback。
**驗收：** 未驗證新版本不部署；權限不超出 manifest；外部工具改版可停用並回到人工路徑；工具成本與品質可按 tenant／capability 歸集。

## AOH-06：Agent Identity、Governance 與 Audit

**依賴：** ENG-03、ENG-02、AOH-01。
**產出：** per-agent identity、owner、least privilege、tool/data scopes、budget、kill switch、immutable audit、approval policy。
**驗收：** 每次工具呼叫均驗證 tenant、actor、scope、policy、lease、approval；停用 Agent 可撤銷憑證並停止 outbound actions；模型不能自行簽發授權。

## AOH-07：Opportunity Engine 與 Outcome Evaluation

**依賴：** ENG-11、AOH-04、AOH-05。
**產出：** 企業內部訊號、外部案例／技術更新來源、去重排序、Hypothesis／Evidence／Business Case、Outcome definition。
**驗收：** 建議具來源、期間、樣本、信心及反證；LLM 自評不構成成功；Outcome 由原系統、人工抽查及營運資料驗證；支援忽略與降低建議頻率。

## AOH-08：Capability P&L、FinOps 與 Pricing

**依賴：** ENG-12、AOH-07。
**產出：** model/tool/voice/browser/cloud/development/test/oversight/maintenance cost events；客戶 ROI 與平台 ROI；報價、entitlement、outcome pricing gate。
**驗收：** 釋放產能與現金節省分開；效益不重複；計費 outcome 有客觀定義與外部證據；新收費必須客戶明確同意；平台 bug fix 不重複收費。

## AOH-09：Capability Development 與 Product Evolution

**依賴：** AOH-05、AOH-06、AOH-08。
**產出：** sandbox code generation、Capability Package、tenant／industry／platform 分層、reuse proposal、IP／license review、發布審核。
**驗收：** 未核准程式不部署；跨租戶重用不含客戶資料／規則／機密；每項能力有版本、測試、維護 owner、成本與退役策略。

## AOH-10：民宿 Pilot 與跨租戶重用驗證

**依賴：** AOH-02～AOH-08 至少第一版。
**產出：** 一家真實民宿端到端 pilot；第二、第三家導入對照；實際成本、人工接手、ROI、工具更新及重用證據。
**驗收：** 第一家能成為日常營運心臟；第二家不複製第一家商業資料；導入與維護成本下降且不是隱藏人工服務；客戶與平台雙方經濟結果可核對。

## 任務完成紀錄

每項完成時記錄 PR／commit、真正執行的測試、受影響契約及未完成依賴。不要僅因檔名、接口或 mock 存在就關閉任務。本次 AOH 工作包是設計規劃，不表示工程已開始或完成。
