# 05｜事件、工作執行、人機接手與容錯

完整產品要求以[第一版完整系統](12-first-release-complete-system.md)為準。下列後端狀態是設計對照，正式契約須與既有SD一致；不能只換前端標籤代表執行完成。

## 1. 事件驅動流程

外部 webhook、API polling、Email、訊息、電話摘要、日曆及人工輸入進入 Event Intake：
1. 驗證來源簽章／憑證及 tenant。
2. 建立 inbox record 與 idempotency key。
3. 正規化事件 envelope。
4. 去重、排序及關聯外部 reference。
5. 讀取最新正式狀態（event 只作觸發，不盲信 payload）。
6. Context Resolver 組成有 scope 的 context bundle。
7. Policy Engine 判斷允許、需批准或禁止。
8. Durable Orchestrator 建立／延續 Work。
9. Tool Adapter 執行。
10. 讀回 source of truth，驗證預期結果。
11. 寫入 Evidence、Cost Event、Outcome。
12. 更新 Operating Heart 與必要通知。

## 2. 與既有領域相容

沿用既有 SD：Conversation 是溝通串；Case 是接單／營運案件；Complaint 是客訴；Work 是可驗收業務責任；ExecutionTask 是 Work 內受控操作；ExecutionAttempt 是一次實際嘗試；Approval／DecisionRequest 是對特定版本操作內容的核准；Order／Booking／Payment／Refund 是正式業務交易引用與狀態，不可混為 Work 狀態。

一個事件可產生多個 Work；一個 Work 可含多個 ExecutionTask；重試增加 Attempt，不產生重複交易。

## 3. Work 狀態

RECEIVED → TRIAGED → READY → RUNNING → WAITING_EXTERNAL / WAITING_HUMAN → VERIFYING → COMPLETED。
其他狀態：BLOCKED、FAILED、CANCELLED、UNKNOWN。每次轉移需 actor、reason、timestamp、policy version 與 evidence reference。

PENDING 是外部已知處理中；UNKNOWN 是送出後結果無法確認。UNKNOWN 必須先 reconciliation，不得直接重送不可逆動作。

## 4. Work Lease

每個對外案件或有副作用工作具有 lease_owner_type（AI／HUMAN／EXTERNAL）、lease_owner_id、lease_version、scope、acquired_at、expires_at、last_verified_source_state、handoff_reason。

接手：原子取得 human lease 並增加版本；execution layer 對該 scope 暫停 AI outbound actions；未送出的動作取消，已送出的標 pending／unknown 並查核；呈現摘要、來源、政策、已做／未做及原系統 deep link；AI 可 read-only 觀察，但不得競爭性回覆。

交還：經營者明確交還；系統讀回 OTA／PMS／訊息來源；比較人工操作前後狀態；更新 evidence 與 lease；AI 只接續未完成步驟，不重做既有副作用。

## 5. 執行風險分級

| 等級 | 例子 | 預設 |
|---|---|---|
| R0 Read-only | 查詢房況、讀 FAQ | 授權後自動 |
| R1 Reversible low-impact | 建立內部提醒、草稿 | policy 允許可自動 |
| R2 External communication | 回覆一般 FAQ、通知供應商 | 依已驗證能力與有效渠道政策自動；新能力在測試環境驗證 |
| R3 Business commitment | 改期、改價、特殊折扣、確認服務承諾 | 明確政策授權或逐次核准 |
| R4 Financial/irreversible | 退款、付款、免收費、不可逆取消 | 有效政策、必要旅客同意、金額條件與操作權限符合時自動執行並查核；新決策或超範圍才核准 |
| R5 Legal/safety/security | 安全事件、個資爭議、法律威脅、帳號安全 | 立即人工接手，AI 僅整理資料與安全指引 |

風險同時看金額、可逆性、旅客影響、政策確定度、資料完整性、工具可靠度與時間壓力。

## 6. 外部副作用不變條件

每個 write action 有穩定 business_operation_key。相同 key + 相同 payload 可查核／冪等；相同 key + 不同 payload 必須拒絕。Approval 綁定 payload hash、resource、amount、policy version、actor、expiry。執行前重新檢查 tenant、credential、scope、policy、lease、approval。外部接受不等於業務完成。逾時不代表失敗；先 query/reconcile。部分成功逐步記錄。不支援操作直接提供原系統 deep link。

## 7. 失效與降級

| 故障 | 系統處理 |
|---|---|
| PMS API timeout | 暫停寫入，顯示房況未確認 |
| Token revoked | 停用受影響能力，要求重新授權 |
| Webhook 重複／遺失 | inbox dedupe、定期 reconciliation |
| OTA 只能在 Extranet 處理 | 顯示原因與 deep link，人工完成後讀回 |
| Browser UI 改版 | 停止自動點擊，轉人工 |
| Agent timeout | Durable workflow 保存 checkpoint，安全重試 read-only |
| 通知服務失敗 | 工作結果與通知狀態分離，改用核准 fallback |
| 人工接手中 | 對外 action lock，不與人競爭 |
| 結果未知 | 標 UNKNOWN、查核、必要時人工確認 |

Operating Heart 不得成為單點故障：原 PMS／OTA 仍可直接使用；每項外部操作提供 deep link；保存 inbox/outbox、關聯 ID、事件版本、重試／查核狀態與證據；工具失效不影響其他已連接能力。

