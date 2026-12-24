# FV1-BOOKING-DEV-5 訂位根任務授權接入缺口

基線為 `bae0103ce06aa4687835362fb9ca42bad1538133`（含 #91）。重現提交為
`edb207a8eb6ee88ac30396aeca0d864d4b990fbe`。本次只修正服務說明並提交重現，尚未改變正式派送行為。
原卡 FV1-BOOKING 保留原候選與外部驗收。接回位置為
`services/fulfillment/service.py` 的 `accept_order`、`approve_consent`、`dispatch_booking` 與 `revise_booking`。

## 必須補齊的來源與範圍

1. 依 [FV1 授權契約](../authorization/README.md)，訂位須同時有商家授權與旅客同意。
   現行 `accept_order` 只建立 CUSTOMER 決策，`approve_consent` 直接寫入批准。
   `services/authorization/repository.py` 的 `_basis` 要求 EMPLOYEE、verified 紀錄、當期權限及完整 manifest。
   `_consent` 另查 subject、Case、target_hash 與可信確認。現行 verified_actor_ref 沒有對應的確認讀取器。
   `services/authorization/policy.py` 只定義 Authority 協定。需由 Supervisor 指定受信任的
   `permits/current/confirmation` 實作與商家政策或逐筆批准來源，並將其接入服務及重啟入口。
   無覆蓋政策時須走正式商家決策，不能從 CUSTOMER 推定 EMPLOYEE、生成假證據或直接寫 verified。
2. 需擴充寫入範圍至 `tests/full_v1/booking/test_quote_revision.py`、
   `tests/full_v1/booking/test_approval_projection.py`、`tests/db/test_fulfillment_workflow.py`、
   `scripts/full_v1_recovery.py` 及 `tests/full_v1/ops/test_recovery_quote_contract.py`。
   這些入口只提供旅客批准或模擬舊儲存，須加入可信來源替身、正式商家授權及確認證據。
   DB 既有 helper 的主體與批准者各用不同 UUID，固定期限為 2026-12-01。
   持久 command 使用資料庫時鐘，須同步調整時間基準。另核對沿用 helper 的
   `tests/db/full_v1_voice/test_voice_event_ordering.py`。兩個指定測試檔同名，若需預設 pytest 一次收集，
   請增列 `tests/db/full_v1_booking/__init__.py`。現有 CI 分開收集。
3. 共用簽發、消耗和派送介面已存在，無需放寬共用授權判定。
   `_task` 要求 snapshot、issue 與 use 三者同為完整 current 的 canonical hash。
   現行精簡 snapshot 及字串 manifest 無法直接沿用。應於 RUNNING 的正確 Work 與 owner 版本下，
   以同租戶資源、報價、用途、期限及確認參照組成完整請求，在同一短交易簽發、建立
   `booking.create:<quote_id>` ACTION、消耗並重讀綁定。首送須核對本次根任務和 use，
   保留報價重讀，於 claim 與 attempt 交易內執行 `mark_dispatched`，提交後才呼叫供應商。
   已送 UNKNOWN 只按原鍵查核。不得保留舊批准作為替代放行路徑。

## 重現與驗收證據

使用 Python 3.12、pytest、psycopg、jsonschema。下列命令在重現提交執行，後續只更動說明。

```sh
python3 -c 'from tests.full_v1.booking.test_authorization_use import probe_root_binding; probe_root_binding()'
python3 -m pytest --import-mode=importlib -q --disable-warnings tests/full_v1/booking tests/full_v1/ops/test_recovery_quote_contract.py tests/db/full_v1_booking tests/db/test_fulfillment_workflow.py tests/db/full_v1_authorization/test_authorization.py
python3 scripts/validate_repository.py
```

| 驗收項 | 原始碼與案例 | 基線與重現結果 | 未驗項 |
| --- | --- | --- | --- |
| 根任務唯一綁定 | approve_consent、probe_root_binding | 第一命令退出 1，正式批准後 consume 次數 0。create_execution_task 的 INSERT 未填 authorization_use_id，0002 欄位可空 | 儲存模擬，未實讀 PG NULL，尚無修正版 |
| 首送授權 | tests/full_v1/booking/test_authorization_use.py 兩個拒絕案例 | 第二命令退出 0，正式 put_decision 拒絕舊展示 AUTHORIZATION_SCOPE_MISMATCH，issue_execution_authorization 僅有 consent_refs 時回 POLICY_APPROVAL_REQUIRED | 尚未接入正式撤回、過期、版本及錯綁攔截 |
| 同鍵競爭與重啟 | tests/db/full_v1_booking/test_authorization_use.py 第二連線核對批准來源，另含共用授權競爭及既有 workflow | 第二命令 DB 共 28 skipped，未設 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL | 需隔離 hosted PG 實跑及補訂位同鍵競爭、重播、UNKNOWN 驗收 |
| 報價、改期及復原 | tests/full_v1/booking 和 test_recovery_quote_contract.py | 第二命令模擬共 128 passed，7 個 jsonschema 棄用警告。第三命令退出 0 | 未跑資料庫派送競爭、完整復原演練、真實供應商或上線 |

未使用 importlib 合併收集時同名檔案造成退出 2，分開執行模擬與 DB 均退出 0，DB 全跳過。
本紀錄供缺口分派，未交付同版獨審或 CI。

## 2026-12-18 續作，首送根任務錯綁

上節為前一輪紀錄。本輪已更動派送檢查，仍未完成持久授權接入。
核對 `origin/dev` 的 `a57b8801656679ebd98e5a66784a8d939e540c0b`，授權與履約服務自共同基線未變。
`git grep -n 'def confirmation(' origin/dev -- '*.py'` 只找到 Authority 協定與
`tests/db/full_v1_authorization/test_authorization.py` 的 Sources 替身。
仍需上節第 1、2 項來源及寫入範圍協調。既有批准投影仍可放行無 use 的任務，不能據此接回 FV1-BOOKING。

重現版 `c933b7194190b3e6d261c42d0c1be63e7b824e48`，修正版 `2850286399be5b53d2751966e4565ff36cde3434`。
窄測命令為 `python3 -m pytest -q tests/full_v1/booking/test_authorization_use.py --disable-warnings`。
其餘命令沿用上節編號。測試替換儲存回傳與外部供應商，沿用正式 approve_consent、dispatch_booking 與報價重讀。

| 驗收項 | 修改位置與實際結果 | 驗證與限制 |
| --- | --- | --- |
| 原鍵與根任務 | test_dispatch_rejects_wrong_booking_root 在初讀或 claim 回傳換鍵、掛上父任務或換成 GROUP。舊版六例均到達模擬建單成功後的故障點。dispatch_booking 現在按原報價核鍵，限定根 ACTION，並在 claim 後比對綁定欄位及快照雜湊 | 窄測退出 1（6 failed、2 passed）轉退出 0（8 passed）。六例均未寫 attempt、未建單。未實測 PG 回滾 |
| 唯一 use 與首送重驗 | 第一命令在修正版仍退出 1，consume 次數 0。claim 前後的 use 指標一致性無法證明授權存在或有效 | 尚缺商家授權、旅客證據與撤回、版本及期限的正式授權查核 |
| 競爭及 UNKNOWN | 第二命令退出 0，28 skipped。另以 pytest -q -rs tests/db/full_v1_booking 確認缺隔離資料庫連線 | 尚無 PG 同鍵消耗、重播、派送競爭與重啟查核證據 |
| 報價與復原 | 第二命令 134 passed、7 個 jsonschema 棄用警告。第三命令退出 0 | 僅模擬與靜態檢查。未跑完整復原演練、真實供應商、部署或候選 CI |

## 2026-12-18 續作，交易內資源核對與持久來源盤點

沿 71773beb 合併 origin/dev 5733b243（d10c9a9）。上輪第 2 項呼叫端已納入範圍。
本輪只完成資源核對，仍不可接回 FV1-BOOKING。沒有建立正式授權候選。

### 仍需 Supervisor 補入原卡的範圍

已核對 db/migrations/0001 至 0014 的全部 up SQL 及共用授權讀寫路徑。

- 0001、0002、0004 的 case_record、work、work_context、quote_snapshot、order_record
  足以核對租戶、案件控制版本、原報價、訂單及金額。execution_repository.create_execution_task
  寫死 owner_revision=0，因此既有非零控制版本會被攔截。完整接入時須在展示綁定當期版本，
  在同交易對新建的無 use 根任務有條件設定該版並重讀，不能在派送時追認新版本。
- 0014 的 store_membership 僅界定登入據點。identity_link 是渠道身分連結，ownership 是控制權沿革，
  capability_evidence 只對帳號及操作記錄能力等狀態。均無法驗證指定 EMPLOYEE 的 verified_actor_ref
  及對指定 decision 的 approve_decision、retain_approval 或對 Work 的 execute 權限。
- 0003 approval_record 的 verified_actor_ref、confirmation_evidence 為文字欄位。customer_consent
  是 record_consent 查證以後的不可變輸出，缺少原件 method、response、覆誦證據及撤回狀態。
  approval_revocation 撤回的是批准。0006 voice_turn 與 services/voice/consent.py 的 Verifier
  不能依同租戶 evidence_ref 讀出符合 validate_evidence 的持久證詞。0005 的冪等紀錄
  不能由訂位服務自行填入作為身分驗證。0007 至 0013 亦無上述來源。
- 請協調序號並增列 `db/migrations/0015_booking_authority_sources.up.sql`、
  `db/migrations/0015_booking_authority_sources.down.sql`、
  `db/repository/booking_authority_sources.py` 及 `tests/db/full_v1_booking/test_authority_sources.py`。
  由可信驗證端寫入租戶、身分證據、資源、動作、時效及撤回，另保存以租戶和 evidence_ref
  定位的明確確認原件、nonce、主體、案件、目標版本與雜湊、語音覆誦參照及撤回。
  需隔離寫入權、租戶 RLS、可序列化的撤回與查核、跨租戶拒絕測試。訂位端只讀，
  仍沿用 PostgresAuthorizationRepository 的簽發、消耗與派送判定。不得用申請參數補寫原件。

### 驗證

重現 79ba0f8594f2f2ae03ccc8028db79a09b11cf048，修正 946d487847af28a85779482d09eecd0cc410facc。
窄測與 probe、靜態檢查沿用上節命令。合跑命令如下。

```sh
python3 -m pytest --import-mode=importlib -q --disable-warnings tests/full_v1/{booking,authorization,voice,ops/test_recovery_quote_contract.py} tests/db/{full_v1_booking,full_v1_authorization,full_v1_voice,test_fulfillment_workflow.py,test_voice_multimedia.py}
```

| 驗收項 | 位置、結果與限制 |
| --- | --- |
| 首送資源錯綁 | test_dispatch_requires_current_booking_resources 舊版三例均到模擬外呼後故障點，窄測 3 failed、8 passed。dispatch_booking 在 claim 後、attempt 前呼叫 booking_authority.check_booking_resources，鎖定同案可變資料並驗證不可變報價。修後窄測退出 0，11 passed，含先前六例。 |
| 唯一 use 與首送重驗 | 合併後與修正版 probe 均退出 1，consume 0 次。仍有舊批准路徑，未完成 EMPLOYEE 逐筆批准、獨立 CUSTOMER 確認、mark_dispatched 及其撤回與失效查核。資源核對不能代替授權。 |
| 競爭與重啟 | 新增 test_takeover_rolls_back_booking_claim，透過正式 Case 接手及獨立 worker 交易核對零派送和回滾。尚缺訂位同鍵唯一消耗及綁定後 UNKNOWN 重啟證據。 |
| 報價、語音與復原 | 本機合跑退出 0，187 passed、67 skipped（無隔離 PG 連線）、7 warnings。validate_repository 退出 0。未跑完整復原演練、真實供應商或上線。 |

[946d487 hosted run 50120450652](https://github.com/ajoe734/travel-ai-platform/actions/runs/50120450652)
三個 job 均成功。非 DB 1203 passed，PostgreSQL 312 passed，日誌確認
test_takeover_rolls_back_booking_claim 與 test_customer_record_is_not_a_verified_merchant_basis 均 PASSED。
此為資源核對提交的分支 CI，未證明原始 probe 已修復。

## 2026-12-18 續作，旅客及案件錯綁

基線 a8cdccce，重現 24411e6，修正 3d0eee89aac91e97672aaa4d7ab8b301f5d10d82。
核對 origin/dev a863a0bc，授權來源與 migration 無新增。原卡 FV1-BOOKING 尚不可接回。

| 驗收項 | 觸發、修改與驗證 |
| --- | --- |
| 其他旅客批准或拒絕 | 同租戶同角色換 actor_id，原先兩個選項都未拒絕。accept_order 將 CUSTOMER principal 及 Case 納入展示雜湊，approve_consent 在兩個分支前比對 Work、展示與回覆主體。修後均未寫批准、拒絕或任務。PG 案例 test_other_customer_leaves_decision_pending 另查待決狀態與空任務列表。 |
| 首送錯綁 | test_dispatch_rejects_replaced_customer 在舊版已到模擬建單後故障點。修後 _assert_dispatch_approval 比對批准者、展示與快照，check_booking_resources 在 claim 後讀取鎖定的 Work 主體及案件。替換批准者、Work 主體或案件均未建立 attempt 或呼叫外部。缺少 subject 或 case_id 的舊待送資料也會拒絕，需重新展示確認。 |
| 報價與復原 | test_fulfillment_workflow 及 full_v1_recovery 的合成批准使用接單時同一主體。報價、復原契約窄測 142 passed。未跑完整還原演練、真實供應商或部署。 |
| 唯一消耗、競爭與重啟 | 原 probe_root_binding 仍退出 1，consume 0 次。此處只核對旅客資料一致性，無法驗證身分原件。既有批准路徑仍在，無綁定 use 後競爭與 UNKNOWN 證據。前節所列可信來源、非零 owner_revision 及正式授權接入仍待處理。 |

以 /tmp/fv1booking4/bin/python 執行。pytest -q tests/full_v1/booking/test_authorization_use.py
舊版退出 1，3 failed、11 passed。修後 pytest -q tests/full_v1/booking tests/full_v1/ops/test_recovery_quote_contract.py
及前節合跑均退出 0，合跑 192 passed、68 skipped（本機缺隔離 PG 連線）、7 warnings。
scripts/validate_repository.py 退出 0。

[3d0eee8 分支 CI 50122139284](https://github.com/ajoe734/travel-ai-platform/actions/runs/50122139284)
三個 job 成功，非 DB 1208 passed、PostgreSQL 313 passed，日誌確認
test_other_customer_leaves_decision_pending PASSED。此結果不含正式授權來源接入。

## 2026-12-18 續作，未展示參數與完成條件變動

基線 828951f1，重現 0ecf108，修正 6f8fa9b906908a309e7da50cdecaa448a5edd586。
沿用上節 Python 環境及前述 importlib 合跑命令。此為 FV1-BOOKING 開發檢查點，尚不可接回。

| 驗收項 | 觸發與依據 | 結果與限制 |
| --- | --- | --- |
| 首送錯綁 | test_dispatch_rejects_unapproved_booking_content 對請求加欄位並重算雜湊、對 scope 加帳號、在讀取或 claim 時更換完成條件或版本。原窄測退出 1，6 failed、16 passed。六例均到達模擬供應商成功後的故障點。 | service.py 的 approve_consent 與 _assert_dispatch_approval 共用 _booking_snapshot 和精確 scope，dispatch_booking 在 claim 後再比對完成條件雜湊及版本。修後六例及新增 true 換成 1 均零 attempt、零派送。僅適用現行 booking-v1 展示。 |
| 報價、撤回與復原契約 | 同前述 booking、authorization、voice、recovery 及 DB 合跑，另執行 python3 scripts/validate_repository.py 和 git diff --check | 均退出 0。199 passed、68 skipped（無隔離 PG 連線）、7 warnings。未跑完整復原演練、供應商或部署。 |
| 唯一 use、派送重驗及競爭重啟 | 828951f1 重跑 probe_root_binding 退出 1，consume 0。git grep 在 origin/dev 3c059cbb 的 services、db 僅找到 policy.py 的 permits 與 confirmation 協定。 | 仍缺可信寫入端和讀取端。現有快照只重建旅客批准的訂位參數，不能替代 repository._task 要求的完整 current。尚未接入商家授權、非零控制版本、唯一消耗及 mark_dispatched，無對應 PG 競爭或 UNKNOWN 重啟證據。需 Supervisor 協調前述 migration、repository、測試範圍與權威來源。 |

## 2026-12-18 續作，確認標的、控制權與 Work 版本

本輪基線 87e306dd，開發檢查點 747e67100d8d7e676ec99151cc9a024deea12692。
沿用 FV1-BOOKING 接回位置，尚未交審。使用 /tmp/fv1booking4/bin/python，
窄測為 pytest -q tests/full_v1/booking/test_authorization_use.py -k pinned 或 -k takeover。
合跑命令如下。

```sh
python -m pytest --import-mode=importlib -q --disable-warnings tests/full_v1/{booking,authorization,voice} tests/full_v1/ops/test_recovery_quote_contract.py tests/db/{full_v1_booking,full_v1_authorization,full_v1_voice,test_fulfillment_workflow.py}
python3 scripts/validate_repository.py
git diff --check 87e306d..HEAD
```

| 驗收項 | 舊版重現與修正 | 證據及剩餘限制 |
| --- | --- | --- |
| 完整請求 | 81f9f79 窄測退出 1，根任務使用 connector 雜湊。11f181a 在 accept_order 預留批准 ID，_booking_snapshot 固定交易內容、來源帳號、金額、精度、Work 版本及原鍵；以 target_hash 固定確認標的，根任務改用 canonical_json.payload_hash。7ec426c 窄測退出 1，批准表僅存兩欄。747e671 改為保存並重驗全部展示項目。 | 窄測納入合跑通過。預留 ID 不表示批准。舊版未送任務缺少確認標的時須重新確認，已送任務保留原鍵查核。required_consent_refs 尚未填入可信原件，不能簽發。 |
| 接手及改版 | 963d0c8 模擬批准前接手仍建任務，窄測退出 1。[18c5e05 PG](https://github.com/ajoe734/travel-ai-platform/actions/runs/50124932776) 證實 RUNNING 改版仍送。a1e95f2 在接單及批准時以同租戶 Case 鎖核對 expected_owner_revision，預設只接受初版 0。非零版由呼叫端提供且須與 DB 相同。bind_booking_owner 限定新根任務，check_booking_resources 在首送鎖內比對 Work 和 Case 版本。 | 合跑退出 0，201 passed、64 skipped（本機缺 PG）、7 warnings。靜態與 diff 檢查退出 0。 |
| 復原回歸 | [11f181a PG](https://github.com/ajoe734/travel-ai-platform/actions/runs/50124881620) 312 passed、1 failed。tests/db/full_v1_recovery/test_restore_rehearsal.py 第 429 行仍用 connector request_hash 計算根任務，與 repository._task 要求的授權雜湊不相容。 | 請 Supervisor 加入該測試檔範圍，僅根任務改驗 canonical_json.payload_hash，435 行報價維持 request_hash。不可放寬持久授權驗證。 |
| 唯一消耗、派送、競爭與重啟 | 在 747e671 重跑首節 probe_root_binding 退出 1，consume 0 次。origin/dev ca487f61 仍僅有 Authority.permits、confirmation 協定。 | 需協調可信來源、寫入端及前述 migration 和 repository 範圍。尚未接入 record_customer_consent、商家政策或逐筆批准、唯一 use 與 mark_dispatched。現有直接批准入口仍可派送，不可接回原卡。未驗授權競爭及 UNKNOWN 重啟，未使用真實供應商或部署。 |

[a1e95f2](https://github.com/ajoe734/travel-ai-platform/actions/runs/50125335875) 及
[747e671](https://github.com/ajoe734/travel-ai-platform/actions/runs/50125469613)
的隔離 PostgreSQL 均為 314 passed、1 failed。test_new_running_work_revision_blocks_dispatch
與 test_nonzero_owner_revision_persisted_before_first_dispatch 均通過。唯一失敗為上述復原雜湊斷言。
747e671 非 DB 1217 passed，migration lifecycle 通過，整體分支 CI 失敗。

## 2026-12-18 持久授權接入與復原演練待修

本節取代前文關於「尚未消耗」的現況描述。原卡 FV1-BOOKING 的接回位置仍為
`FulfillmentService.approve_consent` 和 `dispatch_booking`。未變更原候選及外部驗收。

### 呼叫契約

- 應用程式建構服務時注入 `authority_factory(conn, tenant_id)`，回傳
  [Authority](../authorization/README.md) 的可信實作。它必須在當次租戶交易讀取現行權限、
  完整商業內容和原始旅客確認。`verified_actor_ref` 是確認證據的查詢鍵，
  由 `confirmation` 驗證。未設定來源即拒絕批准及首送。無須授權的唯讀查核仍可重啟。
- `current` 以展示時的 `_booking_snapshot` 為基準，核對當期資源及版本，
  補入由 `record_customer_consent` 寫入的唯一同租戶 `required_consent_refs`。
  確認前的 `target_hash` 排除此欄位。簽發、根任務、use 三處的完整雜湊均包含此欄位。
  商家逐筆批准時需先記錄確認，再展示完整內容。相同確認 nonce 只取回同一份同意。
- 同意命令與外層 tenant transaction 一同提交或回滾。預設查找唯一涵蓋政策，
  未涵蓋回傳 `POLICY_APPROVAL_REQUIRED`。有逐筆商家批准時可傳 `merchant_approval_id`，
  共用服務核對 EMPLOYEE 的有效批准、完整內容與權限。不能用 CUSTOMER 批准代替。
  同鍵競爭由交易鎖排序，後到的批准命令因 Work 已 RUNNING 被拒絕。
  重播同一根任務的 consume 取回原 use。
- 首送時在共用撤回鎖內讀取批准及報價，claim 後核對資源、資料庫時間下的旅客批准、
  原鍵、issue、use 與根任務。共用 `mark_dispatched` 重查授權並和 DISPATCH attempt
  一起提交。未知結果僅以原鍵 lookup，不再消耗授權。
- `scripts/full_v1_recovery.py::SyntheticBookingAuthority` 限隔離演練和測試使用。
  外部身分與確認證據由合成來源提供，商家決策、同意、授權及 use 走正式儲存。
  尚未提供真實身分及確認服務的寫入端。分支未接入真實供應商，未部署。

### 相鄰版本及驗收

重現版 `30727c0` 執行本文第一條 probe 命令退出 1，consume 為 0。
`3e2ee85` 接入服務，`3851794` 更新儲存替身，`70592b6` 接入隔離演練。
`af4c04c` 補撤回鎖與資料庫時間，`607b589` 補雙連線競爭，
`dfd0a5dbb26338f4e6e42d9b3f537a07b9207690` 加入逐筆商家批准及未配置拒絕。

| 驗收 | 位置與結果 | 限制 |
| --- | --- | --- |
| 完整雜湊、原鍵、唯一 use | dfd0a5d 的 probe 退出 0，正式 consume 一次。test_root_binding 及 test_booking_request_pinned_before_confirmation 通過 | 本機替換儲存。雙連線驗證見 test_same_booking_use_replayed_on_two_connections |
| 首送拒絕 | test_dispatch_requires_bound_use_and_active_grant 包含撤回、過期、錯綁、舊雜湊、空 use 及正向案例，拒絕時零 attempt、零建單。test_unconfigured_authority_stops_before_customer_approval 通過 | PG 撤回回滾見 test_revoked_merchant_grant_rolls_back_claim |
| 競爭與 UNKNOWN | [70592b6 hosted](https://github.com/ajoe734/travel-ai-platform/actions/runs/50127492708) 的取消對派送、重啟查核、語音復接及 Work 改版測試通過。607b589 起另驗原 use 及 DISPATCH、RECONCILE 次序 | test_competing_customer_confirmations_create_one_root 在 dfd0a5d 改採逐筆商家批准，須以該版之後的 CI 核對 |
| 同版重讀、改期與復原 | 70592b6 hosted 一般驗證及 migration 成功，PG 314 通過、1 失敗。復原已讀到 DONE，tests/db/full_v1_recovery/test_restore_rehearsal.py 第 429 行仍以 connector request_hash 驗根任務 | 需 Supervisor 擴入此檔，改驗 canonical_json.payload_hash(snapshot)。第 435 行報價維持 request_hash(content)。未通過前不接回原卡 |

dfd0a5d 本機 Python 3.12，以下命令均退出 0。非 DB 1227 通過，DB 目錄 21 通過、72 跳過，
沒有配置隔離 PG 連線。靜態檢查與密鑰檢查均通過。各次分支 CI 結果另由任務狀態依 SHA 記錄。

```sh
python -m pytest -q tests --ignore=tests/db --disable-warnings
python -m pytest --import-mode=importlib -q --disable-warnings tests/db/full_v1_booking tests/db/test_fulfillment_workflow.py tests/db/full_v1_authorization tests/db/full_v1_recovery tests/db/full_v1_voice
python scripts/validate_repository.py
python scripts/check_secret_hygiene.py
```

### 復原演練的兩種雜湊（a2782f5 → de89e45）

[分支 CI 50128599714](https://github.com/ajoe734/travel-ai-platform/actions/runs/50128599714)
在 a2782f5 的 PG 測試有 317 通過、1 失敗。唯一失敗為
`tests/db/full_v1_recovery/test_restore_rehearsal.py:429`。同一情境在
`tests/full_v1/ops/test_recovery_quote_contract.py::test_booking_quote_at_each_boundary[None]`
重現。於 a2782f5 的 `snapshot = task["request_snapshot"]` 後加入
`assert task["request_hash"] == request_hash(snapshot)`，執行下列第一條命令退出 1，兩雜湊不同。

`FulfillmentService.approve_consent` 建立根任務與消耗授權時均呼叫
`canonical_json.payload_hash`，輸入包含 `travel-approval-v1\n` 前綴。
de89e45 的測試從正式 consume 寫入的儲存替身取回 use，核對 use ID、根任務與 use
的雜湊，並另驗報價。下列命令在 Python 3.12 均退出 0，依序 7、161 通過。
這些測試替換儲存、身分證據和供應商，未執行 PG 還原。

```sh
python -m pytest -q tests/full_v1/ops/test_recovery_quote_contract.py -x --tb=short --disable-warnings
python -m pytest -q tests/full_v1/booking tests/full_v1/ops --disable-warnings --tb=short
```

DB 斷言仍待 Supervisor 擴入原檔。修正範圍僅匯入
`from services.authorization import canonical_json`，第 429 行改用
`canonical_json.payload_hash(snapshot)`，保留第 435 行的 `request_hash(content)`，
再以同版 hosted PG 驗證。未變更正式雜湊、派送或復原資料。

### 復原根任務斷言修正與同版驗證（FV1-BOOKING-DEV-5）

已擴入復原測試，取代上節待擴檔狀態。保留 a64c30e0 的歷史，
以 aede819a 合併 dev 37bb91a。下表的修正版為加入本節的提交。
同版完整 SHA、各 job 與逐例結果見本卡 PR 的驗證紀錄及對應的
[分支 CI](https://github.com/ajoe734/travel-ai-platform/actions/workflows/repository-validation.yml?branch=codex%2Ffv1-booking-dev-5)。
只接回 FV1-BOOKING 的根任務授權與復原回歸，原卡外部驗收仍獨立。

| 情境 | 依據與修正 | 重現與驗證 |
| --- | --- | --- |
| 還原後根任務已 DONE，舊斷言仍失敗 | test_restore_rehearsal.py 改用 approve_consent 建立任務和 consume 時的 canonical_json.payload_hash(snapshot)，報價仍驗 request_hash(content) | [a64c30e0 的 50129881338](https://github.com/ajoe734/travel-ai-platform/actions/runs/50129881338) PG 317 過、1 敗、0 略過。aede819a 依上節將舊斷言插入暫存測試，僅跑 [None] 退出 1。修正後上節第一條命令 7 過、0 略過 |
| 授權綁定、首送拒絕、重讀及改期 | 沿用上表各案例，未變更正式授權與復原邏輯 | 上節第二條命令分目錄執行，booking 154 過、ops 7 過，均退出 0、0 略過。python3 scripts/validate_repository.py 退出 0 |
| 同鍵競爭、撤回、失效、UNKNOWN 重啟、派送競爭與實際還原 | tests/db/full_v1_booking、test_fulfillment_workflow.py 與 full_v1_recovery 的正式 repository 路徑 | 以同版 db-repository-tests 的 pytest -v 逐例輸出及總數核對，詳 PR 驗證紀錄。本機模擬不計作 PG，未呼叫真實供應商或上線 |

修正版 `4f171a01c5e2349e92a4f2d4daaceda532c1905c` 的
[PG job 154605389096](https://github.com/ajoe734/travel-ai-platform/actions/runs/50138776822/job/154605389096)
執行 `pytest tests/db -v` 退出 0，357 過、0 敗、0 略過。上述雙連線重播、
批准競爭、商家撤回、Work 版本失效、過期及跨租戶拒絕、UNKNOWN 查核、
取消與派送競爭、四種改期回歸均通過。復原 12 步全過，來源、還原與重啟後
tenant A 各有一筆 AuthorizationUse，tenant B 均為零。供應商替身於備份前寫一次，
重啟首查只讀一次，後續兩次重播讀寫均零。同期 migration 與 validate 成功，
非 DB 1357 過、0 敗、0 略過。後續僅補本段與工作流程連結，交審版另核對同版 CI。

## 需求版本核對（VOICE-E2E-TRAVEL-01-DEV-53）

原卡 `VOICE-E2E-TRAVEL-01`，基線 `560fec9f817102568168ac6cd94e6e1ad9c0b742`。旅客改需求只推進
`case_record.demand_revision`，舊報價仍待確認、待核准或待派送。原版三個時點都沒有比對這個版本，
舊報價可以一路訂到供應商。

### 契約

- `accept_order` 與 `revise_booking` 必須傳入 `expected_demand_revision`，沒有預設值。
  `lock_booking_owner` 在同一次案件列鎖定內核對它與 `owner_revision`，不符即拒絕，不建立 Work、報價、訂單或決策。
- 核對後的版本寫入決策的 `display_payload.demand_revision`。`confirmation_target_hash`、批准內容與根任務快照都涵蓋此欄，
  事後不能改寫。
- 下列三處鎖定案件列後比對現行版本。版本前進、缺少或不是整數時一律拒絕，不以現行版本補值，須重新報價。

| 時點 | 位置 | 拒絕結果 |
| --- | --- | --- |
| 文字旅客確認 | `services/application/booking.py` `BookingAuthority.confirm`，寫入同意之前 | 409，交易回滾，確認碼與同意都不留下 |
| 商家核准 | `FulfillmentService.approve_consent` 的案件鎖之後、寫入批准之前 | 409，同一交易的商家批准一併回滾，沒有授權或任務 |
| 首次派送 | `_assert_dispatch_approval`，在批准內容核對之後、報價來源核對與 claim 之前 | 任務與 Work 改為 CANCELLED，旅客批准撤回，提交後才拋出錯誤，沒有 attempt 或供應商呼叫 |

- 首次派送先核對版本再讀報價來源。來源暫時不可用時，過期任務仍會取消，不會留在 NEW 反覆失敗。
- `BookingAuthority` 建構時不核對版本，它也是派送時的 `authority_factory`。
- 拒絕報價（`decline`）不比對版本，過期報價仍可拒絕。相同冪等鍵的重送取回原結果，不重新判定。
- 任務一旦送出，`reconcile_booking` 與回呼只依原批准標的查核，不受後續改版影響。
- `revise_booking` 的預期版本過期時，整個交易須由呼叫端回滾，原任務不變。後續派送會取消該任務。
- 改版與派送競爭同一案件列鎖。改版先提交則任務取消，派送先提交則任務保留並進入查核。
  派送改為先鎖案件再更新任務，與 `take_over_work` 的次序相同。

### 上線影響

部署前建立、尚未送出的決策沒有此欄位，確認與核准會收到 409，已核准的任務在下一次派送時取消。
這些案件須重新報價。不需要 migration。

### 重現與驗證

`tests/db/full_v1_booking/test_demand_revision.py` 由正式應用入口接單、確認、核准與派送，只有供應來源為合成。
重現提交 `1fbb13cdee49b2b64b4b8004c645f73e50f9f90d` 的產品碼與基線相同，在隔離 PostgreSQL 16.2 執行該檔退出 1，
3 失敗、1 通過、0 略過。

| 改版時點 | 基線結果 | 現行結果 |
| --- | --- | --- |
| 旅客確認前 | 確認回傳 200，寫入同意與商家決策 | `test_stale_quote_cannot_be_accepted[before_confirmation]` |
| 已確認、未核准 | 核准回傳 200，建立批准、授權與任務 | 同上 `[before_approval]` |
| 已核准、未派送 | 供應商寫入 1 次，任務 DONE | `test_stale_task_is_cancelled_before_first_dispatch` |

其餘案例涵蓋缺少版本或型別錯誤的舊決策、預期版本不符、拒絕報價、同鍵重送、報價來源中斷、已派送後對帳，
以及兩個連線的兩種先後順序。各次命令、退出碼與同版 CI 記於本卡 PR。

### 未涵蓋

- `services/application/package_consent.py` 有相同缺口。組合報價未記錄需求版本，改版後旅客仍可同意並進入詢價，
  `services/agency/service.py` 的 `_consent` 也不比對。須另卡處理。
- `services/voice/booking.py` 的 `booking_confirmation` 只比對通話輪次與案件的版本，沒有比對決策內的版本。
  旅客在改版後的輪次確認舊報價時，仍會記下一筆旅客同意。商家核准會拒絕，不會產生授權、任務或訂位。須另卡處理。
- 真人接手而未取消未送任務時，首次派送仍由 `check_booking_resources` 拒絕並保留任務。正式接手入口
  `take_over_work` 會在接手時取消未送任務。

接回位置為原卡的訂位確認與派送開發證據，僅屬 DB 層與合成來源，不登錄為 `real_channels` 或 `native_voice_media`。
