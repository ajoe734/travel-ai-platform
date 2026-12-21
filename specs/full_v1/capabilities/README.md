# FV1-CAPABILITY 逐帳號能力與合成來源 v1

## 官方 adapter 注入邊界（FV1-CAPABILITY-PROVIDERS）

`connectors.providers.ControlledProviderAdapter` 是 PMS、OTA、支付、供應商與通知
正式介面的共用邊界，不內建品牌、SDK、URL、憑證或預設付費權限。部署端先以
`ProviderAdapterConfig` 記錄 tenant／店點／來源帳號／環境／契約與官方 API 文件引用，
並注入該品牌的 `ProviderTransport`；未選定品牌、缺官方文件或未注入 adapter 時一律以
`ProviderNotConfiguredError` 停止，`provider_status()` 保留可交回導入流程的停用原因。

實際操作仍逐一走 `CapabilityDescriptor` 的技術支援、帳號授權、商家同意、營運可用性及
read/write side effect gate。`ProviderAccount` 的 tenant、store、account、environment 與
驗證版本會在每個 `provider_status`、query、dispatch、reconcile 入口重新核對；未選定或
未注入時，逐帳號檢查與收據的 `gaps` 會保留停用原因，不能得到 `READY`。寫入還要求已驗證的
idempotency 及 descriptor 指定、可呼叫的 lookup；production 必須以同一
account/environment/API version/checked_at 的 verification 明確標示 `production_enabled`。
`PENDING` 與 `UNKNOWN` 只可用原 business key 和指定 read capability 呼叫 `reconcile()`，
不能重送 create/refund。
dispatch 在 transport I/O 前以 lock 寫入 `UNKNOWN` intent；timeout、程序接手與外部結果不明
都保留該原鍵供查核。僅 `FAILED(retryable=True, NOT_APPLIED)` 可用完全相同 payload 重派；
`REVERSED`、不可重試失敗、`PENDING` 及 `UNKNOWN` 都固定原紀錄。查核取得外部 reference 後
會更新 intent 的 correlation reference。`IdempotencyStore.snapshot()` 在 lock 內只擷取獨立
records，`from_snapshot()`／`restore()` 一律建立本程序新 `RLock`，而 `IdempotencyStore.__reduce__`
也只會交接 snapshot 並於接收端重建鎖；因此 restart／spawn 演練只交接 tenant、store、帳號、原鍵、
hash、結果及計數，不會傳遞程序鎖。這個 SDK ledger 是 process-level
合成測試防線，不是正式持久帳本；正式帳本、憑證與每次 provider I/O evidence 仍由 execution/onboarding
的受控環境保存。能力收據維持
`SIMULATION` 且去識別，不能啟用 production。

`tests/full_v1/connectors/test_controlled_provider_adapter.py` 以合成 transport 驗證未選定/未注入
停用、撤權再恢復後先查核、限流、timeout、PENDING、UNKNOWN 原鍵查核、重啟共享 ledger、退款
不重派與 payload/tenant/store 衝突；它沒有呼叫真實供應商。五類服務的
容量語意仍各自由 room-night、場次、交通、票券與供應商 adapter 宣告，禁止以此泛用邊界
壓成單一庫存模型。

### 類別／服務類型可用性矩陣

下表是 adapter 邊界的可選性清冊，不是品牌、帳號或 API 權限的聲稱。每一格皆維持
`UPSTREAM_PROVIDER_SELECTION_REQUIRED`，直到導入流程記錄官方文件、選取帳號、逐操作驗證與
商家同意；production 還必須取得 production verification。`ControlledProviderAdapter.query()`
用於 quote、availability 與無副作用 read-back，write/reconcile 則各自要求對應 descriptor。

| provider 類別 | 住宿房晚 | 活動場次 | 交通座位 | 票券核銷 | 餐飲預約 |
| --- | --- | --- | --- | --- | --- |
| PMS | 可注入；ROOM_NIGHT | 未選定 | 未選定 | 未選定 | 未選定 |
| OTA／渠道 | 可注入發布/讀回 | 可注入發布/讀回 | 可注入發布/讀回 | 可注入發布/讀回 | 可注入發布/讀回 |
| 支付 | 原單付款/退款可注入 | 原單付款/退款可注入 | 原單付款/退款可注入 | 原單付款/退款可注入 | 原單付款/退款可注入 |
| 供應商 | 可注入報價/確認 | 可注入報價/確認 | 可注入報價/確認 | 可注入報價/確認 | 可注入報價/確認 |
| 通知／轉接 | 可注入讀取/送達/轉接 | 可注入讀取/送達/轉接 | 可注入讀取/送達/轉接 | 可注入讀取/送達/轉接 | 可注入讀取/送達/轉接 |

### 本卡交接證據

| Finding／驗收項 | 原始碼依據與修改位置 | 合成重現 → 結果 | 命令與結果 | 未驗項／限制 |
| --- | --- | --- | --- | --- |
| `capability_scope` | `ControlledProviderAdapter._require_scope/_require_verified`、`dispatch/query/reconcile`、`IdempotencyStore._key` | review baseline `4c9f34f092c03659ce05b0b7752a2d4b830ace33` 的共享帳號跨店點同 key 會重用／覆寫紀錄；本候選將 `store_id` 納入 key，兩店可各自 dispatch 與 reconcile。`PRODUCTION`、`prod`、`staging` 皆在帳號建構時拒絕；production proof 僅接受 literal `True` | `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests/full_v1/connectors tests/connector_contract_test.py`：97 passed、22 subtests passed，exit 0 | 未取得任何真實帳號、API 文件選用或商家同意；production 未啟用 |
| `adapter_results` | `controlled.py` injected `ProviderTransport`、`IdempotencyStore.begin_dispatch/update_result`、`ControlledProviderAdapter.reconcile` | `f417955` timeout 無 ledger 且會二次 dispatch；後續修正版 pre-I/O UNKNOWN intent、PENDING/UNKNOWN convergence、`REVERSED` refund 與 payload 變更皆不重派。本候選另證明 write capability 暫停／撤權後，仍只透過 active 的指定 READ lookup 回查，新的 write 仍受阻 | 同上；`test_controlled_provider_adapter.py` 合成 transport 直接覆蓋 timeout、restart、PENDING、refund、read query、跨店隔離與撤權回查 | transport 是合成邊界；未測真實 PMS/OTA/支付/供應商/通知端點，亦未測真實（非合成）partial-success payload |
| `provider_ledger` | `capability_receipt.py`、`ProviderAccount`、`provider_status(tenant_id, store_id)`、`IdempotencyStore.snapshot/restore/__reduce__`；本文件 SIMULATION 限制 | #305 的 spawn 曾嘗試傳遞 `RLock` 而失敗；修正後直接 pickle ledger，並以 `ProcessPoolExecutor(spawn)` 傳遞 recovery 的 booking/OTA mock `._store`，在接收端核對 key/hash/status/count。既有兩個 booking/refund UNKNOWN ledger 回歸仍核對 tenant/store/原鍵/hash/UNKNOWN、異內容拒絕與同鍵並行只派送一次。 | `/tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider -q tests/full_v1/connectors tests/connector_contract_test.py`：100 passed、22 subtests passed，exit 0；`python3 scripts/check_secret_hygiene.py`、`git diff --check origin/dev`：exit 0 | SDK ledger 僅 process-level；正式持久 receipt、通知恢復與逐操作 production evidence 交 execution/onboarding 與 VOICE-E2E-TRAVEL-01 |

完整非 DB 合成回歸：`/tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`
在 Python 3.12 環境得到 `3356 passed, 407 subtests passed`（1390 warnings，exit 0）。資料庫、瀏覽器、
真實供應商與上線驗收未執行；本卡不持有真實帳號、文件選用或商家同意。

依據 [SD 外部核對契約](../../../docs/sd/connector-result-and-reconciliation.md)、
[ADR 0002](../../../docs/adr/0002-external-results-and-evidence.md) 及
[Full V1 驗收](../../../docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)。
本輪 review baseline 為 `4c9f34f092c03659ce05b0b7752a2d4b830ace33`；本輪候選的完整 SHA 以同一 task 的 handoff machine truth 為準。本次是針對 F4、F5(b)、F6 的退修，不以舊候選的綠燈代替本候選驗證。

## 帳號與操作

在可信任的測試設定建立 `MockAccount(tenant_id, account_id, checked_at, contract_version, environment, api_product_version)`。
每個帳號與來源共用同一個 mock 實例，模擬期間保留該實例。環境只接受 sandbox、test。
沿用 ENG-04 的 `Connector.describe_capability`、`ensure_capability`、`OperationResult` 與
`IdempotencyStore`。帳號與契約版本由實例綁定，逐操作的驗證紀錄含 API 版本、時間及合成證據參考。
`production_enabled` 固定為 false。舊 ENG-04 無帳號 fixture 仍無驗證紀錄，供原測試相容使用。
舊房晚及場次的查詢沿用實例綁定，呼叫端須先依 tenant 選取帳號。

`configure` 分別模擬 support、authorization、consent、health。任一條件不符或查核能力失效，
寫入前拋出 `CapabilityUnavailableError`。唯讀帳號停用對應寫入，讀取仍依自身權限判定。
新模擬器的每個寫入操作有獨立的 `<operation>.lookup` 權限。
`set_rate_limit(operation, True)` 讓新寫入取得可重試的 RATE_LIMITED，沒有扣量或派送。

| 來源與類別 | 操作與限制 |
| --- | --- |
| PmsNightlyMock、ExperienceReservationMock | availability.read、booking.create、booking.lookup。房晚採入住含、退房不含，逐晚皆須足夠。場次按人數扣量。缺值為 None，明確零才是無餘量。 |
| OtaDelayedPublicationMock | publication.update、publication.read。核對檢查帳號範圍及 token，終態不可改寫。 |
| TransportMock | availability.read、transport.reserve。每班次 seats 與 vehicles 各自扣量，車輛數無法推算座位數。 |
| TicketMock | ticket.issue、ticket.read、ticket.redeem。按場域、失效時間和剩餘次數檢查，可部分核銷。 |
| SupplierMock | quote.read 取回金額最小單位、幣別、版本和期限。supplier.request 須帶原版本。聯繫後等待 respond，版本變更或逾期需重新詢價。 |
| PaymentMock | payment.capture、refund.create。依原訂單和付款參考退款，沿用原途徑、幣別，累計不超過付款。 |
| MessagingMock | telephone、web_voice、audio_message、text_message 各有 read、send、send.lookup。前兩者支援 transfer 及查核，後兩者明列不支援。受理後等待 receipt。 |

新模擬器的寫入以 tenant、account、environment、operation、business key 查重。
同鍵異內容拋出 `BusinessKeyConflictError`。同鍵同內容只取既有結果。
`lost=True` 模擬來源已處理但回應遺失，保留 UNKNOWN。以 `lookup(tenant_id, operation, key)`
讀回同一筆來源結果和證據。已派送但查詢延遲時指定 `visibility_delayed=True`，保留上次已知狀態。
從未派送的本地鍵拋出 KeyError。供應商與渠道回覆是測試用來源事件，查核本身不觸發回覆。
模擬資料及冪等紀錄僅存於記憶體，沒有跨程序復原保證。

## 驗收與證據

程式及測試版本 `e4f400aead4d6616917b35d085058b8a8adb9e00`，交接提交僅另附本文件。
下表測試位於 [test_capabilities.py](../../../tests/full_v1/connectors/test_capabilities.py)，
原始碼位置相對於 [connectors/mocks](../../../connectors/mocks/)。
基線以空庫存分別呼叫 `ExperienceReservationMock({}).query_availability("missing")`
及 `PmsNightlyMock({}).query_availability("missing", date(2026,1,1), date(2026,1,2))`，兩者都回零。
其他新能力在基線無對應入口，無舊版失敗測試可比。

| 驗收項 | 原始碼及驗證案例（test_ 前綴省略） | 實際結果 | 未驗範圍 |
| --- | --- | --- | --- |
| 五類限制，008、009、021、036 | pms_nightly、experience_reservation 的 query_availability；services 的 reserve、redeem、quote、request、respond。nights_and_sessions、seats_vehicles、ticket_partial、supplier_requires | 缺值改回 None，寫入拒絕且不扣量。分開扣座位、車輛及核銷次數。價格變更、過期、尚待回覆均不能取得確認成功 | 未驗 UI、旅客同意及排程 |
| 四態與例外，028、031、032 | account.configure、operations._dispatch、ota_delayed_publication.reconcile。independent_gates、account_evidence、payment_restore、supplier_requires | 唯讀仍可查詢。限流無副作用，失權先拒絕。授權恢復及可見性延遲保留 UNKNOWN，查核才更新。PENDING 可收斂成功或明確失敗 | 未接真實帳號及外部審核 |
| 同鍵與證據，028、032 | operations.lookup、channels.PaymentMock。bound_booking、same_key_scoped、seats_vehicles、ticket_partial、payment_restore | 並行重試只扣一次，內容衝突拒絕。隔離 tenant、帳號與環境，查回原結果，退款受原付款限制 | 未驗 DB、重啟與真實金流 |
| 渠道分列，059 | account.MockAccount、channels.MessagingMock。voice_capabilities、account_evidence | 語音逐操作證據分離，音訊留言無法轉接，送出與送達分開，正式環境拒絕建立 | 未接電話、網站語音或訊息供應商 |

本機 Python 3.12.3、pytest 8.3.4，依 db/requirements.txt 安裝依賴。下列命令退出碼均為 0。

- `python3 -m pytest -q tests/full_v1/connectors tests/connector_contract_test.py` 通過 54 項，含原有 41 項。
- `python3 -m pytest -q tests --ignore=tests/db` 通過 213 項，288 則警告。此數量已含上述測試。
- `python3 scripts/check_secret_hygiene.py`、`python3 scripts/validate_repository.py` 及 `git diff --check origin/dev` 通過。

僅驗證連接器的合成情境。未執行資料庫、瀏覽器、真實供應商或上線驗收。候選 SHA、PR、獨立審查與 hosted CI 依原任務的 candidate lifecycle 記錄。
