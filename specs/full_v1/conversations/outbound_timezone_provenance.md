# FV1-CHANNELS-DEV-14 成交時區來源 v1

基線 dev `346e8fc756be79fa1acb1773d541a1d58583c86d`（#198）。首次交審，無前輪退修。
核對開放 PR 及基線外修改 outbound.py 的分支歷史，未見相同修補。
依 [IanaTimeZone](../../domain/common/identifiers.schema.json) 與 [多語對客文字](outbound.md) 第 2、3、5 步，
服務日期與時區由指定成交來源一併提供。共用 schema 只檢查非空字串。
即使 ZoneInfo 可讀取主機提供的檔案，也無法據此確認服務地。

在 services/conversations/outbound.py 的 prepare_reply → ORDER_TERMS → _render，
載入前拒絕最後一段為 localtime 或 posixrules 的名稱（忽略大小寫，涵蓋子目錄）。
其餘仍須通過原格式與 ZoneInfo 檢查，按來源原文呈現，無時區換算或預設值。
此檢查針對已知主機別名，來源轉接仍負責核實實際服務地與成交版本。
拒絕時回傳 None，禁止回退擬稿。FV1-CHANNELS 在送出前接回 prepare_reply，
保留正式渠道接線、執行授權、交易內重判、耐久送出及送達驗收。

## 驗收證據

實作與測試 `255c41b859b263207dbdd179511e5eb7fb0fd5e7`，交審版僅補本文。
Python 3、pytest 8.3.4。下列窄測為
`python3 -m pytest -q tests/full_v1/conversations/test_outbound_timezone_provenance.py`。
基線加入同一測試檔，退出 1（16 failed、8 passed），修正後退出 0（24 passed）。
isolated_zones 複製有效 TZif 至暫存目錄，測前清除相關快取，finally 還原 TZPATH 並清除測試鍵。
test_order_timezone 先確認每個鍵可載入。合成身分、接手狀態、訂單及精度資料，實跑存取判定與文字產生。

| 驗收項與位置 | 基線 → 修正結果 | 證據與範圍 |
| --- | --- | --- |
| _render 可載入主機別名 | localtime、posixrules、posix/localtime、right/localtime 均產生文字 → 全拒絕 | 窄測四種別名，未改主機設定 |
| prepare_reply 中文、英文 | 無擬稿及完全相符的擬稿均回傳成交文字 → 均為 None | 窄測 zh-TW、en × with_draft，16 例 |
| 有效來源時區 | Asia/Taipei 與 UTC 前後均保留 2026-12-22、TWD 2480.00、大廳、不可退款及不含餐食 | 窄測比對完整雙語文字，8 例 |
| 身分拆分、人工接手、REPLY 操作鍵 | 未變更既有判定，修正後全套 340 passed，無跳過 | `python3 -m pytest -q tests/full_v1/conversations` 退出 0 |

`python3 scripts/validate_repository.py`、`git diff --check origin/dev...HEAD` 均退出 0。
未執行資料庫、真實渠道、供應商或上線驗收。交審 SHA 的 CI 與 Antigravity2 獨審由候選流程記錄。
