# FV1-BILLING-DEV-2 解阻查核

2026-12-17 UTC 查核時，[帳務 #51](https://github.com/ajoe734/travel-ai-platform/pull/51) 的 head 與遠端同為 `414e1c6bd1696cf699b21780a4e42f6dbe224733`。兩次 validate（[push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50057600631/job/154319753105)、[PR](https://github.com/ajoe734/travel-ai-platform/actions/runs/50057637937/job/154319884076)）失敗。父卡沒有宣告相依，但共用 CI 會跑訂位測試。當時 dev `a7e27eed078f634411dddc0802d495c12b1242b5` 與 #51 的 test_quote_revision.py 相同。

[訂位 #53](https://github.com/ajoe734/travel-ai-platform/pull/53) 的 `e3f8dc384ac2b8828f3bbdf6f13f2555aeee2953` 六個 checks 均成功，查核時尚未合併。其 booking fixture 以 store_approval 更新同版本決策的讀取結果，並複製批准資料。依 ADR 0003 保留正式批准、期限及撤回判定。

| 驗收項 | 依據與變更 | 重現與結果 | 證據 | 限制 |
| --- | --- | --- | --- | --- |
| 定位阻塞 | tests/full_v1/booking/test_quote_revision.py 的 booking 批准後仍讀到 PENDING。services/fulfillment/service.py 的 dispatch_booking 經 _assert_dispatch_approval 呼叫 db/repository/approval_repository.py 的 approval_is_effective，要求同版 APPROVED | #51 為 14 通過、6 失敗、0 略過。unchanged、before_expiry、date、party、amount 及 UNKNOWN 重播案例均被提前攔截 | 下方第一輪退出 1 | 儲存與 connector 用替身 |
| 最小修正邊界 | 僅在暫存副本覆蓋 #53 兩個測試檔。本卡只交付此文件 | 訂位與帳務 37 通過，非 DB 431 通過、291 警告，兩者皆 0 失敗、0 略過 | 下方後兩輪各退出 0 | 合成副本不代表 #51 新候選或 hosted CI |
| 交付追溯 | 本文件由 FV1-BILLING-DEV-2-UNBLOCK-MANUAL-UNBLOCK 交審 | 文件無產品行為差異 | 以該卡 handoff 的 candidate_sha、candidate_branch、pr_url 核對遠端與 PR head | 合併與獨審另記 |
| 父卡接回 | 父卡 next 已指定等訂位修復合併後同步重驗。ai-status.sh note 退出 1，回報 Dispatched worker cannot mutate a different task | 保留 #51 失敗紀錄及候選 | ai-status.sh show FV1-BILLING-DEV-2 | 請 Supervisor 補登下方結果與接回步驟，#53 合併前維持 blocked |

## 重跑方式

從儲存庫根目錄使用已安裝 db/requirements.txt 的環境與 pytest 8.3.4，逐行執行。第一輪預期非零。

```bash
probe=$(mktemp -d)
git archive 414e1c6bd1696cf699b21780a4e42f6dbe224733 | tar -x -C "$probe"
(cd "$probe" && python -m pytest tests/full_v1/booking/test_quote_revision.py -q --tb=line)
git archive e3f8dc384ac2b8828f3bbdf6f13f2555aeee2953 tests/full_v1/booking/test_{approval_projection,quote_revision}.py | tar -x -C "$probe"
(cd "$probe" && python -m pytest tests/full_v1/booking tests/full_v1/billing -q --tb=line)
(cd "$probe" && python -m pytest tests --ignore=tests/db -q --tb=line)
```

#53 合併後由 Codex 在父卡工作樹 fetch 並確認 dev 含修正，核對 #51 head 與候選狀態，依失敗候選流程 merge origin/dev。重跑訂位、帳務、非 DB 回歸、validate_repository.py 及 git diff --check，普通推送新 SHA，交 Antigravity2 獨審及同版 CI。本輪未執行 PG、瀏覽器、正式事件、成員授權或真實供應商驗收，無交易或部署。

## #53 合併後複驗（取代上方等待條件）

[訂位 #53](https://github.com/ajoe734/travel-ai-platform/pull/53) 已合併至 dev `e32adaf9e07fd604cb931cffdc25837edbc50e88`。父卡可立即接回。請 Supervisor 更新 FV1-BILLING-DEV-2 並派 Codex 依上段步驟同步 #51，保留原失敗紀錄。本卡再次執行父卡 `ai-status.sh note` 仍遭跨卡限制拒絕，未變更父卡狀態。

| 驗收項 | 依據與變更 | 重現與結果 | 命令與證據 | 限制 |
| --- | --- | --- | --- | --- |
| 解阻卡共用 CI | [#57](https://github.com/ajoe734/travel-ai-platform/pull/57) 舊候選 `df844853a4792f33f3a2380c59b739ba24116d10` 同樣缺少 store_approval | [validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50061120504/job/154331870507) 退出 1，538 通過、同六例失敗。合入 dev 後 `8c9d4a6375ab17df7cb5806a7b2764da6a8e8609` 訂位 29 通過、非 DB 553 通過及 307 警告，均無失敗或略過 | pytest 8.3.4，`python -m pytest tests/full_v1/booking -q --tb=line`、`python -m pytest tests --ignore=tests/db -q --tb=line`、`python3 scripts/validate_repository.py` 均退出 0 | 相對 dev 僅本文件。新候選另待獨審與 hosted CI |
| 父卡接回依據 | #51 原候選與上述 dev 的 `git merge-tree --write-tree` 退出 0 | 上輪以合併樹 `05ef26a7f2662a85206e0f30aa6b3c7f3d5eced5` 暫存副本執行上方後兩條 pytest，專項 37、非 DB 561 通過，均退出 0。本輪核對樹 ID 一致 | 可將上述合併樹直接 git archive 至空目錄重跑 | #51 多含 8 個帳務測試。尚未推送父卡新候選，未在本機執行 DB 或外部驗收 |
