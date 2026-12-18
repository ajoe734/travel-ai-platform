# FV1-CHANNELS-DEV-3 多語對客文字 v1

基線為 dev `b7a97536fb2bb5cd5899579595924d387b4990aa` 與 Full V1 第 12 章 §6 F03。
本次新增 `services/conversations/outbound.py::prepare_reply`。基線的 conversations 只有收件身分與接手判定，
搜尋 services 及 db/repository 未找到呼叫 current_view、decide_output 的正式對客發送端。
原卡 FV1-CHANNELS 保留正式接線、持久操作與外部驗收。

## 輸入與接回位置

1. 由服務端在送出前取得已驗證渠道的 Subject、該渠道當前案件與回合的 AiOutput，並注入必填的 read_state(tenant_id, case_id) 讀取最新 HandoffState（v1.2）。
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

## FV1-CHANNELS-DEV-4 訂單回覆撤權重判 v1.1

從指定 dev `5890e492d38d5148cdc7a33d7cfe67b766414b6f` 快轉至
`43d2e9091216ad52d5e26aced736abeda200c030`，期間只有發布模組異動。本修訂補充上方第 2、3 步。

`prepare_reply` 保留讀取前的權限檢查與成交資料四欄比對。在 `_render` 完成最後的
`scale_for` 查詢後，以原 Subject 和案件再次呼叫 `IdentityResolver.current_view`。
`identity_resolution.py::_resolve` 重新核對渠道主體、證據撤回、租戶、案件與當前旅客。
`outbound.py::prepare_reply` 要求旅客仍與查單時相同，且原訂單仍可見。即使新旅客看得到同一單、
擬稿完全相符，旅客改綁後仍回 None。其他工作或訂單清單異動不影響本單。
兩次查核各自持鎖，鎖內的身分與案件查詢限同步本機唯讀，成交與精度查詢均在鎖外。

核對全庫 Python 呼叫端，正式輸出入口為 `prepare_reply`，直接呼叫位於
`tests/full_v1/conversations/test_outbound*.py`。人工交還的 `handoff.py::resume_plan`
讀取可見引用，沒有產生訂單文字。收件、歷史與無單號客訴沿用原契約。
FV1-CHANNELS 須在實際發送與重試前重判權限，接回上方第 5 步的耐久交易與送達驗證。
本次快照僅涵蓋函式內最後查核時點。

### 驗收紀錄（協作規範 §0.7）

首次交審。舊版加回歸案例為 `5234052cacb3547d8e5e72095f56977d663d80ed`，
修正為 `0e9e3206b3cc0bbd23a5ceb9683f8dd7c4765418`，後續僅補本契約。
下表 A、B、C 使用 db/requirements.txt 環境，合成身分、案件、成交與精度來源，執行正式判定。

| 觸發情境 | 依據與案例 | 舊版 → 修正 | 驗證 | 未驗範圍 |
| --- | --- | --- | --- | --- |
| 查單中拆分且來源仍回原單 | prepare_reply、test_split_during_read_terms | 洩露日期、TWD 2480、集合點與限制 → None，保留原文 | A | 真實訂單來源 |
| 格式化時拆分、改綁、移除訂單、錯租戶或錯案 | current_view、prepare_reply、test_access_changes_during_formatting | 五例回傳舊稿 → 五例均拒絕 | A | 跨程序撤權 |
| 合法訂單、拆分後無單號客訴與原文 | test_unrelated_visibility_change_and_complaint_after_split | 前後均通過 | A | 正式渠道與客訴流程 |
| 身分、接手與多語限制 | test_identity_resolution.py、test_handoff.py、test_outbound.py | 既有行為回歸通過 | B、C | PG、瀏覽器與實際送達 |

- A `python -m pytest -q tests/full_v1/conversations/test_outbound_revocation.py` 舊版 6 失敗、1 通過（退出 1），修正後 7 通過（退出 0）。
- B `python -m pytest -q tests/full_v1/conversations` 73 通過（退出 0）。
- C `python -m pytest tests --ignore=tests/db -q --disable-warnings` 962 通過、307 警告（退出 0）。
- 修正後上述測試均無失敗或略過。候選 SHA、靜態檢查、CI 與獨審結果依本卡交接及 PR 紀錄。

## FV1-CHANNELS-DEV-5 對客文字輸出前重查接手版本 v1.2

基線 `42cc6cb3587840f3b485c7c10a980ced7485eb3c` 已含 DEV-4 的
`c30fb4c365df4ae32620c1eea6b5c44be8b1b5ba`。本版取代第 1 步的單次 state 快照。
服務端每次呼叫 read_state 都須從權威來源取得當前狀態，不得沿用入口快照。
prepare_reply 在查單或選取客訴文字前，以及文字與擬稿比對通過後，均以原 AiOutput
的 tenant_id、case_id 讀取狀態，交由 decide_output 判定同一份 AiOutput。
訂單路徑保留 DEV-4 的第二次 current_view，完成後才做最後一次接手查核。
狀態缺失、跨租戶、跨案、人工處理或版本不同均回 None。讀取例外向上傳遞，呼叫端須停止輸出。
交還 AI 後必須依新版本重新產稿。無單號客訴同樣重判接手狀態，仍不查私單。

兩種查核分開進行，各自只涵蓋最後讀取時點。FV1-CHANNELS 於第 5 步接回，
在耐久寫入及重試前核對目標、權限與版本，另取送達證據。

### 驗收紀錄（協作規範 §0.7）

首次交審。舊版含重現案例 `8a45c751c2f03cc6ea4f8c42a49b9b18e54144ff`，
修正版含完整測試 `de8b1b3aac1c9cb03e11ab106f59ae4028a4e13e`，後續僅更新契約。
使用 db/requirements.txt 環境與合成來源，執行正式 apply_event、decide_output 及 IdentityResolver。

| 觸發情境 | 原始碼與案例 | 舊版 → 修正版 | 驗證 | 未驗範圍 |
| --- | --- | --- | --- | --- |
| read_terms 或 scale_for 期間 AI v0 轉 HUMAN v1 或再交還 AI v2 | outbound.py 的 allowed_now、test_change_during_lookup | 四例均回 TWD 2480 舊稿 → 四例均回 None | A | 跨程序交易 |
| 缺失、錯租戶、錯案、人工、過期、讀取逾時 | test_final_state、test_missing_at_entry、test_read_error_never_returns_draft | 舊版無重讀介面 → 拒絕或傳遞例外 | A | 真實狀態來源 |
| 同版訂單、客訴及撤權 | test_only_public_text、test_final_state、test_outbound_revocation.py | 保留雙語事實與撤權判定，客訴不查私單 | B、C | 正式渠道 |
| 快照入口與呼叫端 | prepare_reply 及 test_outbound{,_revocation,_handoff}.py | 全部改用必填 read_state | D、B | 耐久寫入、重試與送達 |

- A `python -m pytest -q tests/full_v1/conversations/test_outbound_handoff.py` 舊版 4 失敗（退出 1），修正版 19 通過（退出 0）。
- B `python -m pytest -q tests/full_v1/conversations` 92 通過（退出 0）。
- C `python -m pytest tests --ignore=tests/db -q --disable-warnings` 1079 通過、307 警告（退出 0）。
- D `git grep -l prepare_reply -- '*.py'` 僅上列四檔（退出 0）。
- 修正版無測試失敗或略過。未執行 PG、瀏覽器、真實供應商、發訊或部署。最終 SHA、靜態檢查、獨審與 CI 依交接及 PR 紀錄。

## FV1-CHANNELS-DEV-6 最後查核的一致性 v1.3

接續 #97、#103，基線 `a863a0bc21e397c2bd967e1239d43b17f05a017a` 包含指定的
`5733b243fd3390bd9e8be8b7ed5c50c248710040`。本節取代 v1.1、v1.2 分開做的最後判定。
服務端以必填的 `access=ReplyAccess(resolver, read_state)` 呼叫 `prepare_reply`，
移除原先分開的兩個參數與 allowed_now。入口仍先核對接手與查單權限，查單及精度讀取都在鎖外。

1. 成交資料與擬稿比對通過後，`ReplyAccess.confirm` 先用原 AiOutput 讀取並核對接手狀態。
   無單號客訴到此為止，全程不讀身分、案件、訂單或精度。
2. 訂單經 `IdentityResolver.confirmed_view` 在鎖內記下可見性版本，依原 Subject 與案件重新
   解析可見範圍。釋鎖後再讀一次接手狀態，兩次都要通過同一 AiOutput 的 decide_output。
   read_state 必須讀取當前權威值，接手版本依 apply_event 單調遞增且不可重用。
   因此即使身分查詢期間接手又交還，也無法用舊版通過。
3. 最後在鎖內確認可見性版本未變，並以不可變快照核對原旅客與訂單。共同有效時點為
   最後一次接手讀取。split 自動推進可見性版本，其他本機改綁與案件可見性寫入須在同一
   resolver 的 `with resolver.visibility_change():` 內更新。此區段及 verified_link、visible_case
   只允許同步本機資料存取，不得重入解析器。read_state 在鎖外，可同步觸發 split。
   版本涵蓋整個實例，確認途中即使其他主體寫入也會保守拒絕。版本不符回 None，
   查詢異常向上傳遞，均不得回退到擬稿。

這項保證限共用上述寫入邊界的單一實例。FV1-CHANNELS 從第 5 步接回，將跨程序權威讀取、
發送前重判與耐久 outbox 寫入納入同一交易，重試時重判，另驗正式渠道與送達證據。

### 驗收紀錄（協作規範 §0.7）

首次交審。舊版加重現測試 `ab59b9acc8e1ea8a9fe937e7363fb98d04862f87`，修正及完整測試
`f68d8912d16a863df3ad4524328e83536c4c6acc`，後續僅更新本契約。合成來源搭配正式
IdentityResolver、prepare_reply、apply_event 與 decide_output，使用 db/requirements.txt 環境。

| 觸發情境 | 原始碼與案例 | 舊版 → 修正版 | 命令 | 未驗範圍 |
| --- | --- | --- | --- | --- |
| 第二次 read_state 內 split、改綁或撤單後回原 AI v0 | outbound.py 的 ReplyAccess.confirm、test_outbound_interleaving.py 的 test_final_lookup | 三例均回含日期、TWD 2480、大廳與限制的完整舊稿 → 三例均 None | A | 真實身分來源 |
| 身分讀取期間接手、交還、案件逾時，或最後確認期間撤權 | identity_resolution.py 的 confirmed_view、visibility_change 與同上案例 | 保留原三例拒絕或傳遞例外，第三次讀取新增三例均拒絕 | A | 跨程序同步 |
| 合法雙語與無單號客訴、各次接手查詢異常 | test_outbound.py 的 test_only_public_text、test_unverified_complaint_without_order，test_outbound_handoff.py 的 test_final_state、test_read_error_never_returns_draft | 原文保留、客訴不查私單、逾時不回稿 | B、C | 正式渠道 |
| 所有輸出端、既有撤權與回歸 | prepare_reply 與 test_outbound{,_handoff,_revocation,_interleaving}.py | 全部採 ReplyAccess，無舊入口 | B、C、D | 同版獨審、CI 依機器交接與 PR |

- A `python -m pytest -q tests/full_v1/conversations/test_outbound_interleaving.py --tb=short` 舊版 3 失敗、3 通過、0 略過（退出 1），修正版 9 通過（退出 0）。
- B `python -m pytest -q tests/full_v1/conversations` 102 通過（退出 0）。
- C `python -m pytest tests --ignore=tests/db -q --disable-warnings` 1202 通過、307 警告（退出 0）。
- D `git grep -l prepare_reply -- '*.py'` 僅上列五檔（退出 0）。
- `python3 scripts/validate_repository.py` 通過 12 原檔、532 本機文件連結、5 段 JavaScript（退出 0）。

修正版測試均 0 失敗、0 略過。未執行資料庫、瀏覽器、真實供應商、發訊、送達或部署。
