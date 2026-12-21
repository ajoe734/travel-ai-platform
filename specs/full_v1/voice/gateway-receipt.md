# Voice gateway receipt projection v1

本卡 `FV1-VOICE-GATEWAY-DEV-2` 接在 `thread-binding.md` 已建立的可信
`VoiceService.create_thread_bound_session` 後；不變更原 `FV1-VOICE-GATEWAY`
的 SIP、媒體、插話、轉接或外部驗收責任。

`VoiceService.project_gateway_receipt` 只接受伺服器解析的
`TrustedGatewayReceiptBinding`。它在同一 tenant transaction：

1. 以 Thread lock 驗證本地 VOICE `channel_session` 的 Thread、Conversation、
   account、Case、voice session 與不可變 `provider_ref`（即原 gateway session）；並確認
   當前 AI reply lease 的 epoch。
2. 從既有 `execution_task.request_snapshot.voice_gateway_receipt_binding` 讀取原操作的
   gateway session、principal grant 與 owner epoch。重連請求的 binding 必須逐字相同，
   因此不能用同 Thread/Case 的本地 session B 搭配 gateway A，或用新 epoch 讀舊操作。
   `execution_task.owner_revision` 則獨立比對 local VoiceSession 與 Case 的 owner revision。
3. 以原 gateway session、Thread、Case、principal grant 呼叫正式
   `VoiceGatewayBoundary.get_operation_receipt`。此路徑只讀收據，沒有 executor、
   dispatch 或重試。
4. 驗證既有 `execution_task` 的 Work/Case、operation、business key 與 request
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

本輪為 reviewer 對 `c338d54a8feb1defff2e9c34312ddd43a4a8293e` 的退修；下表不以舊候選
的靜態檢查取代新版證據。合成 reader 的範圍僅為 read-side contract，不模擬或取代
正式 PostgreSQL repository、gateway dispatch 或真實供應商。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令與證據 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 斷線／alias 重查不得因新時間戳或新增只讀證據新增事件 | `gateway_receipt.py::_event_id`、`project_gateway_receipt`；`test_gateway_receipt.py::test_disconnect_reconciliation_reads_original_receipt_once_in_timeline` | 原寫法每次建立新的 `occurred_at`，`append_event` 的完整 envelope 比對不會命中重播，可能在同一 immutable event id 產生唯一鍵衝突；修正版在 append 前依 canonical `operation_ref` 查同一已投影事件，回傳 `DUPLICATE` 並維持一筆 timeline。 | `python3 -m compileall -q services/voice/gateway_receipt.py services/voice/service.py tests/full_v1/voice/test_gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py` exit 0；`python3 scripts/validate_repository.py` exit 0。 | 此 VM 的 `/usr/bin/python3` 未安裝 `pytest`、`psycopg`；正式 PG case 須由有 0015 schema 的 CI/hosted workflow 執行。 |
| Gateway receipt 不得投影到不同的 execution operation | `gateway_receipt.py::project_gateway_receipt` 比對 `task["operation"]` 與 `receipt["tool_name"]`；同名 DB case 的變異收據斷言 | 原寫法只比對 business key，錯誤 tool 可能被以 task 的 operation 寫入；修正版在任何 `append_event` 前拒絕 `gateway receipt operation binding`。 | 同上；專項 pytest 命令因缺套件未執行：`python3 -m pytest -q tests/full_v1/voice/test_gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py --tb=short -rs`。 | 合成 adapter 僅驗證 read-side scope；未連真實電話或供應商，不能宣稱真實供應商驗收。 |
| F1：首次 `TOOL_RECEIPT` 的 SYSTEM actor 非 UUID | 舊候選 `gateway_receipt.py:184` 寫入 `actor_id="voice-gateway"`；`conversation_repository.append_event` → `shared.validation.validate` → `conversation-event.schema.json` ActorRef → `identifiers.schema.json#Id`。新版 `VOICE_GATEWAY_SYSTEM_ACTOR_ID` 為固定 UUID5。 | 舊值對 Id 的 UUID pattern 不成立，append 前 schema validation 拒絕；新版 event 使用可信 service principal UUID，DB case 同時讀回 event actor 與 outbox 路徑。 | `python3 -m py_compile services/voice/gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py` exit 0；hosted PG 專項待執行。 | 本機缺 psycopg/pytest，不能宣稱 append/outbox 已實跑。 |
| F2：本地 B 可搭 gateway A、grant/epoch 可替換；epoch 被誤當 task owner revision | 舊候選只驗 local session/current lease，再直接採 caller 的 gateway/grant；新版 `_validate_binding` 核 local `provider_ref`，`_operation_binding` 只讀 immutable task snapshot，並以 task `owner_revision` 比對 VoiceSession/Case。event 分別取 `owner_epoch` 與 task `owner_revision`。 | 舊候選可在相同 Thread/Case 輸入 B+A 或新 lease epoch 而到達 gateway 查核；新版在任何 gateway read 或 `append_event` 前拒絕 session/grant/epoch/task authority，Case/Voice owner revision 不一致亦拒絕。 | `tests/db/full_v1_voice/test_gateway_receipt.py` 建立 snapshot authority；新增拒絕組合需 hosted PG 執行。 | 現有 gateway public receipt API 不回傳 dispatch epoch；本卡以 immutable local ExecutionTask snapshot 保存並核對原 dispatch binding，未改共用 boundary 契約。 |
| F3：斷線查核測試污染原 receipt 且錯計 calls；未知結果語意 | 舊 DB test 先將同一 reader 改為 `SUCCEEDED`、再改 `refund.create` 而未復原，合計四次 query 卻斷言兩次；新版將錯 tool reader 隔離，正式 result wire value 採 `unknown`。 | 舊測試 reconnect 的 receipt 已變為錯 tool，無法驗原 UNKNOWN；新版原 reader 只回 `unknown`，錯 tool 為獨立 reader，reconnect 讀回原 receipt，明確斷言 3 次原 reader read、單一 event、原 key，且沒有 executor。 | `python3 -m py_compile tests/db/full_v1_voice/test_gateway_receipt.py` exit 0；hosted PG/合成 boundary dispatch 仍待執行。 | 現有 DB test 的 `ReadOnlyGateway` 仍非 `VoiceGatewayBoundary`；需要可用 hosted PG 與既有 gateway admission/dispatch fixture 才能以正式 boundary 補驗，未將 stub 當 acceptance。 |
