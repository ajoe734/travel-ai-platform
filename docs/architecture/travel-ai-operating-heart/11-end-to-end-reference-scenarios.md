# 11｜端到端參考案例

> Full V1版本說明：目前完整範圍與狀態以[完整系統](12-first-release-complete-system.md)、[UI／UX](13-full-v1-uiux.md)及[驗收](14-full-v1-acceptance.md)為準。以下保留分題設計與示例；民宿不是業態限制，Capability產品化等延伸不是本版依賴，未驗證平台能力不代表已接通。

## A. 單人民宿：新訂單到入住服務

前提：經營者已完成一個 PMS read connection、Booking.com 由 PMS Channel Manager 同步、LINE draft mode、Email、Google Calendar。這是案例假設；正式能力須依帳號及供應商實際授權確認。

1. Booking.com 新訂單事件到達。
2. Event Intake 驗證來源、去重並建立 correlation。
3. 系統重新讀 PMS reservation，確認訂單狀態。
4. Context Resolver 取得入住日期、房型、已確認政策及旅客溝通偏好。
5. 建立 Work：入住前資訊與準備。
6. AI 產生旅客訊息草稿；若商家已授權此類模板自動發送，則由工具執行。
7. 建立房務／清潔提醒到經營者指定工具。
8. 重新讀取 PMS／訊息 provider 狀態。
9. 寫入 outcome 與成本。
10. Operating Heart 顯示已完成項目，不要求經營者逐項按鈕操作。

## B. 需要經營者決定：取消與退款例外

旅客提出取消並要求免收費。AI 讀取訂單、來源渠道政策、取消期限、付款狀態；計算可能退款額但標示 estimate。若超出商家授權或渠道必須回原平台處理，建立 DecisionRequest。Decision Card 顯示政策、金額、旅客理由、AI 建議及原系統入口。經營者確認後，Approval 綁定 payload hash 與 policy version。若工具支援才執行退款；否則 deep link 原系統。重新查付款／OTA／PMS 狀態。只有正式結果可標 VERIFIED；未知狀態保留 UNKNOWN。

## C. AI 主動發現：提前入住可能成為新服務

觀察一段期間內提前入住詢問量；讀取房務完成時間及過往是否能滿足（若資料可取得）；將觀察與推論分開，缺少清潔成本時標 unknown；建立 Opportunity；提出不同方案、可能價格區間及所需條件，不直接改價；經營者決定小規模試驗；若需要新工具或收費選項，先產生 Business Case 與報價；核准後執行；追蹤採用率、房務成本、額外貢獻毛利、客訴與取消；判斷是否有效。

## D. 工具更新：PMS API 新版本

Tool Lifecycle 發現官方 API 版本變更；產生 schema diff 及受影響 capability 清單；Sandbox 測試讀取 reservation、availability、guest；比較舊版與新版結果；Shadow mode 觀察，不寫入正式資料；通過後依 rollout policy 部署；監控錯誤與延遲，異常即 rollback；更新 tool version 與 來源與證據關聯。

## E. 第二家民宿：重用而非複製

第二家完成自己的 onboarding；發現其 PMS 不同，但都需要入住前通知與房務提醒；重用住宿業 capability contract 及測試套件；替換 connector adapter 與租戶政策；不複製第一家 FAQ、房價、供應商、客戶資料或商業規則；比較導入工時、測試量、維護成本及結果品質；若第三家也可重用，提出 industry capability productization proposal。

## F. 旅行社擴展示例

導入時問客戶從哪裡來、如何詢價、使用哪些 OTA／供應商／CRM；讀取既有行程文件、供應商報價與渠道訊息；Context 只保存產品與供應商引用、版本及差異，不重建旅行社商品主檔；旅客提出需求後，AI 整理需求、查詢正式供應資料並建立報價工作；需要供應商確認時自動詢問，特殊成本／毛利或行程承諾交給經營者；既有授權內的查詢、報價與預訂按條件接續；只有超出政策的成本、毛利或行程承諾取得新的核准後才執行；以供應商正式回覆及訂單狀態驗證結果；從重複詢價流程發現可重用的供應商詢價 capability。

## G. 端到端驗收共通條件

每個案例都記錄 source event、correlation ID、context snapshot 與 source refs、agent identity、tool version、policy version、Work／ExecutionTask／Attempt、approval／lease、外部操作前後狀態、verified outcome、cost events 與人工監督時間、customer value／platform contribution、失敗及人工接手路徑。

任何缺少外部完成證據的案例，只能標示模擬、待查或未知，不得列為成功案例。

