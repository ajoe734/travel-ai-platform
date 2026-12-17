# FV1-RECOVERY-DEV-5 發布解阻紀錄

Antigravity2 已提交測試與驗收文件。隔離工作環境缺少 GitHub 登入資訊，導致普通推送在 HTTPS 驗證階段中止。Codex 以既有權限發布原提交，保留原作者與審查分工。未更動帳號設定、父卡程式或歷史。日後新增提交仍須確認推送權限。

| 驗收項 | 依據與處置 | 原結果與本次結果 | 命令與證據 | 限制 |
| --- | --- | --- | --- | --- |
| 定位阻塞 | 指定 release 的 ai-status.sh show FV1-RECOVERY-DEV-5，核對 depends_on 與 worker_outcomes | 無相依。a57ac3df 與後續 30e36223 均未發布，後者缺 Username，exit 128 | git ls-remote、gh pr list --state all --head antigravity2/fv1-recovery-dev-5 均 exit 0，發布前無同名遠端分支或 PR | 未替原環境設定憑證 |
| 保留範圍 | 基線 2519d4e7，a57ac3df 為 30e36223 祖先 | 對 dev c6989236 核對差異，僅兩份還原測試與 docs/operations/full-v1-recovery.md，無合併衝突 | git merge-base --is-ancestor、git diff --check origin/dev...30e36223、git merge-tree --write-tree origin/dev 30e36223 均 exit 0 | 未合併或重寫提交 |
| 發布 | git push origin 30e36223b69d594a49202d2762dc6e3a5e30d05b:refs/heads/antigravity2/fv1-recovery-dev-5 | 本機、遠端及 [PR #169](https://github.com/ajoe734/travel-ai-platform/pull/169) head 均為原 SHA，base 為 dev | git push、gh pr create、git ls-remote、gh pr view 均 exit 0。本解阻卡只新增本文件，提交及 PR 見本卡 candidate 欄位 | 父卡待獨審 |
| 父卡接續 | release 0368ab98 的 task_board_commands.py 限制派工範圍 | 父卡 note 遭拒，exit 1，Dispatched worker cannot mutate a different task。本卡 progress 已記錄接續動作 | bin/ai_status.py 的 transition_after_merge 呼叫 apply_unblock_parent_resolution。請 Supervisor 合併本卡時套用下列 PARENT_NEXT，預設恢復 todo | 父卡仍 blocked，未代替 owner 交審 |

## PARENT_NEXT

Antigravity2 從 antigravity2/fv1-recovery-dev-5 的 30e36223b69d594a49202d2762dc6e3a5e30d05b 接續，先修復下列測試初始化。普通推送新提交至原 PR #169，核對新 SHA 與 hosted CI 後再交 Codex 獨審。FV1-RECOVERY 整體接續與外部驗收另行追蹤。

## 發布後發現的父卡 CI 失敗

同一 head 的 [push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50168525652) 與 [PR 資料庫工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50168535510/job/154710093995) 均執行 pytest tests/db -v，exit 1。前者 468 通過，後者 505 通過，各 1 失敗、9 警告。兩份 gh run view --log-failed 均指向 test_isolated_pg_restore_notification_receipt_source_and_zero_resend 的 seed_source 階段。PR 的 validate 與 db-migration-lifecycle 通過。

- tests/db/full_v1_recovery/test_notification_receipt_restore.py 的 _seed_source_worker 只建立無 organization_id 的租戶。第 571 行經 db/repository/case_repository.py 第 27 行新增 case_record 時，fv1_store_guard 拒絕寫入，子程序 exit 1。
- scripts/full_v1_recovery.py 第 118 行已為應用連線設定 app.actor_id。db/migrations/0014_full_v1.up.sql 第 33–40、61–62 行的 visible_store 與 fv1_store_guard 要求無組織租戶的 actor 為空，具組織租戶則須符合有效成員資格。現有資料兩者皆不符。
- 在父卡測試範圍內參照 scripts/full_v1_recovery.py 的 step_seed_synthetic，讓兩租戶的組織、REHEARSAL_ACTOR 與登入角色具有一致的成員資料，注意正式遷移與額外安裝 SQL 的欄位差異。保留 app_role 與 RLS，重跑同一案例、跨租戶反例及四領域回歸。此次通知案例尚未進入備份、還原或重播，無零重送實測結論。

本卡僅變更文件。python3 scripts/validate_repository.py 與 git diff --cached --check 均 exit 0。本機未啟動資料庫或服務，未執行真實供應商操作或上線。
