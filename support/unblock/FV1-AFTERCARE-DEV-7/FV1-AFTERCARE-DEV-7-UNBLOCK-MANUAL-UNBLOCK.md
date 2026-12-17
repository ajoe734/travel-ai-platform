# FV1-AFTERCARE-DEV-7 推送解阻

母卡沒有未完成的依賴。Antigravity2 的隔離環境無法在非互動模式取得 GitHub HTTPS 憑證，推送退出 128。此次沿用有推送權限的工作環境，未搬移憑證、改寫歷史或變更退款實作。

## 原 owner 接回

母卡原提交 41d1748d4f5ba49518cef1b53a42dae27a7d9d69 已推送至 antigravity2/fv1-aftercare-dev-7，PR https://github.com/ajoe734/travel-ai-platform/pull/141。Antigravity2 請先修復 hosted DB 兩例失敗：tests/db/full_v1_aftercare/test_refund_uuid_replay.py:144 的 _snapshot 對 business_key 明訂 COLLATE "C"，保留 :312 完整斷言，重跑兩個 has_remedy、全檔與退款回歸並更新 specs/full_v1/aftercare/refund_uuid_replay.md。沿原分支新增提交、普通推送（若仍無權限由 Supervisor 代推），核對本機、遠端、#141 新 SHA 一致後 handoff 給 Codex 獨審及同版 CI。詳見 support/unblock/FV1-AFTERCARE-DEV-7/FV1-AFTERCARE-DEV-7-UNBLOCK-MANUAL-UNBLOCK.md，外部驗收留 FV1-AFTERCARE。

## 驗收證據

母分支為 antigravity2/fv1-aftercare-dev-7，以下 H 代表 41d1748d4f5ba49518cef1b53a42dae27a7d9d69，查核時 origin/dev 為 f6fa2cf22b4dac06151b16f1a0c354c86ac54cc8。

| 驗收項 | 依據與範圍 | 原狀與本輪結果 | 命令與退出碼 | 限制 |
| --- | --- | --- | --- | --- |
| 阻塞定位 | release 0368ab98 的 ai-status.sh show FV1-AFTERCARE-DEV-7 與原 owner 的推送紀錄 | 原環境無法取得 Username，遠端無分支也無 PR。本環境可建立分支 | git ls-remote --heads origin antigravity2/fv1-aftercare-dev-7、gh pr list --state all --head antigravity2/fv1-aftercare-dev-7、git push --dry-run 均為 0 | 未修改原環境的登入設定 |
| 保留原版 | 4f3224b 的 reserve_refund、test_refund_uuid_replay.py 及 H 的驗證文件，符合母卡三個 write_scopes | 原兩筆提交可乾淨合併，未加入解阻文件到母分支 | git diff --check origin/dev...H、git merge-tree --write-tree origin/dev H 均為 0 | 僅核對範圍，未重跑 PG 或代行獨審 |
| 發布 | [母卡 PR #141](https://github.com/ajoe734/travel-ai-platform/pull/141) 目標 dev | 普通推送後本機、遠端與 PR head 均為 H | git push origin H:refs/heads/antigravity2/fv1-aftercare-dev-7、gh pr create、git ls-remote、gh pr view 141 均為 0 | hosted CI 與合併由母卡追蹤 |
| 母卡接回 | ai_status.py 的 apply_unblock_parent_resolution 與 ensure_owner_resume_handoff | ai-status.sh note FV1-AFTERCARE-DEV-7 退出 1，派工禁止跨卡寫入。解阻卡完成時由 lifecycle 回填母卡並交還 owner | 本卡 handoff 保留上述下一步與 PR，Supervisor 接回時核對母卡 next | 尚未直接更改母卡狀態 |
| 解阻文件 | 僅本檔，提交、分支與 PR 見本卡 handoff | Python 3.12.3 靜態檢查通過 | python3 scripts/validate_repository.py、git diff --cached --check 均為 0 | 文件無產品行為變更，未執行瀏覽器、供應商或正式交易 |

## 發布後發現的母卡 CI 阻塞

| 驗收項 | 定位 | 重現與結果 | 證據 | 修正邊界 |
| --- | --- | --- | --- | --- |
| 不同付款或補救仍拒絕，大小寫不同的 business key 各自保留 | H 的 test_refund_uuid_replay.py 第 144 行依資料庫預設定序排列，第 312–318 行固定要求大寫在前 | test_different_payment_or_remedy_rejected_without_mutation 的 False、True 都在第 312 行失敗。保留額 50 正確，實際 uuid-key 30 在 UUID-KEY 20 之前，預期順序相反 | [PR 工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50143485624/job/154621771827) 2 failed、382 passed；[分支工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50143473473/job/154621724348) 2 failed、361 passed。gh run view --job JOB --log-failed 讀取成功 | 原 owner 在測試查詢指定 ORDER BY business_key COLLATE "C", id，保留完整列、筆數與金額斷言。未改產品排序或交易語意，修正版尚未驗證 |

此結果取代先前直接交審的建議。H 的 validate 與 db-migration-lifecycle 成功，不能抵銷 db-repository-tests 失敗。解阻卡只交付診斷與推送證據，母卡後續修正須沿用 #141。
