# FV1-BOOKING-DEV-3 指定來源報價與可售性 v1

原卡 FV1-BOOKING 從 [FulfillmentService](../../../services/fulfillment/service.py) 接回。基線 dev `8a819a3` 含指定的 `c48a0d9`、#37 的需求變更案例及 #53 的批准投影，已合併至 `d365840`。本卡不變更原卡的候選、外部驗收、執行授權或供應商寫入流程。

## 接入與交易邊界

- 服務端以同租戶、確切方案鍵配置 [QuoteCatalog](../../../services/fulfillment/quote_availability.py)。Product 分別指定價目和庫存的來源、帳號與外部鍵，包含幣別、精度及該方案的計價與容量條件。日期、房型、班次或方案不同時要選取對應的方案與價目。不得由模型、網頁、一般文件或旅客自行填入指派、讀值或時間。
- 接入端先在交易外呼叫 read_offer、read_inventory，依 Connector 的帳號及能力讀回合成供應商報價與各業態庫存。依 [SourceRef](../shared/contract.schema.json) 保存 ACTIVE、店別 scope、取得時間、用途及版本。無原生庫存版號時使用完整讀值雜湊，與供應商的原生價格版號分開。庫存截止時間由可信接入端按來源有效期設定。旅遊服務須由指定整合端交付有版號的確認清單，單有供應商報價不能推定已確認。
- 每次接單、同意及首次派送前，由組裝端提供現行投影。查詢失敗或來源撤回須移除該讀值。跨程序重啟須重新注入，空目錄拒絕接單或首次派送。投影只供本次判定，不持有耐久工作狀態，也不保留名額。既有 UNKNOWN 仍依原業務鍵查核。
- 在租戶交易中呼叫 accept_order，傳入 product_id、party_size 及既有案件、主體與期限。舊單價、幣別、精度及 session_id 輸入已移除。查無指定來源、來源不符、缺價、讀值在未來、庫存不足或未知、已屆截止時拋出 Unavailable，發生在第一筆寫入之前。以決策、價目、庫存及個別限制的最早期限寫入快照與決策，到期瞬間失效。
- quote_snapshot.content 與批准展示共用計價單位、總價、來源依據及資源明細。首次送出前驗證批准與請求雜湊、來源投影及帳號。既有 booking.create 寫入器只支援體驗場次。其他業態到報價與待決策為止，缺少相應寫入器時拒絕批准派送。電話覆誦仍需另滿足 FV1-VOICE 的條款與證詞要求。
- 已接受後改口使用 revise_booking，傳入同案舊 Work 和 task、修訂方案與人數。沿 cancel_booking 的 NEW 版本條件競爭，撤回成功才追加批准撤回，另建新報價等待新接受。替代方案不可售時仍須提交撤回，replacement 為空。舊快照、訂單與批准原文保留。已送或 UNKNOWN 不能走此路徑。

| 業態 | 指定讀值與計價 |
| --- | --- |
| 住宿 | PMS 逐晚檢查入住日起至退房日前的房數及房間入住上限，以房晚數計價 |
| 交通 | 指定班次按人查座位，包車按車數查車輛並限制載客人數，不跨單位挪用 |
| 體驗 | 場次及每項共同資源各以容量減已訂量，均須容納全團，按人計價 |
| 票券 | 對照場域、有效期限和剩餘可用次數，每人一次，不核銷 |
| 旅遊服務 | 每個必要分項均有確認、版本、足額及有效期，採指定的每人組合價 |

## 驗收紀錄

程式及測試版 `b4d154c67741ef1f3f3f9b6bf4218d812ddc434d`，最終文件版與同版 CI 由原任務 handoff 和 PR 記錄。下列本機命令均退出 0。測試只使用合成 Connector，離線案例替換儲存 I/O。

| 觸發／驗收 | 依據、重現與結果 |
| --- | --- |
| 單價衝突、未知庫存 | 在 `8a819a3` 將三個 repository 換成 Mock，create_work 回傳 revision 1。以 SupplierMock 的 tour 版 v1、單價 100000 TWD，ExperienceReservationMock 的 tour 容量依序 8、None，呼叫正式 accept_order，兩人、傳入單價 1。兩次 create_quote_snapshot 總額均為 2，各建一次決策。新版 test_price_is_read_only_and_bound_to_consent 拒絕舊參數，正式總額 200000。test_session_and_shared_capacity 驗證未知時零寫入。 |
| 五類容量、來源與期限 | [test_quote_availability](../../../tests/full_v1/booking/test_quote_availability.py) 逐項測正常及受限情境、跨租戶、錯誤帳號或資源、文件、缺價、過期與版本不符。 |
| 修訂、接受與未送意圖 | [test_quote_revision](../../../tests/full_v1/booking/test_quote_revision.py) 驗證新決策、舊意圖取消、來源異動、批准前轉未知與已送查核。連同原批准投影，`python -m pytest -q tests/full_v1/booking` 93 passed。加入 tests/connector_contract_test.py 共 134 passed、7 subtests passed。 |
| 資料庫及歷史快照 | `python -m pytest -q tests/db/test_fulfillment_workflow.py` 本機無 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，實跑 0、略過 19。[隔離 PostgreSQL 16 工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50077790745/job/154390006306) 在前版 `39000e17d3d05fe5c85bfac21b84845155d43915` 以正式 migration 跑 tests/db，178 passed，含 fulfillment 19 passed、0 skipped。test_revision_preserves_quote_and_revokes_unsent 查回批准失效、舊快照及訂單不變。其後補強價格版號、證據及集合型別檢查，同版結果另見 PR。 |
| 儲存庫 | `python3 scripts/validate_repository.py` 通過。未執行真實訂位、付款、通知、上線或原卡外部驗收。 |

## FV1-BOOKING-DEV-4 同版重讀 v1.1

基線 `a47b43dbaeecf5cc9b6ebd1ac3c0714733aab713` 含 `5be7dcd2`。FV1-BOOKING 從 FulfillmentService 的 approve_consent 與 dispatch_booking 接回，兩者共用 _revalidate_quote。依 [批准契約 §3](../../../docs/sd/authorization-and-approval.md) 及 [ADR 0003](../../../docs/adr/0003-immutable-approval-and-reservations.md)，保留接單時展示的完整報價，批准、quote_hash 及 request_hash 仍涵蓋原始觀測時間。既有快照無須轉換。

QuoteCatalog.matches_snapshot 先以原決策期限和當次時間重新執行 quote。兩個來源各自須通過指定來源、帳號、版本、證據、容量和期限檢查，觀測時間不得早於各自原快照或晚於現在。組裝端仍須提供本次有效投影。僅在比對執行內容時排除 price_source.observed_at 與 inventory_source.observed_at，其餘欄位依 canonical JSON 逐位元組比較。即使最早截止時間相同，單一來源延長期限、改版、換證據或改變仍足額的庫存也不能沿用批准。若需改單，依前述 revise_booking 另取接受。已送出的 UNKNOWN 沿原鍵查核。

### 驗收紀錄

下表使用合成 Connector 與替換儲存 I/O 的正式服務入口。重現版 `418f148be2ba99ca4f0734927111b2fd54be30db` 保留基線產品碼。修正版 `d9ca4dff8a79b7821941020a4d1f26c229751792` 的最終文件提交及 CI 由本卡 handoff、PR 記錄。

| 觸發與驗收 | 依據、命令、結果與限制 |
| --- | --- |
| 同版重讀、原始快照與雜湊 | [test_same_revision_after_restart](../../../tests/full_v1/booking/test_quote_refresh.py) 於 00:00、00:05、00:06 UTC 讀取。舊版執行 `python -m pytest -q tests/full_v1/booking/test_quote_{refresh,revision}.py` 退出 1，30 通過，批准與首次派送各誤拒一次。修正後兩例通過，重啟空目錄先拒派，補齊來源後只建立一次，原展示、批准、請求與期限不變。 |
| 撤回、錯帳號、金額、容量、版本、證據與期限 | 同檔 test_refresh_cannot_change_consent 在批准和派送各驗 12 種變動，均無外部寫入。原有到期瞬間、改版與新決策案例保留。 |
| 重啟與 UNKNOWN | [test_unknown_cannot_be_unsent_or_replayed](../../../tests/full_v1/booking/test_quote_revision.py) 逾時後重建服務，拒絕重送，原鍵查核一次。以上 `python -m pytest -q tests/full_v1/booking` 119 通過，加入 tests/connector_contract_test.py 共 160 通過。`python -m pytest -q tests --ignore=tests/db` 854 通過，均退出 0、略過 0。 |
| PostgreSQL 與外部邊界 | 本機 `python -m pytest -q tests/db/test_fulfillment_workflow.py` 退出 0，未設資料庫 URL，0 通過、19 略過。[隔離 PostgreSQL 16](https://github.com/ajoe734/travel-ai-platform/actions/runs/50087181805/job/154423339247) 正式 migration 及 fulfillment 工作流程 19 通過、0 略過。整體 `pytest tests/db -v` 退出 1，215 通過、1 失敗、0 略過。還原演練 scripts/full_v1_recovery.py 的 seed_synthetic_operations 仍用舊 session_id 等參數，基線產品碼亦失敗，另由 [PR #88](https://github.com/ajoe734/travel-ai-platform/pull/88) 處理。未操作真實供應商、授權、付款、通知或上線，原卡外部驗收保留。 |

### PR #91 還原演練回歸

[候選 ec8b3f50 的隔離工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50087525421/job/154424567200) 在 seed_synthetic_operations 發生 TypeError，退出 1，215 通過、1 失敗、0 略過。合入 #88 的 `d43d912` 後，scripts/full_v1_recovery.py 以 _booking_catalog 接入指定來源，移除接單舊參數。本卡未改動還原程式或訂位批准邏輯。

合併版 `3f600944a97b7faebd84d130452ef1f61d1d384a` 執行 `python -m pytest -q tests/full_v1/booking tests/full_v1/ops/test_recovery_quote_contract.py tests/connector_contract_test.py`，167 通過、0 略過。前述本機 fulfillment 資料庫命令仍為 0 通過、19 略過，`python3 scripts/validate_repository.py` 通過，三項均退出 0。最終文件版的隔離資料庫與還原演練結果以 PR #91 同版 CI 及本卡 handoff 為準。

## FV1-APP-SINGLE-ENTRY 受管詢價、訂位與背景查核 v1.2

基線 `54087340`。受管與隔離演練共用 `services/application/booking.py:Booking` 及
`services/application/offers.py` 的 `BookingRoute`、`refresh`：每次報價、確認、核准與首次派送前
均於交易外重新讀取指定來源，並在短交易內重核案件、帳號、需求版本、期限及授權快照。
已送出的 `EXECUTING`／`WAITING`／`UNKNOWN` 與 `payment-lookup` 改由 `Application.run_worker`
依原業務鍵查核，不因報價過期或來源變更而重送。
