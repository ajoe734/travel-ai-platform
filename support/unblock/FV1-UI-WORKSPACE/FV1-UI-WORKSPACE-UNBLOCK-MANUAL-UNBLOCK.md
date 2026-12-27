# FV1-UI-WORKSPACE 解卡診斷

- 診斷時間：2026-12-27
- 依賴 `FV1-APP-SINGLE-ENTRY`：已 done，merge `f1ac4169`（PR #572），已在 `origin/dev`。依賴不是卡點。

## 剩餘卡點
父卡 `FV1-UI-WORKSPACE` 的實作候選 `e54ca992`（PR #576，分支 `antigravity/fv1-ui-workspace`）已清完 write_scopes 內缺口。
但 `db-repository-tests` 的 `tests/db/full_v1_execution/test_thread_lease.py::test_workbench_confirmation_cannot_rebind`
使用 `stores` fixture（預設 VIEWER），須補 `grant_proposal_operator(admin_database_url, **scope)` 才能通過。
該檔存在於 `origin/dev`，但不在父卡 `write_scopes`（目前僅含 `tests/db/full_v1_execution/_helpers.py`），所以 owner 不能改，卡在 scope。

## 需要的動作（Supervisor / Chairman，owner 無權改 write_scopes）
1. 把 `tests/db/full_v1_execution/test_thread_lease.py` 加入 `FV1-UI-WORKSPACE` 的 write_scopes。
2. 父卡 owner 在該測試補 `grant_proposal_operator(admin_database_url, **scope)`，推送新 SHA 後重新 handoff 給 Claude 審查。

## 驗證狀態
本卡只做診斷與文件，無程式變更；未執行 DB／瀏覽器／CI（本機無 PG，不得啟動伺服器）。
