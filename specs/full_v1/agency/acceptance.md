# FV1-AGENCY 組合報價與旅中異動 v1

基線 `fe9ece171f5910b51314d9a13dcf93bb8e507b5c`，接回 #252、#253、#101。依 Full V1 §8.2 與 UI-07、08、18、J-06、07、09。沿用 [投影](itinerary_state.md) 及 [期限工作](hold_followup.md)，將四段示例推廣到同案非空分項，仍要求改版前後分項鍵和業態一致。

## 服務契約

- [package.py](../../../services/agency/package.py) 的 `inquiry_board` 逐段讀 FV1-BOOKING 的 `QuoteCatalog`。回傳各自的可報價、無位、待確認、過期或無正式資料。查詢失敗不拼湊全案。Requirement 來自可信需求與供應條件，包含角色、當地服務時間、退改、責任、期限和銜接。僅將政策允許的既有方案交給 `alternatives`。沒有匯率來源時保留原幣最小單位、量尺與來源時間，不產生換算總價。
- [service.py](../../../services/agency/service.py) 的 `process` 是受信後端入口。由已驗證登入上下文提供 tenant_id、actor_id、case_id、work_id，由伺服器提供正數 lead。使用專屬 BOOKING Work 與 store_transaction，依序取得授權鎖、案件共享鎖及 Work 列鎖。未指定 issue 或 event 時重讀歷史並核對排程。不是可直接讓模型或旅客寫入的 HTTP 端點。
- issue 提供 catalog、requirements、party、deadline、policy_ref、reason、expected_revision、demand_revision。expected_revision 首次為 0。demand_revision 必填，與案件現行版本不符時不產生報價，見[需求版本核對](#需求版本核對voice-e2e-travel-01-dev-54)。0014 的 source_account 與最新有效 source_version 須符合 PRICE、INVENTORY 讀值。每版各段寫 0004 quote_snapshot，組合與前版雜湊寫入 0002 work_event。報價鏈 ID 固定。供應接受沿用原來的快照與操作，變價不重訂。替代不自動成交，跨供應商切換須有舊安排取消證據，避免舊供應責任懸空。各段確認與整案完成分開，本服務不關閉 Work。
- 0003 DecisionRequest 以 CUSTOMER、完整版本和目標版號建立。既有可信批准流程簽發後讀取 ApprovalRecord，核對 Work principal、批准人、政策、選項、有效期、撤回及需求版本。僅接受確切版本，沒有自行設定容許漲幅。舊承諾可從歷史查得。PROMISED 僅記錄有本版同意、全部供應已確認且旅中影響已核實的整案承諾，不授予派送權。
- event 包含 Work 內唯一的 event_id、item、kind、operation、revision、quote_hash、evidence_id。以 request_hash 對完整事件取值，核對 completion_evidence 同據點、工作、環境、供應帳號、外部參考、類別及核實時間。供應事件使用 SUPPLY_ 加結果狀態，天候取消使用 SUPPLY_CANCELLED。其他事實使用 kind。HELD 帶 hold_until，UNKNOWN 後的結果帶 lookup_ref。VERBAL 僅為口頭證據，不補造訂單。CONTACT_SENT、PAYMENT、VOUCHER、FULFILLED、PROMISED 各自留證。保留時的聯絡事實固定於排程快照，後續回執查 results 的 contact。
- FLIGHT_CHANGED、WEATHER_CANCELLED 或 CANCELLED 帶 channel，保留受影響段及異動前證據。IMPACT_VERIFIED 的 change_ref 須符合目前異動證據。通知使用 notification_condition 穩定鍵，回傳 notifications 狀態與送達證據。整筆交易失敗即回滾。同事件同內容重播回讀，異內容拒絕。旅中異動不自行重訂、退款或發訊。
- 保留時預建風險及到期兩筆 execution_task 與 operation_schedule。由既有 due_operations 喚醒，執行端須以當前投影、is_actionable 與執行授權再核對。過期只查原操作。due 是當前建議，非外部派送許可。

## §0.7 驗收證據

首版組合入口，無前輪退修。程式及案例版本 `e84e966d7fe4c218f1a0d18891554b2a3895e04c`，最後文件提交的完整候選見 PR 與 handoff。Python 3.12.3、pytest 8.3.4。下表單元案例見 [test_package.py](../../../tests/full_v1/agency/test_package.py)，正式資料庫案例見 [test_agency_process.py](../../../tests/db/full_v1_agency/test_agency_process.py)。

| 驗收 | 修改與觸發 | 基線至本版結果 | 未驗項 |
| --- | --- | --- | --- |
| 020、036 | aggregate_itinerary、apply_result，三段確認加聯絡與口頭回應 | 原投影只接受固定四類，現有四段及兩段案例皆通過，聯絡仍待確認 | PG 寫入、實際供應回覆 |
| 021、028 | detail、_schedule，查核未知結果、保留期間收到聯絡、跨時區過期 | 原先只規劃當下工作，現有風險及到期案例通過，拒絕無查核引用的確認 | PG 排程及 worker 實際喚醒 |
| 022、038 | compose、_issue、_consent，交通 3600 改 3900、換幣及無位 | 新版 18600 改 18900、舊同意失效、原幣分列、部分詢價與替代案例通過 | PG 批准與撤回 |
| 023、045 | impacts、_observe、process，航班異動、天候取消及重播 | 單元驗證僅波及接送與下游、保留三段、錯誤查核拒絕。通知去重與同鍵衝突另有 PG 案例 | PG 重播與通知送達 |

本機執行紀錄如下。

- `python3 -m pytest -q tests/full_v1/agency` 退出 0，73 通過。
- `python3 -m pytest -q tests/db/full_v1_agency -rs` 退出 0，15 跳過。缺少 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，待同版 hosted CI 的 PostgreSQL 正式遷移與 repository 測試。
- 未啟動開發伺服器、瀏覽器、第三方交易、外部通知或部署。畫面整合、真實供應商及外部驗收未執行。
- `python3 -m pytest -q tests --ignore=tests/db` 退出 0，2988 通過、1327 則警告。外部讀值由測試合成。
- `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --check` 均退出 0。

## PR #255 首次退修紀錄

Antigravity 獨審候選 `b377e13b77f744e8ec89b690f492488cc3d7e83b`。本輪行為修正與 PG 案例版本為 `e128f292928682cf305b77bc69e2afc26d1c2641`。最終提交另含本紀錄，精確候選以 handoff 為準。

- 拒絕或過期後，只允許由同案、同操作、當前分項版本及完整事件雜湊相符的 `SUPPLY_CANCELLED` 證據結清。此時不需 channel，也不建立旅中異動或通知。已確認的安排取消仍須查影響並通知。換供應商須先結清，舊供應版鏈停在 CANCELLED，新供應另開 REQUESTED。
- 升版時，仍在詢價、等待、查核或保留的分項沿用操作鍵，後續供應結果引用新版快照及其版號。已確認分項保留原快照和原版號。舊事件缺版號時由快照首次出現的組合版還原。取消未領取的期限工作時同步取消其 SCHEDULED 排程，保留在途工作。

| Finding／驗收 | 正式路徑 | 舊版重現與修正結果 | 驗證及限制 |
| --- | --- | --- | --- |
| 1、020、036 | service.apply_result、_observe、_issue，0014 supply_item、check_work_completion | 舊版 DECLINED、EXPIRED 兩例都拒絕結清。修正後可結清，仍拒絕直接確認、空證據及重複取消 | 單元 test_close_unsuccessful_inquiry_without_travel_change。PG test_replace_supplier_after_verified_closure 涵蓋舊證據誤用、提前替換、舊段結清、新段接續與三段保留 |
| 2、021、028 | package.detail、service._schedule | 舊版寫入 EXPIRED 後同意誤恢復。修正後期限到達和查核過期均要求同意 | 單元 test_verified_expiry_does_not_restore_consent。PG test_verified_supply_expiry_and_replay 另查兩筆排程均取消 |
| 3、022、038 | service.process、_issue、_supply、_consent，0004 quote_snapshot | 舊版靜態核對為舊快照配新版號，未跑舊版 PG。新案例核對改價差 TWD 300、新版同意、待確認段新快照及已確認段原快照 | 單元 test_price_revision_and_current_consent，PG test_reprice_and_promise_gates |
| 3、023、045 | service._observe、_source、_travel_change | 前版缺少 PROMISED 的 PG 回歸。新案例拒絕沿用舊批准、未查核異動及其他段來源撤回，查核完成且已重新批准時可留證 | PG test_reprice_and_promise_gates，原航班、天候、通知與重播案例保留 |

本機使用 Python 3.12.3、pytest 8.3.4，外部讀值與回覆由合成資料提供。

- `python3 -m pytest -q tests/full_v1/agency/test_package.py` 將新增案例套用在舊版，退出 1，3 失敗、6 通過。修正後退出 0，9 通過。
- `python3 -m pytest -q tests/full_v1/agency` 退出 0，76 通過。`python3 -m pytest -q tests/db/full_v1_agency -rs` 退出 0，缺 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，18 跳過。
- 未啟動本機服務，未驗證真實供應商、實際通知送達、瀏覽器、部署及外部驗收。
- `python3 -m pytest -q tests --ignore=tests/db` 退出 0，2991 通過、1327 警告。`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py` 與 `git diff --check` 均退出 0。
- PostgreSQL 16 正式遷移與 repository 結果以 [PR #255 的檢查](https://github.com/ajoe734/travel-ai-platform/pull/255/checks) 對應候選的 db-repository-tests 為準，具體 run 與結論記於交接。

## 需求版本核對（VOICE-E2E-TRAVEL-01-DEV-54）

原卡 `VOICE-E2E-TRAVEL-01`，基線 `10a28bf6ab9186890a0600bef825e055356f8643`。沿用 [DEV-53 的版本契約](../booking/authorization_use.md)，
判定共用 `booking_demand_is_current`。原版組合報價不記錄需求版本，旅客改需求後仍可同意舊組合，並繼續向供應商詢價。

### 契約

- 受理時在案件列鎖內讀到的 `demand_revision` 寫入受理事件，再經 issue 寫入組合。報價雜湊、決策內容與批准內容都涵蓋此欄。
- 版本前進、缺少或不是整數時一律要求重新報價，不以現行版本補值，也沒有沿用舊報價的相容分支。

| 時點 | 位置 | 版本不符的結果 |
| --- | --- | --- |
| 受理後、報價前 | `service._issue`，在 compose 之前 | 拋出 `StaleDemandError`，不產生報價或決策。`packages.consume` 在另一個交易取消 Work、記錄原因並結清原事件，同輪其他請求照常處理 |
| 旅客確認 | `PackageConsent.confirm`，寫入同意之前 | 409，交易回滾，決策維持 PENDING。同鍵重送由 `Booking.__call__`（`services/application/booking.py`，經 `_review`）先取回原結果 |
| 首次供應詢價 | `provider.journal` 的 check，與來源紀錄同一交易 | 不建立紀錄，不向供應商送出 |
| PROMISED 與詢價完成 | `service._consent` | 視為沒有同意。拒絕 PROMISED，Work 不標記完成 |

- `journal` 的 check 只在建立新紀錄前執行。付款、退款與刊登沒有傳入 check，行為不變。
- `follow_up` 在同意失效後仍依原操作鍵查核已有來源紀錄的分項，並把結果寫回 Work。沒有紀錄的分項不送出。
  報價到期也適用同一規則，原本到期後整案不再讀取，已送出的詢價會無人查核。
- 組合已提交、事件尚未結清時改需求，只結清事件，由確認階段拒絕舊版本。
- 來源讀值沿用同一條版鏈追加。原版每次都登記為第 1 版，同店第二份組合因唯一約束失敗，無法重新報價，也會擋住同輪後續請求。

### 鎖定次序

採用授權鎖、案件、Work。`process`、`_finish_inquiry` 與取消受理共用 `service.lock_work`。
任務原建議為授權鎖、Work、案件，但下列既有路徑都先鎖案件再寫 Work，照建議次序會死結。

| 路徑 | 次序 |
| --- | --- |
| `engine.take_over_work` | 案件、Work，沒有取授權鎖 |
| `engine.return_work_to_ai` | 授權鎖、案件、Work |
| `engine.validate_dispatch_preconditions` | 授權鎖、案件、Work |
| `organization.context._take_pending` | 授權鎖、Work、案件，由授權鎖與本流程排開 |

旅客確認只取授權鎖與案件鎖。來源交易只取操作鍵鎖與案件鎖。`process` 因此一律持有授權鎖，同店的組合處理會依序執行。

### 重現與驗證

重現提交 `888d20dccd14d549757e63e8167590eef6fcffa8` 的產品碼與基線相同。在隔離 PostgreSQL 16.2 執行新增的組合與語音案例退出 1，
4 失敗、1 通過、0 略過。

| 改版時點 | 基線結果 | 現行案例 |
| --- | --- | --- |
| 旅客確認前 | 確認回傳 200，寫入同意 | `test_stale_package_cannot_be_confirmed` |
| 已同意、未詢價 | 仍向供應商送出 1 項 | `test_first_inquiry_waits_for_uncommitted_revision`、`test_sent_item_is_verified_after_revision_and_others_are_not_sent` |
| 受理後、報價前 | 產生報價與 PENDING 決策 | `test_revision_before_quote_cancels_only_that_request` |

案例位於 [test_package_demand_revision.py](../../../tests/db/full_v1_agency/test_package_demand_revision.py)，
另以兩個連線驗證改需求與確認、改需求與首次詢價、真人接手與組合處理各兩種先後。把鎖定次序換成 Work、案件時，
真人接手案例由 PostgreSQL 回報死結。各次命令、退出碼與同版 CI 記於本卡 PR。

### 上線影響與限制

- 部署前的受理事件沒有版本，下一輪會取消並要求重新報價。未確認的舊組合回 409，已同意的舊組合不再詢價。不需要 migration。
- 已同意但過期的組合維持 RUNNING，由商家處理，本版不自動取消。
- 僅為 DB 層與合成來源證據，不登錄為 `real_channels` 或其他外部驗收。接回位置為原卡的組合報價開發證據。

## 組合報價跨版量尺核對（FV1-UI-TRAVELER-DEV）

本節記錄 `FV1-UI-TRAVELER-DEV`（原卡 `FV1-UI-TRAVELER`，UI-08／J-09）接回 Codex 本地草稿 `b095606a5e9dcf4d55ac91e0c602893b6bd1dcb1`（基準 `32a9357c670dee577fb4a366e71c9bc1d43f3dd7`）的契約與驗證證據。依 [UI-08 與 J-09](../../../docs/ux/google-design-specification.md) 的分項改版與差額要求，當交通從日圓（3,600）改為台幣、票券從台幣改為日圓（1,400）時，原本逐分項比對量尺會漏掉跨分項的日圓金額；若兩個日圓金額採不同量尺，直接用 1,400 減 3,600 會誤報差額 −2,200。

### 契約與呼叫端核對

- [QuoteCatalog](../../../services/fulfillment/quote_availability.py) 依指定來源提供每項的 `currency` 與 `currency_scale_ref`。
- [package.py](../../../services/agency/package.py) 刪除原單項量尺檢查，改由 `compose` 與 `detail` 共用 `_check_currency_scales`；在計算 `totals_minor` 或交給 [aggregate_itinerary](../../../services/agency/itinerary_state.py) 計算 `delta_minor` 前，要求同一幣別在本版及前版所有分項的 `currency_scale_ref` 均為非空字串且完全一致。衝突、缺漏或空白時拒絕合計與改版比較，不顯示虛假差額，不推算換算比例，亦不改寫舊快照。
- 呼叫端核對：[service.py](../../../services/agency/service.py) 的 `_issue` 經 `compose` 簽發報價、`process` 經 `detail` 重播兩版歷史，兩者自動沿用 `_check_currency_scales`；`services/application/offers.py` 僅匯入 `Requirement` 與 `inquiry_board`（不受影響）；`tests/db/full_v1_agency/test_package_demand_revision.py` 僅 monkeypatch `service.compose`（不受影響）；無其他呼叫端或測試依賴舊錯誤字串「同幣別計量單位不一致」或「不可跨類別或量尺比較」。

### §0.7 驗收證據

本機使用 `/tmp/cifast-venv/bin/python`（Python 3.12.3、pytest 8.3.4、psycopg 3.2.3）與系統 `python3`（靜態檢查），僅使用合成供應讀值與行程狀態。最終候選 SHA、PR 與同版 hosted CI 結果記於 PR 與 handoff。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 1. 採正式 `compose` 及 `detail` 重現跨版換項誤算與歷史不相容重播；舊版失敗、新版拒絕且不顯示虛假差額 | `services/agency/package.py`（`_check_currency_scales`、`compose`、`detail`）；`services/agency/service.py`（`_issue`、`process`）；`tests/full_v1/agency/test_package.py`（`test_reject_mixed_scales_when_currency_moves_between_items`、`test_reject_mixed_scales_when_replaying_historical_quotes`） | 基線 `32a9357c` 套用同一份測試，兩案例均未拋出 `ValueError`（退出 1，2 失敗、2 通過）。接回 `b095606a` 並補防缺漏／空白量尺後，簽發與重播皆拋出 `ValueError("同幣別量尺不一致")` | 基線：`PYTHONPATH=. /tmp/cifast-venv/bin/python -m pytest -q <scratch>/repro_test_package.py -k scale` → 退出 `1`（2 failed, 2 passed, 10 deselected, 2 warnings）。修正後：`/tmp/cifast-venv/bin/python -m pytest -q tests/full_v1/agency/test_package.py -k scale` → 退出 `0`（4 passed, 10 deselected） | 僅單元與合成讀值；PostgreSQL、瀏覽器與真實供應商待另驗 |
| 2. 保留同幣同量尺跨項換位、各原幣分列、原版同意失效與重新同意；驗同項異量尺與單版衝突 | `services/agency/package.py`（`_check_currency_scales`、`compose`、`detail`）；`tests/full_v1/agency/test_package.py`（`test_same_scale_when_currency_moves_between_items`、`test_reject_mixed_scales_in_one_quote_or_on_the_same_item`） | 基線與修正後均通過同量尺換位（TWD 15000→17200、JPY 3600→1400；差額 TWD +2200、JPY −2200）、原版同意失效（`required_consent` 指向新版）、重新同意（`required_consent is None`）及單版／同項異量尺拒絕 | `/tmp/cifast-venv/bin/python -m pytest -q tests/full_v1/agency/test_package.py` → 退出 `0`（14 passed） | 未新增獨立 DB／UI 互動測試，旅客介面與整卡驗收仍屬原卡 `FV1-UI-TRAVELER` |
| 3. 沿用 `package.py` 同一量尺判斷；旅行社與訂位回歸、契約、靜態檢查及同版完整 CI 與異家獨審 | `services/agency/package.py`、`specs/full_v1/agency/acceptance.md`、`tests/full_v1/agency/test_package.py` | 單一 `_check_currency_scales` 供 `compose`／`detail` 共用；全部本機回歸與靜態檢查通過 | 見下方本機命令清單；完整 CI（`ci-full`）待 `Claude` 核准後對同 SHA 觸發 | `tests/db/full_v1_agency` 因缺少 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL` 略過；未執行瀏覽器、部署、真實交易或外部通知 |

### 本機驗證紀錄（修正版）

- `/tmp/cifast-venv/bin/python -m pytest -q tests/full_v1/agency/test_package.py -k scale` → 退出 `0`，`4 passed, 10 deselected`（含既有 `jsonschema.RefResolver` 棄用警告）。
- `/tmp/cifast-venv/bin/python -m pytest -q tests/full_v1/agency/test_package.py` → 退出 `0`，`14 passed`。
- `/tmp/cifast-venv/bin/python -m pytest -q tests/full_v1/agency tests/full_v1/booking` → 退出 `0`，`335 passed`（11 項既有 `jsonschema.RefResolver` 棄用警告）。
- `/tmp/cifast-venv/bin/python -m pytest -q tests/db/full_v1_agency -rs` → 退出 `0`，`46 skipped, 17 warnings`（皆因本機缺少 `ENG02_ADMIN_DATABASE_URL` 或 `DATABASE_URL`，待同版 hosted CI 執行 PostgreSQL 16 驗證）。
- `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`python3 scripts/full_v1_inventory.py`、`git diff --check origin/dev..HEAD` → 均退出 `0`。
- 本機未啟動開發伺服器、瀏覽器或 Docker Compose，未執行真實供應商交易、外部通知或部署；旅客介面接線、UI-08／J-09 瀏覽器驗證與整卡外部驗收仍由原卡 `FV1-UI-TRAVELER` 承接。
