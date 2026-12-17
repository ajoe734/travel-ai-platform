# FV1-CHANNELS-DEV-2 解阻查核

2026-12-17 UTC，[#56](https://github.com/ajoe734/travel-ai-platform/pull/56) 的遠端分支、PR head、Antigravity2 核准版及父卡失敗的 ci_sha 均為 `1aa51e56c8f72d1dff802d2232fb4647ba5e201a`。父卡無前置相依，但共用 validate 會執行訂位測試。父分支尚未包含已合入 dev 的 [#53](https://github.com/ajoe734/travel-ai-platform/pull/53)。

[push validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50062277698/job/154335893346) 退出 1，485 通過、6 失敗。[PR validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50062287128/job/154335929369) 檢出的是將同一 head 合入 `e32adaf9e07fd604cb931cffdc25837edbc50e88` 的暫時合併版 `7ffac65`，566 通過。後者無法消除前者的失敗紀錄。

| 驗收項 | 依據與修正邊界 | 重現與結果 | 證據 | 限制 |
| --- | --- | --- | --- | --- |
| 定位失敗 | tests/full_v1/booking/test_quote_revision.py 的 booking 在 approve_decision 後仍讀回 PENDING。services/fulfillment/service.py 的 dispatch_booking 經 _assert_dispatch_approval 呼叫 db/repository/approval_repository.py 的 approval_is_effective，要求同版 APPROVED | 原版 43 通過、6 失敗、0 略過。unchanged、before_expiry、date、party、amount 與 UNKNOWN 重播均提前被拒。錯誤訊息涵蓋多個原因，無須調時鐘 | 下方原版退出 1，與 push 相同六案 | 儲存及渠道使用替身 |
| 最小變更 | #53 的 store_approval 讓同版決策讀回 APPROVED，並獨立複製批准內容。本卡僅新增查核文件，保留 ADR 0003 正式判定及父分支 | 合成樹 49 通過，非 DB 566 通過、307 警告，皆 0 失敗、0 略過 | 下方後兩輪各退出 0 | 本機合成樹不代表新候選 CI |
| 交付追溯 | 本文件為唯一差異 | 文件無產品行為變動。git diff --cached --check 與 python3 scripts/validate_repository.py 皆退出 0 | 以解阻卡 handoff 的 candidate_sha、candidate_branch、pr_url 比對遠端與 PR head | 獨審與合併另記 |
| 父卡接回 | ai-status.sh note FV1-CHANNELS-DEV-2 退出 1，Dispatched worker cannot mutate a different task | 父卡仍 blocked，接回指示寫入本卡交接 | Supervisor 於解阻卡合併後核對 parent_resume 與父卡 next | 不能代原 owner 更新候選 |

## 可重跑驗證

Git 2.43.0、Python 3.12.3、pytest 8.3.4，使用已安裝資料庫相依套件的環境。合成樹為 `773315adb9019e8b6232ddc5edcb85c6d61ee00a`。本輪未在本機驗證 PG、多程序、瀏覽器、真實渠道或部署。

```bash
parent=1aa51e56c8f72d1dff802d2232fb4647ba5e201a
tree=$(git merge-tree --write-tree a6a7e83b65d56559692b30dce22cce63b6686d47 "$parent")
probe=$(mktemp -d)
for rev in "$parent" "$tree"; do
  mkdir "$probe/$rev"
  git archive "$rev" | tar -xC "$probe/$rev"
  (cd "$probe/$rev" && python -m pytest tests/full_v1/booking/test_quote_revision.py tests/full_v1/conversations -q --tb=line)
done
(cd "$probe/$tree" && python -m pytest tests --ignore=tests/db -q --tb=line)
```

## 父卡下一步

Antigravity 在父卡工作樹 fetch，確認 #56 仍為上述失敗候選且無進行中的審查或 CI，依失敗候選流程 merge origin/dev。重跑 booking、conversations、非 DB 回歸、python3 scripts/validate_repository.py 與 git diff --check。普通推送新 SHA 後交 Antigravity2 重新獨審並等待同版 CI，保留舊候選歷史。
