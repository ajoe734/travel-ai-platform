# 客訴跟催、明確結案與重開 v1

FV1-AFTERCARE-DEV-2 接回 FV1-AFTERCARE 的 SA FR-15、05、SM-04 與執行角色 v1.1 第 07 章。以 dev 6ede749 為基線，同步 e072561。#41（c203abf）原退款並發測試保留。母卡負責正式交易、渠道接入與外部驗收。

## 交易契約

呼叫端完成身分、案件歸屬及操作授權後，在同一個 db.tenant_transaction 內呼叫 db/repository/remedy_repository.py。寫入傳入 tenant_id、complaint_id 和讀取時的正整數 expected_revision，回傳變更後版本。RLS 加租戶條件隔離資料，先鎖客訴，再依 ID 鎖補救與關聯退款。資源不可見、版本或狀態不符拋 VersionConflict。參數或業務條件不符拋 ValueError。拒絕結案本身不寫入待辦，呼叫端須明確提交跟催與期限。

- follow_up_complaint 接受非空且去重後無重複的 unresolved_items、含時區的未來 due_at、customer_responded。明確未回覆進 WAITING_CUSTOMER，其他情形進 RESOLVING。due_complaints 以 tenant_id、含時區的 as_of 查詢目前版本到期（含當下）的待辦。active_actions 是寫入時的動作 ID 快照，結案時重新查核。
- resolve_complaint 要求非空 resolution_reason、明確空清單且補救與關聯退款均無 RESERVED、SUBMITTED、PENDING、UNKNOWN。僅此命令寫入 RESOLVED。退款回執、發放 Credit、通知或逾期都不觸發結案。未回覆保留 false，未知省略，不推論滿意。必要通知是否已送達或另有追蹤由上游納入未解事項。
- reopen_complaint 僅接受 VERIFIED 的 RESOLVED 或 CLOSED 原案。提交非空 request_id、reason、evidence（去識別的證據摘要或索引）、待辦及期限。REOPENED 清空目前 resolution，同一事件保存 previous_status、previous_resolution、expected_revision。相同租戶、客訴、請求 ID 與正規化內容重播回傳原版本，後續再結案亦不覆寫。換內容拋 IdempotencyConflict。新請求須比對當前版本。

沿用 migration 0001 的狀態限制、0009 的補救關聯及 0005 的不可變 outbox_event 業務欄位，無需新增 migration。Complaint.<狀態> 事件 schema_version 為 1，sequence 和 resource_revision 等於新版本。歷史與業務寫入共同提交或回滾。須保留事件以供到期查詢與重播。本流程不呼叫外部服務、不調整付款或 Credit 餘額。

## 驗收紀錄

以下 run 均在 GitHub Actions Repository validation 的 db-repository-tests 以 PostgreSQL 16、正式 migration、租戶角色執行 `pytest tests/db -v`。外部付款回應採 MOCK。完整 DB job 均退出 1，以下逐項區分結果。

| 情境及依據 | 舊版重現 | 修正後與限制 |
| --- | --- | --- |
| 退款成功仍有主張、沉默與未完補救，resolve_complaint / follow_up_complaint | 2f4ea78，run 50067714101，三種狀態均未拒絕有爭議的結案 | 46964e6，run 50068282019，三例通過。due_complaints 只取當前期限，改期與結案後舊期限失效 |
| 版本競爭、跨租戶、重播與保留原結案，reopen_complaint / _record | 同一舊 run 缺 expected_revision，未進入競爭，當時亦無重開入口 | 同一修正 run 客訴 7 過、0 略過，含獨立連線同版結案與重開各一勝、同請求並發只新增一筆、再結案後重播、回滾與跨租戶拒絕。#41 四例通過。全庫 134 過、2 敗、0 略過 |
| 補救已成功但正式 refund 仍 PENDING，_active_actions | f9024ee，run 50069069841，LAGGING 未拒絕結案，151 過、3 敗、0 略過 | 3320658，run 50069221132，LAGGING 通過，152 過、2 敗、0 略過 |
| 舊呼叫相容與 Credit 邊界 | tests/db/test_credit_remedy.py 的 test_notification_failure_does_not_close_complaint 與 test_delivered_notification_is_monotonic_and_closeout_rejects_unlisted_active_remedy | 3320658 兩例缺 expected_revision，三處呼叫待擴範圍。保留通知失敗、送達不可逆及未列待辦拒絕斷言，改驗 PENDING Credit 留待跟催 |

本機 Python 3.12 執行 `python -m pytest tests/full_v1/aftercare -q` 10 過、0 略過，`python3 scripts/validate_repository.py` 通過，均退出 0。新增 CLOSED 驗證案例後本機 `python -m pytest tests/db -q` 因未設定隔離資料庫連線，155 略過、0 過。以對應提交的 hosted job 為準。

### 78ce6ec6fc2a8f65b5babc212da99238f00b9ff3 回歸定位

[PostgreSQL 16 job 154360836068](https://github.com/ajoe734/travel-ai-platform/actions/runs/50069464704/job/154360836068) 執行 `pytest tests/db -v` 退出 1，153 過、2 敗、0 略過。客訴 9 過，含舊 CLOSED 案件的驗證限制及同版競爭，#41 退款並發 4 過。同次 validate 與 db-migration-lifecycle 通過。兩個失敗均在參數綁定時拋出缺少 expected_revision 的 TypeError。以下是 tests/db/test_credit_remedy.py 待擴範圍後的最小修正與驗證方式。

- 第 321 行通知失敗後仍有旅客待回覆事項。保留原通知失敗後未結案的查核。以讀得的 revision 驗證帶待辦結案遭拒，再以同版呼叫 follow_up_complaint，確認 WAITING_CUSTOMER、resolution 為空及到期可查原待辦。
- 第 357 行保留 DELIVERED 不被遲到的 FAILED 覆寫及空待辦結案遭拒的查核，傳入讀得的 revision。第 359 行目前因前一呼叫失敗而未執行。即使列出 PENDING Credit 仍不得結案，應改驗跟催後 RESOLVING、版本只增一、resolution 為空及 due_complaints 回傳期限、待辦與該動作 ID。
- 先跑 `pytest tests/db/test_credit_remedy.py -k 'notification_failure or delivered_notification'`，再跑全庫。不可省略版本比對或將未完成的補救視為結案。此兩例尚未修正，原卡外部驗收未執行。

### 擴大測試範圍後的回歸（2026-12-17）

依 Supervisor 對 FV1-AFTERCARE-DEV-2 的回派，接續 a08d0fd 並合併 dev b7a9753。以下結果取代上節待修狀態。兩次均以 Repository validation 的隔離 PostgreSQL 16 執行 `pytest tests/db -v`。工作流程不接受篩選參數，兩例依完整測試的逐例輸出核對。

| 觸發情境與正式入口 | [0f7eda0 基線](https://github.com/ajoe734/travel-ai-platform/actions/runs/50073585986/job/154375231998) | [0cad2bf 修正](https://github.com/ajoe734/travel-ai-platform/actions/runs/50073844126) |
| --- | --- | --- |
| 退款通知失敗、旅客未回覆 | 原第 321 行缺 expected_revision | test_notification_failure_does_not_close_complaint 通過。帶待辦結案遭拒，跟催進 WAITING_CUSTOMER |
| 通知送達後收到遲來的失敗回報，Credit 尚在 PENDING | 原第 357 行缺版本，第 359 行未執行 | test_delivered_notification_is_monotonic_and_closeout_rejects_unlisted_active_remedy 通過。保留 DELIVERED，列出與省略待辦均拒絕結案，跟催維持 RESOLVING 並可查原動作 ID |
| 結案與重開競爭、租戶隔離、重播與退款並發 | 全庫 163 過、2 敗、0 略過，退出 1 | 全庫 165 過、0 敗、0 略過，退出 0，含客訴 9 例及 #41 的 4 例。validate 與 db-migration-lifecycle 均通過 |

tests/db/test_credit_remedy.py 的 _assert_complaint_follow_up 讀取原版本，逐次核對 resolve_complaint 遭拒後狀態、版本和 resolution 不變。follow_up_complaint 使用同一版本，僅增一版且 resolution 仍空，以 due_complaints 核對到期時間、待辦與動作。全庫搜尋確認三處舊呼叫已換成上述共用查核。

本機 Python 3.12 執行 `pytest tests/db/test_credit_remedy.py -k 'notification_failure or delivered_notification' -q` 修正前後各 2 略過，修正後 `pytest tests/db/full_v1_aftercare -q` 13 略過，`python -m pytest tests/db -q` 165 略過，均因無本機隔離連線。`python -m pytest tests/full_v1/aftercare -q` 10 過、0 略過，`python3 scripts/validate_repository.py` 通過，以上命令均退出 0。最終候選另以 PR 同 SHA 檢查為準。未操作真實交易、通知渠道或部署。
