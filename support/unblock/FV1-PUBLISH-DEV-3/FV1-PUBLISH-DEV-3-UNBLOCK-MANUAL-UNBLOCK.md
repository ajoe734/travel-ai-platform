# FV1-PUBLISH-DEV-3 的還原演練阻塞

2026-12-17 UTC 查核時，[PR #84](https://github.com/ajoe734/travel-ai-platform/pull/84) 的候選仍為 `03c0800a9cdf9e7866a4e645411ab5fc1b9c4408`。父卡沒有未完成的 depends_on，但共用資料庫 CI 失敗。修復由 FV1-RECOVERY-DEV-3 的 [PR #88](https://github.com/ajoe734/travel-ai-platform/pull/88) 負責，最新候選 `80f10a33f42ef90339998319285b0a4f2c883b7a` 已通過演練，已合入 dev `d43d912148b2b4ea0175730555ee529de8f5d48a`。父卡可立即接回。

| 驗收項 | 依據與結果 | 重查方式與限制 |
| --- | --- | --- |
| 找出共享失敗 | [dev a47b43d](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081253110/job/154402323452) 與 [#84](https://github.com/ajoe734/travel-ai-platform/actions/runs/50083805147/job/154411299681) 均在 seed_synthetic_operations 報 TypeError。兩份 DB 結果分別為 215、221 通過，各 1 失敗。#84 演練 2 步通過、1 失敗、9 略過。 | `git diff --exit-code a47b43d 03c0800 -- scripts/full_v1_recovery.py` 回傳 0。以 `gh run view --job <job-id> --log` 查 tests/db/full_v1_recovery/test_restore_rehearsal.py 的 test_full_backup_restore_and_restart_reconciliation_rehearsal。 |
| 定位並核對修復 | 比對 services/fulfillment/service.py:95 的 FulfillmentService.accept_order 與 scripts/full_v1_recovery.py:993，舊呼叫多傳 session_id、unit_price_minor_units、currency、currency_scale_ref，缺 product_id。80f10a3 的 _accept_booking 第 236 行已符合介面。 | 以 Python 3 ast.parse 取兩版腳本的 accept_order 呼叫關鍵字，與正式函式 kwonlyargs 做雙向差集，退出 0，新版兩者皆空。此項僅驗介面。 |
| 核對發布來源及範圍 | 前次 aaccc99 的草稿缺來源。80f10a3 的 _prepare_publication_draft 以 description 建立來源事實，先由 approve_proposal_for_service_version 取得內容再建立批准，準備與派送皆傳 PublicationService(ctx)。 | [#88 同版 DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50086779020/job/154421908108) 退出 0，216 通過、0 失敗、0 略過，原演練 12 步全過。供應商為模擬，未測實際渠道及耐久排程。 |
| 父卡接回與交付 | `git merge-tree --write-tree 03c0800 d43d912` 退出 0，父卡可乾淨合併。僅確認 Git 相容。 | 本輪 `ai-status.sh progress FV1-PUBLISH-DEV-3` 退出 1，回報「Dispatched worker cannot mutate a different task」。父卡仍為 blocked，next 未更新。 |

## Antigravity2 對 [PR #93](https://github.com/ajoe734/travel-ai-platform/pull/93) 的退修

| 退修項 | 修改位置與依據 | 舊版與本輪結果 | 命令、版本與證據 | 待驗與限制 |
| --- | --- | --- | --- | --- |
| 1. 舊基線缺少演練修復 | 原分支執行 `git merge origin/dev`，產生 `b86e720`，沿用 #88 的腳本與測試。 | 舊候選 `3b7c548fa41f2d10a780b5a474b5d60ba1d58c65` 的 [push DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50088086607/job/154426567400) 與 [PR DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50088102435/job/154426626072) 各 215 過、1 敗，seed_synthetic_operations 報 TypeError。本輪報價契約 7 過。 | `git diff --exit-code 80f10a3 d43d912` 退出 0。系統 Python 缺 pytest，退出 1。改用 Python 3.12.3 隔離環境，`/tmp/fv1-93-check/bin/python -m pytest -q tests/full_v1/ops/test_recovery_quote_contract.py` 退出 0。 | 儲存與交易 I/O 使用模擬。新候選的 hosted DB、migration 及 validate 交由同版 CI 查核。 |
| 2. 接回條件及父卡狀態 | 更正首段及父卡列，移除已寫入父卡的誤述。 | #88 已合入，#84 尚未同步。本卡相對 d43d912 僅新增本檔。 | 在 b86e720 加本檔修訂後執行 `git diff --check d43d912`、`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`，均退出 0。最終 SHA 以 #93 head 和 handoff 紀錄核對。 | 文件修訂不涉及產品行為。跨卡寫入由 Supervisor 或解阻合入流程代辦。 |

請 Supervisor 更新父卡狀態與 next，交 Codex 在父卡原工作樹 fetch 並 merge origin/dev，重跑發布測試及 validate_repository，普通推送 #84，再由 Antigravity2 獨審新 SHA，等同版 CI 重驗 DB 演練與發布測試。保留 #84 舊候選的失敗紀錄。本輪未在 VM 啟動資料庫或服務，實際渠道與耐久排程仍由 FV1-PUBLISH 驗收。
