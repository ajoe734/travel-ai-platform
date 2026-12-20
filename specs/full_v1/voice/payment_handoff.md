# FV1-VOICE-DEV-21 語音付款連結交接

基線為 dev `d9c783cf39239f4f5ff5ad45467fb39d8a31624e`，含 DEV-20。合併後由 FV1-VOICE
接回 SA UC-03／UC-04 的安全付款與斷線續接驗收。原卡及候選不變。

## 交接條件

[VoiceService.create_payment_link_handoff](../../../services/voice/service.py) 沿用
`payment_link_is_safe` 拒絕卡號、安全碼及不安全連結，錯誤為 UnsafePaymentHandoff。
通過後只呼叫 [create_payment_handoff_from_active](../../../db/repository/voice_repository.py)。
在呼叫方的租戶交易內，依下列順序查驗並寫入。任一步不符即回傳 False，服務拋出
PaymentHandoffOwnershipRejected，不揭露其他租戶的紀錄。

1. 與斷線、關閉共用 lock_session_and_case，先鎖同租戶會話，再鎖其原案。
   僅 ACTIVE 可交接。若斷線先提交，等待者取得鎖後會讀到 DISCONNECTED。
2. case_owner_revision 須等於 owner_revision，且 ai_owns_case 須確認現任 AI 身分。
   [轉接權屬](redial_transfer_ownership.md)的 _can_transfer_case 改名為 _ai_retains_case，
   兩條路徑共用相同判定。轉接失敗回到 ACTIVE 後符合上述條件時仍可交接。
3. order_id 可省略。有值時以 tenant_id、訂單 ID 及原案 ID 讀取 order_record，
   用 FOR SHARE 防止交易期間改掛別案。所有條件成立才新增一筆 voice_payment_handoff。

[續接核身](resume_proof.md)失敗維持斷線，成功只恢復會話。未決轉接恢復為 TRANSFERRING，
仍不可交接。核身不更新原責任版本、不新增付款或聯絡授權。交接只記錄連結參照，
不代表已發送、已批准交易或已收款。

Migration 0006 的租戶外鍵、RLS、禁止更新與刪除的觸發器都未檢查通話狀態，
也未要求會話與訂單同案。本修訂保護正式命令，不更動 schema 或原始 SQL 權限。

## 驗證紀錄

採用 Repository validation 的隔離 PostgreSQL 16、正式 migration、app_role 與合成資料。
[會話測試](../../../tests/db/full_v1_voice/test_payment_handoff_session.py)及
[多媒體回歸](../../../tests/db/test_voice_multimedia.py)均經正式服務執行。

- A 為基線只加 test_terminal_handoff 的 `438f855d687851a884b7e5dac71412658107cf2e`。
  [Run 50599359587](https://github.com/ajoe734/travel-ai-platform/actions/runs/50599359587)
  的 `pytest tests/db -v` 退出 1，885 過、1 敗、0 略過。唯一失敗為下表第一項。
- B 為修正及完整測試 `fc9ce4fa15b76cf3c9e6d7a74dce31afeaf7bad5`。
  [Run 50599689218](https://github.com/ajoe734/travel-ai-platform/actions/runs/50599689218)
  的 `pytest tests/db -v` 退出 0，891 過、0 敗、0 略過，443 個警告。
  其中 full_v1_voice 145 過（含新增 6 項），test_voice_multimedia.py 6 過。
  db-migration-lifecycle 通過。`python3 -m pytest tests --ignore=tests/db -v`
  退出 0，3006 過、0 敗、0 略過，含語音 81 項，1327 個警告。

| 情境 | 原始碼依據與驗證 | A → B |
| --- | --- | --- |
| 同一連結於斷線、關閉後重送 | test_terminal_handoff 每次提交後查增量 | A 兩次各新增 1 列，B 兩次均拒絕且增量各為 0 |
| 斷線先提交 | test_disconnect_commits_before_waiting_handoff 使用 run_contended 及 pg_blocking_pids 確認第二連線等待 | A 未跑此例，B 交接遭拒，提交後 0 列 |
| 核身及訂單歸屬 | test_resume_rechecks_order | B 核身失敗、跨案、跨租戶、缺單均拒絕，成功續接後僅原案訂單留下 1 列 |
| 續接權限 | test_resume_does_not_grant_authority | B 更換 AI、真人接手後重撥及未決轉接均拒絕，0 列 |
| 正常流程及敏感資訊 | test_voice_multimedia.py | A 既有 6 項通過。B 加驗 CONNECTING 拒絕、ACTIVE 跨案拒絕及轉接失敗後僅保存合法連結，卡號防護通過 |
| 呼叫端 | 對 A、B 執行 git grep 搜尋 payment_handoff_context_valid、create_payment_handoff 及 INSERT INTO voice_payment_handoff | A 僅 VoiceService 使用分離入口。B 舊符號精確搜尋退出 1（無匹配），新方法與唯一 INSERT 搜尋退出 0 |

B 後僅補本文，交審版本以 PR head 及同版 CI 為準。本機 `python3 -m py_compile` 檢查
四個改動的 Python 檔及 `python3 scripts/validate_repository.py` 均退出 0。本機未配置
PostgreSQL，資料庫結果均來自上述 hosted runs。未執行真實付款、發訊、渠道或供應商驗收。
