# FV1-CHANNELS-DEV-2 人工接手與交還判定 v1

基線：dev `300ab8ade93afa6f77fb4fbe7503a51aed9f72ed`、#42 `identity_resolution.py`、ADR 0001 與
`db/repository/case_repository.py` 的 `take_over_ownership`。原卡 FV1-CHANNELS 保留原交付與外部驗收；
本卡只提供可獨立驗證的純判定，未實際聯絡旅客，也不代行外部操作。

## 呼叫契約

- `services/conversations/handoff.py` 不持有記憶體身分庫、工具授權或收件流程。呼叫端從權威狀態
  （case 的 current_owner／owner_revision 及人工接手紀錄）讀成 `HandoffState`，以條件更新寫回 `apply_event` 的結果。
- `apply_event(state, event)`：同租戶同案才處理。`event_id` 已套用為 DUPLICATE；`base_version` 小於現版為 STALE
  （晚到舊交還不能恢復 AI）；大於現版或跨租戶為 REJECTED；目標模式相同為 NO_CHANGE；其餘 APPLIED 且版本加一。
  只有 APPLIED 需寫回。
- `decide_output(state, output, unknown_operations)`：每次 AI 回覆（REPLY）或擬定操作（ACTION）送出前重判。
  人員處理中一律 HUMAN_HANDLING（舊回合、新回合皆同）；輸出所見版本與現版不同為 STALE_VERSION，
  故接手前的擬稿交還後也不能送出，須由 AI 依新版本重新產生；跨租戶或跨案為 TENANT_MISMATCH；
  REPLY 僅允許 operation_key 為 None，否則為 REPLY_HAS_OPERATION_KEY；
  ACTION 省略未知操作清單為 EVIDENCE_REQUIRED，完整 operation_key 命中為 CHECK_REQUIRED，均不得送出。
- `resume_plan(state, items, unknown_operations, visible_view)`：交還後只保留已確認且 `visible_view`
  （如 `IdentityResolver.current_view`）當下仍可見的訂單與工作；NOTE 僅保留已確認者。原訊息不改寫，
  `pending_checks` 保留未知操作查核義務。仍由人員處理、尚未交還或不可見時回傳 None。
- 已送出的操作不因接手撤回；其結果由執行層查核，本模組只阻止以相同 key 再送。

## 驗證邊界與原卡接回

測試為純判定與合成雙渠道案例（含既有 `IdentityResolver` 拆分重判）。持久交易邊界**尚未驗證**：
狀態讀取與條件更新的原子性、與 `outbox_inbox_repository.record_inbound_event` 的同交易寫入、多程序競爭、
真實渠道、供應商與上線均未執行。原卡 FV1-CHANNELS 須在正式入口接入：(1) 送出回覆／操作前同交易讀
版本呼叫 `decide_output`；(2) 接手／交還事件以 `apply_event` 條件更新並寫 outbox；(3) 交還後以
`resume_plan` 接 `current_view` 與執行層未知操作清單。

## 原卡前置與對照

原卡 FV1-CHANNELS 的前置為 FV1-EXECUTION、FV1-SOURCES、FV1-DELIVERY；本卡不實作也不替代它們，僅提供純判定，
接回時由原卡於這些前置完成後接入。持久層對照 `db/repository/full_v1/__init__.py::take_over`
（呼叫 `case_repository.take_over_ownership`，以 owner_revision 做條件更新）；`HandoffState.version`
應映射該 revision，本卡未驗證此映射的實際交易行為。

## 驗收對照（AI_COLLABORATION_GUIDE §0.7）

| # | 驗收 | 實作 | 測試 |
|---|------|------|------|
| 1 | 接手後拒絕新舊回合 AI 回覆與操作，不影響他案 | `decide_output` | `test_takeover_blocks_old_and_new_turn_outputs`、`test_other_case_unaffected` |
| 2 | 重播不重複轉移；晚到舊版不恢復 AI | `apply_event` | `test_replay_does_not_transfer_twice`、`test_late_old_return_cannot_resume_ai`、`test_future_version_and_cross_tenant_events_rejected` |
| 3 | 交還只接續已確認且可見上下文，保留原訊息與未知操作查核 | `resume_plan`、`ContextItem` 驗證 | `test_resume_keeps_only_confirmed_visible_context`、`test_unknown_sent_operation_requires_check_first`、`test_dual_channel_visibility_...`（含 `history` 原訊息） |
| 4 | 合成雙渠道：跨租戶拒絕、接手與送出交錯、身分拆分回歸 | 同上 | `test_cross_tenant_outputs_rejected_in_both_modes`、`test_interleaved_send_and_takeover`、`test_dual_channel_visibility_...` |

驗證紀錄（本機、語法／模擬層級）：

- `/tmp/fv1dev2-env/bin/python -m pytest tests/full_v1/conversations -q`：退出碼 0，29 passed、0 failed、0 skipped（Python 3.12.3、pytest 8.3.4）。
- `python3 scripts/validate_repository.py`：退出碼 0。`git diff --check`：退出碼 0。
- 未驗：資料庫交易、多程序競爭、真實渠道與供應商、上線。

## FV1-CHANNELS-DEV-7 修訂 v1.1｜接手版本型別

以 dev `35e1c4cc601228feb411f40ae4b959982637e752` 為基線。三個不可變資料類別在
`__post_init__` 共用 `_require_version`。只有內建 `int` 且大於等於零才有效，拒絕時拋出
`ValueError`，不轉型。此規則適用於權威狀態 `HandoffState.version`、事件所見
`HandoffEvent.base_version` 及擬稿或操作所見 `AiOutput.state_version`。
非有限數、整數值的浮點數、布林與字串都不能進入版本比較。

`apply_event` 與 `resume_plan` 依上述狀態判定轉移及接續。`outbound.py` 的
`prepare_reply` 在入口和 `ReplyAccess.confirm` 經 `ReplyAccess.allows` 讀取狀態並呼叫
`decide_output`。這些入口沿用原判定。FV1-CHANNELS 接回時仍須以
`0001_tenancy_and_core_case.up.sql` 的 `owner_revision` 做條件更新，另驗跨程序接手及正式派送。

### 離線驗收證據

舊版為上述基線，修正版為 `e12d9fac3aeec17ad4a2f4767bc69b247636e2f4`，交審版只再補本文。
在同租戶同案用 `float("nan")`、`True`、`1.0` 依序作下列探測（Python 3，捕捉
`ValueError`，兩版退出碼均為 0）。測試使用合成資料與正式函式。

| 觸發情境與位置 | 基線結果 | 修正版結果與證據 |
| --- | --- | --- |
| `apply_event` 對 HUMAN 版本 1 套用上述版本的 RETURN | 三者均 APPLIED，錯誤恢復 AI 版本 2 | 三者建立事件時均拋出 ValueError |
| `decide_output` 對 AI 版本 1 判定上述版本的 REPLY | NaN 為 STALE_VERSION，True、1.0 誤放行 OK | 三者建立輸出時均拋出 ValueError |
| 三欄位、兩事件、兩輸出種類及合法整數 | 在基線加入同一測試檔，50 failed、13 passed，退出碼 1 | 下列單檔測試 63 passed，退出碼 0 |
| 合法接手、交還、重播、過期、UNKNOWN、接續與派送前重判 | 沿用 v1 契約及既有測試 | 完整 conversations 165 passed，退出碼 0，無跳過 |

以 pytest 8.3.4 執行 `python -m pytest -q tests/full_v1/conversations/test_handoff_version_domain.py`
及 `python -m pytest -q tests/full_v1/conversations`。
`python3 scripts/validate_repository.py` 與 `git diff --check origin/dev` 退出碼均為 0。
未執行資料庫、跨程序、真實渠道、供應商或上線驗收。同版獨審及 CI 由候選流程記錄。

## FV1-CHANNELS-DEV-8 修訂 v1.2｜交還時的確認值

`ContextItem.__post_init__` 對 NOTE、ORDER、WORK 一律要求 `type(confirmed) is bool`。
字串、數字、空值與容器在建立時拋出 `ValueError`，呼叫端不得轉型或補預設值。
`resume_plan` 只接續 `confirmed is True` 的內容。即使已確認，也必須重新取得同租戶同案的
可見範圍，ORDER 與 WORK 分別比對各自的識別清單。合法的 False 會被排除。
可見案件即使沒有可接續內容，也須保留全部 UNKNOWN 操作的查核義務。

基線為 dev `2519d4e7fcbbd255ce839b14c6a5273a75344c65`，實作與測試為
`27b23b1a0e7a7438093f86831260ad00f93e03b2`，交審版只再補本契約。
以 `git grep -nE '\b(ContextItem|resume_plan)\b' -- '*.py'` 核對基線，除
`services/conversations/handoff.py` 定義外，只有 `tests/full_v1/conversations/test_handoff.py`
直接使用。原卡 FV1-CHANNELS 於上述接回步驟 (3) 依此契約建構內容並重查可見性。

### 本機驗收紀錄

兩版均用 Python 3 呼叫正式函式，以合成資料依新測試的 `returned` 建立 t 租戶 c 案，
依序套用 TAKEOVER、RETURN 至 AI 版本 2。使用 `CaseView("t", "c", "alice", ("o",), ("w",))`，
對 (n, NOTE)、(o, ORDER)、(w, WORK) 各執行
`resume_plan(returned, (ContextItem(ref, kind, "false"),), frozenset({"op"}), lambda: view)`，
捕捉建構時的 ValueError。下表單檔命令為
`python3 -m pytest -q tests/full_v1/conversations/test_handoff_confirmation.py`（pytest 8.3.4）。

| 觸發情境與位置 | 基線實測 | 修正版實測 |
| --- | --- | --- |
| 上述 Python 3 探測 | n、o、w 各自誤入 context，均保留 op，退出碼 0 | 三者建立時均拋出 ValueError，退出碼 0 |
| 三種類別各 16 個非法值及合法回歸 | 加入同一測試檔後 48 failed、3 passed，退出碼 1 | 單檔 51 passed，退出碼 0 |
| 合法布林、跨案、類別可見性、拆分及 UNKNOWN | 三項合法回歸均通過 | 同三項通過，拆分後連 NOTE 也不可讀，空清單仍保留兩個 key 並逐一判定 CHECK_REQUIRED |
| 完整回歸與靜態檢查 | 基線僅跑上述探測與單檔 | `python3 -m pytest -q tests/full_v1/conversations` 216 passed，無跳過。`python3 scripts/validate_repository.py`、`git diff --check origin/dev` 及測試均退出 0 |

同版獨審與 CI 由候選流程記錄。未執行資料庫、跨程序、正式派送、真實渠道、供應商及上線驗收，仍由原卡接回。

## FV1-CHANNELS-DEV-10 修訂 v1.3｜已套用事件的完整識別

從 `05d577c9006185de3a4bc1ef5712538b3de87e81` 快轉到 dev
`e58537ff924fa3c4c2012f1ca73771da8feef32c`。兩筆增量只涉及訂位與結算，未改 conversations。
`services/conversations/handoff.py` 的 `HandoffState.__post_init__` 要求
`applied_event_ids` 為內建 `frozenset`，允許空集合。每個成員沿用事件的 `_required`
規則，須為非空白字串。非法輸入一律拋出 `ValueError`。呼叫端不得把單一字串拆成字元集合。
`apply_event` 先核對租戶與案件，再以完整原值判斷重播，不裁切、不做子字串比對。

以 `git grep -nE 'HandoffState|applied_event_ids' -- '*.py'` 查核基線。既有測試建構時均用預設空集合，
含傳入 `ReplyAccess` 的建構函式。`outbound.py` 透過 `read_state` 取值。
唯一更新路徑是 `apply_event` 用聯集保留歷史並經 `replace` 重建。母卡 FV1-CHANNELS
於接回步驟 (2) 從同租戶同案的持久紀錄逐筆取得完整事件 ID，依本契約建構狀態。

### 本機驗收紀錄

基線如上，程式及測試版為 `646883801fe710124c7e9019dfc18bf4b8725f1b`，交審版另補本節。
Python 3 探測依序令 ids 為 `"event-123"` 與 `frozenset({"event-123"})`，呼叫
`apply_event(HandoffState("t", "c", "HUMAN", 1, ids), HandoffEvent("t", "c", "event-1", "RETURN", 1))`，
捕捉建構錯誤。單檔命令為 `/tmp/fv1-ch9-env/bin/python -m pytest -q tests/full_v1/conversations/test_handoff_event_ids.py`
（pytest 8.3.4），完整回歸以同一命令改跑目錄 `tests/full_v1/conversations`。

| 觸發情境與位置 | 基線 | 修正版 |
| --- | --- | --- |
| 上述建構及轉移探測 | 字串誤判 DUPLICATE，合法集合 APPLIED，退出 0 | 字串拋出 ValueError，合法集合 APPLIED 至 AI 版本 2，退出 0 |
| 單檔非法集合、混入非法成員、空集合與完整 ID | 同一測試 13 failed、2 passed，退出 1 | 15 passed，退出 0。新事件只轉移一次，新舊 ID 重播均回傳原狀態 |
| 既有 test_handoff.py 跨租戶、舊版本與人工持有期間禁止 AI 回覆及操作 | 基線只跑探測與單檔 | 完整回歸 264 passed，無跳過，退出 0 |
| 契約與靜態檢查 | 沿用 v1.2 | `python3 scripts/validate_repository.py` 與 `git diff --check origin/dev` 均退出 0 |

同版獨審與 CI 由候選流程記錄。僅驗證本機純判定與合成資料。持久化、跨程序、授權、正式派送、
真實渠道及上線驗收仍由母卡負責，本次未執行。

## FV1-CHANNELS-DEV-11 修訂 v1.4｜未知操作集合

基線為 dev `3898c648be85c7ff6928364eaa6fea76582b16fa`，實作與測試版為
`62863bd923c813eb0cc291bb6517724854496863`，交審版另補本節。

`services/conversations/handoff.py` 的 `_require_identifiers` 共用既有事件識別規則。
`unknown_operations` 必須是內建 `frozenset`，可為空。每個鍵經 `_required` 確認是非空白字串，
保留完整原值。容器或任一鍵非法即拋出 `ValueError`，不得拆字、轉型或回退為空集合。

- `decide_output` 依序先拒絕跨租戶或跨案、人工持有、過期版本，再驗證集合。
  v1.4 的隱式空集合已由 v1.5 取消。合法集合只會阻擋完整鍵命中的 ACTION，REPLY 可正常送出。
- `resume_plan` 先確認已交還且當下可見同租戶同案，再驗證集合。
  `pending_checks` 依字串原值升冪排列，即使沒有可接續內容也保留全部鍵。

以 `git grep -nE 'decide_output|resume_plan|unknown_operations' -- '*.py'` 核對呼叫端。
在 v1.4 基線中，只有 `services/conversations/outbound.py::ReplyAccess.allows` 使用預設空集合判定文字回覆。
其餘為測試，原有顯式清單均為 frozenset。母卡 FV1-CHANNELS 於步驟 (1) 操作送出前與
(3) 交還接續時，須從執行層取得同租戶同案的權威 UNKNOWN 清單，讀取失敗不可視為空集合。

### 本機驗收紀錄

使用 `/tmp/fv1-ch9-env/bin` 的 Python 3、pytest 8.3.4 及合成資料呼叫正式函式。
探測沿用新測試的 AI、ACTION、RETURNED、VIEW，依序傳入字串 `"op-123"`、
`frozenset({"op-123"})`、`frozenset({"op-1"})`，捕捉 ValueError，兩版探測均退出 0。

| 觸發情境與位置 | 基線結果 | 修正版結果 |
| --- | --- | --- |
| 同案 AI 的 `decide_output` 判定 ACTION op-1 | 依序 CHECK_REQUIRED、OK、CHECK_REQUIRED | ValueError、OK、CHECK_REQUIRED |
| TAKEOVER、RETURN 後 `resume_plan` 可見案件 | 字串拆成 `('-', '1', '2', '3', 'o', 'p')`，兩集合各保留單鍵 | 字串拋出 ValueError，兩集合各保留單鍵，多鍵保留前後空白且排序穩定 |
| `python3 -m pytest -q tests/full_v1/conversations/test_unknown_operations.py`，含可變集合、混入非法鍵、空集合、文字回覆及前置拒絕 | 加入同檔後 36 failed、3 passed，退出 1 | 39 passed，退出 0 |
| `python3 -m pytest -q tests/full_v1/conversations`，含跨租戶、人工接手、過期版本及事件歷史 | 僅跑探測與單檔 | 303 passed，無跳過，退出 0 |
| `python3 scripts/validate_repository.py` 與 `git diff --check origin/dev` | 未執行 | 均退出 0 |

Antigravity2 同版獨審與 CI 由候選流程記錄。本次未驗證資料庫、跨程序、正式派送、真實渠道、
供應商及上線，仍由母卡接回。

## FV1-CHANNELS-DEV-12 修訂 v1.5｜操作送出前必須取得未知結果清單

`decide_output` 保留同租戶同案、人工持有、版本的優先判定。其後若省略清單，
ACTION 回傳 `Verdict(False, "EVIDENCE_REQUIRED")`，交還後的新版本亦同。REPLY 可以省略。
明傳參數一律沿用 v1.4 驗證，包括 `None` 在內的非法值仍拋出 `ValueError`。
執行層已確認沒有未知結果時才傳 `frozenset()`。非空集合須比對完整鍵，命中先查核，
未命中可通過此項檢查。`OK` 不授予執行權限。

以 `git grep -nE 'decide_output|unknown_operations|ReplyAccess' -- '*.py'` 核對，
唯一產品呼叫端 `outbound.py::ReplyAccess.allows` 在讀狀態前拒絕 ACTION 和帶操作鍵的 REPLY，
與 `prepare_reply` 一致。`confirm` 的重判沿用此入口。原卡 FV1-CHANNELS 在上述步驟 (1)、(3)
仍須接入同租戶同案的權威清單，讀取失敗不得補空集合。純判定無派送副作用，無法驗證清單來源或時效。

### 本機驗收紀錄

基線 `77424030ae9b7d4ffe92d08393f19d339135e4fd`，實作與測試 `954c63f9b941f436217779c2941475959b163d90`。
下列測試位於 `tests/full_v1/conversations/`，以 Python 3 執行。交審版另補契約，同版結果見 PR。

| 驗收項與位置 | 基線 → 實作結果 | 證據與限制 |
| --- | --- | --- |
| handoff.py 的 decide_output，初始與交還後 ACTION | 初始省略與空集合均 OK → 省略 EVIDENCE_REQUIRED，明傳空集合 OK。交還後新版本亦拒絕缺證 | 新增 test_action_evidence_required.py，基線套用該檔以 python3 -m pytest -q 執行，3 failed，退出 1。修正後納入專項 |
| 完整鍵與優先拒絕 | op-1 命中 CHECK_REQUIRED，op-10 未命中 OK。跨租戶或跨案、人工、舊版優先拒絕及非法集合例外維持 | test_handoff.py、test_unknown_operations.py 與新增檔合跑 55 passed，退出 0 |
| outbound.py 的 ReplyAccess.allows | ACTION 可通過 → 只允許純文字回覆，拒絕時不讀狀態 | 新增檔 test_reply_access_only_reads_state_for_plain_replies，合成狀態 |
| 呼叫端與整體回歸 | 更新舊斷言及預設值契約 | python3 -m pytest -q tests/full_v1/conversations 共 306 passed，python3 scripts/validate_repository.py、git diff --check 皆退出 0 |

本卡未執行資料庫、跨程序派送、真實渠道或上線驗收。獨審及 CI 以交審 SHA 另行收錄。

## FV1-CHANNELS-DEV-13 修訂 v1.6｜純文字回覆不得帶操作鍵

`AiOutput.is_plain_reply` 只在種類是 REPLY 且 `operation_key is None` 時成立。
擬稿仍可建構，送出前由 `decide_output` 依序核對租戶與案件、人工接手、版本，
並依 v1.4 驗證明傳的未知操作清單。帶鍵 REPLY 一律回傳
`Verdict(False, "REPLY_HAS_OPERATION_KEY")`，包含空字串及全空白字串。
省略清單、明傳空集合或鍵出現在集合內都不會改變此拒絕原因。
ACTION 沿用 v1.5。只有純文字回覆可以省略清單通過。

`outbound.py` 的 `ReplyAccess.allows` 和 `prepare_reply` 共用上述屬性，
對 ACTION 或帶鍵回覆在讀狀態前分別回傳 False 與 None。`ReplyAccess.confirm` 透過
`allows` 重判。以 `git grep -nE 'is_plain_reply|output.kind|operation_key is (not )?None|decide_output\(' -- services/conversations`
核對，操作鍵是否為 None 的規則只在該屬性定義。

### 本機驗收紀錄

基線 dev `878f50327464ecbc3020eb82cb793f7be19433e9`，實作及測試
`c63da2ee415011d8f334b718cb6db5276c6f4f07`，交審版另補本契約。
使用 Python 3、pytest 8.3.4，以下測試檔位於 `tests/full_v1/conversations/`。
基線加入相同的 `test_reply_operation_key.py`，以 `python3 -m pytest -q` 執行該檔，
6 failed、3 passed，退出 1。合成資料呼叫正式判定，未模擬送達。

| 觸發情境與位置 | 基線 → 修正結果 | 證據 |
| --- | --- | --- |
| AI 版本 0 與 TAKEOVER、RETURN 後版本 2，同案當版 REPLY 帶 op-1、空字串或空白 | 省略清單與明傳空集合均誤判 OK → REPLY_HAS_OPERATION_KEY，明傳含 op-1 集合亦拒絕 | test_reply_operation_key.py 的 test_reply_entries_agree |
| 同一擬稿的存取及文字產生 | 兩版均拒絕且未讀狀態，無鍵回覆可產生客訴文字 | 同上及 test_outbound.py 的訂單路徑 |
| 跨租戶、跨案、人工、舊版本、ACTION 缺清單或命中未知鍵 | 保留原拒絕順序，ACTION 明傳空集合可通過 | 新檔與 test_action_evidence_required.py、test_outbound.py、test_unknown_operations.py 合跑 89 passed，退出 0 |
| 整體回歸與靜態檢查 | 修正後 316 passed，無跳過，儲存庫檢查通過 | `python3 -m pytest -q tests/full_v1/conversations`、`python3 scripts/validate_repository.py`、`git diff --check` 均退出 0 |

Antigravity2 獨審與 CI 由候選流程按交審 SHA 記錄。FV1-CHANNELS 於上文步驟 (1)
接回正式送出前判定。未驗證持久交易、跨程序執行、實際送達、真實渠道、供應商或上線。

## FV1-EXECUTION-LEASE 修訂 1.1

開發基線為 `98261e0083a2bd5a62cf4bd4ce7a63e44a8aefb2`。設計取自 #27
`20d55580c830a55f6616b92825ba7850fe0ca8d8` 的 UCV-04、ADR 0007–0009。
接續 FV1-EXECUTION、FV1-CHANNELS、FV1-VOICE、ENG-03、ENG-05、ENG-10、
AOH-03、AOH-05、AOH-06、DRTS-VOICE-REUSE-01。對照 F03、F04、F10、
V1-AT-018、033–035、049 與 UCV-AT-005、007–008。沿用 migration 0015、
psycopg 和既有 outbox，無新增元件或供應商。上文各次歷史驗證維持原範圍。

### 交易與責任

- 渠道服務在 `store_transaction` 內呼叫 `ownership.apply_thread_event`。
  同一 Thread 的事件與租約共用交易鎖。先核對預期 epoch，事件識別由
  `Thread.LeaseEvent` 去重。REQUEST 進入 HUMAN_REQUESTED，QUEUE 進入 HUMAN_QUEUED。
  認領須由伺服器注入的 `read_evidence(source, event_id)` 查回已驗簽紀錄。
  INBOX 要求 CLAIMED，PBX 要求 BRIDGED，另核對主線、嘗試、人員、版本及兩項證據。
  忙線、未接、斷線只記錄事件。到期當下即拒絕輸出。可信服務可對已到期且未關閉的租約
  送出 EXPIRE，以晚於資料庫時鐘的 `suspended_until` 記錄 SUSPENDED，epoch 加一，
  保留責任人、交接嘗試與認領證據。停用期限也過期後，CLOSE 仍以 `expired lease` 拒絕，
  須以新事件再送 EXPIRE，才能在新期限內 CLOSE。未到期的停用不能重複送出。
  停用後不能要求真人或恢復 AI，只能再停用或關閉。CLOSED 不再轉移。
- 工作台以 `POST /v1/threads/{thread_id}/expire` 與 `close` 送出上述兩種事件，
  契約見[應用 README](../application/README.md)。伺服器從鎖定的租約取 attempt，
  從登入身分取 actor。沒有排程或自動停用。
- 回覆權屬 Thread。文字和語音的 `commit_ai_reply` 以擬稿時版本檢查 Case 和
  Thread，再執行同交易的本地 enqueue。工具確認及提交走 `commit_ai_tool`，
  `reload_authority` 從可信資料重建當前提案、身分、上下文和執行權。
  `submit` 仍須獨立驗證批准、政策與操作鍵。這些回呼不得來自模型或執行網路 I/O。
- 工作台建立服務改版時，可信呼叫端以 `reply_binding` 傳入原始 case、thread
  租戶參照和 owner_epoch、owner_revision。記入不可變的 work.accepted。
  補資料、建卡、批准、派送及送交 connector 前均重查。無租約舊案沿用 Case 流程。
  同案多條已啟用租約的主線目前拒絕工作台提交與聯動換手，避免任選一條授權。
  已受理或派送意圖已提交的工作只走原鍵查核。交易結束至供應商接收之間仍有競態，
  外部強制隔離需供應商支援。
- 需同步接管執行時，在認領交易內接續呼叫 `engine.take_over_work`。
  真人以自己的登入執行 RETURN，先進 AI_RESUME_PENDING。聯動交還呼叫
  `return_work_to_ai`，先核對原 Work、接管嘗試和人員，交易外重讀來源，
  再鎖定授權、Thread 和 Case，比對版本。讀取事件、身分授權、撤回、未完成工作、
  原鍵和收據後，將讀取參照與快照寫入 work.returned_to_ai，同交易遞增兩種版本。
  單獨交還回覆權則由可信 resume_reader 提供五項讀取證據。交還並不重發 UNKNOWN。

### 驗證紀錄

合成資料，Python 3.12.3、pytest 8.3.4、psycopg 3.2.3。實作及測試版本
`a061e93818753588d9f93b5ef7b891b26a98db4f`。下表服務測試命令為
`python3 -m pytest -q tests/full_v1/conversations/test_ownership.py tests/full_v1/test_conversation_ownership.py`，
14 passed，退出 0。資料庫命令為
`python3 -m pytest -q tests/db/full_v1_execution/test_thread_lease.py -rs`，
本機未設定測試 DB URL，3 skipped，退出 0。PG16 結果須另查同一候選的 hosted CI。

| 驗收 | 正式入口與重現 | 結果及待驗 |
| --- | --- | --- |
| owner_states | `transition_lease` 曾接受 attempt 充當接通證據。基線執行新增測試檔首例 1 failed，退出 1 | 修正後拒絕。服務測試涵蓋兩來源、排隊、忙線、未接、斷線、暫停與結束。驗簽邊界用合成紀錄 |
| epoch_fence | `commit_ai_tool` 替換資料庫讀取和接收端，實際比對提案、身分和執行權。PG 測試走 `commit_ai_reply`、工作台與 ExecutionWorker | 服務測試拒絕舊版本及過期提交。PG 雙連線競爭、確認和派送攔截待驗 |
| resume_evidence | `read_resume_evidence` 檢查五種讀取，逐一注入跨租戶參照。PG 路徑走 `resume_snapshot` 和原鍵 UNKNOWN 收據 | 服務測試通過。PG 人工改價、查回與交還待驗 |

舊 `durable.queue_customer_reply` 只核 Case，未納入本次寫入範圍。已請 Supervisor
協調渠道接入共用入口。未驗證真實 inbox、PBX、外部工具、送達或部署，
端到端驗收由 VOICE-E2E-TRAVEL-01 使用核准的環境與帳號執行。
