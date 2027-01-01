# FV1-RETIRE-DUPLICATES-DEV-18 阻塞診斷

2027-01-01 07:47 UTC 查核時，父卡沒有宣告相依卡，但 [#655](https://github.com/ajoe734/travel-ai-platform/pull/655) 的 [快速檢查 53106758809](https://github.com/ajoe734/travel-ai-platform/actions/runs/53106758809) 失敗，尚未鎖定候選。修正卡 DEV-FIX-9EDC5C2523458903 的 [#654](https://github.com/ajoe734/travel-ai-platform/pull/654) 已通過完整檢查，當時仍為 OPEN，尚未進入 `dev`。

## 重現與判定

`tests/full_v1/application/test_http_entrypoint.py` 的 `managed_store` 將資料庫時間固定在 2026-12-31 17:00 UTC。`test_merchant_rules.py` 以該時間加一秒或五秒作為期限。`services/application/threads.py:820` 在交易前讀取真實 UTC，因期限已過而提早回傳 401，無法測到授權查詢或等鎖後的拒絕。#654 在 fixture 內同步兩個時鐘，保留正式登入檢查。

| 驗收項 | 依據與位置 | 前後結果 | 命令與證據 | 限制 |
| --- | --- | --- | --- | --- |
| 定位快速檢查失敗 | #655 head `445fbda41a7b7cc97056ffaadf49bc5f8d086d8a`，商家規則測試第 459、160 行 | 授權查詢 7 例、等鎖 2 例均提前收到 401 | 下列 probe 第一次退出 1，9 敗、28 未選。基線同樣失敗見 #655 驗收表 | 系統 Python 缺 psycopg，改用具備相依套件的虛擬環境 |
| 確認修正邊界 | 僅在副本套用 #654 head `59dc60af367cdb98acedc6581236ca60d7adfdbb` 相對 `e391ed11` 的三個測試檔 | 同一組 9 過、28 未選 | 第二次退出 0，兩次均有 17 則警告 | 使用模擬資料庫。未執行實體 DB、瀏覽器、供應商或部署驗收 |

```bash
d=$(mktemp -d)
git archive 445fbda4 | tar -x -C "$d"
probe() {
  (cd "$d" && python -m pytest tests/full_v1/application/test_merchant_rules.py -q \
    -k 'session_expiry_during_authority or lock_wait_expiry' --tb=short)
}
probe
git diff e391ed11 59dc60af | git -C "$d" apply -
probe
```

## 父卡續作

確認 #654 已合入並更新遠端參照後，在父卡工作樹核對 #655、本機、遠端分支及候選狀態。若仍為上述未交審版本且沒有執行中的檢查，執行 `git merge origin/dev`，重跑上述 9 例、父卡訂退款 99 例與 `python3 scripts/validate_repository.py`。普通推送至原 PR，待新版快速檢查成功再交 Antigravity2 獨審。若已有新候選，先核對其檢查結果。本解阻卡只記錄診斷，未更動父卡程式或重複提交 fixture。
