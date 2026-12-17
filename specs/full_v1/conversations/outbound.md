# FV1-CHANNELS-DEV-3 多語對客文字 v1

基線為 dev `b7a97536fb2bb5cd5899579595924d387b4990aa` 與 Full V1 第 12 章 §6 F03。
本次新增 `services/conversations/outbound.py::prepare_reply`。基線的 conversations 只有收件身分與接手判定，
搜尋 services 及 db/repository 未找到呼叫 current_view、decide_output 的正式對客發送端。
原卡 FV1-CHANNELS 保留正式接線、持久操作與外部驗收。

## 輸入與接回位置

1. 由服務端在送出前取得已驗證渠道的 Subject、該渠道當前案件與回合的 AiOutput，以及最新 HandoffState。
   依 migration 0001 case_record.current_owner、owner_revision 和接手紀錄組態，沿用 handoff.decide_output。
   只接受同租戶同案、現版、無 operation_key 的 AI REPLY。不得採用訊息自述的身分、版本、工具或權限。
2. ORDER_TERMS 經 identity_resolution.IdentityResolver.current_view 重查當下可見訂單。
   服務端注入的 read_terms(tenant_id, case_id, traveler_id, order_id) 只回傳當下獲授權且完整核實的
   OrderTerms，缺失、衝突或不適用時回 None。回傳後再次核對四欄。不得把收件快照或模型參數當作查詢結果。
3. 正式轉接須按 migration 0004 order_record 的同租戶案件與訂單讀取 total_*，
   對應 specs/domain/common/money.schema.json 的 Money。scale_for(currency, currency_scale_ref)
   從該租戶的版本化設定取得小數位數，未知或不相符回 None。保留整數字串精度，不自行換匯。
   services/source_context/service.py 的 order_terms 讀取營運角色可查的 quote_snapshot.content，
   仍須核實適用版本、日期、IANA 時區、集合點與完整限制。model.resolve 對即時交易問題要求指定來源。
   不傳出原始 content、CaseView、Answer、附件、成本、內部備註、工具、推理或任何引用。
4. 目前僅涵蓋 zh-TW、en 的合成對照。集合點接受 MAIN_ENTRANCE、LOBBY，限制接受 NON_REFUNDABLE、
   AGE_18_PLUS、NO_MEALS 的非空 tuple。未映射或缺漏時拒絕，轉接端不得先丟棄未知限制。
   COMPLAINT 不帶單號時只產生固定引導，無需驗證旅客或查單，也不承諾已立案、補償或結案。
5. 有擬稿就以 draft 傳入並與重建文字完全比對，連額外承諾或標點差異都拒絕。未提供時直接產生範本文字。
   僅可使用回傳的純文字，None 或查詢例外必須停止，不得回退到原稿。母卡須在同一交易核對收件目標、
   身分撤回、案件版本及條件，寫入耐久 outbox，重試前重新判定。送達證據另由
   services/delivery/notification_state.py 的 project_notification 依事件判定。此函式不取得工具權限或呼叫渠道。

## 驗收紀錄（協作規範 §0.7）

首次開發，無前輪退修。基線無此入口，舊版行為重現不適用。以下實作與測試版本為
`cc668fcedd096e76681f4b68502e9bc3199bb5c5`，交審版僅補本契約。以合成查詢取代身分、成交來源與精度設定，
實際執行 IdentityResolver、apply_event、decide_output 與 prepare_reply。

| 驗收情境 | 實作與 test_outbound.py 案例 | 本機結果 | 未驗範圍 |
| --- | --- | --- | --- |
| 授權與可見欄位 | prepare_reply、test_only_public_text、test_denied_before_lookup、test_wrong_scope_or_unsafe_facts | 只回固定欄位，錯租戶、案、旅客、訂單均拒絕 | 真實來源與權限查詢 |
| 多語交易核對 | _render、_price、test_changed_draft、test_connector_precision | 日期、時區、金額、幣別、集合點、限制改動均擋下，0 與 3 位精度保留 | 正式語系端到端 |
| 指令、拆分與人工接手 | prepare_reply、test_split_after_draft、test_takeover_and_return、test_denied_before_lookup | 原文不改權限，拆分、接手及交還後舊版拒絕 | 多程序原子性與持久操作 |
| 無單號客訴 | test_unverified_complaint_without_order、test_takeover_and_return | 可引導未驗證旅客，無交易查詢，人工期間拒絕 | 正式客訴流程與渠道送達 |

使用 db/requirements.txt 環境，以下退出碼均為 0。

- `python -m pytest -q tests/full_v1/conversations/test_outbound.py`，37 通過，無失敗或略過。
- `python -m pytest tests --ignore=tests/db -q`，688 通過，無失敗或略過，307 個警告。
- `python3 scripts/validate_repository.py`，12 原檔、426 本機文件連結、5 段 JavaScript 通過。

未執行 PG、瀏覽器、真實供應商、真人聯絡或部署。候選 SHA、Antigravity2 獨審與 CI 以 PR 和機器交接紀錄為準。
