# FV1-DELIVERY-DEV-3 補送候選的整合阻塞決策

2026-12-17，以 dev `a47b43dbaeecf5cc9b6ebd1ac3c0714733aab713` 核對。沿用 [#77 的指定來源報價契約](../../../specs/full_v1/booking/quote_availability.md)。[還原演練](../../../scripts/full_v1_recovery.py) 由 #76 先合入，未跟上 #77 的接單介面。無待決商業規則，無獨審退修。保留 [PR #80](https://github.com/ajoe734/travel-ai-platform/pull/80) 的通知範圍與候選 `c7590004e210d1d5d1276f4c826072b348dfbe96`。

## 修復與接回順序

1. 請 Supervisor 優先將演練相容修復交給 FV1-RECOVERY owner Codex，獨立交審。FV1-RECOVERY-DEV-2 已合併，不重開舊候選。父卡八個檔案均屬通知，不擴寫履約服務、執行 repository 或通知授權。此決策不放寬 CI。
2. 在演練來源端為 _make_recording_booking_mock 配置 tenant A 的合成帳號，參照 [fulfillment fixture](../../../tests/db/test_fulfillment_workflow.py) 的 catalog_for。交易外讀取同租戶 PRICE、INVENTORY，場次外部鍵對應 SESSION_ID，讀值涵蓋接單、批准及首次派送時點。將 QuoteCatalog 注入 FulfillmentService，accept_order 傳 product_id 和原人數，移除下表四個舊參數。僅改參數會留下空目錄，正式報價仍會拒絕。保留派送快照的 session_id 與原業務鍵。
3. 使用 hosted 隔離 PostgreSQL 執行 tests/db/full_v1_recovery/test_restore_rehearsal.py 及 tests/db/test_fulfillment_workflow.py。要求完整備份還原、跨程序 UNKNOWN 首先查核、兩次重播無重複建立、租戶 B 隔離均通過。不得略過失敗案例或改為直接插入成功結果。
4. 修復進 dev 後，父卡 owner 核對 #80 head，針對含修復的最新合併結果重驗 db-repository-tests（含通知與還原），再交 Antigravity2 獨審。若須同步，依分支規範產生新候選並重跑同版 CI 與審查。正式派送及工作完成仍由 FV1-DELIVERY 接回。

## 驗收證據

| 項目 | 依據與處置 | 結果 | 命令與版本 | 限制 |
| --- | --- | --- | --- | --- |
| 定位共同失敗 | [dev](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081253110) 與 [#80](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081549380/job/154403379550) | 均在 seed_synthetic_operations 發生 TypeError。#80 為 219 通過、1 失敗 | gh run view 對兩個 run 讀取 --log-failed，對應上列版本 | CI 未顯示完整參數錯誤，另作下列定位 |
| 契約與修復邊界 | scripts/full_v1_recovery.py:980、993 對照 [FulfillmentService.accept_order](../../../services/fulfillment/service.py) 與 QuoteCatalog.quote | 缺 product_id，多傳 session_id、unit_price_minor_units、currency、currency_scale_ref | 上列 dev 執行下方 probe，exit 0，捕獲預期 TypeError | 僅核對呼叫契約，修復後 DB 待驗 |
| 父卡接回 | release 0368ab98 的 ai-status.sh note 跨卡遭拒，已寫本卡 progress | 請 Supervisor 於合併套用下方 PARENT_NEXT，透過 apply_unblock_parent_resolution 更新父卡 | ai-status.sh show FV1-DELIVERY-DEV-3 及本卡 progress，exit 0 | 尚未直接更新父卡，避免對舊整合結果重送 |
| 文件交付 | 僅新增本紀錄，提交、推送及 PR 由本卡 candidate_sha、candidate_branch、pr_url 追溯 | 文件及差異檢查通過 | python3 scripts/validate_repository.py、git diff --cached --check，exit 0 | 無產品改動，本輪未啟動 PG、真實供應商或部署 |

在上述 dev 根目錄以專案 Python 執行，使用正式函式簽章和演練呼叫端的實際關鍵字。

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

PR #80 保留 c7590004。請 Supervisor 將 scripts/full_v1_recovery.py 的合成 QuoteCatalog 與 product_id 遷移派給 FV1-RECOVERY owner Codex，隔離 PG 還原通過並合入 dev 後重驗 #80 的最新整合結果，再交 Antigravity2 獨審。詳見 support/unblock/FV1-DELIVERY-DEV-3/FV1-DELIVERY-DEV-3-UNBLOCK-PLANNING-DECISION.md。
