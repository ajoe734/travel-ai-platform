# ORCH-SCRATCH-SWEEP-THROUGHPUT-20270101 解阻診斷

首次診斷在 2027-01-01 09:00 至 09:20 UTC，10:08 至 10:22 UTC 依正式合併結果更新。本卡只維護這份文件，未改父卡分支、正式程式或測試，也未執行主機清理。

## 結論

父卡已解除阻塞。Codex 已完成原本列出的接續步驟，[#656](https://github.com/ajoe734/travel-ai-platform/pull/656) 的新候選是 `c303aea8f33b90c51a8c7ab58594d2dd7b95f716`。該版[快速檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/53121643206/job/164498034927)成功，看板於 10:17 UTC 顯示父卡為 `review`，等 Claude2 獨立審查。

前一版 `34f47629a56df14f433b08b07978ef02c8f17780` 的快速檢查失敗 27 項，來自兩個原因，都已消除：

| 原因 | 失敗數 | 解除方式 |
| --- | ---: | --- |
| `scripts/ci_select_tests.py` 的 `TEMPORARY_ONLY` 仍是舊版 `tests/conftest.py` 的校驗值 | 4 | Codex 在 `c303aea8` 更新該行，只改這一行 |
| `dev` 的商家測試登入時刻已過期 | 23 | [#649](https://github.com/ajoe734/travel-ai-platform/pull/649) 於 09:26 UTC 合併為 `ec27e74d`，[#654](https://github.com/ajoe734/travel-ai-platform/pull/654) 於 09:32 UTC 合併為 `2691206b`。父卡以 `d569238b` 合入兩者 |

## 三個版本的關係

| 版本 | 內容 |
| --- | --- |
| 隔離試合 | 在 `/tmp` 副本合併 `34f47629` 與 #649 當時的候選 `a0fcf828`，再更新校驗值。從未推送 |
| 正式合併版本 | `dev` 的 `2691206b729d31f68cca1f403f22ebb627069c38`，已含 #649 與 #654，不含父卡的修改 |
| 父卡候選 | `c303aea8`，由 `34f47629` 正式合併 `2691206b` 後更新校驗值 |

以 Git 檔案樹比對，`a0fcf828` 與 `2691206b` 內容相同（`18767ccc`）。更新校驗值前的試合結果也與父卡的合併提交 `d569238b` 相同（`026dd030`）。

## 實測

三欄都是本卡自行執行的結果。「隔離試合」是首次診斷時所跑，後兩欄是本次在各自的獨立副本重跑。

| 檢查 | 隔離試合 | 正式合併版本 `2691206b` | 父卡 `c303aea8` |
| --- | --- | --- | --- |
| 九項選測 | 更新校驗值前 4 失敗、5 通過，更新後 9 通過 | 9 通過 | 9 通過 |
| `test_reviewed_file_is_trusted_only_while_its_content_is_the_same` | 1 通過 | 1 通過 | 1 通過 |
| 再改動 `tests/conftest.py` 後重跑九項選測 | 4 失敗、5 通過 | 未跑 | 4 失敗、5 通過 |
| 商家 connection、rules、settings 三檔 | 106 通過 | 106 通過 | 106 通過 |
| 派工器整套 | 1,638 項通過，無跳過 | 1,630 項，其中 2 項跳過，其餘通過 | 1,638 項，其中 2 項跳過，其餘通過 |

- 再改動 `tests/conftest.py` 會使同樣 4 項失敗，這是預期結果，表示校驗值保護仍有效。
- 對照組 `34f47629` 原版的商家三檔為 23 失敗、82 通過。
- 兩版派工器測試相差的 8 項，是父卡新增的清理測試。
- 本次跳過的 2 項在 `test_worker_unit_cwd.py`，需要 `systemd --user`，而本次清除環境變數時也移除了 `XDG_RUNTIME_DIR`。補回後在 `c303aea8` 單獨重跑該檔，5 項全過。`2691206b` 未補跑。

`tests/conftest.py` 在 `c303aea8` 的 SHA-256 為 `cee147481b257a14ec40e7d2229b0da27b49bc0bcb9140aa2acfb87844099c61`，與 `TEMPORARY_ONLY` 所列相同。

重跑命令，在受測版本的獨立 clone 根目錄執行。`$PY` 是已安裝 `db/requirements.txt` 的 Python，主機的 `python3` 沒有 `psycopg`：

```bash
E="env -i HOME=$HOME PATH=$PATH LANG=C.UTF-8 TMPDIR=/tmp XDG_RUNTIME_DIR=/run/user/$(id -u)"
$E $PY -m pytest -q tests/ci/test_ci_select_tests.py -k 'selection_on_the_current_repository or reviewed_file_is_unchanged or test_reviewed_file_is_trusted_only_while_its_content_is_the_same'
$E $PY -m pytest -q tests/full_v1/application/test_merchant_{connection,rules,settings}.py
$E ORCH_STATUS_ROOT=$PWD python3 -m unittest discover -s tools/development-orchestrator -p 'test_*.py'
```

派工器測試要先清除 worker 的 `ORCH_*`、`AI_*`、`CLAUDE*` 變數，否則 `test_provider_permissions.py` 有 5 項失敗。上面的 `env -i` 已處理。

本卡未執行 `tests/db`、瀏覽器測試或整套非資料庫回歸，也未重測父卡的效能數據。

## 父卡接手情形

| 原列步驟 | 核對結果 |
| --- | --- |
| 合入含商家時鐘修正的 `origin/dev` | 完成，`d569238b` 的第二個父提交是 `2691206b` |
| 重算並更新 `TEMPORARY_ONLY`，不改選案邏輯或斷言 | 完成，`c303aea8` 只改該行 |
| 重跑選測、商家三檔、清理測試、派工器整套與倉庫驗證 | Codex 在交審摘要回報全過。本卡重跑的部分見上節 |
| 推送 #656，快速檢查成功後交 Claude2 獨審 | 完成，10:15 UTC 交審 |

下一步由 Claude2 審查 `c303aea8`，核准後由派工器觸發完整檢查。

審查時請留意，Codex 交審摘要引用的 `evidence.txt` 與各份日誌放在父卡工作樹的 `.artifacts/`，不在 Git 內。10:17 UTC 之後查核時，該工作樹已不存在。仍可查的依據是 #656 的驗收表與快速檢查日誌，缺少的部分需要重跑。

本卡沒有改寫父卡的 `next`，也不設定 `resolved_parent_next`。依 `tools/development-orchestrator/bin/ai_status.py` 的 `unblock_parent_resolution_fields`，只有父卡仍為 `blocked` 時，本卡完成才會改寫父卡，所以不會蓋掉目前的審查進度。

## 本卡驗收

| 驗收項 | 結果 |
| --- | --- |
| 找出父卡仍受阻的原因 | 完成，見「結論」 |
| 只做本卡範圍內的變更 | 完成，相對 `dev` 只有本文件 |
| 提交、推送與 PR 證據 | [#663](https://github.com/ajoe734/travel-ai-platform/pull/663)，候選 SHA 與檢查結果記在本卡看板紀錄 |
| 更新父卡的下一步 | 原列步驟已由 Codex 接手並完成，父卡現為 `review`，無須再寫入 |
