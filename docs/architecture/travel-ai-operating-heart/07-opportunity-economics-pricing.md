# 07｜主動機會發現、Value & Economics、FinOps 與 Pricing

> Full V1版本說明：目前完整範圍與狀態以[完整系統](12-first-release-complete-system.md)、[UI／UX](13-full-v1-uiux.md)及[驗收](14-full-v1-acceptance.md)為準。以下保留分題設計與示例；民宿不是業態限制，Capability產品化等延伸不是本版依賴，未驗證平台能力不代表已接通。

## 1. Opportunity Engine 的來源

企業內部：重複人工、訊息積壓、未完成工作、跨系統重複輸入、錯誤、成本與收入趨勢。旅客需求：重複詢問、未成交原因、未被滿足服務需求、售後摩擦。外部市場：公開同業案例、官方工具能力、旅遊趨勢與供應商新功能。技術生態：新模型、API、MCP、Computer Use、OSS 與 connector 更新。

所有觀察需符合 tenant 授權、資料用途與隱私政策。不可為發現機會而默默監控員工私人活動。

## 2. 從訊號到建議

Signal → Observation → Hypothesis → Evidence Check → Opportunity → Business Case → Owner Discussion → Approved Experiment → Outcome Review。

Observation 有期間、樣本、分母及來源；Hypothesis 列出反證與不確定性；Business Case 比較現況、替代方案、成本、價值、風險及回收期；Experiment 必須可停止、可比較。

避免通知噪音：去重、聚合、冷卻期、價值門檻、使用者偏好；允許商家標記不再建議某類內容。

## 3. 四類價值

Revenue：新增訂單、轉換、加購、回購。Profit：貢獻毛利、佣金、退款／錯誤損失、可實現現金成本節省。Operations：工時、等待、返工、處理量、異常率。Customer：首次回覆、解決率、重開率、滿意度、投訴。

效益分類必須分開：Cash saving、Capacity released、Incremental contribution margin、Avoided loss、Experience improvement。釋放產能不等於直接省薪資；同一效益不得重複計算。

## 4. 客戶 ROI

Customer Net Benefit = Verified Cash Savings + Incremental Contribution Margin + Avoided Loss - Incremental Operating Cost - Implementation Cost。

ROI = (Benefit - Total Cost) / Total Cost。

需要時用 cohort、分階段 rollout 或對照組提高歸因可信度。LLM 預測只標 forecast；實際結果必須來自來源系統與可重現計算。

## 5. Platform FinOps 與 Capability P&L

每個 Agent／Capability 記錄 model/token/voice、API/MCP/browser/code runtime、storage/compute/network、onboarding/development/test、human oversight/support/incident、maintenance/upgrade/security、revenue、outcome count、customer value、gross contribution、reuse、payback。

平台 ROI 與客戶 ROI 分開。模型產生程式碼的費用不代表完整交付成本。

## 6. 定價模式

可組合 Platform subscription、Usage-based、Outcome pricing、Customization fee、Maintenance／upgrade fee、Industry capability subscription／license，以及合約允許且可歸因的 value-based fee。

Outcome 定義不可等於「AI 發送訊息」；例如客服問題已解決需有明確完成條件、來源狀態、時間窗口、重開／退款排除條件及重複計費規則。

## 7. 報價閘門

Pricing Agent 可提出解決方案與替代方案、開發成本及維護成本、客戶效益與回收期、平台成本底線、風險與毛利、一次性／訂閱／用量／outcome 選項。

原合約內維護與平台 bug 修復不可重複收費。新收費必須明確報價及客戶同意。不得以 AI 自動生成新功能默認加價。價格、折扣、退款、效益分成及契約承諾依平台政策與授權人核准。

## 8. 數字示例（純假設）

假設民宿每月 400 件可計價客服 outcome，每件 NT$15，收入 NT$6,000。直接模型／語音／工具成本 NT$1,400，人工覆核 NT$600，維護分攤 NT$500，平台基礎設施分攤 NT$300，則 capability contribution = 6,000 - 2,800 = NT$3,200。這尚未扣除獲客、管理及稅務等成本。

客戶若每月減少 20 小時人工整理，其中 8 小時能減少加班或外包（現金節省），12 小時為釋放產能；兩者分開呈現，不把 20 小時全部當成現金節省。

以上數字僅展示計算方式，不是正式費率或 ROI 承諾。

