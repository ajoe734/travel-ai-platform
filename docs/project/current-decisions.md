# 目前產品與工程基線

更新：2026-12-15。此檔整理已找回文件、已確認產品原則及新增設計基準；不是對過去完成狀態的追認。

## 產品目的

平台代表商家承接接單與營運工作，使用商家現有工具完成詢問、查價查位、預訂接續、售後、服務內容維護及渠道發布。同一組經授權的知識與操作能力，可提供給自有旅客入口及合作渠道。商家不應為了每個正常步驟逐頁操作。

**新增的產品定位：** 以旅遊業為第一個垂直導入產業，先從民宿／小型住宿驗證；前端是經營者可逐步導入、每天可依賴的 AI Operating Heart，後端是跨產業可重用的 Self-Evolving Business Control Plane。完整設計見 [AI Operating Heart](../architecture/travel-ai-operating-heart/README.md)。

## 來源順序與用途

| 層級 | 文件 | 使用方式 |
|---|---|---|
| 原始需求 | 產品規劃 v1.0、執行角色 v1.1 | 保留產品目的、角色與業務需求 |
| 原始 SA | SA-v1.0 | 保留既有需求編號、Case、Complaint、ExecutionTask、API 與驗收語意 |
| 原始 UX | UX 2.0；UX 1.0 歸檔 | 理解既有互動；示範中的成功訊息不是實際交易證據 |
| 後續研究 | 11/20 重建版、11/21 工程交付報告 | 提供 Work、批准、連接器與耐久流程方向；報告聲稱寫過檔案不等於那些檔案已取得 |
| 既有 SD | docs/sd/ 與 docs/adr/ | 補齊命名、狀態、授權、外部結果及金額操作規則 |
| 既有原型 | UX 2.1 | 以 UX 2.0 為基底修正互動缺陷；仍是本機模擬 |
| **新增設計基準** | **docs/architecture/travel-ai-operating-heart/** | **旅遊業引導式導入、Operating Heart、通用自我演化後端、Evidence、Tool Lifecycle、Economics 與 Roadmap；待審查及實作驗收** |

既有 SA 主文的 API／事件表與後續 Work 摘要尚未形成一份已通過整合測試的新版完整機器契約。HerdR 不能各自挑一份直接產生互不相容的後端。

## 延續與新增的決策原則

1. **商家現有工具繼續負責原交易。** 平台負責工作與編排，不重建第二份彼此競爭的訂房、退款或渠道商品主檔。
2. **案件、工作、執行、交易分開。** SA 的 Case 不是客訴的同義詞；Work 表達可驗收責任，不能覆蓋原 Case 或訂單。
3. **知識與正式交易事實分開。** 私有商家資料須有來源、時效、用途與對外授權；正式售價、容量及交易狀態由指定主系統確認。
4. **模型規劃與執行權限分開。** 既有政策可覆蓋的工作自動執行，需要新決策才向對應人員提出清楚選項。
5. **正常流程由系統推進。** 商家看目前等待事項、需做的決定及已確認結果，毋須操作重試、查核等工程步驟。
6. **未知結果先查核。** 對外寫入不因逾時就重做，且各渠道維持自己的發布狀態。
7. **引導程序不可省略。** 第一次登入須一步步了解接單渠道、PMS／訂單位置、客服、電話、供應商、日曆提醒、金流及決策偏好；每完成一段就能啟用已驗證能力。
8. **不預設組織職位。** 單人經營者可能同時負責客服、營運、財務及採購；前端依事件、工作、決策及授權呈現，不要求角色切換。
9. **人工接手是正常路徑。** 由 execution layer 取得 Work Lease，抑制同一案件的 AI outbound action；交還前重新讀取正式來源。
10. **AI 主動發現，但不得製造噪音。** Opportunity 必須有來源、期間、樣本、信心、成本與不確定性；商業改動需經營者決定。
11. **客戶 ROI 與平台 Capability P&L 分開。** 釋放產能不等於現金節省；預測不等於實際 outcome。
12. **客製化可收費，但須事前報價與同意。** 原合約內維護及平台 bug fix 不重複收費；跨租戶重用需權利審查。
13. **工具更新需測試與回滾。** 最新不代表最好；工具更新不自動代表客戶需付費。
14. **架構完整設計，分段驗收。** 第一條流程完成不等於整個平台完成。
15. **不預設商業條件。** 範例金額、費率、退款門檻與 Credit 額度不構成正式政策。

## 新增設計文件

- [AI Operating Heart 設計總覽](../architecture/travel-ai-operating-heart/README.md)
- [引導式導入程序](../architecture/travel-ai-operating-heart/02-guided-onboarding.md)
- [營運前端與人工接手](../architecture/travel-ai-operating-heart/03-operating-experience.md)
- [執行與治理](../architecture/travel-ai-operating-heart/05-execution-and-human-control.md)
- [經濟與定價](../architecture/travel-ai-operating-heart/07-opportunity-economics-pricing.md)
- [Roadmap 與驗收](../architecture/travel-ai-operating-heart/10-roadmap-and-acceptance.md)

## 實作狀態聲明

本次提交新增的是完整設計文件，不是新後端、migration、正式第三方交易整合或生產部署。既有原始規格、SD、UX 及工程任務仍有效；新設計必須經 ADR／schema／API／測試對齊後逐步實作。歷史工程附件的取得狀態見 docs/provenance/README.md，不得從研究報告反推它們已存在。
