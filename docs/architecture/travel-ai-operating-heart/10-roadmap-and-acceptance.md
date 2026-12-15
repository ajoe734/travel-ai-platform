# 10｜分階段實作、驗收與停止條件

## 1. 實作原則

先證明一間民宿能逐步導入、日常可靠運作、人工可接手、AI 能提出一項有證據的改善；再證明第二家可重用。第一版不實作完整自我產品化工廠。

## 2. Phase 0｜既有規格對齊

1. 對照原 SA FR／UC／AT 與現有 SD，標示保留、補充、衝突、待決。
2. 對照既有 Work／Case／Execution／Approval schema，避免建立第二套相同物件。
3. 將 ContextAssertion、ToolCapability、WorkLease、Outcome、CostEvent 映射到現有 DB／API。
4. 建立 decision log，標示未決商業政策。
5. 選定願意參與的民宿 pilot，取得 sandbox／測試帳號與資料使用同意。

驗收：每個新增概念有唯一 owner、資料歸屬、API／事件映射及測試計畫；不允許規格衝突留給工程師自行猜。

## 3. Phase 1｜民宿 Guided Onboarding + read-only Operating Heart

交付導入 playbook engine、接單渠道盤點、一個 PMS connector（sandbox/read-only）、一個訊息渠道 connector（draft）、Email 或 Calendar 至少一種、FAQ／政策匯入、提醒偏好、Operating Heart activity feed、來源／狀態／最後同步時間。

驗收：商家能不靠工程師完成主要步驟或清楚知道阻礙；每個步驟可暫停、恢復、跳過；已接入能力可獨立啟用；AI 不把推測當正式政策；第一個訂單與 FAQ 可追溯來源。

## 4. Phase 2｜有限自動化與 Human Takeover

交付低風險 FAQ draft → limited auto-reply、入住前提醒、清潔／供應商提醒、Work Lease、人工接手／交還／原系統 deep link、inbox/outbox、dedupe、reconciliation、tool health 與 fallback、audit trail。

驗收：人工接手後 AI 不重複發送；外部 write 後讀回原系統驗證；timeout 不重複建立訂單／退款；工具失效可回原系統；只有需要決策的例外才打擾經營者。

## 5. Phase 3｜Evidence、Opportunity 與 Economics v0

交付 Observation/Hypothesis/Decision/Action/Outcome、客服重複問題與人工工作模式分析、baseline 工時／錯誤／案件量、模型與工具成本歸集、Opportunity cards、一項經營者核准的小實驗、客戶 ROI 與平台 Capability P&L 雛形。

驗收：建議有期間、樣本、來源、信心及未知事項；預測與實際分開；釋放產能與現金節省分開；效益不重複計算。

## 6. Phase 4｜客製化開發與工具演進

交付 Capability package、Sandbox code generation、自動測試與安全掃描、客製化報價與明確接受、Tool version monitoring、更新 diff、shadow test、canary、rollback、capability cost/outcome tracking。

驗收：未核准程式不部署；新工具權限不超出核准 manifest；工具更新失敗可回復；客戶知道開發、維護、用量及授權範圍；bug fix 與新需求收費邊界清楚。

## 7. Phase 5｜第二、第三家民宿重用驗證

交付 accommodation playbook v2、connector／capability reusable packages、tenant-specific policy isolation、reuse/IP review、onboarding cost comparison。

驗收：第二家不複製第一家資料或規則；共用能力只重用通用程式與獲准模式；新增導入成本下降且沒有隱藏人工支援；不同租戶憑證及權限隔離；第三家仍維持品質與維護毛利。

## 8. Phase 6｜擴展旅遊業其他型態

依序驗證旅行社、體驗／票券、交通及較大型住宿業者。每個新業態先做 workflow discovery 與 tool mapping；只有重複出現的差異才進 playbook 或 reusable capability。

## 9. KPI 與驗收門檻（pilot 假說）

| KPI | 定義 | 初始目標假說 |
|---|---|---|
| Time to first value | 首次登入到一項已驗證自動化 | 1 個工作日內 |
| Onboarding completion | 核心接單／客服／提醒步驟完成率 | pilot 80% 以上 |
| Verified automation rate | 有 source-of-truth evidence 的完成工作比例 | 逐週提升 |
| Duplicate side-effect rate | 重複回覆／交易 | 0 容忍 |
| Human takeover correctness | 接手後 AI outbound lock 正確率 | 測試案例 100% |
| Outcome evidence coverage | outcome 有外部證據的比例 | 計費 outcome 100% |
| Owner interruption | 每日非必要通知數 | 逐週下降 |
| Opportunity adoption | 有證據建議被採納比例 | 實際追蹤 |
| Customer ROI | 可驗證淨效益 | pilot 期間正值才擴張 |
| Capability contribution | capability revenue - attributable costs | 每個付費能力追蹤 |
| Reuse ratio | 第二家可重用的已驗證能力比例 | 比較基準 |

## 10. 停止／縮小條件

無法確認 source of truth：不啟用寫入。事件漏失／重複造成交易錯誤：停用相關自動化，先修復 inbox/reconciliation。人工接手仍會被 AI 覆寫：禁止上線對外回覆。Opportunity 建議大多無證據或造成通知疲勞：降低頻率，改成觀察模式。客戶 ROI 長期不正：重新評估價值主張或停止該 capability。第二家重用仍需大量客製維護：不要宣稱已形成 SaaS 規模經濟。工具更新無法安全回滾：維持舊版或人工操作，不強制升級。

## 11. 工程交付要求

每個 task/PR 必須對應本文件章節及既有 FR／UC／SD；提供 schema/API/event 差異、可重跑測試與證據；區分 mock、sandbox、production；說明未接通外部能力；更新 ADR／current decisions／backlog；不宣稱文件存在即代表功能完成。
