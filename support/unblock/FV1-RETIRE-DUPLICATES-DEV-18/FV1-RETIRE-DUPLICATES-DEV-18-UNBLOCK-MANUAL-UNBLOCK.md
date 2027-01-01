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

## #658 原失敗節點與合併後回歸

[#658](https://github.com/ajoe734/travel-ai-platform/pull/658) 原 head `100d5f09be653f9737ad9f62204127c5678ce6ba` 的 [快速檢查 53108971035](https://github.com/ajoe734/travel-ai-platform/actions/runs/53108971035/job/164458402844) 在合併版 `bf3702fde368a19169346ddf5d4672e7c3aa329a` 失敗。從日誌取出完整節點名稱，保留參數並去重。以下兩版用同一虛擬環境執行，均有 17 則警告，沒有跳過或未選項目。

| 驗收項 | 依據與位置 | 原 head 副本 → 合併版 | 命令與證據 | 限制 |
| --- | --- | --- | --- | --- |
| 商家連線 | `test_merchant_connection.py` 續期重查 7、等鎖重播 2 | 9 敗 → 9 過 | 下方同批 pytest，退出 1 → 0 | 模擬資料庫與時鐘 |
| 商家規則 | `test_merchant_rules.py` 授權查詢 7、等鎖重播 2 | 9 敗 → 9 過 | 同批共 23 敗 → 23 過 | 同上 |
| 商家設定 | `test_merchant_settings.py` 目錄、匯出、偏好各 1、等鎖重播 2 | 5 敗 → 5 過 | 同批逐節點執行 | 同上 |

`git merge origin/dev` 產生 `c0ace220f5aac2c16b4b8168f8d01aa15581e3a2`，保留原 head 與 #654 的 `2691206b729d31f68cca1f403f22ebb627069c38`。`git diff --exit-code 59dc60af HEAD -- tests/full_v1/application` 退出 0。核對三檔後確認，`test_http_entrypoint.py` 的 `managed_store` 讓登入與資料庫共用 `db.today`，`test_merchant_settings.py` 用 `transaction_time` 模擬交易內延遲並補到期邊界，`test_recovery_operations.py` 移除 2090 年替代時鐘。正式登入判斷未改。

```bash
d=$(mktemp -d)
gh run view 53108971035 --log-failed > "$d/log"
grep -oE 'FAILED tests/[^ ]+' "$d/log" | cut -d' ' -f2 | sort -u > "$d/nodes"
cut -d: -f1 "$d/nodes" | uniq -c
mkdir "$d/old"
git archive 100d5f09 | tar -x -C "$d/old"
mapfile -t nodes < "$d/nodes"
(cd "$d/old" && python -m pytest -q --tb=short "${nodes[@]}")
python -m pytest -q --tb=short "${nodes[@]}"
```

## 父卡續作

父卡 [#655](https://github.com/ajoe734/travel-ai-platform/pull/655) 已送審，任務板記錄 `review`，候選為 `7903359217bd91d84b42b808c92ea05dbd499066`。下一步由父卡原審查者獨審該版，核准後由派工器執行同版完整 CI。本卡只更新診斷，未修改父卡或重做訂退款交付。

本卡以 `python3 scripts/validate_repository.py` 靜態檢查，退出 0。新版 head 與快速檢查連結由 #658 交審紀錄綁定，待 Antigravity2 獨審及核准後執行完整 CI。本機未跑實體資料庫、瀏覽器、真實供應商或部署驗收。
