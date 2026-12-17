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
原卡須將證據撤回、原渠道完整紀錄、Case 關聯與接續結果納入耐久流程，處理未完成收件復原，
並接入實際驗證與可見性查詢、人員接手、客訴、多語、附件及外部渠道驗收。此版無正式呼叫端或資料庫變更。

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
