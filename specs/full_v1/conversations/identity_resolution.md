# FV1-CHANNELS-DEV 雙渠道身分與收件判定 v1

以 dev `06d487cb9944cb23a52bc35e0ec949a3c37529d0`、Full V1 第 12 章 F03、ADR 0001 與
`specs/domain/case.schema.json` 為基線。新增單一實例內的同步判定，供原卡 FV1-CHANNELS 接回。

## 呼叫契約與界線

- `services/conversations/identity_resolution.py` 的 `IdentityResolver.receive` 是收件入口。
  由已驗證的渠道接收器組出 Subject，tenant_id 取自租戶上下文，channel 是含帳號與環境範圍的穩定渠道識別，
  subject_id 是渠道內主體。Message 的 display_name、text、conversation_id 與 case_id 都不能證明身分。
  沒有原案提示或驗證時仍收件，回傳空 continuation。
- 由服務端注入唯讀查詢。verified_link 只回傳當下有效、綁定完整 Subject 的 VerifiedLink，
  evidence_ref 是不可重用的查證紀錄引用。visible_case 只提供該租戶、原案、旅客當下允許接續的 CaseView，
  先排除封存案及未獲准的個別訂單、工作，依 Work.case_id 核對歸屬。無權時回傳 None。
  判定器再次核對兩個查詢結果的範圍。不得將渠道輸入直接當作查詢結果，也不得向旅客直接輸出內部引用。
- `split` 由可信更正流程撤回指定 Subject 的指定證據。沒有合併訊息或搬移資料，故無需反向搬移。
  每次讀取以 `current_view` 重查，所有依該證據的案、訂單與工作立即不可見。新證據另判。
  既有回傳值只是當時快照，禁止快取作後續授權。`history` 限內部依原 Subject 核對原文。
- 同 tenant_id、channel、source_event_id 在鎖內只接受一次。首次 CREATED 才可接續，
  相同 Message 為 DUPLICATE，異內容為 CONFLICT，兩者都不重發接續、不回傳原案、不覆寫原文。
  呼叫端需傳入穩定原始欄位。查詢例外向上傳遞，未記入成功收件。
- 沿用 `db/repository/case_repository.py` 的 get_case、take_over_ownership 與 migration 0001 的
  case_record、case_conversation。關聯不變更 current_owner 或 owner_revision，不建立交易、批准或工作控制權。
  實際回覆或操作前仍須由執行層驗證當前授權與所有權。

## 原卡接回位置

FV1-CHANNELS 在正式收件端接入 `db/repository/outbox_inbox_repository.py` 的 record_inbound_event，
按 connector_account_id、environment、producer 對應渠道，沿用原始雜湊、衝突隔離及處理狀態。
本模組只在同一實例內保存原訊息、去重與撤回，重啟或多程序間不共享。
耐久入口 `services/conversations/inbound.py::receive_inbound_message` 先以可信
`producer`、帳號／環境和原始 source event 寫入同交易的 inbox；只有 `CREATED` 才呼叫本
判定器，完成後才標示 `PROCESSED`。同雜湊重送回 `DUPLICATE`，不同雜湊回 `CONFLICT` 並由
repository 隔離，兩者都不交出舊 CaseView。判定器與 inbox 結果不一致會保留 `RECEIVED` 並拋錯，
不假裝已處理。它不把 message 內文當身分或授權，也不自行建立 Work、批准或工具操作。

原卡仍須將證據撤回、原渠道完整紀錄、Case 關聯與接續結果納入耐久流程，處理未完成收件復原，
並接入實際驗證與可見性查詢、人員接手、客訴、多語、附件及外部渠道驗收。

## FV1-CHANNELS 耐久收件接線 v1.2

本次以 `services/conversations/inbound.py::receive_inbound_message` 補回上述耐久入口。
它沒有重作 inbox、Case、Work 或執行模型：同一個開啟中的 tenant transaction 先走正式
`outbox_inbox_repository.record_inbound_event`，再走正式 `IdentityResolver.receive`，最後才
`mark_inbox_processed`。因此重送不重新關聯案件；同 source identity 的不同內容會由既有
conflict table 隔離；兩個渠道即使 source event ID 相同，仍以可信 producer 分開，僅在
兩邊各有 VerifiedLink 時才接續同一 Case。split 後的新 partner 訊息會重新查核而沒有
continuation，web 原訊息與 partner 原訊息都保留。

`tests/db/full_v1_conversations/test_inbound_receipt.py` 以正式 repository、transaction、
inbox table 與 conversation 判定涵蓋這條路徑；只以合成 VerifiedLink／CaseView 替代尚未配置的
實際身分與案件查詢來源，沒有 mock 掉 inbox 或判定邏輯。2026-12-20 本機執行結果如下：

| 驗收情境 | 正式位置與檢查 | 結果／限制 |
| --- | --- | --- |
| 跨渠道可靠關聯、同渠道重送、內容衝突、拆分後重核 | `receive_inbound_message`、`test_cross_channel_receipt_is_durable_deduped_and_rechecks_split` | PostgreSQL 測試因未設定 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL` 跳過；需由 hosted disposable PG 重跑，不能據此宣稱 DB 通過。 |
| 同名未驗證者不得見私單、可見範圍與拆分重判 | `IdentityResolver`、`tests/full_v1/conversations` | 356 passed，0 failed。 |
| 文件／來源與靜態內容 | `python3 scripts/validate_repository.py`、`git diff --check` | 均退出 0；repository validation 顯示 12 原檔、827 文件連結、5 JavaScript。 |

未執行真實渠道、身分提供者、發訊、瀏覽器、供應商或部署。對客輸出、人工接手與控制權仍沿用
`handoff.py`／`outbound.py` 的送出前重判，外部操作仍交由執行層授權與查核；來源內文不會取得
新的工具權限。

## FV1-CHANNELS review reopen 修正 v1.3

此節針對 reviewer 對候選
`8caa0afa7c5af9da7293e39adb83d1856d7d15df` 的三項阻斷 finding 留下可重跑的修正邊界。
舊版先呼叫會修改 `_events` 的 `IdentityResolver.receive`，再寫 `PROCESSED`；任一後續 SQL
或外層交易 rollback 都能留下不存在的 inbox 與已被記憶的 event。新版
`receive_inbound_message` 只呼叫 `IdentityResolver.resolve` 的唯讀可見性判定。耐久
`inbox_event` 是唯一重播與原渠道記錄；`PROCESSED` 才是已完成的 receipt，重送 `RECEIVED`
會以同一筆 row 的 ID 重新判定與標記，`QUARANTINED` 則回 `CONFLICT`，絕不包裝為一般
`DUPLICATE`。

渠道 adapter 在邊界前封裝不可變的 capture：

```json
{
  "source": { "...": "untouched channel body" },
  "receipt": {
    "tenant_id": "trusted tenant", "channel": "trusted channel",
    "subject_id": "trusted subject", "source_event_id": "trusted event"
  }
}
```

`source` 不改寫來源內容；`receipt` 是 adapter 驗簽／tenant 路由後複寫的可信欄位，不能採用
來源本身提供的同名值。入口只接受 migration 0005 支援的 `PRODUCTION`、`SANDBOX`、`MOCK`
或 null environment、非空白 authenticated producer，以及上述整個 capture 的 canonical JSON
SHA-256（UTF-8、鍵排序、無空白、拒絕 NaN）。所以相同 inbox 唯一鍵但不同 Subject 會在寫入前
拒絕，不能靜默當作 duplicate；同一 Subject 換 producer/environment 則由各自 inbox scope
獨立收件，不受 volatile resolver key 影響。

Case／Conversation、identity proof、控制權與對客輸出各自保留原有權威來源：
`case_repository.get_case`／migration 0001 的 case-record and case-conversation 關聯只供可見性
查詢核實；0014 的 identity_link 是驗證／撤回的來源；`handoff.py` 以 owner revision 擋住人員
接手後的 AI output；`outbound.py` 只從重新查得的 OrderTerms 產生公開文字，無單號客訴只回
固定公開引導；0010 asset-rights 的 MARKETING 用途檢查不會因客訴附件或來源正文取得繞過。這個
receipt 邊界不建立 Work、不提升附件用途、不賦予工具或執行權；ACTION 仍由 execution layer
核對批准、所有權、operation key 與外部結果。

### §0.7 finding／驗收證據表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Finding 1：migration 0005 environment CHECK 與新入口未執行 | `inbound.py::_validate_receipt`；`test_inbound.py::test_receipt_validates_schema_environment_hash_and_subject_binding`；`test_inbound_receipt.py` | 舊候選 PG case 傳 `TEST`，違反 `inbox_event.environment` CHECK；改用 `MOCK`。`TEST`、空 producer、錯 hash 或不同 subject receipt 現於 SQL 前拒絕。 | `/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations/test_inbound.py tests/full_v1/conversations/test_identity_resolution.py tests/db/full_v1_conversations/test_inbound_receipt.py --tb=short -rs`：19 passed、1 skipped（無 DB URL）；`py_compile` exit 0。舊候選 SHA 如本節開頭。 | hosted `db-repository-tests` 必須以 migrations 0001–0014 執行 PG case，不能列為本地 DB 通過。 |
| Finding 2：volatile resolver 與 durable inbox rollback／狀態不一致 | `IdentityResolver.resolve`、`receive_inbound_message`；`test_mark_failure_does_not_mutate_resolver_and_received_replay_recovers`、`test_quarantined_replay_is_conflict_not_duplicate` | 舊版 mark/outer rollback 後 `_events` 已留下 key，後續 CREATED 變 resolver duplicate。新版 mark 失敗後 resolver history 仍空；同一 RECEIVED row 可復原並標記，QUARANTINED 重送回 CONFLICT。 | 同一命令實際執行；`tests/full_v1/conversations` 另為 359 passed。 | 交易 rollback 與 row lock 的最終證據需 hosted PostgreSQL；沒有真實渠道。 |
| V1-AT-005、010–012、045：跨渠道、同名、拆分、原文 | `identity_resolution.py`、0005 `inbox_event`、`test_identity_resolution.py`、`test_inbound_receipt.py` | 同名未驗證不給 CaseView；驗證後可跨渠道；split 後重查無 continuation；完整原渠道 capture 存 inbox，不依 process memory。 | 上述 PG case 直接呼叫正式 receipt + repository；identity unit suite同列目標命令。 | verified_link／visible_case 仍為注入查詢；未接真實 IdP。 |
| V1-AT-013、033、034、049、050：人員接手、交還、受控動作與多語對客輸出 | `handoff.py::decide_output/resume_plan`、`outbound.py::prepare_reply/ReplyAccess.confirm` 及既有 conversation tests | receipt 只提出 continuation，不把訊息正文轉成 authority。HUMAN／stale owner version 都在輸出前拒絕；交還重查可見範圍；日期、金額、幣別、時區與限制由服務端 OrderTerms 重建。 | `/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations --tb=short`：359 passed。 | 外部送達、execution authorization 與 connector 查核屬相依 task；此卡未發訊或操作。 |
| V1-AT-053：無單號客訴、內部備註與敏感附件 | `outbound.py::_COMPLAINT/prepare_reply`、0010 asset rights、`test_outbound*.py` | 無單號只可獲公開客訴引導，不讀訂單；internal notes 不是對客 render input；客訴附件不是 MARKETING asset 權利。 | 同上 conversations suite：359 passed；asset-rights 由其既有 DB suite驗證。 | receipt 不新建 complaint／asset；正式客訴寫入由 aftercare repository。 |

建議 hosted command（使用 repository 已有 disposable PostgreSQL fixture）：

```text
python -m pytest -q tests/db/full_v1_conversations/test_inbound_receipt.py --tb=short -rs
python -m pytest -q tests/full_v1/conversations --tb=short
```

## 第 2 輪退修：耐久 conversation 接線 v1.4

候選 `c39bf7271f1460bbf01fc25d545146b49eb4f912` 的 receipt 修正並沒有把
0014 `identity_link`、0001 `case_conversation`／`case_record` 與對客 outbox 接到服務端。
本節的 `services/conversations/durable.py` 是其實際呼叫端，而非另一份純函式說明。
所有方法要求已開啟且已核對 actor 的 `full_v1.store_transaction`；不自行開交易或做外部 I/O。

- `append_verified_identity` 先由 `case_repository.get_case` 核對 tenant 和 Case，再建立
  `case_conversation`，最後以 `full_v1.append_identity` 追加 `VERIFIED` revision。可信 adapter
  必須提供 UUID 型 `IdentityIds`；訊息 display name、text 和渠道內不透明 subject 都不會成為資料庫身分。
- `PersistentIdentityResolver` 每次由最新 `identity_link` revision、開放的 Case、conversation
  join、`order_record` 與 `work` 重查 `CaseView`。`revoke_identity` 以新 `REVOKED` revision
  追加撤權，從另一 resolver 實例讀取也立即無 continuation；既有 inbox 原文不被更改。
- `apply_handoff` 將 `handoff.apply_event` 的判定與 `full_v1.take_over`（Case `owner_revision`
  與 `ownership`）放在同一交易，並追加 Case outbox。`queue_customer_reply` 於同一交易重新
  執行 `decide_output` 和正式 `prepare_reply`，只把重新產生的公開 text 放進 outbox；內部備註、
  成本、附件、CaseView、模型推理和 ACTION 都不在 payload。
- `inbound._validate_receipt` 現同時綁定 conversation_id、case_id；inbox_event_id 和
  processed_at 在入口均拒絕空白。故同一 raw hash 的 `RECEIVED` recovery 不能換 Case 或
  conversation 而取得先前 continuation。

| Finding／驗收項 | 正式位置與最小重現 | 本輪結果 | 未驗項與限制 |
| --- | --- | --- | --- |
| R1 Finding 3 / V1-AT-005、010–013、045 | `durable.py::{append_verified_identity,PersistentIdentityResolver,revoke_identity}`；`test_identity_link_revision_is_durable_across_resolvers` | 測試直接使用 0001/0014 schema、`full_v1.append_identity` 和新 resolver；VERIFIED → REVOKED 後新 resolver 拒絕 continuation。 | 本機沒有 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，PG case 已收集但 2 skipped；hosted disposable PG 必跑。 |
| R1 Finding 3 / V1-AT-033、034、049、050 | `durable.py::{apply_handoff,queue_customer_reply}`，呼叫 `full_v1.take_over`、`handoff.apply_event/decide_output`、`outbox_inbox_repository.append_next_outbox_event`、`outbound.prepare_reply` | 人工接手與公開回覆現在有耐久服務呼叫端；reply payload 僅為已重建公開文字。 | 本輪 VM 只跑純函式 conversations suite；handoff/outbox 的真實 PG transaction 由 hosted DB 驗。 |
| R1 Finding 3 / V1-AT-053 | `queue_customer_reply` 只接 `prepare_reply` 成功回傳值；既有 `insight_repository.asset_has_invalid_ancestor` 仍阻擋 `COMPLAINT_EVIDENCE` 行銷用途 | 無單號客訴維持公開固定引導，不讀私單；本模組沒有把附件升格為 MARKETING。 | complaint/asset 建檔與權利的 DB acceptance 屬既有 aftercare/sources suite，未以 mock 取代。 |
| 新 receipt 綁定缺口 | `inbound.py::_validate_receipt`；`test_receipt_validates_schema_environment_hash_and_subject_binding` | 改 Case 或 conversation 的相同 capture 在 repository 前拒絕；空 inbox_event_id/processed_at 也拒絕。 | PG inbox suite同上。 |

### 第 3 輪退修補充（候選待建）

本輪先以正式 PG fixture 修正兩個可重現的阻斷條件：組織化 tenant 在
`store_transaction` 前建立 `store_membership`，且 raw capture 不再把每次重送都會改變的
`inbox_event_id`／`processed_at` 納入 SHA-256。`IdentityIds.proof_id` 現為獨立的驗證證據；
`traveler_id` 不再寫到 `identity_link.proof_id`。`case_repository.take_over_ownership` 可帶
`expected_owner_revision`，而 durable handoff 鎖定 Case、以條件式 CAS 更新並從耐久 outbox
載入已套用事件。對客 reply 亦先鎖定 Case 並從同一列重讀 owner revision，避免人工接手與
AI 回覆交錯。

| Finding／驗收項 | 正式位置 | 本輪實測結果 | 未驗項與限制 |
| --- | --- | --- | --- |
| R3 PG fixture／重送 | `test_inbound_receipt.py` | 本機 command 收集 2 個 PG case，均因未設定 disposable PG URL 而 skip；fixture 已用 `eng02_test_app_user` membership，cross-channel receipt 已改由 `PersistentIdentityResolver`、0014 identity_link 的 VERIFIED→REVOKED 與 fresh resolver 驗證，replay payload 僅雜湊穩定 capture。 | 必須由 hosted disposable PostgreSQL 執行 migrations 0001–0014。 |
| R3 proof、revision 與耐久 resolver | `durable.py`、`test_durable.py` | `/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations/test_durable.py --tb=short`：3 passed。涵蓋 proof/subject 分離、conversation mismatch 與撤權鎖定。 | SQL/RLS 並發行為只可由 PG acceptance 證明。 |

### 第 3 輪持續修正：耐久所有權與客訴證據

`queue_customer_reply` 不再接受呼叫端的記憶體 `read_state` 作為送出前權威。
`read_handoff_state` 以鎖定的 `case_record.current_owner`／`owner_revision` 加上同案
`Conversation.TAKEOVER`／`Conversation.RETURN` outbox ids 重建 `HandoffState`；Case lock 持續到
公開文字寫入 outbox 的同一交易結束。因此人工接手不會被過期 callback 覆蓋，且 reply payload
仍只有重新產生的公開文字。

`test_no_order_complaint_and_attachment_remain_durable_non_marketing` 直接走 migration 0001 的
`complaint`、0010 的 `asset` 與正式 `insight_repository.asset_has_invalid_ancestor`：無訂單客訴
保留 `order_id IS NULL`、`UNVERIFIED`，附件固定為 `COMPLAINT_EVIDENCE`，schema 拒絕將其更新為
`AVAILABLE`。這不是模型或前端的用途限制。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| R3 durable reply 權威讀取／V1-AT-049 | `durable.py::read_handoff_state`、`queue_customer_reply`；`test_durable.py::test_handoff_state_is_read_from_case_and_durable_event_ids` | 舊路徑可採用外部 `read_state` callback；新版只以已鎖 Case/outbox 重建 state，callback 不再是輸出授權來源。 | `/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations --tb=short`：372 passed，exit 0（pytest 8.3.4）。 | READ COMMITTED 並發排程仍須 hosted disposable PG 以正式 RLS schema 證明。 |
| V1-AT-033、049 耐久接手／交還與 stale replay | `durable.py::apply_handoff`；`test_inbound_receipt.py::test_handoff_return_and_stale_replay_use_case_revision_and_outbox` | PG case 走 0001 Case、0002 Work、0014 ownership，驗證 TAKEOVER→RETURN 後舊 base revision 無法新增 ownership/outbox。 | scoped command：13 passed、4 skipped，exit 0；四個 DB tests 均因未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL` skipped。 | 本機無 disposable PostgreSQL；hosted `db-repository-tests` 必跑 0001–0014，不能列作本機 DB 通過。 |
| V1-AT-053 無單號客訴與敏感附件 | `case_intake.py::{open_unverified_complaint,ingest_complaint_attachment}`；`test_inbound_receipt.py::test_no_order_complaint_and_attachment_remain_durable_non_marketing` | 先前僅有 unit mock；新版 PG case 直接寫入 `complaint`／`asset` 並驗證 schema 禁止 evidence 升為 AVAILABLE。 | scoped command：13 passed、4 skipped，exit 0；四個 DB tests 均因未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL` skipped。 | 本機無 disposable PostgreSQL；hosted `db-repository-tests` 必跑 0001–0014，不能列作本機 DB 通過。 |
| 文件、引用與靜態內容 | 本文件、`scripts/validate_repository.py`、`git diff --check` | 不適用（內容及 repository 靜態核對）。 | `python3 scripts/validate_repository.py`：exit 0（12 originals、827 links、5 JavaScript）；`git diff --check`：exit 0。 | 不驗證真實渠道、身分提供者、送達或供應商。 |

Hosted PG run `50598231937`（候選 `b6aad875`）已確實重現而非略過三個 SQL 缺陷：
`append_verified_identity` 對 aggregate 使用 `FOR UPDATE`（PostgreSQL 拒絕），以及無單號客訴的
`jsonb_build_object` 未定型參數（`IndeterminateDatatype`）。接手／交還 stale replay case 已通過。
修正版改為先鎖定 Case（首個 identity row 也有序列化鎖），再鎖最新 identity row 取 revision；客訴
statement 與 requested outcome 明確轉為 `text`／`jsonb`。此修正版仍待下一個 hosted disposable PG run，
不得把前次 880 passed、3 failed 列為通過。

下一次 hosted run（候選 `5336052`）確認客訴與 handoff PG cases 通過，但 identity cases 以
`InsufficientPrivilege` 失敗：append-only `identity_link` 對 `app_role` 只有 SELECT/INSERT，故
`SELECT … FOR UPDATE` 不可作為鎖。候選 `b1e0538` 改為先鎖 parent Case，再讀 immutable identity
history 的最新 revision；此鎖也涵蓋首次沒有 identity row 的情況。下一個 hosted run 仍待驗，
不得將此描述當作已通過證據。

### 第 4 輪退修：交還查核與公開回覆

修正前的 `resume_after_return` 直接查詢不存在的 `execution_task.case_id` 並回傳 task UUID，
不符合 0002 的 `execution_task.work_id → work.case_id` 關聯與 handoff `operation_key` 契約。
現在查詢以同 tenant 的 composite join 連至 `work`，只取 `execution_task.business_key`。
`apply_handoff` 對 TAKEOVER 僅接受非空白 HUMAN，對 RETURN 僅接受非空白 AI_AGENT；
`queue_customer_reply` 無論輸出用途均覆寫呼叫端 `read_terms`，使 COMPLAINT 可正常走
`prepare_reply`，也不會採用不可信 callback。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| R4-1 交還 UNKNOWN 取錯欄位／operation key | `durable.py::resume_after_return`；`test_durable.py::test_resume_after_return_requires_durable_unknown_reconciliation` | 舊 SQL 讀 `execution_task.case_id`／`id`，正式 0002 schema 會 `UndefinedColumn` 且違反 operation key 契約；新版 JOIN `work` 並回傳 `business_key`。 | 本機 scoped pytest：374 passed、5 skipped、exit 0（pytest 8.3.4）；hosted run `50600583182` 的 `db-repository-tests`：821 passed，包含本 PG case，exit 0。 | 本 VM 無 disposable PostgreSQL URL；已由 hosted 0001–0014 schema 補足。 |
| R4-2 RETURN actor 類型與 actor id | `durable.py::apply_handoff`；`test_durable.py::test_durable_handoff_rejects_wrong_return_owner_or_blank_actor` | 舊條件接受 RETURN + SYSTEM；新版拒絕 SYSTEM 與空白 AI actor id，避免持久 owner 與回傳 mode 不一致。 | 本機 durable adapter 11 passed；hosted run `50600583182` 的 `db-repository-tests` 821 passed、`db-migration-lifecycle`/`validate` 成功。 | 無真實渠道或供應商交付驗證；不屬本修正的 PG 缺口。 |
| R4-3 ORDER_TERMS／COMPLAINT 回覆、read_order_terms 與人工接手 | `durable.py::queue_customer_reply`、`read_order_terms`；`test_durable.py::test_durable_reply_binds_server_read_terms_for_both_public_purposes`；`test_inbound_receipt.py::test_return_resume_and_customer_replies_use_real_work_order_and_outbox` | 舊 COMPLAINT 未帶 `read_terms` 導致 `prepare_reply` TypeError；新版兩種 purpose 都綁定服務端 lookup。PG case 建立正式 Case/Work/UNKNOWN task/quote/order，驗證 OrderTerms outbox、無單號 COMPLAINT reply 及 TAKEOVER 後阻擋 AI。 | 本機 scoped pytest 374 passed、5 DB skip；hosted run `50600583182` 的 `db-repository-tests` 821 passed，該 PG case 明確 PASS。 | 不驗證正式身分提供者、渠道送達或外部供應商。 |

本輪本機命令（Python 3、`/tmp/fv1channels-venv`）：

```text
/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations --tb=short
# 371 passed
/tmp/fv1channels-venv/bin/python -m pytest -q tests/db/full_v1_conversations/test_inbound_receipt.py -rs --tb=short
# 2 skipped：VM 未設定 disposable PostgreSQL URL
```

### 第 3 輪單元 C（候選待建）

`services/conversations/case_intake.py` 現將原先只有純輸出判定的邊界接到正式
repository：`open_unverified_complaint` 只允許既有 Case 下建立 `complaint`，明確以
`order_id=NULL`、`UNVERIFIED` 寫入並在同交易追加 outbox；它不查詢姓名、訂單或
付款資料。`ingest_complaint_attachment` 一律寫成 `COMPLAINT_EVIDENCE`，不接受
marketing purpose 或 proposal；0010 的 schema 與 `insight_repository` 因而繼續阻止
它進入可發布資產集合。渠道回答只允許 `source_context.lookup` 的
`guest_terms` Question；內部備註拒絕成為旅客輸入。模型只可提出
`ASK_MISSING_INFO`、`OPEN_COMPLAINT` 或 `REQUEST_HUMAN`，不能藉由來源文字或 intent
帶入退款、發布或其他操作。

| Finding／驗收項 | 正式位置與修改邊界 | 命令與結果 | 未驗項與限制 |
| --- | --- | --- | --- |
| R3 單元 C / V1-AT-053 | `case_intake::{open_unverified_complaint,ingest_complaint_attachment}`；`test_case_intake.py::test_no_order_complaint_never_looks_up_an_order` | `/tmp/fv1channels-venv/bin/python -m pytest -q tests/full_v1/conversations --tb=short`：368 passed。最小測試核對 complaint INSERT 固定 NULL order 與 UNVERIFIED，附件固定 COMPLAINT_EVIDENCE。 | SQL/RLS 與 asset 實際寫入須由 hosted disposable PG 跑 0001/0010/0014；本機無 URL。 |
| R3 單元 C / V1-AT-005、050 | `case_intake::{channel_answer,accept_model_intent}`；`test_case_intake.py::{test_channel_answer_only_uses_guest_terms,test_model_cannot_turn_source_or_intent_into_operation}` | 同上：只允許 `guest_terms` 進 source lookup；內部備註與退款／發布等模型 intent 均拒絕。 | 真實渠道 adapter、來源授權與 UI 發送不在本 VM 執行。 |

## 驗收紀錄

基線沒有此模組或同等雙渠道入口。先跑下列窄測試的前兩例，退出 2，收集時缺模組，
無法動態判定舊版是否誤洩或重複接續。首次實作 `79757deb321ad7e0ca33d02e617bdd292e66513b`
兩例通過。以下為 `d7dee9ef4147c1c3da75ff896a4937f423d65c52` 的實作與測試，交審版只補本契約。
測試以字典模擬可信查詢，直接呼叫判定器。無前輪退修。

| 驗收情境 | 修改與測試依據 | 結果與未驗範圍 |
| --- | --- | --- |
| 同名異人 | _resolve、test_same_name_and_local_id_are_not_identity、test_wrong_evidence_binding、test_wrong_case_scope | 未驗證、不同旅客、範圍錯置均無私單或工作。未驗正式身分提供者 |
| 接續與拆分 | split、current_view、test_split_rechecks_orders_and_work_without_rewriting_history | 原案可接續，拆分後舊證據無效、原文保留、新證據按新範圍回傳。未驗持久化 |
| 重播與租戶隔離 | receive、test_replay_continues_once、test_tenant_scopes_replay_evidence_and_split、test_concurrent_replay、test_conflicting_event_cannot_replace_original | 同事件 32 次並行僅一次接續，跨渠道及跨租戶獨立。未驗跨程序 |
| web 與 partner 合成正反例 | tests/full_v1/conversations/test_identity_resolution.py 全檔 | 16 通過、0 失敗、0 略過。未連真實渠道 |

使用 db/requirements.txt 的本機環境，三項退出碼均為 0。

- `python -m pytest -q tests/full_v1/conversations/test_identity_resolution.py`，結果如表。
- `python -m pytest tests --ignore=tests/db -q`，216 通過、0 失敗、0 略過、288 警告。
- `python3 scripts/validate_repository.py`，12 原檔、371 本機文件連結、5 段 JavaScript 通過。

本機未跑 PG、瀏覽器、正式供應商或部署。候選 SHA、同版 CI 與 Claude 獨審以 PR 和任務交接紀錄為準。

## FV1-CHANNELS-DEV-9 識別集合修訂 v1.1

接續 #158，基線為 dev `1227d94190b71b02afbc20727f59ba91e80b921d`。
FV1-CHANNELS 接回時，案件可見性查詢與交還查詢均須回傳正式 `CaseView` 或 None。
`CaseView.__post_init__` 要求租戶、案件、旅客識別非空白，order_ids 與 work_ids
各為內建 tuple，成員均為非空白的內建 str。允許空 tuple，保留原值，不裁切或轉型。
任一欄不符即拋出 ValueError，查詢例外沿用收件失敗語意，修正後可重試同一事件。
非 CaseView 的替代物件不可接續。讀取成交條件前及回傳文字前均以完整訂單識別重新比對。
交還直接按種類比對完整引用。

### 修復與驗收紀錄

使用 Python 虛擬環境與 pytest 8.3.4，僅以合成資料模擬上游查詢。
`ec855fe` 只在基線加入下列測試檔前兩例，`cff98ee` 修正正式程式，
`d9eb9edcce95340e99bd325cd507edb490b56796` 補齊回歸。交審版僅再補本節，
完整候選 SHA 見本卡 handoff 與 PR。

| 驗收情境 | 正式路徑與測試定位 | 舊版與修正結果 |
| --- | --- | --- |
| 字串 order-123 誤授權 order-1 | outbound.prepare_reply、CaseView.allows_order、test_partial_order_never_reads_terms | 舊版讀取 order-1 並回傳 TWD 2480，新版建構即拒絕，成交查詢零次 |
| 交還誤留單字元 | handoff.resume_plan、test_resume_never_splits_identifiers | 舊版由 o1、w1 留下 o、w，新版拒絕建立錯誤快照 |
| 容器、成員及歷史 | CaseView.__post_init__、IdentityResolver.receive、test_invalid_collection_does_not_record_event | 新增雙欄拒絕回歸，原文保留，修正後可首次收件 |
| 空集合、租戶及替代物件 | IdentityResolver._resolve、resume_plan、test_empty_or_out_of_scope_view | 空集合可接續但無可見引用，異租戶或替代物件無接續，皆不讀條件 |
| 精確匹配、複核與拆分 | ReplyAccess.confirm、confirmed_view、split、test_confirm_rechecks_exact_order_after_authorized_read、test_cross_channel_exact_match_and_split | 合法完整訂單可跨渠道讀取，複核只剩長識別時不回傳文字。撤回後不可讀或交還，另一渠道與兩份原文保留 |

- `python -m pytest -q tests/full_v1/conversations/test_case_view_identifiers.py` 在基線加測試後 2 失敗（退出 1），修正後 2 通過，補齊後 33 通過（均退出 0）。
- `python -m pytest -q tests/full_v1/conversations/` 共 249 通過，無失敗或略過（退出 0）。
- `python3 scripts/validate_repository.py` 通過（退出 0），核對 12 原檔、636 本機文件連結及 5 段 JavaScript。
- Antigravity2 獨審及 hosted CI 由候選流程記錄。未跑資料庫、瀏覽器、真實供應商或部署，未發送訊息。正式持久化、派送與外部驗收仍由 FV1-CHANNELS 接回。

## FV1-AUTH-LINK：提交／投遞前的正式 link 重查

本卡沿用 `services/conversations/identity_link.py` 的共同 gate，唯一的 PostgreSQL
adapter 是 `services/authorization/identity_link_reader.py::PostgresIdentityLinkReader`；不在
conversation 層保留第二套 reader。它先從 `scope` 取得 app-role/RLS tenant 與 environment，
在任何 UUID 送入 SQL 前驗證完整 `Binding`，再重讀 `session_grant`、最新不可變
`identity_link` revision 與 session 狀態。讀取同時綁定 tenant、grant、session、conversation、
channel identity、subject、Case、resource 與 purpose；channel 或 voice session 不再 ACTIVE、
environment 不同、撤權／換 proof／到期或跨 tenant 時，都在 callback 前拒絕。這不以電話、
Email、姓名或裝置推斷旅客，也不快取 session grant。

### §0.7 finding／驗收證據表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| reader 重複／session liveness | `authorization/identity_link_reader.py`；`conversations/identity_link.py`；`test_identity_link_reader.py::{test_closed_session_denies_submit_and_delivery_before_callbacks,test_latest_revision_race_rechecks_submit_and_delivery_separately}` | 原本有兩套不相容 reader，conversation reader 未檢查 closed／disconnected session；現僅保留 authorization reader，查詢要求 ACTIVE channel 與 voice session，並以兩條 app-role connection 模擬撤權競態。 | hosted disposable PostgreSQL 必跑此正式 migration 0001–0015 case；本機未提供 DB URL。 | VM 無 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`；不可把 skip 視為 PG 通過。 |
| `verified_scope`／UCV-AT-001、004、012 | `identity_link.py::{identity_challenge_state,require_identity_access}`；`PostgresIdentityLinkReader.read`；`test_identity_link.py::{test_challenge_lifecycle_and_public_only_gate_do_not_turn_contact_clues_into_private_access,test_reader_rejects_invalid_or_wrong_environment_before_query}` | challenge 明確區分 `ISSUED`、`VERIFIED`、`EXPIRED`、`MISMATCH`；電話／email／姓名／裝置線索在未驗證時只可 `PUBLIC`，拒絕 ORDER／PAYMENT／ADDRESS／RECORDING／INTERNAL_NOTE。VERIFIED 仍必須走完整 grant/case/resource/purpose gate；`BOOKING_CONTACT` 與 OTP／登入主體同樣由 grant SQL 綁定特定 order resource 與 purpose。 | `/tmp/fv1thread-env/bin/python -m pytest -q tests/full_v1/authorization tests/db/full_v1_authorization/test_identity_link_reader.py --tb=short -rs`：21 passed、14 skipped、exit 0（pytest 8.3.4）。 | VM 無 disposable PostgreSQL；RLS 與三種 method 的正式 schema case 待 hosted。 |
| `revoke_relink`／UCV-AT-004 | `context.build_agent_context`、`thread_scope.check_proposal`、`identity_link.py::authorize_current_link`；`test_identity_link.py::test_revoke_relink_invalidates_rebuilt_agent_context_and_uncommitted_proposal`；`test_identity_link_reader.py::{test_latest_revision_race_rechecks_submit_and_delivery_separately,test_split_reconnect_and_new_account_preserve_history_but_deny_old_binding,test_short_lived_grant_uses_pg_clock_and_cannot_be_renewed_by_new_proof}` | current snapshot rebuild and proposal validation reject revoked、revision changed、account switch and split/relink; submit/delivery independently reread the session grant. Append-only conversation event／identity audit is never deleted. | 同上；hosted disposable PostgreSQL 必跑競態、expiry、session grant/replay 與 split/reconnect case。 | durable ingress 的 cache eviction 接線不在本卡可寫範圍；本卡不保留或重用 context/grant/proposal，而是在每個讀取／效果邊界重建並拒絕陳舊值。 |
| `identity_db`／F03、F11、V1-AT-010..012、043、051 | `PostgresIdentityLinkReader` 使用 `conversation_repository.scope`、`session_grant`、`identity_link`、`channel_session` 及 `voice_session` 的正式 schema，並以 `s.thread_id` 綁定 Binding thread。 | native 跨店 binding 在 SQL 前拒絕；re-tenanted 的 foreign UUID binding 會到 app-role/RLS SQL 後以無 current grant 拒絕。錯 thread 同樣無 grant；VOICE 的 `voice_session` DISCONNECTED／CLOSED 即使 channel_session 仍 ACTIVE 亦拒絕。 | 同上；`python3 -m py_compile services/authorization/identity_link_reader.py services/conversations/identity_link.py tests/full_v1/authorization/test_identity_link.py tests/db/full_v1_authorization/test_identity_link_reader.py`：exit 0；`git diff --check`：exit 0。 | 所有 14 PG case 因未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL` skipped，必須由 hosted `db-repository-tests` 提供正式 PG 成功證據；未連接真實 IdP、渠道或供應商。 |

未新增套件、外部服務或 OSS 元件，OSS-02 的版本、授權、成本、退出與復原欄位不適用。回復是停止新 reader 的呼叫端並保留 append-only identity／audit 歷史；不得刪除或改寫已存在的 link／event。
