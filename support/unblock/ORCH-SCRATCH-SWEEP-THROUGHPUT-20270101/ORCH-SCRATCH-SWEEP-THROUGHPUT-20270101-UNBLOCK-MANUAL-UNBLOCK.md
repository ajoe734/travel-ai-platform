# ORCH-SCRATCH-SWEEP-THROUGHPUT-20270101 解阻診斷

核對時間為 2027-01-01 09:00 至 09:20 UTC。本卡只新增這份文件，未改父卡分支、正式程式或測試，也未執行主機清理。

## 結論

父卡 [#656](https://github.com/ajoe734/travel-ai-platform/pull/656)（`34f47629a56df14f433b08b07978ef02c8f17780`）的程式沒有新的缺陷。快速檢查失敗的 27 項來自兩個原因：

| 原因 | 失敗數 | 現況 |
| --- | ---: | --- |
| `scripts/ci_select_tests.py` 的 `TEMPORARY_ONLY` 仍是舊版 `tests/conftest.py` 的校驗值 | 4 | 可以開始修。Supervisor 已於 08:05 把該檔加入父卡 `write_scopes`，尚待 Codex 更新這一行 |
| `dev` 的商家測試登入時刻已過期 | 23 | 仍阻塞。等 [#649](https://github.com/ajoe734/travel-ai-platform/pull/649) 合入 `dev` |

父卡目前寫的是等 #654 合併，這個條件已經過時。#654（`59dc60af367cdb98acedc6581236ca60d7adfdbb`）雖已核准且完整檢查成功，07:46 UTC 仍被派工器的合併前試合擋下，原因是 `test_supervisor_tick.py` 的固定日期。該檔由 #649（`DEV-FIX-FFE34B01C7AA0E9A`）修正，#649 的候選 `a0fcf8281fd5191b8bf4bea9483a3c2f588cb18b` 也已包含 #654 的完整提交。Claude 於 08:51 UTC 核准 #649，09:20 UTC 查核時完整檢查 [53115983696](https://github.com/ajoe734/travel-ai-platform/actions/runs/53115983696) 仍在執行。

因此，父卡的解除條件是「#649 進入 `dev`」，不必等 #654 本身合併。

## 實測

在 `/tmp` 的獨立副本把 `34f47629` 與 `a0fcf828` 合併，無衝突。除特別註明外，下表的「合併版」另含校驗值更新。

| 檢查 | 修正前 | 合併版 |
| --- | --- | --- |
| 九項選測 | 已合併、未更新校驗值：4 失敗、5 通過 | 9 通過 |
| 更新校驗值後，再改動 `tests/conftest.py` | 不適用 | 同樣 4 項再度失敗，選案退回完整選測，保護仍有效 |
| `test_reviewed_file_is_trusted_only_while_its_content_is_the_same` | 未跑 | 1 通過 |
| 商家 connection、rules、settings 三檔 | #656 原版：23 失敗（9、9、5）、82 通過 | 106 通過 |
| 派工器整套，命令與合併前試合相同 | 本卡未跑 | 1,638 項，退出碼 0 |

校驗值應為 `cee147481b257a14ec40e7d2229b0da27b49bc0bcb9140aa2acfb87844099c61`。#649 與 #654 都沒有改 `tests/conftest.py`，合併後此值不變。

選測命令：

```bash
python3 -m pytest -q tests/ci/test_ci_select_tests.py -k 'selection_on_the_current_repository or reviewed_file_is_unchanged'
```

重跑時有兩個環境條件：

- 商家測試需要 `db/requirements.txt` 的套件。主機的 `python3` 沒有 `psycopg`，會在收集階段失敗。
- 派工器整套測試要先清除 worker 的 `ORCH_*`、`AI_*`、`CLAUDE*` 變數，再把 `ORCH_STATUS_ROOT` 設為受測目錄。未清除時，`test_provider_permissions.py` 有 5 項失敗，清除後全過。

本卡未執行 `tests/db`、瀏覽器測試、整套非資料庫回歸，也未重測父卡的效能數據。

## 父卡接續

**Supervisor**：#649 合入 `dev` 後，將父卡恢復為 `todo`，由 Codex 接續。在那之前，父卡的 `waiting_for` 應由 Claude2 改為 #649 的負責人 Antigravity。派工器在本卡合併時會改寫父卡的 `next`，請先把下段 Codex 步驟填入本卡的 `resolved_parent_next`，以免被一般訊息取代。

**Codex**，沿用原分支與 #656：

1. `git fetch origin`，確認 `origin/dev` 已含 #649 的商家時鐘修正，再正常 `git merge origin/dev`。
2. 重讀合併後的 `tests/conftest.py`，確認仍只走訪與讀取暫存目錄，重算 SHA-256 並更新 `TEMPORARY_ONLY` 那一行。不改選案邏輯或斷言。
3. 重跑九項選測、商家三檔、`test_scratch_cleanup.py`、派工器整套與 `python3 scripts/validate_repository.py`。
4. 普通推送 #656，快速檢查成功後以新 SHA 交 Claude2 獨審。

父卡原有的效能對照、刪留逐項一致及各項保護驗收不變。

## 本卡驗收

| 驗收項 | 結果 |
| --- | --- |
| 找出父卡仍受阻的原因 | 完成，見「結論」 |
| 只做本卡範圍內的變更 | 完成，只有本文件 |
| 提交、推送與 PR 證據 | 記在本卡看板紀錄 |
| 更新父卡的下一步 | 步驟已列於上節，寫入父卡的結果記在本卡看板紀錄 |
