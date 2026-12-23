# FV1-VOICE-DEV-6 語音接通與續接 v1

基線為 dev `dec640545a7db80a0e965f42319bd1ef0d15c7eb`，包含 `2c6350a354fbaf21101e9e35135f6474a529e251`。沿用 migration 0006 的租戶隔離、複合外鍵、挑戰效期與五次上限。合併後由 FV1-VOICE 在 VoiceService 的接通、續接及轉接結果入口接回正式渠道。原交易結果、正式身分證據與外部驗收仍由母卡查核。

## 命令與交易

呼叫端以 `db.tenant_transaction` 綁定租戶。[服務](../../../services/voice/service.py)與 [repository](../../../db/repository/voice_repository.py) 依序鎖案件與會話。移除 `set_session_status` 和獨立的 `consume_resume_challenge`，不接受任意目標狀態。

| 命令 | 允許來源 | 成功結果與拒絕行為 |
| --- | --- | --- |
| start_session | CONNECTING | apply_session_command 寫入 ACTIVE，其餘狀態拋 VoiceStateConflict |
| disconnect_session | ACTIVE、TRANSFERRING | 寫入 DISCONNECTED |
| close_session | CONNECTING、ACTIVE、TRANSFERRING、DISCONNECTED | 寫入 CLOSED，終態不可啟動。未決轉接保持原狀，等待供應商結果 |
| resume_session | DISCONNECTED | resume_with_challenge 再鎖同租戶、同會話的挑戰，未消耗、未鎖定且證據正確時按資料庫實際時間查效期，同交易消耗並寫入 ACTIVE |
| apply_transfer_result | TRANSFERRING。CLOSED 僅接受未決轉接的 FAILED | 沿用[轉接契約](transfer_followup.md)，依序鎖案件、會話與轉接。TRANSFERRING 時，FAILED 恢復 ACTIVE，CONNECTED 關閉，保留先接手的人工權屬。CLOSED 時，FAILED 只記錄結果並建立跟催，通話維持 CLOSED |

查無可見會話拋 VoiceSessionNotFound。續接狀態不符、挑戰不符、過期、鎖定或重播回傳 None。有效挑戰的錯誤證據也回傳 None，外層正常提交後保留 failed_attempts，第五次寫入 locked_at。等待鎖期間若已過期，不能使用交易開始時間放行。

## 實跑證據

使用 PostgreSQL 16.2 隔離測試庫、正式 migration 0001–0014、app_role 與合成資料。以下命令皆從工作樹根目錄執行。[新增案例](../../../tests/db/full_v1_voice/test_session_activation.py)的競爭測試以 pg_blocking_pids 確認第二條連線已等待第一條連線，再提交第一筆交易。

| 驗收情境 | 實作與案例 | 舊版與修正版結果 |
| --- | --- | --- |
| 初次接通 | apply_session_command、test_start_only_connecting | 舊版斷線、轉接中皆意外回到 ACTIVE。修正後四種非 CONNECTING 狀態均拒絕且狀態不變 |
| 同租戶與有效期限 | resume_with_challenge、test_scope_and_expiry | 新增回歸通過。跨租戶不可見，另一會話及交易開始後到期的挑戰均未消耗 |
| 重播、關閉、錯誤次數 | test_contended_resume | 新增三種競爭通過。僅首次成功，重新斷線仍拒重播。關閉先提交時挑戰未消耗，第四、五次錯誤競爭後鎖定且不能再發 |
| 轉接與權屬 | set_transfer_status、_transfer_result、test_transfer_followup.py、test_transfer_ownership_race.py | 既有回歸通過。失敗恢復通話，接通關閉，人工先接手與後接手的權屬皆保留 |

- `8c85cabab9b666f60cd6fb39193f16c6540a8bbf` 執行 `python -m pytest -q tests/db/full_v1_voice/test_session_activation.py --tb=short`，退出 1，2 敗、2 過。加印服務回傳狀態再跑確認兩者均為 ACTIVE。修正後 `9d60ed19e80922a97ca250f0c85f057508d02198` 同命令加上 `tests/db/test_voice_multimedia.py`，退出 0，10 過。
- `b169a1013ea3722932b1c70d610f6cf677eda18c` 執行 `python -m pytest --import-mode=importlib -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py tests/full_v1/voice --tb=short`，退出 0，82 過。以上均無略過。
- 同版完整 DB 執行 `python -m pytest -q tests/db --tb=short -rs`。初跑缺 jsonschema，收集退出 2。以 PYTHONPATH 補套件後子程序未繼承，256 過、5 敗，退出 1。改用依 db/requirements.txt 安裝的獨立 venv 後，重用測試庫已有 onboarding_revision，254 過、7 項 setup 錯誤，退出 1。
- 同版以新建 PostgreSQL 16.2 測試庫、僅限本機的 127.0.0.1 連線及上述 venv 重跑完整 DB 命令，退出 0，261 過、0 略過、9 個 jsonschema 棄用警告。含離線備份還原演練。僅新增本文件後執行 `python3 scripts/validate_repository.py`，退出 0。候選完整 SHA、PR 與後續同版 CI 由 handoff 及審查紀錄追蹤，本機未驗 hosted CI、正式供應商、原交易或上線。
