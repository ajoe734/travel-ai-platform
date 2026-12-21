# Voice gateway receipt projection v1

本卡 `FV1-VOICE-GATEWAY-DEV-2` 接在 `thread-binding.md` 已建立的可信
`VoiceService.create_thread_bound_session` 後；不變更原 `FV1-VOICE-GATEWAY`
的 SIP、媒體、插話、轉接或外部驗收責任。

`VoiceService.project_gateway_receipt` 只接受伺服器解析的
`TrustedGatewayReceiptBinding`。它在同一 tenant transaction：

1. 以 Thread lock 驗證本地 VOICE `channel_session` 的 Thread、Conversation、
   account、Case 與 voice session；並確認當前 AI reply lease 的 epoch。
2. 以原 gateway session、Thread、Case、principal grant 呼叫正式
   `VoiceGatewayBoundary.get_operation_receipt`。此路徑只讀收據，沒有 executor、
   dispatch 或重試。
3. 驗證既有 `execution_task` 的 Work/Case、operation、business key 與 request
   hash，再以既有 `conversation_repository.append_event` 寫入唯一的
   `TOOL_RECEIPT`。收據資料只保存雜湊（`METADATA_ONLY`），不把 gateway payload
   當正式供應商成功事實。

事件身分以 gateway 回傳的 canonical `operation_ref`、Thread 與 task 決定，不受重連
查詢 alias、後續只讀證據或本地時間戳影響；已有該事件時直接回傳 `DUPLICATE`。這避免
同一原操作的第二次查核撞到不可變事件主鍵，也不會把別的工具名稱投影到同一 task。
相同 receipt 的斷線查核會維持單一事件並回傳 `DUPLICATE`；
不建立新 task、Case、Work 或外部交易。`UNKNOWN` 仍回傳為 `receipt_outcome`，表示
待查核，不轉為失敗或重送。

## 驗證限制

合成 gateway adapter 可驗證 boundary scope 與不派送；PostgreSQL 測試必須使用 0015
的正式 repository/schema。真實電話或供應商收據尚未接通，不能以合成結果宣稱完成。
