# Voice gateway Thread 綁定 v1

本卡實作 UCV-08 的窄接點，基線為 `origin/dev` `61c0ff9`。原卡
`FV1-VOICE-GATEWAY` 保留正式 SIP／PBX／媒體、epoch、工具結果、插話與外部驗收；本卡不外呼、
不建立真實訂單，合成 `WEBRTC` 僅驗證 PostgreSQL 行為。

## 接點與邊界

受信任 gateway adapter 在帳號、tenant、既有 Thread、Conversation 與 Case 解析後，建立
`TrustedVoiceBinding`，只可呼叫
`VoiceService.create_thread_bound_session`。它在同一 PostgreSQL transaction 內：

1. 沿 `conversation_repository.register_session` 的 Thread advisory lock；
2. 以既有 `VoiceService.create_session` 建 `voice_session`；
3. 以既有 `conversation_repository.register_session` 建 `conversation_thread`、`thread_case`、
   `channel_conversation`、`channel_session`。

`TrustedVoiceBinding.provider_ref` 必須逐字等於要建立的 Voice provider reference；
`channel_session.voice_id=id`、`case_id` 和 `provider_ref` 由 0015 的複合 FK 對應原
`voice_session`，沒有第二套 session 儲存。相同 `(tenant, account, provider_ref)` 重播在鎖內讀回
原 VoiceSession；任何 Thread、Conversation、帳號、Case 或外部渠道參照不一致均拒絕。斷線後的
相同來源重送仍回傳原 session，不會開新 Case 或交易。

## 驗收證據

| 驗收／觸發情境 | 正式路徑 | 本卡測試 | 限制 |
| --- | --- | --- | --- |
| 原子建立與重播 | `VoiceService.create_thread_bound_session` → `bind_voice_session` → `register_session` | `test_trusted_binding_is_atomic_and_replay_returns_original_session` | 需 hosted PostgreSQL |
| 交叉 Case／帳號／Thread/Conversation、跨 tenant | 同上及 0015 FK/RLS | `test_replay_binding_mismatch_rejects_without_orphans`、`test_cross_tenant_case_rejected_without_session` | 不驗證真實 gateway 身份 |
| provider 參照與失敗回滾 | binding 比對與 0015 `channel_session` → `voice_session` 複合 FK | `test_provider_ref_mismatch_rejects_before_creating_any_session`、`test_register_failure_rolls_back_voice_and_thread_rows` | 不呼叫 SIP/PBX |
| 斷線重連與並發 | Thread transaction advisory lock | `test_disconnect_reconnect_returns_same_binding_without_case_or_transaction`、`test_concurrent_replay_keeps_one_binding` | 不送交易；並發需 hosted PostgreSQL |

## 交接驗證紀錄

本卡首次候選前，基線沒有 `TrustedVoiceBinding` 或
`VoiceService.create_thread_bound_session`；因此沒有可重跑的前候選動態案例。下列每個案例直接呼叫
正式 service/repository 路徑，並以 0015 實際 schema 驗證，不以另造資料表取代 migration。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、結果與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 同一交易建立 Voice 與 Channel session | `VoiceService.create_thread_bound_session`、`bind_voice_session`、`conversation_repository.register_session` | 舊基線無此正式入口；新案例檢查 voice/channel/thread 各一筆且鍵相同 | `tests/db/full_v1_voice/test_thread_binding.py::test_trusted_binding_is_atomic_and_replay_returns_original_session` | 本機沒有 pytest/psycopg 或 PostgreSQL，待同 SHA hosted PG CI |
| 重播／跨 tenant、帳號、案件、Thread、Conversation 或 provider 參照 | `thread_binding.py::_existing_session`、0015 `channel_session` 複合 FK | 舊基線無綁定入口；新案例拒絕不一致 binding 並計數無孤立資料 | `test_replay_binding_mismatch_rejects_without_orphans`、`test_cross_tenant_case_rejected_without_session`、`test_provider_ref_mismatch_rejects_before_creating_any_session` | 同上；不驗證 gateway 身分本身 |
| register 失敗回滾 | `create_thread_bound_session` 外層交易與 `register_session` savepoint | 舊基線無綁定入口；新案例以不存在的來源帳號觸發 0015 FK，斷言三表皆為零 | `test_register_failure_rolls_back_voice_and_thread_rows` | 同上 |
| 斷線重連與同一來源競態 | 既有 thread advisory lock、`VoiceService.start_session`／`disconnect_session` | 舊基線無綁定入口；新案例先合法啟用後斷線，重連回同一 session；兩連線競態只留一筆 | `test_disconnect_reconnect_returns_same_binding_without_case_or_transaction`、`test_concurrent_replay_keeps_one_binding` | 同上；不送 SIP/PBX 或交易 |
| repository 靜態檢查 | 全部本卡檔案 | 不適用（新實作） | `python3 scripts/validate_repository.py`，2026-12-21 exit 0 | 非 PG 行為驗收 |

本機曾執行 `python3 -m pytest -q tests/db/full_v1_voice/test_thread_binding.py`，exit 1，原因為
`No module named pytest`；它不是失敗案例或通過證據。候選 CI 必須對相同 SHA 執行正式 PG suite，並由
reviewer 讀取結果。建議命令為 `python3 -m pytest -q tests/db/full_v1_voice/test_thread_binding.py`。
