# DEV-FIX-92ACCFF336A5EDB2 阻塞診斷

查核時間：2027-01-01 07:46 至 08:11 UTC。`dev` 為 `e391ed11dc6ff54b86101bc2cc35f71e46a6c31a`。

## 結論

**父卡仍然阻塞。它等的 #654 與另一張卡的 #649 互相等待，照現有看板步驟兩張都不會合併。**

父卡的程式不需要修改。[#651](https://github.com/ajoe734/travel-ai-platform/pull/651)（`5a0a0676065932bcb13108f9200409b8a59c5e4e`）的快速檢查有 23 項失敗，
都來自 `dev` 上過期的商家測試時鐘。

| PR／任務 | 目前狀態 | 缺少的條件 |
| --- | --- | --- |
| [#654](https://github.com/ajoe734/travel-ai-platform/pull/654)／`DEV-FIX-9EDC5C2523458903` | `59dc60af367cdb98acedc6581236ca60d7adfdbb` 已核准，[完整檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/53106202348)成功，仍為 OPEN | 合併前試合要跑派工器整套測試，被 `test_supervisor_tick.py` 的固定日期擋下。該檔由 #649 修改 |
| [#649](https://github.com/ajoe734/travel-ai-platform/pull/649)／`DEV-FIX-FFE34B01C7AA0E9A` | `a2038e23e34fb181e96f364dd7eafe69466d7b5e` 快速檢查失敗，Antigravity 修改中 | 看板要它等 #654 合併後再同步 `dev`。缺少 #654 時，23 項商家測試會讓它的檢查失敗 |

試合失敗記在活動紀錄 2027-01-01T07:46:03Z 的 `candidate_premerge_check_failed`：1627 項中 2 項失敗。
試合由現役版本的 `github_bus.py::integrates_cleanly_with_dev` 執行，未通過就不送出合併。

## 建議解法

需要 Supervisor 調整順序與範圍，本卡沒有代做。

1. 補 `DEV-FIX-FFE34B01C7AA0E9A` 的範圍，允許 #649 分支帶入 #654 的三個測試檔。
2. Antigravity 修好下節兩項時鐘問題，在 #649 分支執行 `git merge 59dc60af367cdb98acedc6581236ca60d7adfdbb`，不等 `dev`。
3. #649 以新 SHA 交 Claude 獨審，完整檢查通過後先合併。#654 的核准不涵蓋 #649 的新版本。
4. #654 保持原 SHA。本機模擬 #649 先合併，再併 #654 的結果是 0 衝突、0 檔差異。
   GitHub 如何處理沒有差異的 squash 合併尚未驗證，若未自動合併，由 Supervisor 判定收尾方式。

只開一個時鐘修正 PR 也解不開，因為它的檢查同樣會遇到 23 項商家測試失敗。把修正加進 #654 可行，
但會讓現有核准與完整檢查失效，也會和 Antigravity 同時修改同一檔，所以不建議。

## 擋住試合的兩項測試

兩項都在 `tools/development-orchestrator/control_plane/tests/test_supervisor_tick.py` 的 `PersistedTickProgressTests`。

| 測試 | 固定日期 | 結果 |
| --- | --- | --- |
| `test_failure_signal_reassignment_waits_for_provider_report` | 第 1057 行，報告時間為 2027-01-01T00:00:00Z，更新間隔 3600 秒 | 每次都失敗。報告已過期，不再選出 Gemini |
| `test_trim_worker_history_keeps_active_lease_under_small_cap_and_cooldowns` | 第 821 行，存活 worker 的最後活動為 2026-12-31T23:59:00Z | 30 次失敗 6 次。超過 300 秒停滯門檻後，依程式判讀，是否列為停滯取決於子程序當下有無 CPU 活動 |

**第二項不在 Antigravity 目前的修改清單。** 看板只列第 788、1058、1394 行，還需要第 821、828、839 行。
漏掉它，試合仍會偶發失敗。

隔離副本中的修正只有四行：第 1057、828、839 行改用目前時間，第 821 行改為目前時間的 60 秒前。
這只用來確認原因，正式寫法由原負責人決定。

## 驗證

都在 `/tmp` 的隔離副本執行，沒有修改任何候選分支。

| 驗收項 | 組合 | 結果 | 限制 |
| --- | --- | --- | --- |
| 重現試合失敗 | `dev` + #654 | 1627 項，1 失敗、2 略過，退出 1 | 第二項為偶發，這次未出現，另以 30 次重跑確認 |
| 確認建議解法 | `dev` + #654 + #649 + 四行修正 | 1628 項全過、2 略過，退出 0 | 主機磁碟 81%，未重跑 85% 以上的情境 |
| 確認父卡不受影響 | `dev` + #654 + #651 + 四行修正 | 1635 項全過、2 略過，退出 0 | 沒有併入 #649 |
| 第二項重跑 30 次 | 修正前／修正後 | 6 次失敗／0 次失敗 | 無 |
| 商家 23 項 | 未在本機執行 | 引用 #654 的完整檢查，`validate` 成功 | 本機系統 Python 缺 `psycopg`，收集階段即中止 |

整套測試在 `tools/development-orchestrator` 下執行，`$d` 為副本根目錄：

```bash
env -i HOME="<帳號家目錄>" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 ORCH_STATUS_ROOT="$d" \
  /usr/bin/python3 -m unittest discover -s . -p 'test_*.py'
```

`HOME` 要用帳號家目錄。Claude2 工作環境的 `HOME` 會多出 39 筆失敗，改用帳號家目錄後都消失，與候選無關。

## 父卡下一步

狀態命令拒絕本卡修改父卡（`Dispatched worker cannot mutate a different task`）。請 Supervisor 更新父卡：

- **解除條件**　#654 的商家時鐘修正與 `test_supervisor_tick.py` 的兩項修正都進入 `dev`。
- **復工**　Supervisor 以 `in_progress` 接回 Claude。Claude 在 `claude/dev-fix-92accff336a5edb2` 執行
  `git merge origin/dev`，重跑派工器整套測試與 `python3 scripts/validate_repository.py`，普通推送到 #651。
- **交審**　快速檢查通過後，以新 SHA 交 Antigravity。舊 run 53026229634 仍檢出舊的合併結果，不要重跑。

本卡只新增這份文件。本卡的 PR 也以 `dev` 為基底，同樣要等上述修正進入 `dev` 才能通過檢查。
