# FV1-BOOKING 原系統接單及付款返回 v1

以 dev `452fb0f2a9647753e849a3a6196acd330387f4ed` 的 [報價](quote_availability.md)、[授權](authorization_use.md)、[共同資源](shared_resource_dispatch.md) 及 FV1-DELIVERY 為基線。此版擴充 F05 的服務介面，供 UI-06、07 與 J-05 至 08 使用。原始 SA、UX、資料庫 migration 及通話證詞契約未改。

## 呼叫順序

1. 每次接單、同意和首次派送前，可信組裝端以當次專用 QuoteCatalog，在交易外呼叫 `refresh(tenant, product_id, price_connector, inventory_connector, now, inventory_expiry)`。任一讀取失敗清空該方案舊讀值。原有接入端亦可注入等價的本次投影。旅遊服務以 `read_confirmations(tenant, key, items, now)` 回傳 Succeeded，external_reference 須是組合鍵，source_revision 為組合版本，data 是原契約的逐項確認。其他業態沿用 read_inventory。缺值及未知名額不得當作零或有貨。
2. accept_order 保存指定來源、時間、版本、期限、計價單位、總價、適用限制和完整 terms。顯示與原單查詢沿用不可變 quote_snapshot。旅客改口使用 revise_booking。通話及文字共用 approve_consent 和原有驗證過的確認證據。旅客同意後仍須有商家政策或逐筆批准，並在同一交易消耗 AuthorizationUse、綁定根任務。派送仍須核對批准、來源、資源、授權與任務。不採用前端傳回的金額或批准旗標。
3. 已驗證的有效投影異動或原報價到期時，首送競爭 NEW，成功取消後提交撤回，再回報需要新同意。資料暫缺時拒派，保留查核機會。已送後查核只依原批准帳號與 `booking.create:<quote_id>`，不改用新目錄。
4. [booking_provider](../../../services/fulfillment/booking_provider.py) 依已核對的業態選擇寫入及查核。單房 PMS 按入住至退房前逐晚寫入，交通以 transport.reserve 按座位或車輛原單位寫入並用同操作查核，單場次沿用 create_booking。多房、共同資源、票券保留、旅遊組合分別要求 MULTI_ROOM_NIGHT、TIMESLOT_SHARED、TICKET_RESERVATION、SUPPLIER_CONFIRMATION。這些接入端須支援 booking.create 的 quote 欄位、冪等與 booking.lookup，實作 `reserve_quote(tenant, key, quote, now)` 原子接受完整條件及 `lookup_booking(tenant, key)`。禁止拆寫、先核銷或拿單場次冒充共同保留。供應商須拒絕已失效或不可滿足的條件。未提供相應能力時停在待確認。
5. PENDING 保存外部引用及查核 token，任務 WAITING。連線中斷或 UNKNOWN 先查原鍵。查詢失聯不推翻已受理證據。訂單及證據保存原帳號及正式引用。通知沿用原有計畫、補送及必要送達條件。

訂位完成需明列 `booking_confirmed`，且每項完成條件都已滿足並引用同一工作內已查驗的供應證據。
供應已確認但條件或證據缺漏時，保留原分項成功與證據，工作留在 `VERIFYING`。
後到的通知回執與補建通知計畫沿用同一判定。

通知須能連回原工作、任務及收件事件。派送前重讀任務，租戶、工作與 `business_key` 須與原任務一致。
收件事件沒有識別，或資料庫未回傳附時區的時間時，整筆交易撤回，不寫入送達證據也不發送。
已送出的嘗試留在 `UNKNOWN`，以原鍵查核，收到原回執後補記。不以新的通知或供應操作取代。

## 原金流接續

需要預付的指定方案將 payment 放在 terms 中，包含 account_id、environment（sandbox、test 或 production）、route、link_ref（核准的安全接續引用，禁止卡號、驗證碼或憑證）。不含 payment 的舊單沿用原完成條件。組裝端向 FulfillmentService 注入對應 payment_provider。服務方法由已驗證租戶的內部工作者使用。

- 原系統受理或確認後，payment_handoff 依原單交付連結引用、原途徑、金額、幣別及 `payment.capture:<order_id>`。正式金流由原系統處理。本服務不呼叫 capture。
- process_payment_return 僅接受 tenant_id、task_id、now。先核對原批准、已送任務、訂單、帳號與環境，在交易外用上述鍵查詢 payment.capture，再鎖定重驗。僅核對成功的原單全額收款可入帳。交易鎖與原單鎖防止回調重複入帳，建立 payment 與原途徑引用，保留查核事件及證據。
- 供應成立但付款未核實，Work 留在 VERIFYING，不提前交付。收款在先則保留供應查核。任一不一致保留有負責人與期限的 escalation，供應拒絕且已收款時保留 PARTIAL，不主動退款。兩者核實後只解除本流程的差異責任，續行原通知計畫。

## 驗收證據

首次交付，無前輪退修。基線的 _require_booking_source 僅准體驗，_require_single_session_write 拒絕所有共同保留，沒有金流返回入口。既有授權消耗與歷史快照沿用。下列案例使用合成來源，離線測試替換儲存 I/O。正式資料庫案例使用 tests/db/conftest.py 的 migration 與 app_role。

| 驗收 | 實作與可重跑證據 |
| --- | --- |
| 五類正常及限制，008、009 | quote_availability.py、booking_provider.py。test_quote_availability.py 與 test_original_system.py 走逐晚、兩種交通單位、共同資源爭用、票券、旅遊組合待確認及查核。test_shared_resource_dispatch.py 保留單場次拒絕。 |
| 期限、價格與改口，013、022、058 | service.py 的 revise_booking、dispatch_booking。test_quote_refresh.py、test_quote_revision.py、test_original_system.py 及資料庫 test_repricing_invalidates_unsent_even_after_price_restored。通話驗證沿用 FV1-VOICE。 |
| 授權及付款差異 | booking_authority.py、payment.py、fulfillment_repository.py。test_authorization_use.py、test_original_system.py 及 tests/db/full_v1_booking/test_payment_return.py 驗收原單、異帳號、異途徑、重複回調、先收款與先確認。 |
| 逾時、重啟、回調、補送與原單，014、028、045 | test_fulfillment_workflow.py、full_v1_booking/test_reconciliation_account_binding.py、test_webhook_account_binding.py、full_v1_delivery/test_order_delivery.py，核對原鍵與通知各自的任務。 |

實作版 `313cc0aaf61b3c02bda22d07bd4aaa00fc9f6dfa`，本機使用 /tmp/fvenv/bin/python。以下均退出 0。

- `python -m pytest -q tests/full_v1/booking --disable-warnings` 共 176 通過。
- `python -m pytest -q tests --ignore=tests/db --disable-warnings` 共 2959 通過，另有 298 subtests 通過、1327 warnings。
- `python -m pytest -q tests/db/full_v1_booking tests/db/test_fulfillment_workflow.py --disable-warnings` 無 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，0 通過、62 略過。
- `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py` 與 `git diff --check 452fb0f` 通過。未在 VM 啟動基礎設施、瀏覽器或產品服務。未執行真實供應商、收退款、旅客通知或部署。合成接入端不能證明真實供應商具有相同能力。最終版本的 CI 與審查以同 SHA 的 PR 及 handoff 為準。

前版 `723068cffb558692802fa995ca83b2ae5e0dcfe4` 的 [PostgreSQL 16 工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50592959340/job/156110697200) 執行 `pytest tests/db -v` 退出 0，819 通過、443 warnings，含收款在先、供應在先與供應拒絕三例。此版尚未包含後續改價撤回案例，不能代替最終候選的 CI。
