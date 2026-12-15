# 01｜產品範圍與系統分層

## 1. 產品定位

首個產品是旅遊業的 AI Operating Heart，先支援民宿／小型住宿，再擴展旅行社、旅遊商家及其他旅遊服務。它服務經營者及旅客，但不取代原有業務系統。

核心價值：
- 把不同渠道來的詢問、訂單、變更、服務需求及例外接起來。
- 讓 AI 依商家已確認的政策及授權完成日常工作。
- 只把真正需要經營者決定的問題呈現出來。
- 讓經營者能直接接手，不必重新找資料或重述背景。
- 透過實際工作資料提出可量化的營運改善。

## 2. 系統四層

### A. 旅客接觸層
入口包括商家網站／Widget、LINE、Email、OTA Messaging、電話／語音及人工接待。旅客不必知道背後有多少 Agent。跨渠道延續上下文的前提是有合法身份關聯及渠道允許；不能僅憑姓名相似合併旅客資料。

### B. 商家 Operating Heart
主要互動不是固定部門選單，而是：今天正在發生什麼、AI 已處理什麼、哪些工作正在等待外部系統或供應商、哪些事情需要經營者決定、經營者正在親自處理什麼、AI 發現哪些值得討論的改善機會，以及可隨時交代新工作。

### C. 旅遊垂直能力層
包含住宿預訂、房況與入住、旅客溝通、供應商協作、清潔／維修、早餐／接送、取消／改期／退款、旅遊詢價與服務組合等工作語境。只描述工作及工具能力，不建立取代 PMS／OTA 的商品、房態或交易主檔。

### D. 通用 Self-Evolving Business Control Plane
跨產業共用：Tenant & Identity、Enterprise Discovery / Context Resolver、Evidence Graph、Event Intake & Normalization、Durable Work Orchestration、Tool Registry & Tool Learning、Policy / Approval / Work Lease、Outcome Evaluation、Opportunity Engine、Capability Development & Registry、FinOps / Capability P&L、Pricing / Entitlement、Product Evolution & Reuse Governance、Observability / Audit / Recovery。

## 3. 明確不做

- 不開發新的 PMS、Channel Manager、OTA、POS、CRM、ERP 或支付主檔。
- 不強迫商家採用統一商品規格、房型 schema、供應商資料庫或訂單管理畫面。
- 不把 AI Agent 數量當成使用者需要管理的部門。Agent identity 是後端安全主體；前端以「AI 能做什麼」呈現。
- 不要求經營者自己設計 Prompt、RAG、Graph、Workflow 或 MCP。
- 不預設每家商家有員工分工；單人經營者可以同時負責客服、營運、財務及採購。
- 不假設每個渠道都支援相同讀寫能力；能力、授權、商家政策與渠道實際可用性必須分開。
- 不讓 LLM 自行承諾價格、房況、退款、付款、政策例外或法律責任。

## 4. 前端互動原則

首次使用有明確程序：第一屏啟動導入，而不是空白聊天框。引導順序涵蓋接單渠道、PMS／訂單位置、客服渠道、常見問題、入住旅程、供應商、日曆提醒、金流成本、經營規則及真實案例演練。

每完成一段即交付價值。接上 LINE 並測試成功後，可先啟用 AI 起草回覆；接上 PMS 後，可啟用訂單事件及入住提醒。不可要求所有整合完成才可使用。

進度可見：已了解、待連接、已連接、測試中、可試用、已啟用、需要重新授權。顯示下一個最有價值步驟及可稍後處理項目。

前端不暴露底層技術；說「我已找到你的 PMS，可以讀取訂單」，不說「RAG index、embedding、MCP tool schema 已完成」。

## 5. 三種操作表面

- 商家工作入口：導入、日常營運、決策、人工接手、改善討論。
- 旅客入口：詢問、報價、預訂、付款引導、售後與轉人工。
- 平台營運入口：租戶、連接器、Agent identity、工具版本、成本、品質、權利審核及產品演進。

三者共用後端能力，但不共用相同資訊架構或資料權限。

## 6. 旅遊業態擴展

共用的是理解企業、接事件、執行工作、核對結果、計算價值；垂直 Playbook 只提供該業態常見問題與導入問題。

民宿：房晚、入住、清潔、備品、早餐、接送。飯店：多房型、PMS、Channel Manager、前台／房務交接。旅行社：旅客需求、行程組合、供應商詢價、報價、成團、售後。體驗／票券：場次、名額、集合資訊、憑證、取消條件。交通：班次、座位、接送、異動及供應商確認。

不得將住宿房晚模型硬套到活動場次或交通座位；由原系統與 connector 提供該資源的正式能力。
