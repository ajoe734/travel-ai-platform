# FV1-CHANNELS-DEV-15 對客成交金額欄位 v1

沿用 [對客文字](outbound.md) 第 2 至 5 步與 [共用 Money](../../domain/common/money.schema.json)
的 `$defs.Money.required` 和 `additionalProperties: false`。首次開發，無前輪退修。
基線 dev 為 `8426145662a98083483243e439989342235811b1`。

`services/conversations/outbound.py` 的 `prepare_reply` 取得當下可見且歸屬相符的
`OrderTerms` 後，經 `_render` 呼叫 `_price`。`total` 必須為 Mapping，鍵集合恰為
`amount_minor_units`、`currency`、`currency_scale_ref`。轉接端須保留完整 Money，
不得先濾掉未知欄位。欄位不符時在查精度前回 None，沿呼叫鏈停止輸出，即使擬稿與舊版文字一致也不回傳。
合法值仍依幣別和設定版本查精度，以整數字串格式化。無單號客訴不進入成交路徑。

母卡 FV1-CHANNELS 接回正式訂單及精度來源、發送與重試前的權限重判、耐久 outbox 和送達證據。
本卡僅使用合成來源執行正式回覆判定，未執行資料庫、瀏覽器、真實供應商、發訊或部署。

## 驗收紀錄

A 為基線加測試 `077bd09cacf180bd9e0cc402f56e58aa9418ba2c`，
B 為修正 `a9947c0b5f221812ccc3df12a1bb4653b936d951`。以下測試路徑相對於
`tests/full_v1/conversations/`，本機 pytest 8.3.4，無略過。

| 觸發情境 | 原始碼與案例 | A → B | 證據與限制 |
| --- | --- | --- | --- |
| 多欄仍輸出及擬稿回退 | `_price`、`test_outbound_money_contract.py::test_extra_field_blocks_text_and_matching_draft` | 加入 amount 或 internal_note，有無同文擬稿皆輸出 USD 0.07 → 四例皆 None | 1，未發送 |
| 缺任一欄 | `_render`、`test_missing_field_blocks_text_and_matching_draft` | 三例均維持 None，含同文擬稿 | 1，合成成交來源 |
| 完整唯讀 Mapping | `_price`、`test_mapping_uses_versioned_precision` | 中英文均維持 JPY 7、USD 0.07、KWD 0.007，過期版本拒絕 | 1，合成設定 |
| 撤權與無單號客訴 | `prepare_reply`、`test_outbound_revocation.py` 與 `test_unverified_complaint_without_order` | 八例持續通過 | 2、3，未驗跨程序 |
| 舊測試與契約衝突 | `test_outbound.py:41-49::test_only_public_text` | 私有欄位混入 total 仍輸出 → 第 45 行收到 None，舊斷言失敗 | 2、4，待 Supervisor 擴充寫入範圍 |

1. `python -m pytest -q tests/full_v1/conversations/test_outbound_money_contract.py --tb=short`，A 4 失敗、9 通過（退出 1），B 13 通過（退出 0，省略 --tb=short）。
2. `python -m pytest -q tests/full_v1/conversations/test_outbound_revocation.py tests/full_v1/conversations/test_outbound.py -k 'revocation or unverified_complaint_without_order or only_public_text'`，A 9 通過（退出 0），B 8 通過、1 失敗（退出 1，加 --tb=line），均 36 未選。
3. 同上移除 `or only_public_text`，B 8 通過、37 未選（退出 0）。
4. `python -m pytest -q tests/full_v1/conversations --tb=short`，B 352 通過、1 失敗（退出 1）。
5. `python3 scripts/validate_repository.py`，B 通過 12 原檔、736 本機文件連結、5 段 JavaScript（退出 0）。

待納入 `tests/full_v1/conversations/test_outbound.py` 後，將混入私有欄位的案例改驗拒絕，
以合法三欄資料保留原雙語與擬稿比對，重跑渠道全套及靜態檢查再交 Antigravity2 獨審。

### 舊案例拆分前核對

在已推送的 `4239368dfa408db43d553e8c17ab1ed99bd589c4` 使用 pytest 9.2.0 重跑。
`git diff HEAD 4683126475fefa114519662201d1a27ad571955c -- tests/full_v1/conversations/test_outbound.py`
無差異，最新檢查的 dev 也有同一斷言。第 4 項改用 `--tb=line` 仍為 352 通過、
僅第 45 行失敗（退出 1）。第 5 項通過 12 原檔、738 本機連結與 5 段 JavaScript（退出 0）。
`python -m pytest -q tests/full_v1/conversations/test_outbound{_money_contract,_revocation,}.py -k 'money_contract or revocation or unverified_complaint_without_order'`
在 Bash 下 21 通過、37 未選（退出 0）。

另以 `python -` 在記憶體用 `runpy.run_path` 載入 `test_outbound.py`，每個語系各從
`reply.__wrapped__()` 取得新參數，直接呼叫正式 `prepare_reply`。原始 TERMS 無稿與同語稿均回傳對應
ZH 或 EN，異語稿回 None。再依舊案例第 41 至 44 行混入全部六個私有欄位，無稿與同語稿均回 None。
兩語各五項斷言通過（退出 0）。這項探查確認拆分邊界，舊測試仍待納入範圍及修改。
