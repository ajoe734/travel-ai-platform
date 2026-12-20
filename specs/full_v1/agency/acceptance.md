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
