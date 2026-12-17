# FV1-PUBLISH-DEV-3 的還原演練阻塞

2026-12-17 UTC 查核時，[PR #84](https://github.com/ajoe734/travel-ai-platform/pull/84) 的候選仍為 `03c0800a9cdf9e7866a4e645411ab5fc1b9c4408`。父卡沒有未完成的 depends_on，但共用資料庫 CI 失敗。修復由 FV1-RECOVERY-DEV-3 的 [PR #88](https://github.com/ajoe734/travel-ai-platform/pull/88) 負責，最新候選 `80f10a33f42ef90339998319285b0a4f2c883b7a` 已通過演練，查核時仍待合入 dev。此卡僅新增本紀錄。

| 驗收項 | 依據與結果 | 重查方式與限制 |
| --- | --- | --- |
| 找出共享失敗 | [dev a47b43d](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081253110/job/154402323452) 與 [#84](https://github.com/ajoe734/travel-ai-platform/actions/runs/50083805147/job/154411299681) 均在 seed_synthetic_operations 報 TypeError。兩份 DB 結果分別為 215、221 通過，各 1 失敗。#84 演練 2 步通過、1 失敗、9 略過。 | `git diff --exit-code a47b43d 03c0800 -- scripts/full_v1_recovery.py` 回傳 0。以 `gh run view --job <job-id> --log` 查 tests/db/full_v1_recovery/test_restore_rehearsal.py 的 test_full_backup_restore_and_restart_reconciliation_rehearsal。 |
| 定位並核對修復 | 比對 services/fulfillment/service.py:95 的 FulfillmentService.accept_order 與 scripts/full_v1_recovery.py:993，舊呼叫多傳 session_id、unit_price_minor_units、currency、currency_scale_ref，缺 product_id。80f10a3 的 _accept_booking 第 236 行已符合介面。 | 以 Python 3 ast.parse 取兩版腳本的 accept_order 呼叫關鍵字，與正式函式 kwonlyargs 做雙向差集，退出 0，新版兩者皆空。此項僅驗介面。 |
| 核對發布來源及範圍 | 前次 aaccc99 的草稿缺來源。80f10a3 的 _prepare_publication_draft 以 description 建立來源事實，先由 approve_proposal_for_service_version 取得內容再建立批准，準備與派送皆傳 PublicationService(ctx)。 | [#88 同版 DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50086779020/job/154421908108) 退出 0，216 通過、0 失敗、0 略過，原演練 12 步全過。供應商為模擬，未測實際渠道及耐久排程。 |
| 父卡接回與交付 | `git merge-tree --write-tree 03c0800 80f10a3` 退出 0，兩卡可乾淨合併。此結果只驗 Git 合併。本卡 commit、遠端分支及 PR head 由 ai-status.sh handoff 綁定，父卡 next 引用本檔。 | #88 合入後由 Supervisor 協調父卡退出阻塞並開放更新，Codex 在父卡原工作樹 fetch 並 merge origin/dev，重跑發布測試及 validate_repository，普通推送至 #84。Antigravity2 獨審新 SHA，同版 CI 須重驗 DB 演練與發布測試。 |

保留 #84 原候選及失敗證據至更新流程啟動。#88 的綠燈不能抵用 #84 的 CI。本輪未在 VM 啟動資料庫或服務，外部驗收仍屬 FV1-PUBLISH。
