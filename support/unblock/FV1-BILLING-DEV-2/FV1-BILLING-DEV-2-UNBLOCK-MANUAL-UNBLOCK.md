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
