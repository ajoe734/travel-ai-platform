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
`voice_session`，沒有第二套 session 儲存。`channel_session` 是不可變表，app role 只有
SELECT/INSERT；重播在既有 Thread advisory lock 內以普通 SELECT 讀回，絕不對它要求列級
UPDATE lock。取得 Thread lock 後，另以 `(tenant, provider_ref)` transaction advisory lock 序列化
查核及建立：0015 的唯一鍵含 account、0006 的唯一鍵含 transport，兩者都不足以表示 provider
來源唯一。相同來源只會讀回原 VoiceSession；若舊資料已有多組相同 provider ref，明確拒絕而不由
`fetchone()` 任選一筆。其 transport 仍須是 `WEBRTC` 或 `SIP_TEST` 且必須與原 session 相同。任何
Thread、Conversation、帳號、Case、外部渠道參照或 transport 不一致均拒絕。斷線後的相同來源重送仍
回傳原 `DISCONNECTED` session，必須經既有 resume proof 流程才能回 ACTIVE，且不會開新 Case 或交易。

## 驗收證據

| 驗收／觸發情境 | 正式路徑 | 本卡測試 | 限制 |
| --- | --- | --- | --- |
| 原子建立與重播 | `VoiceService.create_thread_bound_session` → `bind_voice_session` → `register_session` | `test_trusted_binding_is_atomic_and_replay_returns_original_session` | 需 hosted PostgreSQL |
| 交叉 Case／帳號／Thread/Conversation、跨 tenant | 同上及 0015 FK/RLS | `test_replay_binding_mismatch_rejects_without_orphans`、`test_cross_tenant_case_rejected_without_session` | 不驗證真實 gateway 身份 |
| provider 參照與失敗回滾 | binding 比對與 0015 `channel_session` → `voice_session` 複合 FK | `test_provider_ref_mismatch_rejects_before_creating_any_session`、`test_register_failure_rolls_back_voice_and_thread_rows` | 不呼叫 SIP/PBX |
| transport 重播、斷線重連與並發 | Thread 再 `(tenant, provider_ref)` transaction advisory locks、`VoiceService._validate_transport`、既有 resume proof | `test_invalid_transport_rejects_before_creating_or_replaying`、`test_replay_transport_must_match_original_voice_session`、`test_disconnect_reconnect_returns_same_binding_without_case_or_transaction`、`test_concurrent_replay_keeps_one_binding`、`test_cross_account_provider_ref_race_commits_one_binding_and_replays_winner` | 不送交易；並發需 hosted PostgreSQL |

## 交接驗證紀錄

本卡首次候選前，基線沒有 `TrustedVoiceBinding` 或
`VoiceService.create_thread_bound_session`；因此沒有可重跑的前候選動態案例。下列每個案例直接呼叫
正式 service/repository 路徑，並以 0015 實際 schema 驗證，不以另造資料表取代 migration。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、結果與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| F1：首次建立在正式 app role 被阻斷 | 舊候選 `74f4315` `thread_binding.py::_existing_session` 的 `FOR UPDATE OF s`；0015:167–175 只 GRANT channel_session SELECT/INSERT；修正版僅用 `lock_thread` 的 transaction advisory lock + 普通 SELECT | 舊候選靜態可證 FOR UPDATE 需要缺少的 UPDATE 權限，即使無列仍拒絕；修正版不再發出列鎖，`test_trusted_binding_is_atomic_and_replay_returns_original_session` 走正式 `store_transaction` 重播，並由 `test_concurrent_replay_keeps_one_binding` 回歸同 binding 競態 | `python3 -m pytest -q tests/db/full_v1_voice/test_thread_binding.py`（修正版，待 hosted PG）；migration／呼叫路徑定位如左 | 本機缺 pytest/psycopg 與 PostgreSQL；不能把靜態定位說成 PG pass |
| F2：重播略過 transport 檢查 | 舊候選 `74f4315` 在 existing return 前未驗 transport；修正版 `VoiceService._validate_transport` 在 create/replay 共用，並比對既有 `voice_session.transport` | 舊候選先建 WEBRTC 再重播 SIP_TEST 會直接回原 session；修正版同型 WEBRTC 回原 session，SIP_TEST 不同型與 SIP/UNKNOWN/空白均拒絕且不增列 | `test_replay_transport_must_match_original_voice_session`、`test_invalid_transport_rejects_before_creating_or_replaying`（待 hosted PG） | 同上 |
| 重播／跨 tenant、帳號、案件、Thread、Conversation 或 provider 參照 | `thread_binding.py::_existing_session`、0015 `channel_session` 複合 FK | 舊基線無綁定入口；新案例拒絕不一致 binding 並計數無孤立資料 | `test_replay_binding_mismatch_rejects_without_orphans`、`test_cross_tenant_case_rejected_without_session`、`test_provider_ref_mismatch_rejects_before_creating_any_session` | 同上；不驗證 gateway 身分本身 |
| register 失敗回滾 | `create_thread_bound_session` 外層交易與 `register_session` savepoint | 舊基線無綁定入口；新案例以不存在的來源帳號觸發 0015 FK，斷言三表皆為零 | `test_register_failure_rolls_back_voice_and_thread_rows` | 同上 |
| F3：斷線重播不可跳過 proof 或新增業務資料 | `VoiceService.disconnect_session`、`issue_resume_challenge`、`resume_session`；`thread_case`、`case_record`、`order_record` | 舊候選僅呼叫 create 且讀回仍為 DISCONNECTED，未驗 proof/ACTIVE/業務列；修正版先確認重播仍 DISCONNECTED，空 proof 與錯誤 resume proof 都拒絕，再用合法 challenge/resume 回 ACTIVE；驗原 `thread_case`、Case 與 Order 計數皆不增 | `test_disconnect_reconnect_returns_same_binding_without_case_or_transaction`（待 hosted PG） | 同上；不送 SIP/PBX 或交易 |
| F4：跨帳號／Thread 的同 provider ref 並發與循序結果不一致 | 舊候選 `0f84a149` 僅於 `thread_binding.py::bind_voice_session` 取得 Thread lock；0015:45 的唯一鍵含 account、0006:20 的唯一鍵含 transport，故不同帳號、Thread、Case、Conversation 且 WEBRTC／SIP_TEST 可同時越過查核。修正版在既有 Thread lock 後取得 tenant/provider transaction advisory lock，`_existing_session` 對多列明確拒絕 | 舊候選的受控交錯可讓 A 未提交時 B 看不到 A，兩組均提交；修正版讓 B 在 advisory lock 等待，A 提交後 B 讀到不一致 binding 並回滾。A 的同 binding 重播回原 session，B Thread 無 channel session。以正式 `VoiceService.create_session` + `conversation_repository.register_session` 建立的歷史兩組歧義資料亦遭拒絕、不新增列 | `test_cross_account_provider_ref_race_commits_one_binding_and_replays_winner`、`test_ambiguous_existing_provider_ref_is_rejected_without_new_rows`；`python3 -m pytest -q tests/db/full_v1_voice/test_thread_binding.py`（待 hosted PG） | 本機缺 pytest/psycopg 與 PostgreSQL；F4 動態驗收待同 SHA hosted PG |
| F5：F4 受控交錯的鎖觀察者錯判 | 候選 `34014560` 的 `wait_for_advisory_lock` 由觀察連線 C 將自己的 `pg_backend_pid()` 與 B 的 `pg_blocking_pids` 比對；實際持鎖者是 winner A，故即使 B 正確等待仍會逾時。修正版在 A 建立 binding、釋放測試事件前以 thread-safe queue 傳出 A 的 `connection.info.backend_pid`；C 明確驗 B 有未授與 advisory lock 且 A 在 `pg_blocking_pids(B)` | 舊測試在正確鎖行為下仍於五秒後得到 `None`；修正版只在 A 確實阻擋 B 時取得 `("advisory",)`，然後才釋放 A，保留 B 拒絕、無殘列、A 重播及歷史歧義回歸 | `test_cross_account_provider_ref_race_commits_one_binding_and_replays_winner`；`python3 -m pytest -q tests/db/full_v1_voice/test_thread_binding.py`（待 hosted PG） | 本機缺 pytest/psycopg 與 PostgreSQL；本輪須以新 SHA hosted PG 結果確認 |
| repository 靜態檢查 | 全部本卡檔案 | 不適用（新實作） | `python3 scripts/validate_repository.py`，2026-12-21、候選前工作樹，exit 0；`python3 -m py_compile services/voice/service.py services/voice/thread_binding.py tests/db/full_v1_voice/test_thread_binding.py` exit 0 | 非 PG 行為驗收 |

本機曾執行 `python3 -m pytest -q tests/db/full_v1_voice/test_thread_binding.py`，exit 1，原因為
`No module named pytest`；它不是失敗案例或通過證據。候選 CI 必須對相同 SHA 執行正式 PG suite，並由
reviewer 讀取結果。建議命令為 `python3 -m pytest -q tests/db/full_v1_voice/test_thread_binding.py`。

2026-12-21 F4 修正版 anchor 為 `c95cbfdbc6328c381e590aa0d512b6cdb6b09616`；PR #310 已觸發同 SHA
Repository validation runs `50720818134`、`50720824532`（均含 `db-repository-tests` 與
`db-migration-lifecycle`），建立時仍 queued，未宣告 PG 通過。F5 修正版 anchor 為
`1d1b65ab55b6532563f7238c582f13cd1bd22ecb`，並已在 `427bb8d` 的 `origin/dev` 基線重驗
靜態路徑；候選必須以新的 exact SHA 重跑同一 PG 路徑。在 hosted 結果產生前，不將鎖觀察測試或
語音／Thread PG suite 宣告為通過。
