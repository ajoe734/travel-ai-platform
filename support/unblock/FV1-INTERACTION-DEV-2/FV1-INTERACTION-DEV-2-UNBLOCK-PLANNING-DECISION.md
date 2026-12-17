# FV1-INTERACTION-DEV-2 解阻決策（2026-12-17）

保留 [#81](https://github.com/ajoe734/travel-ai-platform/pull/81) 的互動範圍與接單契約。兩次交審是同一候選 ed1d210d703f600896ecaef4039384616d064248，沒有兩輪獨立退修。阻塞來自共用還原演練，無待裁決的產品選項。[#83](https://github.com/ajoe734/travel-ai-platform/pull/83) 提出的遷移已由 FV1-RECOVERY-DEV-3 [#88](https://github.com/ajoe734/travel-ai-platform/pull/88) 承接，不重複派工或恢復由呼叫端指定價格的舊介面。

## 父卡接續

1. 截至核對時 #88 尚未合併。保留 #81 原 SHA，請 Supervisor 在 #88 合入 dev 後通知 Codex，並以實際 merge SHA 執行 `git fetch origin`、`git merge-base --is-ancestor "$MERGE_SHA" origin/dev`。若修復改版或撤回，先核對新 CI 或交回 FV1-RECOVERY-DEV-3。
2. Codex 在父卡 worktree 核對遠端、PR 與候選狀態。確認無審查或 CI 鎖定且缺少修復後，正常合併 origin/dev，禁止改寫歷史。重跑 `python3 -m pytest -q tests/full_v1_interaction`（原 63 項及新增反例，父卡先前共 109 項）、`python3 scripts/validate_repository.py` 和 `git diff --check origin/dev...HEAD`。普通推送，以新 SHA 交 Antigravity2 獨審，核對同版 validate、db-migration-lifecycle、db-repository-tests 及完整還原步驟。若仍失敗，附首個失敗步驟與 job 回報，不能沿用 #88 綠燈。
3. 父卡僅保留 `docs/sd/full-v1-interaction-contract.md` 與 `tests/full_v1_interaction/{accessibility_assertions,test_accessibility_assertions}.py`。核對焦點返回與晚到通知、手機決策完整性與跨店隔離、無音訊文字操作及漏欄反例。正式入口由 FV1-APP 接入，Google 設計、瀏覽器、實機與外部驗收仍歸 FV1-INTERACTION。

## 證據

| Finding／驗收 | 依據與位置 | 前後結果 | 命令與版本 | 限制 |
|---|---|---|---|---|
| 失敗歸屬 | scripts/full_v1_recovery.py:993 呼叫 services/fulfillment/service.py:95 的 FulfillmentService.accept_order | [#81 job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081954801/job/154404829267) 在 seed_synthetic_operations 發生 TypeError，2 過、1 敗、9 跳過。兩檔與 dev 相同 | `git diff --exit-code ed1d210 a47b43d -- scripts/full_v1_recovery.py services/fulfillment/service.py` 退出 0 | 日誌只列錯誤類別 |
| 修復邊界 | #88 的 _booking_catalog、_accept_booking 及還原後的 FulfillmentService 共用合成報價來源 | 舊呼叫傳 session_id 與價格欄位，缺 product_id。新呼叫傳 product_id，簽章相符 | Python 3.12 對兩版 git show 的演練腳本用 ast 擷取唯一 accept_order 呼叫的 keyword 名稱，執行 `inspect.signature(FulfillmentService.accept_order).bind(None,None,**dict.fromkeys(names))`。ed1d210 預期 TypeError、80f10a3 綁定成功，檢查退出 0 | 初用互動環境缺 psycopg，改用 /tmp/fv1dev2-env 後通過。僅檢查參數 |
| 接回門檻 | FV1-RECOVERY-DEV-3 候選 80f10a33f42ef90339998319285b0a4f2c883b7a | [PR](https://github.com/ajoe734/travel-ai-platform/actions/runs/50086792951) 與 [push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50086779020) 各三項通過 | `gh pr view 88 --json headRefOid,state,statusCheckRollup` 退出 0 | hosted PG、模擬供應商。父卡整合仍待驗 |
| 決策交付 | 本文件及父卡 note | 從待派工改為等待 #88 合併後重驗 | 文件版以本卡 handoff 的 SHA、PR、驗證結果為準 | 本卡未執行產品、PG、瀏覽器或外部操作 |
