# FV1-AGENCY 組合報價與旅中異動 v1

基線 `fe9ece171f5910b51314d9a13dcf93bb8e507b5c`，接回 #252、#253、#101。依 Full V1 §8.2 與 UI-07、08、18、J-06、07、09。沿用 [投影](itinerary_state.md) 及 [期限工作](hold_followup.md)，將四段示例推廣到同案非空分項，仍要求改版前後分項鍵和業態一致。

## 服務契約

- [package.py](../../../services/agency/package.py) 的 `inquiry_board` 逐段讀 FV1-BOOKING 的 `QuoteCatalog`。回傳各自的可報價、無位、待確認、過期或無正式資料。查詢失敗不拼湊全案。Requirement 來自可信需求與供應條件，包含角色、當地服務時間、退改、責任、期限和銜接。僅將政策允許的既有方案交給 `alternatives`。沒有匯率來源時保留原幣最小單位、量尺與來源時間，不產生換算總價。
- [service.py](../../../services/agency/service.py) 的 `process` 是受信後端入口。由已驗證登入上下文提供 tenant_id、actor_id、case_id、work_id，由伺服器提供正數 lead。使用專屬 BOOKING Work、store_transaction 及 Work 列鎖。未指定 issue 或 event 時重讀歷史並核對排程。不是可直接讓模型或旅客寫入的 HTTP 端點。
- issue 提供 catalog、requirements、party、deadline、policy_ref、reason、expected_revision。首次為 0。0014 的 source_account 與最新有效 source_version 須符合 PRICE、INVENTORY 讀值。每版各段寫 0004 quote_snapshot，組合與前版雜湊寫入 0002 work_event。報價鏈 ID 固定。供應接受沿用原來的快照與操作，變價不重訂。替代不自動成交，跨供應商切換須有舊安排取消證據，避免舊供應責任懸空。各段確認與整案完成分開，本服務不關閉 Work。
- 0003 DecisionRequest 以 CUSTOMER、完整版本和目標版號建立。既有可信批准流程簽發後讀取 ApprovalRecord，核對 Work principal、批准人、政策、選項、有效期及撤回。僅接受確切版本，沒有自行設定容許漲幅。舊承諾可從歷史查得。PROMISED 僅記錄有本版同意、全部供應已確認且旅中影響已核實的整案承諾，不授予派送權。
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
