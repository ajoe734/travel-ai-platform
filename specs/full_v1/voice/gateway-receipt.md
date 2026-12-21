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

本輪接續 reviewer 對 `a96ee111eeaa1ef242065bc80d36c90f0a7ce25f` 的 F3 退修；
其相對於 `5f63e359abdbf5b6489ff4ff27cfb3d2a6552719` 已修正本地 B 的 immutable
`external_ref` 與錯 tool/key 的拒絕時序。F1 的固定 SYSTEM UUID、F4 的 canonical task
UUID event identity，以及 boundary disconnect/reconnect 的小寫 `unknown` readback 維持。
本版只補強該 PostgreSQL regression：重連後在第二條 app-role connection 實際讀回唯一
`conversation_event` 的 id、envelope task 與 business key，逐值比對第一次投影與
`DUPLICATE` 回傳；不變更共用 gateway。下表不以舊候選的靜態檢查取代新版證據。合成
executor 的範圍僅為 boundary dispatch/read-side contract，不模擬或取代正式 PostgreSQL
repository 或真實供應商。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令與證據 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| F3：斷線後查核原 receipt 不重派，UNKNOWN 保留待查 | `tests/db/full_v1_voice/test_gateway_receipt.py::admitted_gateway`、`test_disconnect_reconciliation_reads_original_receipt_once_in_timeline`；正式 `VoiceGatewayBoundary.disconnect_session`／`reconnect_session`／`get_operation_receipt` | `8931bf7` 的 executor 回傳空 `evidence_refs`，卻索引 `[0]`，所以首次投影前 `IndexError`。`a96ee11` 雖以正式 alias 進行新 app-role connection 重查，但僅計數及在第一條連線讀 envelope，不能證明 `DUPLICATE` 指向原 event/task/key。本版在第二條 connection 讀已提交唯一 event 的 id、envelope task/key，要求它們等於第一次 `CREATED` 的 event id、原 tenant/task/key，並要求第二次 `DUPLICATE` 回傳相同 event id/key。派送一次後斷線再重連（generation 2），alias 重查原 operation；維持單一 timeline/outbox、`unknown` 與原 generation 1。 | `python3 -m compileall -q services/voice/gateway_receipt.py services/voice/service.py tests/full_v1/voice/test_gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py` exit 0；指定 pytest 待 hosted PG。 | 本 VM 缺 `psycopg`/`pytest`；本版仍不可宣稱 PG、CI 或真實供應商通過。 |
| F4：等價 UUID task alias 的重查不可新增 TOOL_RECEIPT | `gateway_receipt.py::project_gateway_receipt`；`task_id=str(task["id"])`；DB reconnect 以 `task_id.upper()` 重查 | `a3a2174` 用未正規化的 caller `task_id` 算 UUID5 event id；相同 UUID 的大小寫文字會得到不同 id，第二次可繞過 existing 檢查。新版一律採 `execution_repository.get_execution_task` 回傳的 canonical UUID 再算 event id；DB 回歸以大寫 alias 重查仍要求 `DUPLICATE` 與一筆 event。 | 同上；`git diff --check` exit 0。 | UUID alias 的正式 DB assertion 待 hosted PG；單元檔也明列 UUID canonical identity，但本機因缺 psycopg 無法 import service/repository 執行。 |
| Gateway receipt 不得投影到不同的 execution operation | `gateway_receipt.py::project_gateway_receipt` 比對 `task["operation"]` 與 `receipt["tool_name"]`；同名 DB case 的變異收據斷言 | 原寫法只比對 business key，錯誤 tool 可能被以 task 的 operation 寫入；修正版在任何 `append_event` 前拒絕 `gateway receipt operation binding`。 | 同上；專項 pytest 命令因缺套件未執行：`python3 -m pytest -q tests/full_v1/voice/test_gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py --tb=short -rs`。 | 合成 adapter 僅驗證 read-side scope；未連真實電話或供應商，不能宣稱真實供應商驗收。 |
| F1：首次 `TOOL_RECEIPT` 的 SYSTEM actor 非 UUID | 舊候選 `gateway_receipt.py:184` 寫入 `actor_id="voice-gateway"`；`conversation_repository.append_event` → `shared.validation.validate` → `conversation-event.schema.json` ActorRef → `identifiers.schema.json#Id`。新版 `VOICE_GATEWAY_SYSTEM_ACTOR_ID` 為固定 UUID5。 | 舊值對 Id 的 UUID pattern 不成立，append 前 schema validation 拒絕；新版 event 使用可信 service principal UUID，DB case 同時讀回 event actor 與 outbox 路徑。 | `python3 -m py_compile services/voice/gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py` exit 0；hosted PG 專項待執行。 | 本機缺 psycopg/pytest，不能宣稱 append/outbox 已實跑。 |
| F2：本地 B 可搭 gateway A、grant/epoch 可替換；epoch 被誤當 task owner revision | 舊候選只驗 local session/current lease，再直接採 caller 的 gateway/grant；新版 `_validate_binding` 核 local `provider_ref`，`_operation_binding` 只讀 immutable task snapshot，並以 task `owner_revision` 比對 VoiceSession/Case。event 分別取 `owner_epoch` 與 task `owner_revision`。 | 舊候選可在相同 Thread/Case 輸入 B+A 或新 lease epoch 而到達 gateway 查核；新版在任何 gateway read 或 `append_event` 前拒絕 session/grant/epoch/task authority，Case/Voice owner revision 不一致亦拒絕。 | `tests/db/full_v1_voice/test_gateway_receipt.py` 建立 snapshot authority；新增拒絕組合需 hosted PG 執行。 | 現有 gateway public receipt API 不回傳 dispatch epoch；本卡以 immutable local ExecutionTask snapshot 保存並核對原 dispatch binding，未改共用 boundary 契約。 |
| F2：錯 session/grant/epoch/account/case/task 或 operation 綁定必須拒絕且不寫入 | `test_disconnect_reconciliation_reads_original_receipt_once_in_timeline` 透過正式 `VoiceService.project_gateway_receipt`；`gateway_receipt.py::_validate_binding`／`_operation_binding` | `8931bf7` 只變更不存在 task 或無效 epoch，未覆蓋有效新 lease 對舊 snapshot，也沒有既有 task tool/key 變異。新版以相同 Thread/Conversation 的原 `external_ref` 建立本地 session B（provider B），確認它不同於 A，卻要求 gateway A；並建立 epoch 2 的有效 lease 卻讀 snapshot epoch 1，以及既有 task 的錯 tool、錯 key。session/grant/epoch 等 local／snapshot 綁定在 gateway read 前拒絕；錯 tool/key 則在讀回 receipt 後、`append_event` 前拒絕。全部路徑都不增加 timeline/outbox，executor 維持一次。 | 同上；需 hosted PG 執行指定 case。 | 本機不能載入 psycopg；真實供應商不在本卡範圍。 |
| CI-F1：正式 PG fixture 必須符合 `execution_task.kind` schema | `tests/db/full_v1_voice/test_gateway_receipt.py::test_disconnect_reconciliation_reads_original_receipt_once_in_timeline` 的三次 `execution_repository.create_execution_task` | `7d01ca7` 的 hosted `db-repository-tests`（run `50735280821`、job `156558079950`）在建立第一筆 task 時使用 `kind="SINGLE"`，遭正式 `0002_work_execution.up.sql` 的 `execution_task_kind_check` 拒絕，1054 passed / 1 failed，尚未到 receipt projection。逐一檢查同個 fixture 後，三筆 task 都改用正式允許值 `ACTION`，避免第一個修正掩蓋後兩個 rejection case 的同類 schema 違反。 | 本機以 `python3 -m py_compile ...`、`git diff --check`、`python3 scripts/validate_repository.py` 均 exit 0；同 SHA hosted PG workflow 必須重跑並讀取結果。 | 本 VM 無 `pytest`/`psycopg` 與 PG URL，不能在此驗證 CHECK 或 PostgreSQL regression。 |

`7d01ca7` 的 hosted unit job 另有 24 個 `cached receipt missing for reused operation` gateway-contract failures；同一組失敗也出現在本卡 base `13ddc093` 的 hosted run `50727589483`，而本卡差異沒有 `connectors/voice_gateway` 或 gateway-contract 檔案，故列為既有基線失敗，不以本次 fixture 修正宣稱解決。

本次 CI-F1 小修在本機完成：
`python3 -m compileall -q services/voice/gateway_receipt.py services/voice/service.py tests/full_v1/voice/test_gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py`、
`git diff --check`、`python3 scripts/validate_repository.py` 均為 exit 0。指定 pytest 命令
`python3 -m pytest -q tests/full_v1/voice/test_gateway_receipt.py tests/db/full_v1_voice/test_gateway_receipt.py --tb=short -rs`
為 exit 1（`No module named pytest`）；unittest import 為 exit 1（`No module named psycopg`）。這些是
VM 相依缺件，非 PostgreSQL 行為測試結果；本候選仍須以同 SHA 的 hosted PostgreSQL suite、CI 與真實
供應商範圍外驗收補齊。
