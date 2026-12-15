# 04｜Business Context、來源與 證據關聯

本章要求可追溯來源與關係，不限定RAG、圖資料庫或其他儲存技術；以[完整第一版](12-first-release-complete-system.md)的適用範圍規則為準。

## 1. 原則

Context 是 AI 對企業的可追溯理解，不是另一套 PMS／CRM／ERP。原始資料留在商家或供應商正式系統；平台只保存工作所需的引用、必要索引、摘要、關係與版本。

## 2. Context Assertion

每項理解保存 tenant_id、subject_ref、predicate、value、source_ref、source_type、observed_at、valid_from、valid_to、scope、confidence、verification_state、version、supersedes_ref、sensitivity、allowed_purposes。

source_type 可為 official_api、merchant_document、website、human_confirmed、inferred。同一事實可同時保留多個來源版本。例如官網早餐時間與 OTA 早餐政策不同，不可只保留最新一筆；應記錄各自適用渠道及有效期間，必要時詢問經營者。

## 3. 資料分類

1. Source data：原系統資料或商家提供文件。
2. Context assertions：抽取的事實、差異、關係與政策。
3. Operational state：Work、Execution、Approval、Lease、外部參照與查核結果。
4. Evidence：支持判斷與成果的不可變紀錄。
5. Capability assets：connector、script、skill、workflow、prompt/config、test fixture 及版本。
6. Economics events：模型／工具成本、人工監督時間、收費與價值事件。

## 4. Retrieval policy

FAQ、政策、SOP 使用全文／語意／混合搜尋並回傳來源與適用範圍。即時房價、可售房況、訂單狀態、付款、退款向指定正式來源查詢，不以 RAG 或 Memory 代替。客戶／訂單／供應商關係需要時用關係索引，不為技術而建立全域 schema。經營偏好只有 owner-confirmed 或有明確來源內容可成為執行政策。衝突資料保留多個 assertion，根據 source authority、scope、validity 與 timestamp 判斷；無法判斷則升級給人。

## 5. 證據關聯

核心鏈：Observation → Hypothesis → Decision → Action → Outcome → EconomicImpact → Learning。

- Observation：可觀察事件或統計，不直接等於問題。
- Hypothesis：LLM 提出的解釋，標示證據與反證。
- Decision：經營者或政策引擎採取的決策。
- Action：具體工具呼叫、寫入或人工操作。
- Outcome：由原系統／外部回應／人工驗收確認的結果。
- EconomicImpact：經基準線、計算方法及歸因後的效益。
- Learning：只保存可重用模式，不把租戶機密轉為共用資料。

每個節點有 tenant、時間、來源、版本、actor／agent、confidence、前置節點、policy version、tool version、context snapshot 與可重現的 query／calculation reference。

## 6. Memory governance

記憶分層：Session context、Operational memory、Business memory、Capability memory、Evaluation memory。

Memory 不得覆蓋正式來源。每個 memory 有 owner、來源、有效期、敏感度、用途及刪除／修正策略。商家修正政策時建立新版本並標記舊版本失效，不靜默改寫歷史決策。

## 7. 來源權威層級

一般預設（依資料類型調整）：當下正式交易系統讀回值、已授權官方渠道 API 回應、經營者明確確認政策／例外、有效正式商家文件、商家網站／公開頁面、歷史訊息推論、模型推測。

商家可確認「官網客人有不同方案」，但不能用人工偏好覆蓋 OTA 正式訂單狀態。

