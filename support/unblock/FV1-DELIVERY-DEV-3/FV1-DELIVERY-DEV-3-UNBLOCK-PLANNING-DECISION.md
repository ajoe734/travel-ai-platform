# FV1-DELIVERY-DEV-3 補送候選的整合阻塞決策

2026-12-17，以 dev `a47b43dbaeecf5cc9b6ebd1ac3c0714733aab713` 核對。沿用 [#77 的指定來源報價契約](../../../specs/full_v1/booking/quote_availability.md)。[還原演練](../../../scripts/full_v1_recovery.py) 由 #76 先合入，未跟上 #77 的接單介面。無待決商業規則，無獨審退修。保留 [PR #80](https://github.com/ajoe734/travel-ai-platform/pull/80) 的通知範圍與候選 `c7590004e210d1d5d1276f4c826072b348dfbe96`。

## 決議與範圍

[復原修正 #88](https://github.com/ajoe734/travel-ai-platform/pull/88) 已合入 dev `d43d912148b2b4ea0175730555ee529de8f5d48a`。本卡 [#83](https://github.com/ajoe734/travel-ai-platform/pull/83) 以 `a1096fc2f6e20757be46a1dae22334717dc714ca` 合併該版本。復原工作已交付，剩下的是 #80 原分支的整合驗證。沿用既有契約與完整 CI，不擴大通知卡的八檔範圍。正式派送與工作完成仍由 FV1-DELIVERY 接回。

`scripts/full_v1_recovery.py` 的 `_booking_catalog` 已使用同租戶合成帳號讀取 PRICE、INVENTORY，將目錄注入 FulfillmentService，接單傳入 product_id 與人數。還原後依報價快照核對 session_id、金額與業務鍵。外部供應商使用模擬資料。

## 驗收證據

| 項目 | 依據與處置 | 結果 | 命令與版本 | 限制 |
| --- | --- | --- | --- | --- |
| 定位共同失敗 | [dev](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081253110) 與 [#80](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081549380/job/154403379550) | 均在 seed_synthetic_operations 發生 TypeError。#80 為 219 通過、1 失敗 | gh run view 對兩個 run 讀取 --log-failed，對應上列版本 | CI 未顯示完整參數錯誤，另作下列定位 |
| 契約與修復邊界 | scripts/full_v1_recovery.py:980、993 對照 [FulfillmentService.accept_order](../../../services/fulfillment/service.py) 與 QuoteCatalog.quote | 缺 product_id，多傳 session_id、unit_price_minor_units、currency、currency_scale_ref | 上列 dev 執行下方 probe，exit 0，捕獲預期 TypeError | 僅核對呼叫契約，修復後結果見下列 #88 證據 |
| #83 舊候選失敗 | [6a14fc5d599322c3addde3cfa8305768b3952e1a 的 DB job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50083751052/job/154411110074) | 215 通過、1 失敗，演練 2 步通過、1 失敗、9 略過 | gh run view 50083751052 --log-failed，演練 exit 1 | 與 #80 相同觸發點，屬 CI 失敗 |
| #88 修復 | [80f10a33 的 PostgreSQL 16 job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50086792951/job/154421955176) 及 [還原測試](../../../tests/db/full_v1_recovery/test_restore_rehearsal.py) | 216 通過、0 略過，演練 12 步全過。備份前建立一次，重啟後 UNKNOWN 先讀一次，兩次重播零寫入，租戶 B 隔離通過 | pytest tests/db -v，exit 0 | 此結果僅屬 #88 |
| #83 同步與交付 | 合併後執行報價契約測試，對 dev 僅新增本文件 | 7 通過、0 略過，文件與差異檢查通過 | a1096fc2 執行 python -m pytest tests/full_v1/ops/test_recovery_quote_contract.py -q，文件版執行 python3 scripts/validate_repository.py、git diff --cached --check，均 exit 0 | 最終 SHA、分支、PR、同版 hosted CI 實跑與略過數見本卡 handoff 和 #83 checks。未操作真實供應商或部署 |
| 父卡接回 | release 0368ab98 的 ai-status.sh 拒絕跨卡 note，沿用 apply_unblock_parent_resolution | 本卡完成時由 Supervisor 套用下方 PARENT_NEXT | ai-status.sh show FV1-DELIVERY-DEV-3，exit 0 | #80 仍待原分支補驗與獨審 |

僅在舊版 dev `a47b43d` 根目錄以專案 Python 執行，使用正式函式簽章和演練呼叫端的實際關鍵字。

```python
import ast, inspect
from services.fulfillment.service import FulfillmentService
sig = inspect.signature(FulfillmentService.accept_order)
call, = [n for n in ast.walk(ast.parse(open("scripts/full_v1_recovery.py").read()))
         if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "accept_order"]
kw = {k.arg: None for k in call.keywords}
print(call.lineno, kw.keys() - sig.parameters.keys())
try:
    sig.bind(None, None, **kw)
except TypeError as error:
    print(error)
else:
    raise AssertionError("舊版未重現")
```

## PARENT_NEXT

#88 已合入 dev（d43d9121）。Codex 請在 #80 原工作樹核對並保留 c7590004，fetch 後合併含 #88 的 origin/dev，普通推送新候選。依 specs/full_v1/delivery/resend_policy.md 重跑通知單元、文件檢查及完整 CI，核對隔離 PG 回執重連、租戶隔離、授權撤回、渠道失效、提醒版本、UNKNOWN 查核、未送達責任及還原重播。記錄通過與略過數，確認本機、遠端與 PR head 一致後交 Antigravity2 獨審。詳見 support/unblock/FV1-DELIVERY-DEV-3/FV1-DELIVERY-DEV-3-UNBLOCK-PLANNING-DECISION.md。
