# 08｜Capability Development 與 Product Evolution

> 版本說明：本章保留先前提出的能力開發與產品化構想，尚未被確認為本案需求。跨產業重用、客製程式工廠與IP再銷售不作為第一版功能或工程依賴；目前範圍以[完整第一版](12-first-release-complete-system.md)為準。

## 1. Capability 是可管理的產品資產

Capability Package 包含 capability_id、tenant_id／scope、owner、problem statement、business case、approved quote、tool dependencies、connector／script／skill／workflow／UI assets、source provenance、license、IP classification、version、test suite、deployment config、permission manifest、budget、data scopes、outcome definition、evaluation results、maintenance owner、support policy 與 retirement plan。

## 2. 三層資產

Tenant-specific：只服務單一商家，包含私有規則、客製報表、特殊整合、專屬工作方式；預設不跨租戶重用。

Industry reusable：例如住宿業共用的入住前通知、房務派工、訂單差異核對模式；必須抽象化，不含某客戶資料或專屬政策。

Platform-wide：文件理解、tool lifecycle、work lease、approval、evidence、FinOps 等跨產業共用能力。

## 3. 開發程序

1. 先確認現成工具是否足夠。
2. 建立 Business Case：問題證據、替代方案、成本、效益、風險。
3. 定義最小 Capability Contract：input、output、side effects、permissions、completion criteria。
4. 客戶確認報價、交付範圍、IP 與授權。
5. LLM 在 sandbox 產生 connector／script／skill／workflow／mini-app。
6. 執行 unit、contract、integration、security、regression、cost tests。
7. 產生可檢視 diff、dependencies、test evidence。
8. 客戶驗收；按風險部署 canary。
9. 監控 outcome、成本、錯誤及維護負擔。
10. 決定持續維護、升級、抽象化重用或退役。

## 4. 產品化審查

AI 可主動提出 reuse proposal，必須回答：有多少客戶有相似需求及證據；共同部分與差異部分；客戶是否授權重用程式／抽象模式；是否涉及客戶機密、個資、第三方 license；抽象後是否仍含原客戶可識別資訊；維護成本、測試矩陣及市場願付價格；既有共用產品是否已可解決；是否值得產品化。

任何跨租戶發布都需權利審查、隔離測試及平台產品核准。不得將原始 prompt、資料、價格表、供應商條件或客戶程式直接複製給其他商家。

## 5. 生命週期

PROPOSED → BUSINESS_CASED → QUOTED → APPROVED → BUILDING → TESTING → ACCEPTED → DEPLOYED → MONITORED。分支：REJECTED、PAUSED、DEGRADED、UPDATE_REQUIRED、RETIRED。

Industry／Platform promotion 額外走 REUSE_REVIEW → IP_REVIEW → SECURITY_REVIEW → PRODUCT_APPROVAL → PUBLISHED。

## 6. 版本更新

版本固定依賴及 connector contract；API／UI 更新先跑 diff 與 regression；新版先 shadow/canary；不通過回復舊版；客戶專屬差異以 config／adapter 層隔離；維護成本高於客戶價值時提出重新報價、替代方案或退役。

