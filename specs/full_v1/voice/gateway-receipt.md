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

## 本候選驗證紀錄

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令與證據 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 斷線／alias 重查不得因新時間戳或新增只讀證據新增事件 | `gateway_receipt.py::_event_id`、`project_gateway_receipt`；`test_gateway_receipt.py::test_disconnect_reconciliation_reads_original_receipt_once_in_timeline` | 原寫法每次建立新的 `occurred_at`，`append_event` 的完整 envelope 比對不會命中重播，可能在同一 immutable event id 產生唯一鍵衝突；修正版在 append 前依 canonical `operation_ref` 查同一已投影事件，回傳 `DUPLICATE` 並維持一筆 timeline。 | `python3 -m compileall -q services/voice/gateway_receipt.py services/voice/service.py tests/full_v1/voice/test_gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py` exit 0；`python3 scripts/validate_repository.py` exit 0。 | 此 VM 的 `/usr/bin/python3` 未安裝 `pytest`、`psycopg`；正式 PG case 須由有 0015 schema 的 CI/hosted workflow 執行。 |
| Gateway receipt 不得投影到不同的 execution operation | `gateway_receipt.py::project_gateway_receipt` 比對 `task["operation"]` 與 `receipt["tool_name"]`；同名 DB case 的變異收據斷言 | 原寫法只比對 business key，錯誤 tool 可能被以 task 的 operation 寫入；修正版在任何 `append_event` 前拒絕 `gateway receipt operation binding`。 | 同上；專項 pytest 命令因缺套件未執行：`python3 -m pytest -q tests/full_v1/voice/test_gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py --tb=short -rs`。 | 合成 adapter 僅驗證 read-side scope；未連真實電話或供應商，不能宣稱真實供應商驗收。 |
