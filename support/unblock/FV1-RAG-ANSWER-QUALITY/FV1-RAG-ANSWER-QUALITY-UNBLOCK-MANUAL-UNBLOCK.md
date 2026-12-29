# FV1-RAG-ANSWER-QUALITY 解阻診斷紀錄

## 2026-12-29 母卡交接

`VOICE-E2E-TRAVEL-01-DEV-59` 已完成（[#516](https://github.com/ajoe734/travel-ai-platform/pull/516)，`29c31f5e4da2ae1ee18c871fd405d738ac15eb76` 已在 dev）。母卡曾因 #582 的共用選案測試失敗而 blocked。現在 `ai-status.sh show FV1-RAG-ANSWER-QUALITY` 顯示 Claude2 已接手，狀態為 `in_progress`。

Claude2 沿用 [#595](https://github.com/ajoe734/travel-ai-platform/pull/595) 的既有 [tuning 量測 52425542334，attempt 1](https://github.com/ajoe734/travel-ai-platform/actions/runs/52425542334)（`1ec274fd2842292875d8cbd44eb4ffab0cb5a2f8`）。查核時仍在執行。規格與運維說明見 `822aae7f`。依母卡 next，取得結果後沿用預先訂定的規則執行 `select_support.py`，在驗收對照填入分子、分母、誤例及退化。若未產生有效結果，記錄失敗步驟與缺件，不重送量測。

保留原交接的產品回歸條件。用正式 search 路徑驗證同條件互斥答案交換順序仍拒答，不同條件或相同答案不誤拒。固定語料，核對文字與語音引用一致，分列模擬、資料庫與正式量測證據。這些由母卡驗證。本卡沿 `helper_parent` 交接，母卡已有上述下一步，不覆寫進行中的工作。

## 兩次失敗的共同原因

兩筆均為 Repository validation 的 PR 合併結果，attempt 1、validate 第八步。下表分列分支 head 與實際檢出版本。

| PR 與日誌 | PR head | 實際檢出 | 非 DB pytest |
| --- | --- | --- | --- |
| [#582 原母卡](https://github.com/ajoe734/travel-ai-platform/actions/runs/52140417406/job/161227823980) | `7c5bf8590bc5b633e1a43f05fc7840474998dd50` | `887a7ced24af9439d502124a77c5bc4e722c672b` | 3 failed、8707 passed |
| [#584 原獨審後完整檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/52146103492/job/161245988984) | `ec3c5d25429099876285065b9c697fdd141c3619` | `87a1215cca181bfe083c3f2f0a3b3defda8b1ede` | 3 failed、8620 passed |

#582 當時兩項 DB 與兩項 browser 工作成功。#584 的 ENG-09 範例預檢及秘密檢查均成功，首個失敗子命令是 `python3 -m pytest tests --ignore=tests/db -v`（exit 1），bash -e 因而未執行前端測試。

兩份日誌第一例均為 `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository` 的 `services/billing/export.py`，去識別化錯誤為 `assert not True`。另兩例為 `tools/development-orchestrator/common.py` 和 `AGENTS.md`。`tests/voice_evidence_test.py` 匯入 `application.__main__`，檔案來源為動態，`scripts/ci_select_tests.py` 的 `select` 保守選入該測試。舊斷言要求排除，與規則相反。

共用 CI 修正已由 [#586](https://github.com/ajoe734/travel-ai-platform/pull/586)（`62d8426d3dc2ac636beb1a14bedaccf10299483e`）納入 dev。參數 `contrasted_selected` 對上述三例要求選入，其餘三例仍驗證排除。本卡正常合併 `origin/dev`（`5b2e08374b8327860599848324724a92a777f5a9`），未另改選案、產品程式或量測器。

## 重現與交付證據

| 驗收項目 | 原版與同步後的結果 |
| --- | --- |
| 重現共用失敗 | `python3 -m pytest tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository -q` 在舊 dev `7c4303f9`（原紀錄）與本次直接檢出 `ec3c5d25` 均為 3 failed、3 passed，exit 1。 |
| 分開核對第八步 | 原 head 與合併後 `6b1c647a` 分別執行 `python3 scripts/eng09_preflight.py --env-file .env.example --example`、`python3 scripts/check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`，皆 exit 0，前端各 11/11。 |
| 變更範圍 | `git diff --name-only origin/dev` 僅本文件。原作者 ajoe734（Codex2）的 #584 提交及獨審、失敗歷史保留。對照 Supervisor 專用工作區基準 `8817d0f51423e85b2d7dee305d22cb49b625bc70` 的同名未追蹤草稿（SHA-256 `5d3defb6d82f139d86823419f420acd1c227325eefc088ba44d0fec88457725e`）。草稿未署名，保留其選案解釋、兩次失敗與互斥答案回歸條件，未改動原稿。 |
| 提交與交審 | [#584](https://github.com/ajoe734/travel-ai-platform/pull/584) 沿用原分支。新版 SHA、遠端 head 與快速檢查由本卡 handoff 記錄。Antigravity2 重新獨審，首輪列全缺口。核准後由派工器對同一 SHA 觸發完整 CI，舊簽核不沿用。 |
